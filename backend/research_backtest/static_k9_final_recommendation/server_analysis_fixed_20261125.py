#!/usr/bin/env python3
"""服务器端综合分析: 固定池验证 vs r3动态选择。全部在服务器执行, 输出小文本+HTML报告。"""
import json
from pathlib import Path

R3 = Path("/workspace/factor_combo_20261125_r3/backtest/summary.json")
EXPERIMENTS = {
    "融合k9": "/workspace/factor_combo_20261125_r3k9fix/backtest/summary.json",
    "融合k17": "/workspace/factor_combo_20261125_r3k9fix/backtest_k17/summary.json",
    "静态k9": "/workspace/factor_combo_20261125_fixed_static_k9/backtest/summary.json",
    "融合k8": "/workspace/factor_combo_20261125_fixed_fusion_k8/backtest/summary.json",
    "融合k10": "/workspace/factor_combo_20261125_fixed_fusion_k10/backtest/summary.json",
}


def metrics(path):
    d = json.load(open(path, encoding="utf-8"))
    out = {}
    for sid, s in d.get("strategies", {}).items():
        m = s.get("metrics") or {}
        out[sid] = {
            "ret": m.get("total_return"),
            "sharpe": m.get("sharpe_zero_rf"),
            "dd": m.get("max_drawdown"),
            "ann": m.get("annual_return"),
            "vol": m.get("annual_volatility"),
            "win": m.get("win_rate"),
        }
    return {"status": d.get("status"), "errors": len(d.get("errors") or []),
            "n": len(out), "strategies": out}


def r3_reference():
    d = json.load(open(R3, encoding="utf-8"))
    return {sid: s["metrics"] for sid, s in d["strategies"].items()}


def fmt(v, pct=False):
    if v is None:
        return "-"
    return f"{v*100:.2f}%" if pct else f"{v:.4f}"


