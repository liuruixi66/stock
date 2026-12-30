"""Daily open simulation using the research event rules, no broker integration.

Research uses a total-return proxy: adjusted holdings may be fractional. Preserve
sub-cent amounts until display, with whole lots required for all new purchases.
"""
from __future__ import annotations

import math
import numpy as np

from .local_paper import LOT, date_at
from .tfregime_full_a_model import choose_targets, target_weights

TOP_N = 12
SLIPPAGE_BPS = 10
COMMISSION_BPS = 1.5
MIN_FEE_CENTS = 500
SELL_TAX_BPS = 10
PARTICIPATION = 0.01


def trade_flags(code, op, high, low, pre_close, amount, *, up=None, down=None, suspended=False):
    """Allow sales at a locked upper limit and buys at a locked lower limit.

    The code-based fallback is for synthetic fixtures only. Real sessions pass
    the actual exchange bands and fail closed on missing values.
    """
    if up is None and down is None:
        band = .30 if code.endswith(".BJ") else .20 if code.startswith(("688","300","301")) else .10
        up, down = round(pre_close * (1 + band), 2), round(pre_close * (1 - band), 2)
    ok = not suspended and all(math.isfinite(x) and x > 0 for x in (op, high, low, amount, up, down))
    if not ok:
        return dict(tradable=False, buy_tradable=False, sell_tradable=False, buy_milli=0, sell_milli=0)
    buy = op * (1 + SLIPPAGE_BPS / 10000)
    sell = op * (1 - SLIPPAGE_BPS / 10000)
    flat = math.isclose(high, low, rel_tol=1e-10, abs_tol=1e-10)
    return dict(tradable=True,
                buy_tradable=down - 1e-9 <= buy <= up + 1e-9 and not (flat and op >= up - .011),
                sell_tradable=down - 1e-9 <= sell <= up + 1e-9 and not (flat and op <= down + .011),
                buy_milli=round(buy * 1000), sell_milli=round(sell * 1000),
                buy=buy, sell=sell, limit_up_milli=round(up*1000), limit_down_milli=round(down*1000))


def _fee(gross):
    return max(MIN_FEE_CENTS / 100, gross * (COMMISSION_BPS / 10000))


def _record(ledger, stamp, code, side, qty, price, op, gross, fee, tax, forced):
    s = ledger.state
    order = dict(id=s["next_order"], symbol=code, side=side, quantity=qty, remaining=0,
                 limit=round(price * 1000), reference=round(op * 1000), created=stamp,
                 execution_price=price, plan_day=date_at(stamp), status="FILLED",
                 turnover=round(gross * 100), fee=round(fee * 100), tax=round(tax * 100),
                 reason="eligibility_exit" if forced else None)
    s["next_order"] += 1
    s["orders"].append(order)
    ledger.event(stamp, "ORDER", order)
    ledger.event(stamp, "FILL", dict(order_id=order["id"], symbol=code, side=side, quantity=qty,
                                    price_milli=order["limit"], execution_price=price,
                                    fee_cents=order["fee"], sell_tax_cents=order["tax"],
                                    reference_milli=order["reference"], quote_timestamp=stamp,
                                    remaining=0, source="LOCAL_DAILY_BAR"))


