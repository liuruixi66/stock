'use strict';

const get = (id) => document.getElementById(id);
const picker = get('experiment');
const refreshButton = get('refresh');
const search = get('search');
const tabs = [...document.querySelectorAll('[role="tab"]')];
const canvas = get('history');
const context = canvas.getContext('2d');
const number = new Intl.NumberFormat('zh-CN');
const money = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const price = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});
function timestamp(value) {
  if (!value) return '—';
  const parts = Object.fromEntries(clock.formatToParts(value).map(({ type, value }) => [type, value]));
  return `${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
}
const yuan = (cents) => cents == null ? '—' : money.format(cents / 100);
const count = (value) => value == null ? '—' : number.format(value);
const signed = (value, format) => `${value > 0 ? '+' : ''}${format(value)}`;
const percent = (value) => `${(value * 100).toFixed(2)}%`;
const tone = (value) => value > 0 ? 'gain' : value < 0 ? 'loss' : '';
const refreshInterval = 3000;
let selectedTab = 'positions';
let snapshot = null;
let request = null;
let timer;
let chartPoints = [];
let chartWidth = 0;

function text(id, value) {
  const element = get(id);
  if (element.textContent !== value) element.textContent = value;
}

function status(state, label, message = '') {
  get('status').dataset.state = state;
  text('status', label);
  text('notice', message);
  get('notice').hidden = !message;
}

async function api(route, signal) {
  const response = await fetch(route, { cache: 'no-store', signal });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || '无法获取账本数据。');
  return body;
}

async function refresh() {
  clearTimeout(timer);
  if (!picker.value || picker.disabled) return;
  request?.abort();
  const current = new AbortController();
  request = current;
  const timeout = setTimeout(() => current.abort(), 6000);
  refreshButton.disabled = true;
  try {
    const data = await api(`/api/experiments/${encodeURIComponent(picker.value)}/snapshot`, current.signal);
    if (request !== current) return;
    snapshot = data;
    if (!data.quote_at || Date.now() - data.quote_at > 60000) {
      status('stale', data.quote_at ? '行情暂无更新' : '等待行情');
    } else {
      status('live', '数据已连接');
    }
    render();
  } catch (error) {
    if (request !== current) return;
    const reason = current.signal.aborted ? '读取超时。' : error.message;
    status('error', '读取失败', snapshot ? `${reason} 正在显示最近一次成功读取的数据。` : reason);
    renderTable();
  } finally {
    clearTimeout(timeout);
    if (request === current) {
      request = null;
      refreshButton.disabled = false;
      timer = setTimeout(refresh, refreshInterval);
    }
  }
}

function selectExperiment() {
  snapshot = null;
  search.value = '';
  status('loading', '正在连接');
  text('experiment-title', picker.selectedOptions[0].textContent);
  render();
  refresh();
}

async function loadExperiments() {
  clearTimeout(timer);
  refreshButton.disabled = true;
  try {
    const entries = await api('/api/experiments', AbortSignal.timeout(6000));
    picker.replaceChildren(...entries.map(({ id, name }) => new Option(name, id)));
    picker.disabled = false;
    selectExperiment();
  } catch {
    status('error', '连接失败', '无法读取实验列表，请确认本地看板服务正在运行。');
    renderTable();
    refreshButton.disabled = false;
    timer = setTimeout(loadExperiments, refreshInterval);
  }
}

function render() {
  const account = snapshot?.account;
  const progress = snapshot?.progress;
  const history = snapshot?.history ?? [];
  text('timestamps', snapshot
    ? `模拟交易 · 行情 ${timestamp(snapshot.quote_at)} · 估值快照 ${timestamp(snapshot.nav_at)}`
    : '模拟交易');
  text('equity', account ? `¥${yuan(account.equity)}` : '—');
  text('market-value', account ? `¥${yuan(account.market_value)}` : '—');
  text('cash', account ? `¥${yuan(account.available_cash)}` : '—');
  text('position-count', snapshot ? `${count(snapshot.positions.length)} 只` : '—');
  text('position-note', account ? `合计 ${count(account.quantity)} 股` : '当前持仓数量');
  const prior = history.at(-2)?.equity;
  const change = account && prior ? account.equity - prior : null;
  get('equity-note').className = tone(change);
  text('equity-note', change == null ? '总资产（含持仓）' : `较前一日快照 ${signed(change / prior, percent)}`);
  text('market-note', account?.equity ? `占权益 ${percent(account.market_value / account.equity)}` : '当前持仓市值');
  get('progress-bar').max = progress?.positive || 1;
  get('progress-bar').value = progress?.covered ?? 0;
  text('coverage', progress ? `${count(progress.covered)} / ${count(progress.positive)}` : '— / —');
  text('progress-note', progress ? `目标股数一致 ${count(progress.exact)} 只` : '目标持仓覆盖');
  text('missing', progress ? `${count(progress.positive - progress.covered)} 只` : '—');
  text('exits', progress ? `${count(progress.to_exit)} 只` : '—');
  const day = snapshot?.day;
  text('filled-label', day ? `${day.slice(4, 6)}-${day.slice(6, 8)} 成交` : '当日成交');
  text('filled', progress ? `${count(progress.filled_quantity)} 股` : '—');
  renderChart();
  renderTable();
}

const statuses = { OPEN: '待成交', PARTIAL: '部分成交', FILLED: '已成交', CANCELLED: '已撤单' };
const columns = {
  positions: ['股票代码', '持仓股数', '目标股数', '最新价', '市值（元）', '浮动盈亏（元）', '盈亏比例'],
  targets: ['股票代码', '目标股数', '持仓股数', '剩余差额', '最新价', '状态'],
  orders: ['股票代码', '方向', '委托股数', '成交股数', '剩余股数', '限价', '成交额（元）', '状态', '委托时间'],
};

function cellsFor(row) {
  if (selectedTab === 'orders') {
    const filled = row.quantity - row.remaining;
    const label = row.status === 'CANCELLED' && filled > 0 ? '部分成交后撤单' : (statuses[row.status] ?? row.status);
    const side = row.side === 'BUY' ? '买入' : row.side === 'SELL' ? '卖出' : row.side;
    return [row.symbol, side, count(row.quantity), count(filled), count(row.remaining),
      price.format(row.limit / 1000), yuan(row.turnover), label, timestamp(row.created)];
  }
  const last = row.price == null ? '—' : price.format(row.price / 1000);
  if (selectedTab === 'targets') {
    const difference = row.target - row.quantity;
    const label = row.target === 0 ? (row.quantity ? '待清仓' : '目标为零')
      : difference === 0 ? '已达目标' : !row.quantity ? '尚未持有' : difference > 0 ? '低于目标' : '高于目标';
    return [row.symbol, count(row.target), count(row.quantity), signed(difference, count), last, label];
  }
  return [row.symbol, count(row.quantity), count(row.target), last, yuan(row.value),
    row.pnl == null ? '—' : signed(row.pnl, yuan), row.pnl_pct == null ? '—' : signed(row.pnl_pct, percent)];
}

function renderTable() {
  const headers = columns[selectedTab];
  const source = snapshot?.[selectedTab] ?? [];
  const keyword = search.value.trim().toUpperCase();
  const rows = source.filter((row) => row.symbol.toUpperCase().includes(keyword));
  for (const tab of tabs) tab.querySelector('span').textContent = count(snapshot?.[tab.dataset.tab].length);
  const heading = document.createElement('tr');
  heading.setAttribute('role', 'row');
  for (const label of headers) {
    const th = document.createElement('th');
    th.setAttribute('role', 'columnheader');
    th.scope = 'col';
    th.textContent = label;
    heading.append(th);
  }
  get('table-head').replaceChildren(heading);
  const fragment = document.createDocumentFragment();
  for (const row of rows) {
    const tr = document.createElement('tr');
    tr.setAttribute('role', 'row');
    cellsFor(row).forEach((value, index) => {
      const td = document.createElement('td');
      td.setAttribute('role', 'cell');
      if (index > 0) {
        const label = document.createElement('span');
        label.className = 'cell-label';
        label.setAttribute('aria-hidden', 'true');
        label.textContent = headers[index];
        td.append(label);
      }
      td.append(value);
      if (selectedTab === 'positions' && index >= 5) td.className = tone(row.pnl);
      if (selectedTab === 'orders' && index === 1) td.className = row.side === 'BUY' ? 'gain' : 'loss';
      if (index === 3 && selectedTab === 'positions' && row.quote_at) td.title = timestamp(row.quote_at);
      tr.append(td);
    });
    fragment.append(tr);
  }
  if (!rows.length) {
    const tr = document.createElement('tr');
    tr.setAttribute('role', 'row');
    const cell = document.createElement('td');
    cell.setAttribute('role', 'cell');
    cell.className = 'empty';
    cell.colSpan = headers.length;
    cell.textContent = !snapshot ? '暂无账本数据' : keyword ? '没有匹配的股票代码' : '暂无记录';
    tr.append(cell);
    fragment.append(tr);
  }
  get('table-body').replaceChildren(fragment);
  text('table-count', keyword ? `匹配 ${count(rows.length)} / ${count(source.length)} 条` : `共 ${count(source.length)} 条`);
}

function renderChart() {
  if (!context) return;
  const points = snapshot?.history ?? [];
  get('chart-empty').hidden = points.length > 0;
  get('chart-tooltip').hidden = true;
  const { width, height } = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  chartPoints = [];
  if (!points.length || width < 100 || !height) return;

  const values = points.map((point) => point.equity / 100);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const padding = Math.max((max - min) * .16, 1);
  const low = min - padding;
  const high = max + padding;
  context.font = '12px Inter, "Segoe UI", sans-serif';
  const right = width - 12;
  const left = Math.max(context.measureText(number.format(Math.round(high))).width,
    context.measureText(number.format(Math.round(low))).width) + 12;
  const top = 12;
  const bottom = height - 25;
  for (let index = 0; index < 4; index++) {
    const portion = index / 3;
    const y = top + portion * (bottom - top);
    context.fillStyle = '#a9bdb0';
    context.textAlign = 'left';
    context.textBaseline = 'middle';
    context.fillText(number.format(Math.round(high - portion * (high - low))), 0, y);
    context.beginPath();
    context.moveTo(left, y);
    context.lineTo(right, y);
    context.strokeStyle = '#2a4439';
    context.stroke();
  }
  const dayLabel = (day) => `${day.slice(4, 6)}-${day.slice(6, 8)}`;
  const coordinates = points.map((point, index) => ({
    ...point,
    x: points.length === 1 ? (left + right) / 2 : left + index * (right - left) / (points.length - 1),
    y: top + (high - values[index]) * (bottom - top) / (high - low),
  }));
  const first = coordinates[0];
  const last = coordinates.at(-1);
  context.textAlign = points.length === 1 ? 'center' : 'left';
  context.fillText(dayLabel(first.day), first.x, bottom + 15);
  if (first !== last) {
    context.textAlign = 'right';
    context.fillText(dayLabel(last.day), last.x, bottom + 15);
  }
  const path = new Path2D();
  path.moveTo(first.x, first.y);
  for (const point of coordinates.slice(1)) path.lineTo(point.x, point.y);
  const area = new Path2D(path);
  area.lineTo(last.x, bottom);
  area.lineTo(first.x, bottom);
  area.closePath();
  const fill = context.createLinearGradient(0, top, 0, bottom);
  fill.addColorStop(0, '#a8eb7740');
  fill.addColorStop(1, '#a8eb7708');
  context.fillStyle = fill;
  context.fill(area);
  context.strokeStyle = '#a8eb77';
  context.lineWidth = 2.5;
  context.stroke(path);
  context.fillStyle = '#a8eb77';
  for (const point of (coordinates.length <= 12 ? coordinates : [last])) {
    context.beginPath();
    context.arc(point.x, point.y, 3.5, 0, Math.PI * 2);
    context.fill();
  }
  canvas.setAttribute('aria-label', `账户权益走势，最近估值 ${yuan(last.equity)} 元`);
  chartPoints = coordinates;
  chartWidth = width;
}

function selectTab(tab) {
  selectedTab = tab.dataset.tab;
  for (const button of tabs) {
    button.setAttribute('aria-selected', String(button === tab));
    button.tabIndex = button === tab ? 0 : -1;
  }
  get('detail').setAttribute('aria-labelledby', tab.id);
  renderTable();
}

new ResizeObserver(renderChart).observe(canvas);
canvas.addEventListener('pointermove', (event) => {
  if (!chartPoints.length) return;
  const x = event.offsetX * chartWidth / canvas.clientWidth;
  const nearest = chartPoints.reduce((best, point) => Math.abs(point.x - x) < Math.abs(best.x - x) ? point : best);
  text('chart-tooltip', `${nearest.day.slice(4, 6)}-${nearest.day.slice(6, 8)} · ¥${yuan(nearest.equity)}`);
  get('chart-tooltip').hidden = false;
});
canvas.addEventListener('pointerleave', () => { get('chart-tooltip').hidden = true; });
picker.addEventListener('change', selectExperiment);
refreshButton.addEventListener('click', () => picker.disabled ? loadExperiments() : refresh());
search.addEventListener('input', renderTable);
for (const [index, tab] of tabs.entries()) {
  tab.addEventListener('click', () => selectTab(tab));
  tab.addEventListener('keydown', (event) => {
    const destination = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (destination === undefined) return;
    event.preventDefault();
    const next = tabs[(destination + tabs.length) % tabs.length];
    selectTab(next);
    next.focus();
  });
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !request && !picker.disabled) refresh();
});
render();
loadExperiments();
