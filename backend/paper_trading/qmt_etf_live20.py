# coding:utf-8
"""QMT experiment 20 live candidate. Real-money orders are explicitly gated."""

from datetime import datetime
from copy import deepcopy
from math import isfinite
from threading import Lock
from time import time
from types import SimpleNamespace
from uuid import uuid4


LIVE_ACCOUNT_ID = ''
# None uses current account NAV; a positive number reserves a partial initial budget.
LIVE_CAPITAL = None
LIVE_PRICE_BUFFER = 0.003
ENABLE_LIVE_ORDERS = True
CONFIRM_LIVE_MONEY = True
CONFIRM_LIVE_PORTFOLIO = True
EXECUTION_PROBE = False
PROBE_SYMBOL = '510300.SH'
PROBE_SHARES = 100
STARTUP_WAIT_SECONDS = 60
STRATEGY_NAME = ('etf20_live_candidate_probe' if EXECUTION_PROBE
                 else 'etf20_live_candidate_portfolio')
EXPECTED_WEIGHTS = {'510300.SH': 0.2, '511010.SH': 0.2, '510880.SH': 0.2}
MAX_QUOTE_AGE_SECONDS = 5
QUOTE_WAIT_TIMEOUT_SECONDS = 300
# Shares per child order, not a portfolio position cap; large targets are split.
MAX_ORDER_SHARES = 100000
MAX_BATCH_ORDERS = 30
ORDER_ACK_TIMEOUT_SECONDS = 120
ORDER_FILL_TIMEOUT_SECONDS = 300
_paper_state = None
_callback_lock = Lock()
_STATE_FIELDS = (
    'paper_pending', 'paper_last_attempt', 'paper_last_done_bar',
    'paper_stopped', 'paper_wait_reason',
    'paper_started_at', 'paper_probe_done',
    'paper_quote_wait_started_at', 'paper_quote_wait_window',
    'paper_cash_available',
    'paper_continuation_symbols',
)


def _save_state(context):
    global _paper_state
    stopped = bool(_paper_state and _paper_state.get('paper_stopped'))
    _paper_state = {name: deepcopy(getattr(context, name)) for name in _STATE_FIELDS}
    _paper_state['paper_stopped'] = stopped or context.paper_stopped


def _restore_state(context):
    if _paper_state is None:
        raise RuntimeError('Live runtime state is missing; stop and reconcile before restart')
    for name in _STATE_FIELDS:
        value = _paper_state[name]
        setattr(context, name, deepcopy(value))


class _OrderSent(Exception):
    pass


class _StaleQuote(RuntimeError):
    pass


def _resolve_live_account_id():
    for name, value in (('QMT account', globals().get('account')),
                        ('LIVE_ACCOUNT_ID', LIVE_ACCOUNT_ID)):
        if value is None or value == '':
            continue
        if (not isinstance(value, str) or not value.strip()
                or value != value.strip() or value.lower() == 'none'):
            raise RuntimeError(name + ' must be a non-empty account ID string')
        return value
    return ''


def _environment_guard(context):
    if bool(getattr(context, 'do_back_test', False)):
        raise RuntimeError('Live candidate refuses backtests')
    if any(type(value) is not bool for value in (
            ENABLE_LIVE_ORDERS, CONFIRM_LIVE_MONEY, CONFIRM_LIVE_PORTFOLIO,
            EXECUTION_PROBE)):
        raise RuntimeError('Live order gates must be boolean')
    if not _resolve_live_account_id():
        raise RuntimeError(
            'No QMT strategy account was supplied: run from Strategy Trading / Model Trading '
            'with an account selected (QMT supplies global account there). '
            'Editor Run requires LIVE_ACCOUNT_ID configured locally; '
            'get_trade_detail_data requires an account ID and cannot discover one. '
            'Embedded research account is not used; no order sent.')
    if LIVE_CAPITAL is not None and (
            isinstance(LIVE_CAPITAL, bool) or not isinstance(LIVE_CAPITAL, (int, float))
            or not isfinite(LIVE_CAPITAL) or LIVE_CAPITAL <= 0):
        raise RuntimeError('LIVE_CAPITAL must be None (account NAV) or a finite positive number')
    if (isinstance(LIVE_PRICE_BUFFER, bool)
            or not isinstance(LIVE_PRICE_BUFFER, (int, float))
            or not isfinite(LIVE_PRICE_BUFFER) or not 0 <= LIVE_PRICE_BUFFER <= 0.02):
        raise RuntimeError('LIVE_PRICE_BUFFER must be between 0 and 0.02')
    if ENABLE_LIVE_ORDERS and not CONFIRM_LIVE_MONEY:
        raise RuntimeError('Set CONFIRM_LIVE_MONEY only after verifying the real account')
    if ENABLE_LIVE_ORDERS and not EXECUTION_PROBE and not CONFIRM_LIVE_PORTFOLIO:
        raise RuntimeError('Portfolio orders require CONFIRM_LIVE_PORTFOLIO')
    if getattr(context, 'period', None) != '1m':
        raise RuntimeError('Live candidate requires a 1-minute (1m) execution chart')
    if (type(MAX_ORDER_SHARES) is not int or MAX_ORDER_SHARES < 100
            or MAX_ORDER_SHARES % 100 or type(MAX_BATCH_ORDERS) is not int
            or MAX_BATCH_ORDERS <= 0):
        raise RuntimeError('Order limits require positive batch count and 100-share multiples')


def _budget_snapshot(raw_snapshot, initial_balance, capital, context):
    balance, available = raw_snapshot(context)
    reserved = initial_balance - capital
    equity = balance - reserved
    if not isfinite(equity) or equity <= 0:
        raise RuntimeError('Strategy capital exhausted or account balance changed unexpectedly')
    return equity, min(available, max(0.0, available - reserved))


def _record_summary(record):
    fields = (
        'm_strInstrumentID', 'm_strExchangeID', 'm_strRemark',
        'm_nOrderStatus', 'm_strStatusMsg', 'm_nVolumeTotalOriginal',
        'm_nVolumeTraded', 'm_nVolume', 'm_strOrderSysID',
        'm_strCancelInfo', 'm_strErrorMsg', 'm_nErrorID',
        'm_nTaskId', 'm_dLimitPrice',
    )
    return {name: getattr(record, name) for name in fields if hasattr(record, name)}