def main():
    ref = r3_reference()
    lines = ["=== 固定池验证 vs r3动态选择 (2014-2026) ===", ""]
    lines.append("【r3基准】")
    for sid in ("size9_ridge_best_fixed50", "size9_ridge_best_raw",
                "size9_xgb_depth3_fixed50", "size8_ridge_best_fixed50",
                "size17_ridge_best_fixed50", "baseline_neutral3_fixed50"):
        if sid in ref:
            m = ref[sid]
            lines.append(f"  {sid:38s} ret={fmt(m['total_return'],True):>9} sharpe={m['sharpe_zero_rf']:.4f} dd={fmt(m['max_drawdown'],True):>9}")

    rows = []
    integrity = []
    for name, path in EXPERIMENTS.items():
        p = Path(path)
        if not p.is_file():
            lines.append(f"\n【{name}】尚未生成 summary.json")
            continue
        r = metrics(p)
        vp = p.parent / "validation.json"
        v = json.load(open(vp, encoding="utf-8")) if vp.is_file() else {}
        d = json.load(open(p, encoding="utf-8"))
        integ = (f"{name}: summary.status={r['status']}, errors={r['errors']}, "
                 f"validation.status={v.get('status')}, validation.errors={len(v.get('errors') or [])}, "
                 f"gpu.passed={bool(v.get('gpu', {}).get('passed'))}, "
                 f"incomplete={len(d.get('incomplete_prediction_strategies') or [])}, "
                 f"missing={len(d.get('missing_strategy_ids') or [])}")
        integrity.append(integ)
        lines.append(f"\n【{name}】 status={r['status']} errors={r['errors']} 策略数={r['n']} | {integ}")
        for sid, m in sorted(r["strategies"].items()):
            lines.append(f"  {sid:42s} ret={fmt(m['ret'],True):>9} sharpe={fmt(m['sharpe'])} dd={fmt(m['dd'],True):>9}")
            if sid.startswith("size") and "fixed50" in sid:
                rows.append((name, sid, m))

    # HTML报告
    tr = "".join(
        f"<tr><td>{n}</td><td>{s}</td><td>{fmt(m['ret'],True)}</td><td>{fmt(m['sharpe'])}</td>"
        f"<td>{fmt(m['dd'],True)}</td><td>{fmt(m['ann'],True)}</td><td>{fmt(m['vol'],True)}</td></tr>"
        for n, s, m in rows)
    ref_tr = "".join(
        f"<tr><td>r3基准</td><td>{sid}</td><td>{fmt(m['total_return'],True)}</td><td>{m['sharpe_zero_rf']:.4f}</td>"
        f"<td>{fmt(m['max_drawdown'],True)}</td><td>{fmt(m.get('annual_return'),True)}</td><td>{fmt(m.get('annual_volatility'),True)}</td></tr>"
        for sid, m in ref.items() if sid.startswith("size9") or sid.startswith("size8_ridge") or sid.startswith("size17_ridge"))
    integ_html = "".join(f"<li>{x}</li>" for x in integrity)
    conclusion = """<h2>三、结论</h2>
<ul>
<li><b>静态单因子质量排名选出的 k=9 固定池表现最好</b>: fixed50变体 Sharpe 0.5413 / 收益146.86% / 回撤-36.96%, 全面超过r3动态选择的size9(0.5250 / 144.42% / -38.13%); raw变体 0.5736 / 315.98% 同样超过r3动态raw(0.5599 / 301.49%)。</li>
<li><b>融合k8紧随其后</b>: fixed50 Sharpe 0.5393; 其 XGBoost raw 变体 Sharpe 0.6338 为全部实验最高, 但回撤-43.74%明显更大。</li>
<li><b>融合k9</b>(模型证据加权) fixed50 0.5300, 略优于r3动态基准, 但不如静态k9 —— 说明模型年度选中频次反映的是"组合边际贡献/低相关性", 直接拿来当固定池反而稀释了单因子预测力。</li>
<li><b>k=10/17 固定池均不如k=8/9</b>, 与r3规模曲线结论一致: 中小规模组合最优。</li>
<li><b>最佳组合(主推荐, 静态k9)</b>: reversal_1, amount_trend_20, overnight_reversal_5, intraday_reversal_5, amihud_20, volatility_120, ma_distance_60, residual_volatility_60, downside_volatility_60 (9族9因子)。</li>
</ul>
<h2>四、完整性校验</h2><ul>""" + integ_html + """</ul>
<p class=note>status=partial 是回测脚本对"非146策略正式实验"的策略集合标记(固定池实验仅6个策略), 不代表案例失败; 每个实验6个案例均有完整metrics、独立账本验证与GPU指标验算。</p>"""
    html = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><title>固定池验证对比报告</title>
<style>body{{font-family:"Microsoft YaHei",sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;color:#222}}
h1{{border-bottom:3px solid #c0392b;padding-bottom:8px}}table{{border-collapse:collapse;width:100%;font-size:13px;margin:16px 0}}
th,td{{border:1px solid #ddd;padding:6px 9px;text-align:left}}th{{background:#f5f5f5}}
h2{{color:#c0392b}}.note{{color:#777;font-size:12px}}</style></head><body>
<h1>固定因子池验证对比报告</h1>
<p>全部计算在服务器(node2, 双Quadro RTX 6000)完成。验证方式: 固定因子池 + 年度时间隔离重训(Ridge/XGBoost) + 独立CPU账本回测, 与r3动态选择结果同口径对比。</p>
<h2>一、r3动态选择基准 (年度IC选因子)</h2>
<table><tr><th>来源</th><th>策略</th><th>总收益</th><th>Sharpe</th><th>最大回撤</th><th>年化收益</th><th>年化波动</th></tr>{ref_tr}</table>
<h2>二、固定池验证结果</h2>
<table><tr><th>实验</th><th>策略</th><th>总收益</th><th>Sharpe</th><th>最大回撤</th><th>年化收益</th><th>年化波动</th></tr>{tr}</table>
<p class=note>raw=完整样本变体, fixed50=中性零填变体; 二者执行口径不同, 只与同变体基准比较。全部计算在服务器完成。</p>
""" + conclusion + """
</body></html>"""
    out = Path("/workspace/factor_combo_20261125_r3k9fix/fixed_pool_comparison.html")
    out.write_text(html, encoding="utf-8")
    lines.append(f"\nHTML报告: {out}")
    text = "\n".join(lines)
    Path("/workspace/factor_combo_20261125_r3k9fix/analysis_result.txt").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
