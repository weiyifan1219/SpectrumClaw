"""Two-stage obstruction-aware sparse multi-frequency inverse solver + RayNet3D power calibration.

Strictly truth-free: uses only the UAV's observed samples and the OSM building height map.
"""

from __future__ import annotations

import numpy as np
import torch
from scipy.optimize import least_squares

from learning.hotspot import channel_features
from learning.raynet import build_ray_volume, compute_signed_wall_dist
from online.policy import SCALE

FS = -20.0 * np.log10(4.0 * np.pi * np.array([700.0, 2600.0, 4900.0]) / 299.792458)
LN = np.log(10.0) / 10.0


def _eval_channel_correction(p_obs: np.ndarray, sites: np.ndarray, h: np.ndarray, channel, device: str = "cuda") -> np.ndarray:
    geo = torch.as_tensor(h, device=device, dtype=torch.float32)
    q = torch.as_tensor(p_obs, device=device, dtype=torch.float32)
    corr = np.zeros((len(p_obs), 4, 3), dtype=np.float64)
    with torch.no_grad():
        for j in range(4):
            src = torch.as_tensor(sites[j, :3], device=device, dtype=torch.float32).expand_as(q)
            feat, _ = channel_features(q, src, geo)
            c = channel(feat).clamp(-18.0, 12.0)
            corr[:, j, :] = c.cpu().numpy()
    return corr


def fit_sources(path: np.ndarray, values: np.ndarray, h: np.ndarray, channel=None, device: str = "cuda") -> np.ndarray:
    """Localize 4 urban emitters and initial tri-band powers via robust multi-start nonlinear LS."""
    ok = np.isfinite(values).all(1)
    p = (path[ok] + 0.5) * SCALE
    y = values[ok] - FS
    prior_z = float(np.clip(np.percentile(h, 90) + 6.0, 16.0, 31.0))
    prior = np.array([[prior_z, j, k] for j in [37.0, 113.0] for k in [37.0, 113.0]], dtype=np.float64)
    lower = np.tile([5.0, 0.0, 0.0, -40.0, -40.0, -40.0], 4)
    upper = np.tile([42.0, 150.0, 150.0, 46.0, 46.0, 46.0], 4)
    reliability = np.clip((p[:, 0] - 5.0) / 18.0, 0.35, 1.0)[:, None]

    def solve(init: np.ndarray, correction, max_nfev: int = 80):
        def compute(param: np.ndarray, grad: bool = False):
            sites = param.reshape(4, 6)
            delta = p[:, None] - sites[None, :, :3]
            dist2 = (delta ** 2).sum(2) + 1.4
            exponent = np.clip((sites[None, :, 3:] + correction) * LN, -40.0, 40.0)
            power = np.exp(exponent) / dist2[:, :, None]
            total = np.maximum(power.sum(1), 1e-18)
            diff = np.log(total) / LN - y
            imp = reliability * np.where(diff > 0.0, 0.7, 1.0)
            if not grad:
                return np.r_[
                    (imp * diff).ravel(),
                    (sites[:, 0] - prior_z) / 3.0,
                    (sites[:, 3:].ravel() - 20.0) / 60.0,
                ]
            frac = (power / total[:, None, :]).transpose(0, 2, 1)
            jac = np.empty((len(p), 3, 4, 6))
            jac[:, :, :, :3] = (2.0 / LN) * (delta / dist2[:, :, None])[:, None]
            jac[:, :, :, 3:] = np.eye(3)[None, :, None]
            jac *= frac[:, :, :, None] * imp[:, :, None, None]
            return np.vstack([
                jac.reshape(-1, 24),
                np.eye(24)[::6] / 3.0,
                np.eye(24)[np.arange(24) % 6 >= 3] / 60.0,
            ])

        return least_squares(
            compute,
            np.clip(init.flatten(), lower + 1e-4, upper - 1e-4),
            jac=lambda x: compute(x, True),
            bounds=(lower, upper),
            loss="cauchy",
            f_scale=1.35,
            max_nfev=max_nfev,
        )

    rng = np.random.default_rng(612)
    nearest = p[np.argmax(y - y.mean(0), axis=0)]
    starts = []
    for j in range(6):
        centres = prior.copy()
        if j % 2 == 1:
            centres[:3, 1:] = nearest[:, 1:]
        if j > 0:
            centres[:, 1:] = np.clip(centres[:, 1:] + rng.normal(0.0, 14.0, (4, 2)), 1.0, 149.0)
        init_p = rng.uniform(18.0, 32.0, (4, 3)) if j < 5 else rng.uniform(10.0, 28.0, (4, 3))
        starts.append(np.column_stack([centres, init_p]))

    best = min([solve(t, 0.0, max_nfev=80) for t in starts], key=lambda o: o.cost)
    sites = best.x.reshape(4, 6)

    if channel is not None and len(p) >= 12:
        for _ in range(2):
            corr = _eval_channel_correction(p, sites, h, channel, device=device)
            delta = p[:, None] - sites[None, :, :3]
            dist2 = (delta ** 2).sum(2) + 1.4
            power0 = np.exp(np.clip((sites[None, :, 3:] + corr) * LN, -40.0, 40.0)) / dist2[:, :, None]
            diff0 = np.log(np.maximum(power0.sum(1), 1e-18)) / LN - y
            imp0 = reliability * np.where(diff0 > 0.0, 0.7, 1.0)
            r0 = np.r_[(imp0 * diff0).ravel(), (sites[:, 0] - prior_z) / 3.0, (sites[:, 3:].ravel() - 20.0) / 60.0]
            cost0 = 0.5 * np.sum((1.35 ** 2) * np.log1p((r0 / 1.35) ** 2))
            refined = solve(sites, corr, max_nfev=60)
            if np.isfinite(refined.x).all() and refined.cost <= cost0 + 1e-6:
                sites = refined.x.reshape(4, 6)
            else:
                break

    return sites