def _diagnose_orders(context, reason, orders=None):
    if orders is None:
        orders = get_trade_detail_data(context.accountID, 'STOCK', 'ORDER')
    deals = get_trade_detail_data(context.accountID, 'STOCK', 'DEAL')
    pending = context.paper_pending
    print('LIVE20_DIAG:', reason, 'orders:', len(orders), 'deals:', len(deals),
          'pending tags:', list(pending) if pending else [],
          'positions:', context.paper_core._positions(context))
    for kind, records in (('ORDER', orders), ('DEAL', deals)):
        related = [record for record in records
                   if str(getattr(record, 'm_strInstrumentID', '')) in
                   {symbol.split('.')[0] for symbol in EXPECTED_WEIGHTS}
                   | {context.paper_core.CASH_SWEEP_SYMBOL.split('.')[0]}
                   or str(getattr(record, 'm_strRemark', '')).startswith(STRATEGY_NAME)]
        for record in related[-10:]:
            print('LIVE20_DIAG_' + kind + ':', _record_summary(record))


# BEGIN EMBEDDED EXPERIMENT21 CORE
# Generated by tools/build_qmt_paper_core.py; do not edit this block.
def _load_research():
    EQUITY_ETFS = ('510300.SH', '510500.SH', '159915.SZ', '588000.SH', '510050.SH', '510880.SH', '512890.SH')

    DEFENSIVE_ETFS = ('511010.SH', '518880.SH', '511880.SH')

    ETF_UNIVERSE = EQUITY_ETFS + DEFENSIVE_ETFS

    STRATEGY_MODE = 'fixed_baseline'

    FIXED_CASH_SWEEP_ENABLED = True

    FIXED_BASELINE_MARKET_FILTER = False

    EQUITY_MOMENTUM_ENABLED = False

    FIXED_BASELINE_WEIGHTS = {'510300.SH': 0.2, '511010.SH': 0.2, '510880.SH': 0.2}

    REBALANCE_INTERVAL = 5

    MAX_TOTAL_EXPOSURE = 0.6

    MAX_SINGLE_WEIGHT = 0.3

    MIN_TRADE_WEIGHT = 0.03

    CASH_SWEEP_ENABLED = False

    CASH_SWEEP_SYMBOL = '511880.SH'

    CASH_SWEEP_BUFFER = 0.02

    LOT_SIZE = 100

    CASH_RESERVE_RATE = 0.005

    RUN_MODE = 'backtest'

    SIM_ACCOUNT_ID = '109139005243'

    SIM_PRICE_BUFFER = 0.003

    def _finite_positive(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not isfinite(number) or number <= 0:
            return None
        return number

    def apply_cash_sweep(targets, enabled=None):
        """Park idle cash in the money-market ETF; it is cash-equivalent, not risk exposure."""
        if not (CASH_SWEEP_ENABLED if enabled is None else enabled) or CASH_SWEEP_SYMBOL not in targets['weights']:
            return targets
        weights = dict(targets['weights'])
        sweep = round(max(0.0, 1 - CASH_SWEEP_BUFFER - sum(weights.values())), 12)
        weights[CASH_SWEEP_SYMBOL] += sweep
        selected = [symbol for symbol in targets['selected'] if symbol != CASH_SWEEP_SYMBOL]
        if weights[CASH_SWEEP_SYMBOL] > 0:
            selected.append(CASH_SWEEP_SYMBOL)
        return {**targets, 'weights': weights, 'selected': selected, 'cash_weight': 1 - sum(weights.values()), 'sweep_weight': sweep, 'cash_sweep': True}

    def _account_snapshot(ContextInfo):
        accounts = get_trade_detail_data(ContextInfo.accountID, 'STOCK', 'ACCOUNT')
        if not accounts:
            raise RuntimeError('QMT backtest returned no account data')
        account = accounts[0]
        try:
            balance = float(account.m_dBalance)
            available = float(account.m_dAvailable)
        except (AttributeError, TypeError, ValueError) as exc:
            raise RuntimeError('QMT account data lacks balance or available cash') from exc
        if not isfinite(balance) or balance <= 0 or (not isfinite(available)) or (available < 0):
            raise RuntimeError('QMT backtest returned invalid balance or available cash')
        return (balance, available)

    def _positions(ContextInfo):
        result = {}
        for position in get_trade_detail_data(ContextInfo.accountID, 'STOCK', 'POSITION'):
            symbol = position.m_strInstrumentID + '.' + position.m_strExchangeID
            volume = int(position.m_nVolume or 0)
            if volume > 0:
                result[symbol] = volume
        unexpected = sorted(set(result) - set(ETF_UNIVERSE))
        if unexpected:
            raise RuntimeError('Backtest account contains positions outside this strategy universe: ' + ', '.join(unexpected))
        return result

    def _sellable_positions(ContextInfo):
        result = {}
        for position in get_trade_detail_data(ContextInfo.accountID, 'STOCK', 'POSITION'):
            symbol = position.m_strInstrumentID + '.' + position.m_strExchangeID
            result[symbol] = int(getattr(position, 'm_nCanUseVolume', 0) or 0)
        return result

    def _execute_targets(ContextInfo, targets, positions, execution_prices, balance, frozen_prices=None, sellable=None):
        """Submit orders; return False when buys wait for unconfirmed reductions."""
        frozen_prices = frozen_prices or {}
        target_shares = {}
        for symbol in ETF_UNIVERSE:
            price = execution_prices.get(symbol)
            if price is None:
                continue
            value = balance * targets['weights'][symbol]
            target_shares[symbol] = int(value / price / LOT_SIZE) * LOT_SIZE
        for symbol in ETF_UNIVERSE:
            price = execution_prices.get(symbol)
            if price is None:
                continue
            current = positions.get(symbol, 0)
            target = target_shares.get(symbol, 0)
            shares_to_sell = max(0, current - target)
            if shares_to_sell <= 0:
                continue
            if target > 0 and shares_to_sell * price < balance * MIN_TRADE_WEIGHT:
                target_shares[symbol] = current
                print('Retain sub-threshold reduction:', symbol, 'retained_shares:', shares_to_sell, 'retained_value:', shares_to_sell * price)
                continue
            if sellable is not None:
                shares_to_sell = min(shares_to_sell, sellable.get(symbol, 0))
                if shares_to_sell <= 0:
                    print('No sellable shares today (T+1 or pending):', symbol)
                    continue
            core._submit(ContextInfo, symbol, -shares_to_sell, price)
        _, available_cash = core._account_snapshot(ContextInfo)
        confirmed_positions = _positions(ContextInfo)
        for symbol, shares in confirmed_positions.items():
            if symbol in frozen_prices:
                if shares != positions.get(symbol, 0):
                    raise RuntimeError('Suspended position changed unexpectedly: ' + symbol)
                continue
            if shares > target_shares.get(symbol, 0):
                print('Pending reductions; defer buys:', symbol)
                return False
        positions = confirmed_positions
        valuation_prices = dict(frozen_prices)
        valuation_prices.update(execution_prices)
        if set(positions) - set(valuation_prices):
            raise RuntimeError('Confirmed position lacks exposure valuation; defer buys')
        cash_equivalent = CASH_SWEEP_SYMBOL if targets.get('cash_sweep') else None
        exposure_room = max(0.0, balance * MAX_TOTAL_EXPOSURE - sum((shares * valuation_prices[symbol] for symbol, shares in positions.items() if symbol != cash_equivalent)))
        for symbol in targets['selected']:
            price = execution_prices.get(symbol)
            if price is None:
                continue
            current = positions.get(symbol, 0)
            target = target_shares.get(symbol, 0)
            shares_to_buy = max(0, target - current)
            if shares_to_buy <= 0 or shares_to_buy * price < balance * MIN_TRADE_WEIGHT:
                continue
            room = float('inf') if symbol == cash_equivalent else exposure_room
            affordable = int(min(available_cash / (1 + CASH_RESERVE_RATE), room) / (price * LOT_SIZE)) * LOT_SIZE
            shares_to_buy = min(shares_to_buy, affordable)
            if shares_to_buy <= 0:
                print('Insufficient available cash for', symbol)
                continue
            core._submit(ContextInfo, symbol, shares_to_buy, price)
            available_cash -= shares_to_buy * price * (1 + CASH_RESERVE_RATE)
            if symbol != cash_equivalent:
                exposure_room -= shares_to_buy * price
        return True

    def fixed_baseline_targets(equity_blocked=False):
        """Fixed target weights, without signal screening or risk-off overlays."""
        if not FIXED_BASELINE_WEIGHTS or any((symbol not in ETF_UNIVERSE for symbol in FIXED_BASELINE_WEIGHTS)) or any((not isfinite(weight) or weight <= 0 or weight > MAX_SINGLE_WEIGHT for weight in FIXED_BASELINE_WEIGHTS.values())) or (sum(FIXED_BASELINE_WEIGHTS.values()) > MAX_TOTAL_EXPOSURE + 1e-12):
            raise ValueError('Invalid fixed baseline weights or exposure limits')
        weights = {symbol: FIXED_BASELINE_WEIGHTS.get(symbol, 0.0) for symbol in ETF_UNIVERSE}
        if equity_blocked:
            for symbol in EQUITY_ETFS:
                weights[symbol] = 0.0
        return {'selected': [symbol for symbol in FIXED_BASELINE_WEIGHTS if weights[symbol] > 0], 'weights': weights, 'cash_weight': 1 - sum(weights.values())}

    core = SimpleNamespace(EQUITY_ETFS=EQUITY_ETFS, DEFENSIVE_ETFS=DEFENSIVE_ETFS, ETF_UNIVERSE=ETF_UNIVERSE, STRATEGY_MODE=STRATEGY_MODE, FIXED_CASH_SWEEP_ENABLED=FIXED_CASH_SWEEP_ENABLED, FIXED_BASELINE_MARKET_FILTER=FIXED_BASELINE_MARKET_FILTER, EQUITY_MOMENTUM_ENABLED=EQUITY_MOMENTUM_ENABLED, FIXED_BASELINE_WEIGHTS=FIXED_BASELINE_WEIGHTS, REBALANCE_INTERVAL=REBALANCE_INTERVAL, MAX_TOTAL_EXPOSURE=MAX_TOTAL_EXPOSURE, MAX_SINGLE_WEIGHT=MAX_SINGLE_WEIGHT, MIN_TRADE_WEIGHT=MIN_TRADE_WEIGHT, CASH_SWEEP_ENABLED=CASH_SWEEP_ENABLED, CASH_SWEEP_SYMBOL=CASH_SWEEP_SYMBOL, CASH_SWEEP_BUFFER=CASH_SWEEP_BUFFER, LOT_SIZE=LOT_SIZE, CASH_RESERVE_RATE=CASH_RESERVE_RATE, RUN_MODE=RUN_MODE, SIM_ACCOUNT_ID=SIM_ACCOUNT_ID, SIM_PRICE_BUFFER=SIM_PRICE_BUFFER, _finite_positive=_finite_positive, apply_cash_sweep=apply_cash_sweep, _account_snapshot=_account_snapshot, _positions=_positions, _sellable_positions=_sellable_positions, _execute_targets=_execute_targets, fixed_baseline_targets=fixed_baseline_targets)
    return core
# END EMBEDDED EXPERIMENT21 CORE


def _load_experiment20():
    core = _load_research()
    if (core.FIXED_BASELINE_WEIGHTS != EXPECTED_WEIGHTS
            or not core.FIXED_CASH_SWEEP_ENABLED
            or core.EQUITY_MOMENTUM_ENABLED or core.FIXED_BASELINE_MARKET_FILTER
            or core.STRATEGY_MODE != 'fixed_baseline'
            or core.REBALANCE_INTERVAL != 5):
        raise RuntimeError('Embedded baseline does not match experiment 20')
    core.FIXED_CASH_SWEEP_ENABLED = False
    # Keep embedded research defaults separate from local live-account settings.
    core.SIM_ACCOUNT_ID = _resolve_live_account_id()
    core.SIM_PRICE_BUFFER = LIVE_PRICE_BUFFER
    return core


def _check_restart_orders(context):
    orders = get_trade_detail_data(context.accountID, 'STOCK', 'ORDER')
    if not EXECUTION_PROBE:
        # Completed orders have already contributed to the current holdings/cash.
        # Never reconstruct or replay them; unresolved orders must be reconciled
        # before we can establish a new portfolio and local cash baseline.
        for order in orders:
            try:
                raw_status = order.m_nOrderStatus
                status = int(raw_status)
                if isinstance(raw_status, bool) or status != raw_status:
                    status = None
            except (AttributeError, TypeError, ValueError, OverflowError):
                status = None
            if status not in (53, 54, 56, 57):
                raise RuntimeError('Account has unfinished or unknown orders at startup; '
                                   'reconcile before adopting holdings: '
                                   + str(_record_summary(order)))
        print('LIVE20_RESTART_CHECK: account orders are terminal; adopting current '
              'holdings and available cash; historical orders will not be replayed.')
        return
    existing = [order for order in orders
                if str(getattr(order, 'm_strRemark', '')).startswith(STRATEGY_NAME + '_')]
    if not existing:
        return
    code, exchange = PROBE_SYMBOL.split('.')
    if not EXECUTION_PROBE or not all(
            getattr(order, 'm_nOrderStatus', None) == 57
            and getattr(order, 'm_nVolumeTraded', None) == 0
            and getattr(order, 'm_nVolumeTotalOriginal', None) == PROBE_SHARES
            and getattr(order, 'm_strInstrumentID', None) == code
            and getattr(order, 'm_strExchangeID', None) == exchange
            for order in existing):
        raise RuntimeError(
            'Existing live-candidate orders found; reconcile before restart: '
            'not exclusively rejected, zero-fill one-lot probe orders')
    deals = get_trade_detail_data(context.accountID, 'STOCK', 'DEAL')
    if any(not getattr(deal, 'm_strInstrumentID', None)
           or getattr(deal, 'm_strInstrumentID') == code
           or str(getattr(deal, 'm_strRemark', '')).startswith(STRATEGY_NAME + '_')
           for deal in deals):
        raise RuntimeError(
            'Existing live-candidate orders found; reconcile before restart: '
            'related or incomplete deal records')
    if context.paper_core._positions(context).get(PROBE_SYMBOL, 0) != 0:
        raise RuntimeError(
            'Existing live-candidate orders found; reconcile before restart: probe holdings remain')
    print('LIVE20_RESTART_CHECK: prior probe orders rejected with zero fills; '
          'no related deals or probe holdings; manual restart permitted; no order sent.',
          'tags:', [order.m_strRemark for order in existing])


def _portfolio_positions(context):
    """Adopt only this portfolio's instruments; fail on ambiguous holding data."""
    allowed = set(EXPECTED_WEIGHTS) | {context.paper_core.CASH_SWEEP_SYMBOL}
    result = {}
    for position in get_trade_detail_data(context.accountID, 'STOCK', 'POSITION'):
        code = getattr(position, 'm_strInstrumentID', None)
        exchange = getattr(position, 'm_strExchangeID', None)
        if (not isinstance(code, str) or not code or code != code.strip()
                or not isinstance(exchange, str) or not exchange or exchange != exchange.strip()):
            raise RuntimeError('Position instrument or exchange invalid; cannot adopt holdings')
        raw_volume = getattr(position, 'm_nVolume', None)
        try:
            volume = int(raw_volume)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError('Position volume invalid; cannot adopt holdings') from exc
        if isinstance(raw_volume, bool) or volume < 0 or volume != raw_volume:
            raise RuntimeError('Position volume invalid; cannot adopt holdings')
        if not volume:
            continue
        symbol = code + '.' + exchange
        if symbol not in allowed:
            raise RuntimeError('Unmanaged holdings cannot be adopted by this portfolio: ' + symbol)
        result[symbol] = result.get(symbol, 0) + volume
    return result


def init(ContextInfo):
    if _paper_state is not None and (
            _paper_state['paper_pending'] is not None or _paper_state['paper_stopped']):
        raise RuntimeError('Previous live runtime requires manual reconciliation before restart')
    _environment_guard(ContextInfo)
    core = _load_experiment20()
    if (core.FIXED_BASELINE_WEIGHTS != EXPECTED_WEIGHTS
            or core.FIXED_CASH_SWEEP_ENABLED
            or core.EQUITY_MOMENTUM_ENABLED or core.FIXED_BASELINE_MARKET_FILTER
            or core.STRATEGY_MODE != 'fixed_baseline'
            or core.REBALANCE_INTERVAL != 5):
        raise RuntimeError('Live candidate requires experiment 20 settings')
    ContextInfo.paper_core = core
    ContextInfo.accountID = core.SIM_ACCOUNT_ID
    if not ContextInfo.accountID:
        raise RuntimeError('Configured live account is empty')
    ContextInfo.set_account(ContextInfo.accountID)
    raw_snapshot = core._account_snapshot
    initial_balance, initial_available = raw_snapshot(ContextInfo)
    capital = LIVE_CAPITAL
    if capital is not None and capital > initial_balance:
        raise RuntimeError('LIVE_CAPITAL must be positive and within account NAV')
    if not EXECUTION_PROBE:
        core._positions = _portfolio_positions
    if EXECUTION_PROBE:
        def probe_positions(context):
            result = {}
            probe_code, probe_exchange = PROBE_SYMBOL.split('.')
            for position in get_trade_detail_data(context.accountID, 'STOCK', 'POSITION'):
                instrument = getattr(position, 'm_strInstrumentID', None)
                if (not isinstance(instrument, str) or not instrument
                        or instrument != instrument.strip()):
                    raise RuntimeError('Position instrument invalid or missing; cannot reconcile probe holdings')
                if instrument != probe_code:
                    continue
                if getattr(position, 'm_strExchangeID', None) != probe_exchange:
                    raise RuntimeError('Probe position exchange missing or unexpected')
                raw_volume = getattr(position, 'm_nVolume', None)
                try:
                    volume = int(raw_volume)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RuntimeError('Probe position volume invalid or missing') from exc
                if isinstance(raw_volume, bool) or volume < 0 or volume != raw_volume:
                    raise RuntimeError('Probe position volume invalid or missing')
                if volume > 0:
                    result[PROBE_SYMBOL] = volume
            return result
        core._positions = probe_positions
    if capital is not None:
        core._account_snapshot = lambda context: _budget_snapshot(
            raw_snapshot, initial_balance, capital, context)
    ContextInfo.set_universe(list(EXPECTED_WEIGHTS) + [core.CASH_SWEEP_SYMBOL])
    ContextInfo.paper_pending = None
    ContextInfo.paper_last_attempt = 0.0
    ContextInfo.paper_last_done_bar = None
    ContextInfo.paper_stopped = False
    ContextInfo.paper_wait_reason = None
    ContextInfo.paper_started_at = time()
    ContextInfo.paper_probe_done = False
    ContextInfo.paper_quote_wait_started_at = None
    ContextInfo.paper_quote_wait_window = None
    # Track a conservative local cash ceiling across asynchronous cache updates.
    ContextInfo.paper_cash_available = core._account_snapshot(ContextInfo)[1]
    ContextInfo.paper_continuation_symbols = set()
    _save_state(ContextInfo)
    try:
        if ENABLE_LIVE_ORDERS or not EXECUTION_PROBE:
            _check_restart_orders(ContextInfo)
        if not EXECUTION_PROBE:
            print('LIVE20_ADOPT_POSITIONS:', core._positions(ContextInfo),
                  'strategy NAV:', core._account_snapshot(ContextInfo)[0],
                  'available cash:', ContextInfo.paper_cash_available,
                  '; existing holdings count toward target weights; trade differences only.')
        _diagnose_orders(ContextInfo, 'startup')
        core._account_snapshot(ContextInfo)
    except Exception:
        ContextInfo.paper_stopped = True
        _save_state(ContextInfo)
        print('LIVE20_STOPPED: initialization checks failed; no order sent.')
        raise
    print('LIVE20_READY:', 'OBSERVE_ONLY' if not ENABLE_LIVE_ORDERS else 'ORDERS_ENABLED',
          'account:', ContextInfo.accountID, 'weights:', EXPECTED_WEIGHTS,
          'uninvested cash target: 40%; no money-ETF sweep; 1-minute execution, tick pricing; callbacks required.')
    print('LIVE20_ACCOUNT_MODE: verify in the QMT UI; code cannot independently prove this is a real account.')
    print('LIVE20_PRICE_SOURCE: unadjusted get_full_tick lastPrice; '
          'execution chart is 1m; current fixed-weight strategy has no daily signal; '
          'chart adjustment is not used:', repr(getattr(ContextInfo, 'dividend_type', None)))
    print('LIVE20_QUOTE_GUARD: maximum age seconds:', MAX_QUOTE_AGE_SECONDS,
          '; stale wait timeout seconds:', QUOTE_WAIT_TIMEOUT_SECONDS,
          '; fresh quotes and callbacks required.')
    print('LIVE20_STANDALONE: experiment 20 targets with embedded execution core; '
          'cash sweep disabled; no external research file read.')
    print('LIVE20_STATE: module-global batch latch; shares per child order:', MAX_ORDER_SHARES,
          '; max child orders per batch:', MAX_BATCH_ORDERS,
          '; position size is NAV * target weight, rounded to 100 shares.')
    print('LIVE20_CASH_LEDGER:', ContextInfo.paper_cash_available,
          '; buys reserve limit value plus fees before API submission; '
          'only confirmed sells replenish local cash; price improvement stays reserved.')
    if capital is None:
        print('LIVE20_BUDGET: ACCOUNT_NAV; current NAV:', initial_balance,
              'available cash:', initial_available,
              '; re-query NAV and available cash on each execution check; '
              'dedicated account only, no other strategies or manual trades.')
    else:
        print('LIVE20_BUDGET: PARTIAL_INITIAL_BUDGET;', capital, 'account NAV:', initial_balance,
              'unallocated cash:', initial_balance - capital,
              '; dedicated account, no deposits/withdrawals or manual trades during run.')
    print('LIVE20_DIAGNOSTICS: order/deal queries and callbacks enabled; '
          'code cannot certify the client trading switch.')
    print('LIVE20_EXECUTION_MODE:', 'ONE_LOT_PROBE' if EXECUTION_PROBE else 'PORTFOLIO',
          'startup wait seconds:', STARTUP_WAIT_SECONDS,
          '; delay is not proof of trading readiness.')


def _wait(context, reason):
    if context.paper_wait_reason != reason:
        print('LIVE20_WAIT:', reason)
        context.paper_wait_reason = reason


def _quote_prices(context, now, requested_symbols=None):
    core = context.paper_core
    symbols = requested_symbols or ([PROBE_SYMBOL] if EXECUTION_PROBE
                                    else list(EXPECTED_WEIGHTS))
    if not EXECUTION_PROBE and requested_symbols is None:
        symbols += [symbol for symbol in core._positions(context) if symbol not in symbols]
    ticks = context.get_full_tick(symbols)
    prices = {}
    for symbol in symbols:
        tick = ticks.get(symbol, {})
        price = core._finite_positive(tick.get('lastPrice'))
        stamp = tick.get('timetag')
        if isinstance(stamp, str):
            quote_time = datetime.strptime(stamp, '%Y%m%d %H:%M:%S')
        elif isinstance(tick.get('time'), (int, float)):
            quote_time = datetime.fromtimestamp(tick['time'] / 1000)
        else:
            raise RuntimeError('Missing tick timestamp for ' + symbol)
        age = (now - quote_time).total_seconds()
        if price is None or age < -5:
            raise RuntimeError('Invalid quote for ' + symbol + ': ' + str(stamp))
        if age > MAX_QUOTE_AGE_SECONDS:
            raise _StaleQuote(
                'stale quote for {}: {}; age {:.1f}s exceeds {}s'
                .format(symbol, quote_time, age, MAX_QUOTE_AGE_SECONDS))
        prices[symbol] = price
    return prices


def _pending_finished(context, orders, positions):
    """Keep the entire batch latched until all children and aggregate positions agree."""
    pending = context.paper_pending
    if not pending:
        return True
    by_tag = {getattr(order, 'm_strRemark', ''): order for order in orders}
    reasons = []
    for tag, item in pending.items():
        elapsed = time() - item['sent_at']
        order = by_tag.get(tag)
        if order is None:
            if elapsed > ORDER_ACK_TIMEOUT_SECONDS:
                _diagnose_orders(context, 'acknowledgement timeout; no retry', orders)
                raise RuntimeError('No order acknowledgement; reconcile batch; will not resubmit: ' + tag)
            reasons.append('awaiting order acknowledgement; will not resubmit: ' + tag)
            continue
        status = int(order.m_nOrderStatus)
        if status in (53, 54, 57):
            raise RuntimeError('Live order cancelled/rejected; reconcile batch manually: '
                               + tag + ' status=' + str(status)
                               + ' details=' + str(_record_summary(order)))
        if status != 56:
            if elapsed > ORDER_FILL_TIMEOUT_SECONDS:
                raise RuntimeError('Fill confirmation timeout; outstanding orders may remain; '
                                   'reconcile manually; no automatic retry: ' + tag)
            reasons.append('order pending or partially filled: ' + tag)
            continue
        if positions.get(item['symbol'], 0) != item['expected_shares']:
            if elapsed > ORDER_FILL_TIMEOUT_SECONDS:
                raise RuntimeError('Fill confirmation timeout; position mismatch; reconcile: ' + tag)
            reasons.append('filled order awaiting position update: ' + tag)
    if reasons:
        _wait(context, 'batch incomplete ({}/{}): {}'.format(len(reasons), len(pending), reasons[0]))
        return False
    if EXECUTION_PROBE:
        deals = get_trade_detail_data(context.accountID, 'STOCK', 'DEAL')
        filled = sum(int(getattr(deal, 'm_nVolume', 0) or 0) for deal in deals
                     if getattr(deal, 'm_strRemark', '') in pending
                     and getattr(deal, 'm_strInstrumentID', '') == PROBE_SYMBOL.split('.')[0])
        if filled != PROBE_SHARES:
            if any(time() - item['sent_at'] > ORDER_FILL_TIMEOUT_SECONDS for item in pending.values()):
                raise RuntimeError('Fill confirmation timeout; probe deal mismatch; reconcile manually')
            _wait(context, 'filled order awaiting matching deal records; will not resubmit')
            return False
    # Sell limits are a conservative proceeds floor; also reserve fees on sales.
    # Never release buy reserves just because a cache reports the old cash amount.
    context.paper_cash_available += sum(
        -item['shares'] * item['limit'] * (1 - context.paper_core.CASH_RESERVE_RATE)
        for item in pending.values() if item['shares'] < 0)
    print('LIVE20_FILL_CONFIRMED:', 'batch tags:', list(pending),
          'local cash ceiling:', context.paper_cash_available)
    context.paper_pending = None
    context.paper_wait_reason = None
    return True


def _limit_price(price, shares):
    return round(price * (1 + (LIVE_PRICE_BUFFER if shares > 0 else -LIVE_PRICE_BUFFER)), 3)


def _plan_portfolio(context, targets, positions, prices, balance, available, sellable):
    """Plan before submitting. Buy funding uses limit prices plus a fee reserve.

    Sells never fund same-pass buys. All outstanding children must reconcile before
    planning again. The local cash ceiling also prevents reusing a stale cash cache.
    """
    core = context.paper_core
    lot = core.LOT_SIZE
    continuing = context.paper_continuation_symbols
    target_shares = {symbol: int(balance * targets['weights'].get(symbol, 0) / price / lot) * lot
                     for symbol, price in prices.items()}
    reductions = []
    reduction_needed = False
    eligible_symbols = set()
    for symbol, current in positions.items():
        target = target_shares[symbol]
        excess = max(0, current - target)
        if not excess:
            continue
        if target > 0 and excess < lot:
            # Carried partial fills may leave odd lots. A sub-lot difference
            # against a nonzero target cannot use our whole-lot reduction path;
            # retain this dust, still value it in exposure, and allow other buys.
            target_shares[symbol] = current
            print('Retain sub-lot reduction:', symbol, 'shares:', excess)
            continue
        if (target > 0 and symbol not in continuing
                and excess * prices[symbol] < balance * core.MIN_TRADE_WEIGHT):
            target_shares[symbol] = current
            continue
        reduction_needed = True
        eligible_symbols.add(symbol)
        quantity = min(excess, sellable.get(symbol, 0))
        if quantity != current:
            quantity = quantity // lot * lot
        if quantity:
            reductions.append((symbol, -quantity))
    if reduction_needed:
        requests = reductions
        phase = 'SELL'
    else:
        requests = []
        for symbol in targets['selected']:
            missing = max(0, target_shares[symbol] - positions.get(symbol, 0))
            if missing and (symbol in continuing
                            or missing * prices[symbol] >= balance * core.MIN_TRADE_WEIGHT):
                requests.append((symbol, missing))
                eligible_symbols.add(symbol)
        required = sum(quantity * _limit_price(prices[symbol], quantity)
                       * (1 + core.CASH_RESERVE_RATE) for symbol, quantity in requests)
        exposure = sum(quantity * prices[symbol] for symbol, quantity in positions.items())
        room = max(0.0, balance * core.MAX_TOTAL_EXPOSURE - exposure)
        requested_exposure = sum(quantity * prices[symbol] for symbol, quantity in requests)
        scale = min(1.0, available / required if required else 1.0,
                    room / requested_exposure if requested_exposure else 1.0)
        # Scale all deficits together instead of letting dictionary order allocate cash.
        requests = [(symbol, int(quantity * scale / lot) * lot) for symbol, quantity in requests]
        requests = [(symbol, quantity) for symbol, quantity in requests if quantity > 0]
        phase = 'BUY'
    # Round robin distributes limited batch slots across every requested ETF.
    remaining = dict(requests)
    children = []
    while any(remaining.values()) and len(children) < MAX_BATCH_ORDERS:
        for symbol, _ in requests:
            quantity = remaining[symbol]
            if not quantity:
                continue
            signed = min(abs(quantity), MAX_ORDER_SHARES) * (1 if quantity > 0 else -1)
            children.append({'symbol': symbol, 'shares': signed,
                             'price': prices[symbol], 'limit': _limit_price(prices[symbol], signed)})
            remaining[symbol] -= signed
            if len(children) == MAX_BATCH_ORDERS:
                break
    required_cash = sum(child['shares'] * child['limit'] * (1 + core.CASH_RESERVE_RATE)
                        for child in children if child['shares'] > 0)
    if required_cash > available + 1e-6:
        raise RuntimeError('Planned batch exceeds strategy available cash; no orders submitted')
    return {'phase': phase, 'orders': children, 'required_cash': required_cash,
            'target_shares': target_shares, 'reductions_pending': reduction_needed,
            'eligible_symbols': eligible_symbols,
            'remaining_shares': {symbol: quantity for symbol, quantity in remaining.items() if quantity}}


def _submit_batch(context, plan, positions):
    if context.paper_pending:
        raise RuntimeError('Cannot submit over an unreconciled batch')
    available = min(context.paper_core._account_snapshot(context)[1], context.paper_cash_available)
    if plan['required_cash'] > available + 1e-6:
        raise _StaleQuote('available cash changed; rebuild batch on next check')
    # Validate all quotes before the first child. Keep planned limits fixed so
    # repricing children cannot silently exceed the shared budget.
    symbols = list(dict.fromkeys(child['symbol'] for child in plan['orders']))
    fresh = _quote_prices(context, datetime.now(), symbols)
    for child in plan['orders']:
        price = fresh[child['symbol']]
        if ((child['shares'] > 0 and price > child['limit'])
                or (child['shares'] < 0 and price < child['limit'])):
            raise _StaleQuote('market moved beyond planned limit; rebuild batch on next check')
    expected = dict(positions)
    for child in plan['orders']:
        symbol = child['symbol']
        expected[symbol] = expected.get(symbol, 0) + child['shares']
    for child in plan['orders']:
        if context.paper_stopped or (_paper_state and _paper_state['paper_stopped']):
            return
        try:
            _submit_one(context, child['symbol'], child['shares'], child['price'],
                        limit=child['limit'], expected_shares=expected[child['symbol']])
        except _OrderSent:
            pass
    # Caps, cash and sellability can all split an already eligible allocation.
    # Keep its tail eligible even if it becomes smaller than MIN_TRADE_WEIGHT.
    deferred = {symbol for symbol in context.paper_continuation_symbols | plan['eligible_symbols']
                if expected.get(symbol, 0) != plan['target_shares'].get(symbol, 0)}
    context.paper_continuation_symbols = set(plan['remaining_shares']) | deferred
    print('LIVE20_BATCH_SUBMITTED:', 'phase:', plan['phase'],
          'children:', len(plan['orders']), 'reserved cash:', plan['required_cash'])


def _submit_one(context, symbol, shares, price, limit=None, expected_shares=None):
    if not ENABLE_LIVE_ORDERS:
        raise RuntimeError('Live order submission disabled')
    _environment_guard(context)
    if abs(shares) > MAX_ORDER_SHARES:
        raise RuntimeError(
            'Live safety limit exceeded: requested {} shares, maximum {} per order; '
            'reduce LIVE_CAPITAL or review execution sizing; no order sent'
            .format(abs(shares), MAX_ORDER_SHARES))
    core = context.paper_core
    before = core._positions(context).get(symbol, 0)
    if limit is None:
        price = _quote_prices(context, datetime.now(), [symbol])[symbol]
        limit = _limit_price(price, shares)
    reserved_cash = shares * limit * (1 + core.CASH_RESERVE_RATE) if shares > 0 else 0.0
    if reserved_cash > context.paper_cash_available + 1e-6:
        raise RuntimeError('Order exceeds local cash ceiling; reconcile before further orders')
    tag = STRATEGY_NAME + '_' + uuid4().hex[:16]
    if context.paper_pending is None:
        context.paper_pending = {}
    context.paper_pending[tag] = {
        'tag': tag, 'symbol': symbol, 'shares': shares, 'limit': limit,
        'expected_shares': before + shares if expected_shares is None else expected_shares,
        'sent_at': time(), 'reserved_cash': reserved_cash,
    }
    context.paper_cash_available = max(0.0, context.paper_cash_available - reserved_cash)
    # ContextInfo is rolled back on intrabar ticks; the module latch is authoritative.
    _save_state(context)
    result = passorder(23 if shares > 0 else 24, 1101, context.accountID,
                       symbol, 11, limit, abs(int(shares)), STRATEGY_NAME, 2, tag, context)
    if isinstance(result, (int, float)) and result < 0:
        raise RuntimeError('Live order API rejected submission: ' + tag)
    print('LIVE20_SUBMITTED_NOT_FILLED:', symbol, shares, limit, tag)
    raise _OrderSent()


def handlebar(ContextInfo):
    if not _callback_lock.acquire(False):
        return
    try:
        _restore_state(ContextInfo)
        if ContextInfo.paper_stopped:
            return
        try:
            _handlebar(ContextInfo)
        except _OrderSent:
            return
        except _StaleQuote as exc:
            _wait(ContextInfo, '{}; awaiting fresh tick; no order sent'.format(exc))
        except Exception:
            ContextInfo.paper_stopped = True
            print('LIVE20_STOPPED: error; no further orders until reviewed and restarted.')
            raise
        finally:
            _save_state(ContextInfo)
    finally:
        _callback_lock.release()


def orderError_callback(ContextInfo, orderArgs, errMsg):
    if _paper_state is not None:
        _paper_state['paper_stopped'] = True
    ContextInfo.paper_stopped = True
    print('LIVE20_ORDER_ERROR:', str(errMsg))
    print('LIVE20_ORDER_ERROR_ARGS:', _record_summary(orderArgs))
    print('LIVE20_STOPPED: order error; reconcile orders and positions before restart.')


def order_callback(ContextInfo, orderInfo):
    print('LIVE20_ORDER_CALLBACK:', _record_summary(orderInfo))


def deal_callback(ContextInfo, dealInfo):
    print('LIVE20_DEAL_CALLBACK:', _record_summary(dealInfo))


def _handlebar(context):
    _environment_guard(context)
    if not context.is_last_bar():
        _wait(context, 'historical bar replay; no orders')
        return
    now = datetime.now()
    clock = now.strftime('%H%M%S')
    if now.weekday() >= 5 or not ('093500' <= clock <= '113000'
                               or '130000' <= clock <= '145500'):
        context.paper_quote_wait_started_at = None
        context.paper_quote_wait_window = None
        _wait(context, 'outside trading window')
        return
    stamp = datetime.fromtimestamp(context.get_bar_timetag(int(context.barpos)) / 1000)
    if stamp.date() != now.date():
        _wait(context, 'latest execution bar is not from today; no orders')
        return
    if time() - context.paper_started_at < STARTUP_WAIT_SECONDS:
        _wait(context, 'startup observation delay; verify client trading mode before submission')
        return
    if time() - context.paper_last_attempt < 30:
        return
    context.paper_last_attempt = time()
    core = context.paper_core
    balance, available = core._account_snapshot(context)
    positions = core._positions(context)
    unmanaged = set(positions) - set(EXPECTED_WEIGHTS) - {core.CASH_SWEEP_SYMBOL}
    if unmanaged and not EXECUTION_PROBE:
        raise RuntimeError('Unmanaged ETF holdings in account: ' + ','.join(sorted(unmanaged)))
    orders = get_trade_detail_data(context.accountID, 'STOCK', 'ORDER')
    had_pending = context.paper_pending is not None
    if not _pending_finished(context, orders, positions):
        return
    # Confirmation may have credited sell proceeds to the local ceiling.
    if had_pending:
        balance, available = core._account_snapshot(context)
    available = min(available, context.paper_cash_available)
    if EXECUTION_PROBE and had_pending:
        context.paper_probe_done = True
        print('LIVE20_PROBE_COMPLETE: order filled, matching deal and position confirmed; '
              'no portfolio orders, no automatic sell.')
    if EXECUTION_PROBE and context.paper_probe_done:
        return
    if any(int(order.m_nOrderStatus) not in (53, 54, 56, 57) for order in orders):
        _wait(context, 'account has unfinished orders')
        return
    bar = int(context.barpos)
    if (context.paper_last_done_bar is not None
            and bar - context.paper_last_done_bar < core.REBALANCE_INTERVAL):
        _wait(context, 'five trading-bar rebalance not due')
        return
    try:
        prices = _quote_prices(context, now)
    except _StaleQuote as exc:
        window = (now.date(), clock < '120000')
        if (context.paper_quote_wait_started_at is None
                or context.paper_quote_wait_window != window):
            context.paper_quote_wait_started_at = time()
            context.paper_quote_wait_window = window
        waited = time() - context.paper_quote_wait_started_at
        if waited >= QUOTE_WAIT_TIMEOUT_SECONDS:
            raise RuntimeError(
                'Quote refresh timeout after {:.0f}s; check market data connection; '
                'no order sent: {}'.format(waited, exc)) from exc
        _wait(context, '{}; awaiting fresh tick; no order sent; waited {:.0f}s'
              .format(exc, waited))
        return
    if context.paper_quote_wait_started_at is not None:
        print('LIVE20_QUOTE_RECOVERED: all required quotes are fresh; resuming checks.')
        context.paper_quote_wait_started_at = None
        context.paper_quote_wait_window = None
        context.paper_wait_reason = None
    if EXECUTION_PROBE:
        print('LIVE20_PROBE:', PROBE_SYMBOL, 'buy shares:', PROBE_SHARES,
              'price:', prices[PROBE_SYMBOL], 'existing shares:', positions.get(PROBE_SYMBOL, 0))
        if not ENABLE_LIVE_ORDERS:
            print('LIVE20_OBSERVE_ONLY: one-lot probe; no order sent')
            return
        required = PROBE_SHARES * prices[PROBE_SYMBOL] * (
            1 + core.SIM_PRICE_BUFFER) * (1 + core.CASH_RESERVE_RATE)
        if available < required:
            raise RuntimeError('Insufficient strategy available cash for one-lot probe')
        _submit_one(context, PROBE_SYMBOL, PROBE_SHARES, prices[PROBE_SYMBOL])
    targets = core.apply_cash_sweep(core.fixed_baseline_targets(), enabled=False)
    print('LIVE20_SNAPSHOT:', 'balance:', balance, 'available:', available,
          'positions:', positions, 'quotes:', prices, 'weights:', targets['weights'])
    plan = _plan_portfolio(context, targets, positions, prices, balance, available,
                           core._sellable_positions(context))
    print('LIVE20_BATCH_PLAN:', 'phase:', plan['phase'], 'target shares:', plan['target_shares'],
          'required cash:', plan['required_cash'], 'available:', available,
          'children:', plan['orders'], 'later batches:', plan['remaining_shares'])
    if not ENABLE_LIVE_ORDERS:
        print('LIVE20_OBSERVE_ONLY: batch plan above; no orders sent')
        return
    if plan['orders']:
        _submit_batch(context, plan, positions)
        return
    if plan['reductions_pending']:
        _wait(context, 'reductions not confirmed or holdings not sellable; buys deferred')
        return
    context.paper_continuation_symbols = {
        symbol for symbol in context.paper_continuation_symbols
        if positions.get(symbol, 0) != plan['target_shares'].get(symbol, 0)}
    context.paper_last_done_bar = bar
    print('LIVE20_NO_MORE_EXECUTABLE_ORDERS:', now.strftime('%Y%m%d'))
