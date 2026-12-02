import json, pickle, sys
from pathlib import Path
import numpy as np, pandas as pd

ROOT = Path("/workspace/factor_combo_20261125_r3k9fix")
sys.path.insert(0, str(ROOT))
import factor_catalog_20261125 as fc

print("=== universe 目录 ===")
u = Path("/workspace/factor_combo_20261125_r3/universe")
for p in sorted(u.iterdir()):
    print(" ", p.name, p.stat().st_size)

print("\n=== audit keys ===")
a = json.load(open("/workspace/factor_combo_20261125_fixed_static_k9/models/checkpoints/k09/ridge/2014/audit.json"))
print(list(a.keys()))
for k in a:
    if "id" in k or "feature" in k or "select" in k or "coef" in k:
        print("  ", k, "=", str(a[k])[:300])

print("\n=== prediction / positions ===")
d = Path("/workspace/factor_combo_20261125_fixed_static_k9/models/checkpoints/k09/ridge/2014")
for f in ("prediction.npy", "signal_positions.npy", "coefficients.npy"):
    x = np.load(d / f)
    print("  ", f, x.shape, x.dtype, "finite=", np.isfinite(x).mean())

print("\n=== prepared DATA keys (加载一次) ===")
with open("/workspace/dd20_experiments_20261124_r1/prepared.pkl", "rb") as f:
    D = pickle.load(f)
print(list(D.keys()))
print("dates", len(D["dates"]), D["dates"][0], D["dates"][-1])
print("symbols", len(D["symbols"]))
for k in ("open", "close", "adj_close", "ret", "pool", "industry", "market_vol", "market_trend", "lowvol"):
    v = D.get(k)
    if isinstance(v, pd.DataFrame):
        print("  ", k, v.shape, "finite=", float(np.isfinite(v.to_numpy(dtype="float64", na_value=np.nan)).mean()) if v.dtypes.map(lambda t: np.issubdtype(t, np.number)).all() else "object")
    else:
        print("  ", k, type(v).__name__)

print("\n=== catalog 9因子 ===")
cat = {c["id"]: c for c in fc.catalog()}
F = ["reversal_1","amount_trend_20","overnight_reversal_5","intraday_reversal_5","amihud_20","volatility_120","ma_distance_60","residual_volatility_60","downside_volatility_60"]
for fid in F:
    c = cat.get(fid)
    print("  ", fid, "->", (c["direction"], c["fields"]) if c else "MISSING")
print("DONE")
