"""GPU voxel-level RMSE and local SSIM metrics on all finite reference cells."""

from __future__ import annotations

import torch
from torch.nn.functional import conv2d


def metrics(x: torch.Tensor, y: torch.Tensor, m: torch.Tensor) -> torch.Tensor:
    """Compute per-slice count, valid SSIM centres, SSE, SAE, sum-SSIM, hotspot IoU, and peaks.

    Args:
        x: Ground-truth slices of shape [planes, H, W] in dBm.
        y: Predicted slices of shape [planes, H, W] in dBm.
        m: Boolean validity mask of shape [planes, H, W] (all finite outdoor voxels).
    """
    x0 = x.masked_fill(~m, 0)
    y0 = y.masked_fill(~m, 0)
    err = y0 - x0
    x = ((x0 + 110) / 130).clamp(0, 1) * m
    y = ((y0 + 110) / 130).clamp(0, 1) * m
    k = torch.arange(-5, 6, dtype=x.dtype, device=x.device)
    g = (-k.square() / 4.5).softmax(0)
    fields = torch.cat([m.to(x.dtype), x, y, x * x, y * y, x * y])[:, None]
    sm = conv2d(conv2d(fields, g[None, None, None, :], padding=(0, 5)), g[None, None, :, None], padding=(5, 0))
    w, a, b, c, d, e = sm[:, 0].chunk(6)
    keep = m & (w >= 0.5)
    w = w.clamp_min(1e-8)
    u = a / w
    v = b / w
    vx = (c / w - u * u).clamp_min(0)
    vy = (d / w - v * v).clamp_min(0)
    bound = (vx * vy).sqrt()
    cov = (e / w - u * v).clamp(-bound, bound)
    score = ((2 * u * v + 0.01**2) / (u * u + v * v + 0.01**2)) * ((2 * cov + 0.03**2) / (vx + vy + 0.03**2))

    def total(t: torch.Tensor) -> torch.Tensor:
        return t.sum((1, 2))

    def hot(t: torch.Tensor) -> torch.Tensor:
        ranks = t.masked_fill(~m, -torch.inf).flatten(1).argsort(1, descending=True).argsort(1)
        return (ranks < (total(m) * 0.05).ceil()[:, None]).reshape_as(m)

    h1, h2 = hot(x0), hot(y0)
    peak = lambda t: t.masked_fill(~m, -torch.inf).amax((1, 2))
    return torch.stack(
        [
            total(m),
            total(keep),
            total(err.double() ** 2),
            total(abs(err.double())),
            total(score * keep),
            total(h1 & h2),
            total(h1 | h2),
            peak(x0),
            peak(y0),
        ],
        1,
    )
