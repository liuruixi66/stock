# coding:gbk
"""Standalone, backtest-only grouped ETF rotation strategy for QMT Python."""

import math
from datetime import datetime, timedelta, timezone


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


def _require_backtest(context):
    if not bool(getattr(context, 'do_back_test', False)):
        raise RuntimeError('This standalone strategy is backtest-only')
    if getattr(context, 'period', '1d') != '1d':
        raise RuntimeError('Run this strategy on a daily (1d) QMT chart')
    basis = getattr(context, 'dividend_type', PRICE_BASIS)
    if basis not in PRICE_BASES:
        raise RuntimeError('Unsupported QMT chart adjustment: ' + str(basis))
    return basis


def _active_price_basis(context):
    basis = getattr(context, 'etf_rotation_price_basis', None)
    if basis is None:
        return _require_backtest(context)
    return basis


def init(ContextInfo):
    price_basis = _require_backtest(ContextInfo)
    _validate_config()
    ContextInfo.set_universe(list(ETF_UNIVERSE))
    ContextInfo.accountID = BACKTEST_ACCOUNT
    ContextInfo.etf_rotation_price_basis = price_basis
    ContextInfo.etf_rotation_last_bar = -1
    print(
        'ETF_GROUP_ROTATION_BACKTEST_ONLY:',
        'groups=', ETF_GROUPS,
        'budgets=', GROUP_BUDGETS,
        'windows=', (SHORT_WINDOW, MOMENTUM_WINDOW, TREND_WINDOW, VOLATILITY_WINDOW),
        'holdings_per_group=', HOLDINGS_PER_GROUP,
        'rebalance_days=', REBALANCE_DAYS,
        'target_volatility=', TARGET_VOLATILITY,
        'price_basis=', price_basis,
    )
    print(
        'QMT fee/slippage assumptions are configured in the backtest panel; '
        'this script does not add dividends or model order-book fills.'
    )


def _history_before_current_bar(ContextInfo):
    basis = _active_price_basis(ContextInfo)
    previous_day = _bar_date(ContextInfo, int(ContextInfo.barpos) - 1)
    data = ContextInfo.get_market_data_ex(
        fields=['close'], stock_code=list(ETF_UNIVERSE), period='1d',
        start_time='', end_time=previous_day + '235959',
        count=HISTORY_COUNT - 1, dividend_type=basis,
        fill_data=False, subscribe=False,
    )
    if not isinstance(data, dict):
        raise RuntimeError('QMT returned an unexpected daily close response')
    histories = {}
    for symbol in ETF_UNIVERSE:
        frame = data.get(symbol)
        if frame is None or getattr(frame, 'empty', True):
            histories[symbol] = []
            continue
        if 'close' not in frame.columns:
            raise RuntimeError('QMT daily history lacks close: ' + symbol)
        dates = [str(value)[:8] for value in frame.index]
        if (any(len(date) != 8 or not date.isdigit() or date > previous_day
                for date in dates)
                or dates != sorted(set(dates))):
            raise RuntimeError('Invalid or future-dated QMT daily history: ' + symbol)
        # A stale last close is not an eligible signal on this trading day.
        histories[symbol] = list(frame['close']) if dates[-1] == previous_day else []
    return histories


def _bar_date(ContextInfo, bar):
    timetag = ContextInfo.get_bar_timetag(bar)
    if (isinstance(timetag, bool) or not isinstance(timetag, (int, float))
            or not math.isfinite(timetag) or timetag <= 0):
        raise RuntimeError('Invalid QMT daily bar timestamp')
    return datetime.fromtimestamp(
        timetag / 1000, timezone(timedelta(hours=8)),
    ).strftime('%Y%m%d')


def _current_bar_date(ContextInfo):
    return _bar_date(ContextInfo, int(ContextInfo.barpos))


def _open_prices(ContextInfo, symbols):
    if not symbols:
        return {}
    day = _current_bar_date(ContextInfo)
    basis = _active_price_basis(ContextInfo)
    query = {
        'fields': ['open'],
        'stock_code': list(symbols),
        'period': '1d',
        'start_time': day,
        'end_time': day + '235959',
        'count': -1,
        'fill_data': False,
        'subscribe': False,
    }
    data = ContextInfo.get_market_data_ex(dividend_type=basis, **query)
    chart_data = ContextInfo.get_market_data_ex(
        dividend_type='follow', **query,
    )
    if not isinstance(data, dict) or not isinstance(chart_data, dict):
        raise RuntimeError('QMT returned an unexpected daily open response')
    prices = {}
    for symbol in symbols:
        frame = data.get(symbol)
        if frame is None or getattr(frame, 'empty', True):
            continue
        if len(frame) != 1 or 'open' not in frame.columns:
            raise RuntimeError('Ambiguous QMT execution open: ' + day + ' ' + symbol)
        if str(frame.index[0])[:8] != day:
            raise RuntimeError('QMT execution date mismatch: ' + day + ' ' + symbol)
        price = _positive(frame.iloc[0]['open'])
        if price is None:
            print('ETF_ROTATION_MISSING_OPEN:', day, symbol)
            continue

        chart_frame = chart_data.get(symbol)
        if (chart_frame is None or getattr(chart_frame, 'empty', True)
                or len(chart_frame) != 1 or 'open' not in chart_frame.columns
                or str(chart_frame.index[0])[:8] != day):
            raise RuntimeError('QMT chart-basis open unavailable: ' + day + ' ' + symbol)
        chart_price = _positive(chart_frame.iloc[0]['open'])
        if chart_price is None or abs(chart_price - price) > max(1e-7, price * 1e-6):
            raise RuntimeError(
                'PRICE_BASIS_MISMATCH: context_basis={} explicit_open={} '
                'chart_follow_open={} symbol={} date={}'.format(
                    basis, price, chart_price, symbol, day,
                )
            )
        prices[symbol] = price
    return prices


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
    if not math.isfinite(balance) or balance <= 0:
        raise RuntimeError('QMT returned invalid account balance')
    if not math.isfinite(available) or available < 0:
        raise RuntimeError('QMT returned invalid available cash')
    return balance, available


