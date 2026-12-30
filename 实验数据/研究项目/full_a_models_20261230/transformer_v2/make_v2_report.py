#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Generate the Chinese Transformer v2 report, figures and artifact manifest from frozen outputs."""
from __future__ import annotations
import hashlib, html, json, re
from datetime import datetime
from pathlib import Path
import numpy as np, pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
V2=Path(__file__).resolve().parent; ROOT=V2.parent; V1=ROOT/'transformer'
def load(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def sha(p):
    h=hashlib.sha256()
    with open(p,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()
def pct(x,d=2,sign=False): return (f'{x*100:+.{d}f}%' if sign else f'{x*100:.{d}f}%')
def num(x,d=3): return f'{x:.{d}f}'
def md_inline(s):
    s=html.escape(s)
    s=re.sub(r'`([^`]+)`',r'<code>\1</code>',s)
    s=re.sub(r'\*\*([^*]+)\*\*',r'<strong>\1</strong>',s)
    return s
def md_to_html(md):
    ls=md.splitlines(); out=[]; i=0; in_ul=False; in_code=False
    def close_ul():
        nonlocal in_ul
        if in_ul: out.append('</ul>'); in_ul=False
    while i<len(ls):
        line=ls[i]
        if line.startswith('```'):
            close_ul()
            if in_code: out.append('</code></pre>'); in_code=False
            else: out.append('<pre><code>'); in_code=True
            i+=1; continue
        if in_code: out.append(html.escape(line)); i+=1; continue
        m=re.match(r'^(#{1,4})\s+(.*)$',line)
        if m:
            close_ul(); n=len(m.group(1)); out.append(f'<h{n}>{md_inline(m.group(2))}</h{n}>'); i+=1; continue
        m=re.match(r'^!\[([^]]+)\]\(([^)]+)\)$',line.strip())
        if m:
            close_ul(); out.append(f'<figure><img src="{html.escape(m.group(2),quote=True)}" alt="{html.escape(m.group(1),quote=True)}"><figcaption>{html.escape(m.group(1))}</figcaption></figure>'); i+=1; continue
        if line.startswith('|') and i+1<len(ls) and re.match(r'^\|[\s:|-]+\|$',ls[i+1]):
            close_ul()
            def cells(z): return [x.strip() for x in z.strip().strip('|').split('|')]
            hs=cells(line); rows=[]; i+=2
            while i<len(ls) and ls[i].startswith('|'): rows.append(cells(ls[i])); i+=1
            out.append('<table><thead><tr>'+''.join('<th>'+md_inline(x)+'</th>' for x in hs)+'</tr></thead><tbody>')
            for row in rows: out.append('<tr>'+''.join('<td>'+md_inline(x)+'</td>' for x in row)+'</tr>')
            out.append('</tbody></table>'); continue
        if line.startswith('- '):
            if not in_ul: out.append('<ul>'); in_ul=True
            out.append('<li>'+md_inline(line[2:])+'</li>'); i+=1; continue
        if not line.strip():
            close_ul(); i+=1; continue
        close_ul(); out.append('<p>'+md_inline(line)+'</p>'); i+=1
    close_ul()
    if in_code: out.append('</code></pre>')
    body='\n'.join(out)
    css='body{font-family:Segoe UI,Microsoft YaHei,Arial,sans-serif;max-width:1180px;margin:36px auto;padding:0 26px;color:#1f2933;line-height:1.68}h1{color:#102a43;border-bottom:3px solid #2b6cb0;padding-bottom:12px}h2{color:#1a4f8b;margin-top:38px;border-bottom:1px solid #d9e2ec;padding-bottom:5px}h3{color:#2c5282}table{border-collapse:collapse;width:100%;margin:16px 0;font-size:14px}th,td{border:1px solid #cbd5e0;padding:8px 10px;text-align:left;vertical-align:top}th{background:#edf2f7;color:#1a365d}tr:nth-child(even) td{background:#f8fafc}code{font-family:Consolas,monospace;background:#f1f5f9;padding:2px 5px;border-radius:4px}pre{background:#0f172a;color:#e2e8f0;padding:14px;border-radius:6px;overflow:auto}figure{margin:20px 0;text-align:center}img{max-width:100%;border:1px solid #e2e8f0;border-radius:6px}figcaption{color:#52606d;font-size:14px;margin-top:6px}ul{padding-left:24px}strong{color:#102a43}'
    return '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>全A Transformer v2 泛化改进报告</title><style>'+css+'</style></head><body>'+body+'</body></html>'
def main():
    pt=load(V2/'protocol_tuning.json'); sel=load(V2/'selection.json'); pf=load(V2/'protocol_final.json'); tsha=sha(V2/'protocol_tuning.json'); fsha=sha(V2/'protocol_final.json'); ssha=sha(V2/'selection.json')
    checks={}
    checks['selection_matches_protocol']=sel['tuning_protocol_sha256']==tsha and sel['validation_only'] is True and sel['selection_uses_holdout'] is False
    checks['final_binds_tuning_and_selection']=pf['protocol_tuning_sha256']==tsha and pf['selection_sha256']==ssha and sel['selected_name']==pf['selected_name']
    names=list(pt['candidate_model_training_configs']); tune={}
    for name in names:
        d=V2/'tuning'/name/f"seed_{pt['tuning_seed']}"; m=load(d/'metrics.json'); h=load(d/'training_history.json'); hist=h['history']; best=[e for e in hist if e['epoch']==m['best_epoch']]; assert len(best)==1
        checks[f'tuning_{name}']=all([m['status']=='completed',m['smoke'] is False,m['validation_only'] is True,m['holdout_loaded'] is False,m['protocol_sha256']==tsha,sha(d/'best.pt')==m['best_checkpoint_sha256'],sha(d/'training_history.json')==m['training_history_sha256'],sha(d/'predictions_validation_weekly.npz')==m['predictions_validation_sha256'],'test_summary' not in m,len(hist)==m['epochs_run'],h['protocol_sha256']==tsha])
        tune[name]={'metrics':m,'best':best[0],'candidate':name,'source':'new_v2_tuning','val_rank_ic':m['validation_summary']['rank_ic_mean'],'val_top20_excess_20d':m['validation_summary']['top20_excess_20d_mean'],'val_mse_all20_at_best_epoch':best[0]['val_mse_all20']}
    vm=load(V1/'runs'/'seed_20261230'/'metrics.json'); vh=load(V1/'runs'/'seed_20261230'/'training_history.json'); vb=[e for e in vh['history'] if e['epoch']==vm['best_epoch']][0]
    tune['baseline_reference']={'metrics':vm,'best':vb,'candidate':'baseline_reference','source':'existing_v1','val_rank_ic':vm['validation_summary']['rank_ic_mean'],'val_top20_excess_20d':vm['validation_summary']['top20_excess_20d_mean'],'val_mse_all20_at_best_epoch':vb['val_mse_all20']}
    names_all=names+['baseline_reference']; assert set(names_all)==set(sel['ranking'][i]['candidate'] for i in range(len(names_all))) and len(sel['ranking'])==len(names_all)
    ranked=[tune[r['candidate']] for r in sel['ranking']]; chosen=sel['selected_name']; assert chosen!= 'baseline_reference' and ranked[0]['candidate']==chosen and pf['selected_config']==pt['candidate_model_training_configs'][chosen]
    cn={'lr_low':'低学习率','regularized':'原架构增强正则','compact':'小容量','compact_reg':'小容量增强正则','mid_reg':'中等容量增强正则','baseline_reference':'v1 基线（冻结参考）'}
    label={'lr_low':'lr_low','regularized':'regularized','compact':'compact','compact_reg':'compact_reg','mid_reg':'mid_reg','baseline_reference':'v1 baseline'}
    # Figure 1: validation tuning
    fig,ax=plt.subplots(figsize=(11.8,5.2)); cols=['#d95f02' if r['candidate']==chosen else '#7f9fb8' for r in ranked]; bars=ax.bar([label[r['candidate']] for r in ranked],[r['val_rank_ic']*100 for r in ranked],color=cols)
    for b,r in zip(bars,ranked): ax.text(b.get_x()+b.get_width()/2,b.get_height()+0.12,f"{r['val_rank_ic']*100:.2f}%",ha='center',fontsize=10)
    ax.set_ylim(0,max(r['val_rank_ic'] for r in ranked)*100*1.17); ax.set_ylabel('Mean daily Rank-IC (%)'); ax.set_title('Transformer v2 validation-only tuning (2021-2023; higher is better)'); ax.grid(axis='y',alpha=.25); fig.tight_layout(); fig.savefig(V2/'tuning_val_ic.png',dpi=160); plt.close(fig)
    # Final runs and checks
    seeds=[int(x) for x in pf['seeds']]; finals={}
    for seed in seeds:
        d=V2/'runs'/f'seed_{seed}'; m=load(d/'metrics.json'); h=load(d/'training_history.json'); final_hist=h['history']
        checks[f'final_{seed}']=all([m['status']=='completed',m['smoke'] is False,m['stage']=='final',m['protocol_sha256']==fsha,m['config']==pf['selected_config'],m['seed']==seed,sha(d/'best.pt')==m['best_checkpoint_sha256'],sha(d/'training_history.json')==m['training_history_sha256'],sha(d/'predictions_test_weekly.npz')==m['predictions_test_sha256'],sha(d/'predictions_weekly_trade.npz')==m['predictions_trade_sha256'],sha(d/'predictions_validation_weekly.npz')==m['predictions_validation_sha256'],len(final_hist)==m['epochs_run'],h['protocol_sha256']==fsha,m.get('test_first_signal')=='20240102',m.get('test_last_signal')=='20260922',m.get('trade_first_signal')=='20231229',m.get('trade_last_signal')=='20261103',m.get('holdout_loaded_for_training_or_selection') is False])
        finals[seed]={'metrics':m,'history':final_hist}
    test_ics=[finals[s]['metrics']['test_summary']['rank_ic_mean'] for s in seeds]; test_ex=[finals[s]['metrics']['test_summary']['top20_excess_20d_mean'] for s in seeds]; v1_test=vm['test_summary']['rank_ic_mean']; v1_ex=vm['test_summary']['top20_excess_20d_mean']
    # Figure 2: holdout rank IC
    fig,ax=plt.subplots(figsize=(8.8,4.8)); labs=['v1 single seed']+[f'v2 seed {s}' for s in seeds]; vals=[v1_test*100]+[x*100 for x in test_ics]; cols=['#7b61a8']+['#1f77b4']*3; bars=ax.bar(labs,vals,color=cols)
    for b,v in zip(bars,vals): ax.text(b.get_x()+b.get_width()/2,v+0.15,f'{v:.2f}%',ha='center',fontsize=10)
    ax.axhline(v1_test*100,color='#7b61a8',ls='--',lw=1,alpha=.65); ax.set_ylim(0,max(vals)*1.22); ax.set_ylabel('Mean daily Rank-IC (%)'); ax.set_title('Full-A Transformer holdout Rank-IC (mature weekly signals)'); ax.grid(axis='y',alpha=.25); fig.tight_layout(); fig.savefig(V2/'final_holdout_rank_ic.png',dpi=160); plt.close(fig)
    # Backtest
    bt=load(V2/'backtest'/'summary.json'); btmap={r['name']:r for r in bt['strategies']}; v1bt=load(V1/'backtest'/'summary.json'); v1map={r['name']:r for r in v1bt['strategies']}
    ens=btmap['transformer_v2_ensemble_primary_100k_top12']; stress=btmap['transformer_v2_ensemble_stress_3x_slippage_primary']; b10=btmap['transformer_v2_ensemble_sensitivity_10k_top5']; b200=btmap['transformer_v2_ensemble_sensitivity_200k_top20']
    v1main=v1map['transformer_seed_20261230_primary_100k_top12']; v1stress=v1map['transformer_stress_3x_slippage_primary']; bench_raw=bt['benchmark_ideal_equal_weight']; bench={'metrics':bench_raw['metrics']['metrics'],'nav_csv':bench_raw['nav_csv']}
    checks['backtest_protocol']=bt['protocol_sha256']==fsha and len(btmap)==7 and all(r['ledger_validation']['passed'] is True for r in bt['strategies'])
    checks['v1_backtest_intact']=all(r['ledger_validation']['passed'] is True for r in v1bt['strategies'])
    assert all(checks.values()), [k for k,v in checks.items() if not v]
    # Figure 3: NAV comparison
    fig,ax=plt.subplots(figsize=(11.8,5.4))
    for seed in seeds:
        d=pd.read_csv(btmap[f'transformer_v2_seed_{seed}_primary_100k_top12']['nav_csv']); d['dt']=pd.to_datetime(d['date'].astype(str)); ax.plot(d['dt'],d['unit_nav'],color='#8fb3c9',lw=.9,alpha=.55,label='v2 individual seeds (100k/top12)' if seed==seeds[0] else None)
    d=pd.read_csv(ens['nav_csv']); d['dt']=pd.to_datetime(d['date'].astype(str)); ax.plot(d['dt'],d['unit_nav'],color='#0b5fa5',lw=2.5,label='v2 3-seed ensemble primary (after costs)')
    d=pd.read_csv(stress['nav_csv']); d['dt']=pd.to_datetime(d['date'].astype(str)); ax.plot(d['dt'],d['unit_nav'],color='#d97706',lw=2,ls='--',label='v2 ensemble, 3x slippage stress')
    d=pd.read_csv(v1main['nav_csv']); d['dt']=pd.to_datetime(d['date'].astype(str)); ax.plot(d['dt'],d['unit_nav'],color='#7b3fa0',lw=1.6,ls='-.',label='v1 single-seed primary (after costs)')
    d=pd.read_csv(bench['nav_csv']); d['dt']=pd.to_datetime(d['date'].astype(str)); ax.plot(d['dt'],d['unit_nav'],color='#555555',lw=1.6,ls='--',label='full-A equal-weight ideal (gross, zero costs)')
    ax.set_ylabel('NAV per 1 CNY initially invested'); ax.set_title('Full-A Transformer v2 - historical replay 2024-01-02 to 2026-11-04'); ax.grid(alpha=.2); ax.legend(fontsize=8.5,loc='upper left'); fig.tight_layout(); fig.savefig(V2/'backtest_curve.png',dpi=160); plt.close(fig)
    # Markdown report
    md=[]; a=md.append
    a('# 全A股 Transformer v2 泛化改进报告'); a(''); a('**实验日期：2026-12-30（Asia/Shanghai）｜数据集：全A 5,880只×50因子×60交易日｜范围：仅改造全A Transformer，旧模型和v1全部保留。**'); a('')
    a('## 摘要'); a('')
    a(f"- 按预注册规则完成5个候选的仅验证集调参：选择 **{chosen}（{cn[chosen]}）**，其验证集平均日RankIC为 **{pct(ranked[0]['val_rank_ic'])}**，高于v1冻结基线的 **{pct(tune['baseline_reference']['val_rank_ic'])}**。验证集Top20相对全池均值超额为 {pct(ranked[0]['val_top20_excess_20d'])}。")
    a(f"- 使用3个新随机种子从头训练，最优轮次分别为 {', '.join(str(finals[s]['metrics']['best_epoch']) for s in seeds)}，留出期平均日RankIC为 **{', '.join(pct(x) for x in test_ics)}**（均值 {pct(np.mean(test_ics))}）；v1单种子为 {pct(v1_test)}。其中 {sum(x>v1_test for x in test_ics)}/3 个种子高于v1。")
    a(f"- 留出期Top20相对全池均值超额：v1为 {pct(v1_ex)}；v2三种子分别为 {', '.join(pct(x) for x in test_ex)}，均值 {pct(np.mean(test_ex))}。"+('平均头部分选超额低于v1，说明整体排序IC的提升没有同步转化为Top20超额改善，必须结合独立回测判断。' if np.mean(test_ex)<v1_ex else '平均头部超额不低于v1，但单种子间仍有差异。'))
    a(f"- 独立账本历史回测：v2三seed集成主档（10万元/Top12）扣费总收益 **{pct(ens['metrics']['total_return'],2,True)}**、年化 {pct(ens['metrics']['annual_return'])}、Sharpe {num(ens['metrics']['sharpe_zero_rf'])}、最大回撤 {pct(ens['metrics']['max_drawdown'],2)}；v1单种子主档为 {pct(v1main['metrics']['total_return'],2,True)}、Sharpe {num(v1main['metrics']['sharpe_zero_rf'])}、最大回撤 {pct(v1main['metrics']['max_drawdown'],2)}，全A等权理想零成本基准为 {pct(bench['metrics']['total_return'],2,True)}。")
    a(f"- 成本压力下，v2集成3×滑点总收益为 **{pct(stress['metrics']['total_return'],2,True)}**、Sharpe {num(stress['metrics']['sharpe_zero_rf'])}；v1单种子3×滑点为 {pct(v1stress['metrics']['total_return'],2,True)}、Sharpe {num(v1stress['metrics']['sharpe_zero_rf'])}。**历史复测结果不能外推为未来收益。**"); a('')
    a('## 1. 问题与目标'); a('')
    a(f"Transformer v1在主回测中取得 {pct(v1main['metrics']['total_return'],2,True)} 总收益，但该结果仅来自单随机种子；训练最多允许30轮，v1实际运行 {vm['epochs_run']} 轮，训练损失下降而验证集RankIC从第1轮峰值 {pct(vm['best_val_rank_ic'])} 回落，早停按验证集恢复第 {vm['best_epoch']} 轮权重。因此v1的单次表现不能证明配置具有稳定泛化能力。")
    a(''); a('本次目标是在**不看留出集调参**的前提下，用验证集比较一组预先写明的学习率、模型容量和正则化配置，选出较优配置后再用3个全新随机种子从头训练，报告逐种子留出指标、集成独立回测与成本敏感性。v1模型、指标与文件均未覆盖。'); a('')
    a('## 2. 预注册协议与防泄漏边界'); a('')
    a('- **冻结数据与切分**：沿用v1只读缓存（5880只×5060交易日×50因子float16）；训练603,341个样本-日期对，验证460,096个、142个周度成熟信号，留出597,215个、133个成熟信号；目标为20日累计简单收益的20个逐日值，损失为MSE。训练与验证日期范围及样本索引和前版一致，未改动标签、样本或数据划分。')
    a('- **固定训练设置**：AdamW，batch size 256，bf16自动混合精度前反向（权重和优化器用fp32），梯度裁剪1.0；每轮遍历全部训练周度样本；`ReduceLROnPlateau(mode=max, factor=0.5, patience=2, min_lr=1e-5)` 监测验证集平均日Spearman RankIC；早停耐心6轮、最小改善量0.0005，按训练期验证RankIC保存并恢复最佳权重；最多30轮。')
    a('- **调参只允许验证集**：5个候选各用1个调参种子20261230训练。tune阶段的产物检查确认 `validation_only=True`、`holdout_loaded=False`，且metrics中不存在留出指标字段；选优脚本只排序各候选验证集 `validation_summary.rank_ic_mean`，平手时以最佳轮次验证MSE较低者优先，并核对协议SHA、最佳checkpoint与训练历史。选择结果在查看v2留出指标前写入 `selection.json`。')
    a('- **最终重训**：锁定 `protocol_final.json`，三个预注册新种子为 '+', '.join(map(str,seeds))+'；每个种子独立随机初始化并从头训练。最终集成定义为：每个日期对每个种子的全A预测做横截面z-score（总体标准差），再对三个种子等权平均；仅当三个种子某格均为NaN时保留NaN。')
    a('- **评估口径**：在周度信号上对下一交易日可交易全A证券计算日横截面Spearman排序相关；Top20超额为预测前20只在未来20日相对全池等权收益的差值，仅作排序诊断。回测与v1共用独立全A账本引擎及校验函数。');
    a(''); a('> 重要声明：2024–2026留出期在此前v1和其他模型中已经被查看，本次最终留出并非全新未来样本；5选1的验证选优也带来选择乐观偏差。v2报告只提供历史可复核证据，不是未来收益保证。'); a('')
    a('## 3. 验证集调参结果（2021–2023，142个周度信号）'); a('')
    a('| 排名 | 候选 | 含义 | 验证RankIC | Top20相对池均值超额 | 最佳轮/运行轮 | 可训练参数 |'); a('|---|---|---|---:|---:|---:|---:|')
    for rk,r in enumerate(ranked,1): a(f"| {rk} | `{r['candidate']}` | {cn[r['candidate']]} | {pct(r['val_rank_ic'])} | {pct(r['val_top20_excess_20d'])} | {r['metrics']['best_epoch']} / {r['metrics']['epochs_run']} | {r['metrics']['total_parameters']:,} |")
    a(''); a('各候选配置（d_model/head数/层数/前馈维度；dropout；初始学习率；weight decay）：'); a('')
    allcf=dict(pt['candidate_model_training_configs']); allcf['baseline_reference']=pt['reference_baseline']['config']
    for name in names_all:
        c=allcf[name]; a(f"- `{name}`：d_model={c['d_model']}，nhead={c['nhead']}，layers={c['num_encoder_layers']}，dim_feedforward={c['dim_feedforward']}，dropout={c['dropout']}，lr={c['lr']}，weight_decay={c['weight_decay']}。")
    a(''); a('![验证集调参：按验证集RankIC排序](tuning_val_ic.png)'); a('')
    a(f"按预注册规则选中 **{chosen}（{cn[chosen]}）**。它比v1冻结基线的验证RankIC高 **{(ranked[0]['val_rank_ic']-tune['baseline_reference']['val_rank_ic'])*100:.2f}个百分点**。但验证集同时用于早停和学习率调度，而且同一验证集上比较了5个候选和一个历史基线，因此该数值包含挑选乐观性，不能当作无偏留出表现。")
    if chosen in finals[seeds[0]]['metrics']['config']: pass
    a(f"选中配置的3个最终种子中，最优轮为 {', '.join(str(finals[s]['metrics']['best_epoch']) for s in seeds)}，运行轮数为 {', '.join(str(finals[s]['metrics']['epochs_run']) for s in seeds)}（均在同一次训练内按验证集早停，未使用留出选轮）。"); a('')
    a('## 4. 最终三种子：验证与留出排序评估'); a('')
    a('| 模型/随机种子 | 最佳轮/运行轮 | 验证RankIC | 留出RankIC | 留出Top20超额 | 留出候选数均值 |'); a('|---|---:|---:|---:|---:|---:|')
    a(f"| v1 单种子 20261230（参考） | {vm['best_epoch']} / {vm['epochs_run']} | {pct(vm['validation_summary']['rank_ic_mean'])} | {pct(v1_test)} | {pct(v1_ex)} | {vm['test_summary']['candidate_count_mean']:.1f} |")
    for s in seeds:
        m=finals[s]['metrics']; t=m['test_summary']; a(f"| v2 seed {s} | {m['best_epoch']} / {m['epochs_run']} | {pct(m['validation_summary']['rank_ic_mean'])} | {pct(t['rank_ic_mean'])} | {pct(t['top20_excess_20d_mean'])} | {t['candidate_count_mean']:.1f} |")
    a(f"| **v2 三种子均值（不是集成IC）** | — | — | **{pct(np.mean(test_ics))}** | **{pct(np.mean(test_ex))}** | — |"); a(''); a('![留出期多种子 RankIC 对比](final_holdout_rank_ic.png)'); a('')
    sd=np.std(test_ics,ddof=0); a(f"v2三个种子的留出RankIC标准差为 {sd*100:.2f}个百分点，极差为 {(max(test_ics)-min(test_ics))*100:.2f}个百分点。"+('三个种子均高于v1单种子，说明在当前留出窗口内提升不只依赖某一个初始化。' if all(x>v1_test for x in test_ics) else ('部分种子超过v1，但并非全部种子一致改善；应以分布而非单点解读。' if any(x>v1_test for x in test_ics) else '三个种子均未超过v1单种子；不能声称本次选择提高了留出排序能力。'))); a('')
    a('## 5. 独立账本历史回测（2024-01-02 至 2026-11-04）'); a('')
    a('回测使用全A可执行面板与独立账本引擎；主档初始资金10万元、最多12只、单只上限20%；费率假设为佣金0.015%（最低5元）、卖出印花税0.1%、基准滑点0.1%、单日成交额参与率上限1%。3×滑点压力保持其他参数不变、滑点升至0.3%。另测1万元/Top5、20万元/Top20集成敏感性。每个策略均保存逐日净值与订单，并用独立账本校验函数重放检查现金、持仓、费用与收益，**v2共7个策略全部通过**。'); a('')
    a('| 策略 | 总收益 | 年化收益 | Sharpe(0rf) | 最大回撤 | 订单数 | 独立校验 |'); a('|---|---:|---:|---:|---:|---:|---|')
    def br(label,r):
        x=r['metrics']; return f"| {label} | {pct(x['total_return'],2,True)} | {pct(x['annual_return'],2,True)} | {num(x['sharpe_zero_rf'])} | {pct(x['max_drawdown'],2)} | {int(r['costs']['orders'])} | {'通过' if r.get('ledger_validation', {}).get('passed') is True else '失败' if r.get('ledger_validation', {}).get('passed') is False else '非交易基准'} |"
    
    a(br('**v2 三种子集成主档（100k/Top12）**',ens)); a(br('v2 三种子集成压力（3×滑点）',stress)); a(br('v2 三种子集成敏感性（10k/Top5）',b10)); a(br('v2 三种子集成敏感性（200k/Top20）',b200))
    for s in seeds: a(br(f'v2 单种子 {s} 主档（100k/Top12）',btmap[f'transformer_v2_seed_{s}_primary_100k_top12']))
    a(br('v1 单种子主档（参考）',v1main)); a(br('v1 单种子3×滑点（参考）',v1stress)); a(br('全A等权零成本理想基准（非可交易）',{**bench,'costs':{'orders':0}}))
    a(''); a('![历史净值对比：v2集成、成本压力、v1与全A等权基准](backtest_curve.png)'); a('')
    a(f"主档扣费总收益较v1参考变化 {(ens['metrics']['total_return']-v1main['metrics']['total_return'])*100:+.2f}个百分点，Sharpe变化 {ens['metrics']['sharpe_zero_rf']-v1main['metrics']['sharpe_zero_rf']:+.3f}，最大回撤变化 {(ens['metrics']['max_drawdown']-v1main['metrics']['max_drawdown'])*100:+.2f}个百分点。较全A等权理想基准（不计成本）主档总收益超额 {(ens['metrics']['total_return']-bench['metrics']['total_return'])*100:+.2f}个百分点。v2三个单种子主档总收益分别为 {', '.join(pct(btmap[f'transformer_v2_seed_{s}_primary_100k_top12']['metrics']['total_return'],2,True) for s in seeds)}，显示种子离散程度；集成按规则合并三份独立预测，不挑选表现最好的单种子。"); a('')
    a('## 6. 综合判断与局限'); a('')
    concl=[]
    concl.append(f"在本次预先定义的协议下，调参只使用验证集，选择的 {chosen} 在验证集上相对v1基线提升 {(ranked[0]['val_rank_ic']-tune['baseline_reference']['val_rank_ic'])*100:.2f}个百分点；最终三种子留出RankIC均值 {pct(np.mean(test_ics))}，较v1 {pct(v1_test)} 变化 {(np.mean(test_ics)-v1_test)*100:+.2f}个百分点。但三种子Top20相对全池均值超额平均 {pct(np.mean(test_ex))}，较v1的 {pct(v1_ex)} 变化 {(np.mean(test_ex)-v1_ex)*100:+.2f}个百分点；"+('整体排序IC提升并未同步体现在Top20头部超额上，不应把RankIC改善单独表述为选股收益全面提升。' if np.mean(test_ex)<v1_ex else '头部超额均值没有出现与排序IC相反的明显退化，但仍应结合单种子与回测判断。'))
    concl.append(f"独立历史回测中，v2集成主档总收益 {pct(ens['metrics']['total_return'],2,True)}、Sharpe {num(ens['metrics']['sharpe_zero_rf'])}、最大回撤 {pct(ens['metrics']['max_drawdown'],2)}；3×滑点下总收益仍为 {pct(stress['metrics']['total_return'],2,True)}。" )
    if all(x>v1_test for x in test_ics) and ens['metrics']['total_return']>v1main['metrics']['total_return'] and stress['metrics']['total_return']>v1stress['metrics']['total_return']:
        concl.append('本次多种子留出排序、集成主档及滑点压力在历史窗口内均优于v1单种子参考，在本次历史窗口内提供了比v1单种子更一致的正面证据；但这只是对已被历史查看窗口的回测，不能证明配置已经稳定，选择乐观性、单一市场样本与执行成本近似仍限制外推，不能据此保证真实账户或未来表现。')
    elif any(x>v1_test for x in test_ics) or ens['metrics']['total_return']>v1main['metrics']['total_return']:
        concl.append('改进并非在所有指标上一致：应同时参考逐种子留出排序、主档与压力回测，不能只挑选最好看的单点；目前证据不足以声称v2全面或稳健优于v1，更不应外推为未来收益保证。')
    else:
        concl.append('本次调参未能在留出排序和独立回测主档上带来一致改善；应按原结论保留v1作为参考并考虑数据/标签/训练问题，而不能将验证集提升直接等同于泛化提升。')
    for c in concl: a('- '+c)
    a('- **继承的样本和数据限制**：全A约5880只，ST风险警示主要以约5%涨跌停价代理，20%/30%涨跌幅板块与2006–2007早期不可辨；行业为静态快照且部分缺失；统一100股整手近似未覆盖全部科创板/北交所规则。回测只做多、无融资融券，未模拟冲击成本的连续变化、停牌排队和所有极端流动性情形。')
    a('- **统计与评估限制**：3个种子描述初始化敏感性但并非独立市场样本；2024–2026留出期已被之前实验查看，不是未见未来数据；只改变有限超参数、没有滚动重训与嵌套验证；集成回测是研究原型，不是实盘策略或投资建议。'); a('')
    a('## 7. 产物与复现入口'); a('')
    a('- 核心协议与结果：`protocol_tuning.json`、`selection.json`、`protocol_final.json`、`tuning/<候选>/seed_20261230/metrics.json`、`runs/seed_*/metrics.json`。')
    a('- 独立回测：`backtest/summary.json`、`backtest/nav/*.csv`、`backtest/orders/*.csv`；图表 `tuning_val_ic.png`、`final_holdout_rank_ic.png`、`backtest_curve.png`；本报告 `Transformer_v2泛化改进报告_20261230.md` / `.html`；完整性清单 `report_manifest.json`。')
    a('- 代码：`train_transformer_v2.py`（复用v1只读缓存与评估函数）、`select_v2_config.py`（只读验证选优）、`build_v2_protocols.py`、`backtest_v2.py`、`run_job.py`、`make_v2_report.py`。运行环境 `E:\\量化\\stock\\.venv312\\python.exe`（Python 3.12、torch 2.9.1+cu128、2×RTX 4080 SUPER 16GB）。')
    a('- v1原目录 `../transformer` 保持未改；其余全A模型统一报告位于 `../全A模型重建报告_20261230.md`。')
    mdtext='\n'.join(md)+'\n'; mdpath=V2/'Transformer_v2泛化改进报告_20261230.md'; htmlpath=mdpath.with_suffix('.html'); mdpath.write_text(mdtext,encoding='utf-8'); htmlpath.write_text(md_to_html(mdtext),encoding='utf-8')
    inc=[V2/'protocol_tuning.json',V2/'selection.json',V2/'protocol_final.json',V2/'tuning_val_ic.png',V2/'final_holdout_rank_ic.png',V2/'backtest_curve.png',V2/'backtest'/'summary.json',V2/'make_v2_report.py',mdpath,htmlpath]
    for name in names: inc += [V2/'tuning'/name/'seed_20261230'/'metrics.json',V2/'tuning'/name/'seed_20261230'/'training_history.json']
    for s in seeds: inc += [V2/'runs'/f'seed_{s}'/'metrics.json',V2/'runs'/f'seed_{s}'/'training_history.json']
    manifest={'generated_local':datetime.now().astimezone().isoformat(timespec='seconds'),'selected_name':chosen,'checks':checks,'all_checks_passed':all(checks.values()),'files':{str(p.relative_to(V2)).replace('\\','/'):{'sha256':sha(p),'bytes':p.stat().st_size} for p in inc}}
    (V2/'report_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8'); print('REPORT_DONE',mdpath.name,'chars',len(mdtext),'checks',len(checks),'all',all(checks.values())); print(json.dumps({'selected':chosen,'test_ics':test_ics,'ens_total':ens['metrics']['total_return'],'v1_total':v1main['metrics']['total_return'],'stress_total':stress['metrics']['total_return'],'bench_total':bench['metrics']['total_return']},ensure_ascii=False))
if __name__=='__main__': main()