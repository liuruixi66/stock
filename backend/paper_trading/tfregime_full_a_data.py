"""Incremental full-A TFRegime data replay: frozen anchor + completed MySQL daily bars.

The research panel ends at 2026-11-04. This module rebuilds the exact 14 ranked
features, eligibility mask, base rank, market context and six router descriptors
for later sessions. It only consumes bars that are complete for the session.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RESEARCH_ROOT = ROOT / "实验数据" / "研究项目" / "full_a_models_20261230"
TF_ROOT = RESEARCH_ROOT / "tfregime"
FULL_A = RESEARCH_ROOT.parent / "full_a_rebuild_20261230"
MAT = FULL_A / "data" / "matrices"
CACHE = TF_ROOT / "cache"
RUNTIME_DIR = HERE / "local_paper_data" / "tfregime25a_full_a"
SEED_FILE = RUNTIME_DIR / "warm_seed_v1.npz"
EXT_CACHE = RUNTIME_DIR / "live_extension_v1.npz"
MANIFEST = RUNTIME_DIR / "asset_manifest.json"
ANCHOR_DATE = "20261104"
WARM = 260
SEQ = 120
BINS = [1500, 2000, 2500, 3500, 6000, 12000, 24000, 45000]
PROTOCOL_SHA256 = "a2a9e5cb569bbb035f17fb47cc1d232458aae473c6d86cb25a5feab20cefadf5"
MIN_DAILY_ROWS = 5000
CHINA = timezone(timedelta(hours=8))
FEATURE_NAMES = ["ret1", "ret5", "mom20", "ret60", "vol20", "overnight1", "intraday1",
                 "amount_to_liq20", "liq20", "pb", "close", "base_raw",
                 "amihud1_thousands_equiv", "valid_flag"]


class MarketDataNotReady(RuntimeError):
    """No safe, complete extension session is available yet."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(16 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _lag(x, n):
    y = np.full_like(x, np.nan)
    y[n:] = x[:-n]
    return y


def _roll(x, window, stat):
    frame = pd.DataFrame(x).rolling(window, min_periods=window)
    return getattr(frame, stat)().to_numpy(dtype=np.float32)


def _rank_rows(x, ok):
    masked = np.where(ok, x, np.nan).astype(np.float32)
    out = pd.DataFrame(masked).rank(axis=1, pct=True).to_numpy(dtype=np.float32) - np.float32(0.5)
    return out


def read_research_index():
    dates = [str(x) for x in json.loads((FULL_A / "data" / "dates.json").read_text(encoding="utf-8"))]
    symbols = [str(x) for x in json.loads((FULL_A / "data" / "symbols.json").read_text(encoding="utf-8"))]
    if dates[-1] != ANCHOR_DATE or len(dates) != 5060 or len(symbols) != 5880:
        raise ValueError("frozen research index differs from the protocol")
    return dates, symbols


