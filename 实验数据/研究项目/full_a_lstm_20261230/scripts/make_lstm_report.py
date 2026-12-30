import json, re, html, hashlib
from pathlib import Path
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

PROJECT = Path(__file__).resolve().parents[1]
protocol = json.loads((PROJECT/'protocol.json').read_text(encoding='utf-8'))
psha = hashlib.sha256((PROJECT/'protocol.json').read_bytes()).hexdigest()
seeds = [int(x) for x in protocol['seeds']]
metrics = {s: json.loads((PROJECT/'runs'/f'seed_{s}'/'metrics.json').read_text(encoding='utf-8')) for s in seeds}
summary = json.loads((PROJECT/'backtest'/'summary.json').read_text(encoding='utf-8'))
S = {x['name']: x for x in summary['strategies']}
bouter = summary['benchmark_ideal_equal_weight']['metrics']
bm = bouter['metrics']; bannual = bouter['annual']

def pct(x, digits=2):
    return f'{100*x:.{digits}f}%'

def num(x, digits=2):
    return f'{x:,.{digits}f}'

plt.rcParams.update({'font.family':'DejaVu Sans','font.size':9})
fig, ax = plt.subplots(figsize=(11,5), dpi=160)
for i, s in enumerate(seeds):
    f = pd.read_csv(PROJECT/'backtest'/'nav'/f'lstm_seed_{s}.csv')
    ax.plot(pd.to_datetime(f['date'].astype(str)), f['nav']/100000.0, color='#8fa9c4', lw=0.9, alpha=0.75, label='Individual seeds (100k/top12)' if i==0 else None)
f = pd.read_csv(PROJECT/'backtest'/'nav'/'lstm_ensemble_primary_100k_top12.csv')
ax.plot(pd.to_datetime(f['date'].astype(str)), f['nav']/100000.0, color='#1456a0', lw=2.1, label='Seed-ensemble primary (after costs)')
f = pd.read_csv(PROJECT/'backtest'/'nav'/'lstm_ensemble_stress_3x_slippage_primary.csv')
ax.plot(pd.to_datetime(f['date'].astype(str)), f['nav']/100000.0, color='#d17a22', lw=1.4, label='Ensemble, 3x slippage stress')
f = pd.read_csv(PROJECT/'backtest'/'nav'/'eligible_equal_weight_ideal.csv')
ax.plot(pd.to_datetime(f['date'].astype(str)), f['nav']/100000.0, color='#444444', lw=1.6, ls='--', label='Ideal equal-weight universe (gross, no costs)')
ax.set_title('Full-A cross-sectional LSTM - historical replay 2024-01-02 to 2026-11-04')
ax.set_ylabel('NAV per 1 CNY initially invested')
ax.grid(True, axis='y', alpha=0.25); ax.set_axisbelow(True)
for side in ('top','right'): ax.spines[side].set_visible(False)
ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1,7])); ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax.legend(loc='upper left', frameon=False, fontsize=8)
fig.tight_layout(); fig.savefig(PROJECT/'backtest_curve.png'); plt.close(fig)

L = []
def add(*xs):
    for x in xs:
        L.append(x)

def table(headers, rows):
    L.append('| ' + ' | '.join(headers) + ' |')
    L.append('|' + '|'.join(['---']*len(headers)) + '|')
    for row in rows:
        L.append('| ' + ' | '.join(str(v) for v in row) + ' |')
    L.append('')

