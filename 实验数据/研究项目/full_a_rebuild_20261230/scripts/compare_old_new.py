import json, math
from pathlib import Path
from statistics import mean, median
from html import escape

ROOT = Path(__file__).resolve().parents[1]
OLD = Path(r'E:\量化\stock\实验数据\研究项目\factor_strategy_research_bundle_20261209')
BATCHES = ['r3', 'r4', 'r5']
CAPS = [10000, 30000, 50000, 100000, 200000]

def load(path):
    return json.loads(path.read_text(encoding='utf-8'))

old = {b: load(OLD/f'factor_combo_20261209_small_{b}'/'summary.json') for b in BATCHES}
new = {b: load(ROOT/b/'summary.json') for b in BATCHES}
new_id = {b: load(ROOT/b/'run_identity.json') for b in BATCHES}
rep = {b: new[b]['report_html_sha256'] for b in BATCHES}

def pct(x, d=2): return f'{x*100:.{d}f}%'
def best(s): return max(s['cases'], key=lambda c: c['metrics']['total_return'])
def avg_ret(s): return mean(c['metrics']['total_return'] for c in s['cases'])
def med_ret(s): return median(c['metrics']['total_return'] for c in s['cases'])
def pos_count(s): return sum(c['metrics']['total_return'] > 0 for c in s['cases'])
def overlap(a, b): return sorted({x['id'] for x in a['shortlist']} & {x['id'] for x in b['shortlist']})
def case_line(c):
    m = c['metrics']
    return {'case_id': c['case_id'], 'candidate_id': c['candidate_id'], 'total_return': m['total_return'], 'annual_return': m['annual_return'], 'annual_volatility': m['annual_volatility'], 'max_drawdown': m['max_drawdown'], 'sharpe_zero_rf': m['sharpe_zero_rf'], 'win_rate': m['win_rate'], 'final_nav': m['final_nav']}

batch_rows = []
for b in BATCHES:
    o, n = old[b], new[b]
    ob, nb = best(o), best(n)
    ov = overlap(o, n)
    batch_rows.append({'batch': b, 'old_best': case_line(ob), 'new_best': case_line(nb), 'old_avg_total_return': avg_ret(o), 'new_avg_total_return': avg_ret(n), 'old_median_total_return': med_ret(o), 'new_median_total_return': med_ret(n), 'old_positive_cases': pos_count(o), 'new_positive_cases': pos_count(n), 'old_shortlist_overlap': ov, 'old_shortlist_n': len(o['shortlist']), 'new_shortlist_n': len(n['shortlist']), 'old_candidate_count': o.get('candidate_count'), 'new_candidate_count': n.get('candidate_count'), 'new_excluded_candidate_count': n.get('excluded_candidate_count'), 'new_seed': new_id[b]['identity']['seed']})

# baseline c00 across capital profiles (deterministic strategy -> assert same across batches)
base = {}
for b in BATCHES:
    for label, src in [('old', old), ('new', new)]:
        rows = {c['capital_cny']: c for c in src[b]['cases'] if c['candidate_id'] == 'baseline_reversal20_bp_amihud20'}
        if label not in base: base[label] = rows
        else:
            for cap, c in rows.items():
                assert math.isclose(c['metrics']['total_return'], base[label][cap]['metrics']['total_return'], rel_tol=1e-12), (b, label, cap)
baseline_rows = []
for cap in CAPS:
    baseline_rows.append({'capital_cny': cap, 'old': base['old'][cap]['metrics'], 'new': base['new'][cap]['metrics']})

all_new = [(b, c) for b in BATCHES for c in new[b]['cases']]
top_new = [case_line(c) | {'batch': b} for b, c in sorted(all_new, key=lambda bc: bc[1]['metrics']['total_return'], reverse=True)[:12]]

shortlists = {b: {'old': [x['id'] for x in old[b]['shortlist']], 'new': [x['id'] for x in new[b]['shortlist']]} for b in BATCHES}

val = load(ROOT/'validation'/'old_panel_overlap_check.json')
manifest = load(ROOT/'scores'/'scores_manifest.json')
univ = load(ROOT/'universe'/'report.json')
summary = {'batch_rows': batch_rows, 'baseline_rows': baseline_rows, 'top_new_cases': top_new, 'shortlists': shortlists, 'new_manifest_shape': manifest['shape'], 'new_factor_count': len(manifest['factors']), 'old_panel_rows_scanned': val['old_panel_rows_scanned'], 'old_panel_validation': val['stats']}
(ROOT/'comparison_summary_20261230.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')