def _calibrate_band_powers(
    g_obs_db: np.ndarray,
    y_obs: np.ndarray,
    init_p: np.ndarray,
    weights: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Per-band sparse log-power calibration with backward ghost-emitter pruning."""
    # g_obs_db: (4, N_obs), y_obs: (N_obs,), init_p: (4,)
    g_lin = np.power(10.0, np.clip(g_obs_db / 10.0, -30.0, 5.0))

    def _fit_subset(active_idx: list[int], p0: np.ndarray) -> tuple[np.ndarray, float]:
        sub_g = g_lin[active_idx]  # (K, N)

        def res(p_vec: np.ndarray) -> np.ndarray:
            w_lin = np.power(10.0, p_vec / 10.0)[:, None]
            pred = 10.0 * np.log10(np.maximum((w_lin * sub_g).sum(0), 1e-30))
            return np.r_[weights * (pred - y_obs), (p_vec - p0) / 30.0]

        sol = least_squares(
            res,
            np.clip(p0, -39.0, 45.0),
            bounds=(-40.0, 46.0),
            loss="cauchy",
            f_scale=1.2,
            max_nfev=60,
        )
        w_lin = np.power(10.0, sol.x / 10.0)[:, None]
        pred = 10.0 * np.log10(np.maximum((w_lin * sub_g).sum(0), 1e-30))
        r = weights * (pred - y_obs)
        wrmse = float(np.sqrt(np.mean(r * r)))
        return sol.x, wrmse

    active = [0, 1, 2, 3]
    p_cur, rmse_cur = _fit_subset(active, init_p)

    # Backward greedy pruning: remove inactive/ghost emitters only when clearly below dynamic range
    # (or when sufficient observations >= 40 confirm negligible residual impact).
    while len(active) > 1:
        weak_local = int(np.argmin(p_cur))
        weak_power = float(p_cur[weak_local])
        max_power = float(p_cur.max())
        clearly_off = weak_power < max(11.0, max_power - 23.0)
        cand_active = [a for idx, a in enumerate(active) if idx != weak_local]
        cand_p0 = np.delete(p_cur, weak_local)
        cand_p, cand_rmse = _fit_subset(cand_active, cand_p0)
        if clearly_off or (len(y_obs) >= 40 and cand_rmse <= rmse_cur + 0.05):
            active = cand_active
            p_cur = cand_p
            rmse_cur = cand_rmse
        else:
            break

    powers = np.full(4, -100.0, dtype=np.float32)
    mask = np.zeros(4, dtype=np.float32)
    for idx, j in enumerate(active):
        powers[j] = float(p_cur[idx])
        mask[j] = 1.0
    return powers, mask


@torch.no_grad()
def synthesize_raynet(
    path: np.ndarray,
    values: np.ndarray,
    raynet,
    channel,
    h: np.ndarray,
    wall_dist_2d: np.ndarray | None = None,
    device: str = "cuda",
) -> tuple[torch.Tensor, np.ndarray]:
    """Synthesize (3, 64, 64, 64) physics-informed 3D REM via RayNet3D + sparse power calibration."""
    sites = fit_sources(path, values, h, channel=channel, device=device)
    if wall_dist_2d is None:
        wall_dist_2d = compute_signed_wall_dist(h)
    dev = torch.device(device)
    h_t = torch.as_tensor(h, device=dev, dtype=torch.float32)
    wd_t = torch.as_tensor(wall_dist_2d, device=dev, dtype=torch.float32)

    # 1. Single GPU forward pass of RayNet3D per localized emitter (4 x ~10 ms)
    gains_db_list = []
    for j in range(4):
        src_t = torch.as_tensor(sites[j, :3], device=dev, dtype=torch.float32)
        xv, bv = build_ray_volume(src_t, h_t, wd_t)
        if dev.type == "cuda":
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                g_db = raynet(xv[None], bv[None])[0].float()
        else:
            g_db = raynet(xv[None], bv[None])[0].float()
        gains_db_list.append(g_db)
    gains_db = torch.stack(gains_db_list, dim=0)  # (4, 3, 64, 64, 64)

    # 2. Per-band sparse log-power calibration & backward ghost-emitter pruning
    ok = np.isfinite(values).all(1)
    p_ok = path[ok]
    v_ok = values[ok]
    p_z_m = (p_ok[:, 0] + 0.5) * float(SCALE[0])
    weights = np.clip((p_z_m - 10.0) / 15.0, 0.25, 1.0)
    g_obs_db = gains_db[:, :, p_ok[:, 0], p_ok[:, 1], p_ok[:, 2]].cpu().numpy()  # (4, 3, N_obs)

    watts = torch.zeros((3, 64, 64, 64), device=dev, dtype=torch.float32)
    cal_sites = sites.copy()
    for b in range(3):
        p_b, m_b = _calibrate_band_powers(g_obs_db[:, b, :], v_ok[:, b], sites[:, 3 + b], weights)
        cal_sites[:, 3 + b] = np.where(m_b > 0.5, p_b, -100.0)
        for j in range(4):
            if m_b[j] > 0.5:
                watts[b] += torch.pow(10.0, ((gains_db[j, b] + float(p_b[j])) / 10.0).clamp(-30.0, 5.0))

    pred_db = (10.0 * torch.log10(watts.clamp_min(1e-25))).clamp(-115.0, 20.0)
    return pred_db, cal_sites


def active_source_mask(sites: np.ndarray, min_power_dbm: float = 2.0, dynamic_range_db: float = 26.0) -> np.ndarray:
    powers = sites[:, 3:]
    mask = np.zeros((4, 3), dtype=np.float32)
    for b in range(3):
        p = powers[:, b]
        keep = (p >= min_power_dbm) & (p >= p.max() - dynamic_range_db)
        if not keep.any():
            keep[int(np.argmax(p))] = True
        mask[:, b] = keep.astype(np.float32)
    return mask


@torch.no_grad()
def synthesize_1d_channel(
    path: np.ndarray,
    values: np.ndarray,
    channel,
    grid_t: torch.Tensor,
    h: np.ndarray,
    device: str = "cuda",
) -> torch.Tensor:
    """Ablation helper: 1D line-of-sight Channel MLP physics synthesis (without RayNet3D)."""
    sites = fit_sources(path, values, h, channel=channel, device=device)
    active = active_source_mask(sites)
    geo = torch.as_tensor(h, device=device, dtype=torch.float32)
    watts = torch.zeros((len(grid_t), 3), device=device, dtype=torch.float32)
    for j, site in enumerate(sites):
        band_mask = torch.as_tensor(active[j], device=device, dtype=torch.float32)
        if band_mask.sum().item() == 0:
            continue
        source = torch.tensor(site[:3], device=device, dtype=torch.float32)
        power = torch.tensor(site[3:] + FS, device=device, dtype=torch.float32)
        for start in range(0, len(grid_t), 32768):
            q = grid_t[start : start + 32768, :3]
            f, loss = channel_features(q, source.expand_as(q), geo)
            correction = channel(f)
            contrib = torch.exp(((power + correction + loss[:, None]) * LN).clamp(-40.0, 40.0)) * band_mask
            watts[start : start + len(q)] += contrib
    return (torch.log(watts.clamp_min(1e-18)) / LN).T.reshape(3, 64, 64, 64)
