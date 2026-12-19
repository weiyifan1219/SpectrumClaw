"""Physics-informed 3D urban ray-propagation surrogate (RayNet3D).

Combines analytical ITU-R P.526 multi-band Fresnel-Kirchhoff knife-edge diffraction,
exact 3D ray-marching obstruction geometry, and signed street-canyon wall distance
with a 4-scale 3D Residual U-Net trained strictly on the 20 TRAIN blocks' Sionna RT
single-emitter 3D impulse responses (validated on 4 VAL blocks; 4 TEST blocks never seen).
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

from dataset.splits import LAYOUTS_PER_SPLIT, TEST_BLOCKS, TRAIN_BLOCKS, VAL_BLOCKS, split_of
from online.policy import SCALE

FREQS_MHZ = np.array([700.0, 2600.0, 4900.0], dtype=np.float32)
WAVELENGTHS_M = (299.792458 / FREQS_MHZ).astype(np.float32)
FS_DB = (-20.0 * np.log10(4.0 * np.pi * FREQS_MHZ / 299.792458)).astype(np.float32)


def compute_signed_wall_dist(h: np.ndarray) -> np.ndarray:
    """Signed 2D Euclidean distance to nearest building wall in meters (+ outdoor, - indoor)."""
    cell_m = float(SCALE[1])
    bldg = h > 0.5
    if not bldg.any():
        return np.full(h.shape, 40.0, dtype=np.float32)
    if bldg.all():
        return np.full(h.shape, -40.0, dtype=np.float32)
    d_out = distance_transform_edt(~bldg) * cell_m
    d_in = distance_transform_edt(bldg) * cell_m
    return np.where(bldg, -d_in, d_out).astype(np.float32)


def dihedral_block(
    h: np.ndarray,
    src_zyx: np.ndarray,
    watts: np.ndarray,
    k: int,
    flip: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact Maxwell-invariant D4 symmetry on (y, x) plane for (H, source_zyx, watts)."""
    h_t = np.rot90(h, k, axes=(0, 1)) if k else h
    w_t = np.rot90(watts, k, axes=(-2, -1)) if k else watts
    z, y, x = float(src_zyx[0]), float(src_zyx[1]), float(src_zyx[2])
    for _ in range(k % 4):
        y, x = 150.0 - x, y
    if flip:
        h_t = np.flip(h_t, axis=1)
        w_t = np.flip(w_t, axis=-1)
        x = 150.0 - x
    return (
        np.ascontiguousarray(h_t, dtype=np.float32),
        np.array([z, y, x], dtype=np.float32),
        np.ascontiguousarray(w_t, dtype=np.float32),
    )


_GRID_CACHE: dict[str, torch.Tensor] = {}


def _voxel_coords_m(device: str | torch.device) -> torch.Tensor:
    key = str(device)
    if key not in _GRID_CACHE:
        idx = torch.arange(64, device=device, dtype=torch.float32) + 0.5
        zz, yy, xx = torch.meshgrid(
            idx * float(SCALE[0]),
            idx * float(SCALE[1]),
            idx * float(SCALE[2]),
            indexing="ij",
        )
        _GRID_CACHE[key] = torch.stack([zz, yy, xx], dim=-1).reshape(-1, 3)  # (262144, 3)
    return _GRID_CACHE[key]