def row(cells, tag='td'): return '<tr>' + ''.join(f'<{tag}>{c}</{tag}>' for c in cells) + '</tr>'
md = []
md.append('# 股票池扩展：旧154只 vs 新全A股 因子组合 r3/r4/r5 对照（2026-12-30）')
md.append('')
md.append('## 结论速览')
md.append('')
md.append('- **股票池确实大幅扩展**：旧池固定保留154只；新池为本地数据库有行情的5880只曾出现证券，2024年以来日均合格约4971只，最后一日合格5102只。')
md.append('- **三批全A重跑全部完成**：r3/r4/r5各2000个候选、8个入围、5档资金共45个账本案例，三批共135个案例；每批status=complete。')
md.append('- **换池后结果重排明显**：r3旧/新入围完全无重叠；r4、r5各仅保留1个相同组合ID（重叠1/8）。旧池的高收益没有在新池原样复现。')
for r in batch_rows:
    md.append(f"- **{r['batch']}**：新池45案例平均总收益 {pct(r['new_avg_total_return'])}（旧池 {pct(r['old_avg_total_return'])}），正收益案例 {r['new_positive_cases']}/45（旧池 {r['old_positive_cases']}/45）；新池最佳 {r['new_best']['case_id']} 总收益 {pct(r['new_best']['total_return'])}、最大回撤 {pct(r['new_best']['max_drawdown'])}；旧池最佳 {r['old_best']['case_id']} 总收益 {pct(r['old_best']['total_return'])}、最大回撤 {pct(r['old_best']['max_drawdown'])}。")
md.append('- 以上是同一执行窗口2024-01-01至2026-11-04的账本结果；差异同时包含股票池组成、行业标准化截面变化以及ST/涨跌停/停牌执行数据的变化，**不是只改变股票数量这一个变量的受控实验**。')
md.append('')
md.append('## 数据核验')
md.append('')
md.append(f"- 新宽矩阵：5060个交易日 × 5880只证券（2006-01-04至2026-11-04），50个因子评分shape {manifest['shape']}、dtype float32、full_prepared_axis=True。")
md.append(f"- 与旧冻结面板逐格比对：扫描旧面板 {val['old_panel_rows_scanned']:,} 行，4900只旧证券全部能在新矩阵找到；close、adj_close、adj_factor、amount、pb、up_limit、down_limit和suspended在共同有效单元格上按 rtol=1e-6 比较，mismatch均为0。")
md.append('- 说明：上述比对只验证新旧面板共同覆盖且旧面板有效的单元格，不代表缺失值或证券覆盖也完全相同；旧panel对部分停牌/无行情格为空，新矩阵另有来自ts_adj_factor的额外复权因子覆盖。')
md.append('- ST/停牌/涨跌停数据来自本地Tushare表；历史名称变更表ts_namechange为空且下载接口403，ST只能按价限代理识别（详见限制）。')
md.append('')
md.append('## 旧154只与新全A池定义')
md.append('')
md.append('| 维度 | 旧池（20261209冻结） | 新池（20261230重建） |')
md.append('|---|---|---|')
md.append('| 证券数 | 4900只冻结面板，资格缓存仅保留154只 | 5880只有行情的证券：沪深主板、创业板、科创板、北交所 |')
md.append('| 筛选方式 | 按2014–2026全区间行情完整性事后筛出，非时点池，含幸存者偏差 | 保留全部有行情证券（含之后退市者），按日度规则筛合格；不是全区间完整性筛选 |')
md.append('| 日度合格规则 | 上市满120个交易日、20日成交额≥2000万元、反转/BP/Amihud非空、行业非空 | 同一口径；另剔除ST代理标记和涨跌停/停牌不可交易执行约束 |')
md.append('| 行业 | yfinance静态sector，旧panel industry_static（302只缺失） | cn_info.sector静态快照，缺失归Unknown一组，不是时点行业 |')
md.append(f"| 日均合格数（2024+） | 154只（约152/154） | {univ['stats']['eligible_2024plus_mean']:.1f}只；最后一日{univ['stats']['eligible_last_day']}只 |")
md.append('| 交易约束 | 旧回测未传入逐日涨跌停/停牌表 | 使用ts_stk_limit涨跌停与ts_suspend_d停牌；统一100股整手近似 |')
md.append('')
md.append('## 各批：最佳账本案例与平均表现')
md.append('')
md.append('| 批次 | 池 | 最佳案例 | 总收益 | 年化 | 最大回撤 | Sharpe(0rf) | 平均案例收益 | 正收益案例 |')
md.append('|---|---|---|---|---|---|---|---|---|')
for r in batch_rows:
    o, n = r['old_best'], r['new_best']
    md.append(f"| {r['batch']} | 旧154 | {o['case_id']} | {pct(o['total_return'])} | {pct(o['annual_return'])} | {pct(o['max_drawdown'])} | {o['sharpe_zero_rf']:.2f} | {pct(r['old_avg_total_return'])} | {r['old_positive_cases']}/45 |")
    md.append(f"| {r['batch']} | 新全A | {n['case_id']} | {pct(n['total_return'])} | {pct(n['annual_return'])} | {pct(n['max_drawdown'])} | {n['sharpe_zero_rf']:.2f} | {pct(r['new_avg_total_return'])} | {r['new_positive_cases']}/45 |")
