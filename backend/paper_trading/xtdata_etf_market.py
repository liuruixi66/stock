"""Direct, read-only xtdata market adapter for the local ETF simulator."""

from __future__ import annotations

import logging
from datetime import timedelta

from paper_trading import k9_factor_paper as date_utils
from paper_trading import qmt_etf_group_paper as strategy
from paper_trading.internal_feed import MarketNotReady


LOG = logging.getLogger('local_paper')
FIELDS = ('close',)
HISTORY_BATCH_SIZE = 100


class XtDataETFMarket:
    """Read ETF history and subscribed ticks; never uses account/order APIs."""

    def __init__(self, xtdata=None, batch_size=HISTORY_BATCH_SIZE):
        if xtdata is None:
            from xtquant import xtdata as qmt_xtdata
            xtdata = qmt_xtdata
        if type(batch_size) is not int or batch_size <= 0:
            raise ValueError('History batch size must be positive')
        self.xtdata = xtdata
        self.batch_size = batch_size
        self.details = {}
        self.subscriptions = {}

    def calendar(self, today):
        try:
            raw = self.xtdata.get_trading_dates('SH', '20200101', today, -1)
            dates = [date_utils.normalize_bar_date(value) for value in raw or []]
        except Exception as exc:
            raise MarketNotReady('QMT trading calendar unavailable: ' + str(exc)) from exc
        if not dates or dates != sorted(set(dates)) or dates[-1] > today:
            raise MarketNotReady('QMT returned an invalid exchange calendar')
        return dates

    def history(self, previous_day):
        from datetime import datetime

        start_day = (datetime.strptime(previous_day, '%Y%m%d') - timedelta(days=550)).strftime('%Y%m%d')
        histories = {}
        symbols = list(strategy.ETF_UNIVERSE)
        for offset in range(0, len(symbols), self.batch_size):
            batch = symbols[offset:offset + self.batch_size]
            try:
                self.xtdata.download_history_data2(
                    batch, '1d', start_day, previous_day + '235959', incrementally=True)
                result = self.xtdata.get_market_data_ex(
                    list(FIELDS), batch, '1d', start_day, previous_day + '235959',
                    strategy.HISTORY_COUNT - 1, strategy.SIGNAL_PRICE_BASIS, False)
            except Exception as exc:
                raise MarketNotReady('QMT ETF history unavailable: ' + str(exc)) from exc
            if not isinstance(result, dict):
                raise MarketNotReady('QMT returned invalid ETF daily history')
            for symbol in batch:
                frame = result.get(symbol)
                if frame is None or getattr(frame, 'empty', True):
                    histories[symbol] = []
                    continue
                if 'close' not in frame.columns:
                    raise RuntimeError('History missing close: ' + symbol)
                dates = [date_utils.normalize_bar_date(value) for value in frame.index]
                if dates != sorted(set(dates)) or dates[-1] > previous_day:
                    raise RuntimeError('Future/duplicate history: ' + symbol)
                prices = list(frame['close'])
                if not dates or len(dates) != len(prices):
                    raise RuntimeError('History dates/prices length mismatch: ' + symbol)
                histories[symbol] = prices if dates[-1] == previous_day else []
            LOG.info('ETF_XTDATA_HISTORY_BATCH %d/%d symbols=%d',
                     min(offset + self.batch_size, len(symbols)), len(symbols), len(batch))
        return histories

    def check_actions(self, symbols, start, end):
        if start > end:
            raise RuntimeError('Invalid corporate-action date range')
        for symbol in sorted(set(symbols)):
            try:
                factors = self.xtdata.get_divid_factors(
                    symbol, start_time=start, end_time=end)
            except Exception as exc:
                raise RuntimeError(
                    'corporate-action query failed for {}: {}'.format(symbol, exc)) from exc
            if factors is None or not hasattr(factors, 'empty') or not hasattr(factors, 'index'):
                raise RuntimeError('corporate-action query failed or returned unsupported data: '
                                   + symbol)
            if factors.empty:
                continue
            try:
                dates = sorted({date_utils.normalize_bar_date(value) for value in factors.index})
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError('corporate-action query returned invalid dates: ' + symbol) from exc
            matched = [day for day in dates if start <= day <= end]
            if matched:
                raise RuntimeError(
                    'CORPORATE_ACTION_RECONCILIATION_REQUIRED: {} {}-{} dates={}'.format(
                        symbol, start, end, ','.join(matched)))

    def _subscribe(self, symbols):
        for symbol in sorted(set(symbols) - set(self.subscriptions)):
            try:
                seq = self.xtdata.subscribe_quote(symbol, period='tick')
            except Exception as exc:
                raise MarketNotReady('QMT tick subscription failed for {}: {}'.format(
                    symbol, exc)) from exc
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                raise MarketNotReady('QMT tick subscription failed: ' + symbol)
            self.subscriptions[symbol] = seq

    def quotes(self, symbols, model):
        from paper_trading.run_local_paper import quote_from_tick

        symbols = sorted(set(symbols))
        if not symbols:
            return {}
        self._subscribe(symbols)
        try:
            raw = self.xtdata.get_full_tick(symbols)
        except Exception as exc:
            raise MarketNotReady('QMT full-tick query failed: ' + str(exc)) from exc
        if not isinstance(raw, dict):
            raise MarketNotReady('QMT returned an invalid full-tick response')
        quotes = {}
        for symbol in symbols:
            detail = self.details.get(symbol)
            if detail is None:
                try:
                    detail = self.xtdata.get_instrument_detail(symbol)
                except Exception as exc:
                    raise MarketNotReady('QMT instrument detail unavailable for {}: {}'.format(
                        symbol, exc)) from exc
                if isinstance(detail, dict):
                    self.details[symbol] = detail
            if not isinstance(detail, dict):
                raise MarketNotReady('QMT instrument detail unavailable: ' + symbol)
            try:
                quotes[symbol] = quote_from_tick(symbol, raw.get(symbol), detail, model)
            except MarketNotReady as exc:
                raise MarketNotReady(str(exc)) from exc
            except (TypeError, ValueError, KeyError) as exc:
                raise MarketNotReady('Invalid QMT tick for {}: {}'.format(symbol, exc)) from exc
        return quotes

    def close(self):
        failures = []
        for symbol, seq in list(self.subscriptions.items()):
            try:
                self.xtdata.unsubscribe_quote(seq)
            except Exception as exc:
                failures.append(symbol + ':' + str(exc))
        self.subscriptions.clear()
        if failures:
            LOG.warning('QMT unsubscribe errors: %s', '; '.join(failures))