add('# 全A股共享权重横截面 LSTM：构建、训练与历史复测报告', '',
    '**日期：** 2026-12-30　　**实验 ID：** §full_a_xsection_lstm_20261230§　　**协议 SHA-256：** §' + psha + '§', '',
    '> 结论先行：新模型已经按“全A、共享权重、从头训练”的口径完成正式训练与独立历史复测，排名信号可测；但主组合在扣费后没有明显跑赢无成本全A等权理想基准，2026年段回撤明显。本研究应定位为可复现的研究原型，而不是已验证可实盘盈利的策略。', '',
    '## 1. 执行摘要', '',
    '- **完成了什么：** 以全A股面板可用的 5,060 个交易日 × 5,880 只证券为覆盖范围，把50个预计算横截面因子分数与5个工程/市场状态特征拼成55维输入；用20日时序窗口训练一个全市场共享权重的LSTM横截面排序器。它不是原“每只股票各训一个LSTM”的简单扩池，也没有沿用旧LSTM的权重。',
    '- **输入与输出：** 输入不含股票代码、行业哑变量或股票嵌入；输出是每只合格股票在信号日的单一相对排名分数。组合只做多分数最高的少数股票，研究目标是未来20个交易日的横截面相对收益排名，不是绝对涨跌预测。',
    f'- **样本内验证到历史留出：** 三个预注册随机种子全部完成。测试段周度平均日Rank IC分别为 {pct(metrics[seeds[0]]["test"]["ic_mean"])}、{pct(metrics[seeds[1]]["test"]["ic_mean"])}、{pct(metrics[seeds[2]]["test"]["ic_mean"])}，IC为正的信号日比例为 {pct(metrics[seeds[0]]["test"]["ic_positive_rate"],1)}–{pct(metrics[seeds[2]]["test"]["ic_positive_rate"],1)}，说明分数与后续20日收益之间有一致的横截面排序信息。',
    f'- **主策略结果：** 三随机种子等权集成、10万元、Top-12、单股上限20%、5交易日再平衡，在 2024-01-02 至 2026-11-04 的期末资产为 **{num(S["lstm_ensemble_primary_100k_top12"]["metrics"]["final_nav"])} 元**，区间总收益 **{pct(S["lstm_ensemble_primary_100k_top12"]["metrics"]["total_return"])}**，年化 {pct(S["lstm_ensemble_primary_100k_top12"]["metrics"]["annual_return"])}，Sharpe（无风险利率按0）= **{S["lstm_ensemble_primary_100k_top12"]["metrics"]["sharpe_zero_rf"]:.3f}**，最大回撤 **{pct(S["lstm_ensemble_primary_100k_top12"]["metrics"]["max_drawdown"])}**。',
    f'- **与基准比较：** 同期“合格全A等权、T-1池、收盘到收盘、零成本”的理想参考基准总收益 **{pct(bm["total_return"])}**、年化 {pct(bm["annual_return"])}、Sharpe {bm["sharpe_zero_rf"]:.3f}、最大回撤 {pct(bm["max_drawdown"])}。主策略的总收益、Sharpe和最大回撤都略弱于这个**尚未扣任何成本的理想基准**，因此不能声称已获得稳健的扣费超额收益。',
    f'- **成本与脆弱性：** 把滑点从0.1%放大到0.3%，集成组合总收益降至 **{pct(S["lstm_ensemble_stress_3x_slippage_primary"]["metrics"]["total_return"])}**（下降 {100*(S["lstm_ensemble_primary_100k_top12"]["metrics"]["total_return"]-S["lstm_ensemble_stress_3x_slippage_primary"]["metrics"]["total_return"]):.2f} 个百分点），Sharpe降至 {S["lstm_ensemble_stress_3x_slippage_primary"]["metrics"]["sharpe_zero_rf"]:.3f}。单种子总收益从 {pct(S[f"lstm_seed_{seeds[2]}"]["metrics"]["total_return"])} 到 {pct(S[f"lstm_seed_{seeds[0]}"]["metrics"]["total_return"])} 不等，路径波动很大；不能事后挑表现最好的种子作为结论。',
    f'- **最终判断：** 排名IC是正面证据，2024与2025两个年段主策略也跑赢理想基准；但2026年段明显落后、主策略全区间略逊理想基准、种子离散与成本敏感同时存在。更恰当的表述是“共享权重LSTM已学到可测的全A横截面信号，但长仓Top-12组合尚未证明稳定净超额”。', '')

add('## 2. 从最近实验总结得到的建模约束', '',
    '本次设计吸收了此前因子组合与LSTM实验暴露出的主要问题，而不是把旧配置原样放大：', '')
