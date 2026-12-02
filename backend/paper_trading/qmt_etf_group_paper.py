# coding:gbk
"""Standalone QMT grouped ETF rotation paper-trading strategy."""

import hashlib
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import time
from uuid import uuid4


# Edit the universe and budgets to match the research question. These are
# research defaults, not user-confirmed portfolio recommendations.
ETF_GROUPS = {
    'equity': (
        '510300.SH',
        '510500.SH',
        '588000.SH',
        '510050.SH',
        '510880.SH',
        '512890.SH',
        '512100.SH',
        '512880.SH',
        '512010.SH',
        '512660.SH',
        '515050.SH',
        '510180.SH',
        '510210.SH',
        '510310.SH',
        '510330.SH',
        '510580.SH',
        '512500.SH',
        '560010.SH',
        '563360.SH',
        '512050.SH',
        '159915.SZ',
        '159919.SZ',
        '159922.SZ',
        '159949.SZ',
        '159952.SZ',
        '159967.SZ',
        '159977.SZ',
        '159845.SZ',
        '159633.SZ',
        '159629.SZ',
        '159338.SZ',
        '159352.SZ',
        '159361.SZ',
        '159901.SZ',
        '159531.SZ',
        '563300.SH',
        '562660.SH',
        '588050.SH',
        '588080.SH',
        '588060.SH',
        '588220.SH',
        '588800.SH',
        '588200.SH',
        '588170.SH',
        '588710.SH',
        '512000.SH',
        '512070.SH',
        '512170.SH',
        '512400.SH',
        '512480.SH',
        '512690.SH',
        '512710.SH',
        '512760.SH',
        '512800.SH',
        '512980.SH',
        '515080.SH',
        '515180.SH',
        '515220.SH',
        '515450.SH',
        '515880.SH',
        '563020.SH',
        '159201.SZ',
        '159232.SZ',
        '159263.SZ',
        '159530.SZ',
        '159516.SZ',
        '159558.SZ',
        '159611.SZ',
        '159755.SZ',
        '159781.SZ',
        '159783.SZ',
        '159819.SZ',
        '159852.SZ',
        '159865.SZ',
        '159869.SZ',
        '159870.SZ',
        '159928.SZ',
        '159992.SZ',
        '159995.SZ',
        '515120.SH',
        '515790.SH',
    ),
    'bond': (
        '511010.SH',
        '511060.SH',
        '511030.SH',
        '511260.SH',
        '511090.SH',
        '511020.SH',
        '511100.SH',
        '511130.SH',
        '511220.SH',
        '511270.SH',
        '511360.SH',
        '511520.SH',
        '159650.SZ',
        '159972.SZ',
    ),
    'commodity': (
        '518880.SH',
        '518800.SH',
        '518850.SH',
        '159934.SZ',
        '159937.SZ',
    ),
}
GROUP_BUDGETS = {
    'equity': 0.20,
    'bond': 0.20,
    'commodity': 0.20,
}

SHORT_WINDOW = 10
MOMENTUM_WINDOW = 60
TREND_WINDOW = 120
VOLATILITY_WINDOW = 20
HOLDINGS_PER_GROUP = 2
REBALANCE_DAYS = 5
TARGET_VOLATILITY = 0.15
MAX_ASSET_VOLATILITY = 0.45
SHRINKAGE = 0.25
REBALANCE_OFFSET = 0

# Fallback used only when QMT does not expose its chart adjustment setting.
PRICE_BASIS = 'none'
PRICE_BASES = ('none', 'front', 'back', 'front_ratio', 'back_ratio')
BACKTEST_ACCOUNT = 'testS'
LOT_SIZE = 100
CASH_RESERVE_RATE = 0.005

ETF_UNIVERSE = tuple(
    symbol for group_symbols in ETF_GROUPS.values() for symbol in group_symbols
)
SYMBOL_TO_GROUP = {
    symbol: group
    for group, group_symbols in ETF_GROUPS.items()
    for symbol in group_symbols
}
HISTORY_COUNT = TREND_WINDOW + 1


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _validate_config():
    if len(set(ETF_UNIVERSE)) != len(ETF_UNIVERSE) or not ETF_UNIVERSE:
        raise ValueError('ETF symbols must be nonempty and unique')
    if set(GROUP_BUDGETS) != set(ETF_GROUPS):
        raise ValueError('Provide exactly one group budget for every ETF group')
    if any(not math.isfinite(float(value)) or not 0 <= float(value) <= 1
           for value in GROUP_BUDGETS.values()):
        raise ValueError('Group budgets must be finite values in [0, 1]')
    if sum(GROUP_BUDGETS.values()) > 1 + 1e-9:
        raise ValueError('Group budgets exceed 100% of account equity')
    integer_settings = (
        SHORT_WINDOW, MOMENTUM_WINDOW, TREND_WINDOW, VOLATILITY_WINDOW,
        HOLDINGS_PER_GROUP, REBALANCE_DAYS,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1
           for value in integer_settings):
        raise ValueError('Windows, holdings, and rebalance days must be positive integers')
    if (isinstance(REBALANCE_OFFSET, bool)
            or not isinstance(REBALANCE_OFFSET, int) or REBALANCE_OFFSET < 0):
        raise ValueError('REBALANCE_OFFSET must be a nonnegative integer')
    if (SHORT_WINDOW >= MOMENTUM_WINDOW or MOMENTUM_WINDOW >= TREND_WINDOW
            or VOLATILITY_WINDOW > MOMENTUM_WINDOW):
        raise ValueError('Invalid strategy windows, holdings count, or rebalance interval')
    if (not math.isfinite(TARGET_VOLATILITY) or TARGET_VOLATILITY < 0
            or not math.isfinite(MAX_ASSET_VOLATILITY)
            or MAX_ASSET_VOLATILITY <= 0
            or not math.isfinite(SHRINKAGE) or not 0 <= SHRINKAGE <= 1):
        raise ValueError('Invalid volatility or shrinkage configuration')
    if PRICE_BASIS not in PRICE_BASES:
        raise ValueError('Invalid fallback PRICE_BASIS')
    if LOT_SIZE < 1 or not 0 <= CASH_RESERVE_RATE < 1:
        raise ValueError('Invalid lot size or cash reserve')


