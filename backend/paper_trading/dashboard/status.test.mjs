import test from 'node:test';
import assert from 'node:assert/strict';
import { benchmarkSnapshotKind, comparisonStatus, costDetails, dateLabel, displayQuotes, experimentSelection, experimentStatus, listedCoverage, liveQuoteWarning, matchesSecurity, poolSample, quoteDetails, quoteSource, quoteWarning } from './shared.js';

test('refreshing the experiment list keeps the account by id, not by position', () => {
  const original = { id: 'transformer-paper', name: 'Transformer' };
  const added = { id: 'tfregime25a', name: 'TFRegime25a' };
  const first = experimentSelection([original], null);
  assert.equal(first.selected, original);
  assert.equal(first.query, '');
  const renamed = { ...original, name: 'Transformer 模拟交易' };
  const refreshed = experimentSelection([added, renamed], first.selected.id);
  assert.equal(refreshed.selected, renamed);
  assert.equal(refreshed.query, '?experiment=transformer-paper');
  assert.equal(experimentSelection([original, added], added.id).selected, added);
});

test('a missing experiment never silently switches to the first account', () => {
  const tf = { id: 'tfregime25a', name: 'TFRegime25a' };
  const missing = experimentSelection([tf], 'transformer-paper');
  assert.equal(missing.selected, undefined);
  assert.equal(missing.query, '?experiment=transformer-paper');
  assert.throws(() => experimentSelection([], tf.id), /实验列表/);
});

const now = Date.parse('2026-12-25T10:30:00+08:00');
const record = { writer_running: true, quote_at: now - 2000, quote_age_ms: 2000,
  max_quote_age_ms: 10000, position_quote_count: 2, stale_position_quotes: 0,
  held_quotes: [now - 2000, now - 2000] };
const liveTick = { live: true, label: 'Tick 行情已连接', updated_at: now - 2000 };
const health = (changes = {}, at = now) => experimentStatus({ ...record, ...changes }, at);
test('a candidate count belongs to its signal day and may be zero', () => {
  assert.equal(poolSample({day: '20261229', count: 4120}), '2026-12-29 · 4,120 只');
  assert.equal(poolSample({day: '20261229', count: 0}), '2026-12-29 · 0 只');
  for (const pool of [undefined, {}, {count: 3447}, {day: '20261229', count: -1}])
    assert.equal(poolSample(pool), '');
});

test('listed coverage excludes inactive securities and never invents a count', () => {
  const tick = {mode:'daily_bar', listed_total:5585, listed_in_model:5574, historical_count:5880};
  assert.equal(listedCoverage(tick), '在市覆盖 5,574 / 5,585 只 · 未覆盖 11 只');
  assert.equal(listedCoverage({...tick, listed_in_model:5880}), '');
  assert.equal(listedCoverage(null), '');
});

test('an empty daily book displays the verified date without hiding genuine faults', () => {
  const tick = { mode: 'daily_bar', data_through: '20261229', live: false,
    label: '等待完整日线', updated_at: now - 1000 };
  assert.equal(quoteSource({tick_status: tick, quote_at: null}), '日线截至 2026-12-29');
  const waiting = health({tick_status: tick});
  assert.equal(waiting.waiting, true);
  assert.equal(comparisonStatus([{writer_running: true, health: waiting}]).label, '等待完整日线');
  assert.equal(health({tick_status: {...tick, updated_at: now - 91000}}).state, 'error');
  assert.equal(health({tick_status: {...tick, label: '模拟实验轮询异常'}}).state, 'error');
  assert.equal(health({tick_status: {...tick, data_through: undefined}}).waiting, false);
  const pending = health({tick_status: {...tick, verification_pending: true, message: '估值或限价未齐'}});
  assert.equal(pending.waiting, false);
  assert.match(pending.message, /估值或限价未齐/);
});
test('a saved live tick cannot override a stopped or unknown writer', () => {
  assert.equal(health({ writer_running: false, tick_status: liveTick }).label, '实验已停止');
  assert.equal(health({ writer_running: null }).state, 'error');
});
test('a fresh probe symbol cannot hide stale holdings or a stale heartbeat', () => {
  assert.equal(health().state, 'live');
  const partial = health({ held_quotes: [now - 10001, now], stale_position_quotes: 1, quote_age_ms: 1000, tick_status: liveTick });
  assert.equal(partial.state, 'stale');
  assert.match(partial.label, /1\/2/);
  assert.equal(health({ tick_status: { ...liveTick, updated_at: now - 91000 } }).state, 'error');
  assert.equal(health({ tick_status: { ...liveTick, live: false } }).state, 'stale');
});
test('missing, future and old quotes are never live; lunch is not a failure', () => {
  for (const [quote_at, quote_age_ms] of [[null, null], [now + 5000, -5000], [now - 10001, 10001]])
    assert.notEqual(health({ quote_at, quote_age_ms, tick_status: null }).state, 'live');
  assert.equal(health({ tick_status: null }, now + 5400000).label, '非策略行情时段');
  assert.equal(health({ tick_status: { ...liveTick, updated_at: now - 86400000 } }, now + 5400000).label, '非策略行情时段');
  assert.equal(health({ tick_status: { ...liveTick, stopped: true, message: '手动停止' } }, now + 5400000).state, 'error');
  assert.equal(health({ writer_running: false }, now + 5400000).label, '实验已停止');
});
test('position prices need a present, sane and fresh quote timestamp', () => {
  const row = { price: 12345, quote_at: now - 10_000 };
  assert.equal(quoteWarning(row, 10_000, now), '');
  assert.equal(quoteWarning({ ...row, quote_at: now - 10_001 }, 10_000, now), '报价过期');
  assert.equal(quoteWarning({ ...row, quote_at: now - 120_000 }, 10_000, now), '报价过期 · 2 分前');
  assert.equal(quoteWarning({ ...row, quote_at: now + 1 }, 10_000, now), '报价时间异常');
  assert.equal(quoteWarning({ ...row, quote_at: null }, 10_000, now), '暂无报价');
  assert.equal(quoteWarning({ ...row, price: null }, 10_000, now), '暂无报价');
});