md.append('')
md.append('## 基线策略跨资金档（c00 = reversal_20 + bp + amihud_20）')
md.append('')
md.append('| 初始资金 | 旧池总收益 | 旧池最大回撤 | 旧池Sharpe | 新全A总收益 | 新全A最大回撤 | 新全A Sharpe |')
md.append('|---|---|---|---|---|---|---|')
for b in baseline_rows:
    o, n = b['old'], b['new']
    md.append(f"| {b['capital_cny']:,} | {pct(o['total_return'])} | {pct(o['max_drawdown'])} | {o['sharpe_zero_rf']:.2f} | {pct(n['total_return'])} | {pct(n['max_drawdown'])} | {n['sharpe_zero_rf']:.2f} |")
md.append('')
md.append('## 新全A：全部批次里总收益最高的12个账本案例')
md.append('')
md.append('| 批次 | 案例 | 组合 | 总收益 | 年化 | 最大回撤 | Sharpe |')
md.append('|---|---|---|---|---|---|---|')
for c in top_new:
    md.append(f"| {c['batch']} | {c['case_id']} | {c['candidate_id']} | {pct(c['total_return'])} | {pct(c['annual_return'])} | {pct(c['max_drawdown'])} | {c['sharpe_zero_rf']:.2f} |")
md.append('')
md.append('> 单案例最高收益受资金档、整手约束、随机搜索和多重检验影响，不代表可复制或未来最优。')
md.append('')
md.append('## 旧池 vs 新全A入围组合对照')
md.append('')
for b in BATCHES:
    r = next(x for x in batch_rows if x['batch'] == b)
    md.append(f"### {b}（相同ID重叠 {len(r['old_shortlist_overlap'])}/8；新池seed {r['new_seed']}）")
    md.append('')
    md.append('旧154只入围：')
    for x in shortlists[b]['old']: md.append(f'- `{x}`')
    md.append('')
    md.append('新全A入围：')
    for x in shortlists[b]['new']:
        md.append(f'- `{x}`')
    if r['old_shortlist_overlap']:
        md.append('')
        md.append('保留的相同组合ID：' + '、'.join(f'`{x}`' for x in r['old_shortlist_overlap']))
    md.append('')
