export const get = (id) => document.getElementById(id);
const number = new Intl.NumberFormat('zh-CN');
export const price = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
const money = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});
export function timestamp(value) {
  if (!value) return '—';
  const parts = Object.fromEntries(clock.formatToParts(value).map(({ type, value }) => [type, value]));
  return `${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
}
function quoteInfo(snapshot) {
  const tick = snapshot.tick_status;
  if (tick?.mode === 'tfregime25a' && snapshot.position_quote_count === 0) {
    return { source: tick.probe === true ? '探针行情' : '候选行情', at: tick.latest_tick };
  }
  return { source: '账本行情', at: snapshot.quote_at, ageAtRead: snapshot.quote_age_ms ?? null };
}
export function quoteSource(snapshot) {
  const tick = snapshot.tick_status;
  if (tick?.mode === 'daily_bar') {
    if (/^\d{8}$/.test(tick.data_through ?? '')) return `日线截至 ${dateLabel(tick.data_through)}`;
    const at = tick.latest_tick ?? snapshot.quote_at;
    return at ? `日线截至 ${timestamp(at).slice(0, 5)}` : '等待日线核验';
  }
  const { source, at } = quoteInfo(snapshot);
  return `${source} ${timestamp(Number.isFinite(at) ? at : null)}`;
}
export function dateLabel(day) {
  return /^\d{8}$/.test(day ?? '') ? `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6, 8)}` : '—';
}
export const yuan = (cents) => cents == null ? '—' : money.format(cents / 100);
export const count = (value) => value == null ? '—' : number.format(value);
export const signed = (value, format) => `${value > 0 ? '+' : ''}${format(value)}`;
export const percent = (value) => `${(value * 100).toFixed(2)}%`;
export const tone = (value) => value > 0 ? 'gain' : value < 0 ? 'loss' : '';

export function poolSample(pool) {
  if (!Number.isSafeInteger(pool?.count) || pool.count < 0 || dateLabel(pool.day) === '—') return '';
  return `${dateLabel(pool.day)} · ${count(pool.count)} 只`;
}

export function listedCoverage(tick) {
  const { listed_total: total, listed_in_model: included } = tick ?? {};
  if (tick?.mode !== 'daily_bar' || !Number.isSafeInteger(total) || total <= 0 ||
      !Number.isSafeInteger(included) || included < 0 || included > total) return '';
  return `在市覆盖 ${count(included)} / ${count(total)} 只 · 未覆盖 ${count(total - included)} 只`;
}

const shortNames = new Map([
  ['transformer-small-paper', 'Transformer 小资金'], ['transformer-paper', 'Transformer'],
  ['etf-5000-paper', 'ETF 组合'], ['factor-combo-20261209', '三因子组合'],
  ['tfregime25a', 'TFRegime25a 主板'], ['tfregime25a-full-a-100k', 'TFRegime25a 全 A v2'],
]);
export const shortName = (row) => row.pool?.title || shortNames.get(row.id) || row.name;

const performanceValue = (point) => point.unit_nav ?? point.equity;

export function dailyReturn(history) {
  if (history.length < 2) return null;
  const prior = performanceValue(history.at(-2));
  return prior > 0 ? (performanceValue(history.at(-1)) - prior) / prior : null;
}

export function cumulativeReturn(row) {
  if (!row.history?.length) return null;
  return row.funding ? row.funding.unit_nav - 1 : (row.equity - row.initial_cash) / row.initial_cash;
}

export function compareHistory(rows, common) {
  const histories = rows.filter((row) => row.history?.length >= 2).map((row) => ({
    row, equity: new Map(row.history.map((point) => [point.day, performanceValue(point)])),
  }));
  const dates = new Set(histories.flatMap(({ equity }) => [...equity.keys()]));
  const days = [...dates].sort().filter((day) => !common || histories.every(({ equity }) => equity.has(day)));
  const series = new Map();
  if (days.length < 2) return { days, series };
  for (const { row, equity } of histories) {
    const start = common ? days[0] : row.history[0].day;
    const end = common ? days.at(-1) : row.history.at(-1).day;
    const base = equity.get(start);
    if (!(base > 0)) continue;
    let peak = base;
    let drawdown = 0;
    let change;
    const values = days.map((day) => {
      const current = equity.get(day);
      if (current == null) return null;
      peak = Math.max(peak, current);
      drawdown = Math.min(drawdown, (current - peak) / peak);
      change = (current - base) / base;
      return change;
    });
    series.set(row.id, { name: row.name, color: row.color, values, drawdown, change, start, end });
  }
  return { days, series };
}

const sessionClock = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Shanghai', weekday: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});
function weekdayTime(now) {
  const parts = Object.fromEntries(sessionClock.formatToParts(now).map(({ type, value }) => [type, value]));
  return ['Sat', 'Sun'].includes(parts.weekday) ? '' : `${parts.hour}${parts.minute}${parts.second}`;
}
function inQuoteSession(now) {
  const time = weekdayTime(now);
  return (time >= '093500' && time < '112500') || (time >= '130000' && time < '145000');
}

function runtimeStatus(snapshot, now) {
  const tick = snapshot.tick_status;
  const running = '实验进程运行中';
  if (snapshot.writer_running === false) {
    return { state: 'error', label: '实验已停止', message: '实验进程已停止，显示账本保留的最近数据。' };
  }
  if (snapshot.writer_running !== true) {
    return { state: 'error', label: '无法确认实验进程', message: '账本可读，但无法确认是否有模拟进程持有写锁。' };
  }
  if (tick?.stopped) {
    return { state: 'error', label: '上次 Tick 已停止', message: `${running} · 等待新心跳 · ${tick.message || '上次订阅已停止'}` };
  }
  if (tick?.mode === 'daily_bar') {
    // Daily-bar experiments are evaluated after each completed session; they do
    // not depend on fresh intraday quotes, but the worker must keep heartbeating.
    const heartbeatAge = now - tick.updated_at;
    if (!Number.isFinite(tick.updated_at) || heartbeatAge < 0) {
      return { state: 'error', label: '模拟进程心跳时间异常', message: running };
    }
    if (heartbeatAge > 90_000) {
      return { state: 'error', label: '模拟进程心跳超时', message: `账本写锁仍被占用 · 最近心跳 ${timestamp(tick.updated_at)}` };
    }
    const waiting = !tick.live && !tick.verification_pending && tick.label === '等待完整日线' &&
      /^\d{8}$/.test(tick.data_through ?? '');
    if (tick.label === '模拟实验轮询异常') return { state: 'error', label: tick.label, message: tick.message || running };
    const detail = (tick.message || '日线实验按完整交易日收盘后更新。').replace(
      /^等待收盘后完整数据 (\d{8})，当前覆盖 (\d+) 只$/,
      (_, day, size) => `${dateLabel(day)} 日线已入库 ${count(Number(size))} 条，等待完整数据`);
    return { state: tick.live ? 'live' : 'stale', waiting, label: tick.label || '日线模拟实验',
      message: `${running} · ${detail}` };
  }
  const maxAge = snapshot.max_quote_age_ms ?? 10_000;
  const stale = snapshot.held_quotes?.filter((t) => !t || now < t || now - t > maxAge).length
    ?? snapshot.stale_position_quotes ?? 0;
  const total = snapshot.position_quote_count ?? snapshot.held_quotes?.length ?? stale;
  const coverage = stale ? ` · ${stale}/${total} 只持仓报价已过期或无效` : '';
  const tracker = tick?.mode === 'tfregime25a';
  if (!tracker && !inQuoteSession(now)) {
    return { state: 'stale', outside: true, label: '非策略行情时段', message: `${running} · 盘外展示最近账本估值` };
  }
  if (tick) {
    const heartbeatAge = now - tick.updated_at;
    if (!Number.isFinite(tick.updated_at) || heartbeatAge < 0) {
      return { state: 'error', label: '模拟进程心跳时间异常', message: `${running}${coverage}` };
    }
    if (heartbeatAge > 90_000) {
      return { state: 'error', label: '模拟进程心跳超时', message: `账本写锁仍被占用 · 最近心跳 ${timestamp(tick.updated_at)}${coverage}` };
    }
    if (tracker && tick.outside) {
      return { state: 'stale', outside: true, label: tick.label || '非策略行情时段', message: running };
    }
    if (!tick.live) return { state: 'stale', label: tick.label || '等待行情', message: [running, !tracker && tick.message].filter(Boolean).join(' · ') + coverage };
  }
  const { source, at, ageAtRead = now - at } = quoteInfo(snapshot);
  const age = now - at;
  if (!Number.isFinite(at) || !Number.isFinite(ageAtRead) || age < 0 || ageAtRead < 0 ||
      age > maxAge || ageAtRead > maxAge) {
    const label = !at ? '等待行情' : age < 0 || ageAtRead < 0 ? '报价时间异常' : '行情暂无更新';
    return { state: 'stale', label, message: `${running} · ${source}暂无有效更新${coverage}` };
  }
  const message = `${running} · 最近${source}距今 ${Math.round(age / 1000)} 秒`;
  if (stale) {
    return { state: 'stale', label: `持仓报价过期或无效（${stale}/${total}）`, message };
  }
  return { state: 'live', label: tick?.label || '行情已更新', message };
}

export function experimentStatus(snapshot, now = Date.now()) {
  const health = runtimeStatus(snapshot, now);
  const wait = snapshot.last_wait;
  // Ledger.set_plan writes last_signal_day together with the plan. It does
  // not tell us when the model finished computing its most recent signal.
  const planDay = snapshot.plan_day ?? snapshot.signal_day;
  const plan = planDay ? `最近计划 ${dateLabel(planDay)}` : '暂无调仓计划';
  const note = wait ? `上次等待记录 ${timestamp(wait.updated_at)} · ${wait.message}` : '';
  const tick = snapshot.tick_status;
  const progress = tick?.mode === 'tfregime25a' && health.state !== 'error' && tick.message;
  health.message = [health.message, progress, plan, note].filter(Boolean).join(' · ');
  if (health.waiting) health.message = `实验进程运行中 · 等待交易日历和收盘数据更新，错过的开盘不补单 · ${plan}`;
  return health;
}

export function comparisonStatus(rows) {
  if (!rows.length) return { state: 'stale', label: '未选择实验', message: '' };
  const problems = rows.filter(({ health }) => !health.outside && !health.waiting && health.state !== 'live');
  const running = rows.filter(({ writer_running }) => writer_running === true).length;
  const overview = `已选实验中 ${running}/${rows.length} 个进程运行中 · 曲线使用最近账本估值`;
  if (!problems.length) {
    if (rows.some(({ health }) => health.waiting)) {
      return { state: 'stale', waiting: true, label: '等待完整日线', message: overview };
    }
    return rows.some(({ health }) => health.outside)
      ? { state: 'stale', label: '非策略行情时段', message: overview }
      : { state: 'live', label: '行情已更新', message: overview };
  }
  const error = problems.some(({ health }) => health.state === 'error');
  const names = problems.map(({ name, health }) => `${name}（${health.label}）`);
  return { state: error ? 'error' : 'stale', label: error ? '实验状态异常' : '行情更新不完整',
    message: `${overview}。请检查${names.join('、')}。` };
}

export function quoteWarning(row, maxAge = 10_000, now = Date.now()) {
  if (!Number.isFinite(row.price) || row.price <= 0 || !Number.isFinite(row.quote_at)) return '暂无报价';
  const age = now - row.quote_at;
  if (age < 0) return '报价时间异常';
  if (age > maxAge) return age < 60_000 ? '报价过期' : `报价过期 · ${Math.floor(age / 60_000)} 分前`;
  return '';
}

export function liveQuoteWarning(row, now = Date.now(), maxAge = 60_000) {
  if (!('live_price' in row)) return '服务未更新';
  const time = weekdayTime(now);
  if (!((time >= '093000' && time < '113000') || (time >= '130000' && time < '150000')))
    return '非交易时段';
  if (!Number.isFinite(row.live_price) || row.live_price <= 0 || !Number.isFinite(row.live_quote_at))
    return '暂无新鲜行情';
  const age = now - row.live_quote_at;
  if (age < 0) return '行情时间异常';
  return age > maxAge || now > row.validUntil ? '实时行情过期' : '';
}

// Keep only quotes for the current response. The caller clears the map on account changes.
export function displayQuotes(snapshot, previous, now = Date.now()) {
  const quotes = new Map();
  const tick = snapshot.tick_status;
  const maxAge = Math.min(snapshot.max_quote_age_ms ?? 10_000, 10_000);
  const connected = snapshot.writer_running === true && tick?.live === true && !tick.stopped &&
    !tick.probe && Array.isArray(tick.symbols) && Number.isFinite(tick.updated_at) &&
    tick.updated_at <= now && now - tick.updated_at <= maxAge && inQuoteSession(now);
  for (const row of [...snapshot.positions, ...snapshot.targets]) {
    if (quotes.has(row.symbol)) continue;
    if (!('live_price' in row)) {
      // The legacy Tick writer reports the exact symbols with fresh QMT marks.
      // Never infer liveness from a ledger price alone or from a previous plan.
      if (connected && snapshot.positions.includes(row) && tick.symbols.includes(row.symbol) &&
          !quoteWarning(row, maxAge, now)) {
        quotes.set(row.symbol, {
          live_price: row.price / 1000, live_quote_at: row.quote_at, source: '策略 Tick',
          validUntil: Math.min(row.quote_at, tick.updated_at) + maxAge,
        });
      }
    } else if (!liveQuoteWarning(row, now)) {
      quotes.set(row.symbol, { live_price: row.live_price, live_quote_at: row.live_quote_at });
    } else {
      const last = previous.get(row.symbol);
      if (last && last.source !== '策略 Tick' && !liveQuoteWarning(last, now)) {
        quotes.set(row.symbol, { ...last, source: '上次 Tick' });
      }
    }
  }
  return quotes;
}

export function quoteDetails(row, live, maxAge = 10_000, now = Date.now()) {
  const warning = live ? liveQuoteWarning(row, now) : quoteWarning(row, maxAge, now);
  const at = live ? row.live_quote_at : row.quote_at;
  const source = live ? row.source || 'QMT 最新价' : '账本报价';
  // The ledger stores thousandths of a yuan. QMT lastPrice is already in yuan.
  const amount = live ? row.live_price : row.price / 1000;
  if (!Number.isFinite(amount) || amount <= 0 || (live && warning)) {
    return { value: '—', note: warning, title: `${source} · ${warning}`, warning: false };
  }
  const stamp = timestamp(at);
  const expired = Number.isFinite(at) && now - at > maxAge;
  const time = live && row.source ? `${source} · ${stamp.slice(6)}` : stamp.slice(6);
  const note = expired && !live ? `过期 · ${stamp.slice(0, 11)}` : warning || time;
  return { value: price.format(amount), note, title: `${source}时间 ${stamp}`, warning: Boolean(warning) };
}

export function costDetails(row) {
  const costPrice = Number.isFinite(row.cost_price) ? row.cost_price
    : Number.isFinite(row.value) && Number.isFinite(row.pnl) && row.quantity
      ? (row.value - row.pnl) / (row.quantity * 100) : null;
  if (!Number.isFinite(costPrice) || costPrice <= 0 || !row.quantity) {
    const note = row.quantity ? '成本不可用' : '未持仓';
    return { value: '—', note, title: '持仓成本 · ' + note };
  }
  return {
    value: price.format(costPrice),
    note: '每股均价',
    title: '持仓成本 · ' + count(row.quantity) + ' 股 · 总成本 ' +
      money.format(costPrice * row.quantity) + ' 元',
  };
}

export function benchmarkSnapshotKind(now = Date.now()) {
  const parts = Object.fromEntries(sessionClock.formatToParts(now).map(({ type, value }) => [type, value]));
  const time = `${parts.hour}${parts.minute}${parts.second}`;
  return time >= '113000' && time < '130000' ? '午间快照' : '盘中快照';
}

export function text(id, value) {
  const element = get(id);
  if (element.textContent !== value) element.textContent = value;
}

export function status(state, label, message = '') {
  get('status').dataset.state = state;
  get('notice').dataset.state = state;
  text('status', label);
  text('notice', message);
  get('notice').hidden = !message;
}

export async function api(route, signal) {
  const response = await fetch(route, { cache: 'no-store', signal });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || '无法获取账本数据。');
  return body;
}

export function experimentsChanged(previous, entries) {
  return previous.length !== entries.length ||
    entries.some(({ id, name }, i) => id !== previous[i].id || name !== previous[i].name);
}

export function experimentSelection(entries, id) {
  if (!Array.isArray(entries) || !entries.length) throw new Error('实验列表为空，请检查看板配置。');
  const selected = id ? entries.find((entry) => entry.id === id) : entries[0];
  const query = selected === entries[0] ? '' : `?experiment=${encodeURIComponent(id)}`;
  return { selected, query };
}

export function matchesSecurity(row, keyword) {
  const term = keyword.trim().toUpperCase();
  if (!term) return true;
  return [row.symbol, row.name, row.industry].some((value) =>
    typeof value === 'string' && value.toUpperCase().includes(term));
}

export function tableCell(value, heading) {
  const td = document.createElement('td');
  td.setAttribute('role', 'cell');
  if (heading) {
    const label = document.createElement('span');
    label.className = 'cell-label';
    label.setAttribute('aria-hidden', 'true');
    label.textContent = heading;
    td.append(label);
  }
  td.append(value);
  return td;
}

const dayLabel = (day) => `${day.slice(4, 6)}-${day.slice(6, 8)}`;

export function createChart(kind) {
  const rates = kind === 'returns';
  let nav = false;
  const canvas = get('history');
  const context = canvas.getContext('2d');
  const tooltip = get('chart-tooltip');
  let days = [];
  let series = [];
  let xs = [];
  let pointer = null;

  function showTooltip() {
    tooltip.hidden = pointer == null || !xs.length;
    if (tooltip.hidden) return;
    let index = 0;
    for (let i = 1; i < xs.length; i++) {
      if (Math.abs(xs[i] - pointer) < Math.abs(xs[index] - pointer)) index = i;
    }
    const lines = series.filter((line) => line.values[index] != null).map((line) => {
      const value = line.values[index];
      return rates ? `${line.name}  ${signed(value, percent)}` : nav ? value.toFixed(4) : `¥${money.format(value)}`;
    });
    text('chart-tooltip', [dayLabel(days[index]), ...lines].join(rates ? '\n' : ' · '));
    tooltip.classList.toggle('align-left', index >= xs.length / 2);
  }

  function draw() {
    if (!context) return;
    const { width, height } = canvas.getBoundingClientRect();
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    xs = [];
    tooltip.hidden = true;
    if (!series.length || width < 100 || !height) return;

    const values = series.flatMap((line) => line.values.filter((v) => v != null));
    const min = Math.min(...values);
    const max = Math.max(...values);
    const padding = Math.max((max - min) * .16, rates || nav ? .0002 : 2);
    const low = min - padding;
    const high = max + padding;
    const label = rates ? percent : nav ? (value) => value.toFixed(4) : (value) => number.format(Math.round(value));
    context.font = '12px Inter, "Segoe UI", sans-serif';
    const right = width - 12;
    const left = Math.max(context.measureText(label(high)).width, context.measureText(label(low)).width) + 12;
    const top = 12;
    const bottom = height - 25;
    const yAt = (value) => top + (high - value) * (bottom - top) / (high - low);
    const ticks = rates ? 5 : 4;
    context.fillStyle = '#a9bdb0';
    context.textBaseline = 'middle';
    context.textAlign = 'left';
    for (let i = 0; i < ticks; i++) {
      const value = high - i * (high - low) / (ticks - 1);
      const y = yAt(value);
      context.fillText(label(value), 0, y);
      context.beginPath();
      context.moveTo(left, y);
      context.lineTo(right, y);
      context.strokeStyle = '#2a4439';
      context.stroke();
    }
    if (rates) {
      context.setLineDash([4, 4]);
      context.strokeStyle = '#78988a';
      context.beginPath();
      context.moveTo(left, yAt(0));
      context.lineTo(right, yAt(0));
      context.stroke();
      context.setLineDash([]);
    }
    xs = days.map((_, i) => days.length === 1 ? (left + right) / 2 : left + i * (right - left) / (days.length - 1));
    const step = Math.ceil(days.length / Math.max(1, Math.floor((right - left) / 70)));
    for (let i = 0; i < days.length; i++) {
      if (i && i !== days.length - 1 && (!rates || i % step || days.length - 1 - i < step)) continue;
      context.textAlign = days.length === 1 ? 'center' : !i ? 'left' : i === days.length - 1 ? 'right' : 'center';
      context.fillText(dayLabel(days[i]), xs[i], bottom + 15);
    }
    for (const line of series) {
      const path = new Path2D();
      line.values.forEach((value, i) => {
        if (value == null) return;
        if (line.values[i - 1] == null) path.moveTo(xs[i], yAt(value));
        else path.lineTo(xs[i], yAt(value));
      });
      if (!rates) {
        const area = new Path2D(path);
        area.lineTo(xs.at(-1), bottom);
        area.lineTo(xs[0], bottom);
        area.closePath();
        const fill = context.createLinearGradient(0, top, 0, bottom);
        fill.addColorStop(0, '#a8eb7740');
        fill.addColorStop(1, '#a8eb7708');
        context.fillStyle = fill;
        context.fill(area);
      }
      context.strokeStyle = line.color;
      context.setLineDash(line.dash ?? []);
      context.lineWidth = line.dash ? 2 : 2.5;
      context.stroke(path);
      context.setLineDash([]);
      context.fillStyle = line.color;
      line.values.forEach((value, i) => {
        if (value == null || (days.length > 12 && line.values[i + 1] != null)) return;
        if (line.dash) {
          context.fillRect(xs[i] - 2.5, yAt(value) - 2.5, 5, 5);
          return;
        }
        context.beginPath();
        context.arc(xs[i], yAt(value), 3.5, 0, Math.PI * 2);
        context.fill();
      });
    }
    showTooltip();
  }

  new ResizeObserver(draw).observe(canvas);
  canvas.addEventListener('pointermove', (event) => {
    pointer = event.clientX - canvas.getBoundingClientRect().left;
    showTooltip();
  });
  canvas.addEventListener('pointerleave', () => {
    pointer = null;
    tooltip.hidden = true;
  });
  return (dates, lines, emptyLabel, unitNav = false) => {
    nav = unitNav;
    days = dates;
    series = lines;
    get('chart-empty').hidden = series.length > 0;
    text('chart-empty', emptyLabel);
    const description = rates ? `区间收益率走势：${series.map((line) => line.name).join('、') || emptyLabel}`
      : series.length ? nav ? `单位净值走势，最近净值 ${series[0].values.at(-1).toFixed(4)}`
        : `账户权益走势，最近估值 ${money.format(series[0].values.at(-1))} 元` : emptyLabel;
    canvas.setAttribute('aria-label', description);
    draw();
  };
}
