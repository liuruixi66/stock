"""Reusable anti-overfitting components for the isolated full-A Transformer v3 experiment.

All mechanisms are disabled at zero config. Evaluation-time functions are deterministic unless
explicit stochastic averaging is requested by the training script. No data splitting or target
construction lives here.
"""
from __future__ import annotations
import copy
import torch
import torch.nn.functional as F
from torch import nn


def ema_decay_for_step(step: int, decay: float, warmup: bool = True) -> float:
    """Timm-style warmup for EMA: start responsive, then approach the configured decay."""
    if step < 1:
        raise ValueError("EMA step must be >= 1")
    if not 0.0 < float(decay) <= 1.0:
        raise ValueError("EMA decay must be in (0, 1]")
    return float(min(float(decay), (1.0 + float(step)) / (10.0 + float(step)))) if warmup else float(decay)


class ModelEMA:
    """Exponential moving average of all model state tensors; evaluation copy only."""
    def __init__(self, model: nn.Module, decay: float = 0.995, warmup: bool = True):
        self.decay = float(decay)
        self.warmup = bool(warmup)
        self.step = 0
        self.module = copy.deepcopy(model)
        self.module.eval()
        for p in self.module.parameters():
            p.requires_grad_(False)

    @torch.no_grad()
    def update(self, model: nn.Module) -> float:
        self.step += 1
        d = ema_decay_for_step(self.step, self.decay, self.warmup)
        live = model.state_dict()
        for key, shadow in self.module.state_dict().items():
            src = live[key].detach()
            if shadow.is_floating_point():
                shadow.mul_(d).add_(src, alpha=1.0 - d)
            else:
                shadow.copy_(src)
        return d


class StochasticDepthWrapper(nn.Module):
    """DropPath: randomly bypass a whole residual block independently per sample."""
    def __init__(self, layer: nn.Module, drop_prob: float):
        super().__init__()
        if not 0.0 <= float(drop_prob) < 1.0:
            raise ValueError("drop_prob must be in [0, 1)")
        self.layer = layer
        self.drop_prob = float(drop_prob)

    @property
    def self_attn(self):
        # nn.TransformerEncoder reads this attribute even when its fast path is disabled.
        return self.layer.self_attn

    def forward(self, x, *args, **kwargs):
        out = self.layer(x, *args, **kwargs)
        if (not self.training) or self.drop_prob == 0.0:
            return out
        keep = 1.0 - self.drop_prob
        shape = (x.shape[0],) + (1,) * (x.ndim - 1)
        mask = (torch.rand(shape, device=x.device) < keep).to(out.dtype) / keep
        return x + mask * (out - x)


def apply_stochastic_depth(model: nn.Module, max_drop_prob: float = 0.0) -> nn.Module:
    """Wrap encoder layers with linearly increasing DropPath rates from 0 to max."""
    maxp = float(max_drop_prob)
    if maxp == 0.0:
        return model
    if not 0.0 < maxp < 1.0:
        raise ValueError("max_drop_prob must be in [0, 1)")
    layers = model.transformer_encoder.layers
    rates = torch.linspace(0.0, maxp, steps=len(layers)).tolist()
    model.transformer_encoder.layers = nn.ModuleList([StochasticDepthWrapper(layer, rate) for layer, rate in zip(layers, rates)])
    return model


def add_feature_noise(x: torch.Tensor, std: float) -> torch.Tensor:
    """Training-only additive Gaussian jitter on standardized factor inputs."""
    if float(std) <= 0.0:
        return x
    return x + torch.randn_like(x) * float(std)


def smooth_regression_targets(y: torch.Tensor, center: torch.Tensor, epsilon: float) -> torch.Tensor:
    """Label smoothing for continuous targets: shrink deviations toward training mean."""
    if float(epsilon) <= 0.0:
        return y
    if not 0.0 <= float(epsilon) < 1.0:
        raise ValueError("epsilon must be in [0, 1)")
    return (1.0 - float(epsilon)) * y + float(epsilon) * center.to(dtype=y.dtype, device=y.device)


def rdrop_consistency_mse(pred_a: torch.Tensor, pred_b: torch.Tensor) -> torch.Tensor:
    """R-Drop output consistency penalty for two independent dropout forwards."""
    return F.mse_loss(pred_a, pred_b)


def build_regularization_summary(model: nn.Module, config: dict) -> dict:
    layers = getattr(getattr(model, "transformer_encoder", None), "layers", [])
    rates = [float(getattr(layer, "drop_prob", 0.0)) for layer in layers]
    return {"ema_decay": config.get("ema_decay"), "drop_path_rates": rates, "feature_noise_std": float(config.get("feature_noise_std", 0.0)), "label_shrink": float(config.get("label_shrink", 0.0)), "consistency_weight": float(config.get("consistency_weight", 0.0))}