table(['近期实验观察', '本次建模选择'], [
    ['原因子组合r3/r4/r5共用固定的154只股票池，三批均有很高平均案例收益；全A池重建后入选组合、平均收益和基准收益都发生明显变化。固定小池与全区间行情完整性筛选可能放大历史结果，旧排名并不稳健。', '另建全A研究目录、从头重训，不覆盖旧154池实验；保留旧结果作对照，不把旧小池收益当作全A预期。'],
    ['旧分数阶LSTM对每只股票独立训练、每次滚动重训，计算量随股票数线性膨胀；原实验只在约30只沪市股票中随机抽样。', '改为全市场共享一套网络权重，样本单位是“股票×信号日”；一次前向即可给全A合格股票打分，可扩展性显著提高。'],
    ['20日预测标签在周频信号间高度重叠，日度IC若按独立样本解释会夸大显著性；旧结果还需要防范用测试段反复调参。', '固定2010–2020训练、2021–2023仅作验证选模、2024–2026-11-04仅作历史复测；早停只看验证IC，测试不回流训练或选模；IC仅作诊断，不作独立显著性检验。'],
    ['策略收益不仅取决于IC，还受停牌、涨跌停、整手、佣金、最低佣金、印花税、滑点和容量影响。', '复用带交易约束的独立引擎：T-1信号、T开盘成交、佣金0.015%（最低5元）、卖出印花税0.1%、滑点0.1%、参与率1%、100股整手；加入3倍滑点压力及小资金/大资金敏感性；每策略独立重算账本并强制校验通过。'],
    ['旧回测的股票池更窄、交易约束口径与实盘有差距；全A扩展会引入科创/北交、ST识别和退市等新问题。', '使用本地数据库导出的全A宽矩阵并沿用原因子权重方案；明确披露ST代理与整手规则的局限，不改写原始数据去迎合回测。'],
])

add('## 3. 近期每日论文如何映射到模型设计', '',
    '依据本机 §C:\\Users\\lrx14\\Desktop\\每日论文§ 中最近的 §stock-paper-batch-065..069§ 清单与标题/摘要级综述选题。这些文件是本地小模型对摘要层面的整理，本次没有逐篇核对全文或复现论文实验；下表是**建模假设的来源与边界**，不是对论文结论的引用或收益复现。', '')
table(['论文（所在批次）', '可借鉴的线索', '本次落地', '边界'], [
    ['Small Rebalanced Portfolios Often Beat the Market over Long Horizons（batch-067）', '小持有数、规则化定期再平衡值得优先检验，而不是只追求大体量复杂组合。', '主组合Top-12、每5个交易日决策与执行；另测1万元/Top-5与20万元/Top-20、单股上限20%，对照全等权基准。', '未复现论文样本与统计方法；本次实测小组合并非在所有资金档都更好，10k/Top-5回撤反而更大。'],
    ['Predicting Returns Out of Sample: A Naïve Model Averaging Approach（batch-066）', '简单的模型平均可降低对单一预测器的依赖。', '预注册3个随机种子；每个种子先做逐日横截面标准化，再等权平均分数形成主信号；主评估使用集成而非事后最佳种子。', '这里平均的是3个LSTM随机种子，不是论文的具体预测模型或权重估计；种子间结果仍有明显路径离散。'],
    ['Volatility Shocks, Leverage Effects, and Time-Varying Conditional Skewness；Idiosyncratic Volatility, Growth Options, and the Cross-Section of Returns（batch-066）', '波动、特质波动、偏度和条件信息与横截面收益相关。', '直接纳入50因子中的多窗口波动率、下行波动、偏度、峰度、beta_60/120、残差波动等；并构造过去20日市场收益、市场波动、横截面离散度三个经验状态特征。', '未估计论文的结构性条件beta/波动状态方程；特征仅为日常日线的统计代理，不能从预测IC推断这些经济机制为因果。'],
    ['Empirical Asset Pricing with Many Test Assets（batch-066）；Firm Characteristics and Global Stock Returns: A Conditional Asset Pricing Model（batch-069）', '多特征、条件信息与非线性交互可能包含增量信息。', '50个因子分数 + 5个工程特征作为高维输入，让LSTM学习跨因子的时序非线性；训练目标强调横截面相对排名。', '不是对论文资产定价模型的复刻；没有加入全球样本、基准宏观经济数据或结构约束，特征重要性尚未做因果识别。'],
    ['Trend Factor in China: The Role of Large Individual Trading（batch-065）', '中国市场趋势、成交量/成交额与个人交易行为可能提供信息。', '使用既有量价因子中的amount_trend、amount_contraction、amount_volatility、price_amount_correlation、日内/隔夜反转等，并新增大额流动性代理log_amount20_cs_z。', '没有投资者账户、龙虎榜或逐笔个人交易数据，只有日线成交额与价格统计。'],
    ['Test for Trading Costs Effect in a Portfolio Selection Problem with Recursive Utility（batch-069）', '交易成本会改变最优持仓与再平衡，成本压力应与收益同时报告。', '基础费用之外加3倍滑点压力、10k/Top-5和200k/Top-20敏感性、换手和显式成本分解；总收益、年化、波动、Sharpe、最大回撤并列。', '没有求解递归效用优化器，成本假设来自项目原有回测口径，不是以实盘成交反推的冲击模型。'],
    ['Exploiting Intraday Decompositions in Realized Volatility Forecasting: A Forecast Reconciliation Approach（batch-066）', '用日内已实现波动分解与预测对账改善风险预测。', '本次明确未落地为分钟级模型：数据源只有日OHLC、成交额与涨跌停，没有分钟线/已实现方差分解。', '这是后续数据扩展方向；当前波动特征全部为日线代理，不能宣称复现该论文。'],
    ['Forecasting Value-at-Risk Using Deep Neural Network Quantile Regression（batch-069）；Characterizing the Variance Risk Premium: The Role of the Leverage Effect（batch-069）', '神经网络分位数回归与尾部风险/波动风险溢价值得纳入风险管理。', '本次训练目标是横截面收益排名的软分类，不是VaR/分位数损失；当前没有期权隐含波动或VaR模型。', '无期权数据与风险覆盖模块，量化风险仅用回测回撤、波动和滑点压力表现，后续可再研究。'],
])