md.append('## 新池结果局限与口径')
md.append('')
md.append('- ST识别：ts_namechange为空，用日涨跌停价相对昨收约5%的价限代理，只能识别主板5%涨跌停风险警示股；创业板/科创板注册制后20%及北交所30%的ST、2006-01-04至2007-01-03无涨跌停数据期间无法识别。退市前证券保留至无行情。')
md.append('- 行业标签只来自cn_info.sector静态快照（5212只有值，668只Unknown含北交所），不是时点行业；只用于因子打分时的行业内标准化。旧结果报告中的“行业来自旧industry_static”是旧口径；新重建未采用旧CSV。')
md.append('- 全A包括科创板、创业板、北交所；回测统一按100股整手近似，未单独建模科创板200股起、北交所申报数量规则、不同涨跌幅制度下的流动性差异及退市清算。')
md.append('- PB为日频静态表可得时点，复权版本、公司行动与退市整理期未完成点时审计；600018.SH在2006-01-04至2006-09-25缺少170个复权因子，adj_close保留为空。')
md.append('- 本地ts_stock_basic有5921只，ts_daily有行情5880只；未在ts_daily出现且缺少行情的41只证券未进入矩阵（多为2006年前退市的老证券）。')
md.append('- 2014-2026历史已被反复研究；2024-2026账本仍是时间顺序延后评估，不是未触碰的样本外；费率沿用项目假设，非实盘确认成本。')
md.append('- r3/r4/r5分别为固定种子20261209/20261210/20261211；r5用新r3和新r4的candidate_screen.csv排除已筛候选（3476个ID），三批各2000个候选。')
md.append('')
md.append('## 产物位置')
md.append('')
md.append(f'- 新全A项目根目录：`{ROOT}`')
md.append(r'- 样本/资格/评分：`data\dates.json`、`data\symbols.json`、`data\matrices\`（12个5060×5880宽矩阵）、`data\full_a_prepared_20261230.pkl`、`universe\report.json`、`scores\scores_manifest.json`')
md.append(r'- 新回测结果：`r3\summary.json`、`r4\summary.json`、`r5\summary.json` 及各自 `report.html`、`nav\`、`orders\`、`screen_cases\`、`candidate_screen.csv`')
md.append(r'- 旧154只结果：`实验数据\研究项目\factor_strategy_research_bundle_20261209\factor_combo_20261209_small_r3/r4/r5`（未修改）')
md.append(r'- 数据校验：`validation\old_panel_overlap_check.json`；脚本：`scripts\validate_rebuild.py`、`scripts\compare_old_new.py`')

MD = ROOT/'旧池154_vs_全A对照_20261230.md'
MD.write_text('\n'.join(md) + '\n', encoding='utf-8')

# HTML version
html = []
html.append('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>旧154只 vs 新全A股 因子组合对照</title>')
html.append('<style>body{font-family:system-ui,-apple-system,\'Segoe UI\',\'Microsoft YaHei\',sans-serif;margin:24px auto;max-width:1280px;padding:0 18px;line-height:1.65;color:#17202a;background:#f7f8fa}h1{font-size:26px;margin-bottom:6px}h2{font-size:20px;margin-top:28px;border-left:5px solid #2563eb;padding-left:10px}table{border-collapse:collapse;width:100%;background:#fff;margin:12px 0;font-size:13px;box-shadow:0 1px 3px rgba(0,0,0,.08)}th,td{border:1px solid #d7dce3;padding:7px 9px;text-align:left;vertical-align:top}th{background:#eef2f7;white-space:nowrap}tr:nth-child(even) td{background:#fbfcfd}code{font-size:12px;background:#eef2f7;border-radius:3px;padding:1px 4px;white-space:normal;word-break:break-all}.note{background:#fff8e6;border:1px solid #f0d58c;border-radius:8px;padding:9px 12px;margin:12px 0}.cards{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}.card{background:#fff;border:1px solid #d7dce3;border-radius:8px;padding:9px 12px;flex:1;min-width:180px}.big{font-size:21px;font-weight:700;color:#1d4ed8}.muted{color:#64748b;font-size:12px}.good{color:#047857;font-weight:600}.bad{color:#b91c1c;font-weight:600}.shortlist{background:#fff;border:1px solid #d7dce3;border-radius:8px;padding:10px 15px;margin:10px 0}u{color:#64748b;text-decoration:none}</style></head><body>')
html.append('<h1>股票池扩展：旧154只 vs 新全A股 因子组合对照</h1><p class="muted">2026-12-30 · 数据截至2026-11-04 · 执行窗口2024-01-01至2026-11-04 · 仅供研究，不构成投资建议</p>')
html.append('<div class="cards">')
html.append(f'<div class="card"><div class="big">154 → {univ["stats"]["eligible_2024plus_mean"]:.0f}</div><div>2024年以来日均合格证券数（旧固定154 vs 新全A）</div></div>')
html.append(f'<div class="card"><div class="big">5060 × 5880</div><div>新宽矩阵交易日 × 证券数；50因子评分float32</div></div>')
html.append('<div class="card"><div class="big">3 × 45</div><div>r3/r4/r5三批重跑，各45个资金账本案例</div></div>')
html.append('</div>')
html.append('<div class="note"><b>怎么读：</b>三批全A重跑均已完成。换池后入围和收益排序重排明显，旧池的高收益没有在新池原样复现；差异同时来自证券池范围、行业标准化截面和ST/涨跌停/停牌执行数据的变化，<b>不是只改股票数量的受控实验</b>。</div>')
html.append('<h2>各批：最佳账本案例与平均表现</h2>')
html.append('<table><tr><th>批次</th><th>池</th><th>最佳案例</th><th>总收益</th><th>年化</th><th>最大回撤</th><th>Sharpe(0rf)</th><th>平均案例收益</th><th>正收益案例</th></tr>')
for r in batch_rows:
    for label, c, avg, pos in [('旧154', r['old_best'], r['old_avg_total_return'], r['old_positive_cases']), ('新全A', r['new_best'], r['new_avg_total_return'], r['new_positive_cases'])]:
        cls = 'good' if c['total_return'] >= 0 else 'bad'
        html.append(row([r['batch'], label, escape(c['case_id']), f'<span class="{cls}">{pct(c["total_return"])}</span>', pct(c['annual_return']), pct(c['max_drawdown']), f"{c['sharpe_zero_rf']:.2f}", pct(avg), f'{pos}/45']))