def calculate_targets(completed_closes):
    """Return targets using completed daily closes only; no QMT API is used."""
    _validate_config()
    targets = {symbol: 0.0 for symbol in ETF_UNIVERSE}
    details = {}
    candidates_by_group = {group: [] for group in ETF_GROUPS}

    required = max(
        SHORT_WINDOW + 1,
        MOMENTUM_WINDOW + 1,
        TREND_WINDOW,
        VOLATILITY_WINDOW + 1,
    )
    symbol_order = {symbol: index for index, symbol in enumerate(ETF_UNIVERSE)}
    for symbol in ETF_UNIVERSE:
        raw_values = completed_closes.get(symbol, [])
        if raw_values is None or len(raw_values) < required:
            details[symbol] = {'eligible': False, 'reason': 'insufficient_history'}
            continue
        prices = [_positive(value) for value in raw_values]
        if any(value is None for value in prices):
            details[symbol] = {'eligible': False, 'reason': 'invalid_price_history'}
            continue

        latest = prices[-1]
        short_momentum = latest / prices[-1 - SHORT_WINDOW] - 1
        momentum = latest / prices[-1 - MOMENTUM_WINDOW] - 1
        trend_prices = prices[-TREND_WINDOW:]
        trend_mean = sum(trend_prices) / TREND_WINDOW
        volatility_prices = prices[-VOLATILITY_WINDOW - 1:]
        daily_returns = [
            volatility_prices[index] / volatility_prices[index - 1] - 1
            for index in range(1, len(volatility_prices))
        ]
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) \
            / len(daily_returns)
        annualized_volatility = math.sqrt(max(0.0, variance) * 252)

        if short_momentum <= 0 or momentum <= 0:
            reason = 'nonpositive_momentum'
        elif latest <= trend_mean:
            reason = 'below_trend'
        elif (annualized_volatility <= 1e-8
              or annualized_volatility > MAX_ASSET_VOLATILITY):
            reason = 'volatility_out_of_range'
        else:
            reason = 'not_selected'

        signal = {
            'symbol': symbol,
            'group': SYMBOL_TO_GROUP[symbol],
            'short_momentum': short_momentum,
            'momentum': momentum,
            'annualized_volatility': annualized_volatility,
            'trend_mean': trend_mean,
            'score': None,
            'eligible': reason == 'not_selected',
            'selected': False,
            'target_weight': 0.0,
            'reason': reason,
        }
        if signal['eligible']:
            signal['score'] = (
                0.4 * short_momentum + 0.6 * momentum
            ) / max(annualized_volatility, 0.03)
            candidates_by_group[signal['group']].append(signal)
        details[symbol] = signal

    selected_symbols = []
    for group, candidates in candidates_by_group.items():
        budget = float(GROUP_BUDGETS[group])
        if budget <= 0 or not candidates:
            continue
        candidates.sort(
            key=lambda item: (-item['score'], symbol_order[item['symbol']])
        )
        selected = candidates[:HOLDINGS_PER_GROUP]
        inverse_volatility = [
            1 / max(item['annualized_volatility'], 0.03) for item in selected
        ]
        inverse_total = sum(inverse_volatility)
        equal_weight = 1 / len(selected)
        allocations = [
            (1 - SHRINKAGE) * inverse / inverse_total
            + SHRINKAGE * equal_weight
            for inverse in inverse_volatility
        ]
        conservative_volatility = sum(
            allocation * item['annualized_volatility']
            for allocation, item in zip(allocations, selected)
        )
        exposure = min(
            TARGET_VOLATILITY / conservative_volatility, 1.0,
        ) if conservative_volatility > 0 else 0.0
        for allocation, item in zip(allocations, selected):
            weight = allocation * exposure * budget
            signal = item
            signal['selected'] = True
            signal['target_weight'] = weight
            signal['reason'] = 'selected'
            targets[signal['symbol']] = weight
            selected_symbols.append(signal['symbol'])

    invested = sum(targets.values())
    if not math.isfinite(invested) or invested > 1 + 1e-6:
        raise RuntimeError('Calculated target weights exceed account equity')
    return {
        'weights': targets,
        'cash_weight': max(0.0, 1.0 - invested),
        'selected': selected_symbols,
        'details': details,
    }


PAPER_CLIENT_ROOT = 'E:\\\u4e2d\u6cf0qmt\u4fe1\u521b\u6a21\u62df\u4ea4\u6613\u7aef'
PAPER_ACCOUNT_ID = ''
ENABLE_PAPER_ORDERS = True
PAPER_LOCK_FILE = 'E:\\\u91cf\u5316\\stock\\backend\\paper_trading\\etf_group_paper.lock'
PAPER_STATE_FILE = 'E:\\\u91cf\u5316\\stock\\backend\\paper_trading\\etf_group_paper_state.json'
SIGNAL_PRICE_BASIS = 'front_ratio'
# Empty anchors the five-day cycle to the first live trading day.
REBALANCE_ANCHOR_DATE = ''
REFERENCE_INDEX = '000300.SH'
MIN_HISTORY_READY = 80
MAX_QUOTE_AGE_SECONDS = 10
MAX_BAR_AGE_SECONDS = 180
QUOTE_WAIT_TIMEOUT_SECONDS = 300
STARTUP_WAIT_SECONDS = 60
MAX_ORDER_SHARES = 100000
ORDER_ACK_TIMEOUT_SECONDS = 120
ORDER_FILL_TIMEOUT_SECONDS = 300
PRICE_BUFFER = 0.003
MIN_FEE_RESERVE = 5.0
STRATEGY_NAME = 'etf100paper'
_paper_state = None
_callback_lock = Lock()


class _StaleQuote(RuntimeError):
    pass