add('## 4. 数据、特征与股票池', '',
    '- **数据源（只读）：** §E:\\量化\\stock\\实验数据\\研究项目\\full_a_rebuild_20261230§ 下的 §data/matrices§、§universe§、§scores§。此前已由本地 §stocks.db§ 重建并核对的5060×5880宽面板，不直接读取数据库逐日查询。日期范围 2006-01-04 至 2026-11-04，共 5,880 只证券。',
    '- **资格池：** 上市交易日满120日、20日平均成交额不低于2,000万元、反转/B/P/Amihud等因子可用，并排除ST价限代理、停牌或风险警示状态；每日并非5,880只全可交易。全历史日均合格比例约0.412，约合2,421只/日；2024年以后日均约4,971只，最新日期约5,102只。模型覆盖5,880只证券，但只在每日合格池中打分与选股。',
    '- **55维输入：** 50个原始因子分数（反转、跳过1个月的动量、波动、下行波动、偏度、峰度、Amihud非流动性、成交额收缩/波动/趋势、量价相关、均线距离、距高点、区间位置、日内反转、隔夜反转、振幅、beta、残差波动、B/P与变化、波动调整反转等，均为日线频率）+5个工程特征：§log_amount20_cs_z§、§market_return20§、§market_vol20§、§market_dispersion20§、§factor_availability§。',
    '- **特征时点与标准化：** 20日均成交额先做log1p，再在当日合格池内做中位数/MAD稳健标准化并截尾±3；市场状态特征只使用截至当日的数据做滚动20日和扩张窗口标准化；最后一个是当日50因子有限值的比例，缺失/非有限因子值填0但由该比例保留缺失强度信息。LSTM训练本身不使用行业或股票身份。',
    '- **标签：** §forward20[t] = adj_open[t+21] / adj_open[t+1] - 1§，即下一交易日开盘到约20个交易日后开盘的复权收益；使用未来信息仅作为监督标签，预测特征不含未来值。',
    '- **训练目标：** 每个信号日在合格且标签有限的股票中，将未来20日收益转为平均秩百分位；上下各2%尾部设deadzone并裁剪到[0,1]，再归一化使每日软标签和为1；损失为带温度0.25的soft-target交叉熵。模型只被要求学会当日横截面排序，不预测市场整体涨跌。', '')