@torch.no_grad()
def build_ray_volume(
    source_zyx: torch.Tensor,
    h_t: torch.Tensor,
    wall_dist_t: torch.Tensor,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Build (21, 64, 64, 64) physics+geometry features and (3, 64, 64, 64) analytical baseline dB."""
    dev = h_t.device
    q_all = _voxel_coords_m(dev)  # (262144, 3)
    n_vox = q_all.shape[0]
    u = (torch.arange(1, 49, device=dev, dtype=torch.float32) / 49.0)[None, :]  # (1, 48)
    lam = torch.as_tensor(WAVELENGTHS_M, device=dev, dtype=torch.float32)[None, :]  # (1, 3)
    fs = torch.as_tensor(FS_DB, device=dev, dtype=torch.float32)[None, :]  # (1, 3)
    inv_sy = 1.0 / float(SCALE[1])
    inv_sx = 1.0 / float(SCALE[2])

    feat_chunks = []
    base_chunks = []
    chunk = 65536
    src = source_zyx.to(dev, dtype=torch.float32).view(1, 3)

    for s in range(0, n_vox, chunk):
        q = q_all[s : s + chunk]
        delta = src - q  # (M, 3)
        d = (delta.square().sum(-1) + 0.9).sqrt()  # (M,)
        dir_vec = delta / d[:, None]

        # 48-sample 3D ray marching along q -> source
        ry = ((q[:, 1:2] + delta[:, 1:2] * u) * inv_sy).long().clamp_(0, 63)
        rx = ((q[:, 2:3] + delta[:, 2:3] * u) * inv_sx).long().clamp_(0, 63)
        rz = q[:, 0:1] + delta[:, 0:1] * u
        excess = h_t[ry, rx] - rz  # (M, 48)

        mx, argmax_u = excess.max(dim=1)  # (M,)
        obstruct = excess > 0.0
        los_flag = (mx <= 0.0).float()
        obs_frac = obstruct.float().mean(dim=1)
        n_trans = (obstruct[:, 1:] != obstruct[:, :-1]).float().sum(dim=1) / 5.0
        seg0 = excess[:, :12].amax(dim=1).clamp(-12.0, 24.0) / 12.0
        seg1 = excess[:, 12:36].amax(dim=1).clamp(-12.0, 24.0) / 12.0
        seg2 = excess[:, 36:].amax(dim=1).clamp(-12.0, 24.0) / 12.0

        # Exact ITU-R P.526 Fresnel-Kirchhoff knife-edge diffraction loss per band
        u_star = (argmax_u.float() + 1.0) / 49.0
        d1 = u_star * d
        d2 = (1.0 - u_star) * d
        geom_fac = torch.sqrt((2.0 * d / (d1 * d2).clamp_min(1.0)).clamp_max(20.0))[:, None]
        nu = (mx.clamp(-12.0, 30.0)[:, None] * geom_fac) / torch.sqrt(lam)  # (M, 3)
        t_ke = nu - 0.1
        j_loss = torch.where(
            nu > -0.78,
            6.9 + 20.0 * torch.log10((t_ke * t_ke + 1.0).sqrt() + t_ke),
            torch.zeros_like(nu),
        ).clamp(0.0, 38.0)

        base_db = fs - 20.0 * torch.log10(d)[:, None] - j_loss  # (M, 3)

        ray_f = torch.cat(
            [
                (d.log() / 5.0)[:, None],
                (d / 100.0)[:, None],
                dir_vec,  # dz/d, dy/d, dx/d (3)
                (q[:, 0] / 50.0)[:, None],
                torch.full((len(q), 1), float(src[0, 0]) / 30.0, device=dev, dtype=torch.float32),
                los_flag[:, None],
                (mx.clamp(-12.0, 24.0) / 12.0)[:, None],
                obs_frac[:, None],
                n_trans[:, None],
                seg0[:, None],
                seg1[:, None],
                seg2[:, None],
                j_loss / 20.0,  # (M, 3)
            ],
            dim=1,
        )  # (M, 17)
        feat_chunks.append(ray_f)
        base_chunks.append(base_db)

    ray_vol = torch.cat(feat_chunks, dim=0).T.reshape(17, 64, 64, 64)
    base_vol = torch.cat(base_chunks, dim=0).T.reshape(3, 64, 64, 64)

    z_m = (torch.arange(64, device=dev, dtype=torch.float32) + 0.5) * float(SCALE[0])
    outdoor = (z_m[:, None, None] > h_t[None, :, :]).float()[None]
    z_rel = ((z_m[:, None, None] - h_t[None, :, :]) / 30.0).clamp(-1.0, 2.0)[None]
    h_norm = (h_t / 30.0)[None, None].expand(1, 64, 64, 64)
    w_norm = (wall_dist_t / 20.0).clamp(-1.0, 2.0)[None, None].expand(1, 64, 64, 64)

    x_vol = torch.cat([ray_vol, outdoor, z_rel, h_norm, w_norm], dim=0)  # (21, 64, 64, 64)
    return x_vol, base_vol


class ResBlock3D(nn.Module):
    def __init__(self, c_in: int, c_out: int, groups: int = 8, dropout: float = 0.0):
        super().__init__()
        layers: list[nn.Module] = [
            nn.Conv3d(c_in, c_out, 3, padding=1, bias=False),
            nn.GroupNorm(min(groups, c_out), c_out),
            nn.SiLU(inplace=True),
        ]
        if dropout > 0.0:
            layers.append(nn.Dropout3d(dropout))
        layers.extend(
            [
                nn.Conv3d(c_out, c_out, 3, padding=1, bias=False),
                nn.GroupNorm(min(groups, c_out), c_out),
                nn.SiLU(inplace=True),
            ]
        )
        self.net = nn.Sequential(*layers)
        self.skip = nn.Conv3d(c_in, c_out, 1, bias=False) if c_in != c_out else nn.Identity()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x) + self.skip(x)


class RayNet3D(nn.Module):
    """4-scale 3D Residual U-Net predicting multi-band residual excess gain (dB) on top of FSPL - J(nu)."""

    def __init__(self, in_ch: int = 21, base: int = 24):
        super().__init__()
        self.enc1 = ResBlock3D(in_ch, base)
        self.enc2 = ResBlock3D(base, base * 2)
        self.enc3 = ResBlock3D(base * 2, base * 4)
        self.enc4 = ResBlock3D(base * 4, base * 6, dropout=0.05)
        self.dec3 = ResBlock3D(base * 6 + base * 4, base * 4)
        self.dec2 = ResBlock3D(base * 4 + base * 2, base * 2)
        self.dec1 = ResBlock3D(base * 2 + base, base)
        self.head = nn.Conv3d(base, 3, 1)
        nn.init.zeros_(self.head.weight)
        nn.init.zeros_(self.head.bias)

    def forward(self, x: torch.Tensor, base_gain_db: torch.Tensor) -> torch.Tensor:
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
        delta = 35.0 * torch.tanh(self.head(d1) / 35.0)
        return base_gain_db + delta


def load_raynet(device: str = "cuda", path: str | Path = "checkpoints/raynet3d.pt") -> RayNet3D:
    net = RayNet3D()
    net.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return net.to(device).eval().requires_grad_(False)


def _grad_loss_3d(pred: torch.Tensor, truth: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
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


def _load_high_split(blocks: list[int]) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    records = []
    for blk in blocks:
        assert blk not in TEST_BLOCKS, f"Test block {blk} must NEVER enter RayNet3D training or validation!"
        d = Path(f"dataset/block{blk}")
        h = np.load(d / "geo.npz")["H"].astype(np.float32)
        n_lay = LAYOUTS_PER_SPLIT[split_of(blk)]
        for lid in range(n_lay):
            hi = np.load(d / f"layout{lid}.npz")
            watts = hi["watts"]  # (3, 4, 64, 64, 64)
            tx = hi["tx"]  # (4, 3) centered (x, y, z)
            for j in range(len(tx)):
                src_zyx = np.array([tx[j, 2], tx[j, 1] + 75.0, tx[j, 0] + 75.0], dtype=np.float32)
                records.append((h, src_zyx, watts[:, j].astype(np.float32)))
    return records


def train_raynet(epochs: int = 100, batch_size: int = 2, lr: float = 1.5e-3, device: str = "cuda:0") -> None:
    torch.manual_seed(512)
    rng = np.random.default_rng(512)
    dev = torch.device(device)
    if dev.type == "cuda":
        torch.cuda.set_device(dev)

    train_recs = _load_high_split(list(TRAIN_BLOCKS))
    val_recs = _load_high_split(list(VAL_BLOCKS))
    print(f"RayNet3D: {len(train_recs)} train volumes (x8 D4 = {len(train_recs)*8}), {len(val_recs)} val volumes", flush=True)

    # Prebuild val inputs on device
    val_tensors = []
    z_axis = (np.arange(64, dtype=np.float32) + 0.5) * float(SCALE[0])
    for h, src_zyx, w in val_recs:
        wd = compute_signed_wall_dist(h)
        h_t = torch.as_tensor(h, device=dev)
        wd_t = torch.as_tensor(wd, device=dev)
        src_t = torch.as_tensor(src_zyx, device=dev)
        x_v, base_v = build_ray_volume(src_t, h_t, wd_t)
        outdoor = z_axis[:, None, None] > h[None, :, :]
        valid = (w > 1e-25) & outdoor[None]
        target_db = np.where(valid, 10.0 * np.log10(np.maximum(w, 1e-25)), 0.0).astype(np.float32)
        val_tensors.append((x_v[None], base_v[None], torch.as_tensor(target_db, device=dev)[None], torch.as_tensor(valid, device=dev)[None]))

    net = RayNet3D().to(dev)
    print(f"RayNet3D params: {sum(p.numel() for p in net.parameters()):,}", flush=True)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=3e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs, eta_min=5e-5)

    z_weight = torch.ones((1, 1, 64, 1, 1), device=dev, dtype=torch.float32)
    z_weight[:, :, :10] = 4.0
    z_weight[:, :, 10:16] = 2.0

    @torch.no_grad()
    def eval_val() -> tuple[float, float, float, float]:
        net.eval()
        sse_f = cnt_f = sse_l15 = cnt_l15 = sse_l10 = cnt_l10 = sse_h = cnt_h = 0.0
        for xv, bv, tv, mv in val_tensors:
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                pred = net(xv, bv)
            err2 = (pred.float() - tv).square()
            sse_f += err2[mv].sum().item()
            cnt_f += mv.sum().item()
            m15 = mv[:, :, :15]
            sse_l15 += err2[:, :, :15][m15].sum().item()
            cnt_l15 += m15.sum().item()
            m10 = mv[:, :, :10]
            sse_l10 += err2[:, :, :10][m10].sum().item()
            cnt_l10 += m10.sum().item()
            mh = mv[:, :, 32:]
            sse_h += err2[:, :, 32:][mh].sum().item()
            cnt_h += mh.sum().item()
        return (
            float(np.sqrt(sse_f / max(cnt_f, 1.0))),
            float(np.sqrt(sse_l15 / max(cnt_l15, 1.0))),
            float(np.sqrt(sse_l10 / max(cnt_l10, 1.0))),
            float(np.sqrt(sse_h / max(cnt_h, 1.0))),
        )

    Path("checkpoints").mkdir(exist_ok=True)
    best_score = 1e9
    t0 = time.time()
    for ep in range(1, epochs + 1):
        net.train()
        order = rng.permutation(len(train_recs))
        ep_loss = 0.0
        steps = 0
        for s in range(0, len(order), batch_size):
            b_idx = order[s : s + batch_size]
            xs, bs, ts, ms = [], [], [], []
            for idx in b_idx:
                h, src_zyx, w = train_recs[int(idx)]
                k = int(rng.integers(4))
                flip = bool(rng.integers(2))
                h_a, src_a, w_a = dihedral_block(h, src_zyx, w, k, flip)
                wd_a = compute_signed_wall_dist(h_a)
                h_t = torch.as_tensor(h_a, device=dev)
                wd_t = torch.as_tensor(wd_a, device=dev)
                src_t = torch.as_tensor(src_a, device=dev)
                xv, bv = build_ray_volume(src_t, h_t, wd_t)
                outdoor = z_axis[:, None, None] > h_a[None, :, :]
                valid = (w_a > 1e-25) & outdoor[None]
                target_db = np.where(valid, 10.0 * np.log10(np.maximum(w_a, 1e-25)), 0.0).astype(np.float32)
                xs.append(xv)
                bs.append(bv)
                ts.append(torch.as_tensor(target_db, device=dev))
                ms.append(torch.as_tensor(valid, device=dev))
            x_b = torch.stack(xs)
            b_b = torch.stack(bs)
            t_b = torch.stack(ts)
            m_b = torch.stack(ms)

            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                pred = net(x_b, b_b)
            pred = pred.float()
            w_vox = z_weight * m_b.float()
            err = pred - t_b
            l_huber = (F.smooth_l1_loss(pred, t_b, beta=1.5, reduction="none") * w_vox).sum() / w_vox.sum()
            l_mse = ((err * err) * w_vox).sum() / w_vox.sum()
            l_grad = _grad_loss_3d(pred, t_b, m_b)
            loss = l_huber + 0.12 * l_mse + 0.20 * l_grad

            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
            opt.step()
            ep_loss += loss.item()
            steps += 1
        sched.step()

        if ep == 1 or ep % 5 == 0 or ep == epochs:
            f_r, l15_r, l10_r, h_r = eval_val()
            score = f_r + 0.45 * l10_r
            tag = ""
            if score < best_score:
                best_score = score
                torch.save(net.state_dict(), "checkpoints/raynet3d.pt")
                tag = " *BEST*"
            print(
                f"ep {ep:03d}/{epochs} ({time.time()-t0:5.1f}s) loss={ep_loss/steps:.4f} | "
                f"val full={f_r:.3f} low15={l15_r:.3f} low10={l10_r:.3f} high={h_r:.3f} dB{tag}",
                flush=True,
            )


if __name__ == "__main__":
    ep = int(sys.argv[1]) if len(sys.argv) > 1 else 140
    dev = sys.argv[2] if len(sys.argv) > 2 else "cuda:0"
    train_raynet(epochs=ep, device=dev)