def _resolve_paper_account():
    selected = globals().get('account')
    if selected is not None and selected != '':
        if not isinstance(selected, str) or not selected.strip() \
                or selected != selected.strip() or selected.lower() == 'none':
            raise RuntimeError('QMT selected account must be a non-empty account ID string')
        if PAPER_ACCOUNT_ID and PAPER_ACCOUNT_ID != selected:
            raise RuntimeError('QMT selected account does not match PAPER_ACCOUNT_ID')
        return selected
    if not isinstance(PAPER_ACCOUNT_ID, str) or not PAPER_ACCOUNT_ID.strip() \
            or PAPER_ACCOUNT_ID != PAPER_ACCOUNT_ID.strip() \
            or PAPER_ACCOUNT_ID.lower() == 'none':
        raise RuntimeError('Select a paper account in QMT or set PAPER_ACCOUNT_ID')
    return PAPER_ACCOUNT_ID


def _paper_guard(context):
    if (bool(getattr(context, 'do_back_test', False))
            or getattr(context, 'trade_mode', None) == 'backtest'):
        raise RuntimeError('Paper entry refuses backtests')
    period = getattr(context, 'period', None)
    if period != '1m':
        raise RuntimeError(
            'Paper entry requires a 1-minute chart (1m); current period={!r}. '
            'Select 1-minute in QMT Strategy/Model Trading.'.format(period))
    if type(ENABLE_PAPER_ORDERS) is not bool:
        raise RuntimeError('ENABLE_PAPER_ORDERS must be boolean')
    account_id = _resolve_paper_account()
    root = os.path.normcase(os.path.realpath(PAPER_CLIENT_ROOT))
    for candidate in (sys.executable, sys.prefix):
        path = os.path.normcase(os.path.realpath(candidate))
        try:
            if os.path.commonpath((root, path)) == root:
                break
        except ValueError:
            continue
    else:
        raise RuntimeError('Refusing to run outside the configured paper client')
    if SIGNAL_PRICE_BASIS not in PRICE_BASES:
        raise RuntimeError('Unsupported signal price basis')
    if type(MIN_HISTORY_READY) is not int or not 1 <= MIN_HISTORY_READY <= len(ETF_UNIVERSE):
        raise RuntimeError('Invalid minimum history coverage')
    if (type(MAX_ORDER_SHARES) is not int or MAX_ORDER_SHARES < LOT_SIZE
            or MAX_ORDER_SHARES % LOT_SIZE):
        raise RuntimeError('Invalid per-order share limit')
    if (isinstance(PRICE_BUFFER, bool) or not isinstance(PRICE_BUFFER, (int, float))
            or not math.isfinite(PRICE_BUFFER) or not 0 <= PRICE_BUFFER <= 0.02):
        raise RuntimeError('Invalid price buffer')
    if (isinstance(MIN_FEE_RESERVE, bool)
            or not isinstance(MIN_FEE_RESERVE, (int, float))
            or not math.isfinite(MIN_FEE_RESERVE) or MIN_FEE_RESERVE < 0):
        raise RuntimeError('Invalid minimum fee reserve')
    timing = (MAX_QUOTE_AGE_SECONDS, MAX_BAR_AGE_SECONDS, QUOTE_WAIT_TIMEOUT_SECONDS,
              STARTUP_WAIT_SECONDS, ORDER_ACK_TIMEOUT_SECONDS, ORDER_FILL_TIMEOUT_SECONDS)
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) or value < 0 for value in timing):
        raise RuntimeError('Invalid paper timing configuration')
    if not os.path.isabs(PAPER_LOCK_FILE) or not os.path.isabs(PAPER_STATE_FILE):
        raise RuntimeError('Paper lock and state paths must be absolute')
    if os.path.normcase(os.path.abspath(PAPER_LOCK_FILE)) == \
            os.path.normcase(os.path.abspath(PAPER_STATE_FILE)):
        raise RuntimeError('Paper lock and state paths must differ')
    if not isinstance(REBALANCE_ANCHOR_DATE, str):
        raise RuntimeError('Invalid rebalance anchor date')
    if REBALANCE_ANCHOR_DATE:
        try:
            parsed = datetime.strptime(REBALANCE_ANCHOR_DATE, '%Y%m%d')
            if parsed.strftime('%Y%m%d') != REBALANCE_ANCHOR_DATE:
                raise ValueError('invalid date format')
        except (TypeError, ValueError) as exc:
            raise RuntimeError('Invalid rebalance anchor date') from exc
    return account_id


def _records(context, kind):
    records = get_trade_detail_data(context.accountID, 'STOCK', kind)
    if records is None:
        raise RuntimeError('QMT returned no ' + kind + ' response')
    return records


def _record_summary(record):
    fields = (
        'm_strInstrumentID', 'm_strExchangeID', 'm_strRemark',
        'm_nOrderStatus', 'm_strStatusMsg', 'm_nVolumeTotalOriginal',
        'm_nVolumeTraded', 'm_nVolume', 'm_strOrderSysID',
        'm_strCancelInfo', 'm_strErrorMsg', 'm_nErrorID',
        'm_nTaskId', 'm_dLimitPrice', 'm_dPrice',
    )
    return {name: getattr(record, name) for name in fields if hasattr(record, name)}


def _account(context):
    accounts = _records(context, 'ACCOUNT')
    if len(accounts) != 1:
        raise RuntimeError('Expected exactly one account snapshot')
    balance = _positive(getattr(accounts[0], 'm_dBalance', None))
    try:
        available = float(accounts[0].m_dAvailable)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError('Invalid account available cash') from exc
    if balance is None or not math.isfinite(available) or available < 0:
        raise RuntimeError('Invalid account balance or available cash')
    return balance, available


