"""Render the local study note after each scheduled review."""
import os
from pathlib import Path
from prepare import HERE, read

TARGET = HERE.parents[3]/'全A实验复核_20261230'/'集成规模与动态资金.md'


def render(out,results,chosen):
    lines = ['# 全 A 集成规模与动态资金实验', '',
             f"更新于 {out['updated']}，已训练 {out['done']} / 256 个正式成员。"]
    if chosen:
        stage = '全部六档' if chosen['all_scales'] else '截至 08:00 已完整通过校验的档位'
        lines.append(f"根据{stage}的 2022 年结果，选用 {chosen['chosen']} 成员进行独立模拟。最高平均 IC 对应 {chosen['highest_ic']} 成员。")
        check = chosen['parity']
        lines.append(f"对 {check['date']} 做独立推理，八个资金档与存档排名相关性的最小值为 {min(check['correlations']):.8f}，各档前 12 名至少重合 {min(check['overlap12'])} 只。")
    elif out.get('eta'):
        lines.append(f"按两张卡各自已完成的平均耗时，估计在 {out['eta']} 完成训练，实际时间取决于早停。")
    lines.extend(['','[打开本机实验看板](http://127.0.0.1:8767/?experiment=tfregime25a-full-a-100k) 后展开“动态资金实验”。原 v2 账户继续运行，候选使用独立模拟账本。'])
    prepared = HERE/'results/readiness_20261230.json'
    if prepared.exists():
        p = read(prepared)
        lines.extend(['', f"12 月 31 日开盘前检查通过。原账户在 {p['frozen_time'][11:19]} 冻结 12 月 30 日收盘信号，权益 {p['capital']:,.2f} 元，初筛 {p['v2_scores']:,} 只。同日用新 {p['preview_scale']} 成员只读试算，通过预算等条件的候选为 {p['preview_candidates']:,} 只。试算未覆盖原信号。"])
    if out.get('shadow'):
        s = out['shadow']
        lines.append(f"独立模拟截至 {s['day']}，净值 {s['nav']:.4f}，权益 {s['equity']:,.2f} 元，持仓 {s['held']} 只。")
        if s['ready']:
            lines.append(f"已冻结次日模拟信号，每个新仓预算上限 {s['budget']:,.2f} 元，可评分且满足预算等初筛条件的证券共 {s['candidates']} 只。")
    else:
        lines.append('等待新模型的独立盘前信号。行情不完整或错过开盘时不补单。')
    lines.extend(['','## 六档比较','',
                  '选型与复核列为横截面排名相关性 RankIC，越高代表预测排序与实际收益排序越一致。后四列为同一笔 10 万元初始资金、相同周入金路径下的累计单位净值收益与最大回撤。回放区间为 2024-01-02 至 2026-11-04，周入金合计 421,591 元，通过增发份额剔除入金影响。',
                  '', '| 成员数 | 2022 选型 | 2023 复核 | 动态收益 | 动态回撤 | 固定 90% 收益 | 固定 90% 回撤 |',
                  '|---:|---:|---:|---:|---:|---:|---:|'])
    for n in out['sizes']:
        r = next((v for v in out['rows'] if v['size']==n),None)
        if not r:
            lines.append(f'| {n} | 待完成 | — | — | — | — | — |')
        else:
            lines.append(f"| {n} | {r['selection']:.6f} | {r['confirmation']:.6f} | {r['net']:.2%} | {r['drawdown']:.2%} | {r['fixed']:.2%} | {r['fixed_drawdown']:.2%} |")
    ctrl = HERE/'results/control.json'
    if ctrl.exists():
        c = read(ctrl)['original']
        lines.extend(['', f"原 v2 按其原始仓位规则，在相同周入金路径上累计收益 {c['net_return']:.2%}、最大回撤 {c['drawdown']:.2%}。比较同一行的两种预算方式，才能单独观察资金分支的效果。"])
    lines.extend(['','## 入金路径敏感性','',
                  '| 成员数 | 不追加 | 不定期追加 | 四条周入金路径的最低收益 | 最高收益 | 最深回撤 |',
                  '|---:|---:|---:|---:|---:|---:|'])
    for n,r in sorted(results.items()):
        h = r['history']
        paths = [h['dynamic']]+h['weekly_extra']
        values = [v['net_return'] for v in paths]
        dd = min(v['drawdown'] for v in paths)
        lines.append(f"| {n} | {h['no_flow']['net_return']:.2%} | {h['sparse']['net_return']:.2%} | {min(values):.2%} | {max(values):.2%} | {dd:.2%} |")
    lines.extend(['','## 构建过程与判断','',
        '1. DeepSeek Harness 的 stock 会话 4146aa93 在 12 月 30 日引用了下载目录的《最近三次对话总结_量化模型实验_20261230.md》。桌面《A股小本金量化策略：近期实验复盘与攻防分工方案_20261225.docx》第 2.1 节记载，主板 tfarch18b 比过单模型与 4、8、16、32、64 成员，锁定 8 成员。tfregime25a 随后复用其预测、训练市场路由。旧方案未通过全部晋级条件。128 和 256 是本次扩展。',
        '2. 全 A 旧训练脚本预设 8 个种子并全部等权使用。已将协议、8 份训练记录与运行清单逐项核对。资金档也有 8 个，网络宽度和各信号日训练抽样上限均为 256，这些参数各自独立。',
        '3. 本轮保留 120 日输入、14 通道、6 层、8 个注意力头、256 宽的 MoE 主干。原资金档共用同一标签，资金辅助头缺少监督。现在股票评分结合 80% 收益排名与 20% 分预算净利润排名，后者用信号日收盘价估算整手机会和交易成本。建仓按每个新仓的预算选择最近档位，实际开盘另查现金、价格、风险、停牌、容量和整手。',
        '4. 独立的 14→32→3 资金分支用 2010–2020 年每年 12 条模拟账户路径训练。账户按三因子排序，按日结算。每个信号日复制相同状态，比较 50%、70%、90% 新仓预算，在新买入持有 20 个交易日的净损益上对亏损加罚 50%。共 5,131 个有效训练状态，2021 年 456 个早停状态。选择第 5 轮。资金分支独立训练，未对 Transformer 主干做账户损益反向传播。该标签使用估算退出成本，无法保证卖出一定成交。',
        '5. 同一批 256 个独立初始化模型按预定顺序取前 N 个，等权平均分档排名。复用原全 A 市场路由作为控制。2010–2020 年训练、2021 年早停、2022 年比较 6,000 与 12,000 元两档的平均 IC、2023 年复核。各段标签成熟后才计入，并避免跨段。将 45 个周信号每 5 个一组，计算相对最高均值的配对差异标准误，取差异不超过一个标准误的最小规模。样本有限，这条规则偏向节省推理成本，不代表数学最优。',
        '6. 2024–2026 年历史多次用于研究，不能当作独立实盘验证。日线模拟收盘后按下一交易日开盘价及全天成交约束核算，无券商下单。ST 识别沿用历史代理，停牌、退市和真实滑点仍可能产生差异。'])
    audit = HERE/'results/audit.json'
    if audit.exists():
        a = read(audit)
        lines.extend(['', f"在 138 个历史信号日的 6,000 元档上，原 8 成员两两排名相关性平均 {a['v2']['mean_spearman']:.4f}，新 8 成员为 {a['new8']['mean_spearman']:.4f}。每对成员前 12 名平均重合 {a['v2']['top12_mean_common']:.2f} 和 {a['new8']['top12_mean_common']:.2f} 只。大部分股票的排名相似，前排仍有明显分歧。优先评估预算和组合决策，当前没有直接支持加深网络的对照证据。"])
    lines.extend(['','## 复现与运行','',f'实验目录为 `{HERE}`。协议见 protocol.json，成员记录见 runs，分档结果在 results，选型完成后写 selected.json，独立模拟盘见 shadow.json。可用项目的 .venv312 解释器运行 `python -B -m unittest test_study`。Windows 计划任务按当前用户登录会话执行，重启后需登录，关机、休眠会延迟任务。'])
    TARGET.parent.mkdir(exist_ok=True)
    tmp = TARGET.with_suffix(f'.{os.getpid()}.tmp')
    tmp.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    tmp.replace(TARGET)
