import json, statistics

p = "/workspace/factor_combo_20261125_r3k9fix/overfit_check/overfit_result.json"
d = json.load(open(p, encoding="utf-8"))
for kind in ("real_ew", "sim_market", "perm_signal"):
    rows = [t for t in d["trials"] if t["kind"] == kind]
    print(f"[{kind}] n={len(rows)}")
    for t in rows[:5]:
        bs = t.get("bench_sharpe")
        ex = t.get("excess_sharpe")
        print(f"  seed={t['seed']:>2} sharpe={t['sharpe_zero_rf']:.3f} "
              f"bench={bs if bs is None else round(bs, 3)} "
              f"excess={ex if ex is None else round(ex, 3)} "
              f"ret={t['total_return']:.3f}")
    ex = [t["excess_sharpe"] for t in rows if t.get("excess_sharpe") is not None]
    if ex:
        print(f"  excess mean={statistics.mean(ex):.3f} "
              f"min={min(ex):.3f} max={max(ex):.3f}")