def _positions(context):
    positions = {}
    sellable = {}
    for position in _records(context, 'POSITION'):
        symbol = str(position.m_strInstrumentID) + '.' + str(position.m_strExchangeID)
        raw = getattr(position, 'm_nVolume', None)
        raw_sellable = getattr(position, 'm_nCanUseVolume', None)
        try:
            shares = int(raw)
            can_sell = int(raw_sellable)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError('Invalid position quantities: ' + symbol) from exc
        if (isinstance(raw, bool) or isinstance(raw_sellable, bool)
                or shares != raw or can_sell != raw_sellable
                or shares < 0 or can_sell < 0 or can_sell > shares):
            raise RuntimeError('Invalid position quantities: ' + symbol)
        if shares:
            if symbol not in SYMBOL_TO_GROUP or symbol in positions:
                raise RuntimeError('Unmanaged or duplicate position: ' + symbol)
            positions[symbol] = shares
            sellable[symbol] = can_sell
    return positions, sellable


def _orders(context):
    orders = _records(context, 'ORDER')
    for order in orders:
        status = getattr(order, 'm_nOrderStatus', None)
        if status not in (53, 54, 56, 57):
            raise RuntimeError('Account has unfinished or unknown orders; reconcile first')
    return orders


def _strategy_fingerprint():
    settings = {
        'groups': ETF_GROUPS, 'budgets': GROUP_BUDGETS,
        'windows': [SHORT_WINDOW, MOMENTUM_WINDOW, TREND_WINDOW, VOLATILITY_WINDOW],
        'holdings': HOLDINGS_PER_GROUP, 'rebalance_days': REBALANCE_DAYS,
        'target_volatility': TARGET_VOLATILITY, 'max_volatility': MAX_ASSET_VOLATILITY,
        'shrinkage': SHRINKAGE, 'signal_basis': SIGNAL_PRICE_BASIS,
        'reference_index': REFERENCE_INDEX, 'lot_size': LOT_SIZE,
    }
    return hashlib.sha256(json.dumps(
        settings, sort_keys=True, separators=(',', ':'), allow_nan=False,
    ).encode('ascii')).hexdigest()


def _valid_date(value):
    if not isinstance(value, str) or len(value) != 8 or not value.isdigit():
        return False
    try:
        return datetime.strptime(value, '%Y%m%d').strftime('%Y%m%d') == value
    except ValueError:
        return False


def _validate_journal(journal, account_id):
    if not isinstance(journal, dict) or set(journal) != {
            'version', 'account_fingerprint', 'strategy_fingerprint', 'anchor_date',
            'last_signal_day', 'active_plan', 'cash_cap'}:
        raise RuntimeError('Invalid paper state; reconcile before restart')
    account_hash = hashlib.sha256(account_id.encode('utf-8')).hexdigest()
    if (journal['version'] != 1 or journal['account_fingerprint'] != account_hash
            or journal['strategy_fingerprint'] != _strategy_fingerprint()):
        raise RuntimeError('Paper state account or strategy settings changed; reconcile first')
    anchor = journal['anchor_date']
    last_signal = journal['last_signal_day']
    if (anchor is not None and not _valid_date(anchor)) or (
            last_signal is not None and not _valid_date(last_signal)):
        raise RuntimeError('Invalid dates in paper state')
    if (last_signal and (not anchor or last_signal < anchor)) or (
            REBALANCE_ANCHOR_DATE and anchor and REBALANCE_ANCHOR_DATE != anchor):
        raise RuntimeError('Paper state rebalance phase is inconsistent')
    cash_cap = journal['cash_cap']
    if cash_cap is not None and (
            isinstance(cash_cap, bool) or not isinstance(cash_cap, (int, float))
            or not math.isfinite(cash_cap) or cash_cap < 0):
        raise RuntimeError('Invalid cash ceiling in paper state')
    plan = journal['active_plan']
    if plan is None:
        return
    if not isinstance(plan, dict) or set(plan) != {
            'signal_day', 'previous_day', 'selected', 'weights', 'target_shares'}:
        raise RuntimeError('Invalid active paper plan')
    if (plan['signal_day'] != last_signal or not _valid_date(plan['previous_day'])
            or plan['previous_day'] >= plan['signal_day']):
        raise RuntimeError('Invalid active plan dates')
    selected, weights, target_shares = (
        plan['selected'], plan['weights'], plan['target_shares'])
    if (not isinstance(selected, list) or not isinstance(weights, dict)
            or not isinstance(target_shares, dict)
            or len(selected) != len(set(selected))
            or any(symbol not in SYMBOL_TO_GROUP for symbol in selected)
            or set(weights) != set(selected) or not set(selected).issubset(target_shares)):
        raise RuntimeError('Invalid active plan symbols')
    group_counts = {group: 0 for group in ETF_GROUPS}
    group_weights = {group: 0.0 for group in ETF_GROUPS}
    for symbol in selected:
        weight = weights[symbol]
        if (isinstance(weight, bool) or not isinstance(weight, (int, float))
                or not math.isfinite(weight) or weight <= 0):
            raise RuntimeError('Invalid active plan weight: ' + symbol)
        group = SYMBOL_TO_GROUP[symbol]
        group_counts[group] += 1
        group_weights[group] += weight
    if any(group_counts[group] > HOLDINGS_PER_GROUP
           or group_weights[group] > GROUP_BUDGETS[group] + 1e-9
           for group in ETF_GROUPS):
        raise RuntimeError('Active plan exceeds group limits')
    for symbol, shares in target_shares.items():
        if (symbol not in SYMBOL_TO_GROUP or type(shares) is not int
                or shares < 0 or shares % LOT_SIZE
                or (symbol not in weights and shares)):
            raise RuntimeError('Invalid active plan shares: ' + str(symbol))


def _read_journal(account_id):
    if os.path.exists(PAPER_STATE_FILE):
        with open(PAPER_STATE_FILE, 'r', encoding='utf-8') as stream:
            journal = json.load(stream)
        _validate_journal(journal, account_id)
        return journal
    return {
        'version': 1,
        'account_fingerprint': hashlib.sha256(account_id.encode('utf-8')).hexdigest(),
        'strategy_fingerprint': _strategy_fingerprint(),
        'anchor_date': None, 'last_signal_day': None, 'active_plan': None,
        'cash_cap': None,
    }


