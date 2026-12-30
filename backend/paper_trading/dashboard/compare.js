import {
  api, benchmarkSnapshotKind, compareHistory, comparisonStatus, count, createChart, cumulativeReturn, dateLabel, experimentsChanged, experimentStatus, get, listedCoverage, percent, poolSample, quoteSource, shortName, signed, status, tableCell, text, timestamp, tone, yuan,
} from '/shared.js';

const plot = createChart('returns');
const palette = ['#a8eb77', '#65d6dd', '#ffbd72', '#c2a5ff', '#ff889e', '#86adff', '#50dfa0'];
const benchmarks = [
  { id: '000001.SH', name: '上证指数', color: '#e3ebe6', dash: [8, 5] },
  { id: '000688.SH', name: '科创50', color: '#ffdc60', dash: [5, 4] },
  { id: '399006.SZ', name: '创业板指', color: '#80adff', dash: [11, 4, 3, 4] },
];
const accountHeadings = [...document.querySelectorAll('thead th')];
const date = (day) => `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6, 8)}`;
const rate = (value) => value == null ? '—' : signed(value, percent);
const indexReturn = (prices, start, end) => prices?.[start] > 0 && prices[end] > 0
  ? (prices[end] - prices[start]) / prices[start] : null;
const url = new URL(location.href);
const params = url.searchParams;
const refreshButton = get('refresh');
let accounts = [];
let quotes = null;
let quoteError = '';
let timer;
let readError = '';

function benchmarkLines(days, selected) {
  const lines = [];
  const gaps = [];
  const live = [];
  for (const index of benchmarks) {
    const quote = quotes?.[index.id];
    const values = days.map((day) => indexReturn(quote?.prices, days[0], day));
    const change = days.length >= 2 ? values.at(-1) : null;
    const label = get(`rate-${index.id}`);
    label.textContent = rate(change);
    label.className = tone(change);
    if (!selected.includes(index)) continue;
    if (quote?.tick_at && days.at(-1) === Object.keys(quote.prices).sort().at(-1)) live.push(quote.tick_at);
    if (days.length < 2) continue;
    if (values.includes(null)) gaps.push(index.name);
    if (values.filter((v) => v != null).length >= 2) lines.push({ ...index, values });
  }
  text('benchmark-source', quoteError ? 'QMT · 暂不可用' : !quotes ? '正在读取 QMT 指数…' : live.length
    ? `QMT · ${benchmarkSnapshotKind()} ${timestamp(Math.min(...live))}` : 'QMT · 指数日收盘');
  const warning = quoteError || (quotes && gaps.length ? `${gaps.join('、')} 部分日期缺少点位，不补价。` : '');
  text('benchmark-warning', warning);
  get('benchmark-warning').hidden = !warning || !selected.length;
  return lines;
}

