from __future__ import annotations
import argparse, os, subprocess, sys, time
from pathlib import Path
HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser(); ap.add_argument("--stage", default="tune"); ap.add_argument("--name", default=""); ap.add_argument("--seed", type=int, default=0); ap.add_argument("--device", default="cuda:0"); ap.add_argument("--log", required=True); ap.add_argument("--smoke", action="store_true"); ap.add_argument("--resume", action="store_true"); a = ap.parse_args()
cmd = [sys.executable, str(HERE / "train_transformer_v3.py"), "--stage", a.stage, "--device", a.device]
if a.name: cmd += ["--name", a.name]
if a.seed: cmd += ["--seed", str(a.seed)]
if a.smoke: cmd += ["--smoke"]
if a.resume: cmd += ["--resume"]
env = dict(os.environ); env["PYTHONUNBUFFERED"] = "1"; env["PYTHONIOENCODING"] = "utf-8"
t0 = time.time(); print("START", cmd, "log", a.log, flush=True)
with open(a.log, "wb") as f: rc = subprocess.call(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=str(HERE), env=env)
print("EXIT", rc, "seconds", round(time.time() - t0, 1), flush=True); sys.exit(rc)