test('live QMT prices require a fresh quote timestamp and remain independent of ledger marks', () => {
  const row = { live_price: 12.34, live_quote_at: now - 60_000, price: 5000,
    quote_at: now - 86_400_000 };
  assert.equal(liveQuoteWarning(row, now), '');
  assert.equal(liveQuoteWarning({ ...row, live_quote_at: now - 60_001 }, now), '实时行情过期');
  assert.equal(liveQuoteWarning({ ...row, live_quote_at: now + 1 }, now), '行情时间异常');
  assert.equal(liveQuoteWarning({ ...row, live_quote_at: null }, now), '暂无新鲜行情');
  assert.equal(liveQuoteWarning({ ...row, live_price: 0 }, now), '暂无新鲜行情');
});

test('holding cost displays average cost per share and says when no shares are held', () => {
  assert.equal(costDetails({ cost_price: 9, quantity: 100 }).value, '9.00');
  assert.equal(costDetails({ cost_price: 10.125, quantity: 100 }).value, '10.125');
  assert.equal(costDetails({ value: 213000, pnl: -19000, quantity: 200 }).value, '11.60');
  assert.equal(costDetails({ value: 213000, pnl: -19000, quantity: 200 }).title.includes('总成本 2,320.00 元'), true);
  assert.equal(costDetails({ cost_price: null, quantity: 0 }).value, '—');
  assert.equal(costDetails({ cost_price: null, quantity: 0 }).note, '未持仓');
  assert.equal(costDetails({ cost_price: null, quantity: 100 }).note, '成本不可用');
});

test('daily-bar experiment stays live outside quote hours but requires a fresh heartbeat', () => {
  const daily = { mode: 'daily_bar', live: true, label: '日线实验运行中', message: '数据截至 20261230 · 本周模拟入金 +3000 元', updated_at: now - 2000 };
  const afterClose = Date.parse('2026-12-25T15:30:00+08:00');
  const current = health({ tick_status: { ...daily, updated_at: afterClose - 2000 } }, afterClose);
  assert.equal(current.state, 'live');
  assert.equal(current.label, '日线实验运行中');
  assert.match(current.message, /数据截至 20261230.*本周模拟入金 \+3000 元/);
  assert.equal(health({ tick_status: daily, quote_at: null, quote_age_ms: null }).state, 'live');
  assert.equal(health({ tick_status: { ...daily, live: false } }).state, 'stale');
  assert.equal(health({ tick_status: { ...daily, updated_at: now - 90_001 } }).state, 'error');
  assert.equal(health({ tick_status: { ...daily, updated_at: now + 1 } }).state, 'error');
  assert.equal(health({ tick_status: { ...daily, stopped: true } }).state, 'error');
  assert.equal(health({ writer_running: false, tick_status: daily }).state, 'error');
});

test('a legacy snapshot needs a fresh, confirmed strategy Tick for this holding', () => {
  const position = { symbol: '300982.SZ', price: 10590, quote_at: now - 2000 };
  const tick = { ...liveTick, symbols: [position.symbol] };
  const snapshot = { ...record, tick_status: tick, positions: [position], targets: [] };
  const read = (changes = {}) => displayQuotes({ ...snapshot, ...changes }, new Map(), now).get(position.symbol);
  const details = quoteDetails(read(), true, 10000, now);
  assert.equal(details.value, '10.59');
  assert.match(details.note, /策略 Tick.*10:29:58/);
  assert.equal(quoteDetails(read(), true, 10000, now + 9000).value, '—');
  for (const changes of [{ writer_running: false }, { tick_status: null },
    ...[{ symbols: ['600155.SH'] }, { stopped: true }, { live: false }, { probe: true },
      { updated_at: now - 11000 }, { updated_at: now + 1 }].map(t => ({ tick_status: { ...tick, ...t } })),
    { positions: [], targets: [position] },
    ...[{ quote_at: now - 10001 }, { quote_at: now + 5 }, { price: null },
      { live_price: null, live_quote_at: null }].map(p => ({ positions: [{ ...position, ...p }] })),
  ]) assert.equal(read(changes), undefined);
});