function renderTable(rows, series, selected) {
  const indexHeadings = selected.map(({ name }) => {
    const th = document.createElement('th');
    th.scope = 'col';
    th.textContent = `较${name}`;
    return th;
  });
  const headings = [...accountHeadings.slice(0, 2), ...indexHeadings, ...accountHeadings.slice(2)];
  get('comparison-head').replaceChildren(...headings);
  const body = document.createDocumentFragment();
  for (const row of rows) {
    const tr = document.createElement('tr');
    tr.setAttribute('role', 'row');
    const link = document.createElement('a');
    link.href = `/?experiment=${encodeURIComponent(row.id)}`;
    link.textContent = shortName(row);
    link.title = row.name;
    link.style.setProperty('--swatch', row.color);
    const name = tableCell(link);
    const note = document.createElement('small');
    const last = row.history?.at(-1);
    const { health } = row;
    const valuation = last ? `${date(last.day)} · ${row.history.length} 个估值日` : '等待首次估值';
    note.textContent = row.error ? '账本读取失败' : `${valuation} · ${health.label} · ${quoteSource(row)}`;
    if (!last || (health.state !== 'live' && !health.waiting && !health.outside)) note.className = 'pending';
    if (row.pool) {
      const scope = document.createElement('small');
      scope.className = 'scope-line';
      const sample = poolSample(row.pool);
      scope.textContent = [row.pool.scope, row.pool.mode, sample && `候选 ${sample}`,
        listedCoverage(row.tick_status)].filter(Boolean).join(' · ');
      scope.title = row.pool.filters;
      name.append(scope);
    }
    name.append(note);
    if (!row.error && 'plan_day' in row) {
      const plan = document.createElement('small');
      plan.textContent = row.plan_day ? `最近计划 ${dateLabel(row.plan_day)}` : '暂无调仓计划';
      if (['tfregime25a', 'daily_bar'].includes(row.tick_status?.mode) && health.state !== 'error' && row.tick_status.message)
        plan.textContent += ` · ${row.tick_status.message}`;
      if (row.last_wait) plan.textContent += ` · 上次等待记录 ${timestamp(row.last_wait.updated_at)} · ${row.last_wait.message}`;
      name.append(plan);
    }
    tr.append(name);
    const curve = series.get(row.id);
    const total = cumulativeReturn(row);
    const excess = selected.map(({ id }) => {
      if (!curve) return null;
      const market = indexReturn(quotes?.[id]?.prices, curve.start, curve.end);
      return market == null ? null : curve.change - market;
    });
    const cells = [
      rate(curve?.change), ...excess.map((v) => v == null ? '—' : signed(v, (n) => `${(n * 100).toFixed(2)} pp`)),
      rate(curve?.drawdown), rate(total), yuan(row.funding?.principal_cents ?? row.initial_cash), yuan(row.equity),
      row.equity > 0 ? percent(row.market_value / row.equity) : '—', count(row.position_count),
    ];
    cells.forEach((value, i) => tr.append(tableCell(value, headings[i + 1].textContent)));
    [curve?.change, ...excess, null, total].forEach((v, i) => { tr.cells[i + 1].className = tone(v); });
    body.append(tr);
  }
  if (!rows.length) {
    const tr = document.createElement('tr');
    const cell = tableCell('请选择要对比的策略');
    cell.colSpan = headings.length;
    cell.className = 'empty';
    tr.append(cell);
    body.append(tr);
  }
  get('table-body').replaceChildren(body);
}

function selection(group, key, items) {
  const ids = params.has(key) ? new Set(params.get(key).split(',')) : null;
  for (const button of get(group).children) {
    button.setAttribute('aria-pressed', String(!ids || ids.has(button.value)));
  }
  return items.filter((item) => !ids || ids.has(item.id));
}

function render() {
  const common = params.get('basis') !== 'individual';
  const now = Date.now();
  const rows = selection('strategies', 'ids', accounts).map((row) => ({
    ...row, health: row.error ? { state: 'error', label: '账本读取失败' }
      : readError ? { state: 'error', label: '上次读取的数据' } : experimentStatus(row, now),
  }));
  const summary = comparisonStatus(rows);
  if (readError) status('error', '对比读取失败', readError);
  else status(summary.waiting || summary.label === '非策略行情时段' ? 'idle' : summary.state, summary.label, summary.message);
  const selected = selection('benchmarks', 'bench', benchmarks);
  const { days, series } = compareHistory(rows.map(row => ({ ...row, name: shortName(row) })), common);
  const indices = benchmarkLines(days, selected);
  get('common').setAttribute('aria-pressed', String(common));
  get('individual').setAttribute('aria-pressed', String(!common));
  text('toggle-all', rows.length === accounts.length ? '取消全选' : '全选');
  text('selection', `已选 ${rows.length} / ${accounts.length} 个策略 · ${series.size} 条策略曲线 · ${indices.length} 条基准线 · 最多 60 个估值日`);
  text('range', series.size ? `${date(days[0])} — ${date(days.at(-1))} · ${days.length} 个估值日` : '');
  const basis = common ? '按策略共同估值日对齐，以共同首日为基准。'
    : '策略从各自首日、指数虚线从图中首日起算，超额按各策略起止日计算。';
  text('basis-note', `${basis}不足两日不绘制策略。指数历史取收盘点位，与账本估值时刻可能不同。`);
  const empty = !rows.length ? '请选择要对比的策略'
    : common && rows.some((row) => row.history?.length >= 2) ? '共同估值日不足两天，请切换到「各自起点」或减少所选策略'
    : '等待至少两个估值日';
  plot(days, [...indices, ...series.values()], empty);
  renderTable(rows, series, selected);
}