def _save_journal(journal, account_id):
    _validate_journal(journal, account_id)
    if not ENABLE_PAPER_ORDERS:
        return
    temporary = PAPER_STATE_FILE + '.' + uuid4().hex + '.tmp'
    try:
        with open(temporary, 'x', encoding='utf-8') as stream:
            json.dump(journal, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, PAPER_STATE_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _calendar(context, today, anchor_date):
    if not _valid_date(today) or not _valid_date(anchor_date) or anchor_date > today:
        raise RuntimeError('Invalid reference calendar date or anchor')
    anchor = datetime.strptime(anchor_date, '%Y%m%d')
    start = (anchor - timedelta(days=30)).strftime('%Y%m%d')
    data = context.get_market_data_ex(
        fields=['close'], stock_code=[REFERENCE_INDEX], period='1d',
        start_time=start, end_time=today + '235959', count=-1,
        dividend_type='none', fill_data=False, subscribe=True,
    )
    if not isinstance(data, dict):
        raise RuntimeError('Invalid reference calendar response')
    frame = data.get(REFERENCE_INDEX)
    if frame is None or getattr(frame, 'empty', True):
        raise _StaleQuote('Reference daily bars unavailable')
    if 'close' not in frame.columns:
        raise RuntimeError('Reference daily bars lack close')
    dates = [str(value)[:8] for value in frame.index]
    if (any(len(date) != 8 or not date.isdigit() or date > today for date in dates)
            or dates != sorted(set(dates))):
        raise RuntimeError('Invalid or future reference daily bars')
    if any(_positive(value) is None for value in frame['close']):
        raise RuntimeError('Reference daily bars contain missing prices')
    if dates[-1] != today:
        raise _StaleQuote('Reference index current daily bar unavailable')
    if len(dates) < 2 or anchor_date not in dates or dates.index(anchor_date) == 0:
        raise RuntimeError('Reference calendar incomplete or anchor unavailable')
    return dates[-2], (len(dates) - 1 - dates.index(anchor_date)) % REBALANCE_DAYS == 0


def _completed_history(context, previous_day):
    data = context.get_market_data_ex(
        fields=['close'], stock_code=list(ETF_UNIVERSE), period='1d',
        start_time='', end_time=previous_day + '235959',
        count=HISTORY_COUNT - 1, dividend_type=SIGNAL_PRICE_BASIS,
        fill_data=False, subscribe=False,
    )
    if not isinstance(data, dict):
        raise RuntimeError('Invalid history response')
    histories = {}
    for symbol in ETF_UNIVERSE:
        frame = data.get(symbol)
        if frame is None or getattr(frame, 'empty', True):
            histories[symbol] = []
            continue
        if 'close' not in frame.columns:
            raise RuntimeError('History missing close: ' + symbol)
        dates = [str(value)[:8] for value in frame.index]
        if (any(len(date) != 8 or not date.isdigit() or date > previous_day
                for date in dates) or dates != sorted(set(dates))):
            raise RuntimeError('Invalid or future history: ' + symbol)
        histories[symbol] = list(frame['close']) if dates[-1] == previous_day else []
    return histories


def _quotes(context, symbols):
    if not symbols:
        return {}
    subscriptions = _paper_state['quote_subscriptions']
    for symbol in symbols:
        if symbol in subscriptions:
            continue
        subscription = context.subscribe_quote(symbol, period='tick', dividend_type='none')
        if isinstance(subscription, bool) or not isinstance(subscription, int):
            raise RuntimeError('Invalid tick subscription response: ' + symbol)
        if subscription < 0:
            raise _StaleQuote('Tick subscription failed: ' + symbol)
        subscriptions[symbol] = subscription
    ticks = context.get_full_tick(symbols)
    if not isinstance(ticks, dict):
        raise RuntimeError('Invalid realtime quote response')
    now = datetime.now(timezone(timedelta(hours=8)))
    prices = {}
    for symbol in symbols:
        tick = ticks.get(symbol)
        if not isinstance(tick, dict):
            raise _StaleQuote('Missing realtime quote: ' + symbol)
        if tick.get('openInt') in (1, 16):
            raise _StaleQuote('Suspended or volatility-interrupted: ' + symbol)
        price = _positive(tick.get('lastPrice'))
        stamp = tick.get('timetag')
        try:
            if isinstance(stamp, str):
                quote_time = datetime.strptime(stamp, '%Y%m%d %H:%M:%S').replace(
                    tzinfo=timezone(timedelta(hours=8)))
            else:
                quote_time = datetime.fromtimestamp(
                    float(tick['time']) / 1000, timezone(timedelta(hours=8)))
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise _StaleQuote('Missing or invalid quote timestamp: ' + symbol) from exc
        age = (now - quote_time).total_seconds()
        if price is None or age < -5 or age > MAX_QUOTE_AGE_SECONDS:
            raise _StaleQuote('Invalid or stale realtime quote: ' + symbol)
        prices[symbol] = price
    return prices


def _acquire_order_lock():
    token = uuid4().hex
    try:
        descriptor = os.open(PAPER_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError('Paper lock exists; stop and reconcile before restart') from exc
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(token)
        stream.flush()
        os.fsync(stream.fileno())
    return token


def _owns_order_lock(token):
    try:
        with open(PAPER_LOCK_FILE, 'r') as stream:
            return bool(token) and stream.read() == token
    except FileNotFoundError:
        return False


def _release_order_lock(token):
    if not _owns_order_lock(token):
        raise RuntimeError('Paper lock ownership lost; reconcile manually')
    os.unlink(PAPER_LOCK_FILE)


def init(ContextInfo):
    global _paper_state
    account_id = _paper_guard(ContextInfo)
    _validate_config()
    if _paper_state is not None:
        raise RuntimeError('Paper session already initialized; stop and reconcile')
    if os.path.exists(PAPER_LOCK_FILE):
        raise RuntimeError('Paper lock exists; stop and reconcile before restart')
    ContextInfo.accountID = account_id
    ContextInfo.set_account(account_id)
    ContextInfo.set_universe(list(ETF_UNIVERSE) + [REFERENCE_INDEX])
    _account(ContextInfo)
    _positions(ContextInfo)
    _orders(ContextInfo)
    token = _acquire_order_lock() if ENABLE_PAPER_ORDERS else None
    try:
        journal = _read_journal(account_id)
    except Exception:
        if token:
            _release_order_lock(token)
        raise
    _paper_state = {
        'account_id': account_id, 'lock_token': token, 'journal': journal,
        'pending': None, 'stopped': False, 'day': None,
        'last_attempt': 0.0, 'started_at': time(),
        'quote_wait_started': None, 'wait_reason': None,
        'quote_subscriptions': {},
    }
    print('ETF100_PAPER_READY:', 'ORDERS_ENABLED' if ENABLE_PAPER_ORDERS else 'OBSERVE_ONLY',
          'anchor:', journal['anchor_date'] or REBALANCE_ANCHOR_DATE or 'FIRST_TRADING_DAY',
          'signal_basis:', SIGNAL_PRICE_BASIS,
          'execution_basis: realtime unadjusted; dedicated paper account required.')
    print('ETF100_PAPER_ACCOUNT: verify the selected account is simulated in QMT; '
          'client path checks alone cannot prove account type.')
    print('ETF100_PAPER_STARTUP_WAIT:', STARTUP_WAIT_SECONDS, 'seconds.')
    print('ETF100_PAPER_TRADING_WINDOW: Mon-Fri 09:35-11:25 and 13:00-14:50 '
          'China time; no orders outside these windows.')


def _wait(reason):
    if _paper_state['wait_reason'] != reason:
        print('ETF100_PAPER_WAIT:', reason)
        _paper_state['wait_reason'] = reason


def _trading_time(now):
    clock = now.strftime('%H%M%S')
    return now.weekday() < 5 and (
        '093500' <= clock <= '112500' or '130000' <= clock <= '145000')


def _pending_finished(context, positions):
    pending = _paper_state['pending']
    if pending is None:
        return True
    orders = _records(context, 'ORDER')
    matches = [order for order in orders
               if getattr(order, 'm_strRemark', '') == pending['tag']]
    elapsed = time() - pending['sent_at']
    if len(matches) > 1:
        raise RuntimeError('Duplicate order acknowledgements; reconcile manually')
    if not matches:
        if elapsed > ORDER_ACK_TIMEOUT_SECONDS:
            raise RuntimeError('Order acknowledgement timeout; no retry')
        _wait('awaiting order acknowledgement; no retry')
        return False
    order = matches[0]
    status = getattr(order, 'm_nOrderStatus', None)
    code, exchange = pending['symbol'].split('.')
    if (getattr(order, 'm_strInstrumentID', None) != code
            or getattr(order, 'm_strExchangeID', None) != exchange
            or getattr(order, 'm_nVolumeTotalOriginal', None) != abs(pending['shares'])):
        raise RuntimeError('Order acknowledgement mismatch; reconcile manually')
    if status in (53, 54, 57):
        raise RuntimeError('Order cancelled or rejected; reconcile partial fills manually: '
                           + str(_record_summary(order)))
    if status != 56:
        if status not in (48, 49, 50, 51, 52, 55):
            raise RuntimeError('Unknown order status; reconcile manually')
        if elapsed > ORDER_FILL_TIMEOUT_SECONDS:
            raise RuntimeError('Order fill timeout; inspect outstanding order manually')
        _wait('order pending or partially filled; no duplicate submission')
        return False
    if getattr(order, 'm_nVolumeTraded', None) != abs(pending['shares']):
        raise RuntimeError('Filled order quantity mismatch; reconcile manually')
    if positions.get(pending['symbol'], 0) != pending['expected']:
        if elapsed > ORDER_FILL_TIMEOUT_SECONDS:
            raise RuntimeError('Position confirmation timeout; no retry')
        _wait('filled order awaiting position update')
        return False
    if pending['shares'] < 0:
        proceeds = abs(pending['shares']) * pending['limit'] \
            * (1 - CASH_RESERVE_RATE) - MIN_FEE_RESERVE
        journal = _paper_state['journal']
        _update_journal(dict(journal, cash_cap=journal['cash_cap'] + max(0.0, proceeds)))
    print('ETF100_PAPER_FILL_CONFIRMED:', pending['tag'], pending['symbol'],
          pending['shares'])
    _paper_state['pending'] = None
    _paper_state['wait_reason'] = None
    return True


def _submit(context, symbol, shares, price, positions):
    if _paper_guard(context) != _paper_state['account_id']:
        raise RuntimeError('Paper account changed during the session')
    if (not ENABLE_PAPER_ORDERS or _paper_state['stopped']
            or _paper_state['pending'] is not None):
        raise RuntimeError('Order submission disabled or another order pending')
    if type(shares) is not int or not shares or abs(shares) > MAX_ORDER_SHARES:
        raise RuntimeError('Invalid child order size')
    if not _owns_order_lock(_paper_state['lock_token']):
        raise RuntimeError('Paper lock lost; no order sent')
    if _read_journal(_paper_state['account_id']) != _paper_state['journal']:
        raise RuntimeError('Paper state changed on disk; no order sent')
    _orders(context)
    latest_positions, latest_sellable = _positions(context)
    if latest_positions != positions:
        raise RuntimeError('Positions changed during planning; no order sent')
    if shares < 0 and latest_sellable.get(symbol, 0) < -shares:
        raise RuntimeError('Sellable shares changed during planning; no order sent')
    limit = round(price * (1 + PRICE_BUFFER if shares > 0 else 1 - PRICE_BUFFER), 3)
    if limit <= 0:
        raise RuntimeError('Invalid order limit')
    reserved = shares * limit * (1 + CASH_RESERVE_RATE) + MIN_FEE_RESERVE if shares > 0 else 0
    if shares > 0:
        _, available = _account(context)
        if reserved > min(available, _paper_state['journal']['cash_cap']) + 1e-6:
            raise RuntimeError('Available cash changed during planning; no order sent')
    now = datetime.now(timezone(timedelta(hours=8)))
    if not _trading_time(now):
        raise _StaleQuote('Order window closed before submission')
    fresh = _quotes(context, [symbol])[symbol]
    if not _trading_time(datetime.now(timezone(timedelta(hours=8)))):
        raise _StaleQuote('Order window closed before submission')
    if (shares > 0 and fresh > limit) or (shares < 0 and fresh < limit):
        raise _StaleQuote('Quote moved beyond planned limit: ' + symbol)
    if _paper_state['stopped']:
        raise RuntimeError('Paper session stopped before submission')
    tag = 'e' + uuid4().hex[:18]
    _paper_state['pending'] = {
        'tag': tag, 'symbol': symbol, 'shares': shares,
        'expected': positions.get(symbol, 0) + shares,
        'limit': limit, 'sent_at': time(),
    }
    if shares > 0:
        journal = _paper_state['journal']
        _update_journal(dict(journal, cash_cap=max(0.0, journal['cash_cap'] - reserved)))
    result = passorder(23 if shares > 0 else 24, 1101, context.accountID,
                       symbol, 11, limit, abs(shares), STRATEGY_NAME, 2, tag, context)
    if isinstance(result, (int, float)) and result < 0:
        raise RuntimeError('Order API rejected submission; reconcile manually')
    print('ETF100_PAPER_SUBMITTED_NOT_FILLED:', tag, symbol, shares, limit)


def _update_journal(journal):
    if ENABLE_PAPER_ORDERS and not _owns_order_lock(_paper_state['lock_token']):
        raise RuntimeError('Paper lock lost; state not updated')
    _save_journal(journal, _paper_state['account_id'])
    _paper_state['journal'] = journal


def _new_plan(context, today, previous_day, positions):
    result = calculate_targets(_completed_history(context, previous_day))
    bad = ('insufficient_history', 'invalid_price_history')
    reasons = {}
    unavailable = []
    for symbol, detail in result['details'].items():
        reason = detail['reason']
        reasons[reason] = reasons.get(reason, 0) + 1
        if reason in bad:
            unavailable.append(symbol)
    ready = len(result['details']) - len(unavailable)
    unavailable_held = [symbol for symbol in positions if symbol in unavailable]
    if ready < MIN_HISTORY_READY or unavailable_held:
        raise RuntimeError('Insufficient signal coverage: ready={} missing={} held={}'
                           .format(ready, unavailable, unavailable_held))
    balance, _ = _account(context)
    symbols = list(dict.fromkeys(result['selected'] + list(positions)))
    prices = _quotes(context, symbols)
    target_shares = {
        symbol: int(balance * result['weights'][symbol] / prices[symbol] / LOT_SIZE) * LOT_SIZE
        for symbol in symbols
    }
    plan = {
        'signal_day': today, 'previous_day': previous_day,
        'selected': list(result['selected']),
        'weights': {symbol: result['weights'][symbol] for symbol in result['selected']},
        'target_shares': target_shares,
    }
    print('ETF100_PAPER_SIGNAL:', today, 'previous:', previous_day,
          'history_ready:', ready, 'selected:', plan['selected'], 'weights:', plan['weights'],
          'screening_reasons:', reasons)
    print('ETF100_PAPER_FROZEN_TARGETS:', plan['target_shares'])
    return plan


def _run_paper(context, now):
    if not context.is_last_bar():
        _wait('historical bar replay; waiting for latest 1-minute bar; no orders')
        return
    current_day = now.strftime('%Y%m%d')
    if _paper_state['pending'] is not None and _paper_state['day'] != current_day:
        raise RuntimeError('Order carried across trading days; reconcile manually')
    bar_time = datetime.fromtimestamp(
        context.get_bar_timetag(int(context.barpos)) / 1000,
        timezone(timedelta(hours=8)))
    if bar_time.strftime('%Y%m%d') != current_day:
        _wait('latest minute bar is not from today')
        return
    bar_age = (now - bar_time).total_seconds()
    if bar_age < -60 or bar_age > MAX_BAR_AGE_SECONDS:
        _wait('latest minute bar is stale or future-dated')
        return
    if time() - _paper_state['started_at'] < STARTUP_WAIT_SECONDS:
        _wait('startup observation delay; verify the simulated account')
        return
    if time() - _paper_state['last_attempt'] < 30:
        return
    _paper_state['last_attempt'] = time()
    positions, sellable = _positions(context)
    if _paper_state['pending'] is not None:
        if not _pending_finished(context, positions):
            return
    _orders(context)
    if not _trading_time(now):
        _paper_state['quote_wait_started'] = None
        _wait('outside trading window')
        return

    journal = _paper_state['journal']
    if _paper_state['day'] != current_day:
        anchor = journal['anchor_date'] or REBALANCE_ANCHOR_DATE or current_day
        previous_day, due = _calendar(context, current_day, anchor)
        if journal['last_signal_day'] and journal['last_signal_day'] > current_day:
            raise RuntimeError('Paper state is dated after today; reconcile clock and state')
        _paper_state.update(day=current_day, previous_day=previous_day, due=due,
                            anchor_date=anchor, wait_reason=None)
        print('ETF100_PAPER_CALENDAR:', current_day, 'previous:', previous_day,
              'anchor:', anchor, 'rebalance_due:', due)
    if _paper_state['due'] and journal['last_signal_day'] != current_day:
        plan = _new_plan(context, current_day, _paper_state['previous_day'], positions)
        if journal['active_plan'] is not None:
            print('ETF100_PAPER_REPLACES_INCOMPLETE_PLAN:',
                  journal['active_plan']['signal_day'])
        journal = dict(journal, anchor_date=journal['anchor_date'] or _paper_state['anchor_date'],
                       last_signal_day=current_day, active_plan=plan)
        _update_journal(journal)
    plan = journal['active_plan']
    if plan is None:
        _wait('no pending rebalance for today')
        return
    unexpected = set(positions) - set(plan['target_shares'])
    if unexpected:
        raise RuntimeError('Account positions changed outside the frozen plan: '
                           + ', '.join(sorted(unexpected)))
    balance, available = _account(context)
    if journal['cash_cap'] is None:
        journal = dict(journal, cash_cap=available)
        _update_journal(journal)
    prices = _quotes(context, list(dict.fromkeys(plan['selected'] + list(positions))))
    targets = plan['target_shares']
    print('ETF100_PAPER_PLAN:', 'signal_day:', plan['signal_day'],
          'balance:', balance, 'available:', available,
          'positions:', positions, 'target_shares:', targets)
    if not ENABLE_PAPER_ORDERS:
        _wait('observe only; no order submitted')
        return

    for symbol, held in positions.items():
        target = targets[symbol]
        difference = held - target
        if difference <= 0:
            continue
        if target > 0:
            difference = difference // LOT_SIZE * LOT_SIZE
        if not difference:
            continue
        quantity = min(difference, sellable[symbol], MAX_ORDER_SHARES)
        if quantity < difference or target > 0:
            quantity = quantity // LOT_SIZE * LOT_SIZE
        if quantity <= 0:
            _wait('waiting for sellable shares: ' + symbol)
            return
        _submit(context, symbol, -quantity, prices[symbol], positions)
        return

    total_exposure = sum(shares * prices[symbol] for symbol, shares in positions.items())
    group_exposure = {
        group: sum(shares * prices[symbol] for symbol, shares in positions.items()
                   if SYMBOL_TO_GROUP[symbol] == group)
        for group in ETF_GROUPS
    }
    total_room = max(0.0, balance * sum(GROUP_BUDGETS.values()) - total_exposure)
    blocked = []
    for symbol in plan['selected']:
        difference = targets[symbol] - positions.get(symbol, 0)
        if difference < LOT_SIZE:
            continue
        limit = round(prices[symbol] * (1 + PRICE_BUFFER), 3)
        if limit <= 0:
            raise RuntimeError('Invalid order limit: ' + symbol)
        cash = max(0.0, min(available, journal['cash_cap']) - MIN_FEE_RESERVE)
        affordable = int(cash / (limit * (1 + CASH_RESERVE_RATE)) / LOT_SIZE) * LOT_SIZE
        group = SYMBOL_TO_GROUP[symbol]
        group_room = max(0.0, balance * GROUP_BUDGETS[group] - group_exposure[group])
        exposure_lots = int(min(total_room, group_room) / prices[symbol] / LOT_SIZE) * LOT_SIZE
        quantity = min(difference // LOT_SIZE * LOT_SIZE, affordable,
                       exposure_lots, MAX_ORDER_SHARES)
        if quantity > 0:
            _submit(context, symbol, quantity, prices[symbol], positions)
            return
        blocked.append(symbol)
    if blocked:
        _wait('cash or exposure limit blocks remaining targets: ' + ', '.join(blocked))
        return
    _update_journal(dict(journal, active_plan=None))
    _paper_state['wait_reason'] = None
    print('ETF100_PAPER_PLAN_COMPLETED:', plan['signal_day'], 'completed_on:', current_day)


def handlebar(ContextInfo):
    if not _callback_lock.acquire(False):
        return
    try:
        if _paper_state is None:
            raise RuntimeError('Paper strategy not initialized')
        if _paper_state['stopped']:
            return
        try:
            if _paper_guard(ContextInfo) != _paper_state['account_id']:
                raise RuntimeError('Paper account changed during the session')
            ContextInfo.accountID = _paper_state['account_id']
            previous_attempt = _paper_state['last_attempt']
            _run_paper(ContextInfo, datetime.now(timezone(timedelta(hours=8))))
            if _paper_state['last_attempt'] != previous_attempt:
                _paper_state['quote_wait_started'] = None
        except _StaleQuote as exc:
            if _paper_state['quote_wait_started'] is None:
                _paper_state['quote_wait_started'] = time()
            waited = time() - _paper_state['quote_wait_started']
            if waited >= QUOTE_WAIT_TIMEOUT_SECONDS:
                _paper_state['stopped'] = True
                print('ETF100_PAPER_STOPPED: quote refresh timeout; reconcile before restart')
                raise RuntimeError('Realtime quote timeout; no new order sent: ' + str(exc)) from exc
            _wait(str(exc) + '; waiting for fresh quotes')
        except Exception:
            _paper_state['stopped'] = True
            print('ETF100_PAPER_STOPPED: reconcile orders, deals and positions before restart')
            raise
    finally:
        _callback_lock.release()


def orderError_callback(ContextInfo, orderArgs, errMsg):
    if _paper_state is not None:
        _paper_state['stopped'] = True
    print('ETF100_PAPER_ORDER_ERROR:', str(errMsg), '; reconcile before restart')
    print('ETF100_PAPER_ORDER_ERROR_ARGS:', _record_summary(orderArgs))


def order_callback(ContextInfo, orderInfo):
    print('ETF100_PAPER_ORDER_CALLBACK:', _record_summary(orderInfo))


def deal_callback(ContextInfo, dealInfo):
    print('ETF100_PAPER_DEAL_CALLBACK:', _record_summary(dealInfo))


def stop(ContextInfo):
    global _paper_state
    if _paper_state is None or not _callback_lock.acquire(False):
        return
    try:
        for symbol, subscription in list(_paper_state['quote_subscriptions'].items()):
            try:
                result = ContextInfo.unsubscribe_quote(subscription)
                if result is False or (isinstance(result, (int, float)) and result < 0):
                    raise RuntimeError('unsubscribe returned ' + str(result))
            except Exception as exc:
                print('ETF100_PAPER_UNSUBSCRIBE_ERROR:', symbol, str(exc))
            else:
                del _paper_state['quote_subscriptions'][symbol]
        if not ENABLE_PAPER_ORDERS or not _paper_state['lock_token']:
            _paper_state = None
            return
        if _paper_state['stopped'] or _paper_state['pending'] is not None:
            print('ETF100_PAPER_LOCK_RETAINED: reconcile before restart')
            return
        _release_order_lock(_paper_state['lock_token'])
        _paper_state = None
        print('ETF100_PAPER_STOPPED_CLEANLY: order lock released')
    finally:
        _callback_lock.release()


