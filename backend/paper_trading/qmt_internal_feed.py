# coding: utf-8
"""QMT INTERNAL read-only producer. Generate configured copy with --prepare-feed."""

import base64
import hashlib
import json
import math
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from threading import Lock

# Replaced by the local preparer, not loaded from workspace inside QMT.
FEED_CONFIG = {}
_state = None
_lock = Lock()

print('QMT_LOCAL_FEED_LOADED: internal ContextInfo producer; NO BROKER ORDERS')


def _date(value):
    text = str(value)
    if len(text) >= 13 and text[:13].isdigit():
        return datetime.fromtimestamp(int(text[:13]) / 1000,
                                      timezone(timedelta(hours=8))).strftime('%Y%m%d')
    if len(text) == 8 and text.isdigit():
        datetime.strptime(text, '%Y%m%d')
        return text
    raise ValueError('Unsupported QMT date: ' + text)


def _plain(value):
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if hasattr(value, 'tolist'):
        return _plain(value.tolist())
    if hasattr(value, 'item'):
        return _plain(value.item())
    raise ValueError('Unsupported QMT field type: ' + type(value).__name__)


def _ignore_quote_callback(_data):
    return None


def _emit(kind, data):
    if _state is None:
        raise RuntimeError('Internal feed is not initialized')
    _state['sequence'] += 1
    envelope = {
        'version': 1, 'session': _state['session'], 'sequence': _state['sequence'],
        'timestamp': int(time.time() * 1000), 'kind': kind,
        'config': FEED_CONFIG, 'data': data,
    }
    raw = json.dumps(_plain(envelope), sort_keys=True, separators=(',', ':'),
                     allow_nan=False).encode('ascii')
    payload = base64.b64encode(zlib.compress(raw)).decode('ascii')
    digest = hashlib.sha256(raw).hexdigest()
    chunks = [payload[index:index + 800] for index in range(0, len(payload), 800)]
    for index, chunk in enumerate(chunks):
        print('LPF1|{}|{}|{}|{}|{}|{}|END'.format(
            _state['session'], _state['sequence'], index, len(chunks), digest, chunk))


def _metadata(context, today):
    dates = [_date(value) for value in context.get_trading_dates(
        '000300.SH', '20200101', today, -1, '1d')]
    if len(dates) < 2 or dates != sorted(set(dates)) or dates[-1] > today:
        raise RuntimeError('Invalid QMT exchange calendar')
    previous = dates[-2] if dates[-1] == today else dates[-1]
    histories = context.get_market_data_ex(
        fields=['close'], stock_code=FEED_CONFIG['symbols'], period='1d',
        start_time='', end_time=previous + '235959', count=FEED_CONFIG['history_count'],
        dividend_type=FEED_CONFIG['price_basis'], fill_data=False, subscribe=True)
    if not isinstance(histories, dict):
        raise RuntimeError('Invalid daily history response')
    data = {'day': today, 'previous_day': previous, 'calendar': dates,
            'histories': {}, 'details': {}, 'actions': {}}
    for symbol in FEED_CONFIG['symbols']:
        frame = histories.get(symbol)
        if frame is None or getattr(frame, 'empty', True):
            data['histories'][symbol] = {'dates': [], 'close': []}
        else:
            data['histories'][symbol] = {
                'dates': [_date(value) for value in frame.index],
                'close': [float(value) if math.isfinite(float(value)) else None
                          for value in frame['close']]}
        detail = context.get_instrument_detail(symbol)
        if not isinstance(detail, dict):
            raise RuntimeError('Missing instrument detail: ' + symbol)
        fields = ('IsTrading', 'DownStopPrice', 'UpStopPrice', 'PriceTick')
        data['details'][symbol] = {key: detail[key] for key in fields}
        factors = context.get_divid_factors(symbol)
        if not isinstance(factors, dict):
            raise RuntimeError('Missing/unsupported corporate-action response: ' + symbol)
        data['actions'][symbol] = sorted(set(_date(value) for value in factors))
    return data


def init(ContextInfo):
    global _state
    print('QMT_LOCAL_FEED_INIT: checking live 1m configuration')
    if not FEED_CONFIG:
        raise RuntimeError('Generate the configured standalone script with --prepare-feed first')
    if bool(getattr(ContextInfo, 'do_back_test', False)) \
            or getattr(ContextInfo, 'trade_mode', None) == 'backtest':
        raise RuntimeError('Internal market feed refuses backtests')
    if getattr(ContextInfo, 'period', None) != '1m':
        raise RuntimeError('Use a live 000300.SH 1-minute chart')
    if _state is not None:
        raise RuntimeError('Internal feed already initialized')
    _state = {'session': uuid.uuid4().hex, 'sequence': 0, 'last': 0,
              'metadata': None, 'metadata_at': 0, 'subscriptions': {}, 'stopped': False}
    ContextInfo.set_universe(FEED_CONFIG['symbols'] + ['000300.SH'])
    _emit('ready', {'mode': 'READ_ONLY_INTERNAL_QMT_NO_ORDERS'})
    print('QMT_LOCAL_FEED_READY: waiting for latest-bar callback')


def handlebar(ContextInfo):
    if _state is None or _state['stopped'] or not _lock.acquire(False):
        return
    try:
        if not ContextInfo.is_last_bar():
            return
        now = time.time()
        if now - _state['last'] < 2:
            return
        _state['last'] = now
        today = _date(int(now * 1000))
        if _state['metadata'] is None or _state['metadata']['day'] != today:
            _state['metadata'] = _metadata(ContextInfo, today)
        if now - _state['metadata_at'] >= 60:
            _emit('metadata', _state['metadata'])
            _state['metadata_at'] = now
        for symbol in FEED_CONFIG['symbols']:
            if symbol not in _state['subscriptions']:
                subscription = ContextInfo.subscribe_quote(
                    symbol, period='tick', dividend_type='none',
                    callback=_ignore_quote_callback)
                if isinstance(subscription, bool) or not isinstance(subscription, int) \
                        or subscription < 0:
                    raise RuntimeError('Tick subscription failed: ' + symbol)
                _state['subscriptions'][symbol] = subscription
        ticks = ContextInfo.get_full_tick(FEED_CONFIG['symbols'])
        if not isinstance(ticks, dict):
            raise RuntimeError('Invalid live tick response')
        fields = ('time', 'timetag', 'lastPrice', 'volume', 'bidPrice', 'askPrice',
                  'bidVol', 'askVol', 'openInt', 'stockStatus')
        _emit('ticks', {
            symbol: {key: tick[key] for key in fields if key in tick}
            for symbol, tick in ticks.items()
            if symbol in FEED_CONFIG['symbols'] and isinstance(tick, dict)})
    except Exception as exc:
        _state['stopped'] = True
        _emit('error', {'message': str(exc)})
        raise
    finally:
        _lock.release()


def stop(ContextInfo):
    if _state is None:
        return
    _state['stopped'] = True
    failures = []
    for symbol, subscription in list(_state['subscriptions'].items()):
        try:
            result = ContextInfo.unsubscribe_quote(subscription)
            if result is False or (isinstance(result, (int, float)) and result < 0):
                raise RuntimeError('unsubscribe rejected')
            del _state['subscriptions'][symbol]
        except Exception as exc:
            failures.append(symbol + ': ' + str(exc))
    _emit('stop', {'unsubscribe_errors': failures})
    if failures:
        raise RuntimeError('; '.join(failures))
