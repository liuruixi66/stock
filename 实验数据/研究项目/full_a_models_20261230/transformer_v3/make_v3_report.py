#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Generate the Chinese Transformer v3 anti-overfitting report, figures and artifact manifest from frozen outputs."""
from __future__ import annotations
import hashlib, html, json, re
from datetime import datetime
from pathlib import Path
import numpy as np, pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
V3=Path(__file__).resolve().parent; ROOT=V3.parent; V1=ROOT/'transformer'; V2=ROOT/'transformer_v2'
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
    return '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>全A Transformer v3 防过拟合报告</title><style>'+css+'</style></head><body>'+body+'</body></html>'
def main():
    pt=load(V3/'protocol_tuning.json'); sel=load(V3/'selection.json'); pf=load(V3/'protocol_final.json')
    tsha=sha(V3/'protocol_tuning.json'); fsha=sha(V3/'protocol_final.json'); ssha=sha(V3/'selection.json')
    checks={}
    checks['selection_matches_protocol']=sel['tuning_protocol_sha256']==tsha and sel['validation_only'] is True and sel['selection_uses_holdout'] is False
    checks['final_binds_tuning_and_selection']=pf['protocol_tuning_sha256']==tsha and pf['selection_sha256']==ssha and sel['selected_name']==pf['selected_name']
    names=list(pt['candidate_model_training_configs']); tune={}
    for name in names:
        d=V3/'tuning'/name/f"seed_{pt['tuning_seed']}"; m=load(d/'metrics.json'); h=load(d/'training_history.json'); hist=h['history']; best=[e for e in hist if e['epoch']==m['best_epoch']]; assert len(best)==1
        checks[f'tuning_{name}']=all([m['status']=='completed',m['smoke'] is False,m['validation_only'] is True,m['holdout_loaded'] is False,m['protocol_sha256']==tsha,sha(d/'best.pt')==m['best_checkpoint_sha256'],sha(d/'training_history.json')==m['training_history_sha256'],sha(d/'predictions_validation_weekly.npz')==m['predictions_validation_sha256'],len(hist)==m['epochs_run']])
        tune[name]={'metrics':m,'best':best[0],'candidate':name,'source':'new_v3_tuning','history':hist,'val_rank_ic':m['validation_summary']['rank_ic_mean'],'val_top20_excess_20d':m['validation_summary']['top20_excess_20d_mean'],'val_mse_all20_at_best_epoch':best[0]['val_mse_all20']}
    rp=Path(pt['reference_baseline']['metrics_file']); rm=load(rp); rh=load(rp.parent/'training_history.json'); rb=[e for e in rh['history'] if e['epoch']==rm['best_epoch']][0]
    checks['reference_baseline_hash']=sha(rp)==pt['reference_baseline']['metrics_sha256'] and rm.get('validation_only') is True
    tune['baseline_reference']={'metrics':rm,'best':rb,'candidate':'baseline_reference','source':'existing_v2_validation_only','history':rh['history'],'val_rank_ic':rm['validation_summary']['rank_ic_mean'],'val_top20_excess_20d':rm['validation_summary']['top20_excess_20d_mean'],'val_mse_all20_at_best_epoch':rb['val_mse_all20']}
    names_all=names+['baseline_reference']; assert set(names_all)==set(r['candidate'] for r in sel['ranking']) and len(sel['ranking'])==len(names_all)
    ranked=[tune[r['candidate']] for r in sel['ranking']]; chosen=sel['selected_name']; assert ranked[0]['candidate']==chosen and pf['selected_config']==(pt['base_config'] if chosen=='baseline_reference' else pt['candidate_model_training_configs'][chosen])
    cn={'ema995':'权重指数移动平均EMA','droppath20':'随机深度DropPath 0.20','ema995_droppath20':'EMA+DropPath 0.20','strong_reg':'强正则(dropout .30 / wd .10)','input_noise05':'训练输入高斯噪声σ0.05','rdrop05':'R-Drop一致性λ0.5','label_smooth10':'连续标签平滑ε0.10','baseline_reference':'v2 compact_reg基线（冻结）'}
    seeds=[int(x) for x in pf['seeds']]; finals={}
    for seed in seeds:
        d=V3/'runs'/f'seed_{seed}'; m=load(d/'metrics.json'); h=load(d/'training_history.json'); final_hist=h['history']
        checks[f'final_{seed}']=all([m['status']=='completed',m['smoke'] is False,m['stage']=='final',m['protocol_sha256']==fsha,m['config']==pf['selected_config'],m['seed']==seed,m['monitor_model']==('ema' if m['config'].get('ema_decay') is not None else 'live'),sha(d/'best.pt')==m['best_checkpoint_sha256'],sha(d/'training_history.json')==m['training_history_sha256'],sha(d/'predictions_test_weekly.npz')==m['predictions_test_sha256'],sha(d/'predictions_weekly_trade.npz')==m['predictions_trade_sha256'],len(final_hist)==m['epochs_run'],m.get('holdout_loaded_for_training_or_selection') is False])
        finals[seed]={'metrics':m,'history':final_hist}
    pf2=load(V2/'protocol_final.json'); v2seeds=[int(x) for x in pf2['seeds']]; v2final={}
    for s in v2seeds:
        d=V2/'runs'/f'seed_{s}'; m=load(d/'metrics.json'); v2final[s]=m; checks[f'v2_reference_{s}_intact']=m['stage']=='final' and m['protocol_sha256']==sha(V2/'protocol_final.json')
    vm=load(V1/'runs'/'seed_20261230'/'metrics.json'); checks['v1_reference_intact']=(V1/'backtest'/'summary.json').exists()
    v3_test_ics=[finals[s]['metrics']['test_summary']['rank_ic_mean'] for s in seeds]; v3_test_ex=[finals[s]['metrics']['test_summary']['top20_excess_20d_mean'] for s in seeds]
    v2_test_ics=[v2final[s]['test_summary']['rank_ic_mean'] for s in v2seeds]; v2_test_ex=[v2final[s]['test_summary']['top20_excess_20d_mean'] for s in v2seeds]
    v1_test=vm['test_summary']['rank_ic_mean']; v1_ex=vm['test_summary']['top20_excess_20d_mean']

    disp=lambda n:'v2 compact_reg' if n=='baseline_reference' else n
    fig,ax=plt.subplots(figsize=(12.4,5.4)); cols=['#d95f02' if r['candidate']==chosen else '#7f9fb8' for r in ranked]; bars=ax.bar([disp(r['candidate']) for r in ranked],[r['val_rank_ic']*100 for r in ranked],color=cols)
    for b,r in zip(bars,ranked): ax.text(b.get_x()+b.get_width()/2,b.get_height()+0.12,f"IC {r['val_rank_ic']*100:.2f}%\nJ={100*(r['val_rank_ic']+r['val_top20_excess_20d']):.2f}%",ha='center',fontsize=8.5)
    ax.set_ylim(0,max(r['val_rank_ic'] for r in ranked)*100*1.26); ax.set_ylabel('Mean daily Rank-IC (%)'); ax.set_title('Transformer v3 validation-only anti-overfitting screen (2021-2023; bars sorted by joint score)'); ax.grid(axis='y',alpha=.25); plt.setp(ax.get_xticklabels(),rotation=15,ha='right'); fig.tight_layout(); fig.savefig(V3/'tuning_val_ic.png',dpi=160); plt.close(fig)
    fig,(ax1,ax2)=plt.subplots(1,2,figsize=(12.8,4.8)); selh=tune[chosen]['history']; ax1.plot([e['epoch'] for e in selh],[e.get('train_mse_data',e['train_loss']) for e in selh],marker='o',ms=3,color='#0b5fa5',label='v3 selected: training data MSE'); ax2.plot([e['epoch'] for e in selh],[e['val_rank_ic']*100 for e in selh],marker='o',ms=3,color='#0b5fa5',label='v3 selected: monitored validation RankIC')
    ax1.plot([e['epoch'] for e in rh['history']],[e.get('train_mse_data',e['train_loss']) for e in rh['history']],marker='s',ms=3,color='#d95f02',label='v2 compact_reg baseline: train MSE'); ax2.plot([e['epoch'] for e in rh['history']],[e['val_rank_ic']*100 for e in rh['history']],marker='s',ms=3,color='#d95f02',label='v2 compact_reg baseline: validation RankIC'); ax1.axvline(tune[chosen]['metrics']['best_epoch'],color='#0b5fa5',ls='--',alpha=.4); ax2.axvline(tune[chosen]['metrics']['best_epoch'],color='#0b5fa5',ls='--',alpha=.4,label='selected best epoch'); ax1.set_xlabel('Epoch'); ax1.set_ylabel('Training data MSE'); ax2.set_xlabel('Epoch'); ax2.set_ylabel('Mean daily Rank-IC (%)'); ax1.grid(alpha=.2); ax2.grid(alpha=.2); ax1.legend(fontsize=8); ax2.legend(fontsize=8); fig.suptitle('Same tuning seed 20261230: optimization loss vs monitored validation RankIC'); fig.tight_layout(); fig.savefig(V3/'regularization_history.png',dpi=160); plt.close(fig)
    fig,ax=plt.subplots(figsize=(10.5,5.0)); labs=['v1 single seed']+[f'v2 seed {s}' for s in v2seeds]+[f'v3 seed {s}' for s in seeds]; vals=[v1_test*100]+[x*100 for x in v2_test_ics]+[x*100 for x in v3_test_ics]; cols=['#7b4fa0']+['#e08a2e']*3+['#1f77b4']*3; bars=ax.bar(labs,vals,color=cols)
    for b,v in zip(bars,vals): ax.text(b.get_x()+b.get_width()/2,v+0.15,f'{v:.2f}%',ha='center',fontsize=9)
    ax.axhline(np.mean(v3_test_ics)*100,color='#1f77b4',ls='--',lw=1,alpha=.65); ax.axhline(np.mean(v2_test_ics)*100,color='#e08a2e',ls=':',lw=1,alpha=.8); ax.set_ylim(0,max(vals)*1.22); ax.set_ylabel('Mean daily Rank-IC (%)'); ax.set_title('Full-A Transformer holdout Rank-IC: v1, v2 reference, and v3 final seeds'); ax.grid(axis='y',alpha=.25); plt.setp(ax.get_xticklabels(),rotation=18,ha='right'); fig.tight_layout(); fig.savefig(V3/'final_holdout_rank_ic.png',dpi=160); plt.close(fig)
    bt=load(V3/'backtest'/'summary.json'); btmap={r['name']:r for r in bt['strategies']}; bt2=load(V2/'backtest'/'summary.json'); bt2map={r['name']:r for r in bt2['strategies']}; v1bt=load(V1/'backtest'/'summary.json'); v1map={r['name']:r for r in v1bt['strategies']}
    ens=btmap['transformer_v3_ensemble_primary_100k_top12']; stress=btmap['transformer_v3_ensemble_stress_3x_slippage_primary']; b10=btmap['transformer_v3_ensemble_sensitivity_10k_top5']; b200=btmap['transformer_v3_ensemble_sensitivity_200k_top20']; v2ens=bt2map['transformer_v2_ensemble_primary_100k_top12']; v2stress=bt2map['transformer_v2_ensemble_stress_3x_slippage_primary']; v1main=v1map['transformer_seed_20261230_primary_100k_top12']; v1stress=v1map['transformer_stress_3x_slippage_primary']; bench_raw=bt['benchmark_ideal_equal_weight']; bench={'metrics':bench_raw['metrics']['metrics'],'nav_csv':bench_raw['nav_csv']}
    checks['backtest_protocol']=bt['protocol_sha256']==fsha and len(btmap)==7 and all(r['ledger_validation']['passed'] is True for r in bt['strategies'])
    checks['v1_v2_reference_backtests_intact']=all(r['ledger_validation']['passed'] is True for r in v1bt['strategies']+bt2['strategies'])
    assert all(checks.values()), [k for k,v in checks.items() if not v]
    fig,ax=plt.subplots(figsize=(12.4,5.7))
    for seed in seeds:
        d=pd.read_csv(btmap[f'transformer_v3_seed_{seed}_primary_100k_top12']['nav_csv']); ax.plot(pd.to_datetime(d['date'].astype(str)),d['unit_nav'],color='#8fb3c9',lw=.9,alpha=.55,label='v3 individual seeds (100k/top12)' if seed==seeds[0] else None)
    for rec,color,lw,ls,label in [(ens,'#0b5fa5',2.5,'-','v3 3-seed ensemble primary (after costs)'),(stress,'#d97706',2.0,'--','v3 ensemble, 3x slippage stress'),(v2ens,'#b23a3a',1.6,'-.','v2 3-seed ensemble primary (after costs)'),(v1main,'#7b3fa0',1.5,':','v1 single-seed primary (after costs)'),({'nav_csv':bench['nav_csv']},'#555555',1.5,'--','full-A equal-weight ideal (gross, zero costs)')]:
        d=pd.read_csv(rec['nav_csv']); ax.plot(pd.to_datetime(d['date'].astype(str)),d['unit_nav'],color=color,lw=lw,ls=ls,label=label)
    ax.set_ylabel('NAV per 1 CNY initially invested'); ax.set_title('Full-A Transformer v3 - historical replay 2024-01-02 to 2026-11-04'); ax.grid(alpha=.2); ax.legend(fontsize=8.5,loc='upper left'); fig.tight_layout(); fig.savefig(V3/'backtest_curve.png',dpi=160); plt.close(fig)

    md=[]; a=md.append
    a('# 全A股 Transformer v3 防过拟合实验报告'); a(''); a('**实验日期：2026-12-30（Asia/Shanghai）｜数据集：全A 5,880只×50因子×60交易日｜范围：独立v3正则消融，v1/v2与旧模型全部保留。**'); a('')
    a('## 摘要'); a('')
    if chosen=='baseline_reference': a(f"- 按预注册验证联合分数，7个新防过拟合候选均未超过冻结的v2 compact_reg基线，因此v3最终方案回到基线配置，并用3个新种子重新训练。基线验证RankIC **{pct(ranked[0]['val_rank_ic'])}**、Top20超额 **{pct(ranked[0]['val_top20_excess_20d'])}**、联合分数 **{pct(ranked[0]['val_joint_score'] if 'val_joint_score' in ranked[0] else ranked[0]['val_rank_ic']+ranked[0]['val_top20_excess_20d'])}**。")
    else: a(f"- 按预注册联合分数（验证RankIC + Top20相对池均值超额）从7个候选及冻结基线中选出 **{chosen}（{cn[chosen]}）**：验证RankIC **{pct(ranked[0]['val_rank_ic'])}**、Top20超额 **{pct(ranked[0]['val_top20_excess_20d'])}**、联合分数 **{pct(ranked[0]['val_rank_ic']+ranked[0]['val_top20_excess_20d'])}**；基线为 {pct(tune['baseline_reference']['val_rank_ic'])} / {pct(tune['baseline_reference']['val_top20_excess_20d'])}。")
    a(f"- 使用3个新种子 {', '.join(map(str,seeds))} 从头训练，最优轮 {', '.join(str(finals[s]['metrics']['best_epoch']) for s in seeds)}，运行轮 {', '.join(str(finals[s]['metrics']['epochs_run']) for s in seeds)}。留出平均日RankIC为 **{', '.join(pct(x) for x in v3_test_ics)}**，均值 **{pct(np.mean(v3_test_ics))}**；v2三种子均值 {pct(np.mean(v2_test_ics))}，v1单种子 {pct(v1_test)}。")
    a(f"- 留出Top20相对全池均值超额：v3三种子 {', '.join(pct(x) for x in v3_test_ex)}，均值 **{pct(np.mean(v3_test_ex))}**；v2三种子均值 {pct(np.mean(v2_test_ex))}，v1单种子 {pct(v1_ex)}。")
    a(f"- 独立账本历史回测：v3集成主档（10万元/Top12）扣费总收益 **{pct(ens['metrics']['total_return'],2,True)}**、年化 {pct(ens['metrics']['annual_return'])}、Sharpe {num(ens['metrics']['sharpe_zero_rf'])}、最大回撤 {pct(ens['metrics']['max_drawdown'],2)}；v2集成主档为 {pct(v2ens['metrics']['total_return'],2,True)} / Sharpe {num(v2ens['metrics']['sharpe_zero_rf'])} / 回撤 {pct(v2ens['metrics']['max_drawdown'],2)}，v1单种子主档为 {pct(v1main['metrics']['total_return'],2,True)} / {num(v1main['metrics']['sharpe_zero_rf'])} / {pct(v1main['metrics']['max_drawdown'],2)}。")
    a(f"- 3×滑点压力总收益 **{pct(stress['metrics']['total_return'],2,True)}**（v2 {pct(v2stress['metrics']['total_return'],2,True)}、v1 {pct(v1stress['metrics']['total_return'],2,True)}）；零成本全A等权理想基准为 {pct(bench['metrics']['total_return'],2,True)}。全部7个v3策略账本校验通过。**历史复测不能保证未来收益。**"); a('')
    a('## 1. 为什么继续做v3'); a('')
    a('v2只用验证集把compact_reg验证RankIC从v1的7.75%提高到11.79%，三种子留出RankIC升至11.11%，但留出Top20超额仅0.83%，明显低于v1的2.06%，集成主档收益+20.35%也低于基准。它暴露了两个问题：整体排序相关提升未必转化为头部选股收益；单看验证RankIC选方案可能继续误导。因此v3仍只用验证集，但把头部超额纳入预注册联合分数，并直接测试主流大模型常用的防过拟合手段，最后照旧用独立留出与账本回测判定。'); a('')
    a('## 2. 预注册防过拟合组件与候选'); a('')
    a('- **EMA权重平均**：每次AdamW更新后维护模型状态指数滑动平均，遵循Timm式衰减预热 min(0.995,(1+step)/(10+step))；启用时只用EMA权重做验证/选轮/导出，减少单个批次的权重噪声。')
    a('- **随机深度DropPath**：4层Transformer残差块训练时按样本独立丢弃整块残差并缩放保留项，最大丢弃率0.20线性递增；评估恒等。它与已有注意力/嵌入dropout互补。')
    a('- **R-Drop一致性**：同批输入经两次独立dropout前向；损失=0.5·MSE(p1,y)+0.5·MSE(p2,y)+0.5·MSE(p1,p2)，鼓励预测对随机子网络扰动稳定。')
    a('- **强正则**：使用已有但更强的dropout0.30、AdamW权重衰减0.10，观察是否在compact_reg的0.25/0.05上继续受益。')
    a('- **输入高斯噪声**：训练时对标准化因子窗口加σ=0.05零均值白噪声，增强小扰动鲁棒性；验证不加噪。')
    a('- **连续标签平滑**：训练目标 y_smooth=(1-ε)y+ε·训练集按horizon均值，ε=0.10；降低极端收益标签的主导，验证仍用原始标签。')
    a('- 保留既有dropout、权重衰减、梯度裁剪1.0、ReduceLROnPlateau、早停耐心6轮/最小改善0.0005、最佳检查点恢复。所有候选仅改变上述预声明正则字段，数据、架构、优化器基础配置、MSE目标与评估不变。'); a('')
    a('| 候选 | 含义 | ema_decay | drop_path_max | feature_noise_std | label_shrink | consistency_weight | dropout | weight_decay |'); a('|---|---|---:|---:|---:|---:|---:|---:|---:|')
    allcf=dict(pt['candidate_model_training_configs']); allcf['baseline_reference']=pt['base_config']
    for name in names_all:
        c=allcf[name]; a(f"| `{disp(name)}` | {cn[name]} | {c.get('ema_decay')} | {c.get('drop_path_max')} | {c.get('feature_noise_std')} | {c.get('label_shrink')} | {c.get('consistency_weight')} | {c['dropout']} | {c['weight_decay']} |")
    a(''); a(f"基础架构：d_model={pt['base_config']['d_model']}，nhead={pt['base_config']['nhead']}，layers={pt['base_config']['num_encoder_layers']}，dim_feedforward={pt['base_config']['dim_feedforward']}，lr={pt['base_config']['lr']}，共3,974,676可训练参数。"); a('')
    a('## 3. 冻结协议与防泄漏边界'); a('')
    a('- 沿用v1/v2同一只读float16缓存与时间切分：训练603,341个样本-日期对、验证460,096个样本/142个周度成熟信号，留出597,215个样本/133个成熟信号。输入缺失保留在缓存中，gather窗口时临时填0。标签与数据文件SHA在训练前逐项校验。')
    a('- 7候选共用调参种子20261230；tuning阶段`validation_only=True`、`holdout_loaded=False`且metrics不允许出现留出字段；选优脚本仅打开验证产物。选择指标为`validation_joint_score = val_rank_ic_mean + val_top20_excess_20d_mean`，降序、平手取最佳轮次val_mse较低者；相对v2只看IC，意图是避免完全忽视头部收益。')
    a('- 选中并写定`protocol_final.json`后，用3个全新种子20270103/20270104/20270105从头训练；阈值与早停只看训练内验证集并恢复最佳权重。集成沿用每日期横截面z-score后等权平均。')
    a('- 回测复用独立全A账本引擎，主档10万元/Top12/单只20%上限，佣金0.015%最低5元、卖出印花税0.1%、基准滑点0.1%、参与率1%；3×滑点压力及10k/Top5、200k/Top20敏感性。'); a('')
    a('> 重要限制：2024–2026留出窗口已在此前实验中查看，不是全新未来样本；7候选+基线在同一验证集上比较并用于早停，存在选择乐观偏差；验证集联合分数只是对齐目标的筛选工具，不能保证留出或回测改善。'); a('')

    a('## 4. 验证集消融结果（2021–2023，142个周度成熟信号）'); a('')
    a('| 按联合分数排名 | 候选 | 含义 | 验证RankIC | Top20相对池均值超额 | 联合分数 | 最佳轮/运行轮 | 验证MSE |'); a('|---:|---|---|---:|---:|---:|---:|---:|')
    for rk,r in enumerate(ranked,1): a(f"| {rk} | `{disp(r['candidate'])}` | {cn[r['candidate']]} | {pct(r['val_rank_ic'])} | {pct(r['val_top20_excess_20d'])} | {pct(r['val_rank_ic']+r['val_top20_excess_20d'])} | {r['metrics']['best_epoch']} / {r['metrics']['epochs_run']} | {r['val_mse_all20_at_best_epoch']:.6f} |")
    a(''); a('![验证集防过拟合消融：柱高为验证RankIC，按选择指标联合分数排序](tuning_val_ic.png)'); a('')
    a('![同种子训练损失与验证RankIC：选中方案与v2 compact_reg基线](regularization_history.png)'); a('')
    if chosen=='baseline_reference': a('没有新增正则候选超过冻结v2 compact_reg的联合分数；在预注册规则下只能回退基线配置，不能为了得到“新机制有效”而改选其他候选。下图展示最终三种子重新训练后的留出指标。')
    else: a(f"按预注册联合分数选中 **{chosen}（{cn[chosen]}）**。它的验证RankIC较v2 compact_reg基线变化 {(ranked[0]['val_rank_ic']-tune['baseline_reference']['val_rank_ic'])*100:+.2f}个百分点，Top20超额变化 {(ranked[0]['val_top20_excess_20d']-tune['baseline_reference']['val_top20_excess_20d'])*100:+.2f}个百分点，联合分数变化 {((ranked[0]['val_rank_ic']+ranked[0]['val_top20_excess_20d'])-(tune['baseline_reference']['val_rank_ic']+tune['baseline_reference']['val_top20_excess_20d']))*100:+.2f}个百分点。")
    a('验证集同时用于早停、学习率调度和候选排序，因此以上提升含选择乐观性，不能代替留出检验。逐轮图右轴是监控模型（EMA候选为EMA权重，其余为实时权重）；左轴为训练数据项的MSE（RDrop不含一致性惩罚项），仅用于观察优化与监控指标是否背离。'); a('')
    a('## 5. 新种子最终留出评估'); a('')
    a('| 模型/随机种子 | 最佳轮/运行轮 | 验证RankIC | 留出RankIC | 留出Top20超额 | 留出候选数均值 |'); a('|---|---:|---:|---:|---:|---:|')
    a(f"| v1 单种子 20261230（历史参考） | {vm['best_epoch']} / {vm['epochs_run']} | {pct(vm['validation_summary']['rank_ic_mean'])} | {pct(v1_test)} | {pct(v1_ex)} | {vm['test_summary']['candidate_count_mean']:.1f} |")
    for s in v2seeds:
        m=v2final[s]; t=m['test_summary']; a(f"| v2 seed {s}（历史参考） | {m['best_epoch']} / {m['epochs_run']} | {pct(m['validation_summary']['rank_ic_mean'])} | {pct(t['rank_ic_mean'])} | {pct(t['top20_excess_20d_mean'])} | {t['candidate_count_mean']:.1f} |")
    for s in seeds:
        m=finals[s]['metrics']; t=m['test_summary']; a(f"| v3 seed {s} | {m['best_epoch']} / {m['epochs_run']} | {pct(m['validation_summary']['rank_ic_mean'])} | {pct(t['rank_ic_mean'])} | {pct(t['top20_excess_20d_mean'])} | {t['candidate_count_mean']:.1f} |")
    a(f"| **v3 三种子均值（不是集成IC）** | — | — | **{pct(np.mean(v3_test_ics))}** | **{pct(np.mean(v3_test_ex))}** | — |"); a(''); a('![留出期RankIC：v1、v2与v3三种子](final_holdout_rank_ic.png)'); a('')
    a(f"v3种子间留出RankIC极差 {(max(v3_test_ics)-min(v3_test_ics))*100:.2f}个百分点。相对v2三种子均值，v3留出RankIC变化 {(np.mean(v3_test_ics)-np.mean(v2_test_ics))*100:+.2f}个百分点，Top20超额变化 {(np.mean(v3_test_ex)-np.mean(v2_test_ex))*100:+.2f}个百分点；相对v1单种子分别为 {(np.mean(v3_test_ics)-v1_test)*100:+.2f}与 {(np.mean(v3_test_ex)-v1_ex)*100:+.2f}个百分点。"); a('')
    a('## 6. 独立账本历史回测（2024-01-02 至 2026-11-04）'); a('')
    a(f"费率与约束见第3节。v3每个策略保存逐日净值与订单并用独立账本函数重放校验，**{sum(r['ledger_validation']['passed'] is True for r in bt['strategies'])}/{len(bt['strategies'])}通过**。v2与v1参考历史账本也重新核对完整性。"); a('')
    a('| 策略 | 总收益 | 年化收益 | Sharpe(0rf) | 最大回撤 | 订单数 | 独立校验 |'); a('|---|---:|---:|---:|---:|---:|---|')
    def br(label,r):
        x=r['metrics']; return f"| {label} | {pct(x['total_return'],2,True)} | {pct(x['annual_return'],2,True)} | {num(x['sharpe_zero_rf'])} | {pct(x['max_drawdown'],2)} | {int(r['costs']['orders'])} | {('基准（非账本）' if 'ledger_validation' not in r else ('通过' if r.get('ledger_validation',{}).get('passed') is True else '失败'))} |"
    a(br('**v3 三种子集成主档（100k/Top12）**',ens)); a(br('v3 三种子集成压力（3×滑点）',stress)); a(br('v3 三种子集成敏感性（10k/Top5）',b10)); a(br('v3 三种子集成敏感性（200k/Top20）',b200))
    for s in seeds: a(br(f'v3 单种子 {s} 主档（100k/Top12）',btmap[f'transformer_v3_seed_{s}_primary_100k_top12']))
    a(br('v2 三种子集成主档（历史参考）',v2ens)); a(br('v2 三种子集成压力（历史参考）',v2stress)); a(br('v1 单种子主档（历史参考）',v1main)); a(br('v1 单种子3×滑点（历史参考）',v1stress)); a(br('全A等权零成本理想基准（非可交易）',{**bench,'costs':{'orders':0}}))
    a(''); a('![历史净值：v3集成、压力、v2/v1参考与全A等权基准](backtest_curve.png)'); a('')
    a(f"v3集成主档总收益较v2集成变化 {(ens['metrics']['total_return']-v2ens['metrics']['total_return'])*100:+.2f}个百分点，较v1单种子变化 {(ens['metrics']['total_return']-v1main['metrics']['total_return'])*100:+.2f}个百分点；Sharpe较v2变化 {ens['metrics']['sharpe_zero_rf']-v2ens['metrics']['sharpe_zero_rf']:+.3f}，最大回撤较v2变化 {(ens['metrics']['max_drawdown']-v2ens['metrics']['max_drawdown'])*100:+.2f}个百分点。3×滑点下v3总收益 {pct(stress['metrics']['total_return'],2,True)}、Sharpe {num(stress['metrics']['sharpe_zero_rf'])}。"); a('')

    a('## 7. 综合判断与局限'); a('')
    concl=[]
    if chosen=='baseline_reference': concl.append(f"验证集上7个预注册防过拟合候选均未超过v2 compact_reg基线；按规则保留其配置并以新种子重训。此次留出RankIC均值 {pct(np.mean(v3_test_ics))}，Top20超额均值 {pct(np.mean(v3_test_ex))}，不应把选择失败或新种子的差异当成新机制有效。")
    else: concl.append(f"仅验证集筛选中，{chosen}以预注册联合分数胜出：验证RankIC {pct(ranked[0]['val_rank_ic'])}、Top20超额 {pct(ranked[0]['val_top20_excess_20d'])}。但三种子留出RankIC均值 {pct(np.mean(v3_test_ics))}、Top20超额均值 {pct(np.mean(v3_test_ex))} 才是独立窗口证据，选择乐观性不能忽视。")
    ic_better=float(np.mean(v3_test_ics))>float(np.mean(v2_test_ics)); ex_better=float(np.mean(v3_test_ex))>float(np.mean(v2_test_ex)); main_better=float(ens['metrics']['total_return'])>float(v2ens['metrics']['total_return']); v1_beat=float(np.mean(v3_test_ics))>float(v1_test) and float(np.mean(v3_test_ex))>float(v1_ex) and float(ens['metrics']['total_return'])>float(v1main['metrics']['total_return']) and float(stress['metrics']['total_return'])>float(v1stress['metrics']['total_return'])
    if ic_better and ex_better and main_better: concl.append('在本轮历史窗口中，v3留出整体RankIC、Top20头部超额和集成主档总收益均高于v2参考，提供了相对于v2的一致改善线索；但是否稳健仍需滚动样本外与独立未来数据，且应同时核对Sharpe、回撤、成本压力及单种子分散度，不能据此直接实盘。')
    else: concl.append(f"相对v2参考，v3平均留出RankIC{'提高' if ic_better else '未提高'}、Top20超额{'提高' if ex_better else '未提高'}、集成主档总收益{'提高' if main_better else '未提高'}，改善不一致；不能只挑一个正面指标声称整体更好。若验证提升未转化为留出头部与回测，应如实保留更强的历史参考并检查标签、样本权重、组合构建及成本，而不是继续在同一验证集上挑超参数。")
    concl.append(('v3在留出整体IC、Top20超额、主档与压力回测上均超过v1参考，但v1是单种子、v3是三种子集成且窗口已被历史查看，比较不是同统计功效的前瞻试验。' if v1_beat else '相对v1单种子，v3在本轮历史窗口并未在留出整体IC、头部超额、主档与压力回测四项上全部超过；v1仍是需要并列展示的强历史参考。'))
    for c in concl: a('- '+c)
    a('- **机制解释限制**：7个候选只做单种子筛选；候选间同时改变多个强度时不能把差异唯一归因于某一数学项。EMA/DropPath/R-Drop等降低训练方差并不保证提高收益；强正则也可能欠拟合。没有进行大规模超参数网格或按留出结果反调参。')
    a('- **继承的数据限制**：全A约5880只，ST风险警示主要以约5%涨跌停价代理，20%/30%涨跌幅板块与2006–2007早期不可辨；行业为静态快照且部分缺失；统一100股整手近似未覆盖全部科创板/北交所规则。回测只做多、无融资融券，未模拟冲击成本连续变化、停牌排队和所有极端流动性情形。')
    a('- **统计与样本限制**：3个种子只描述初始化敏感性，不是独立市场样本；2024–2026留出已被之前实验查看，不是未见未来数据；没有滚动重训与嵌套验证；研究原型不是实盘策略或投资建议。'); a('')
    a('## 8. 产物与复现入口'); a('')
    a('- 协议与选择：`protocol_tuning.json`、`selection.json`、`protocol_final.json`；验证消融 `tuning/<候选>/seed_20261230/metrics.json` 与训练历史；最终三种子 `runs/seed_*/metrics.json` 与训练历史。')
    a('- 独立回测：`backtest/summary.json`、`backtest/nav/*.csv`、`backtest/orders/*.csv`；图表 `tuning_val_ic.png`、`regularization_history.png`、`final_holdout_rank_ic.png`、`backtest_curve.png`；本报告 `Transformer_v3防过拟合报告_20261230.md` / `.html`；完整性清单 `report_manifest.json`。')
    a('- 代码：`anti_overfit.py`（防过拟合组件）、`train_transformer_v3.py`（复用v1只读缓存和评估函数）、`select_v3_config.py`、`build_v3_protocols.py`、`backtest_v3.py`、`run_job.py`、`make_v3_report.py`。运行环境 `E:\\量化\\stock\\.venv312\\python.exe`（Python 3.12、torch 2.9.1+cu128、2×RTX 4080 SUPER 16GB）。')
    a('- v1目录 `../transformer` 与v2目录 `../transformer_v2` 保持原结果；v3仅写入 `../transformer_v3`。'); a('')
    mdtext='\n'.join(md)+'\n'; mdpath=V3/'Transformer_v3防过拟合报告_20261230.md'; htmlpath=mdpath.with_suffix('.html'); mdtext=mdtext.replace('§',chr(96)); mdpath.write_text(mdtext,encoding='utf-8'); htmlpath.write_text(md_to_html(mdtext),encoding='utf-8')
    inc=[V3/'protocol_tuning.json',V3/'selection.json',V3/'protocol_final.json',V3/'tuning_val_ic.png',V3/'regularization_history.png',V3/'final_holdout_rank_ic.png',V3/'backtest_curve.png',V3/'backtest'/'summary.json',V3/'anti_overfit.py',V3/'train_transformer_v3.py',V3/'select_v3_config.py',V3/'build_v3_protocols.py',V3/'backtest_v3.py',V3/'make_v3_report.py',mdpath,htmlpath]
    for name in names: inc += [V3/'tuning'/name/'seed_20261230'/'metrics.json',V3/'tuning'/name/'seed_20261230'/'training_history.json']
    for s in seeds: inc += [V3/'runs'/f'seed_{s}'/'metrics.json',V3/'runs'/f'seed_{s}'/'training_history.json']
    manifest={'generated_local':datetime.now().astimezone().isoformat(timespec='seconds'),'selected_name':chosen,'checks':checks,'all_checks_passed':all(checks.values()),'files':{str(p.relative_to(V3)).replace('\\','/'):{'sha256':sha(p),'bytes':p.stat().st_size} for p in inc}}
    (V3/'report_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8'); print('REPORT_DONE',mdpath.name,'chars',len(mdtext),'checks',len(checks),'all',all(checks.values())); print(json.dumps({'selected':chosen,'v3_test_ics':v3_test_ics,'v3_test_excess':v3_test_ex,'v3_ensemble_total':ens['metrics']['total_return'],'v3_stress_total':stress['metrics']['total_return']},ensure_ascii=False))
if __name__=='__main__': main()
