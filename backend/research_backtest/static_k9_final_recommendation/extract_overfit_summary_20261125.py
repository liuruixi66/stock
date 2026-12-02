import json, statistics

P = "/workspace/factor_combo_20261125_r3k9fix/overfit_check/overfit_result.json"
d = json.load(open(P, encoding="utf-8"))
h = d["real_history"]

print("=== 真实历史分段（静态k9 / r3动态size9 / 基线） ===")
for name, segs in h["segments"].items():
    print(f"[{name}]")
    for label, m in segs.items():
        if m:
            print(f"  {label:<14} ret={m['total_return']*100:7.2f}%  sharpe={m['sharpe_zero_rf']:.4f}  maxDD={m['max_drawdown']*100:7.2f}%")
        else:
            print(f"  {label:<14} —")

print("\n=== 逐年收益（静态k9） ===")
for name, ys in h["annual"].items():
    if "静态" in name:
        print("  " + "  ".join(f"{y}:{v*100:+.1f}%" for y, v in sorted(ys.items())))

print("\n=== 尺度不变稳健性复核（事后，不纳入主判定） ===")
trials = d["trials"]
real = next(t for t in trials if t["kind"] == "real_ew")
def scaled(t):
    r = t.get("total_return")
    e = t.get("excess_ret")
    if r is None or e is None:
        return None
    return e / (1.0 + abs(r))
rs = scaled(real)
sim = [scaled(t) for t in trials if t["kind"] == "sim_market"]
sim = [v for v in sim if v is not None]
ge = sum(1 for v in sim if v >= rs)
print(f"  真实 scaled_excess = {rs:.3f}")
print(f"  随机组 n={len(sim)} mean={statistics.mean(sim):.3f} median={statistics.median(sim):.3f} "
      f"std={statistics.stdev(sim):.3f} min={min(sim):.3f} max={max(sim):.3f}")
print(f"  超过真实的次数 = {ge}/{len(sim)}  经验p = {(1+ge)/(1+len(sim)):.3f}")

print("\n=== 主检验原始值 ===")
print(f"  real_ew excess_ret = {real['excess_ret']:.2f} 百分点, sharpe={real['sharpe_zero_rf']:.4f}, "
      f"bench_sharpe={real.get('bench_sharpe'):.4f}")
