"""Forward-only local paper experiment. Daily bars settle pre-open decisions after close."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import random
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np

from . import tfregime_full_a_data as data
from .local_paper import CHINA, Ledger, Model, date_at, encode, writer_lock
from .tfregime_full_a_model import EnsemblePredictor, nearest_ticket
from .tfregime_full_a_execution import (
    COMMISSION_BPS, MIN_FEE_CENTS, SELL_TAX_BPS, SLIPPAGE_BPS, apply_session, trade_flags as trade_flags,
)

DB = data.HERE / "local_paper_data" / "tfregime25a_full_a_v2.sqlite3"
LOG = DB.with_suffix(".log")
INITIAL_CASH_CENTS = 10_000_000
STRIDE = 5
FUNDING_MIN_YUAN = 1000
FUNDING_MAX_YUAN = 5000
POLL_SECONDS = 30
LOGGER = logging.getLogger("tfregime_full_a_worker")


def asset_identity(manifest: dict) -> str:
    # Stable across JSON formatting and moves, still tied to every verified input.
    inputs = {k: v["sha256"] for k, v in manifest["files"].items()}
    return hashlib.sha256(encode(inputs).encode()).hexdigest()


def create_model() -> Model:
    return Model(initial_cash_cents=INITIAL_CASH_CENTS, depth_unit=1, volume_unit=1,
                 commission_bps=COMMISSION_BPS, minimum_fee_cents=MIN_FEE_CENTS,
                 sell_tax_bps=SELL_TAX_BPS, slippage_bps=SLIPPAGE_BPS,
                 max_quote_age_ms=10_000, child_order_notional_cents=50_000_000)


def strategy_fingerprint(assets: str) -> str:
    return ("tfregime25a/full_a_daily_v2|protocol=" + data.PROTOCOL_SHA256
            + "|assets=" + assets + "|top_n=12|cap=0.20|stride=5|cutoff=0930"
            + "|research_event|total_return|participation=0.01|risk=band_and_name"
            + "|ticket=nearest_fixed_bins|funding=sim_weekly_1000_5000")


def sim_ms(day: str, clock: str = "09:30:00") -> int:
    moment = datetime.strptime(day + clock, "%Y%m%d%H:%M:%S").replace(tzinfo=CHINA)
    return int(moment.timestamp() * 1000)


def milliseconds():
    return time.time_ns() // 1_000_000


def fund_weekly(ledger: Ledger, now_ms: int, *, enabled: bool = True, rng=None) -> list[dict]:
    """Credit simulated weekly funding before any target sizing; never real money."""
    if not enabled:
        return []
    rng = rng or random
    current = datetime.fromtimestamp(now_ms / 1000, CHINA)
    monday = current.date() - timedelta(days=current.weekday())
    deposits = ledger.state.get("tf_deposits", [])
    if deposits and deposits[-1]["week"] >= monday.strftime("%Y%m%d"):
        return []
    week = (date.fromisoformat(deposits[-1]["week"]) + timedelta(weeks=1)) if deposits else monday
    added = []
    with ledger.transaction():
        equity = ledger.snapshot(now_ms)["equity_cents"]
        while week <= monday:
            amount = rng.randint(FUNDING_MIN_YUAN, FUNDING_MAX_YUAN) * 100
            entry = dict(week=week.strftime("%Y%m%d"), timestamp=now_ms, amount_cents=amount,
                         equity_before_cents=equity)
            ledger.state["cash"] += amount
            ledger.state.setdefault("tf_deposits", []).append(entry)
            ledger.event(now_ms, "TF_WEEKLY_DEPOSIT", entry)
            added.append(entry)
            equity += amount
            week += timedelta(weeks=1)
    if added:
        LOGGER.info("simulated weekly deposit %s", added)
    return added


def _artifact_path(relative: str) -> Path:
    base = data.HERE.resolve()
    path = (base / relative).resolve()
    if base not in path.parents:
        raise ValueError("signal artifact escapes paper_trading directory")
    return path


def save_signal_artifact(day: str, ticket: int, scores_all: np.ndarray, scores: np.ndarray,
                         valid: np.ndarray, base_rank: np.ndarray, router_features: np.ndarray,
                         router_weight: float, protocol_sha256: str, generated_at: int) -> tuple[str, str]:
    path = data.RUNTIME_DIR / "signals_v2" / f"signal_{day}_t{ticket}.npz"
    data._atomic_npz(path, day=np.array(day), ticket=np.array(ticket, dtype=np.int32),
                     all_scores=np.asarray(scores_all, dtype=np.float32),
                     scores=np.asarray(scores, dtype=np.float32),
                     valid=np.asarray(valid, dtype=bool),
                     base_rank=np.asarray(base_rank, dtype=np.float32),
                     router_features=np.asarray(router_features, dtype=np.float32),
                     router_weight=np.array(router_weight, dtype=np.float64),
                     protocol_sha256=np.array(protocol_sha256),
                     generated_at=np.array(int(generated_at), dtype=np.int64))
    relative = str(path.resolve().relative_to(data.HERE.resolve()))
    return relative, data.sha256_file(path)


def load_signal_artifact(pending: dict) -> dict:
    path = _artifact_path(pending["artifact"])
    if data.sha256_file(path) != pending["artifact_sha256"]:
        raise ValueError("signal artifact hash changed; refusing to trade")
    with np.load(path, allow_pickle=False) as obj:
        art = {k: obj[k] for k in obj.files}
    if str(art["day"]) != pending["signal_day"] or int(art["ticket"]) != int(pending["ticket"]):
        raise ValueError("signal artifact metadata disagreement")
    if str(art["protocol_sha256"]) != data.PROTOCOL_SHA256:
        raise ValueError("signal artifact protocol disagreement")
    if int(art["generated_at"]) != pending["generated_at"]:
        raise ValueError("signal timestamp disagreement")
    scores = np.asarray(art["scores"], dtype=np.float32)
    if scores.shape != (len(art["valid"]),) or not np.isfinite(scores[art["valid"]]).all():
        raise ValueError("invalid signal scores")
    return art


def generate_signal(predictor: EnsemblePredictor, panel: dict, index: int, ext_dates, symbols,
                    capital_cents: int, clock, eligible):
    if len(ext_dates) != panel["features"].shape[2]:
        raise ValueError("panel/date length mismatch")
    ticket_index, ticket = nearest_ticket(capital_cents)
    result = predictor.predict_panel(panel, [index])
    all_scores = np.asarray(result["scores"][:, index, :], dtype=np.float32)
    score = np.asarray(all_scores[ticket_index], dtype=np.float32).copy()
    valid = np.isfinite(score) & eligible
    score[~valid] = np.nan
    generated_at = clock()
    if not valid.any():
        raise ValueError("signal has no eligible stocks")
    weight = float(result["router_weight"][index])
    relative, digest = save_signal_artifact(
        str(ext_dates[index]), ticket, all_scores, score, valid,
        np.asarray(panel["base_rank"][index], dtype=np.float32),
        np.asarray(panel["router_features"][index], dtype=np.float32), weight,
        data.PROTOCOL_SHA256, generated_at)
    order = np.argsort(-np.where(valid, score, -np.inf), kind="stable")
    top_codes = [symbols[int(j)] for j in order[:min(int(valid.sum()), 5)]]
    return dict(signal_day=str(ext_dates[index]), ticket_index=int(ticket_index), ticket=int(ticket),
                artifact=relative, artifact_sha256=digest, router_weight=weight,
                eligible_count=int(valid.sum()), capital_cents=int(capital_cents),
                generated_at=int(generated_at), top_codes=top_codes)


def _record_nav(ledger, stamp):
    snapshot = ledger.snapshot(stamp)
    snapshot["valuation"] = "daily_total_return_proxy"
    ledger.db.execute("INSERT OR REPLACE INTO daily_nav VALUES (?,?,?)",
                      (date_at(stamp), stamp, encode(snapshot)))
    ledger.event(stamp, "NAV", snapshot)
    return snapshot


def read_cash_only(source: Path) -> dict:
    """Only an untraded v1 account may supply its funding records. Never import signals."""
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        state = json.loads(db.execute("SELECT body FROM state WHERE id=1").fetchone()[0])
        traded = db.execute("SELECT 1 FROM events WHERE kind IN ('ORDER','FILL') LIMIT 1").fetchone()
    if (not state["settings"]["strategy"].startswith("tfregime25a/full_a_daily_v1|")
            or state["settings"]["model"]["initial_cash_cents"] != INITIAL_CASH_CENTS
            or state["orders"] or state["positions"] or traded or state["realized_pnl"]):
        raise ValueError("requires a cash-only, untraded full-A v1 snapshot")
    balance = INITIAL_CASH_CENTS
    last_week = ""
    for entry in state.get("tf_deposits", []):
        if (entry["week"] <= last_week or entry["equity_before_cents"] != balance
                or not 100000 <= entry["amount_cents"] <= 500000):
            raise ValueError("invalid cash transfer records")
        last_week = entry["week"]
        balance += entry["amount_cents"]
    if balance != state["cash"]:
        raise ValueError("cash transfer does not reconcile")
    return state


def initialize(ledger, now, source=None, funding=True):
    state = ledger.state
    if "tf_full_a" in state:
        if source:
            raise ValueError("a cash transfer can only initialize an empty ledger")
        return
    if state["orders"] or state["positions"] or state["day"] or state["cash"] != INITIAL_CASH_CENTS:
        raise ValueError("refusing to reset a non-empty ledger")
    old = read_cash_only(source) if source else None
    with ledger.transaction():
        if old:
            state["cash"] = old["cash"]
            state["tf_deposits"] = old.get("tf_deposits", [])
            if any(e["timestamp"] > now for e in state["tf_deposits"]):
                raise ValueError("future funding record")
            ledger.event(now, "TF_CASH_IMPORTED", dict(previous_fingerprint=old["fingerprint"],
                         deposits=state["tf_deposits"], balance=state["cash"]))
        state["day"] = date_at(now)
        state["tf_full_a"] = dict(version=2, started_at=now, started_day=state["day"],
                                  processed_through=None, pending_signal=None, signal_days=[],
                                  next_signal_index=0, decision=None, last_execution=None)
        _record_nav(ledger, now)
        ledger.event(now, "TF_FULL_A_INIT", {"day": state["day"], "local_only": True})
    if fund_weekly(ledger, now, enabled=funding):
        with ledger.transaction():
            _record_nav(ledger, now)


def pack_mask(mask):
    return np.packbits(np.asarray(mask, dtype=bool)).tobytes().hex()


def unpack_mask(value, size):
    mask = np.unpackbits(np.frombuffer(bytes.fromhex(value), dtype=np.uint8))[:size]
    if len(mask) != size:
        raise ValueError("incomplete eligibility mask")
    return mask.astype(bool)


def execute_pending(ledger, pending, symbols, ext, i, open_ts, *, eligible=None):
    """Open a frozen signal, rejecting late or non-consecutive decisions."""
    if pending["signal_day"] >= date_at(open_ts) or not 0 < pending["generated_at"] < open_ts:
        raise ValueError("late or invalid signal")
    art = load_signal_artifact(pending)
    if len(art["scores"]) != len(symbols):
        raise ValueError("signal/symbol universe mismatch")
    if eligible is None:
        raise ValueError("missing daily holding pool")
    summary = apply_session(ledger, symbols, ledger._tf_symbol_index, ext, i, open_ts,
                            eligible, art["scores"])
    summary.update(signal_day=pending["signal_day"], ticket=pending["ticket"],
                   router_weight=pending["router_weight"])
    return summary


class FullAWorker:
    def __init__(self, ledger, predictor, *, funding_enabled=True, rng=None, clock=milliseconds):
        self.ledger = ledger
        self.predictor = predictor
        self.funding_enabled = funding_enabled
        self.rng = rng
        self.clock = clock
        _, self.symbols = data.read_research_index()
        self._index = {code: j for j, code in enumerate(self.symbols)}
        ledger._tf_symbol_index = self._index
        self._dates = self._ext = self._panel = None
        self.calendar_end = None
        self._checked_history = False

    def refresh_market(self, now):
        with closing(data.connect_market_db()) as conn, conn.cursor() as cur:
            cur.execute("START TRANSACTION READ ONLY")
            dates, self.calendar_end = data.completed_dates(cur, now=datetime.fromtimestamp(now / 1000, CHINA))
            if not dates:
                raise data.MarketDataNotReady("尚无已收盘的交易日")
            if self._dates == dates:
                return dates, self._ext, self._panel
            ext, counts = data.load_extension(cur, dates, self.symbols)
        seed = data.load_warm_seed()
        ext["pool"] = data.execution_pool(seed, ext)
        panel = data.calculate_panel(seed, ext, seed["cum_good_anchor"], seed["trailing_good_anchor"])
        panel["router_features"] = data.calculate_router_features(
            seed, ext, seed["frozen_valid_tail"].astype(bool), panel["valid"])
        self._dates, self._ext, self._panel = dates, ext, panel
        LOGGER.info("verified daily data through %s, %d sessions, %d rows", dates[-1], len(dates), sum(counts.values()))
        return dates, ext, panel

    def _coverage(self, dates, ext, panel):
        # Descriptive counts only. A screening mask never authorizes an order.
        if "listed_total" not in ext or "valid" not in panel:
            return {}
        idx = len(dates) - 1
        screened = panel["valid"][idx] & ext["pool"][idx] & ~ext["name_risk"]
        return dict(listed_total=int(ext["listed_total"]), listed_in_model=int(ext["listed_in_model"]),
                    historical_count=len(self.symbols), screened_count=int(screened.sum()))

    def _previous_observation(self):
        """Recover a pre-upgrade heartbeat during a partial import, without settling or predicting."""
        self._checked_history = True
        rows = self.ledger.db.execute(
            "SELECT body FROM events WHERE kind='DAILY_BAR_STATUS' ORDER BY id DESC LIMIT 60").fetchall()
        for body, in rows:
            previous = json.loads(body)
            day = previous.get("data_through")
            if not day:
                continue
            if "screened_count" not in previous:
                try:
                    dates, ext, panel = self.refresh_market(sim_ms(day, "15:00:00"))
                    if dates[-1] == day:
                        previous.update(self._coverage(dates, ext, panel))
                except Exception:
                    LOGGER.exception("Could not refresh previous screening statistics")
            return previous
        return {}

    def _tick(self, label, message, live, now, **extra):
        status = dict(mode="daily_bar", label=label, message=message, symbols=[], live=bool(live),
                      updated_at=now, outside=False, probe=False, stopped=False, **extra)
        old = self.ledger.state.get("tick_status", {})
        if (not live and label == "等待完整日线" and "data_through" not in status
                and not old.get("data_through") and not self._checked_history):
            old = self._previous_observation() or old
        if not live and "data_through" not in status and old.get("data_through"):
            # Only carry the last verified observation, never an order or signal.
            for key in ("data_through", "latest_tick", "listed_total", "listed_in_model",
                        "historical_count", "screened_count"):
                if key in old:
                    status[key] = old[key]
            status["verification_pending"] = True
        changed = any(status.get(k) != old.get(k) for k in ("label", "message", "live"))
        with self.ledger.transaction():
            self.ledger.state["tick_status"] = status
            if changed:
                self.ledger.event(now, "DAILY_BAR_STATUS", status)
        if changed:
            LOGGER.info("%s | %s", label, message)

    def settle(self, dates, ext, i):
        ledger = self.ledger
        state = ledger.state
        meta = state["tf_full_a"]
        day, prior = dates[i], dates[i-1] if i else data.ANCHOR_DATE
        if meta["processed_through"] and meta["processed_through"] != prior:
            raise ValueError("non-consecutive or duplicate settlement")
        open_ts = sim_ms(day)
        close_ts = sim_ms(day, "15:00:00")
        pending, decision = meta["pending_signal"], meta["decision"]
        ready = (decision is not None and decision["day"] == prior
                 and 0 < decision["ready_at"] < open_ts)
        eligible = (unpack_mask(decision["pool"], len(self.symbols)) if ready
                    else np.ones(len(self.symbols), dtype=bool))
        with ledger.transaction():
            state["day"] = day
            if (ready and pending and pending["signal_day"] == prior
                    and 0 < pending["generated_at"] < open_ts):
                summary = execute_pending(ledger, pending, self.symbols, ext, i, open_ts, eligible=eligible)
                meta["next_signal_index"] = i - 1 + STRIDE
                meta["last_execution"] = summary
                ledger.event(open_ts, "TF_FULL_A_EXECUTION", summary)
            else:
                if pending:
                    ledger.event(self.clock(), "TF_SIGNAL_EXPIRED", dict(signal_day=pending["signal_day"], day=day))
                    meta["next_signal_index"] = i
                summary = apply_session(ledger, self.symbols, self._index, ext, i, open_ts, eligible,
                                        allow_trade=ready)
            meta.update(pending_signal=None, decision=None, processed_through=day, processed_index=i)
            stamp = max(close_ts, meta["started_at"])
            snapshot = _record_nav(ledger, stamp)
            ledger.event(stamp, "TF_FULL_A_CLOSE", dict(day=day, equity_cents=snapshot["equity_cents"],
                         recorded_at=self.clock(), settlement=summary))
        LOGGER.info("settled %s, buys=%d sells=%d", day, len(summary["buys"]), len(summary["sells"]))

    def prepare(self, dates, ext, panel):
        state = self.ledger.state
        meta = state["tf_full_a"]
        i, latest = len(dates) - 1, dates[-1]
        if meta["decision"] is not None:
            return
        eligible = ext["pool"][i] & ~ext["name_risk"]
        signal = None
        if i >= meta["next_signal_index"]:
            capital = self.ledger.snapshot(self.clock())["equity_cents"]
            signal = generate_signal(self.predictor, panel, i, dates, self.symbols,
                                     capital, self.clock, eligible)
        with self.ledger.transaction():
            decision = dict(day=latest, pool=pack_mask(eligible), ready_at=self.clock())
            meta["decision"] = decision
            if signal:
                meta["pending_signal"] = signal
                meta["signal_days"].append(latest)
                self.ledger.event(decision["ready_at"], "TF_FULL_A_SIGNAL", signal)
            self.ledger.event(decision["ready_at"], "TF_DECISION_FROZEN",
                              dict(day=latest, eligible=int(eligible.sum()), rebalance=bool(signal)))

    def poll_once(self, now_ms):
        dates, ext, panel = self.refresh_market(now_ms)
        state = self.ledger.state
        meta = state["tf_full_a"]
        last = meta["processed_through"]
        if last and (last not in dates or dates.index(last) != meta["processed_index"]):
            raise ValueError("calendar changed before last settlement")
        for i, day in enumerate(dates):
            if day >= meta["started_day"] and (last is None or day > last):
                self.settle(dates, ext, i)
        now = self.clock()
        today = date_at(now)
        pre_open = now < sim_ms(today)
        latest = dates[-1]
        fresh = self.calendar_end >= date_at(now - (86400000 if pre_open else 0))
        # Never use a newly credited deposit to size a historical order.
        if fresh:
            added = fund_weekly(self.ledger, now, enabled=self.funding_enabled, rng=self.rng)
            if added and today == state["day"]:
                with self.ledger.transaction():
                    _record_nav(self.ledger, now)
        if (latest >= meta["started_day"] and fresh and
                (today == latest or pre_open or self.calendar_end == today)):
            self.prepare(dates, ext, panel)
        pending = meta.get("pending_signal")
        live = True
        if pending:
            label = "已冻结收盘信号"
            message = (f"{latest} 收盘信号 · {pending['eligible_count']} 只可选 · "
                       f"前列 {','.join(pending['top_codes'][:3])} · 下一交易日收盘后按开盘价核算")
        elif not fresh or not meta["processed_through"]:
            label = "等待完整日线"
            message = f"数据截至 {latest}，等待最新交易日历及收盘数据，已错过的开盘不补单"
            live = False
        else:
            label = "日线模拟运行中"
            remaining = max(0, meta["next_signal_index"] - (len(dates) - 1))
            message = f"已核算至 {latest}，距下次调仓信号 {remaining} 个交易日，逐日检查持仓风险"
        self._tick(label, message, live, self.clock(), data_through=latest, **self._coverage(dates, ext, panel),
                   latest_tick=sim_ms(latest, "15:00:00"),
                   pending_signal_day=latest if pending else None,
                   ticket=pending["ticket"] if pending else None)
        return meta


def configure_logging():
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    if LOGGER.handlers:
        return
    data.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    LOGGER.addHandler(file_handler)
    if sys.stderr is not None:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        LOGGER.addHandler(stream)


def check_restart(path, fingerprint):
    if not path.exists():
        raise FileNotFoundError("未初始化全 A v2 账本")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        saved = json.loads(conn.execute("SELECT body FROM state WHERE id=1").fetchone()[0])
    with closing(Ledger(":memory:", create_model(), fingerprint)) as probe:
        if saved["fingerprint"] != probe.state["fingerprint"] or saved["settings"] != probe.state["settings"]:
            raise ValueError("ledger fingerprint mismatch")
    meta = saved.get("tf_full_a", {})
    if meta.get("version") != 2:
        raise ValueError("uninitialized v2 ledger")
    if meta.get("pending_signal"):
        load_signal_artifact(meta["pending_signal"])


def run_worker(*, once=False, interval=POLL_SECONDS, funding_enabled=True,
               db_path=None, predictor=None, init=False, carry=None):
    configure_logging()
    path = Path(db_path or DB)
    predictor = predictor or EnsemblePredictor(True)
    fingerprint = strategy_fingerprint(asset_identity(predictor.manifest))
    if not init:
        check_restart(path, fingerprint)
    with writer_lock(path), closing(Ledger(path, create_model(), fingerprint)) as ledger:
        if init:
            initialize(ledger, milliseconds(), source=carry, funding=funding_enabled)
            check_restart(path, fingerprint)
            LOGGER.info("v2 initialization checked, balance %s cents", ledger.state["cash"])
            return 0
        worker = FullAWorker(ledger, predictor, funding_enabled=funding_enabled)
        LOGGER.info("full-A v2 starting, db=%s funding=%s", path, funding_enabled)
        while True:
            if (path.with_suffix(".pause").exists() or (path.parent / "paper_logon.pause").exists()):
                LOGGER.info("pause requested")
                return 0
            try:
                worker.poll_once(milliseconds())
                if once:
                    return 0
            except data.MarketDataNotReady as exc:
                worker._tick("等待完整日线", str(exc)[:300], False, milliseconds())
                if once:
                    return 2
            except Exception as exc:
                LOGGER.exception("poll failed")
                if once:
                    raise
                worker._tick("模拟实验轮询异常", str(exc)[:240] + "，将自动重试", False, milliseconds())
            time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for kind in ("run", "once", "init", "check-assets", "check-restart"):
        group.add_argument("--" + kind, action="store_true")
    parser.add_argument("--carry-cash-from", type=Path)
    parser.add_argument("--interval", type=float, default=POLL_SECONDS)
    parser.add_argument("--no-funding", action="store_true")
    args = parser.parse_args(argv)
    if args.carry_cash_from and not args.init:
        parser.error("--carry-cash-from requires --init")
    if args.check_assets or args.check_restart:
        predictor = EnsemblePredictor(True)
        identity = asset_identity(predictor.manifest)
        if args.check_restart:
            check_restart(DB, strategy_fingerprint(identity))
            print("ledger compatible")
        print("verified asset identity", identity)
        return 0
    return run_worker(once=args.once, interval=args.interval, funding_enabled=not args.no_funding,
                      init=args.init, carry=args.carry_cash_from)


if __name__ == "__main__":
    sys.exit(main())
