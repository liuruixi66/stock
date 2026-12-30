"""Production inference for the recommended full-A 8-member TFRegime ensemble.

Classes are copied from the frozen research trainer. Checkpoints are loaded with
weights_only=True after pinned SHA-256 verification; no legacy weights are used.
"""
from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from scipy.stats import rankdata

from . import tfregime_full_a_data as data

BINS = data.BINS
SEQ = data.SEQ


class Experts(nn.Module):
    def __init__(self):
        super().__init__()
        def ff():
            return nn.Sequential(nn.Linear(256, 512), nn.GELU(), nn.Dropout(.22), nn.Linear(512, 256))
        self.shared = ff()
        self.experts = nn.ModuleList(ff() for _ in range(4))
        self.router = nn.Linear(256, 4, bias=False)

    def forward(self, x):
        a = x.flatten(0, 1)
        weight, ids = self.router(a).float().softmax(-1).max(1)
        y = self.shared(a)
        routed = torch.zeros_like(y)
        for i, expert in enumerate(self.experts):
            at = torch.nonzero(ids == i, as_tuple=True)[0]
            if len(at):
                routed.index_copy_(0, at, expert(a.index_select(0, at)).to(routed.dtype))
        return (y + weight[:, None].to(y.dtype) * routed).reshape_as(x)


class Encoder(nn.Module):
    def __init__(self):
        super().__init__()
        self.embed = nn.Sequential(nn.Linear(14, 256), nn.LayerNorm(256), nn.GELU(), nn.Dropout(.22))
        self.patch_embed = nn.Linear(1280, 256)
        self.pos = nn.Parameter(torch.zeros(1, 24, 256))
        layer = nn.TransformerEncoderLayer(256, 8, 1024, .22, activation="gelu", batch_first=True, norm_first=True)
        self.enc = nn.TransformerEncoder(layer, 6, norm=nn.LayerNorm(256), enable_nested_tensor=False)
        for layer in list(self.enc.layers)[-2:]:
            del layer.linear1, layer.linear2
            layer.moe = Experts()

    def forward(self, x):
        z = self.patch_embed(self.embed(x).reshape(len(x), 24, 1280)) + self.pos
        for layer in self.enc.layers:
            a = layer.norm1(z)
            first = layer.self_attn(a, a, a, need_weights=False)[0]
            h = layer.norm2(z + first)
            ff = layer.moe(h) if hasattr(layer, "moe") else layer.linear2(layer.activation(layer.linear1(h)))
            z = z + (first + ff)
        return self.enc.norm(z[:, -1])


class Member(nn.Module):
    def __init__(self):
        super().__init__()
        def policy(n):
            return nn.Sequential(nn.Linear(n, 32), nn.Tanh(), nn.Linear(32, 3))
        self.enc = Encoder()
        self.head = nn.Sequential(nn.Linear(262, 48), nn.GELU(), nn.Dropout(.12), nn.Linear(48, 1))
        self.aware = policy(14)
        self.ticket = policy(3)

    def forward(self, x, cond, base):
        z = self.enc(x)
        rows = torch.cat([z.unsqueeze(0).expand(8, -1, -1), cond], dim=-1)
        return self.head(rows).squeeze(-1).float() + 0.35 * base.unsqueeze(0)


def make_cond(prices, tickets, br, trend):
    price = prices.float().unsqueeze(1)
    ticket = tickets.float().unsqueeze(0)
    b = len(prices)
    lot = price * 100.0
    gross = (torch.floor((ticket - 5.0) / (lot * 1.015)) * lot).clamp_min(0.0)
    cols = [torch.log(ticket / 2500.0) / 3.0 * torch.ones_like(price),
            (lot / ticket).clamp(0.0, 2.0), gross / ticket,
            (10.0 / gross.clamp_min(500.0)).clamp_min(0.0003) * 50.0,
            br.float().unsqueeze(1).expand(b, 8), trend.float().unsqueeze(1).expand(b, 8)]
    return torch.stack(cols, dim=-1).permute(1, 0, 2).contiguous()


def prank(x):
    x = np.asarray(x, dtype=np.float32)
    return (rankdata(x, method="average") / len(x) - 0.5).astype(np.float32)


def nearest_ticket(capital_cents: int) -> tuple[int, int]:
    yuan = capital_cents / 100.0
    ticket = min(BINS, key=lambda value: abs(value - yuan))
    ticket = min(ticket, BINS[-1])
    return BINS.index(ticket), ticket


def choose_targets(scores, eligible, old, top_n: int = 12):
    """Frozen event-mode target selection (choose_targets from the research code)."""
    valid = np.flatnonzero(np.asarray(eligible, dtype=bool) & np.isfinite(scores))
    retired = {j for j in old if eligible[j]}
    if len(valid) == 0:
        return retired, []
    ordered = valid[np.argsort(-scores[valid], kind="stable")]
    ranks = np.full(len(scores), np.nan, dtype=np.float64)
    ranks[valid] = np.asarray(pd.Series(scores[valid]).rank(pct=True), dtype=np.float64)
    old_set = set(old)
    strong = [int(j) for j in ordered if j not in old_set and ranks[j] >= .90]
    weak = sorted((j for j in old_set if np.isfinite(ranks[j]) and ranks[j] < .80),
                  key=lambda j: (scores[j], j))
    chosen = set(retired)
    while strong and len(chosen) < top_n:
        chosen.add(strong.pop(0))
    limit = max(1, math.floor(top_n * .2))
    sd = float(np.std(scores[valid]))
    pairs = []
    for new in strong:
        if not weak or len(pairs) >= limit:
            break
        old_j = weak[0]
        if scores[new] - scores[old_j] < .5 * sd:
            continue
        weak.pop(0)
        chosen.remove(old_j)
        chosen.add(int(new))
        pairs.append((int(old_j), int(new)))
    return chosen, pairs


