"""Offline parity check against all frozen 100k TFRegime orders and daily NAVs."""
from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime

import numpy as np
import pandas as pd

from . import tfregime_full_a_data as data
from .tfregime_full_a_execution import apply_session
from .local_paper import Ledger, CHINA, date_at
from .run_tfregime25a_full_a_paper import create_model


def verify():
    dates, symbols = data.read_research_index()
    index = {s: j for j, s in enumerate(symbols)}
    root = data.TF_ROOT
    summary = json.loads((root / "backtest_tfregime/summary.json").read_text(encoding="utf-8"))
    reference = summary["strategies"][0]
    path = root / "ensemble/predictions_holdout_trade.npz"
    if (data.sha256_file(path) != summary["precomputed_inputs"]["predictions_sha256"]
            or any(data.sha256_file(reference[k+"_csv"]) != reference[k+"_sha256"] for k in ("orders","nav"))):
        raise ValueError("frozen research input changed")
    orders = pd.read_csv(reference["orders_csv"], dtype={"date":str})
    nav = pd.read_csv(reference["nav_csv"], dtype={"date":str})
    with np.load(path, allow_pickle=False) as obj:
        pos = obj["positions"].astype(int)
        scores = obj["scores"][7]
        assert int(obj["ticket_bins"][7]) == 45000 and scores.shape == (138, 5880)
        assert [dates[t] for t in pos] == obj["dates"].astype(str).tolist()
    assert dates[pos[0]+1:] == list(nav.date)
    inputs = {k: np.load(data.MAT/(k+".npy"), mmap_mode="r")
              for k in ("open","high","low","close","pre_close","amount","adj_factor",
                        "up_limit","down_limit","suspended")}
    for k in ("eligible", "risk_excluded"):
        inputs[k] = np.load(data.FULL_A/"universe"/(k+".npy"), mmap_mode="r")
    lookup = dict(zip(pos, scores))
    values = []
    with closing(Ledger(":memory:", create_model(), "offline_check")) as ledger:
        for i in range(pos[0]+1,len(dates)):
            stamp = int(datetime.strptime(dates[i]+"0930","%Y%m%d%H%M").replace(tzinfo=CHINA).timestamp()*1000)
            ledger.state["day"] = dates[i]
            apply_session(ledger, symbols, index, inputs, i, stamp, inputs["eligible"][i-1], lookup.get(i-1))
            ledger._assert_balances()
            values.append(ledger.snapshot(stamp + 19800000)["equity_cents"]/100)
        actual = ledger.state["orders"]
        assert len(actual) == len(orders), (len(actual),len(orders))
        for fill, ref in zip(actual, orders.itertuples()):
            assert (date_at(fill["created"]), fill["symbol"], fill["side"].lower()) == (
                ref.date, ref.ts_code, ref.side), (fill,ref)
            np.testing.assert_allclose([fill["quantity"], fill["execution_price"]],
                                       [ref.quantity, ref.execution_price], rtol=1e-10, atol=1e-9)
            np.testing.assert_allclose([fill["fee"],fill["tax"],fill["turnover"]],
                                       np.array([ref.commission,ref.sell_tax,ref.gross])*100,rtol=0,atol=.501)
    max_error = float(np.max(np.abs(values-nav.nav)))
    np.testing.assert_allclose(values, nav.nav, rtol=0, atol=.0651)
    print(f"Matched {len(orders)} trades over {len(nav)} sessions, max NAV rounding difference "
          f"{max_error:.5f} CNY, ending equity {values[-1]:.2f} CNY.")


if __name__ == "__main__":
    verify()