add('## 5. 模型、训练与随机种子', '',
    '- **结构：** 输入Dropout 0.10 → 2层LSTM（hidden 96，层间dropout 0.20，batch-first）→ 取最后时间步 → LayerNorm(96) → Linear(96,1)。参数量133,537，三个种子结构相同。',
    '- **优化：** AdamW（lr=0.001，weight_decay=0.0001）；梯度裁剪1.0；ReduceLROnPlateau(mode=max, factor=0.5, patience=3, min_lr=1e-5)监控验证IC。每epoch打乱周度训练日，每日从目标为正的样本中抽128只（不足有放回），16个日期组成一批，共2,048个样本。',
    '- **早停与选模：** 仅看验证段周度平均日Spearman IC；至少提升0.0005算改进，连续12个epoch无改进即停，最多80个epoch；回滚到验证IC最佳checkpoint。测试段不参与训练、学习率调度或早停。',
    '- **时间切分：** 训练信号2010-01-04至2020-12-31，标签必须在2020-12-31前成熟（531个周度信号）；验证信号2021-01-04至2023-12-29，标签成熟至2023-12-29（142个周度信号）；历史留出信号为2024-01-02以后。为按T开盘执行，导出周度预测共138个信号，首笔是2023-12-29收盘信号用于2024-01-02开盘，最后一个交易信号对应2026-11-04开盘。', '')
table(['随机种子', '最佳epoch', '实际运行epoch', '训练IC', '验证IC', '留出IC均值', '留出IC>0比例', '留出Top-20相对池均值20d'], [
    [s, metrics[s]['best_epoch'], metrics[s]['epochs_run'], pct(metrics[s]['train']['ic_mean']), pct(metrics[s]['validation']['ic_mean']), pct(metrics[s]['test']['ic_mean']), pct(metrics[s]['test']['ic_positive_rate'],1), pct(metrics[s]['test']['top20_excess_20d'],3)] for s in seeds
])
add('留出IC统计基于已成熟的133个周度信号（每周约间隔5个交易日），Top-20相对池均值是该日模型分数最高20只的20日平均收益减去同日合格池等权平均，仅为排序诊断；它不等同于主策略的扣费收益，也不把重叠标签当成独立显著性样本。三个种子的IC接近，但单种子组合收益相差很大，说明IC到实际组合还受选股边界、成交与持仓路径影响。', '')

add('## 6. 独立历史复测结果', '',
    '所有策略共用本报告定义的T-1信号、T开盘成交和相同的账户引擎；每个策略单独重放账本并由 §validate_ledger§ 独立复算，7个策略全部 §passed=true§。基准是理想参考：每个交易日按T-1合格池全等权持有、收盘到收盘、无交易成本、无滑点、非真实可交易账户，因此主策略即使小幅落后，也说明不能宣称有稳健净超额。', '')
rows = []
for name in ['lstm_seed_20261230','lstm_seed_20261231','lstm_seed_20270101','lstm_ensemble_primary_100k_top12','lstm_ensemble_stress_3x_slippage_primary','lstm_ensemble_sensitivity_10k_top5','lstm_ensemble_sensitivity_200k_top20']:
    x = S[name]; m = x['metrics']; p = x['profile']
    rows.append([name, num(p['capital'],0), p['top_n'], f"{x['slippage']*100:.1f}%", pct(m['total_return']), pct(m['annual_return']), pct(m['annual_volatility']), f"{m['sharpe_zero_rf']:.3f}", pct(m['max_drawdown']), num(m['final_nav']), '通过'])
table(['策略','初始资金','TopN','滑点','区间总收益','年化','年化波动','Sharpe(rf=0)','最大回撤','期末资产','账本校验'], rows)
add('![全A LSTM历史复测净值曲线](backtest_curve.png)', '',
    '**净值图读法：** 浅蓝细线是3个单种子策略；深蓝是预注册的主集成策略；橙线是3倍滑点压力；灰色虚线是无成本理想等权基准。初始净值均归一为1。单种子之间的巨大路径差异与集成后的相对平滑形成对照，但集成并没有获得对理想基准的稳定优势。', '')
add('### 6.1 主策略、成本压力与理想基准的分年表现', '')
def annual_row(label, a):
    return [label, pct(a['2024']['total_return']), pct(a['2024']['max_drawdown']), pct(a['2025']['total_return']), pct(a['2025']['max_drawdown']), pct(a['2026']['total_return']), pct(a['2026']['max_drawdown'])]