test('a missed QMT refresh retains only a recent independent trade with the original time', () => {
  const row = { symbol: '600155.SH', price: 5000, quote_at: now, live_price: 4.64, live_quote_at: now - 3000 };
  const data = { positions: [row], targets: [] };
  const cache = displayQuotes(data, new Map(), now);
  const gap = { ...row, live_price: null, live_quote_at: null };
  const missed = { positions: [], targets: [gap, { ...gap, symbol: '300982.SZ' }] };
  const next = displayQuotes(missed, cache, now);
  assert.equal(next.size, 1);
  const detail = quoteDetails(next.get(row.symbol), true, 10000, now);
  assert.equal(detail.value, '4.64');
  assert.match(detail.note, /上次 Tick.*10:29:57/);
  assert.equal(displayQuotes(missed, next, now + 57001).size, 0);
  assert.equal(displayQuotes(missed, new Map(), now).size, 0);
  assert.equal(quoteDetails(displayQuotes(data, next, now).get(row.symbol), true, 10000, now).note, '10:29:57');
  assert.equal(gap.live_price, null);
});

test('ledger quote conversion remains valid independently of holding cost', () => {
  const row = { price: 560, quote_at: now - 86400000, live_price: 0.45, live_quote_at: now - 3000 };
  const ledger = quoteDetails(row, false, 10000, now);
  const market = quoteDetails(row, true, 10000, now);
  assert.equal(ledger.value, '0.56');
  assert.match(ledger.note, /过期.*12-24 10:30/);
  assert.equal(market.value, '0.45');
  assert.equal(market.note, '10:29:57');
  assert.match(market.title, /QMT.*12-25 10:29:57/);
  assert.equal(quoteDetails({ ...row, live_price: 1.325 }, true, 10000, now).value, '1.325');
  assert.equal(quoteDetails(row, true, 10000, now + 60000).value, '—');
  assert.equal(quoteDetails({ price: 560, quote_at: now }, true, 10000, now).value, '—');
  assert.equal(quoteDetails({ ...row, price: null }, false, 10000, now).value, '—');
});

test('QMT prices are not carried into lunch, after close or into a saved snapshot', () => {
  for (const closed of ['11:30:00', '15:00:00']) {
    const at = Date.parse(`2026-12-25T${closed}+08:00`);
    assert.equal(quoteDetails({ live_price: 5, live_quote_at: at - 3000 }, true, 10000, at).value, '—');
  }
});

const trackerTick = { ...liveTick, mode: 'tfregime25a', probe: true, outside: false,
  message: '日线核验通过，等待盘前预案', latest_tick: now - 1000 };
const tracker = { position_quote_count: 0, held_quotes: [], quote_at: null,
  quote_age_ms: null, tick_status: trackerTick };

test('forward tracker distinguishes explicit probes, candidate ticks and portfolio marks', () => {
  assert.match(quoteSource(tracker), /^探针行情 12-25 10:29:59$/);
  assert.match(quoteSource({ ...tracker, tick_status: { ...trackerTick, latest_tick: null } }), /^探针行情 —$/);
  for (const probe of [false, undefined]) {
    assert.match(quoteSource({ ...tracker, tick_status: { ...trackerTick, probe } }), /^候选行情 12-25 10:29:59$/);
  }
  assert.match(quoteSource({ ...tracker, position_quote_count: 1 }), /^账本行情 —$/);
  assert.match(quoteSource({ quote_at: now - 3000 }), /^账本行情 12-25 10:29:57$/);
});