def _positions(ContextInfo):
    result = {}
    positions = get_trade_detail_data(ContextInfo.accountID, 'STOCK', 'POSITION')
    for position in positions or []:
        symbol = position.m_strInstrumentID + '.' + position.m_strExchangeID
        shares = int(getattr(position, 'm_nVolume', 0) or 0)
        if shares > 0 and symbol in SYMBOL_TO_GROUP:
            result[symbol] = shares
    return result


def _submit_backtest_order(ContextInfo, symbol, shares, price):
    result = order_shares(
        symbol, shares, 'fix', price, ContextInfo, ContextInfo.accountID,
    )
    if isinstance(result, (int, float)) and result < 0:
        raise RuntimeError(
            'QMT rejected {} order for {} shares'.format(symbol, shares)
        )


def _execute_targets(ContextInfo, target_result, positions, prices, balance):
    missing_held = [symbol for symbol in positions if symbol not in prices]
    if missing_held:
        print('ETF_ROTATION_REBALANCE_DEFERRED_MISSING_HELD_OPEN:', missing_held)
        return
    target_shares = {}
    for symbol in ETF_UNIVERSE:
        price = prices.get(symbol)
        if price is None:
            target_shares[symbol] = positions.get(symbol, 0)
            continue
        target_value = balance * target_result['weights'][symbol]
        target_shares[symbol] = (
            int(target_value / price / LOT_SIZE) * LOT_SIZE
        )

    for symbol in ETF_UNIVERSE:
        price = prices.get(symbol)
        if price is None:
            continue
        shares_to_sell = max(
            0, positions.get(symbol, 0) - target_shares[symbol],
        )
        if shares_to_sell:
            _submit_backtest_order(
                ContextInfo, symbol, -shares_to_sell, price,
            )

    confirmed_positions = _positions(ContextInfo)
    for symbol, shares in confirmed_positions.items():
        if shares > target_shares.get(symbol, 0):
            print('ETF_ROTATION_BUYS_DEFERRED_PENDING_SELL:', symbol, shares)
            return

    _, available_cash = _account_snapshot(ContextInfo)
    for symbol in target_result['selected']:
        price = prices.get(symbol)
        if price is None:
            print('ETF_ROTATION_MISSING_OPEN; target skipped:', symbol)
            continue
        shares_to_buy = max(
            0, target_shares[symbol] - confirmed_positions.get(symbol, 0),
        )
        affordable = (
            int(
                available_cash / (1 + CASH_RESERVE_RATE)
                / price / LOT_SIZE
            ) * LOT_SIZE
        )
        shares_to_buy = min(shares_to_buy, affordable)
        if shares_to_buy <= 0:
            continue
        _submit_backtest_order(ContextInfo, symbol, shares_to_buy, price)
        available_cash -= shares_to_buy * price * (1 + CASH_RESERVE_RATE)


def handlebar(ContextInfo):
    basis = _require_backtest(ContextInfo)
    if basis != getattr(ContextInfo, 'etf_rotation_price_basis', basis):
        raise RuntimeError('QMT chart adjustment changed during the backtest')
    bar = int(ContextInfo.barpos)
    if bar == getattr(ContextInfo, 'etf_rotation_last_bar', -1):
        return
    ContextInfo.etf_rotation_last_bar = bar

    signal_bar = bar - 1 + REBALANCE_OFFSET
    if signal_bar < 0 or signal_bar % REBALANCE_DAYS != 0:
        return
    if bar < TREND_WINDOW:
        return

    histories = _history_before_current_bar(ContextInfo)
    result = calculate_targets(histories)
    positions = _positions(ContextInfo)
    needed_symbols = list(dict.fromkeys(result['selected'] + list(positions)))
    prices = _open_prices(ContextInfo, needed_symbols)
    balance, _ = _account_snapshot(ContextInfo)
    print(
        'ETF_ROTATION_SIGNAL:',
        'bar=', bar,
        'signal_bar=', bar - 1,
        'history_ready=', sum(
            detail['reason'] not in ('insufficient_history', 'invalid_price_history')
            for detail in result['details'].values()
        ),
        'selected=', result['selected'],
        'weights=', result['weights'],
        'cash_weight=', result['cash_weight'],
    )
    _execute_targets(ContextInfo, result, positions, prices, balance)


if __name__ == '__main__':
    _validate_config()
    print('QMT backtest strategy file; use init/handlebar inside QMT.')