table(['策略','2024收益','2024最大回撤','2025收益','2025最大回撤','2026年内收益','2026年内最大回撤'], [
    annual_row('集成主策略 100k/Top-12', S['lstm_ensemble_primary_100k_top12']['annual']),
    annual_row('3倍滑点压力', S['lstm_ensemble_stress_3x_slippage_primary']['annual']),
    annual_row('理想等权基准（零成本）', bannual),
])
add('注：2026年段只到11月4日，不是完整自然年；分年收益直接读取各年段区间总收益，不将2026年段年化值当作全年实际收益。主策略在2024、2025年段跑赢理想基准，但在2026年段落后明显（约-20.6%对-10.3%），是拖累全区间的主因之一。', '')
primary = S['lstm_ensemble_primary_100k_top12']; c = primary['costs']
add('### 6.2 成交、成本与容量线索', '',
    f'- 主集成策略全期成交 **{int(c["orders"])} 笔订单**，期末资产 {num(primary["metrics"]["final_nav"])} 元；显式成本包括佣金 {num(c["commission"])} 元、卖出印花税 {num(c["sell_tax"])} 元、滑点成本 {num(c["slippage_cost"])} 元。平均持仓约 {primary["holdings"]["holdings_mean"]:.2f} 只，平均股票仓位约 {pct(primary["holdings"]["exposure_mean"],1)}。',
    f'- 3倍滑点下，期末资产从 {num(primary["metrics"]["final_nav"])} 降至 {num(S["lstm_ensemble_stress_3x_slippage_primary"]["metrics"]["final_nav"])} 元，滑点成本升至 {num(S["lstm_ensemble_stress_3x_slippage_primary"]["costs"]["slippage_cost"])} 元，波动与回撤基本维持但收益明显缩减。',
    f'- 1万元/Top-5更集中：总收益 {pct(S["lstm_ensemble_sensitivity_10k_top5"]["metrics"]["total_return"])}、最大回撤 {pct(S["lstm_ensemble_sensitivity_10k_top5"]["metrics"]["max_drawdown"])}，明显差于主档；小资金下整手与最低佣金限制更突出。20万元/Top-20：总收益 {pct(S["lstm_ensemble_sensitivity_200k_top20"]["metrics"]["total_return"])}、Sharpe {S["lstm_ensemble_sensitivity_200k_top20"]["metrics"]["sharpe_zero_rf"]:.3f}、最大回撤 {pct(S["lstm_ensemble_sensitivity_200k_top20"]["metrics"]["max_drawdown"])}，绝对收益略高于理想基准，但领先幅度仅约 {100*(S["lstm_ensemble_sensitivity_200k_top20"]["metrics"]["total_return"]-bm["total_return"]):.2f} 个百分点，不能由此宣称稳健跑赢。', '')

add('## 7. 结果解读与风险提示', '',
    '1. **模型与数据的口径已改变：** 这是从零训练的全A共享权重网络；旧LSTM的逐股权重不可复用，旧30只随机样本结果不能当成本模型的直接基准。它覆盖全A资格池并从中选股，不等价于每天实际持有5,880只股票。',
    '2. **有信号不等于可盈利：** 三个种子留出IC均值约11%–12%且为正的日期约78%–81%，是跨种子一致的正面证据；但Top-20相对合格池的20日平均超额只有约0.66–1.34个百分点，IC的幅度不应被理解为可直接提取的组合年化收益。',
    '3. **主结论偏审慎：** 主集成总收益29.23%低于零成本理想基准30.16%，Sharpe与最大回撤也不占优；单种子最高63.35%不能被当作主结果。按协议以集成作为主评估，避免用测试期挑种子造成数据窥探。',
    '4. **2026年段出现明显风格/路径风险：** 2024和2025年段主集成跑赢理想基准，但2026年至11月4日回撤达33.18%，收益-20.58%，理想基准同期-10.33%。仅凭约2.8年回放不能判断这是暂时市场风格还是模型特征失效。',
    '5. **成本与容量不可忽略：** 3倍滑点就使区间收益减少约5.38个百分点；小资金策略最大回撤接近46%。尚未建立盘口冲击、涨跌停排队概率、容量曲线与真实券商成交回测，因此不要把费用为假设的结果当实盘可实现。',
    '6. **可以继续的研究方向但本次未自动执行：** 按时间滚动重训并只用过去验证；对ST/更名/行业做点时数据补全；加入分钟级/已实现波动特征；用真实成交反推成本；尝试风险模型、分位数尾部损失或跨模型/跨epoch集成。它们需要新的预注册实验与样本外验证，不应在看到本次测试结果后无约束调参再报同一测试期收益。', '')