html.append('</table>')
html.append('<p class="muted">单案例最高收益不代表可复制；不同批次为固定随机种子下的1—3因子跨族候选搜索（各2000个、入围8个），存在多重检验赢家诅咒。</p>')
html.append('<h2>旧池 vs 新全A入围组合</h2>')
for b in BATCHES:
    r = next(x for x in batch_rows if x['batch'] == b)
    html.append(f'<div class="shortlist"><b>{b}</b> <span class="muted">新池seed {r["new_seed"]} · 相同ID重叠 {len(r["old_shortlist_overlap"])}/8 · 新池候选2000，平均案例收益 {pct(r["new_avg_total_return"])}</span><div style="display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-top:6px"><div><u>旧154只入围</u><ol>' + ''.join(f'<li><code>{escape(x)}</code></li>' for x in shortlists[b]['old']) + '</ol></div><div><u>新全A入围</u><ol>' + ''.join(f'<li><code>{escape(x)}</code>' + (' <span class="good">（与旧池相同ID）</span>' if x in r['old_shortlist_overlap'] else '') + '</li>' for x in shortlists[b]['new']) + '</ol></div></div></div>')
html.append('<h2>基线策略跨资金档（c00 = reversal_20 + bp + amihud_20）</h2>')
html.append('<table><tr><th>初始资金</th><th>旧池总收益</th><th>旧池最大回撤</th><th>旧池Sharpe</th><th>新全A总收益</th><th>新全A最大回撤</th><th>新全A Sharpe</th></tr>')
for b in baseline_rows:
    o, n = b['old'], b['new']
    html.append(row([f"{b['capital_cny']:,}", pct(o['total_return']), pct(o['max_drawdown']), f"{o['sharpe_zero_rf']:.2f}", pct(n['total_return']), pct(n['max_drawdown']), f"{n['sharpe_zero_rf']:.2f}"]))
html.append('</table>')
html.append('<h2>新全A：全部批次总收益最高的12个账本案例</h2>')
html.append('<table><tr><th>批次</th><th>案例</th><th>组合</th><th>总收益</th><th>年化</th><th>最大回撤</th><th>Sharpe</th></tr>')
for c in top_new:
    html.append(row([c['batch'], escape(c['case_id']), f'<code>{escape(c["candidate_id"])}</code>', pct(c['total_return']), pct(c['annual_return']), pct(c['max_drawdown']), f"{c['sharpe_zero_rf']:.2f}"]))
