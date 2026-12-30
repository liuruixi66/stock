# -*- coding: utf-8 -*-
"""Unified Chinese report for the full-A rebuild of Ridge/XGBoost, Transformer v1-v3 and TFRegime25a."""
import json, re, html, hashlib, math, os
from pathlib import Path
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

ROOT = Path(__file__).resolve().parents[1]
FULL_A = ROOT.parent/'full_a_rebuild_20261230'
LSTM = ROOT.parent/'full_a_lstm_20261230'
RX = ROOT/'ridge_xgb'; TR = ROOT/'transformer'; TF = ROOT/'tfregime'
V2 = ROOT/'transformer_v2'; V3 = ROOT/'transformer_v3'
OUT = Path(os.environ.get('REPORT_OUT', str(ROOT))); OUT.mkdir(parents=True, exist_ok=True)
def sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()
def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))
def pct(x, digits=2):
    return '—' if x is None or not np.isfinite(x) else f'{100*x:.{digits}f}%'
def num(x, digits=2):
    return '—' if x is None or not np.isfinite(x) else f'{x:,.{digits}f}'
def dash(x, digits=3):
    return '—' if x is None or not np.isfinite(x) else f'{x:.{digits}f}'

rx = load(RX/'summary.json')
tproto = load(TR/'protocol.json'); tpsha = sha(TR/'protocol.json')
tmetrics = load(TR/'runs'/'seed_20261230'/'metrics.json')
tbt = load(TR/'backtest'/'summary.json')
tfproto = load(TF/'protocol.json'); tfpsha = sha(TF/'protocol.json')
tfens = load(TF/'ensemble'/'ensemble_metrics.json')
tfbt = load(TF/'backtest_tfregime'/'summary.json')
lstm = load(LSTM/'backtest'/'summary.json')
sel2 = load(V2/'selection.json'); proto2 = load(V2/'protocol_final.json'); ps2 = sha(V2/'protocol_final.json')
man2 = load(V2/'report_manifest.json'); bt2 = load(V2/'backtest'/'summary.json')
sel3 = load(V3/'selection.json'); proto3 = load(V3/'protocol_final.json'); ps3 = sha(V3/'protocol_final.json')
man3 = load(V3/'report_manifest.json'); bt3 = load(V3/'backtest'/'summary.json')
assert man2.get('all_checks_passed') is True and man3.get('all_checks_passed') is True
assert bt2['protocol_sha256'] == ps2 and bt3['protocol_sha256'] == ps3
assert man2['files']['protocol_final.json']['sha256'] == ps2 and man3['files']['protocol_final.json']['sha256'] == ps3
M2 = [load(V2/'runs'/f'seed_{s}'/'metrics.json') for s in proto2['seeds']]
M3 = [load(V3/'runs'/f'seed_{s}'/'metrics.json') for s in proto3['seeds']]
assert len(M2) == 3 and len(M3) == 3
assert all(m['test_summary']['observations'] == 133 for m in M2+M3)
V2S = {s['name']: s for s in bt2['strategies']}; V3S = {s['name']: s for s in bt3['strategies']}
R2 = {r['candidate']: r for r in sel2['ranking']}; R3 = {r['candidate']: r for r in sel3['ranking']}
router = tfens['router']

# ---------- Figure 1: validation vs holdout daily cross-sectional RankIC at weekly signals ----------
v2_val_ic = float(np.mean([m['validation_summary']['rank_ic_mean'] for m in M2]))
v2_test_ic = float(np.mean([m['test_summary']['rank_ic_mean'] for m in M2]))
v3_val_ic = float(np.mean([m['validation_summary']['rank_ic_mean'] for m in M3]))
v3_test_ic = float(np.mean([m['test_summary']['rank_ic_mean'] for m in M3]))
labels = ['Ridge a=10','XGB depth3','XGB depth5','Transformer v1','Transformer v2 (3-seed mean)','Transformer v3 (3-seed mean)','TFRegime ensemble']
val_ic = [rx['models']['ridge']['validation_weekly']['ic_mean'], rx['models']['xgb_depth3']['validation_weekly']['ic_mean'], rx['models']['xgb_depth5']['validation_weekly']['ic_mean'], tmetrics['validation_summary']['rank_ic_mean'], v2_val_ic, v3_val_ic, tfens['val_summary']['rank_ic_mean']]
test_ic = [rx['models']['ridge']['test_weekly']['ic_mean'], rx['models']['xgb_depth3']['test_weekly']['ic_mean'], rx['models']['xgb_depth5']['test_weekly']['ic_mean'], tmetrics['test_summary']['rank_ic_mean'], v2_test_ic, v3_test_ic, tfens['holdout_summary']['rank_ic_mean']]
plt.rcParams.update({'font.family':'DejaVu Sans','font.size':9})
x=np.arange(len(labels)); wdt=0.36
fig, ax = plt.subplots(figsize=(11.5,4.6), dpi=160)
b1=ax.bar(x-wdt/2, [100*v for v in val_ic], wdt, color='#77a6d8', label='Validation (2021-2023)')
b2=ax.bar(x+wdt/2, [100*v for v in test_ic], wdt, color='#1456a0', label='Holdout (2024-2026-11 mature labels)')
ax.set_xticks(x); ax.set_xticklabels(labels, rotation=15, ha='right')
ax.set_ylabel('Mean daily RankIC (%)'); ax.set_title('Full-A rebuilt models - cross-sectional RankIC at weekly signals')
ax.grid(True, axis='y', alpha=0.25); ax.set_axisbelow(True); ax.set_ylim(0, max(val_ic+test_ic)*125)
for bars in (b1,b2):
    for b in bars: ax.text(b.get_x()+b.get_width()/2, b.get_height()+0.15, f'{b.get_height():.1f}', ha='center', va='bottom', fontsize=8)
for side in ('top','right'): ax.spines[side].set_visible(False)
ax.legend(frameon=False, loc='upper left'); fig.tight_layout(); fig.savefig(OUT/'holdout_rank_ic.png'); plt.close(fig)

# ---------- Figure 2: primary net NAV, stress, gross ideal benchmark ----------
TS={s['name']:s for s in tbt['strategies']}; FS={s['name']:s for s in tfbt['strategies']}
LS={s['name']:s for s in lstm['strategies']}
tp=TS['transformer_seed_20261230_primary_100k_top12']; ts=TS['transformer_stress_3x_slippage_primary']
fp=FS['tfregime_ensemble_primary_100k_top12']; fs=FS['tfregime_ensemble_stress_3x_slippage_primary']
lp=LS['lstm_ensemble_primary_100k_top12']
v2p=V2S['transformer_v2_ensemble_primary_100k_top12']; v2s=V2S['transformer_v2_ensemble_stress_3x_slippage_primary']
v3p=V3S['transformer_v3_ensemble_primary_100k_top12']; v3s=V3S['transformer_v3_ensemble_stress_3x_slippage_primary']
def load_nav(rec):
    p=Path(rec['nav_csv']); p=p if p.is_absolute() else ROOT/p
    f=pd.read_csv(p); return pd.to_datetime(f['date'].astype(str)), f['nav']/float(rec['initial_cash'])
fig, ax = plt.subplots(figsize=(11.5,5.4), dpi=160)
for rec,color,style,lab in [(tp,'#1456a0','-','Transformer v1 single-seed primary (after costs)'),(v2p,'#16a34a','-','Transformer v2 3-seed ensemble primary (after costs)'),(v3p,'#7c3aed','-','Transformer v3 3-seed ensemble primary (after costs)'),(fp,'#0f766e','-','TFRegime ensemble primary (after costs)'),(lp,'#475569','-.','Previous LSTM 3-seed ensemble primary')]:
    d,v=load_nav(rec); ax.plot(d,v,color=color,lw=2.0,ls=style,label=lab)
for rec,color,lab in [(ts,'#d17a22','Transformer v1 3x slippage stress'),(v2s,'#86efac','Transformer v2 3x slippage stress'),(v3s,'#c4b5fd','Transformer v3 3x slippage stress'),(fs,'#b91c1c','TFRegime 3x slippage stress')]:
    d,v=load_nav(rec); ax.plot(d,v,color=color,lw=1.3,ls='--',label=lab)
d,v=load_nav(tbt['benchmark_ideal_equal_weight']); ax.plot(d,v,color='#444444',lw=1.7,ls='--',label='Ideal equal-weight full-A universe (gross, zero cost)')
ax.set_title('Full-A rebuilt models - historical replay 2024-01-02 to 2026-11-04')
ax.set_ylabel('NAV per 1 CNY initially invested'); ax.grid(True,axis='y',alpha=0.25); ax.set_axisbelow(True)
for side in ('top','right'): ax.spines[side].set_visible(False)
ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1,7])); ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax.legend(loc='upper left',frameon=False,fontsize=7.5); fig.tight_layout(); fig.savefig(OUT/'holdout_nav.png'); plt.close(fig)

# ---------- Figure 3: Transformer version comparison by seed ----------
groups = [('v1 (1 seed)', [tmetrics], '#1456a0'), ('v2 (3 seeds)', M2, '#16a34a'), ('v3 (3 seeds)', M3, '#7c3aed')]
fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.3), dpi=160)
for ax, key, title, ylab in [(axes[0], 'rank_ic_mean', 'Holdout RankIC by seed', 'Mean daily RankIC (%)'), (axes[1], 'top20_excess_20d_mean', 'Holdout Top20 excess by seed', 'Top20 excess over universe (%)')]:
    for gi, (gname, ms, col) in enumerate(groups):
        vals = [100*m['test_summary'][key] for m in ms]
        offs = np.linspace(-0.22, 0.22, len(vals)) if len(vals) > 1 else np.array([0.0])
        ax.bar(gi + offs, vals, 0.2 if len(vals) > 1 else 0.36, color=col, alpha=0.88)
        mean_v = float(np.mean(vals))
        ax.plot([gi-0.28, gi+0.28], [mean_v, mean_v], color='#111111', lw=1.3, ls='--')
        pad = 0.35 if key == 'rank_ic_mean' else 0.08
        ax.text(gi, max(max(vals), mean_v) + pad, f'mean {mean_v:.2f}', ha='center', va='bottom', fontsize=7.5)
    ax.set_xticks(range(len(groups))); ax.set_xticklabels([g[0] for g in groups])
    ax.set_title(title); ax.set_ylabel(ylab); ax.grid(True, axis='y', alpha=0.25); ax.set_axisbelow(True)
    for side in ('top','right'): ax.spines[side].set_visible(False)
    ax.set_ylim(0, ax.get_ylim()[1]*1.14)