add('## 8. 复现、校验与产物', '',
    '- 项目根目录：§E:\\量化\\stock\\实验数据\\研究项目\\full_a_lstm_20261230§。',
    '- 设计与预注册：§protocol.json§；数据缓存：§cache/features_float16.npy§、§cache/forward20_float32.npy§；训练输出：§runs/seed_20261230§、§runs/seed_20261231§、§runs/seed_20270101§。每个目录含 §best.pt§、§history.json§、§metrics.json§、§test_predictions_seed*.npz§、验证/测试逐信号指标CSV。§runs/_smoke§ 是烟测输出，未用于本报告结论。',
    '- 回测输出：§backtest/summary.json§、§backtest/nav/*.csv§、§backtest/orders/*.csv§；本报告与图：§全A横截面LSTM报告_20261230.md§、§.html§、§backtest_curve.png§。',
    '- 校验：三个正式种子均 §smoke=false§；回测脚本强制核对每个种子的 §protocol_sha256§、预测文件SHA-256与 §metrics.json§ 一致、非烟测、预测轴一致、位置轴一致；7个策略独立 §validate_ledger.passed=true§。旧因子组合目录及旧LSTM入口文件未被修改。', '',
    '复现命令（PowerShell，工作目录为项目根目录）：', '',
    '~~~powershell',
    "$py = 'E:\\量化\\stock\\.venv312\\python.exe'",
    '& $py scripts\\train_full_a_lstm.py --seed 20261230 --output-dir runs\\seed_20261230 --device cuda:0',
    '& $py scripts\\train_full_a_lstm.py --seed 20261231 --output-dir runs\\seed_20261231 --device cuda:0',
    '& $py scripts\\train_full_a_lstm.py --seed 20270101 --output-dir runs\\seed_20270101 --device cuda:0',
    '& $py scripts\\backtest_full_a_lstm.py',
    '& $py scripts\\make_lstm_report.py',
    '~~~', '',
    '## 9. 限制清单', '',
    '- **ST识别：** 本地 §ts_namechange§ 抓取因权限失败为空，只能以约5%涨跌停价限代理主板风险警示；20%/30%板块的ST及2006–2007无价限期间无法完整识别，因此资格池存在残余风险。',
    '- **行业：** 仅用于上游50因子横截面中性化；使用静态 §cn_info.sector§ 快照，668只Unknown，不是时点行业分类；LSTM直接输入不含行业。',
    '- **交易规则：** 全A统一按100股整手近似，未单独建模科创板200股起、北交所差异化申报/撮合规则；印花税、佣金、滑点、参与率是项目假设，非账户实测。',
    '- **样本外含义：** 2024–2026是协议内的历史留出，不是全新未见市场；此前其他研究也看过该段历史。2026年段不完整，所有年化值仅为区间年化，非实际全年。',
    '- **统计限制：** 周度20日标签重叠，未做HAC/块bootstrap等显著性修正；结果对随机种子较敏感，3个种子不足以估计完整的模型不确定性。',
    '- **论文映射：** 每日论文清单是标题/摘要级线索，并非全文系统综述或复现；未引入期权、分钟线、投资者账户、宏观状态变量，不能宣称已实现全部论文方法。')

md = '\n'.join(L) + '\n'
md_path = PROJECT/'全A横截面LSTM报告_20261230.md'
md_path.write_text(md.replace('§', chr(96)), encoding='utf-8')

BT = chr(96)
def inline(s):
    parts = re.split(r'(§[^§]+§)', s)
    out = []
    for part in parts:
        if len(part) > 1 and part.startswith('§') and part.endswith('§'):
            out.append('<code>' + html.escape(part[1:-1]) + '</code>')
        else:
            t = html.escape(part)
            t = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', t)
            t = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2">\1</a>', t)
            out.append(t)
    return ''.join(out)

def split_row(s):
    return [c.strip() for c in s.strip().strip('|').split('|')]

