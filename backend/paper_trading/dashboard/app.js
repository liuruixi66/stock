import {
  api, count, costDetails, createChart, dailyReturn, dateLabel, displayQuotes, experimentSelection, experimentsChanged, experimentStatus, get, listedCoverage, matchesSecurity, percent, poolSample, price, quoteDetails, quoteSource, shortName, signed, status, tableCell, text, timestamp, tone, yuan,
} from '/shared.js';

const picker = get('experiment');
const experimentList = get('experiment-list');
const experimentWarning = get('experiment-warning');
const refreshButton = get('refresh');
const search = get('search');
const tabs = [...document.querySelectorAll('[role="tab"]')];
const plot = createChart('equity');
const refreshInterval = 500;
let experiments = [];
let activeId;
let listTimer;
let loadingList = false;
let selectedTab = 'positions';
let snapshot = null;
let liveQuotes = new Map();
let request = null;
let timer;
let preferNav = true;

async function refresh() {
  clearTimeout(timer);
  if (!activeId) return;
  request?.abort();
  const current = new AbortController();
  request = current;
  const timeout = setTimeout(() => current.abort(), 6000);
  refreshButton.disabled = true;
  try {
    const data = await api(`/api/experiments/${encodeURIComponent(activeId)}/snapshot`, current.signal);
    if (request !== current) return;
    liveQuotes = displayQuotes(data, liveQuotes);
    snapshot = data;
    const health = experimentStatus(data);
    if (data.preparation && health.state === 'live') {
      const late = Date.now() - data.preparation.updated_at > 120000;
      const waiting = data.preparation.message.includes('等待盘后');
      const paused = data.preparation.message.includes('模拟交易已暂停');
      status('stale', paused ? '模拟交易已暂停' : (waiting ? '等待盘后准备' : (late ? '数据准备暂无进展' : '数据准备中')),
        `${data.preparation.message} · ${health.message} · 最近进展 ${timestamp(data.preparation.updated_at)}`);
    } else {
      status(health.waiting || health.outside ? 'idle' : health.state, health.label, health.message);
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

function selectExperiment({ selected, query }) {
  picker.value = selected?.id ?? '';
  for (const button of experimentList.children) {
    button.setAttribute('aria-pressed', String(button.value === picker.value));
  }
  history.replaceState(null, '', `/${query}`);
  get('compare-link').href = selected ? `/compare${query}` : '/compare';
  text('experiment-title', selected ? shortName(selected) : '未找到该实验');
  get('experiment-title').title = selected?.name ?? '';
  if (selected && selected.id === activeId) return;

  activeId = selected?.id;
  snapshot = null;
  liveQuotes.clear();
  search.value = '';
  if (!selected) {
    clearTimeout(timer);
    request?.abort();
    request = null;
    refreshButton.disabled = false;
    status('error', '未找到该实验', '请从「当前实验」选择一个已配置的模拟盘。');
    render();
    return;
  }
  status('loading', '正在连接');
  render();
  refresh();
}

async function loadExperiments() {
  if (loadingList) return;
  clearTimeout(listTimer);
  loadingList = true;
  if (picker.disabled) refreshButton.disabled = true;
  try {
    const entries = await api('/api/experiments', AbortSignal.timeout(6000));
    const selection = experimentSelection(entries, activeId || new URLSearchParams(location.search).get('experiment'));
    experimentWarning.hidden = true;
    if (!experimentsChanged(experiments, entries)) return;
    experiments = entries;
    picker.replaceChildren(...entries.map((entry) => new Option(shortName(entry), entry.id)));
    picker.disabled = false;
    experimentList.replaceChildren(...entries.map(({ id, name }) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.value = id;
      button.textContent = shortName({ id, name });
      button.title = name;
      button.addEventListener('click', () => selectExperiment(experimentSelection(experiments, id)));
      return button;
    }));
    selectExperiment(selection);
  } catch (error) {
    if (picker.disabled) {
      status('error', '连接失败', `无法读取实验列表：${error.message}`);
      refreshButton.disabled = false;
    } else {
      experimentWarning.textContent = `实验列表更新失败，保留上次的列表：${error.message}`;
      experimentWarning.hidden = false;
    }
  } finally {
    loadingList = false;
    if (!document.hidden) listTimer = setTimeout(loadExperiments, picker.disabled ? refreshInterval : 5000);
  }
}

function refreshAll() {
  loadExperiments();
  if (!request) refresh();
}

function renderUniverse(pool, rotation) {
  get('universe').hidden = !pool;
  if (!pool) return;
  const tick = snapshot.tick_status;
  const coverage = listedCoverage(tick);
  text('scope', coverage && tick.historical_count ? `${pool.scope} · 固定 ${count(tick.historical_count)} 只历史证券` : pool.scope);
  text('filters', coverage || pool.filters);
  get('scope').title = pool.filters;
  text('allocation', pool.allocation);
  text('cycle', `${pool.cycle} · ${pool.mode} 模拟撮合`);
  const sample = poolSample(pool);
  const daily = pool.mode === '日线';
  if (daily && !sample && coverage && Number.isSafeInteger(tick.screened_count)) {
    text('sample-title', `${dateLabel(tick.data_through)} 初筛`);
    text('sample', `${count(tick.screened_count)} 只`);
    text('sample-note', '等待首个调仓信号');
    return;
  }
  text('sample-title', rotation ? '上游模型候选' : '最近信号候选');
  text('sample', sample ? `${count(pool.count)} 只` : daily ? '等待首轮信号' : '未记录候选数');
  const source = rotation ? `${rotation.model} · ` : '';
  text('sample-note', sample ? `${source}信号日 ${dateLabel(pool.day)}` :
    daily ? '完整日线核验后选股' : '按冻结清单筛选');
}

function renderHistory(history, funding) {
  const nav = Boolean(funding && preferNav);
  get('chart-basis').hidden = !funding;
  get('chart-note').hidden = Boolean(funding);
  get('nav-chart').setAttribute('aria-pressed', String(nav));
  get('cash-chart').setAttribute('aria-pressed', String(!nav));
  text('chart-title', nav ? '单位净值走势' : '账户权益走势');
  const values = history.map((point) => nav ? point.unit_nav : point.equity / 100);
  const single = history.length === 1;
  get('first-point').hidden = !single;
  get('history').hidden = single;
  if (single) {
    text('first-value', nav ? values[0].toFixed(4) : `¥${yuan(history[0].equity)}`);
    text('first-date', `${dateLabel(history[0].day)} · 首次估值，下一估值日开始绘制曲线`);
  }
  plot(history.map((point) => point.day),
    values.length ? [{ color: '#a8eb77', values }] : [],
    snapshot ? '等待首次估值' : '等待账本数据', nav);
}

function renderScaleStudy(study) {
  const panel = get('scale-study');
  panel.hidden = !study;
  if (!study || panel.dataset.stamp === study.updated) return;
  panel.dataset.stamp = study.updated;
  const pct = v => (v * 100).toFixed(2) + '%';
  get('study-bar').value = study.done;
  text('study-count', study.done + ' / ' + study.target + ' 成员');
  text('study-eta', study.chosen ? '已选 ' + study.chosen + ' 成员' :
    (study.eta ? '预计 ' + study.eta + ' 完成训练' : '正在评估'));
  const s = study.shadow;
  const pending = study.chosen ? '已锁定 ' + study.chosen + ' 成员，等待独立盘前信号。' :
    '选型完成后，新模型将独立模拟。';
  text('study-state', s ? '独立模拟盘 · ' + s.day + ' · 净值 ' + s.nav.toFixed(4) +
    ' · 持仓 ' + s.held + ' 只' + (s.ready ? ' · 新仓预算 ' + pct(s.action) +
    ' · 每只上限 ¥' + s.budget.toFixed(0) + ' · 已备信号' : ' · 等待调仓') :
    '当前账户继续使用原 8 成员。' + pending + '资金分支已训练 ' +
    study.trained_states.toLocaleString('zh-CN') + ' 个账户状态。');
  get('study-sizes').replaceChildren(...study.sizes.map(n => {
    const item = document.createElement('section');
    const row = study.rows.find(x => x.size === n);
    const name = document.createElement('strong');
    name.textContent = n + ' 成员' + (n === study.chosen ? ' · 入选' : '');
    item.append(name);
    const values = row ? [
      '选型 IC  ' + row.selection.toFixed(4), '复核 IC  ' + row.confirmation.toFixed(4),
      '动态收益  ' + pct(row.net), '最大回撤  ' + pct(row.drawdown),
      '固定收益  ' + pct(row.fixed), '最大回撤  ' + pct(row.fixed_drawdown),
    ] : ['等待整组完成'];
    for (const v of values) {
      const field = document.createElement('span');
      field.textContent = v;
      item.append(field);
    }
    return item;
  }));
  text('study-note', '进度更新于 ' + study.updated + ' · 模拟实验，不连接券商');
}

function render() {
  renderScaleStudy(snapshot?.scale_study);
  const account = snapshot?.account;
  const progress = snapshot?.progress;
  const history = snapshot?.history ?? [];
  const rotation = snapshot?.rotation;
  renderUniverse(snapshot?.pool, rotation);
  get('rotation').hidden = !rotation || Boolean(snapshot?.pool);
  if (rotation) {
    text('rotation-model', `Transformer · ${rotation.model}`);
    text('rotation-cycle', `每 ${rotation.sessions} 个交易日同步调仓`);
    text('rotation-exposure', `${rotation.exposure * 100}% · 最多 ${rotation.max_positions} 只`);
  }
  const funding = snapshot?.funding;
  get('funding').hidden = !funding;
  if (funding) {
    const profit = account.equity - funding.principal_cents;
    text('deposit-date', `最近入金 · ${timestamp(funding.last.timestamp).slice(0, 5)}`);
    text('deposit-amount', `+¥${yuan(funding.last.amount_cents)}`);
    text('principal', `¥${yuan(funding.principal_cents)}`);
    text('profit', `¥${signed(profit, yuan)}`);
    get('profit').className = tone(profit);
  }
  const isDaily = snapshot?.tick_status?.mode === 'daily_bar';
  const mode = isDaily ? '8 模型集成 · 本地模拟' : '本地模拟';
  const capital = account?.initial_cash ? ` · 初始 ¥${count(account.initial_cash / 100)}` : '';
  const caption = snapshot ? [mode + capital, quoteSource(snapshot), `估值 ${timestamp(snapshot.nav_at)}`] : ['本地模拟交易'];
  const stamps = get('timestamps');
  if (stamps.dataset.caption !== caption.join('|')) {
    stamps.dataset.caption = caption.join('|');
    stamps.replaceChildren(...caption.map((value) => {
      const segment = document.createElement('span');
      segment.textContent = value;
      return segment;
    }));
  }
  text('equity', account ? `¥${yuan(account.equity)}` : '—');
  text('market-value', account ? `¥${yuan(account.market_value)}` : '—');
  text('cash', account ? `¥${yuan(account.available_cash)}` : '—');
  text('position-count', snapshot ? `${count(snapshot.positions.length)} 只` : '—');
  const unit = activeId === 'etf-5000-paper' ? '份' : '股';
  text('position-note', account ? `合计 ${count(account.quantity)} ${unit}` : '当前持仓数量');
  const change = dailyReturn(history);
  get('equity-note').className = tone(change);
  text('equity-note', funding ? `剔除入金后收益 ${signed(funding.unit_nav - 1, percent)}`
    : change == null ? '总资产（含持仓）' : `较前一日快照 ${signed(change, percent)}`);
  if (funding) get('equity-note').className = tone(funding.unit_nav - 1);
  text('market-note', account?.equity ? `占权益 ${percent(account.market_value / account.equity)}` : '当前持仓市值');
  get('progress-bar').max = progress?.positive || 1;
  get('progress-bar').value = progress?.covered ?? 0;
  text('coverage', progress ? `${count(progress.covered)} / ${count(progress.positive)}` : '— / —');
  text('progress-note', progress ? `计划持有 ${count(progress.positive)} 只 · 数量达标 ${count(progress.exact)} 只` : '目标持仓覆盖');
  const empty = progress?.positive === 0;
  get('progress-line').hidden = empty;
  get('progress-empty').hidden = !empty;
  if (empty) {
    text('progress-note', snapshot.plan_day ? `计划 ${dateLabel(snapshot.plan_day)}` : '暂无调仓计划');
    text('progress-empty', progress.to_exit ? '当前目标为空仓，等待退出持仓' :
      snapshot.tick_status?.pending_signal_day ? '收盘信号已冻结，等待下一交易日核算' : '暂无建仓目标');
  }
  text('missing', progress ? `${count(progress.positive - progress.covered)} 只` : '—');
  text('exits', progress ? `${count(progress.to_exit)} 只` : '—');
  const day = snapshot?.day;
  text('filled-label', day ? `${day.slice(4, 6)}-${day.slice(6, 8)} 成交` : '当日成交');
  text('filled', progress ? `${count(progress.filled_quantity)} ${unit}` : '—');
  renderHistory(history, funding);
  renderTable();
}

const statuses = { OPEN: '待成交', PARTIAL: '部分成交', FILLED: '已成交', CANCELLED: '已撤单' };
const columns = {
  positions: ['股票代码', '名称', '行业', '持仓股数', '目标股数', '持仓成本', '实时股价', '市值（元）', '浮动盈亏（元）', '盈亏比例'],
  targets: ['股票代码', '名称', '行业', '目标股数', '持仓股数', '持仓成本', '实时股价', '剩余差额', '状态'],
  orders: ['股票代码', '名称', '行业', '方向', '委托股数', '成交股数', '剩余股数', '限价', '成交额（元）', '状态', '委托时间'],
};

function quoteCell(row, live, now) {
  const details = quoteDetails(row, live, live ? snapshot.max_quote_age_ms : Infinity, now);
  if (!live && row.quote_at) details.note = timestamp(row.quote_at).slice(0, 5);
  const cell = document.createElement('span');
  cell.className = 'quote-cell';
  cell.title = details.title;
  const note = document.createElement('small');
  if (details.warning) note.className = 'quote-warning';
  note.textContent = details.note;
  cell.append(details.value, note);
  return cell;
}

function costCell(row) {
  const details = costDetails(row);
  const cell = document.createElement('span');
  cell.className = 'quote-cell';
  cell.title = activeId === 'etf-5000-paper' ? details.title.replace(' 股', ' 份') : details.title;
  const note = document.createElement('small');
  note.textContent = activeId === 'etf-5000-paper' ? details.note.replace('每股', '每份') : details.note;
  cell.append(details.value, note);
  return cell;
}

function cellsFor(row, now) {
  if (selectedTab === 'orders') {
    const filled = row.quantity - row.remaining;
    const label = row.status === 'CANCELLED' && filled > 0 ? '部分成交后撤单' : (statuses[row.status] ?? row.status);
    const side = row.side === 'BUY' ? '买入' : row.side === 'SELL' ? '卖出' : row.side;
    return [row.symbol, row.name ?? '—', row.industry ?? '—', side, count(row.quantity), count(filled), count(row.remaining),
      price.format(row.limit / 1000), yuan(row.turnover), label, timestamp(row.created)];
  }
  const cost = costCell(row);
  const live = snapshot.tick_status?.mode === 'daily_bar' ? quoteCell(row, false, now)
    : quoteCell(liveQuotes.get(row.symbol) ?? row, true, now);
  if (selectedTab === 'targets') {
    const difference = row.target - row.quantity;
    const label = row.target === 0 ? (row.quantity ? '待清仓' : '目标为零')
      : difference === 0 ? '已达目标' : !row.quantity ? '尚未持有' : difference > 0 ? '低于目标' : '高于目标';
    return [row.symbol, row.name ?? '—', row.industry ?? '—', count(row.target), count(row.quantity), cost, live, signed(difference, count), label];
  }
  return [row.symbol, row.name ?? '—', row.industry ?? '—', count(row.quantity), count(row.target), cost, live, yuan(row.value),
    row.pnl == null ? '—' : signed(row.pnl, yuan), row.pnl_pct == null ? '—' : signed(row.pnl_pct, percent)];
}

function renderTable() {
  const daily = snapshot?.tick_status?.mode === 'daily_bar';
  const headers = columns[selectedTab].map((label) => activeId === 'etf-5000-paper'
    ? label.replace('股票代码', '基金代码').replace('股数', '份数').replace('股价', '价格')
    : daily ? label.replace('实时股价', '日线估值价') : label);
  const source = snapshot?.[selectedTab] ?? [];
  get('quote-note').hidden = !source.length || selectedTab === 'orders';
  text('plan-date', snapshot?.plan_day ? `目标取自 ${dateLabel(snapshot.plan_day)} 的计划` : '');
  text('quote-source', daily ? '按账本日线价格估值，复权调整可能产生小数股。'
    : '实时价格来自 QMT，市值和盈亏按模拟账本估值。');
  const keyword = search.value.trim();
  const rows = source.filter((row) => matchesSecurity(row, keyword));
  for (const tab of tabs) {
    const n = snapshot?.[tab.dataset.tab].length;
    const zero = tab.dataset.tab === 'targets' && n ? n - snapshot.progress.positive : 0;
    tab.querySelector('span').textContent = zero ? `${count(snapshot.progress.positive)} + ${count(zero)} 零目标` : count(n);
  }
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
  const now = Date.now();
  for (const row of rows) {
    const tr = document.createElement('tr');
    tr.setAttribute('role', 'row');
    cellsFor(row, now).forEach((value, index) => {
      const td = tableCell(value, index > 0 ? headers[index] : null);
      if (selectedTab === 'positions' && index >= headers.length - 2) td.className = tone(row.pnl);
      if (selectedTab === 'orders' && headers[index] === '方向') td.className = row.side === 'BUY' ? 'gain' : 'loss';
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
    cell.textContent = !snapshot ? '暂无账本数据' : keyword ? '没有匹配的代码、名称或行业'
      : { positions: '当前空仓', targets: '暂无调仓目标', orders: '当日暂无委托' }[selectedTab];
    tr.append(cell);
    fragment.append(tr);
  }
  get('table-body').replaceChildren(fragment);
  text('table-count', keyword ? `匹配 ${count(rows.length)} / ${count(source.length)} 条` : `共 ${count(source.length)} 条`);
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

picker.addEventListener('change', () => selectExperiment(experimentSelection(experiments, picker.value)));
refreshButton.addEventListener('click', refreshAll);
for (const id of ['nav-chart', 'cash-chart']) {
  get(id).addEventListener('click', () => {
    preferNav = id === 'nav-chart';
    renderHistory(snapshot?.history ?? [], snapshot?.funding);
  });
}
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
  if (document.hidden) clearTimeout(listTimer);
  else refreshAll();
});
render();
loadExperiments();