def apply_session(ledger, symbols, index, ext, i, stamp, eligible, scores=None, *, allow_trade=True,
                  new_slot_budget=None):
    """Optional prior-close CNY budget limits new positions only. V2 keeps its original sizing."""
    if new_slot_budget is not None and (not math.isfinite(new_slot_budget) or new_slot_budget < 0):
        raise ValueError("invalid new position budget")
    s = ledger.state
    day = date_at(stamp)
    positions, marks = s["positions"], s["marks"]
    old = {index[code] for code in positions}
    cash = s["cash"] / 100 + s.get("tf_cash_residual", 0.)
    nav = cash
    summary = dict(day=day, buys=[], sells=[], skipped=[], adjustments=[])
    for code, p in positions.items():
        j = index[code]
        af = float(ext["adj_factor"][i, j])
        p["available"] = p["quantity"]
        if math.isfinite(af) and af > 0:
            ratio = af / p["factor"]
            if ratio != 1.:
                p["quantity"] *= ratio
                p["available"] = p["quantity"]
                marks[code]["raw"] /= ratio
                marks[code]["price"] = round(marks[code]["raw"] * 1000)
                summary["adjustments"].append(dict(symbol=code, ratio=ratio))
            p["factor"] = af
        op = float(ext["open"][i, j])
        nav += p["quantity"] * (op if math.isfinite(op) and op > 0 else marks[code]["raw"])
    summary["nav_open_cents"] = round(nav * 100)
    risk = ext["risk_excluded"][i]
    if scores is None or not allow_trade:
        chosen, pairs = set(old), []
    else:
        chosen, pairs = choose_targets(np.asarray(scores, dtype=np.float64), eligible, old, TOP_N)
    forced = {j for j in old if positions[symbols[j]].get("exit_pending")
              or not eligible[j] or risk[j]}
    for j in forced:
        positions[symbols[j]]["exit_pending"] = True
    chosen = {j for j in chosen if not risk[j] and j not in forced}
    weights = target_weights(chosen)
    flags, capacity, targets = {}, {}, {}
    for j in sorted(chosen | old):
        code = symbols[j]
        op, high, low, pre, amt, up, down = (
            float(ext[k][i, j]) for k in ("open", "high", "low", "pre_close", "amount", "up_limit", "down_limit"))
        f = trade_flags(code, op, high, low, pre, amt, up=up, down=down,
                        suspended=bool(ext["suspended"][i, j]))
        flags[j] = f
        capacity[j] = amt * PARTICIPATION if f["tradable"] else 0.
        if j in old and j in chosen:
            targets[code] = positions[code]["quantity"]
        elif j in chosen and f["tradable"]:
            room = nav * weights[j]
            if new_slot_budget is not None:
                room = min(room, max(0., min(new_slot_budget - MIN_FEE_CENTS / 100,
                                             new_slot_budget / (1 + COMMISSION_BPS / 10000))))
            targets[code] = math.floor(room / f["buy"] / LOT) * LOT
    summary["chosen"] = [symbols[j] for j in sorted(chosen)]
    if not allow_trade:
        summary["skipped"].append(dict(reason="decision_not_ready_before_open"))
    elif scores is not None or forced:
        s["plan"] = dict(day=day, targets=targets, weights={symbols[j]: weights[j] for j in chosen})
        s["last_signal_day"] = day
        s["anchor"] = s.get("anchor") or day
        ledger.event(stamp, "PLAN", s["plan"])
    for j in sorted(old - chosen) if allow_trade else ():
        code, f = symbols[j], flags[j]
        if not f["sell_tradable"]:
            summary["skipped"].append(dict(symbol=code, side="SELL", reason="blocked"))
            continue
        p = positions[code]
        price = f["sell"]
        qty = p["quantity"]
        if qty * price > capacity[j]:
            qty = math.floor(capacity[j] / price / LOT) * LOT
        if qty <= 0:
            continue
        gross = qty * price
        fee, tax = _fee(gross), gross * (SELL_TAX_BPS / 10000)
        if cash + gross - fee - tax < -1e-8:
            continue
        cash += gross - fee - tax
        cost = round(p["cost"] * qty / p["quantity"])
        p["cost"] -= cost
        p["quantity"] -= qty
        p["available"] = p["quantity"]
        s["realized_pnl"] += round((gross - fee - tax) * 100) - cost
        if p["quantity"] <= 1e-9:
            del positions[code], marks[code]
        _record(ledger, stamp, code, "SELL", qty, price, float(ext["open"][i, j]),
                gross, fee, tax, j in forced)
        summary["sells"].append(dict(symbol=code, quantity=qty, price=price, price_milli=f["sell_milli"],
                                     forced=j in forced))
    blocked = {new for prior, new in pairs if symbols[prior] in positions}
    for j in sorted(chosen - old, key=lambda k: (-float(scores[k]), k)):
        code, f = symbols[j], flags[j]
        if j in blocked or len(positions) >= TOP_N or not f["buy_tradable"]:
            summary["skipped"].append(dict(symbol=code, side="BUY", reason="blocked"))
            continue
        price = f["buy"]
        room = max(0., min(cash - MIN_FEE_CENTS / 100, cash / (1 + COMMISSION_BPS / 10000)))
        qty = min(targets[code], math.floor(capacity[j] / price / LOT) * LOT,
                  math.floor(room / price / LOT) * LOT)
        if qty <= 0:
            summary["skipped"].append(dict(symbol=code, side="BUY", reason="capacity_or_cash"))
            continue
        af = float(ext["adj_factor"][i, j])
        if not math.isfinite(af) or af <= 0:
            raise ValueError("missing adjustment factor for " + code)
        gross = qty * price
        fee = _fee(gross)
        cash -= gross + fee
        positions[code] = dict(quantity=qty, available=0, factor=af, cost=round((gross + fee) * 100))
        op = float(ext["open"][i, j])
        marks[code] = dict(raw=op, price=round(op * 1000), timestamp=stamp)
        _record(ledger, stamp, code, "BUY", qty, price, op, gross, fee, 0., False)
        summary["buys"].append(dict(symbol=code, quantity=qty, price=price, price_milli=f["buy_milli"]))
    if cash < -1e-7 or len(positions) > TOP_N:
        raise ValueError("invalid closing settlement")
    s["cash"] = round(cash * 100)
    s["tf_cash_residual"] = cash - s["cash"] / 100
    close_ts = stamp + (5 * 60 + 30) * 60 * 1000  # 09:30 -> 15:00 China time
    for code in positions:
        close = float(ext["close"][i, index[code]])
        if math.isfinite(close) and close > 0:
            marks[code] = dict(raw=close, price=round(close * 1000), timestamp=close_ts)
    return summary