test('forward tracker displays fresh subscription timing and plan status independently of valuations', () => {
  const probe = health(tracker);
  assert.equal(probe.state, 'live');
  assert.match(probe.message, /探针.*日线核验通过/);
  assert.doesNotMatch(probe.message, /最近账本报价/);
  const candidate = health({ ...tracker, tick_status: { ...trackerTick, probe: false } });
  assert.equal(candidate.state, 'live');
  assert.match(candidate.message, /候选.*日线核验通过/);
  const failed = health({ ...tracker, tick_status: {
    ...trackerTick, message: '盘前准备失败：沪深交易日历缺失 20261225',
  } });
  assert.match(failed.message, /盘前准备失败：沪深交易日历缺失 20261225/);
  for (const latest_tick of [null, now + 1000, now - 10_001])
    assert.equal(health({ ...tracker, tick_status: { ...trackerTick, latest_tick } }).state, 'stale');
  assert.equal(health({ ...tracker, writer_running: false }).state, 'error');
  assert.equal(health({ ...tracker, tick_status: { ...trackerTick, updated_at: now - 91_000 } }).state, 'error');
  assert.equal(health({ ...tracker, tick_status: { ...trackerTick, live: false } }).state, 'stale');
  assert.equal(health({ tick_status: trackerTick, held_quotes: [now, now - 10_001] }).state, 'stale');
});

test('forward tracker respects its own schedule and keeps daily verification visible outside trading hours', () => {
  const early = Date.parse('2026-12-25T09:32:00+08:00');
  assert.equal(health({ ...tracker, tick_status: { ...trackerTick, latest_tick: early, updated_at: early } }, early).state, 'live');
  const closed = health({ ...tracker, tick_status: { ...trackerTick, outside: true, live: false, label: '等待交易时段' } });
  assert.equal(closed.outside, true);
  assert.equal(closed.label, '等待交易时段');
  assert.match(closed.message, /日线核验通过/);
  assert.equal(comparisonStatus([{ name: 'TF', writer_running: true, health: closed }]).label, '非策略行情时段');
});

test('benchmark snapshots at lunch are identified separately from current intraday quotes', () => {
  assert.equal(benchmarkSnapshotKind(Date.parse('2026-12-25T12:15:00+08:00')), '午间快照');
  assert.equal(benchmarkSnapshotKind(Date.parse('2026-12-25T13:30:00+08:00')), '盘中快照');
  assert.equal(benchmarkSnapshotKind(Date.parse('2026-12-25T11:29:59+08:00')), '盘中快照');
});

test('the plan date and previous wait are distinct from the time of the latest quote', () => {
  assert.equal(dateLabel('20261217'), '2026-12-17');
  assert.equal(dateLabel(null), '—');
  const result = health({ last_signal_day: '20261217', plan_day: '20261217',
    last_wait: { updated_at: now - 60000, message: '等待报价' } });
  assert.match(result.message, /最近计划 2026-12-17 · 上次等待记录 12-25 10:29:00 · 等待报价/);
  assert.doesNotMatch(result.message, /最近信号/);
});

test('comparison only summarizes selected rows and keeps stopped workers visible at lunch', () => {
  const lunch = now + 5400000;
  const active = { name: 'K9', writer_running: true, health: health({}, lunch) };
  const stopped = { name: 'ETF', writer_running: false, health: health({ writer_running: false }, lunch) };
  assert.equal(comparisonStatus([active]).label, '非策略行情时段');
  assert.equal(comparisonStatus([active, stopped]).state, 'error');
  assert.match(comparisonStatus([active, stopped]).message, /1\/2.*ETF（实验已停止）/);
  assert.equal(comparisonStatus([]).label, '未选择实验');
  assert.equal(comparisonStatus([{ ...active, health: health() }]).state, 'live');
});

test('delayed responses and invalid tick times do not appear current', () => {
  assert.equal(health({}, now + 8001).state, 'stale');
  assert.equal(health({ quote_age_ms: undefined }).state, 'stale');
  for (const updated_at of [null, undefined, now + 1000])
    assert.equal(health({ tick_status: { ...liveTick, updated_at } }).state, 'error');
});

test('security search matches code, name and industry and ignores surrounding whitespace', () => {
  const row = { symbol: '600519.SH', name: '贵州茅台', industry: '必需消费' };
  assert.equal(matchesSecurity(row, ''), true);
  assert.equal(matchesSecurity(row, '   '), true);
  assert.equal(matchesSecurity(row, '600519'), true);
  assert.equal(matchesSecurity(row, 'sh'), true);
  assert.equal(matchesSecurity(row, '茅台'), true);
  assert.equal(matchesSecurity(row, '必需'), true);
  assert.equal(matchesSecurity(row, ' 必需消费 '), true);
  assert.equal(matchesSecurity(row, '科技'), false);
});

test('missing labels never produce a false match on the search text', () => {
  const row = { symbol: '601956.SH', name: '测试股票', industry: null };
  assert.equal(matchesSecurity(row, '601956'), true);
  assert.equal(matchesSecurity(row, '测试'), true);
  assert.equal(matchesSecurity(row, 'null'), false);
  assert.equal(matchesSecurity(row, 'undefined'), false);
  assert.equal(matchesSecurity({ symbol: '510300.SH' }, '510300'), true);
  assert.equal(matchesSecurity({ symbol: '510300.SH', name: null, industry: '指数基金 · 沪深300' }, '沪深300'), true);
});