html.append('</table>')
html.append('<h2>数据核验</h2><ul>')
html.append(f'<li>新宽矩阵5060个交易日 × 5880只证券（2006-01-04至2026-11-04），50因子评分shape {manifest["shape"]}、float32；旧冻结面板4900只证券全部可映射。</li>')
html.append(f'<li>与旧冻结面板逐格比对：扫描旧面板{val["old_panel_rows_scanned"]:,}行；close、adj_close、adj_factor、amount、pb、up_limit、down_limit、suspended在共同有效单元格上按相对容差1e-6比较，mismatch均为0。</li>')
html.append('<li>该比对验证新旧矩阵在共同有效格上一致；不表示缺失值口径相同（旧panel停牌/无行情格为空，新矩阵另有来自ts_adj_factor的额外复权因子覆盖）。</li>')
html.append('</ul>')
html.append('<h2>新池定义与口径</h2><table><tr><th>维度</th><th>旧池（20261209冻结）</th><th>新池（20261230重建）</th></tr>')
html.append('<tr><td>证券数</td><td>4900只冻结面板，资格缓存仅保留154只</td><td>5880只有行情的证券：沪深主板、创业板、科创板、北交所</td></tr>')
html.append('<tr><td>筛选方式</td><td>按2014–2026全区间行情完整性事后筛出，非时点池，含幸存者偏差</td><td>保留全部有行情证券（含之后退市者），按日度规则筛合格；不是全区间完整性筛选</td></tr>')
html.append('<tr><td>日度合格规则</td><td>上市满120个交易日、20日成交额≥2000万元、反转/BP/Amihud非空、行业非空</td><td>同一口径；另剔除ST代理标记，执行层加入涨跌停/停牌约束</td></tr>')
html.append('<tr><td>行业</td><td>yfinance静态sector，旧panel industry_static（302只缺失）</td><td>cn_info.sector静态快照，缺失归Unknown一组，不是时点行业</td></tr>')
html.append(f'<tr><td>日均合格数（2024+）</td><td>154只（近720交易日日均合格约152/154）</td><td>{univ["stats"]["eligible_2024plus_mean"]:.1f}只；最后一日{univ["stats"]["eligible_last_day"]}只</td></tr>')
html.append('<tr><td>交易约束</td><td>旧回测未传入逐日涨跌停/停牌表</td><td>使用ts_stk_limit涨跌停与ts_suspend_d停牌；统一100股整手近似</td></tr></table>')
html.append('<h2>局限与未审计项</h2><ul>')
for t in ['ST识别：ts_namechange为空且下载接口403，用日涨跌停价相对昨收约5%的价限代理；只能识别主板5%涨跌停风险警示股，创业板/科创板注册制后20%及北交所30%的ST、2006-01-04至2007-01-03无涨跌停数据期间无法识别。退市前证券保留至无行情。','行业标签只来自cn_info.sector静态快照（5212只有值，668只Unknown含北交所），不是时点行业；只用于因子打分时的行业内标准化。新重建未采用旧industry_static CSV。','全A包括科创板、创业板、北交所；回测统一按100股整手近似，未单独建模科创板200股起、北交所申报数量规则、不同涨跌幅制度下的流动性差异及退市清算。','PB为日频静态表可得时点；复权版本、公司行动与退市整理期未完成点时审计；600018.SH在2006-01-04至2006-09-25缺170个复权因子，adj_close留空。','本地ts_stock_basic有5921只，ts_daily有行情5880只；未在ts_daily出现且缺少行情的41只证券未进入矩阵（多为2006年前退市老证券）。','2014-2026历史已被反复研究；2024-2026账本仍是时间顺序延后评估，不是未触碰的样本外；费率沿用项目假设（万1.5、最低5元、双边10bp滑点、卖出税费10bp、1%参与率），非实盘确认成本。','r3/r4/r5种子分别为20261209/20261210/20261211；r5用新r3和新r4的candidate_screen.csv排除3476个已筛ID，三批各2000个候选。']:
    html.append(f'<li>{escape(t)}</li>')
html.append('</ul>')
html.append(r'<p class="muted">完整产物：项目根目录下 data\、universe\、scores\、r3\、r4\、r5\、validation\；对照JSON：comparison_summary_20261230.json；校验脚本：scripts\validate_rebuild.py，对照脚本：scripts\compare_old_new.py。</p>')
html.append('</body></html>')
HT = ROOT/'旧池154_vs_全A对照_20261230.html'
HT.write_text('\n'.join(html), encoding='utf-8')
print('wrote', MD, HT)
for r in batch_rows: print(r['batch'], 'avg old/new', round(r['old_avg_total_return']*100,2), round(r['new_avg_total_return']*100,2), 'overlap', r['old_shortlist_overlap'], 'best old', r['old_best']['case_id'], round(r['old_best']['total_return']*100,2), 'best new', r['new_best']['case_id'], round(r['new_best']['total_return']*100,2))