function choose(key, ids, total) {
  if (ids.size === total) params.delete(key);
  else params.set(key, [...ids].join(','));
  history.replaceState(null, '', url);
  render();
}

function createFilters(group, key, items) {
  const container = get(group);
  container.replaceChildren(...items.map((item) => {
    const { id, name, color } = item;
    const button = document.createElement('button');
    button.type = 'button';
    button.value = id;
    button.textContent = group === 'strategies' ? shortName(item) : name;
    button.title = name;
    if (group === 'benchmarks') {
      const code = document.createElement('small');
      code.textContent = id;
      const value = document.createElement('strong');
      value.id = `rate-${id}`;
      value.textContent = '—';
      button.append(code, value);
    }
    button.style.setProperty('--swatch', color);
    button.addEventListener('click', () => {
      const selected = new Set([...container.querySelectorAll('[aria-pressed="true"]')].map((el) => el.value));
      if (selected.has(id)) selected.delete(id);
      else selected.add(id);
      choose(key, selected, items.length);
    });
    return button;
  }));
}

async function readBenchmarks() {
  try {
    quotes = await api('/api/benchmarks', AbortSignal.timeout(6000));
    quoteError = '';
  } catch (error) {
    quotes = {};
    quoteError = error.name === 'TimeoutError' ? '指数行情读取超时。' : error.message;
  }
}

async function refresh() {
  if (refreshButton.disabled) return;
  clearTimeout(timer);
  refreshButton.disabled = true;
  const reading = readBenchmarks();
  try {
    const data = await api('/api/compare', AbortSignal.timeout(6000));
    const changed = experimentsChanged(accounts, data);
    accounts = data.map((row, i) => ({ ...row, color: palette[i % palette.length] }));
    if (changed) {
      createFilters('strategies', 'ids', accounts);
      get('toggle-all').disabled = false;
      const origin = accounts.find((row) => row.id === params.get('experiment'));
      get('overview-link').href = origin ? `/?experiment=${encodeURIComponent(origin.id)}` : '/';
    }
    readError = '';
    render();
    await reading;
    render();
  } catch (error) {
    const reason = error.name === 'TimeoutError' ? '读取超时。' : error.message;
    readError = accounts.length ? `${reason} 正在显示上次成功读取的数据。` : reason;
    if (accounts.length) render();
    else status('error', '对比读取失败', readError);
    if (!accounts.length) text('selection', '未能读取模拟账本，正在重试。');
  } finally {
    refreshButton.disabled = false;
    timer = setTimeout(refresh, 5000);
  }
}

for (const mode of ['common', 'individual']) {
  get(mode).addEventListener('click', () => {
    if (mode === 'common') params.delete('basis');
    else params.set('basis', mode);
    history.replaceState(null, '', url);
    render();
  });
}
get('toggle-all').addEventListener('click', () => {
  const ids = get('strategies').querySelector('[aria-pressed="false"]') ? accounts.map((row) => row.id) : [];
  choose('ids', new Set(ids), accounts.length);
});
createFilters('benchmarks', 'bench', benchmarks);
refreshButton.addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refresh();
  else clearTimeout(timer);
});
refresh();