def render(mdtext):
    lines = mdtext.splitlines(); res = []; i = 0
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1; continue
        if ln.startswith(BT*3) or ln.startswith('~~~'):
            fence = ln[:3]; i += 1; buf = []
            while i < len(lines) and not lines[i].startswith(fence):
                buf.append(html.escape(lines[i])); i += 1
            i += 1; res.append('<pre><code>' + '\n'.join(buf) + '</code></pre>'); continue
        m = re.match(r'^(#{1,4})\s+(.*)$', ln)
        if m:
            level = len(m.group(1)); res.append(f'<h{level}>' + inline(m.group(2)) + f'</h{level}>'); i += 1; continue
        m = re.match(r'^!\[([^\]]*)\]\(([^)]+)\)$', ln)
        if m:
            res.append('<figure><img src="' + html.escape(m.group(2), quote=True) + '" alt="' + html.escape(m.group(1), quote=True) + '"><figcaption>' + html.escape(m.group(1)) + '</figcaption></figure>'); i += 1; continue
        if ln.startswith('|'):
            rows = []
            while i < len(lines) and lines[i].startswith('|'):
                rows.append(lines[i]); i += 1
            headers = split_row(rows[0]); body = [split_row(x) for x in rows[2:]]
            t = '<div class="table-wrap"><table><thead><tr>' + ''.join('<th>' + inline(c) + '</th>' for c in headers) + '</tr></thead><tbody>'
            for row in body:
                t += '<tr>' + ''.join('<td>' + inline(c) + '</td>' for c in row) + '</tr>'
            res.append(t + '</tbody></table></div>'); continue
        if ln.startswith('- '):
            items = []
            while i < len(lines) and lines[i].startswith('- '):
                items.append('<li>' + inline(lines[i][2:]) + '</li>'); i += 1
            res.append('<ul>' + ''.join(items) + '</ul>'); continue
        if re.match(r'^\d+\.\s+', ln):
            items = []
            while i < len(lines) and re.match(r'^\d+\.\s+', lines[i]):
                items.append('<li>' + inline(re.sub(r'^\d+\.\s+', '', lines[i])) + '</li>'); i += 1
            res.append('<ol>' + ''.join(items) + '</ol>'); continue
        if ln.startswith('> '):
            buf = []
            while i < len(lines) and lines[i].startswith('> '):
                buf.append(lines[i][2:]); i += 1
            res.append('<blockquote>' + inline(' '.join(buf)) + '</blockquote>'); continue
        buf = [ln]; i += 1
        while i < len(lines) and lines[i].strip() and not lines[i].startswith(('#','|','- ','> ','!',BT*3,'~~~')) and not re.match(r'^\d+\.\s+', lines[i]):
            buf.append(lines[i]); i += 1
        res.append('<p>' + inline(' '.join(buf)) + '</p>')
    return '\n'.join(res)

css = '''
body{font-family:"Microsoft YaHei","Segoe UI",Arial,sans-serif;line-height:1.75;color:#222;max-width:1180px;margin:28px auto;padding:0 26px;background:#fff}
h1{font-size:30px;border-bottom:3px solid #1456a0;padding-bottom:12px;color:#123b66}
h2{margin-top:34px;font-size:23px;border-left:5px solid #1456a0;padding-left:12px;color:#123b66}
h3{font-size:18px;color:#234e73}
p,li{font-size:15px} code{background:#eef2f7;padding:2px 5px;border-radius:4px;font-family:Consolas,monospace;font-size:13px}
pre{background:#17212b;color:#e8eef5;padding:16px;border-radius:8px;overflow-x:auto} pre code{background:none;color:inherit;padding:0}
.table-wrap{overflow-x:auto;margin:14px 0} table{border-collapse:collapse;width:100%;font-size:13px}
th{background:#173e66;color:white;padding:8px 9px;text-align:left;white-space:nowrap} td{border-bottom:1px solid #dbe3ea;padding:8px 9px;vertical-align:top}
tr:nth-child(even) td{background:#f7f9fc} blockquote{background:#eef5fb;border-left:5px solid #2d7bb8;margin:14px 0;padding:12px 18px;color:#183b56}
figure{margin:20px 0;text-align:center} figure img{max-width:100%;border:1px solid #dbe3ea;border-radius:7px} figcaption{color:#667;font-size:13px;margin-top:7px}
a{color:#1456a0} strong{color:#102a43}
'''
body = render(md)
out = '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>全A横截面LSTM报告</title><style>' + css + '</style></head><body>\n' + body + '\n</body></html>\n'
html_path = PROJECT/'全A横截面LSTM报告_20261230.html'
html_path.write_text(out, encoding='utf-8')
print('WROTE', md_path.name, len(md), 'chars;', html_path.name, len(out), 'chars; chart bytes', (PROJECT/'backtest_curve.png').stat().st_size)