def target_weights(chosen):
    if not chosen:
        return {}
    weight = min(.2, 1.0 / len(chosen))
    return {int(j): weight for j in chosen}


class EnsemblePredictor:
    def __init__(self, verify_hashes: bool = True):
        manifest = data.verify_manifest() if verify_hashes else json_manifest()
        self.manifest = manifest
        self.router = json_router()
        with np.load(data.SEED_FILE, allow_pickle=False) as seed:
            self.frozen_tail_features = np.array(seed["frozen_tail_features"], dtype=np.float16)
        self.models = []
        for i in range(8):
            metrics = json_metrics(i)
            item = manifest["files"][f"member_{i}"]
            if metrics.get("checkpoint_sha256") != item["sha256"]:
                raise ValueError(f"member_{i} metrics/checkpoint hash disagreement")
            state = torch.load(item["path"], map_location="cpu", weights_only=True)
            model = Member()
            model.load_state_dict(state, strict=True)
            model.eval()
            for parameter in model.parameters():
                parameter.requires_grad_(False)
            self.models.append(model)
        self.device = torch.device("cpu")

    def route_weight(self, x) -> float:
        r = self.router
        raw = np.asarray(x, dtype=np.float64)
        z = np.clip((raw - np.asarray(r["mean"], dtype=np.float64)) / np.asarray(r["scale"], dtype=np.float64), -3.0, 3.0)
        z = z - np.asarray(r["center"], dtype=np.float64)
        logits = z @ np.asarray(r["beta"], dtype=np.float64) + np.asarray(r["intercept"], dtype=np.float64)
        temperature = float(r["temperature"])
        logits = (logits - np.max(logits)) / temperature
        probs = np.exp(logits)
        probs = probs / probs.sum()
        return float(probs @ np.asarray(r["grid_w"], dtype=np.float64))

    @torch.inference_mode()
    def predict_panel(self, panel: dict, signal_indices=None):
        """Score extension sessions using frozen + replayed features.

        panel["features"] is (14,N,E) float16 stock-major. Returns scores (8,E,N)
        with NaN outside the eligible full-A set, plus router weight per session.
        """
        features = np.asarray(panel["features"], dtype=np.float16)
        E = features.shape[2]
        N = features.shape[1]
        if features.shape[:2] != (14, N) or self.frozen_tail_features.shape != (14, N, SEQ):
            raise ValueError("feature panel shape mismatch")
        combined = np.concatenate([self.frozen_tail_features, features], axis=2)
        valid = np.asarray(panel["valid"], dtype=bool)
        base_rank = np.asarray(panel["base_rank"], dtype=np.float32)
        close = np.asarray(panel["close_raw"], dtype=np.float32)
        market = np.asarray(panel["market"], dtype=np.float32)
        tickets = torch.tensor(BINS, dtype=torch.float32)
        if signal_indices is None:
            signal_indices = list(range(E))
        scores = np.full((8, E, N), np.nan, dtype=np.float32)
        weights = [float("nan")] * E
        for e in signal_indices:
            idx = np.flatnonzero(valid[e])
            M = len(idx)
            if M == 0:
                raise ValueError(f"no eligible stocks on extension index {e}")
            learned = np.zeros((8, M), dtype=np.float32)
            seq = np.ascontiguousarray(combined[:, :, e + 1:e + 1 + SEQ], dtype=np.float16)
            for model in self.models:
                raw = np.empty((8, M), dtype=np.float32)
                for lo in range(0, M, 256):
                    ids = idx[lo:lo + 256]
                    x = torch.from_numpy(np.ascontiguousarray(seq[:, ids, :].transpose(1, 2, 0), dtype=np.float32))
                    price = torch.from_numpy(close[e, ids].astype(np.float32))
                    base = torch.from_numpy(base_rank[e, ids].astype(np.float32))
                    br = torch.full((len(ids),), float(market[e, 0]), dtype=torch.float32)
                    trend = torch.full((len(ids),), float(market[e, 1]), dtype=torch.float32)
                    cond = make_cond(price, tickets, br, trend)
                    out = model(x, cond, base).detach().float().cpu().numpy()
                    raw[:, lo:lo + len(ids)] = out
                for ticket_index in range(8):
                    learned[ticket_index] += prank(raw[ticket_index])
            learned /= np.float32(8.0)
            weight = self.route_weight(panel["router_features"][e])
            for ticket_index in range(8):
                combined_score = (1.0 - weight) * base_rank[e, idx] + weight * learned[ticket_index]
                scores[ticket_index, e, idx] = prank(combined_score)
            weights[e] = weight
        return {"scores": scores, "router_weight": weights}


def json_router():
    import json
    path = data.TF_ROOT / "ensemble" / "router.json"
    obj = json.loads(path.read_text(encoding="utf-8"))
    if obj.get("protocol_sha256") != data.PROTOCOL_SHA256:
        raise ValueError("router protocol mismatch")
    if BINS != data.BINS or obj.get("grid_w") != [0.0, 0.175, 0.35, 0.525, 0.7]:
        raise ValueError("router grid/bins mismatch")
    return obj


def json_metrics(i: int):
    import json
    path = data.TF_ROOT / "runs" / f"member_{i}" / "metrics.json"
    return json.loads(path.read_text(encoding="utf-8"))


def json_manifest():
    import json
    return json.loads(data.MANIFEST.read_text(encoding="utf-8"))