fig.suptitle('Transformer versions - holdout ranking at weekly signals (dashed line = group mean)', fontsize=10)
fig.tight_layout(); fig.savefig(OUT/'transformer_versions_ic.png'); plt.close(fig)

# ---------- Figure 4: Transformer versions primary net NAV, stress, gross ideal benchmark ----------
fig, ax = plt.subplots(figsize=(11, 5), dpi=160)
for rec,color,style,lab in [(tp,'#1456a0','-','v1 single-seed primary (after costs)'),(v2p,'#16a34a','-','v2 3-seed ensemble primary (after costs)'),(v3p,'#7c3aed','-','v3 3-seed ensemble primary (after costs)'),(lp,'#475569','-.','Previous LSTM 3-seed ensemble primary')]:
    d,v=load_nav(rec); ax.plot(d,v,color=color,lw=2.0,ls=style,label=lab)
for rec,color,lab in [(ts,'#d17a22','v1 3x slippage stress'),(v2s,'#86efac','v2 3x slippage stress'),(v3s,'#c4b5fd','v3 3x slippage stress')]:
    d,v=load_nav(rec); ax.plot(d,v,color=color,lw=1.3,ls='--',label=lab)
d,v=load_nav(tbt['benchmark_ideal_equal_weight']); ax.plot(d,v,color='#444444',lw=1.7,ls='--',label='Ideal equal-weight full-A universe (gross, zero cost)')
ax.set_title('Transformer v1-v3 - historical replay 2024-01-02 to 2026-11-04')
ax.set_ylabel('NAV per 1 CNY initially invested'); ax.grid(True,axis='y',alpha=0.25); ax.set_axisbelow(True)
for side in ('top','right'): ax.spines[side].set_visible(False)
ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1,7])); ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax.legend(loc='upper left',frameon=False,fontsize=7.5); fig.tight_layout(); fig.savefig(OUT/'transformer_versions_nav.png'); plt.close(fig)
print('CHARTS_DONE')

L=[]
def add(*xs):
    for x in xs: L.append(x)
def table(headers, rows):
    L.append('| ' + ' | '.join(headers) + ' |'); L.append('|' + '|'.join(['---']*len(headers)) + '|')
    for row in rows: L.append('| ' + ' | '.join(str(v) for v in row) + ' |')
    L.append('')

bm=tbt['benchmark_ideal_equal_weight']['metrics']['metrics']; tbm=tfbt['benchmark_ideal_equal_weight']['metrics']['metrics']
assert abs(bm['total_return']-tbm['total_return'])<1e-12
add('# 全A股重建：Ridge/XGBoost、Transformer（v1–v3）与 TFRegime25a', '',
    '**日期：** 2026-12-30　　**研究根目录：** §' + str(ROOT) + '§', '',
    '> 结论先行：本报告覆盖 Ridge/XGBoost、Transformer（v1基座、v2泛化改进、v3防过拟合）与 TFRegime25a。Transformer 的版本迭代说明：验证集选参与正则化把留出 RankIC 从 v1 的 ' + pct(tmetrics['test_summary']['rank_ic_mean']) + ' 提高到 v2 的三种子均值 ' + pct(v2_test_ic) + '、v3 的三种子均值 ' + pct(v3_test_ic) + '，但留出 Top20 头部超额（v1 ' + pct(tmetrics['test_summary']['top20_excess_20d_mean']) + ' → v2 均值 ' + pct(float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M2]))) + ' → v3 均值 ' + pct(float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M3]))) + '）与扣费主档回测（v1 ' + pct(tp['metrics']['total_return']) + ' → v2 集成 ' + pct(v2p['metrics']['total_return']) + ' → v3 集成 ' + pct(v3p['metrics']['total_return']) + '）没有同步改善；v1 的单种子高收益不能当作稳健预期，也不能只挑单指标宣称某一版全面更优。所有模型均为离线研究产物，未接入模拟盘或实盘；模型层排序信号与交易层净收益必须分开读。', '')