def verify_protocol() -> dict:
    path = TF_ROOT / "protocol.json"
    digest = sha256_file(path)
    if digest != PROTOCOL_SHA256:
        raise ValueError("TFRegime research protocol hash mismatch")
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_npz(path: Path, **arrays):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.stem + "_", suffix=".npz")
    try:
        with os.fdopen(fd, "wb") as stream:
            np.savez_compressed(stream, **arrays)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def build_warm_seed() -> dict:
    """Copy the last 260 frozen raw sessions plus exact history counters."""
    dates, symbols = read_research_index()
    T, N = len(dates), len(symbols)
    assert dates[-WARM] <= ANCHOR_DATE
    tail_start = T - WARM
    arrays = {
        "open": np.load(MAT / "open.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "high": np.load(MAT / "high.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "low": np.load(MAT / "low.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "close": np.load(MAT / "close.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "pre_close": np.load(MAT / "pre_close.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "adj_factor": np.load(MAT / "adj_factor.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "adj_close": np.load(MAT / "adj_close.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "amount": np.load(MAT / "amount.npy", mmap_mode="r")[tail_start:].astype(np.float32),
        "pb": np.load(MAT / "pb.npy", mmap_mode="r")[tail_start:].astype(np.float32),
    }
    good = np.zeros((T, N), dtype=bool)
    for lo in range(0, T, 128):
        hi = min(T, lo + 128)
        price = np.load(MAT / "close.npy", mmap_mode="r")[lo:hi].astype(np.float32)
        amount = np.load(MAT / "amount.npy", mmap_mode="r")[lo:hi].astype(np.float32)
        adj_close = np.load(MAT / "adj_close.npy", mmap_mode="r")[lo:hi].astype(np.float32)
        opn = np.load(MAT / "open.npy", mmap_mode="r")[lo:hi].astype(np.float32)
        adj_factor = np.load(MAT / "adj_factor.npy", mmap_mode="r")[lo:hi].astype(np.float32)
        adj_open = (opn * adj_factor).astype(np.float32)
        good[lo:hi] = (np.isfinite(price) & (price > 0) & np.isfinite(amount) & (amount > 0)
                       & np.isfinite(adj_close) & (adj_close > 0) & np.isfinite(adj_open) & (adj_open > 0))
    cum_good_anchor = good.sum(axis=0, dtype=np.int32)
    trailing = np.zeros(N, dtype=np.int32)
    active = np.ones(N, dtype=bool)
    for t in range(T - 1, -1, -1):
        active &= good[t]
        trailing[active] += 1
        if not active.any():
            break
    # Frozen feature rows for the exact sequence window ending at the anchor.
    features = np.load(CACHE / "features_featuremajor_float16.npy", mmap_mode="r")
    frozen_tail_features = np.array(features[:, :, T - SEQ:T], dtype=np.float16)
    frozen_valid_tail = np.array(np.load(CACHE / "valid.npy", mmap_mode="r")[tail_start:], dtype=bool)
    frozen_base_anchor = np.array(np.load(CACHE / "base_rank.npy", mmap_mode="r")[T-1], dtype=np.float32)
    frozen_market_anchor = np.array(np.load(CACHE / "market_features.npy", mmap_mode="r")[T-1], dtype=np.float32)
    frozen_features_anchor = np.array(features[:, :, T-1], dtype=np.float16)
    frozen_valid_anchor = np.array(np.load(CACHE / "valid.npy", mmap_mode="r")[T-1], dtype=bool)
    _atomic_npz(
        SEED_FILE,
        seed_version=np.array(1, dtype=np.int32), anchor_date=np.array(ANCHOR_DATE),
        dates_tail=np.array(dates[tail_start:]),
        **arrays,
        cum_good_anchor=cum_good_anchor, trailing_good_anchor=trailing,
        frozen_tail_features=frozen_tail_features, frozen_valid_tail=frozen_valid_tail,
        frozen_base_anchor=frozen_base_anchor, frozen_market_anchor=frozen_market_anchor,
        frozen_features_anchor=frozen_features_anchor, frozen_valid_anchor=frozen_valid_anchor,
    )
    return {"seed_file": str(SEED_FILE), "sha256": sha256_file(SEED_FILE), "shape": list(arrays["close"].shape)}


def load_warm_seed() -> dict:
    if not SEED_FILE.is_file():
        raise FileNotFoundError("warm seed missing; run python tfregime_full_a_data.py build-seed")
    with np.load(SEED_FILE, allow_pickle=False) as data:
        out = {k: data[k] for k in data.files}
    if str(out["anchor_date"]) != ANCHOR_DATE or int(out["seed_version"]) != 1:
        raise ValueError("unexpected warm seed version/anchor")
    for key in ("open", "high", "low", "close", "pre_close", "adj_factor", "adj_close", "amount", "pb"):
        if out[key].shape != (WARM, 5880) or out[key].dtype != np.float32:
            raise ValueError("bad seed array " + key)
    return out


def calculate_panel(tail: dict, ext: dict, cum_good_anchor: np.ndarray,
                    trailing_good_anchor: np.ndarray):
    """Rebuild features for extension rows. Rows must be consecutive trading days."""
    E = int(ext["close"].shape[0])
    if E == 0:
        raise ValueError("empty extension")
    close = np.concatenate([tail["close"], ext["close"]], axis=0).astype(np.float32)
    opn = np.concatenate([tail["open"], ext["open"]], axis=0).astype(np.float32)
    adj_factor = np.concatenate([tail["adj_factor"], ext["adj_factor"]], axis=0).astype(np.float32)
    adj_close = np.concatenate([tail["adj_close"], ext["adj_close"]], axis=0).astype(np.float32)
    amount = np.concatenate([tail["amount"], ext["amount"]], axis=0).astype(np.float32)
    pb = np.concatenate([tail["pb"], ext["pb"]], axis=0).astype(np.float32)
    price = close
    adj_open = (opn * adj_factor).astype(np.float32)
    good = (np.isfinite(price) & (price > 0) & np.isfinite(amount) & (amount > 0)
            & np.isfinite(adj_close) & (adj_close > 0) & np.isfinite(adj_open) & (adj_open > 0))
    good_ext = good[WARM:]
    a = np.where(good, adj_close, np.nan).astype(np.float32)
    o = np.where(good, adj_open, np.nan).astype(np.float32)
    amt = np.where(good, amount, np.nan).astype(np.float32)
    r = a / _lag(a, 1) - 1.0
    liq20 = _roll(amt, 20, "mean")
    vol20 = _roll(r, 20, "std")
    mom20 = a / _lag(a, 20) - 1.0
    amihud20 = _roll(np.abs(r) / np.maximum(amt, 1.0), 20, "mean")
    cum_ext = cum_good_anchor[None, :] + np.cumsum(good_ext, axis=0, dtype=np.int32)
    streak = trailing_good_anchor.astype(np.int32).copy()
    all100 = np.zeros(good_ext.shape, dtype=bool)
    for j in range(E):
        streak = np.where(good_ext[j], streak + 1, 0)
        all100[j] = streak >= 100
    floor_pb = np.where(np.isfinite(pb) & (pb > 0), pb, np.nan).astype(np.float32)
    valid = (good_ext & (cum_ext >= 250) & (price[WARM:] >= 3.0)
             & np.isfinite(liq20[WARM:]) & (liq20[WARM:] >= 3.0e7)
             & np.isfinite(vol20[WARM:]) & (vol20[WARM:] < 0.055)
             & np.isfinite(floor_pb[WARM:]) & all100)
    # Rank only extension rows: earlier rows are context, not trade candidates.
    def scores(vals, ok):
        # vals covers warm-up context plus the extension, while valid only has
        # the extension rows. Align both to the extension before ranking.
        return _rank_rows(vals[WARM:], ok)
    r_mom = scores(-mom20, valid)
    r_pb = scores(-floor_pb, valid)
    r_amih = scores(amihud20, valid)
    base_raw = (r_mom + r_pb + r_amih) / np.float32(3.0)
    base_rank = _rank_rows(base_raw, valid)
    vc = valid.sum(axis=1).clip(1)
    br = 2.0 * (((valid & (mom20[WARM:] > 0)).sum(axis=1) / vc) - 0.5)
    trend = np.where(valid, np.clip(mom20[WARM:], -0.3, 0.3), 0.0).sum(axis=1, dtype=np.float64) / vc * 5.0
    market = np.stack([br, trend], axis=1).astype(np.float32)
    out = np.empty((14, valid.shape[1], E), dtype=np.float16)
    def put(k, vals, *, already_ext=False):
        # Build the finite mask on the extension slice. Leaving a full-length
        # value array to broadcast against an E==1 mask would silently turn it
        # back into W+1 rows and corrupt the output layout.
        ext_vals = vals if already_ext else vals[WARM:]
        rr = _rank_rows(ext_vals, valid & np.isfinite(ext_vals))
        np.nan_to_num(rr, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        out[k] = rr.T.astype(np.float16)
    put(0, r)
    put(1, a / _lag(a, 5) - 1.0)
    put(2, mom20)
    put(3, a / _lag(a, 60) - 1.0)
    put(4, vol20)
    put(5, o / _lag(a, 1) - 1.0)
    put(6, a / o - 1.0)
    put(7, amount / liq20)
    put(8, liq20)
    put(9, floor_pb)
    put(10, price)
    put(11, base_raw, already_ext=True)
    put(12, np.abs(r) / np.maximum(amount, 1.0))
    out[13] = valid.T.astype(np.float16)
    return {"features": out, "valid": valid, "base_rank": base_rank.astype(np.float32),
            "market": market, "close_raw": price[WARM:].astype(np.float32),
            "adj_close_ext": adj_close[WARM:].astype(np.float32),
            "amount_ext": amount[WARM:].astype(np.float32),
            "good_ext": good_ext, "all100_ext": all100}


def calculate_router_features(tail: dict, ext: dict, valid_tail: np.ndarray, valid_ext: np.ndarray):
    """Exact replay of build_router_features.py on warm tail + extension."""
    close = np.concatenate([tail["close"], ext["close"]], axis=0).astype(np.float32)
    adj_close = np.concatenate([tail["adj_close"], ext["adj_close"]], axis=0).astype(np.float32)
    amount = np.concatenate([tail["amount"], ext["amount"]], axis=0).astype(np.float32)
    valid = np.concatenate([valid_tail, valid_ext], axis=0)
    r = (adj_close / _lag(adj_close, 1) - 1).astype(np.float32)
    mem = (_lag(valid.astype(np.float32), 1) == 1.0) & np.isfinite(r)
    ret = np.where(mem, np.clip(r, -0.15, 0.15), 0.0).astype(np.float64)
    cnt = mem.sum(axis=1).astype(np.float64).clip(1)
    daily = ret.sum(axis=1) / cnt
    disp = np.sqrt(np.maximum(0.0, (ret * ret).sum(axis=1) / cnt - daily * daily))
    turn = np.where(valid, amount, 0.0).sum(axis=1, dtype=np.float64) / valid.sum(axis=1).clip(1)
    pr = _lag(_rank_rows(close, valid), 1)
    clipped = np.where(mem, np.clip(r, -0.15, 0.15), 0.0).astype(np.float64)
    def group(q):
        return np.where(q, clipped, 0.0).sum(axis=1) / np.maximum((mem & q).sum(axis=1), 1).astype(np.float64)
    style = group(pr < -0.25) - group(pr > 0.25)
    def roll(x, w, stat):
        return getattr(pd.Series(np.asarray(x, dtype=np.float64)).rolling(w, min_periods=w), stat)().to_numpy()
    x0 = 20.0 * roll(daily, 20, "mean")
    breadth = ((adj_close > _lag(adj_close, 60)) & valid).sum(axis=1) / valid.sum(axis=1).clip(1)
    x2 = roll(daily, 20, "std")
    x3 = roll(disp, 20, "mean")
    x4 = np.log((roll(turn, 5, "mean") + 1.0) / (roll(turn, 60, "mean") + 1.0))
    x5 = 20.0 * roll(style, 20, "mean")
    X = np.stack([x0, breadth, x2, x3, x4, x5], axis=1).astype(np.float32)
    ext_x = X[WARM:]
    if not np.isfinite(ext_x).all():
        raise ValueError("router features contain non-finite extension values")
    return ext_x


def _parse_fetched(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CHINA)
    return dt.astimezone(CHINA)


def _complete_session(trade_date: str, count: int, earliest, latest) -> bool:
    if count < MIN_DAILY_ROWS:
        return False
    lo, hi = _parse_fetched(earliest), _parse_fetched(latest)
    if lo is None or hi is None:
        return False
    # Every row must have been fetched after the session closed. A same-day
    # snapshot before 15:00 is an intraday partial and is never consumed.
    for dt in (lo, hi):
        if dt.strftime("%Y%m%d") == trade_date and dt.strftime("%H%M") < "1500":
            return False
        if dt.strftime("%Y%m%d") < trade_date:
            return False
    return hi >= lo


def connect_market_db():
    import pymysql
    from backend.config import runtime  # noqa: F401  (loads backend/.env)
    host = os.environ["MYSQL_HOST"]
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("only the local market database is allowed")
    return pymysql.connect(
        host=host, port=int(os.environ["MYSQL_PORT"]), user=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"], database=os.environ["MYSQL_DATABASE"],
        connect_timeout=5, read_timeout=60, charset="utf8mb4")


def completed_dates(cursor, *, now=None):
    """Use the local SSE calendar, never require a future or still open session.

    Only load_extension may certify the bars. Day keys alone are not a data check.
    """
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    end = now if now.hour >= 15 else now - timedelta(days=1)
    cursor.execute("SELECT cal_date, is_open, pretrade_date FROM ts_trade_cal "
                   "WHERE exchange=%s AND cal_date>%s AND cal_date<=%s ORDER BY cal_date",
                   ("SSE", ANCHOR_DATE, end.strftime("%Y%m%d")))
    rows = cursor.fetchall()
    dates = []
    for day, opened, previous in rows:
        if int(float(opened)):
            if previous and str(previous) != (dates[-1] if dates else ANCHOR_DATE):
                raise MarketDataNotReady(f"交易日历有缺口，{day} 前一交易日为 {previous}")
            dates.append(str(day))
    return dates, str(rows[-1][0]) if rows else ANCHOR_DATE


def risk_band(pre, up, down):
    """Main-board 5% limit proxy used by the frozen research universe."""
    valid = (np.isfinite(pre) & np.isfinite(up) & np.isfinite(down)
             & (pre > 0) & (up > 0) & (down > 0))
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        return valid & (np.abs(up / pre - 1 - .05) <= .006) & (np.abs(1 - down / pre - .05) <= .006)


def execution_pool(seed, ext):
    """Broader retention pool from build_universe.py. Not the model scoring mask."""
    def joined(key):
        return np.concatenate((seed[key], ext[key])).astype(np.float64)
    adj = joined("adj_close")
    price = np.where(adj > 0, adj, np.nan)
    amount = joined("amount")
    with np.errstate(divide="ignore", invalid="ignore"):
        ret = price / _lag(price, 1) - 1
        amihud = np.abs(ret) / np.where(amount > 0, amount, np.nan)
    count = np.cumsum(np.isfinite(price), axis=0)
    # The seed contains only 260 days; cum_good_anchor preserves older history.
    count[WARM:] += np.maximum(0, seed["cum_good_anchor"] - count[WARM - 1])
    liquid = pd.DataFrame(amount).rolling(20).mean().to_numpy() >= 20_000_000
    ratios = pd.DataFrame(amihud).rolling(20).count().to_numpy() == 20
    return ((count[WARM:] >= 120) & liquid[WARM:] & ratios[WARM:]
            & np.isfinite(price[WARM:]) & np.isfinite(_lag(price, 20)[WARM:])
            & (ext["pb"] > 0) & ~ext["risk_excluded"])


def bridge_factor_scale(anchor_factor: np.ndarray, frozen_factor: np.ndarray) -> np.ndarray:
    """Return positive per-symbol scaling from the live factor level to frozen."""
    anchor_factor = np.asarray(anchor_factor, dtype=np.float32)
    frozen_factor = np.asarray(frozen_factor, dtype=np.float32)
    scale = np.ones(len(anchor_factor), dtype=np.float32)
    comparable = (np.isfinite(anchor_factor) & (anchor_factor > 0)
                  & np.isfinite(frozen_factor) & (frozen_factor > 0))
    scale[comparable] = frozen_factor[comparable] / anchor_factor[comparable]
    return scale


def load_extension(cursor, dates: list[str], symbols: list[str]):
    """Read exact raw fields for verified extension sessions into frozen layout."""
    E, N = len(dates), len(symbols)
    keys = ["open", "high", "low", "close", "pre_close", "amount", "adj_factor", "pb",
            "up_limit", "down_limit"]
    arrays = {k: np.full((E, N), np.nan, dtype=np.float64) for k in keys}
    if not E:
        raise MarketDataNotReady("锚点后尚无已收盘交易日")
    pos = {s: i for i, s in enumerate(symbols)}
    day_index = {day: i for i, day in enumerate(dates)}
    seen = {day: 0 for day in dates}
    stamps = {day: [] for day in dates}
    missing = []
    anchor_factor = np.full(N, np.nan, dtype=np.float32)
    # Date is the second column of the composite primary keys. Limit each read to
    # indexed symbol ranges, instead of scanning all 20 years on every heartbeat.
    for start in range(0, N, 200):
        batch = tuple(symbols[start:start + 200])
        cursor.execute(
            "SELECT d.trade_date,d.ts_code,d.open,d.high,d.low,d.close,d.pre_close,d.amount,"
            "a.adj_factor,b.pb,l.up_limit,l.down_limit,d._fetched_at,a._fetched_at,b._fetched_at "
            "FROM ts_daily d FORCE INDEX(PRIMARY) "
            "LEFT JOIN ts_adj_factor a ON a.ts_code=d.ts_code AND a.trade_date=d.trade_date "
            "LEFT JOIN ts_daily_basic b ON b.ts_code=d.ts_code AND b.trade_date=d.trade_date "
            "LEFT JOIN ts_stk_limit l ON l.ts_code=d.ts_code AND l.trade_date=d.trade_date "
            "WHERE d.ts_code IN %s AND d.trade_date>%s AND d.trade_date<=%s",
            (batch, ANCHOR_DATE, dates[-1]))
        for row in cursor.fetchall():
            day, code = str(row[0]), str(row[1])
            if day not in day_index:
                raise MarketDataNotReady("日线日期与交易日历不符 " + day)
            ti, si = day_index[day], pos[code]
            seen[day] += 1
            for key, value in zip(keys, row[2:12]):
                if value is not None:
                    arrays[key][ti, si] = float(value) * (1000. if key == "amount" else 1.)
            # A null PB in an existing valuation row is normal for some stocks.
            # A missing valuation row, factor or price limit is not.
            if (not all(stamp for stamp in row[12:15]) or
                    any(not np.isfinite(arrays[k][ti, si]) or arrays[k][ti, si] <= 0
                        for k in ("open", "high", "low", "close", "adj_factor",
                                  "up_limit", "down_limit"))):
                if len(missing) < 3:
                    missing.append(day + "/" + code)
            else:
                stamps[day].extend(row[12:15])
        cursor.execute("SELECT ts_code,adj_factor FROM ts_adj_factor "
                       "WHERE ts_code IN %s AND trade_date=%s", (batch, ANCHOR_DATE))
        for code, factor in cursor.fetchall():
            if factor is not None:
                anchor_factor[pos[code]] = float(factor)
    if missing:
        raise MarketDataNotReady("日线、复权、估值或限价未齐 " + ", ".join(missing))
    for day, count in seen.items():
        if not stamps[day] or not _complete_session(day, count, min(stamps[day]), max(stamps[day])):
            raise MarketDataNotReady(f"等待收盘后完整数据 {day}，当前覆盖 {count} 只")
    arrays["risk_excluded"] = risk_band(arrays["pre_close"], arrays["up_limit"], arrays["down_limit"])
    arrays["suspended"] = np.zeros((E, N), dtype=bool)
    cursor.execute("SELECT trade_date,ts_code FROM ts_suspend_d WHERE trade_date>%s "
                   "AND trade_date<=%s AND suspend_type='S'", (ANCHOR_DATE, dates[-1]))
    for day, code in cursor.fetchall():
        if str(day) in day_index and code in pos:
            arrays["suspended"][day_index[str(day)], pos[code]] = True
    cursor.execute("SELECT ts_code,name,list_status FROM ts_stock_basic")
    current = {code: (name, status) for code, name, status in cursor.fetchall()}
    # Report coverage separately from eligibility. Do not expand the model axis.
    listed = {code for code, (_, status) in current.items() if status == "L"}
    arrays["listed_total"] = len(listed)
    arrays["listed_in_model"] = len(listed.intersection(symbols))
    def restricted(code):
        name, status = current.get(code, (None, None))
        return not name or status != "L" or "ST" in name.upper() or "退" in name
    # Freeze current name information only when making a new decision.
    arrays["name_risk"] = np.array([restricted(code) for code in symbols], dtype=bool)
    if (~arrays["name_risk"]).sum() < MIN_DAILY_ROWS - 500:
        raise MarketDataNotReady("证券状态覆盖不足，等待证券基础表更新")
    counts = seen
    with np.load(SEED_FILE, allow_pickle=False) as seed:
        frozen_factor = np.asarray(seed["adj_factor"][-1], dtype=np.float32)
    scale = bridge_factor_scale(anchor_factor, frozen_factor)
    arrays["adj_factor"] = (arrays["adj_factor"].astype(np.float32) * scale[None, :]).astype(np.float32)
    arrays["adj_close"] = arrays["close"].astype(np.float32) * arrays["adj_factor"]
    arrays["factor_scale"] = scale
    return arrays, counts


def save_extension_snapshot(dates, ext):
    _atomic_npz(EXT_CACHE, dates=np.array(dates), **ext)


def build_manifest() -> dict:
    """Pin runtime inputs by hash; rebuildable training caches are not pinned."""
    verify_protocol()
    files = {
        "seed": SEED_FILE, "protocol": TF_ROOT / "protocol.json",
        "router": TF_ROOT / "ensemble" / "router.json",
        "symbols": FULL_A / "data" / "symbols.json",
    }
    for i in range(8):
        files[f"member_{i}"] = TF_ROOT / "runs" / f"member_{i}" / "best.pt"
        files[f"member_{i}_metrics"] = TF_ROOT / "runs" / f"member_{i}" / "metrics.json"
    manifest = {"version": 2, "anchor_date": ANCHOR_DATE, "protocol_sha256": PROTOCOL_SHA256,
                "members": 8, "ticket_bins": BINS, "files": {k: {"path": str(v), "sha256": sha256_file(v)}
                                                               for k, v in files.items()}}
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def verify_manifest() -> dict:
    if not MANIFEST.is_file():
        raise FileNotFoundError("TFRegime production asset manifest missing")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if manifest.get("protocol_sha256") != PROTOCOL_SHA256 or manifest.get("anchor_date") != ANCHOR_DATE:
        raise ValueError("manifest protocol/anchor mismatch")
    if manifest.get("members") != 8 or manifest.get("ticket_bins") != BINS:
        raise ValueError("manifest member or ticket count changed")
    expected = {"seed": SEED_FILE, "protocol": TF_ROOT / "protocol.json",
                "symbols": FULL_A / "data" / "symbols.json", "router": TF_ROOT / "ensemble/router.json"}
    for i in range(8):
        member = TF_ROOT / "runs" / f"member_{i}"
        expected[f"member_{i}"] = member / "best.pt"
        expected[f"member_{i}_metrics"] = member / "metrics.json"
    if set(manifest["files"]) != set(expected):
        raise ValueError("missing or unexpected runtime asset")
    for key, item in manifest["files"].items():
        if Path(item["path"]).resolve() != expected[key].resolve():
            raise ValueError("runtime asset path changed: " + key)
        path = Path(item["path"])
        if sha256_file(path) != item["sha256"]:
            raise ValueError("frozen asset changed: " + key)
    return manifest


def main():
    parser = argparse.ArgumentParser(description="TFRegime full-A incremental data tools")
    parser.add_argument("command", choices=["build-seed", "manifest", "check-data"])
    args = parser.parse_args()
    if args.command == "build-seed":
        print(json.dumps(build_warm_seed(), ensure_ascii=False, indent=2))
    elif args.command == "manifest":
        print(json.dumps(build_manifest(), ensure_ascii=False, indent=2))
    else:
        _, symbols = read_research_index()
        with connect_market_db() as conn:
            with conn.cursor() as cur:
                ready, _ = completed_dates(cur)
                ext, counts = load_extension(cur, ready, symbols)
        print(json.dumps({"complete_extension_dates": ready, "rows": counts}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
