"""Observation-consistent 3D multi-scale residual refinement network (FusionRefiner3D).

Fuses the RayNet3D physics volume and neural field Detail using exact UAV sample residuals
against both branches, 3D distance-to-sample field, and urban street-canyon wall geometry.
Strictly trained on the 20 TRAIN blocks and validated on 4 VAL blocks (4 unseen TEST blocks never seen).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
import numpy as np
from scipy.ndimage import distance_transform_edt
import torch
from torch import nn
import torch.nn.functional as F

from dataset.splits import TEST_BLOCKS, TRAIN_BLOCKS, VAL_BLOCKS
from learning.active_policy import ActiveEnvironment, load_active_policy
from learning.detail import frozen, geometry
from learning.hotspot import load_channel
from learning.inverse_solver import synthesize_raynet
from learning.raynet import ResBlock3D, compute_signed_wall_dist, load_raynet
from offline.metrics import metrics
from online.policy import SCALE

OUT = Path("results")
CACHE = OUT / "cache"


def build_refiner_input(
    direct: torch.Tensor,
    physical: torch.Tensor,
    path: np.ndarray,
    obs: np.ndarray,
    h: np.ndarray,
    outdoor_mask: np.ndarray,
    wall_dist_2d: np.ndarray | None = None,
    device: str | torch.device = "cuda",
) -> tuple[torch.Tensor, torch.Tensor]:
    """Build (24, 64, 64, 64) strictly observable + geometry tensor and Matérn-assimilated physics prior."""
    dev = torch.device(device)
    d_norm = (direct + 60.0) / 30.0
    p_clip = physical.clamp(-115.0, 20.0)
    phys_ass = assimilate_3d(p_clip, path, obs, l_xy=20.0, l_z=12.0, nugget=0.22).clamp(-115.0, 20.0)
    p_norm = (p_clip + 60.0) / 30.0
    diff_norm = (p_clip - direct).clamp(-30.0, 30.0) / 15.0
    corr_phys = (phys_ass - p_clip).clamp(-20.0, 20.0) / 10.0

    sample_mask = torch.zeros((1, 64, 64, 64), device=dev, dtype=torch.float32)
    res_direct = torch.zeros((3, 64, 64, 64), device=dev, dtype=torch.float32)
    res_phys = torch.zeros((3, 64, 64, 64), device=dev, dtype=torch.float32)
    ok = np.isfinite(obs).all(1)
    mask_np = np.ones((64, 64, 64), dtype=bool)
    if ok.any():
        p_ok = path[ok]
        mask_np[p_ok[:, 0], p_ok[:, 1], p_ok[:, 2]] = False
        p_t = torch.as_tensor(p_ok, device=dev, dtype=torch.long)
        v_t = torch.as_tensor(obs[ok], device=dev, dtype=torch.float32)
        sample_mask[0, p_t[:, 0], p_t[:, 1], p_t[:, 2]] = 1.0
        d_at = direct[:, p_t[:, 0], p_t[:, 1], p_t[:, 2]].T
        p_at = p_clip[:, p_t[:, 0], p_t[:, 1], p_t[:, 2]].T
        res_direct[:, p_t[:, 0], p_t[:, 1], p_t[:, 2]] = ((v_t - d_at).clamp(-30.0, 30.0) / 15.0).T
        res_phys[:, p_t[:, 0], p_t[:, 1], p_t[:, 2]] = ((v_t - p_at).clamp(-30.0, 30.0) / 15.0).T

    dist_3d = distance_transform_edt(mask_np, sampling=(float(SCALE[0]), float(SCALE[1]), float(SCALE[2])))
    dist_3d_t = torch.as_tensor(np.clip(dist_3d / 40.0, 0.0, 2.0).astype(np.float32), device=dev)[None]

    if wall_dist_2d is None:
        wall_dist_2d = compute_signed_wall_dist(h)
    out_m = torch.as_tensor(outdoor_mask, device=dev, dtype=torch.float32)[None]
    z_m = (torch.arange(64, device=dev, dtype=torch.float32) + 0.5) * float(SCALE[0])
    h_t = torch.as_tensor(h, device=dev, dtype=torch.float32)
    z_rel = ((z_m[:, None, None] - h_t[None, :, :]) / 30.0).clamp(-1.0, 2.0)[None]
    w_norm = (torch.as_tensor(wall_dist_2d, device=dev, dtype=torch.float32) / 20.0).clamp(-1.0, 2.0)[None, None].expand(1, 64, 64, 64)
    rate_ch = torch.full((1, 64, 64, 64), min(len(path) / 130.0, 1.5), device=dev, dtype=torch.float32)

    inp = torch.cat(
        [d_norm, p_norm, diff_norm, corr_phys, sample_mask, res_direct, res_phys, dist_3d_t, out_m, z_rel, w_norm, rate_ch],
        dim=0,
    )
    return inp, phys_ass


class FusionRefiner3D(nn.Module):
    """4-scale 3D Residual U-Net predicting spatially-adaptive physics gate + bounded 3D residual."""

    def __init__(self, in_ch: int = 24, base: int = 24):
        super().__init__()
        self.enc1 = ResBlock3D(in_ch, base)
        self.enc2 = ResBlock3D(base, base * 2)
        self.enc3 = ResBlock3D(base * 2, base * 4)
        self.enc4 = ResBlock3D(base * 4, base * 6, dropout=0.05)
        self.dec3 = ResBlock3D(base * 6 + base * 4, base * 4)
        self.dec2 = ResBlock3D(base * 4 + base * 2, base * 2)
        self.dec1 = ResBlock3D(base * 2 + base, base)
        self.head = nn.Conv3d(base, 6, 1)
        nn.init.zeros_(self.head.weight)
        nn.init.zeros_(self.head.bias)

    def forward(self, x: torch.Tensor, direct: torch.Tensor, physical: torch.Tensor) -> torch.Tensor:
        e1 = self.enc1(x)
        e2 = self.enc2(F.avg_pool3d(e1, 2))
        e3 = self.enc3(F.avg_pool3d(e2, 2))
        e4 = self.enc4(F.avg_pool3d(e3, 2))
        u3 = F.interpolate(e4, scale_factor=2, mode="trilinear", align_corners=False)
        d3 = self.dec3(torch.cat([u3, e3], dim=1))
        u2 = F.interpolate(d3, scale_factor=2, mode="trilinear", align_corners=False)
        d2 = self.dec2(torch.cat([u2, e2], dim=1))
        u1 = F.interpolate(d2, scale_factor=2, mode="trilinear", align_corners=False)
        d1 = self.dec1(torch.cat([u1, e1], dim=1))
        out = self.head(d1)
        # Initialize gate near 0.90 toward the strong RayNet3D physics volume
        alpha = torch.sigmoid(out[:, :3] + 2.2)
        delta = 18.0 * torch.tanh(out[:, 3:6] / 18.0)
        p_clip = physical.clamp(-115.0, 20.0)
        return direct + alpha * (p_clip - direct) + delta


def load_fusion_refiner(device: str = "cuda", path: str | Path = "checkpoints/fusion_refiner3d.pt") -> FusionRefiner3D:
    net = FusionRefiner3D()
    net.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return net.to(device).eval().requires_grad_(False)


_ASSIM_GRID_CACHE: dict[str, torch.Tensor] = {}


@torch.no_grad()
def assimilate_3d(
    pred_vol: torch.Tensor,
    path: np.ndarray,
    obs: np.ndarray,
    l_xy: float = 12.0,
    l_z: float = 7.0,
    nugget: float = 0.35,
) -> torch.Tensor:
    """Anisotropic 3D Matern-3/2 observation residual assimilation (strictly truth-free)."""
    ok = np.isfinite(obs).all(1)
    if not ok.any():
        return pred_vol
    dev = pred_vol.device
    key = str(dev)
    if key not in _ASSIM_GRID_CACHE:
        idx = torch.arange(64, device=dev, dtype=torch.float32) + 0.5
        zz, yy, xx = torch.meshgrid(
            idx * float(SCALE[0]),
            idx * float(SCALE[1]),
            idx * float(SCALE[2]),
            indexing="ij",
        )
        _ASSIM_GRID_CACHE[key] = torch.stack([zz, yy, xx], dim=-1).reshape(-1, 3)
    q_all = _ASSIM_GRID_CACHE[key]
    p_ok = path[ok]
    v_ok = torch.as_tensor(obs[ok], device=dev, dtype=torch.float32)
    p_pred = pred_vol[:, p_ok[:, 0], p_ok[:, 1], p_ok[:, 2]].T
    res = (v_ok - p_pred).clamp(-15.0, 15.0)
    p_m = torch.as_tensor((p_ok + 0.5) * SCALE, device=dev, dtype=torch.float32)
    sc = torch.tensor([l_z, l_xy, l_xy], device=dev, dtype=torch.float32)
    ps = p_m / sc
    dp = torch.cdist(ps, ps)
    k_pp = (1.0 + dp) * torch.exp(-dp) + nugget * torch.eye(len(p_ok), device=dev, dtype=torch.float32)
    alpha = torch.linalg.solve(k_pp, res)
    corr = torch.empty((len(q_all), 3), device=dev, dtype=torch.float32)
    qs_all = q_all / sc
    for s in range(0, len(q_all), 32768):
        dq = torch.cdist(qs_all[s : s + 32768], ps)
        corr[s : s + len(dq)] = ((1.0 + dq) * torch.exp(-dq)) @ alpha
    return pred_vol + corr.T.reshape(3, 64, 64, 64)


def _random_walk_paths(space, starts: np.ndarray, budget: int, rng: np.random.Generator) -> np.ndarray:
    neighbors = [space.graph[j].indices for j in range(len(space.nodes))]
    paths = []
    for s in starts:
        u = int(s)
        seq = [u]
        seen = {u}
        while len(seq) < budget:
            legal = [v for v in neighbors[u] if v not in seen]
            if legal:
                u = int(legal[rng.integers(len(legal))])
            else:
                q = [u]
                vis = {u}
                nxt = u
                for cur in q:
                    if cur not in seen:
                        nxt = cur
                        break
                    for nb in neighbors[cur]:
                        if nb not in vis:
                            vis.add(nb)
                            q.append(nb)
                u = int(nxt)
            seq.append(u)
            seen.add(u)
        paths.append(space.nodes[seq])
    return np.stack(paths, axis=0)


@torch.no_grad()
def build_cache_shard(blocks: list[int], gpu_id: int = 0) -> None:
    device = f"cuda:{gpu_id}"
    torch.cuda.set_device(gpu_id)
    CACHE.mkdir(parents=True, exist_ok=True)
    mapper = frozen(device)
    channel = load_channel().to(device)
    raynet = load_raynet(device)
    policy = load_active_policy()

    t0 = time.time()
    for blk in blocks:
        assert blk not in TEST_BLOCKS, f"Test block {blk} must NEVER enter training or validation cache!"
        d = Path(f"dataset/block{blk}")
        map_files = sorted(d.glob("map*.npz"))
        n_maps = len(map_files)
        env = ActiveEnvironment(blk, device=device)
        z20 = np.where(env.space.nodes[:, 0] == 20)[0]
        pool = z20 if len(z20) >= n_maps else np.where(env.space.nodes[:, 0] >= 20)[0]
        rng = np.random.default_rng(800 + blk)
        starts_a = rng.choice(pool, n_maps, replace=False)
        starts_b = rng.choice(pool, n_maps, replace=False)
        _, paths_a, vals_a = env.fly(policy, starts_a, np.arange(n_maps), False)
        paths_b = _random_walk_paths(env.space, starts_b, env.budget, rng)
        maps_all = np.stack([np.load(f)["rss_dbm"] for f in map_files])
        vals_b = np.stack([maps_all[i, :, paths_b[i, :, 0], paths_b[i, :, 1], paths_b[i, :, 2]] for i in range(n_maps)])

        grid = torch.tensor(geometry(d).reshape(-1, 10), device=device)
        h = np.load(d / "geo.npz")["H"].astype(np.float32)
        wd = compute_signed_wall_dist(h)
        n_nodes = len(env.space.nodes)

        out_dir = CACHE / f"block{blk}"
        out_dir.mkdir(parents=True, exist_ok=True)
        for i in range(n_maps):
            if blk in VAL_BLOCKS:
                specs = [(r, paths_a[i], vals_a[i], "act") for r in (0.5, 1.0, 2.0, 3.0, 4.0, 5.0)]
            else:
                specs = [(r, paths_a[i], vals_a[i], "act") for r in (0.5, 1.0, 2.0, 3.0, 5.0)] + [
                    (r, paths_b[i], vals_b[i], "rw") for r in (2.0, 4.0)
                ]
            for r, p_full, v_full, tag in specs:
                r_tag = str(r).replace(".", "p")
                out_file = out_dir / f"m{i:02d}_r{r_tag}_{tag}.npz"
                if out_file.exists():
                    continue
                n = max(4, round(n_nodes * r / 100.0))
                p_sub, v_sub = p_full[:n], v_full[:n]
                x = torch.tensor(p_sub, device=device)
                p_feat = grid.view(64, 64, 64, 10)[x[:, 0], x[:, 1], x[:, 2]][None]
                v_feat = torch.tensor(v_sub, dtype=torch.float32, device=device)[None]
                direct = torch.cat([mapper(p_feat, v_feat, c[None])[0][0] for c in grid.split(16384)])
                direct_vol = direct.T.reshape(3, 64, 64, 64).cpu().numpy().astype(np.float16)
                phys_vol, _ = synthesize_raynet(p_sub, v_sub, raynet, channel, h, wd, device=device)
                np.savez(
                    out_file,
                    direct=direct_vol,
                    physical=phys_vol.cpu().numpy().astype(np.float16),
                    path=p_sub.astype(np.int16),
                    obs=v_sub.astype(np.float32),
                    map_id=np.int16(i),
                    rate=np.float32(r),
                )
        print(f"[GPU {gpu_id}] cached block{blk} ({time.time()-t0:.1f}s)", flush=True)


def ssim_loss_2d(pred: torch.Tensor, truth: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    B = pred.shape[0]
    m = mask.reshape(B * 3 * 64, 1, 64, 64).float()
    x = ((truth.reshape(B * 3 * 64, 1, 64, 64).masked_fill(m < 0.5, 0.0) + 110.0) / 130.0).clamp(0.0, 1.0) * m
    y = ((pred.reshape(B * 3 * 64, 1, 64, 64).masked_fill(m < 0.5, 0.0) + 110.0) / 130.0).clamp(0.0, 1.0) * m
    k = torch.arange(-5, 6, dtype=x.dtype, device=x.device)
    g = (-k.square() / 4.5).softmax(0)
    gx = g.view(1, 1, 1, 11)
    gy = g.view(1, 1, 11, 1)

    def blur(t: torch.Tensor) -> torch.Tensor:
        return F.conv2d(F.conv2d(t, gx, padding=(0, 5)), gy, padding=(5, 0))

    w = blur(m)
    keep = (m > 0.5) & (w >= 0.5)
    w_safe = w.clamp_min(1e-6)
    u = blur(x) / w_safe
    v = blur(y) / w_safe
    vx = (blur(x * x) / w_safe - u * u).clamp_min(0.0)
    vy = (blur(y * y) / w_safe - v * v).clamp_min(0.0)
    cov = blur(x * y) / w_safe - u * v
    score = ((2 * u * v + 0.01 ** 2) / (u * u + v * v + 0.01 ** 2)) * (
        (2 * cov + 0.03 ** 2) / (vx + vy + 0.03 ** 2)
    )
    return (1.0 - score[keep]).mean()


def grad_loss_3d(pred: torch.Tensor, truth: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    err = pred - truth
    loss = pred.new_tensor(0.0)
    for dim in (2, 3, 4):
        sl0 = [slice(None)] * 5
        sl1 = [slice(None)] * 5
        sl0[dim] = slice(None, -1)
        sl1[dim] = slice(1, None)
        both = mask[tuple(sl0)] & mask[tuple(sl1)]
        if both.any():
            loss = loss + (err[tuple(sl1)] - err[tuple(sl0)])[both].abs().mean()
    return loss / 3.0


def _load_split(blocks: list[int]):
    geo_map = {}
    truth_map = {}
    items = []
    for blk in blocks:
        assert blk not in TEST_BLOCKS, f"Test block {blk} must NEVER enter FusionRefiner3D!"
        d = Path(f"dataset/block{blk}")
        g = np.load(d / "geo.npz")
        h = g["H"].astype(np.float32)
        outdoor = (g["z"][:, None, None] > h).astype(np.float32)
        wd = compute_signed_wall_dist(h)
        geo_map[blk] = (h, outdoor, wd)
        for i, mf in enumerate(sorted(d.glob("map*.npz"))):
            a = np.load(mf)
            truth_map[(blk, i)] = a["rss_dbm"].astype(np.float32)
        for f in sorted((CACHE / f"block{blk}").glob("*.npz")):
            items.append((blk, f))
    return items, geo_map, truth_map


def _augment(x, direct, physical, truth, mask, rng):
    k = int(rng.integers(4))
    flip = bool(rng.integers(2))
    if k:
        x = torch.rot90(x, k, dims=(-2, -1))
        direct = torch.rot90(direct, k, dims=(-2, -1))
        physical = torch.rot90(physical, k, dims=(-2, -1))
        truth = torch.rot90(truth, k, dims=(-2, -1))
        mask = torch.rot90(mask, k, dims=(-2, -1))
    if flip:
        x = torch.flip(x, dims=(-1,))
        direct = torch.flip(direct, dims=(-1,))
        physical = torch.flip(physical, dims=(-1,))
        truth = torch.flip(truth, dims=(-1,))
        mask = torch.flip(mask, dims=(-1,))
    return x, direct, physical, truth, mask


def train_refiner(epochs: int = 28, batch_size: int = 4, lr: float = 1.0e-3, device: str = "cuda:0") -> None:
    torch.manual_seed(707)
    rng = np.random.default_rng(707)
    dev = torch.device(device)
    if dev.type == "cuda":
        torch.cuda.set_device(dev)

    train_items, geo_tr, truth_tr = _load_split(list(TRAIN_BLOCKS))
    val_items, geo_va, truth_va = _load_split(list(VAL_BLOCKS))
    print(f"FusionRefiner3D: {len(train_items)} train, {len(val_items)} val", flush=True)

    val_cache = []
    for blk, f in val_items:
        a = np.load(f)
        mid = int(a["map_id"])
        h, outdoor, wd = geo_va[blk]
        val_cache.append(
            (a["direct"].astype(np.float32), a["physical"].astype(np.float32), a["path"], a["obs"], h, outdoor, wd, truth_va[(blk, mid)])
        )

    net = FusionRefiner3D().to(dev)
    print(f"FusionRefiner3D params: {sum(p.numel() for p in net.parameters()):,}", flush=True)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=2e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs, eta_min=5e-5)

    z_weight = torch.ones((1, 1, 64, 1, 1), device=dev, dtype=torch.float32)
    z_weight[:, :, :10] = 3.0
    z_weight[:, :, 10:16] = 1.8

    @torch.no_grad()
    def evaluate_val():
        net.eval()
        tot_cnt = tot_sse = tot_cen = tot_ssim = 0.0
        low_cnt = low_sse = low_cen = low_ssim = 0.0
        high_cnt = high_sse = 0.0
        z0_cnt = z0_sse = 0.0
        low_idx = np.concatenate([np.arange(b * 64, b * 64 + 10) for b in range(3)])
        high_idx = np.concatenate([np.arange(b * 64 + 20, (b + 1) * 64) for b in range(3)])
        z0_idx = np.array([0, 64, 128])
        for d_np, p_np, path, obs, h, outdoor, wd, ref in val_cache:
            direct = torch.as_tensor(d_np, device=dev)
            phys = torch.as_tensor(p_np, device=dev)
            x, phys_ass = build_refiner_input(direct, phys, path, obs, h, outdoor, wd, device=dev)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                pred = net(x[None], direct[None], phys_ass[None])[0].float()
            truth = torch.as_tensor(ref, device=dev).reshape(-1, 64, 64)
            mask = truth.isfinite()
            rows = metrics(truth, pred.reshape(-1, 64, 64), mask).cpu().numpy()
            tot_cnt += rows[:, 0].sum()
            tot_sse += rows[:, 2].sum()
            tot_cen += rows[:, 1].sum()
            tot_ssim += rows[:, 4].sum()
            low_cnt += rows[low_idx, 0].sum()
            low_sse += rows[low_idx, 2].sum()
            low_cen += rows[low_idx, 1].sum()
            low_ssim += rows[low_idx, 4].sum()
            high_cnt += rows[high_idx, 0].sum()
            high_sse += rows[high_idx, 2].sum()
            z0_cnt += rows[z0_idx, 0].sum()
            z0_sse += rows[z0_idx, 2].sum()
        return (
            float(np.sqrt(tot_sse / tot_cnt)),
            float(tot_ssim / tot_cen),
            float(np.sqrt(low_sse / low_cnt)),
            float(low_ssim / low_cen),
            float(np.sqrt(high_sse / high_cnt)),
            float(np.sqrt(z0_sse / max(z0_cnt, 1.0))),
        )

    # Evaluate physics-only baseline (step 0)
    f0, fs0, l0, ls0, h0, z00 = evaluate_val()
    print(f"ep 00 (init) | val full={f0:.4f} SSIM={fs0:.4f} | low={l0:.4f} z0={z00:.4f} | high={h0:.4f}", flush=True)

    best_score = 1e9
    t0 = time.time()
    for ep in range(1, epochs + 1):
        net.train()
        order = rng.permutation(len(train_items))
        ep_loss = 0.0
        steps = 0
        for s in range(0, len(order), batch_size):
            batch_idx = order[s : s + batch_size]
            xs, ds, ps, ts, ms = [], [], [], [], []
            for idx in batch_idx:
                blk, f = train_items[int(idx)]
                a = np.load(f)
                mid = int(a["map_id"])
                h, outdoor, wd = geo_tr[blk]
                direct = torch.as_tensor(a["direct"].astype(np.float32), device=dev)
                phys = torch.as_tensor(a["physical"].astype(np.float32), device=dev)
                x, phys_ass = build_refiner_input(direct, phys, a["path"], a["obs"], h, outdoor, wd, device=dev)
                ref = torch.as_tensor(truth_tr[(blk, mid)], device=dev)
                m = ref.isfinite()
                x, direct, phys_ass, ref, m = _augment(x, direct, phys_ass, ref, m, rng)
                xs.append(x)
                ds.append(direct)
                ps.append(phys_ass)
                ts.append(ref)
                ms.append(m)
            x = torch.stack(xs)
            direct = torch.stack(ds)
            phys = torch.stack(ps)
            truth = torch.stack(ts)
            mask = torch.stack(ms)
            t_clean = truth.masked_fill(~mask, 0.0)

            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                pred = net(x, direct, phys)
            pred = pred.float()

            err = pred - t_clean
            tail_w = 1.0 + 0.5 * (err.detach().abs() > 4.0).float()
            w_vox = z_weight * tail_w * mask.float()
            l_huber = (F.smooth_l1_loss(pred, t_clean, beta=1.5, reduction="none") * w_vox).sum() / w_vox.sum()
            l_mse = ((err * err) * w_vox).sum() / w_vox.sum()
            l_grad = grad_loss_3d(pred, t_clean, mask)
            l_ssim = ssim_loss_2d(pred, t_clean, mask)
            # Sample-point consistency loss at observed UAV waypoints (sample_mask is channel 12)
            sm = x[:, 12:13] > 0.5
            sm3 = sm.expand_as(mask) & mask
            l_obs = err[sm3].abs().mean() if sm3.any() else pred.new_tensor(0.0)
            loss = l_huber + 0.08 * l_mse + 0.25 * l_grad + 1.5 * l_ssim + 0.25 * l_obs

            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
            opt.step()
            ep_loss += loss.item()
            steps += 1
        sched.step()

        if ep == 1 or ep % 2 == 0 or ep == epochs:
            f_rmse, f_ssim, l_rmse, l_ssim, h_rmse, z0_rmse = evaluate_val()
            score = f_rmse + 0.40 * l_rmse - 15.0 * f_ssim
            tag = ""
            if score < best_score:
                best_score = score
                torch.save(net.state_dict(), "checkpoints/fusion_refiner3d.pt")
                tag = " *BEST*"
            print(
                f"ep {ep:02d}/{epochs} ({time.time()-t0:5.1f}s) loss={ep_loss/steps:.4f} | "
                f"val full={f_rmse:.4f} SSIM={f_ssim:.4f} | low={l_rmse:.4f} z0={z0_rmse:.4f} | high={h_rmse:.4f}{tag}",
                flush=True,
            )


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "train"
    if cmd == "cache":
        gpu_id = int(sys.argv[2])
        blocks = [int(x) for x in sys.argv[3].split(",")]
        build_cache_shard(blocks, gpu_id=gpu_id)
    elif cmd == "train":
        ep = int(sys.argv[2]) if len(sys.argv) > 2 else 30
        dev = sys.argv[3] if len(sys.argv) > 3 else "cuda:0"
        train_refiner(epochs=ep, device=dev)