add('## 1. 执行摘要', '',
    '- **Ridge / XGBoost：** 以全A已预计算的 50 个因子分数为输入、至少 40 个有限因子为门槛，按成熟标签隔离，用 2010–2020 训练、2021–2023 验证，2024–2026-11-04 留出。Ridge(α=10)、XGB depth3、XGB depth5 的留出周度 RankIC 分别为 ' + pct(test_ic[0]) + '、' + pct(test_ic[1]) + '、' + pct(test_ic[2]) + '。三者只做横截面评估，未做交易账本回测，不能直接与其他模型的扣费组合收益并列排名。',
    '- **Transformer v1（基座）：** 复用旧 QuantFactorTransformer 的网络定义，但从随机初始化开始在全A重新训练；输入为 60 个交易日 × 50 个全A因子分数，输出未来 20 日累计收益。验证 RankIC ' + pct(val_ic[3]) + '，留出 ' + pct(test_ic[3]) + '；最佳 epoch=' + str(tmetrics['best_epoch']) + '，实际运行 ' + str(tmetrics['epochs_run']) + ' 个 epoch，不是旧冻结 Step2000 权重。单随机种子 20261230。',
    '- **Transformer v2（泛化改进）：** 仅用2021–2023验证集在5个新候选（另含冻结v1基线）中按验证RankIC选中小容量强正则配置 compact_reg（d_model=256、4头、4层、FFN 1024、dropout 0.25、lr=5e-5、weight_decay=0.05，3,974,676参数）；3个新种子留出RankIC为 ' + ' / '.join(pct(m['test_summary']['rank_ic_mean']) for m in M2) + '（均值 ' + pct(v2_test_ic) + '），但留出Top20相对池均值超额均值仅 ' + pct(float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M2]))) + '（v1为 ' + pct(tmetrics['test_summary']['top20_excess_20d_mean']) + '）。三种子逐日横截面z-score等权集成主档扣费总收益 ' + pct(v2p['metrics']['total_return']) + '、Sharpe ' + dash(v2p['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(v2p['metrics']['max_drawdown']) + '，3×滑点 ' + pct(v2s['metrics']['total_return']) + '。',
    '- **Transformer v3（防过拟合）：** 7个新候选加冻结的v2 compact_reg基线，按预注册验证联合分数（验证RankIC + 验证Top20超额）选中 droppath20（DropPath=0.20，小容量3,974,676参数），联合分数 ' + pct(R3[sel3['selected_name']]['val_joint_score']) + ' 略高于v2基线 ' + pct(R3['baseline_reference']['val_joint_score']) + '；3个新种子留出RankIC均值 ' + pct(v3_test_ic) + '、留出Top20超额均值 ' + pct(float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M3]))) + '（低于v2的 ' + pct(float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M2]))) + '）；集成主档总收益 ' + pct(v3p['metrics']['total_return']) + '、Sharpe ' + dash(v3p['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(v3p['metrics']['max_drawdown']) + '，3×滑点 ' + pct(v3s['metrics']['total_return']) + '，10k/Top5敏感性为 ' + pct(V3S['transformer_v3_ensemble_sensitivity_10k_top5']['metrics']['total_return']) + '。配置共同点与v2相同，差异为DropPath=0.20；EMA、输入噪声、标签收缩等其余开关均关闭。',
    '- **TFRegime25a：** 由于本地没有原训练源码、辅助头标签与路由标签规则，本次是**可复现的新全A配方**：14 通道 × 120 日输入、从零训练 8 个独立成员、8 个资金票档条件头；另用训练期成员预测与真实未来收益拟合新的市场权重路由。留出集成 RankIC ' + pct(test_ic[6]) + '。它不是旧 3447 池冻结权重或旧 router_fixed90 的直接迁移，也不是原配方的精确复现。',
    '- **交易复测（10万元、Top-12、单股上限20%、5日再平衡）：** Transformer v1 单种子主策略总收益 **' + pct(tp['metrics']['total_return']) + '**、Sharpe ' + dash(tp['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(tp['metrics']['max_drawdown']) + '；v2 三种子集成 **' + pct(v2p['metrics']['total_return']) + '**、Sharpe ' + dash(v2p['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(v2p['metrics']['max_drawdown']) + '；v3 三种子集成 **' + pct(v3p['metrics']['total_return']) + '**、Sharpe ' + dash(v3p['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(v3p['metrics']['max_drawdown']) + '；TFRegime 新集成主策略总收益 **' + pct(fp['metrics']['total_return']) + '**、Sharpe ' + dash(fp['metrics']['sharpe_zero_rf']) + '、最大回撤 ' + pct(fp['metrics']['max_drawdown']) + '。同期理想零成本全A等权基准总收益 ' + pct(bm['total_return']) + '、Sharpe ' + dash(bm['sharpe_zero_rf']) + '、最大回撤 ' + pct(bm['max_drawdown']) + '。v2/v3 的3×滑点主档总收益分别为 ' + pct(v2s['metrics']['total_return']) + '、' + pct(v3s['metrics']['total_return']) + '；v3 的1万元/Top-5敏感性转为负收益 ' + pct(V3S['transformer_v3_ensemble_sensitivity_10k_top5']['metrics']['total_return']) + '。不能把任一模型的 IC 或个别敏感性档位包装成稳健净超额。',
    '- **完整性与边界：** 所有回测策略都传入同一带约束引擎并由独立 §validate_ledger§ 重算账本；预测和 checkpoint 的文件 SHA-256、协议 SHA 都纳入一致性检查；v2、v3 子报告清单分别 ' + str(len(man2.get('checks', {}))) + ' 项、' + str(len(man3.get('checks', {}))) + ' 项全部通过。旧冻结模型、旧 154 股因子组合结果及先前交付的 LSTM 结果均未覆写。', '')

add('## 2. 旧模型与新全A资产的范围', '')
table(['模型/实验','以前的口径与本机状态','本次处理','结果与可比性'],[
    ['50因子横截面打分 / 因子组合 r3–r5','固定154只、完整历史行情筛出的股票池','已在 §full_a_rebuild_20261230§ 完成 5,060×5,880 全A重建并保留旧对照；本次直接复用其50因子评分','有可比的同日留出IC；旧因子组合平均收益不能作为新模型预期。'],
    ['旧逐股 LSTM','约30只沪市非ETF随机样本，逐股独立滚动训练','此前已另建共享权重横截面LSTM并交付；本次保留该新模型作参考','旧逐股权重不可用于全A；新共享模型亦不是本报告重训对象。'],
    ['Ridge / XGBoost','旧审计指向4900池的固定50因子模型；本机未找到原训练脚本和旧权重','在全A 50因子分数上从新拟合 Ridge、XGB depth3、XGB depth5','仅做排序指标，不做扣费组合结论；旧结果文件未改。'],
    ['Transformer Step2000','旧冻结模型在全A之前训练，旧权重只覆盖原标准化口径和旧池；上次接入状态为未晋级','全A 60日×50因子缓存、从头训练：v1单种子基座；v2验证集选compact_reg后3新种子；v3验证集选droppath20后3新种子；各版本独立排序与回测','架构同源但权重全新；v1/v2/v3为不同配置与随机种子的独立实验，旧 weights.pt / predict.py 路径保持原样，不覆盖。'],
    ['TFRegime25a','旧8成员权重、3447只固定universe、旧市场路由；本地无训练源码与辅助损失/路由标签规则','全A新协议、8成员从头训练、新市场路由与8票档集成','属同架构族的新配方，不能宣称复现旧训练；旧冻结权重、router.json和模拟盘文件未改。']])

add('## 3. 共用数据、资格池与防泄漏口径', '',
    '- **全A宽面板：** 5,060 个交易日 × 5,880 只证券，覆盖 2006-01-04 至 2026-11-04；日线OHLC、复权因子、成交额、PB、涨跌停价、停牌等已从本地数据库一次性导出。模型在每日合格池上选股，并非每天真实买入全部5,880只。',
    '- **上游50因子：** 每个因子分数为 5,060×5,880 的 float32 矩阵，沿用已重建的方向处理、行业内稳健z、全截面稳健z与缺失规则；下游模型不再二次标准化或插值。Ridge/XGBoost和Transformer共用这50维特征。',
    '- **标签：** §forward20[t] = adj_open[t+21]/adj_open[t+1] - 1§，即下一交易日开盘至约20个交易日后开盘的复权收益。周度信号间隔5个交易日，但20日标签重叠；IC仅作诊断，不作独立显著性检验。',
    '- **时间切分：** 训练2010-01-04至2020-12-31（531个周度信号），验证2021-01-04至2023-12-29（142个周度信号），历史留出从2024-01-02开始，指标截至2026-11-04且标签须成熟。早停/选模只看验证，留出段不回流训练或调参。回测额外包含首笔2023-12-29收盘信号用于2024-01-02开盘执行，共138个预测信号，最后一个是2026-11-03信号用于2026-11-04开盘。按协议 TFRegime 的成熟留出指标从该跨年信号起算；Ridge/XGBoost 与 Transformer 的成熟留出指标从2024-01-02起算，因此 TFRegime 有134个成熟周度信号，其余模型为133个。',
    '- **共同限制：** ST历史名称抓取不完整，池子主要用约5%涨跌停价代理主板风险警示，20%/30%板块及2006–2007价限缺失期不可完整识别；行业来自静态 §cn_info.sector§ 快照，仅用于上游因子中性化；全A统一按100股整手近似，未分板块建模科创/北交所申报规则。',
    '- **Transformer 迭代口径：** v2/v3 复用与v1相同的全A宽面板、50因子缓存、标签、时间切分、样本资格与回测引擎，训练2010–2020、验证2021–2023、留出2024–2026边界不变。v2在5个新配置与v1冻结基线中按验证RankIC选优（compact_reg），v3在7个新配置与冻结的v2 compact_reg基线中按验证联合分数 §validation_summary.rank_ic_mean + validation_summary.top20_excess_20d_mean§ 选优（droppath20）；验证集同时用于早停和学习率调度，因此验证分数含挑选乐观性。v2/v3各用3个此前未用于训练的新随机种子，留出期只做最终评估，不参与选参或选轮。', '')

add('## 4. Ridge / XGBoost：全A横截面训练与留出评估', '',
    '- **输入与样本：** 50个全A因子分数，单行至少40个有限值；训练覆盖2010–2020的2653个日截面，共 ' + f"{rx['common']['train_rows']:,}" + ' 行；验证706个日截面、' + f"{rx['common']['validation_rows']:,}" + ' 行。周度指标训练531个信号、验证142个、留出133个；另算留出665个日度截面作为诊断。',
    '- **标签与损失：** 在每个日截面的合格且标签有限股票中，将forward20转为平均秩百分位，中心化后作为回归目标；Ridge用闭式岭回归，XGBoost以平方误差为损失。预测分数只做同日横截面排序。',
    '- **选择：** Ridge在验证集比较α ∈ {1,10,100,1000}，选α=10；XGBoost depth3/depth5使用 hist + CUDA、eta=0.05、subsample=0.7、colsample_bytree=0.8、min_child_weight=100、reg_lambda=1、max_bin=128，按验证早停得到最佳迭代297和166。',
    '- **范围：** 这里没有把Ridge/XGB的预测再送入交易引擎，因此下面只有排序/分组收益诊断，不含佣金、滑点、印花税、整手或净值曲线。', '')
rows=[]
for key,label in [('ridge','Ridge α=10'),('xgb_depth3','XGBoost depth3'),('xgb_depth5','XGBoost depth5')]:
    m0=rx['models'][key]; v=m0['validation_weekly']; w=m0['test_weekly']; d=m0['test_daily']
    rows.append([label, f"{v['ic_mean']*100:.2f}%", f"{w['ic_mean']*100:.2f}%", f"{100*w['ic_positive_rate']:.1f}%", pct(w['top20_mean_20d']), pct(w['universe_mean_20d']), pct(w['top20_excess_20d'],3), f"{d['ic_mean']*100:.2f}%"])
table(['模型','验证周度RankIC','留出周度RankIC','留出IC>0比例','Top20平均20日收益','合格池平均20日收益','Top20相对池均值','留出日度RankIC'],rows)
add('注：Top20和合格池平均是未来20日收益的截面诊断，不是可交易账户收益，未扣成本，也不代表20日持有期互不重叠。Ridge各α的验证IC几乎相同，差异不足以支持复杂模型必然更优的结论；本表保留预注册三种配置，不据留出结果事后挑选。', '')

add('## 5. Transformer v1–v3：架构、训练与独立回测', '')
add('### 5.1 Transformer v1 基座（单种子）：架构、训练与独立回测', '',
    '- **结构：** §QuantFactorTransformer§（模型定义来自旧包 §backend\\Ashare_Transformer_Step2000\\model.py§）：50→512投影、6层TransformerEncoder（8头、FFN 2048、dropout 0.1、GELU、pre-norm、正弦位置编码），输出头512→2048→1024→20。总参数 ' + f"{tmetrics['total_parameters']:,}" + '，可训练参数 ' + f"{tmetrics['trainable_parameters']:,}" + '；输入为[B,60,50]，最后取第60日的20维输出列20作为未来20日预测。没有股票身份嵌入参与前向；旧模型为兼容保留的未使用参数不承载本次训练信息。',
    '- **输入有效性：** 每个样本必须在过去60个交易日的每一天都位于全A合格池且至少40个有限因子值；通过掩码后才把缺失值填0，保留NaN的缓存只用于构造有效掩码。未重新标准化全A因子分数。',
    '- **目标与训练：** MSE拟合20个累计原始简单收益目标 §adj_open[t+1+k]/adj_open[t+1]-1, k=1..20§；单种子20261230，AdamW（lr=1e-4，wd=0.01）、batch 256、最多30 epoch、bfloat16自动混合精度、梯度裁剪1.0、ReduceLROnPlateau（mode=max，factor=0.5，patience=2，min_lr=1e-5），仅在验证集周度平均日RankIC至少提升0.0005才重置早停计数，patience=6，并回滚到验证最佳checkpoint。',
    '- **样本：** 训练周度样本603,341，验证460,096，留出成熟指标597,215；预测导出138个交易信号（含首笔跨年执行信号）。最佳epoch ' + str(tmetrics['best_epoch']) + '，实际运行 ' + str(tmetrics['epochs_run']) + ' 个epoch。', '')
vs=tmetrics['validation_summary']; ts0=tmetrics['test_summary']
table(['阶段','信号数','RankIC均值','IC>0比例','Top20平均20日收益','合格池平均20日收益','Top20相对池均值'], [
    ['验证（选模）', vs.get('observations'), pct(vs['rank_ic_mean']), pct(vs['positive_ic_rate'],1), pct(vs['top20_mean_20d_mean']), pct(vs['universe_mean_20d_mean']), pct(vs['top20_excess_20d_mean'],3)],
    ['历史留出（成熟标签）', ts0.get('observations'), pct(ts0['rank_ic_mean']), pct(ts0['positive_ic_rate'],1), pct(ts0['top20_mean_20d_mean']), pct(ts0['universe_mean_20d_mean']), pct(ts0['top20_excess_20d_mean'],3)]])
add('**独立回测：** 复用全A引擎的5日再平衡、T-1信号/T开盘成交、佣金0.015%（最低5元）、卖出印花税0.1%、基础滑点0.1%、参与率1%、100股整手、单股上限20%；主档10万元/Top-12，并做3倍滑点压力、1万元/Top-5和20万元/Top-20敏感性。', '')
rows=[]
for name in ['transformer_seed_20261230_primary_100k_top12','transformer_stress_3x_slippage_primary','transformer_sensitivity_10k_top5','transformer_sensitivity_200k_top20']:
    s=TS[name]; m=s['metrics']; rows.append([name,num(s['initial_cash'],0),s['top_n'],pct(s['slippage'],1),pct(m['total_return']),pct(m['annual_return']),pct(m['annual_volatility']),dash(m['sharpe_zero_rf']),pct(m['max_drawdown']),num(m['final_nav']),'通过' if s['ledger_validation'].get('passed') else '未通过'])
rows.append(['理想等权全A基准（零成本）','—','—','0.0%',pct(bm['total_return']),pct(bm['annual_return']),pct(bm['annual_volatility']),dash(bm['sharpe_zero_rf']),pct(bm['max_drawdown']),'—','非真实账户'])
table(['策略','初始资金','TopN','滑点','区间总收益','年化','年化波动','Sharpe(rf=0)','最大回撤','期末资产','独立账本'],rows)
add('Transformer主策略成交 ' + num(tp['costs']['orders'],0) + ' 笔，佣金 ' + num(tp['costs']['commission']) + ' 元、印花税 ' + num(tp['costs']['sell_tax']) + ' 元、显式滑点成本 ' + num(tp['costs']['slippage_cost']) + ' 元；平均持仓 ' + f"{tp['holdings']['holdings_mean']:.2f}" + ' 只、平均股票仓位 ' + pct(tp['holdings']['exposure_mean'],1) + '。3倍滑点下总收益降至 ' + pct(ts['metrics']['total_return']) + '；这些是项目费用模型，不是实盘逐笔成交反推。', '')

v2_ex = float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M2]))
v3_ex = float(np.mean([m['test_summary']['top20_excess_20d_mean'] for m in M3]))
v2_val = float(np.mean([m['validation_summary']['rank_ic_mean'] for m in M2]))
v3_val = float(np.mean([m['validation_summary']['rank_ic_mean'] for m in M3]))
v2_top = float(np.mean([m['test_summary']['top20_mean_20d_mean'] for m in M2]))
v2_univ = float(np.mean([m['test_summary']['universe_mean_20d_mean'] for m in M2]))
v3_top = float(np.mean([m['test_summary']['top20_mean_20d_mean'] for m in M3]))
v3_univ = float(np.mean([m['test_summary']['universe_mean_20d_mean'] for m in M3]))
def pp(a,b):
    return f'{100*(a-b):+.2f} 个百分点'

add('### 5.2 Transformer v2：泛化改进（验证集选参 + 3个新种子）', '',
    '- **候选与选择：** 仅用2021–2023验证集比较5个新配置与冻结的v1基线，按验证周度平均日RankIC选优（平局看最佳轮验证MSE）；留出2024–2026不参与任何选择。选中 §compact_reg§：d_model=256、4头、4层、FFN 1024、dropout 0.25、lr=5e-5、weight_decay=0.05，参数量 ' + f"{R2[sel2['selected_name']]['total_parameters']:,}" + '（v1为 ' + f"{tmetrics['total_parameters']:,}" + '）。训练目标（20个原始累计收益MSE）、输入样例、AdamW、早停与最佳checkpoint回滚规则同v1，仅架构规模与正则化改变。', '')
rows=[]
for r in sel2['ranking']:
    name=r['candidate']; c=r['config']
    rows.append([name, f"{c['d_model']}/{c['nhead']}/{c['num_encoder_layers']}/{c['dim_feedforward']}", f"{r['total_parameters']:,}", pct(r['val_rank_ic']), pct(r['val_top20_excess_20d'],3), f"{r['best_epoch']}/{r['epochs_run']}", '选中' if name==sel2['selected_name'] else ('v1冻结基线' if name=='baseline_reference' else '')])
table(['候选','d_model/头/层/FFN','参数量','验证RankIC','验证Top20超额','最佳轮/运行轮','结果'],rows)
rows=[]
for s,m in zip(proto2['seeds'], M2):
    v=m['validation_summary']; w=m['test_summary']
    rows.append([s, f"{m['best_epoch']}/{m['epochs_run']}", pct(v['rank_ic_mean']), pct(w['rank_ic_mean']), pct(w['top20_mean_20d_mean']), pct(w['universe_mean_20d_mean']), pct(w['top20_excess_20d_mean'],3)])
rows.append(['三run均值','—',pct(v2_val),pct(v2_test_ic),pct(v2_top),pct(v2_univ),pct(v2_ex,3)])
table(['种子','最佳轮/运行轮','验证RankIC','留出RankIC（133信号）','留出Top20平均20日收益','合格池均值','Top20相对池均值'],rows)
add('**v2 独立回测（7个策略）：** 沿用同一全A引擎、同一费用/滑点/整手/持仓上限与同一回测窗口；集成口径为每日横截面z-score（总体标准差，仅用有限预测）后三种子等权平均，仅当三个种子均为缺失时保留缺失。验证集用于选参与早停；留出期只做最终评估。', '')
rows=[]
for name in ['transformer_v2_seed_20261231_primary_100k_top12','transformer_v2_seed_20270101_primary_100k_top12','transformer_v2_seed_20270102_primary_100k_top12','transformer_v2_ensemble_primary_100k_top12','transformer_v2_ensemble_stress_3x_slippage_primary','transformer_v2_ensemble_sensitivity_10k_top5','transformer_v2_ensemble_sensitivity_200k_top20']:
    s=V2S[name]; m=s['metrics']
    rows.append([name.replace('transformer_v2_',''), num(s['initial_cash'],0), s['top_n'], pct(s['slippage'],1), pct(m['total_return']), pct(m['annual_return']), dash(m['sharpe_zero_rf']), pct(m['max_drawdown']), num(m['final_nav']), '通过' if s['ledger_validation'].get('passed') else '未通过'])
rows.append(['理想等权全A基准（零成本，同v1）','—','—','0.0%',pct(bm['total_return']),pct(bm['annual_return']),dash(bm['sharpe_zero_rf']),pct(bm['max_drawdown']),'—','非真实账户'])
table(['策略（省略 transformer_v2_ 前缀）','初始资金','TopN','滑点','区间总收益','年化','Sharpe(rf=0)','最大回撤','期末资产','独立账本'],rows)
add('v2 集成主档成交 ' + num(v2p['costs']['orders'],0) + ' 笔，佣金 ' + num(v2p['costs']['commission']) + ' 元、印花税 ' + num(v2p['costs']['sell_tax']) + ' 元、显式滑点成本 ' + num(v2p['costs']['slippage_cost']) + ' 元；平均持仓 ' + f"{v2p['holdings']['holdings_mean']:.2f}" + ' 只、平均股票仓位 ' + pct(v2p['holdings']['exposure_mean'],1) + '。', '')
add('**v2 与 v1：** 留出RankIC均值由 ' + pct(tmetrics['test_summary']['rank_ic_mean']) + ' 升至 ' + pct(v2_test_ic) + '（' + pp(v2_test_ic, tmetrics['test_summary']['rank_ic_mean']) + '），但留出Top20相对池均值超额由 ' + pct(tmetrics['test_summary']['top20_excess_20d_mean']) + ' 降至 ' + pct(v2_ex) + '（' + pp(v2_ex, tmetrics['test_summary']['top20_excess_20d_mean']) + '）；集成主档总收益由 ' + pct(tp['metrics']['total_return']) + ' 降至 ' + pct(v2p['metrics']['total_return']) + '（' + pp(v2p['metrics']['total_return'], tp['metrics']['total_return']) + '），Sharpe 由 ' + dash(tp['metrics']['sharpe_zero_rf']) + ' 降至 ' + dash(v2p['metrics']['sharpe_zero_rf']) + '，最大回撤由 ' + pct(tp['metrics']['max_drawdown']) + ' 变为 ' + pct(v2p['metrics']['max_drawdown']) + '（' + pp(v2p['metrics']['max_drawdown'], tp['metrics']['max_drawdown']) + '，负值更大表示回撤更深）。相对理想基准 ' + pct(bm['total_return']) + '，v2集成主档少 ' + f"{100*(bm['total_return']-v2p['metrics']['total_return']):.2f} 个百分点" + '。v2三个种子主档收益分别为 ' + ' / '.join(pct(V2S[f"transformer_v2_seed_{s}_primary_100k_top12"]['metrics']['total_return']) for s in proto2['seeds']) + '，离散明显，集成稀释了最高收益种子，不能事后只保留20261231种子。', '')

add('### 5.3 Transformer v3：防过拟合（验证联合分数选参 + 3个新种子）', '',
    '- **候选与选择：** 在v2选中的compact_reg基础上（同容量3,974,676参数）预注册7个正则化候选（DropPath、EMA、标签平滑、输入噪声、强正则、表征Dropout及组合），并加入冻结的v2配置作基线；按验证联合分数 §validation_summary.rank_ic_mean + validation_summary.top20_excess_20d_mean§ 选优（平局看最佳轮验证MSE）。选中 §droppath20§（DropPath最大值0.20，dropout 0.25、wd 0.05、lr 5e-5；EMA、输入噪声、标签收缩等其余开关均关闭）。联合分数：droppath20 ' + pct(R3[sel3['selected_name']]['val_joint_score']) + '，v2基线 ' + pct(R3['baseline_reference']['val_joint_score']) + '；该指标同时含头部收益信息，更贴近组合目标，也更容易受验证集噪声影响。', '')
rows=[]
for r in sel3['ranking']:
    name=r['candidate']; c=r['config']
    rows.append([name, f"{c['d_model']}/{c['nhead']}/{c['num_encoder_layers']}/{c['dim_feedforward']}", f"{r['total_parameters']:,}", pct(r['val_rank_ic']), pct(r['val_top20_excess_20d'],3), pct(r['val_joint_score']), f"{r['best_epoch']}/{r['epochs_run']}", '选中' if name==sel3['selected_name'] else ('v2冻结基线' if name=='baseline_reference' else '')])
table(['候选','d_model/头/层/FFN','参数量','验证RankIC','验证Top20超额','验证联合分数','最佳轮/运行轮','结果'],rows)
rows=[]
for s,m in zip(proto3['seeds'], M3):
    v=m['validation_summary']; w=m['test_summary']
    rows.append([s, f"{m['best_epoch']}/{m['epochs_run']}", pct(v['rank_ic_mean']), pct(w['rank_ic_mean']), pct(w['top20_mean_20d_mean']), pct(w['universe_mean_20d_mean']), pct(w['top20_excess_20d_mean'],3)])
rows.append(['三run均值','—',pct(v3_val),pct(v3_test_ic),pct(v3_top),pct(v3_univ),pct(v3_ex,3)])
table(['种子','最佳轮/运行轮','验证RankIC','留出RankIC（133信号）','留出Top20平均20日收益','合格池均值','Top20相对池均值'],rows)
add('**v3 独立回测（7个策略）：** 沿用同一全A引擎、同一费用/滑点/整手/持仓上限与同一回测窗口；集成口径同v2（每日横截面z-score后三种子等权平均）。', '')
rows=[]
for name in ['transformer_v3_seed_20270103_primary_100k_top12','transformer_v3_seed_20270104_primary_100k_top12','transformer_v3_seed_20270105_primary_100k_top12','transformer_v3_ensemble_primary_100k_top12','transformer_v3_ensemble_stress_3x_slippage_primary','transformer_v3_ensemble_sensitivity_10k_top5','transformer_v3_ensemble_sensitivity_200k_top20']:
    s=V3S[name]; m=s['metrics']
    rows.append([name.replace('transformer_v3_',''), num(s['initial_cash'],0), s['top_n'], pct(s['slippage'],1), pct(m['total_return']), pct(m['annual_return']), dash(m['sharpe_zero_rf']), pct(m['max_drawdown']), num(m['final_nav']), '通过' if s['ledger_validation'].get('passed') else '未通过'])
rows.append(['理想等权全A基准（零成本，同v1）','—','—','0.0%',pct(bm['total_return']),pct(bm['annual_return']),dash(bm['sharpe_zero_rf']),pct(bm['max_drawdown']),'—','非真实账户'])
table(['策略（省略 transformer_v3_ 前缀）','初始资金','TopN','滑点','区间总收益','年化','Sharpe(rf=0)','最大回撤','期末资产','独立账本'],rows)
add('v3 集成主档成交 ' + num(v3p['costs']['orders'],0) + ' 笔，佣金 ' + num(v3p['costs']['commission']) + ' 元、印花税 ' + num(v3p['costs']['sell_tax']) + ' 元、显式滑点成本 ' + num(v3p['costs']['slippage_cost']) + ' 元；平均持仓 ' + f"{v3p['holdings']['holdings_mean']:.2f}" + ' 只、平均股票仓位 ' + pct(v3p['holdings']['exposure_mean'],1) + '。', '')
add('**v3 与 v2：** 留出RankIC均值由 ' + pct(v2_test_ic) + ' 变为 ' + pct(v3_test_ic) + '（' + pp(v3_test_ic, v2_test_ic) + '），留出Top20相对池均值超额由 ' + pct(v2_ex) + ' 变为 ' + pct(v3_ex) + '（' + pp(v3_ex, v2_ex) + '）；集成主档总收益由 ' + pct(v2p['metrics']['total_return']) + ' 降至 ' + pct(v3p['metrics']['total_return']) + '（' + pp(v3p['metrics']['total_return'], v2p['metrics']['total_return']) + '），Sharpe 由 ' + dash(v2p['metrics']['sharpe_zero_rf']) + ' 变为 ' + dash(v3p['metrics']['sharpe_zero_rf']) + '，最大回撤由 ' + pct(v2p['metrics']['max_drawdown']) + ' 变为 ' + pct(v3p['metrics']['max_drawdown']) + '（' + pp(v3p['metrics']['max_drawdown'], v2p['metrics']['max_drawdown']) + '）；3倍滑点主档由 ' + pct(v2s['metrics']['total_return']) + ' 变为 ' + pct(v3s['metrics']['total_return']) + '；1万元/Top-5敏感性由 ' + pct(V2S['transformer_v2_ensemble_sensitivity_10k_top5']['metrics']['total_return']) + ' 变为 ' + pct(V3S['transformer_v3_ensemble_sensitivity_10k_top5']['metrics']['total_return']) + '。v3的正则化提高了验证联合分数与留出RankIC，但留出头部超额、主档与多数敏感性档位没有同步改善，不能据此宣称v3优于v2。', '')

add('### 5.4 Transformer 版本对照：v1 → v2 → v3', '')
rows=[
 ['v1 基座（单种子20261230）', 'd_model=512、6层、8头、FFN 2048、dropout 0.1', f"{tmetrics['total_parameters']:,}", pct(tmetrics['validation_summary']['rank_ic_mean']), pct(tmetrics['test_summary']['rank_ic_mean']), pct(tmetrics['test_summary']['top20_excess_20d_mean'],3), pct(tp['metrics']['total_return']), dash(tp['metrics']['sharpe_zero_rf']), pct(tp['metrics']['max_drawdown']), pct(ts['metrics']['total_return']), pct(TS['transformer_sensitivity_10k_top5']['metrics']['total_return']), pct(TS['transformer_sensitivity_200k_top20']['metrics']['total_return'])],
 ['v2 泛化改进（3种子）', 'compact_reg；种子 20261231/20270101/20270102', f"{R2[sel2['selected_name']]['total_parameters']:,}", pct(v2_val), pct(v2_test_ic), pct(v2_ex,3), pct(v2p['metrics']['total_return']), dash(v2p['metrics']['sharpe_zero_rf']), pct(v2p['metrics']['max_drawdown']), pct(v2s['metrics']['total_return']), pct(V2S['transformer_v2_ensemble_sensitivity_10k_top5']['metrics']['total_return']), pct(V2S['transformer_v2_ensemble_sensitivity_200k_top20']['metrics']['total_return'])],
 ['v3 防过拟合（3种子）', 'droppath20；种子 20270103/20270104/20270105', f"{R3[sel3['selected_name']]['total_parameters']:,}", pct(v3_val), pct(v3_test_ic), pct(v3_ex,3), pct(v3p['metrics']['total_return']), dash(v3p['metrics']['sharpe_zero_rf']), pct(v3p['metrics']['max_drawdown']), pct(v3s['metrics']['total_return']), pct(V3S['transformer_v3_ensemble_sensitivity_10k_top5']['metrics']['total_return']), pct(V3S['transformer_v3_ensemble_sensitivity_200k_top20']['metrics']['total_return'])] ]
table(['版本','配置与种子','参数量','验证RankIC','留出RankIC','留出Top20超额','主档总收益','Sharpe','最大回撤','3×滑点总收益','10k/Top5总收益','200k/Top20总收益'],rows)
add('说明：v1的验证/留出/回测列是单种子结果；v2、v3的验证RankIC、留出RankIC和留出Top20超额为三个种子的均值，回测列是三种子集成策略（集成用三张独立回测之外的z-score合成预测，不是三条净值曲线的算术平均）。', '',
    '- **v2 相对 v1：** 留出RankIC ' + pp(v2_test_ic, tmetrics['test_summary']['rank_ic_mean']) + '、验证RankIC ' + pp(v2_val, tmetrics['validation_summary']['rank_ic_mean']) + '，但留出Top20超额 ' + pp(v2_ex, tmetrics['test_summary']['top20_excess_20d_mean']) + '、主档总收益 ' + pp(v2p['metrics']['total_return'], tp['metrics']['total_return']) + '、Sharpe ' + f"{v2p['metrics']['sharpe_zero_rf']-tp['metrics']['sharpe_zero_rf']:+.3f}" + '、最大回撤 ' + pp(v2p['metrics']['max_drawdown'], tp['metrics']['max_drawdown']) + '（更深）。',
    '- **v3 相对 v2：** 留出RankIC ' + pp(v3_test_ic, v2_test_ic) + '、验证联合分数 ' + pp(R3[sel3['selected_name']]['val_joint_score'], R3['baseline_reference']['val_joint_score']) + '，但留出Top20超额 ' + pp(v3_ex, v2_ex) + '、主档总收益 ' + pp(v3p['metrics']['total_return'], v2p['metrics']['total_return']) + '、Sharpe ' + f"{v3p['metrics']['sharpe_zero_rf']-v2p['metrics']['sharpe_zero_rf']:+.3f}" + '、最大回撤 ' + pp(v3p['metrics']['max_drawdown'], v2p['metrics']['max_drawdown']) + '（更浅），3×滑点总收益 ' + pp(v3s['metrics']['total_return'], v2s['metrics']['total_return']) + '。',
    '- **解读边界：** 三版训练/验证/留出窗口相同，2024–2026已被项目反复研究，不是全新未见样本；留出RankIC只衡量排序，种子均值只是三个随机种子的描述而非总体期望。v1单种子主档收益最高，但只有一个种子；v2/v3各三个种子仍少，且种子间差异明显。历史回测与敏感性档位很多，不能事后只挑最佳一格；所有结论限于离线研究，不构成实盘或模拟盘接入。', '')
add('![Transformer 各版本留出排序对照](transformer_versions_ic.png)', '',
    '**版本IC图读法：** 左图为留出周度RankIC逐种子柱（v1一个种子，v2/v3各三个种子），右图为留出Top20相对合格池均值的平均20日超额；黑色虚线为该版本组内均值。v2/v3的柱是各自新随机种子的留出结果，不是同一模型的重复回测；种子数少，组均值只作描述。', '',
    '![Transformer 各版本扣费净值对照](transformer_versions_nav.png)', '',
    '**版本净值图读法：** 蓝线为v1单种子主档，绿线为v2三种子集成主档，紫线为v3三种子集成主档（均扣费，10万元/Top-12）；橙/浅绿/浅紫虚线为各自3倍滑点压力，灰点划线为此前LSTM主集成参考，深灰虚线为理想零成本全A等权基准；净值归一为1。', '')

add('## 6. TFRegime25a：新全A特征、8成员、市场路由与独立回测', '',
    '- **输入面板：** 14通道120日历史，顺序为1/5/20/60日收益、20日波动、隔夜跳空、日内收益、成交额/20日均额、20日均额、PB、收盘价、base原始分数、Amihud代理、valid标志。每个信号日的通道值是当日全截面百分位排名中心化（减0.5），缺失填0；valid由上市以来累计≥250个good日、复权与原始价格和成交额有效、原始收盘价≥3元、20日日均成交额≥3000万元、20日收益波动<5.5%、PB>0、连续100个good日共同决定。',
    '- **覆盖：** valid在面板上的日均比例约28.6%；与成熟forward20标签同时有效的candidate共8,353,029个股票日，2010–2026逐年均可取样。TFRegime的valid门槛比共享因子池更严，因此它每日可选股票数少于其他模型，不能把其IC直接解释为同样宽度的选股能力。',
    '- **结构：** 每人8个资金票档条件模型，每个成员约6,671,015参数；Encoder每日14→256、每5日patch拼成1280→256、24个位置编码、6层256维Transformer（8头、FFN 1024、dropout 0.22）；后两层FFN替换为共享+4个专家的top-1路由MoE；取最后token进入票档条件头（262→48→1），输出 = 头分数 + 0.35×base_rank。票档为 [1500, 2000, 2500, 3500, 6000, 12000, 24000, 45000] 元。',
    '- **新训练目标与优化：** 目标为candidate内forward20的横截面百分位秩中心化值，同时对8个票档输出计算MSE；8个成员使用独立随机种子、权重互不共享。AdamW（lr=3e-4，wd=0.01）、batch 512、bfloat16、最多40 epoch、梯度裁剪1.0、ReduceLROnPlateau（factor=0.5，patience=2，min_lr=1e-5）；早停看验证集8票档平均日RankIC，min_delta=0.0003、patience=8，并恢复验证最佳checkpoint。',
    '- **与旧源码的缺口：** 原目录只有推理模型与冻结权重；aware/ticket辅助头的监督标签、原训练损失、原路由标签桶规则未在本地提供。本次不加载旧权重、不把辅助头损失声称为原配方；各成员从新随机初始化，在同一全A协议下训练，旧模型仅用于核对结构与更新范围。', '')
rows=[]
for i in range(8):
    mi=load(TF/'runs'/f'member_{i}'/'metrics.json'); assert mi.get('smoke') is False and mi.get('protocol_sha256')==tfpsha
    b=mi['best_val_summary']; rows.append([f'member_{i}',mi['seed'],mi['best_epoch'],mi['epochs_run'],pct(b['rank_ic_mean']),pct(b['top20_excess_20d'])])
table(['成员','随机种子','最佳epoch','实际epoch','验证平均日RankIC','验证Top20相对池均值'],rows)
add('### 6.1 新市场路由与8票档集成', '',
    '- **路由训练：** 只在2010–2020训练期的531个候选周度信号上拟合；其中19个早期信号全市场合格候选不足20只，无法定义Top-20标签，按预注册容量条件跳过，实际使用512个信号的成员预测与训练期真实未来收益拟合。对每个信号、每个资金票档，在权重网格 §GRID = [0, 0.175, 0.35, 0.525, 0.70]§ 上计算 §(1-w)×base_rank + w×8成员平均分§，在valid内重排后取candidate中Top-20的forward20平均，对8个票档再平均，取得分最高的w作为5类标签；用6个市场状态变量（20日市场收益、宽度、20日波动、离散度、换手比log、风格动量）标准化后训练5类LogisticRegression（C=1.0，lbfgs，random_state=20261230）。推理温度0.01，§w = Σ prob_k × GRID_k§，最终在valid内再次概率平均秩分。',
    '- **防泄漏：** 路由只用训练期收益生成标签；验证期用于监控，留出2024–2026只做最终评估，没有用留出标签拟合路由或挑选成员。', '')
cc=router['class_counts']
rwv=pd.read_csv(TF/'ensemble'/'router_weights_val_weekly.csv')['weight_w']; rwh=pd.read_csv(TF/'ensemble'/'router_weights_holdout_trade.csv')['weight_w']
add('路由训练标签类别计数（w=0/0.175/0.35/0.525/0.70）：' + ' / '.join(str(cc[str(i)]) for i in range(5)) + f'；路由市场权重在验证集均值 {rwv.mean():.3f}（范围 {rwv.min():.3f}–{rwv.max():.3f}），留出交易信号均值 {rwh.mean():.3f}（范围 {rwh.min():.3f}–{rwh.max():.3f}）。这5类比例与权重分布仅描述拟合结果，不代表已证明路由有效。', '')
tv=tfens['val_summary']; th=tfens['holdout_summary']
table(['阶段','信号数','平均RankIC','IC>0比例','Top20平均20日收益','qualified池均值','Top20相对池均值'], [
    ['验证（选模/路由监控）',tv.get('n_signal_dates'),pct(tv['rank_ic_mean']),pct(tv['ic_positive_fraction_mean'],1),pct(tv['top20_mean_20d']),pct(tv['universe_mean_20d']),pct(tv['top20_excess_20d'],3)],
    ['历史留出（成熟标签）',th.get('n_signal_dates'),pct(th['rank_ic_mean']),pct(th['ic_positive_fraction_mean'],1),pct(th['top20_mean_20d']),pct(th['universe_mean_20d']),pct(th['top20_excess_20d'],3)]])
rows=[]
for r in th['per_ticket']:
    rows.append([f"{int(r['ticket_cny']):,}",pct(r['rank_ic']),pct(r['ic_positive_fraction'],1),pct(r['top20_mean_20d']),pct(r['top20_excess_20d'],3)])
table(['票档(元)','留出RankIC','IC>0比例','Top20平均20日收益','Top20相对池均值'],rows)
add('**独立回测：** 沿用全A引擎及同样的主档/压力/敏感性配置。回测按账户资金映射票档：10万元主档和20万元敏感性取45,000元票档，1万元取12,000元票档；这是协议声明的离散近似。', '')
rows=[]
for name in ['tfregime_ensemble_primary_100k_top12','tfregime_ensemble_stress_3x_slippage_primary','tfregime_ensemble_sensitivity_10k_top5','tfregime_ensemble_sensitivity_200k_top20']:
    s=FS[name]; m=s['metrics']; rows.append([name,num(s['initial_cash'],0),s['top_n'],pct(s['slippage'],1),pct(m['total_return']),pct(m['annual_return']),pct(m['annual_volatility']),dash(m['sharpe_zero_rf']),pct(m['max_drawdown']),num(m['final_nav']),'通过' if s['ledger_validation'].get('passed') else '未通过'])
rows.append(['理想等权全A基准（零成本）','—','—','0.0%',pct(tbm['total_return']),pct(tbm['annual_return']),pct(tbm['annual_volatility']),dash(tbm['sharpe_zero_rf']),pct(tbm['max_drawdown']),'—','非真实账户'])
table(['策略','初始资金','TopN','滑点','区间总收益','年化','年化波动','Sharpe(rf=0)','最大回撤','期末资产','独立账本'],rows)
add('TFRegime主策略成交 ' + num(fp['costs']['orders'],0) + ' 笔，佣金 ' + num(fp['costs']['commission']) + ' 元、印花税 ' + num(fp['costs']['sell_tax']) + ' 元、显式滑点成本 ' + num(fp['costs']['slippage_cost']) + ' 元；平均持仓 ' + f"{fp['holdings']['holdings_mean']:.2f}" + ' 只、平均股票仓位 ' + pct(fp['holdings']['exposure_mean'],1) + '。3倍滑点下总收益 ' + pct(fs['metrics']['total_return']) + '。', '')

add('## 7. 跨模型对照：信号与组合必须分开读', '')
rows=[
 ['Ridge α=10', pct(test_ic[0]), '—','—','—','—','—'],
 ['XGB depth3', pct(test_ic[1]), '—','—','—','—','—'],
 ['XGB depth5', pct(test_ic[2]), '—','—','—','—','—'],
 ['Transformer v1 单种子', pct(test_ic[3]), pct(tp['metrics']['total_return']), dash(tp['metrics']['sharpe_zero_rf']), pct(tp['metrics']['max_drawdown']), pct(ts['metrics']['total_return']), pct(tp['metrics']['annual_return'])],
 ['Transformer v2 3seed集成', pct(v2_test_ic), pct(v2p['metrics']['total_return']), dash(v2p['metrics']['sharpe_zero_rf']), pct(v2p['metrics']['max_drawdown']), pct(v2s['metrics']['total_return']), pct(v2p['metrics']['annual_return'])],
 ['Transformer v3 3seed集成', pct(v3_test_ic), pct(v3p['metrics']['total_return']), dash(v3p['metrics']['sharpe_zero_rf']), pct(v3p['metrics']['max_drawdown']), pct(v3s['metrics']['total_return']), pct(v3p['metrics']['annual_return'])],
 ['TFRegime 8成员新集成', pct(test_ic[6]), pct(fp['metrics']['total_return']), dash(fp['metrics']['sharpe_zero_rf']), pct(fp['metrics']['max_drawdown']), pct(fs['metrics']['total_return']), pct(fp['metrics']['annual_return'])],
 ['此前 LSTM 3seed集成（参考）', pct(min(load(LSTM/'runs'/f'seed_{s}'/'metrics.json')['test']['ic_mean'] for s in (20261230,20261231,20270101))) + '–' + pct(max(load(LSTM/'runs'/f'seed_{s}'/'metrics.json')['test']['ic_mean'] for s in (20261230,20261231,20270101))), pct(lp['metrics']['total_return']), dash(lp['metrics']['sharpe_zero_rf']), pct(lp['metrics']['max_drawdown']), pct(LS['lstm_ensemble_stress_3x_slippage_primary']['metrics']['total_return']), pct(lp['metrics']['annual_return'])],
 ['理想等权全A基准（零成本）','—',pct(bm['total_return']),dash(bm['sharpe_zero_rf']),pct(bm['max_drawdown']),'—',pct(bm['annual_return'])] ]
table(['模型/基准','留出RankIC','主策略总收益','Sharpe','最大回撤','3×滑点总收益','年化'],rows)
add('读表注意：Ridge/XGBoost的目标是横截面秩、Transformer是20个原始收益MSE、TFRegime是8票档秩MSE，输入宽度、valid门槛、训练采样与随机种子数均不同；留出 RankIC 只衡量排序相关性，不能单独推出净收益。Ridge/XGBoost没有扣费组合结果；LSTM是先前3种子集成参考；Transformer v1为单种子，v2/v3各为3个新种子并做z-score集成；TFRegime为8成员集成且带新路由。各模型回测窗口与引擎相同，但集成方式、配置与特征口径不同；表中Transformer v2/v3的留出RankIC为三种子均值，收益为集成策略而非种子净值平均。', '',
    '![验证与留出RankIC对比](holdout_rank_ic.png)', '',
    '**IC图读法：** 浅蓝柱为2021–2023验证集，深蓝柱为2024–2026-11-04留出集（仅成熟标签的周度信号；Ridge/XGBoost和Transformer为133个，TFRegime为134个并包含2023-12-29跨年信号），数值为严格持有后的20日收益截面Spearman相关均值，不是独立样本t检验。Transformer v2/v3的柱为各自三个新种子的留出RankIC均值（v1为单种子20261230）；逐种子结果见 §5.4§ 的版本对照与 transformer_versions_ic.png。', '',
    '![全A新模型留出历史净值对比](holdout_nav.png)', '',
    '**净值图读法：** 深蓝(v1)/绿(v2集成)/紫(v3集成)/深青(TFRegime)为新模型主策略扣费净值，灰点划线为此前已交付LSTM主集成，橙/浅绿/浅紫/红虚线分别为v1/v2/v3/TFRegime的3倍滑点压力，灰色虚线为无成本全A合格池等权理想基准；初始净值归一为1。v2/v3为三种子z-score集成净值，不是种子净值均值；基准不是可购买组合，不能作为实盘承诺。', '')

add('## 8. 校验、复现与产物', '',
    '- **项目目录：** §' + str(ROOT) + '§；只读全A数据源：§' + str(FULL_A) + '§。',
    '- **Ridge/XGB：** §ridge_xgb/summary.json§、三个 §models/*/model.json§、验证/测试预测npz与逐周指标CSV。协议SHA-256：§' + rx['protocol_sha256'] + '§。',
    '- **Transformer v1：** §transformer/protocol.json§、§cache/§、§runs/seed_20261230/{best.pt,metrics.json,training_history.json,predictions_weekly_trade.npz}§、§transformer/backtest/{summary.json,nav,orders}§。协议SHA-256：§' + tpsha + '§。最佳checkpoint SHA-256：§' + tmetrics['best_checkpoint_sha256'] + '§；交易预测SHA-256：§' + tmetrics['predictions_trade_sha256'] + '§。',
    '- **Transformer v2：** §transformer_v2/protocol_tuning.json§、§selection.json§、§protocol_final.json§、§tuning/<候选>/seed_20261230/§、§runs/seed_20261231..20270102/{best.pt,metrics.json,training_history.json,predictions_weekly_trade.npz}§、§backtest/{summary.json,nav,orders}§、§Transformer_v2泛化改进报告_20261230.md/.html§。协议SHA-256：§' + ps2 + '§；选中 §' + sel2['selected_name'] + '§（选参协议SHA-256：§' + sel2['tuning_protocol_sha256'] + '§）；交易预测SHA-256：§' + M2[0]['predictions_trade_sha256'] + '§（另两种子见各自 metrics.json）；子报告清单 §report_manifest.json§。最佳checkpoint与各预测SHA-256均记录在各自 §runs/seed_*/metrics.json§ 与回测 §summary.json§ 的 §precomputed_inputs§ 中。',
    '- **Transformer v3：** §transformer_v3/protocol_tuning.json§、§selection.json§、§protocol_final.json§、§tuning/<候选>/seed_20261230/§、§runs/seed_20270103..20270105/{best.pt,metrics.json,training_history.json,predictions_weekly_trade.npz}§、§backtest/{summary.json,nav,orders}§、§Transformer_v3防过拟合报告_20261230.md/.html§。协议SHA-256：§' + ps3 + '§；选中 §' + sel3['selected_name'] + '§（选参协议SHA-256：§' + sel3['tuning_protocol_sha256'] + '§）；交易预测SHA-256：§' + M3[0]['predictions_trade_sha256'] + '§（另两种子见各自 metrics.json）；子报告清单 §report_manifest.json§。最佳checkpoint与各预测SHA-256均记录在各自 §runs/seed_*/metrics.json§ 与回测 §summary.json§ 的 §precomputed_inputs§ 中。',
    '- **TFRegime：** §tfregime/protocol.json§、§tfregime/cache/§、§runs/member_0..7/{best.pt,metrics.json,pred_*.npz}§、§ensemble/{router.json,ensemble_metrics.json,predictions_holdout_trade.npz}§、§backtest_tfregime/{summary.json,nav,orders}§。协议SHA-256：§' + tfpsha + '§；路由SHA-256：§' + sha(TF/'ensemble'/'router.json') + '§；留出集成预测SHA-256：§' + tfens['files_sha256']['predictions_holdout_trade.npz'] + '§。',
    '- **冻结边界：** 原始旧模型目录 §backend\\Ashare_Transformer_Step2000§、§backend\\tfregime25a§、§backend\\paper_trading§，以及旧因子组合、旧154池结果均未覆盖。本次只写 §full_a_models_20261230§；先前 LSTM 报告和回测只读引用。',
    '- **账本校验：** Transformer v1 4个策略、v2 7个策略、v3 7个策略、TFRegime 4个策略，共22个策略逐个独立校验通过（§summary.json§ 中 §ledger_validation.passed§ 均为 true，统一报告生成脚本再次断言）；v2/v3子报告清单分别 ' + str(len(man2['checks'])) + ' 项、' + str(len(man3['checks'])) + ' 项检查全部通过，且回测 §protocol_sha256§ 与 §protocol_final.json§ 文件SHA一致。此前LSTM 7个策略为参考对比，不在本次新增校验计数内。全部预测/模型文件均由脚本在写入时计算SHA并在回测读取前验证。', '')
add('复现命令（PowerShell，工作目录为 §' + str(ROOT) + '§）：', '', '~~~powershell',
    "$py = 'E:\\量化\\stock\\.venv312\\python.exe'",
    '& $py ridge_xgb\\train_ridge_xgb_full_a.py --what all --device cuda:0',
    '& $py tfregime\\backtest_full_a_tfregime.py',
    '& $py scripts\\make_models_report.py', '~~~', '',
    'Transformer的完整命令见 §transformer/protocol.json§ 与 §transformer/train_full_a_transformer.py§；回测读取正式 checkpoint 指标后运行 §& $py transformer\\backtest_full_a_transformer.py§。TFRegime训练用 §tfregime/train_tfregime_full_a.py§ 分别在两张GPU卡训练成员，再运行 §tfregime/fit_tfregime_router_and_ensemble.py§。Transformer v2/v3 的完整训练、选参与回测命令分别见 §transformer_v2/{protocol_tuning.json,protocol_final.json,run_job.py,select_v2_config.py,train_transformer_v2.py,backtest_v2.py,make_v2_report.py}§ 与 §transformer_v3/{protocol_tuning.json,protocol_final.json,run_job.py,select_v3_config.py,anti_overfit.py,train_transformer_v3.py,backtest_v3.py,make_v3_report.py}§；两版子报告分别由 §transformer_v2/make_v2_report.py§、§transformer_v3/make_v3_report.py§ 生成，本统一报告读取其 §report_manifest.json§、§protocol_final.json§、§runs/seed_*/metrics.json§ 与回测 §summary.json§/净值CSV。训练日志与脚本均在项目目录，未改旧冻结入口。', '')

add('## 9. 限制清单', '',
    '- **数据质量与时点性：** ST名称表缺失，只能用主板约5%涨跌停代理风险警示；20%/30%板块及2006–2007涨跌停缺失期识别不足。行业为静态快照而非点时分类，退市早期片段与复权因子缺口已在数据构建报告中披露。',
    '- **交易制度：** 全A统一100股整手为近似，未单独建模科创板200股起、北交所申报/撮合与更宽涨跌幅；停牌、涨跌停、成交额参与率由日线代理，缺少盘口排队与真实冲击成本。',
    '- **Ridge/XGB范围：** 只评估排序指标，未训练交易账本回测，也没有和旧4900池模型做同口径重训对照；不能据留出IC宣称已获可交易净收益。',
    '- **Transformer范围：** v1为单随机种子；v2、v3各为3个新随机种子并复用同一固定窗口与早停/学习率调度，验证集同时用于早停、调度和配置选择，验证分数含选择乐观性，v3按联合分数选参又引入验证头部收益信息。三版训练目标均为原始收益MSE，未对极端收益做稳健损失；输出20维但评估与组合只用最后20日累计收益列，未把前19个期限纳入组合。种子数仍少，种子间回测收益差异大；v2/v3的正则化提升了留出RankIC，但未带来头部超额与扣费主档收益的同步改善。历史2024–2026已反复被项目研究，三版留出期间相同，不是全新未见市场。',
    '- **TFRegime范围：** 本地无原训练源码、辅助头标签和原路由标签桶规则，因此这是新配方而非原配方严格复现。新路由的531个候选训练信号中有19个因候选不足20只而跳过，实际拟合512个日期、标签由确定性网格事后表现生成，小样本与选择偏差风险真实存在；模型票档与账户资金按最近票档映射是近似，valid门槛亦限制覆盖。',
    '- **统计与成本：** 周度20日标签高度重叠，未做块bootstrap/HAC等显著性校正；不同模型、不同种子和不同敏感性档位很多，不能事后只挑最佳一格；Transformer 的3个版本、多个正则化候选、多个新随机种子与多种敏感性档位同样构成多重比较，统一报告中的所有数字不应被选择性引用。费用、滑点和税率是项目假设，非券商成交记录；历史模拟不保证未来表现。',
    '- **接入状态：** 本次交付离线训练权重、预测、回测、报告与SHA校验，没有修改模拟盘实验清单、行情接入或下单服务，也没有建立实时信号runner；若要用于模拟盘需另行适配并验证数据/时点与账本。')

md='\n'.join(L)+'\n'
md_path=OUT/'全A模型重建报告_20261230.md'
md_path.write_text(md.replace('§',chr(96)),encoding='utf-8')

BT=chr(96)
def inline(s):
    parts=re.split(r'(§[^§]+§)',s); out=[]
    for part in parts:
        if len(part)>1 and part.startswith('§') and part.endswith('§'): out.append('<code>'+html.escape(part[1:-1])+'</code>')
        else:
            t=html.escape(part); t=re.sub(r'\*\*(.+?)\*\*',r'<strong>\1</strong>',t); t=re.sub(r'\[([^\]]+)\]\(([^)]+)\)',r'<a href="\2">\1</a>',t); out.append(t)
    return ''.join(out)
def split_row(s): return [c.strip() for c in s.strip().strip('|').split('|')]
def render(mdtext):
    lines=mdtext.splitlines(); res=[]; i=0
    while i<len(lines):
        ln=lines[i]
        if not ln.strip(): i+=1; continue
        if ln.startswith(BT*3) or ln.startswith('~~~'):
            fence=ln[:3]; i+=1; buf=[]
            while i<len(lines) and not lines[i].startswith(fence): buf.append(html.escape(lines[i])); i+=1
            i+=1; res.append('<pre><code>'+'\n'.join(buf)+'</code></pre>'); continue
        m=re.match(r'^(#{1,4})\s+(.*)$',ln)
        if m:
            level=len(m.group(1)); res.append(f'<h{level}>'+inline(m.group(2))+f'</h{level}>'); i+=1; continue
        m=re.match(r'^!\[([^\]]*)\]\(([^)]+)\)$',ln)
        if m:
            res.append('<figure><img src="'+html.escape(m.group(2),quote=True)+'" alt="'+html.escape(m.group(1),quote=True)+'"><figcaption>'+html.escape(m.group(1))+'</figcaption></figure>'); i+=1; continue
        if ln.startswith('|'):
            rows=[]
            while i<len(lines) and lines[i].startswith('|'): rows.append(lines[i]); i+=1
            headers=split_row(rows[0]); body=[split_row(x) for x in rows[2:]]
            t='<div class="table-wrap"><table><thead><tr>'+''.join('<th>'+inline(c)+'</th>' for c in headers)+'</tr></thead><tbody>'
            for row in body: t+='<tr>'+''.join('<td>'+inline(c)+'</td>' for c in row)+'</tr>'
            res.append(t+'</tbody></table></div>'); continue
        if ln.startswith('- '):
            items=[]
            while i<len(lines) and lines[i].startswith('- '): items.append('<li>'+inline(lines[i][2:])+'</li>'); i+=1
            res.append('<ul>'+''.join(items)+'</ul>'); continue
        if re.match(r'^\d+\.\s+',ln):
            items=[]
            while i<len(lines) and re.match(r'^\d+\.\s+',lines[i]): items.append('<li>'+inline(re.sub(r'^\d+\.\s+','',lines[i]))+'</li>'); i+=1
            res.append('<ol>'+''.join(items)+'</ol>'); continue
        if ln.startswith('> '):
            buf=[]
            while i<len(lines) and lines[i].startswith('> '): buf.append(lines[i][2:]); i+=1
            res.append('<blockquote>'+inline(' '.join(buf))+'</blockquote>'); continue
        buf=[ln]; i+=1
        while i<len(lines) and lines[i].strip() and not lines[i].startswith(('#','|','- ','> ','!',BT*3,'~~~')) and not re.match(r'^\d+\.\s+',lines[i]): buf.append(lines[i]); i+=1
        res.append('<p>'+inline(' '.join(buf))+'</p>')
    return '\n'.join(res)
css='''
body{font-family:"Microsoft YaHei","Segoe UI",Arial,sans-serif;line-height:1.75;color:#222;max-width:1180px;margin:28px auto;padding:0 26px;background:#fff}
h1{font-size:29px;border-bottom:3px solid #1456a0;padding-bottom:12px;color:#123b66}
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
body=render(md)
out='<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>全A模型重建报告</title><style>'+css+'</style></head><body>\n'+body+'\n</body></html>\n'
html_path=OUT/'全A模型重建报告_20261230.html'; html_path.write_text(out,encoding='utf-8')
assert len(TS)==4 and len(V2S)==7 and len(V3S)==7 and len(FS)==4
manifest={'experiment_root':str(ROOT),'generated_local':__import__('datetime').datetime.now().astimezone().isoformat(timespec='seconds'),
 'protocol_sha256':{'ridge_xgb':rx['protocol_sha256'],'transformer':tpsha,'transformer_v2':ps2,'transformer_v3':ps3,'tfregime':tfpsha},
 'subreport_manifests':{
   'transformer_v2':{'path':str(V2/'report_manifest.json'),'sha256':sha(V2/'report_manifest.json'),'selected_name':man2['selected_name'],'all_checks_passed':man2['all_checks_passed'],'checks_total':len(man2['checks']),'checks_passed':sum(1 for v in man2['checks'].values() if v is True)},
   'transformer_v3':{'path':str(V3/'report_manifest.json'),'sha256':sha(V3/'report_manifest.json'),'selected_name':man3['selected_name'],'all_checks_passed':man3['all_checks_passed'],'checks_total':len(man3['checks']),'checks_passed':sum(1 for v in man3['checks'].values() if v is True)}},
 'reports_sha256':{},'charts_sha256':{},
 'validation':{'transformer':{n:TS[n]['ledger_validation']['passed'] for n in TS},'transformer_v2':{n:V2S[n]['ledger_validation']['passed'] for n in V2S},'transformer_v3':{n:V3S[n]['ledger_validation']['passed'] for n in V3S},'tfregime':{n:FS[n]['ledger_validation']['passed'] for n in FS},'tfregime_members':8,'strategy_counts':{'transformer_v1':len(TS),'transformer_v2':len(V2S),'transformer_v3':len(V3S),'tfregime':len(FS),'total':len(TS)+len(V2S)+len(V3S)+len(FS)}},
 'files':{}}
for p in (md_path,html_path,OUT/'holdout_rank_ic.png',OUT/'holdout_nav.png',OUT/'transformer_versions_ic.png',OUT/'transformer_versions_nav.png'):
    manifest['files'][p.name]=sha(p)
manifest['reports_sha256']={md_path.name:sha(md_path),html_path.name:sha(html_path)}
manifest['charts_sha256']={p.name:sha(p) for p in (OUT/'holdout_rank_ic.png',OUT/'holdout_nav.png',OUT/'transformer_versions_ic.png',OUT/'transformer_versions_nav.png')}
for key in ('transformer','transformer_v2','transformer_v3','tfregime'):
    if not all(manifest['validation'][key].values()): raise RuntimeError('ledger validation failed: '+key)
for sub in ('transformer_v2','transformer_v3'):
    sm=manifest['subreport_manifests'][sub]
    if sm['all_checks_passed'] is not True or sm['checks_passed']!=sm['checks_total']: raise RuntimeError('subreport checks failed: '+sub)
if manifest['validation']['strategy_counts']['total'] != 22: raise RuntimeError('unexpected strategy count')
(OUT/'report_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
print('REPORT_DONE',md_path.name,len(md),'chars;',html_path.name,len(out),'chars')
print('VALIDATION',manifest['validation'])
