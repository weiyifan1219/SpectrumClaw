"""Fair baseline reconstructors for 3D multi-band urban REM comparison.

Includes:
  - IDW (3D Inverse Distance Weighting, p=2.0)
  - KNN (3D Distance-Weighted k-Nearest Neighbors, k=8)
  - Kriging (3D Ordinary Kriging, Exponential Variogram)
  - RadioUNet2D (Building-aware 2D U-Net adapted to 3D multi-band slices)
  - ViTREM2D (Patch-based Vision Transformer Encoder-Decoder)

Both deep baselines are trained strictly on the 20 TRAIN blocks, validated on 4 VAL blocks,
and never touch the 4 held-out TEST blocks.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
import numpy as np
import torch
from torch import nn
import torch.nn.functional as F

from dataset.splits import TEST_BLOCKS, TRAIN_BLOCKS, VAL_BLOCKS
from learning.raynet import compute_signed_wall_dist
from online.policy import SCALE

CACHE = Path("results/cache")


_GRID_M_CACHE: dict[str, torch.Tensor] = {}


def _grid_coords_m(device: str | torch.device) -> torch.Tensor:
    key = str(device)
    if key not in _GRID_M_CACHE:
        idx = torch.arange(64, device=device, dtype=torch.float32) + 0.5
        zz, yy, xx = torch.meshgrid(
            idx * float(SCALE[0]),
            idx * float(SCALE[1]),
            idx * float(SCALE[2]),
            indexing="ij",
        )
        _GRID_M_CACHE[key] = torch.stack([zz, yy, xx], dim=-1).reshape(-1, 3)
    return _GRID_M_CACHE[key]


@torch.no_grad()
def predict_idw_3d(
    path: np.ndarray,
    obs: np.ndarray,
    outdoor_mask: np.ndarray,
    device: str = "cuda",
    power: float = 2.0,
) -> np.ndarray:
    """Vectorized 3D Inverse Distance Weighting on GPU."""
    ok = np.isfinite(obs).all(1)
    p_m = torch.as_tensor((path[ok] + 0.5) * SCALE, device=device, dtype=torch.float32)
    v_t = torch.as_tensor(obs[ok], device=device, dtype=torch.float32)  # (N, 3)
    q_all = _grid_coords_m(device)
    out = torch.empty((len(q_all), 3), device=device, dtype=torch.float32)
    chunk = 32768
    for s in range(0, len(q_all), chunk):
        q = q_all[s : s + chunk]
        d = torch.cdist(q, p_m)  # (M, N)
        w = 1.0 / (d.pow(power) + 1e-4)
        out[s : s + len(q)] = (w @ v_t) / w.sum(dim=1, keepdim=True)
    vol = out.T.reshape(3, 64, 64, 64).cpu().numpy().astype(np.float32)
    vol[:, outdoor_mask < 0.5] = np.nan
    return vol


@torch.no_grad()
def predict_knn_3d(
    path: np.ndarray,
    obs: np.ndarray,
    outdoor_mask: np.ndarray,
    device: str = "cuda",
    k: int = 8,
) -> np.ndarray:
    """Vectorized 3D Distance-Weighted K-Nearest Neighbors on GPU."""
    ok = np.isfinite(obs).all(1)
    p_m = torch.as_tensor((path[ok] + 0.5) * SCALE, device=device, dtype=torch.float32)
    v_t = torch.as_tensor(obs[ok], device=device, dtype=torch.float32)
    k_eff = min(k, len(p_m))
    q_all = _grid_coords_m(device)
    out = torch.empty((len(q_all), 3), device=device, dtype=torch.float32)
    chunk = 32768
    for s in range(0, len(q_all), chunk):
        q = q_all[s : s + chunk]
        d = torch.cdist(q, p_m)
        dk, idx = torch.topk(d, k_eff, dim=1, largest=False)
        w = 1.0 / (dk + 1e-3)
        w = w / w.sum(dim=1, keepdim=True)
        vk = v_t[idx]  # (M, k, 3)
        out[s : s + len(q)] = (w[:, :, None] * vk).sum(dim=1)
    vol = out.T.reshape(3, 64, 64, 64).cpu().numpy().astype(np.float32)
    vol[:, outdoor_mask < 0.5] = np.nan
    return vol


@torch.no_grad()
def predict_kriging_3d(
    path: np.ndarray,
    obs: np.ndarray,
    outdoor_mask: np.ndarray,
    device: str = "cuda",
    length_scale: float = 28.0,
    sill: float = 25.0,
    nugget: float = 0.4,
) -> np.ndarray:
    """Exact global 3D Ordinary Kriging with isotropic exponential variogram on GPU."""
    ok = np.isfinite(obs).all(1)
    p_ok = path[ok]
    v_ok = obs[ok]
    if len(p_ok) < 2:
        fill = np.nanmean(v_ok, axis=0) if len(v_ok) > 0 else np.zeros(3, dtype=np.float32)
        vol = np.broadcast_to(fill[:, None, None, None], (3, 64, 64, 64)).astype(np.float32).copy()
        vol[:, outdoor_mask < 0.5] = np.nan
        return vol

    p_m = torch.as_tensor((p_ok + 0.5) * SCALE, device=device, dtype=torch.float32)
    p_m64 = p_m.to(torch.float64)
    v_t = torch.as_tensor(v_ok, device=device, dtype=torch.float32)  # (N, 3)
    n_obs = len(p_m)

    d_pp = torch.cdist(p_m64, p_m64)
    c_pp = sill * torch.exp(-d_pp / length_scale) + nugget * torch.eye(n_obs, device=device, dtype=torch.float64)
    a_mat = torch.zeros((n_obs + 1, n_obs + 1), device=device, dtype=torch.float64)
    a_mat[:n_obs, :n_obs] = c_pp
    a_mat[:n_obs, n_obs] = 1.0
    a_mat[n_obs, :n_obs] = 1.0
    a_inv = torch.linalg.pinv(a_mat).to(torch.float32)

    q_all = _grid_coords_m(device)
    out = torch.empty((len(q_all), 3), device=device, dtype=torch.float32)
    chunk = 32768
    for s in range(0, len(q_all), chunk):
        q = q_all[s : s + chunk]
        d_qp = torch.cdist(q, p_m)
        c_qp = sill * torch.exp(-d_qp / length_scale)
        rhs = torch.cat([c_qp, torch.ones((len(q), 1), device=device, dtype=torch.float32)], dim=1)
        w = (rhs @ a_inv.T)[:, :n_obs]
        out[s : s + len(q)] = w @ v_t

    vol = out.T.reshape(3, 64, 64, 64).cpu().numpy().astype(np.float32)
    vol[:, outdoor_mask < 0.5] = np.nan
    return vol


@torch.no_grad()
def build_slice_baseline_inputs(
    path: np.ndarray,
    obs: np.ndarray,
    h: np.ndarray,
    outdoor_mask: np.ndarray,
    device: str | torch.device = "cuda",
    wall_dist_2d: np.ndarray | None = None,
) -> torch.Tensor:
    """Build (64, 11, 64, 64) strictly observable + geometry inputs for 2D slice baselines (RadioUNet & ViT).

    Channels: [out_m(1), h_norm(1), z_rel(1), wall_dist(1), z_norm(1), sm(1),
               idw_val(3), nn_dist(1), obs_density(1)] -> 11 channels.
    """
    dev = torch.device(device)
    ok = np.isfinite(obs).all(1)
    p_ok = path[ok]
    v_ok = obs[ok]
    p_m = torch.as_tensor((p_ok + 0.5) * SCALE, device=dev, dtype=torch.float32)
    v_t = torch.as_tensor(v_ok, device=dev, dtype=torch.float32)
    q_all = _grid_coords_m(dev)

    idw_val = torch.empty((len(q_all), 3), device=dev, dtype=torch.float32)
    nn_dist = torch.empty((len(q_all),), device=dev, dtype=torch.float32)
    obs_dens = torch.empty((len(q_all),), device=dev, dtype=torch.float32)
    chunk = 32768
    for s in range(0, len(q_all), chunk):
        q = q_all[s : s + chunk]
        d = torch.cdist(q, p_m)
        min_d, _ = d.min(dim=1)
        nn_dist[s : s + len(q)] = min_d
        w = 1.0 / (d.square() + 1.0)
        idw_val[s : s + len(q)] = (w @ v_t) / w.sum(dim=1, keepdim=True)
        obs_dens[s : s + len(q)] = torch.exp(-d / 20.0).sum(dim=1)

    idw_val_vol = ((idw_val.T.reshape(3, 64, 64, 64) + 60.0) / 30.0).permute(1, 0, 2, 3)  # (64, 3, 64, 64)
    nn_dist_vol = (nn_dist.reshape(64, 1, 64, 64) / 40.0).clamp(0.0, 2.0)
    obs_dens_vol = (obs_dens.reshape(64, 1, 64, 64) / 5.0).clamp(0.0, 2.0)

    sm = torch.zeros((64, 1, 64, 64), device=dev, dtype=torch.float32)
    if len(p_ok):
        pt = torch.as_tensor(p_ok, device=dev, dtype=torch.long)
        sm[pt[:, 0], 0, pt[:, 1], pt[:, 2]] = 1.0

    if wall_dist_2d is None:
        wall_dist_2d = compute_signed_wall_dist(h)
    out_m = torch.as_tensor(outdoor_mask, device=dev, dtype=torch.float32)[:, None, :, :]
    h_t = torch.as_tensor(h, device=dev, dtype=torch.float32)
    h_norm = (h_t / 30.0)[None, None].expand(64, 1, 64, 64)
    z_m = (torch.arange(64, device=dev, dtype=torch.float32) + 0.5) * float(SCALE[0])
    z_rel = ((z_m[:, None, None] - h_t[None, :, :]) / 30.0).clamp(-1.0, 2.0)[:, None, :, :]
    w_norm = (torch.as_tensor(wall_dist_2d, device=dev, dtype=torch.float32) / 20.0).clamp(-1.0, 2.0)[None, None].expand(64, 1, 64, 64)
    z_norm = (torch.arange(64, device=dev, dtype=torch.float32) / 63.0)[:, None, None, None].expand(64, 1, 64, 64)

    return torch.cat(
        [out_m, h_norm, z_rel, w_norm, z_norm, sm, idw_val_vol, nn_dist_vol, obs_dens_vol], dim=1
    )  # (64, 11, 64, 64)


class _Conv2DBlock(nn.Module):
    def __init__(self, c_in: int, c_out: int):
        super().__init__()
        self.net = nn.Sequential(
            nn.Conv2d(c_in, c_out, 3, padding=1, bias=False),
            nn.GroupNorm(min(8, c_out), c_out),
            nn.ReLU(inplace=True),
            nn.Conv2d(c_out, c_out, 3, padding=1, bias=False),
            nn.GroupNorm(min(8, c_out), c_out),
            nn.ReLU(inplace=True),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


class RadioUNet2D(nn.Module):
    """Classic 4-level building-aware 2D RadioUNet adapted to 3-band urban REM slices."""

    def __init__(self, in_ch: int = 11, base: int = 32):
        super().__init__()
        self.e1 = _Conv2DBlock(in_ch, base)
        self.e2 = _Conv2DBlock(base, base * 2)
        self.e3 = _Conv2DBlock(base * 2, base * 4)
        self.e4 = _Conv2DBlock(base * 4, base * 8)
        self.d3 = _Conv2DBlock(base * 8 + base * 4, base * 4)
        self.d2 = _Conv2DBlock(base * 4 + base * 2, base * 2)
        self.d1 = _Conv2DBlock(base * 2 + base, base)
        self.head = nn.Conv2d(base, 3, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        e1 = self.e1(x)
        e2 = self.e2(F.max_pool2d(e1, 2))
        e3 = self.e3(F.max_pool2d(e2, 2))
        e4 = self.e4(F.max_pool2d(e3, 2))
        d3 = self.d3(torch.cat([F.interpolate(e4, scale_factor=2, mode="bilinear", align_corners=False), e3], dim=1))
        d2 = self.d2(torch.cat([F.interpolate(d3, scale_factor=2, mode="bilinear", align_corners=False), e2], dim=1))
        d1 = self.d1(torch.cat([F.interpolate(d2, scale_factor=2, mode="bilinear", align_corners=False), e1], dim=1))
        # Predict residual on top of normalized 3D IDW observation prior (x[:, 6:9])
        return (x[:, 6:9] * 30.0 - 60.0) + self.head(d1) * 15.0


class ViTREM2D(nn.Module):
    """Patch-based Vision Transformer baseline for 3-band urban REM slice reconstruction."""

    def __init__(self, in_ch: int = 11, patch: int = 8, dim: int = 192, depth: int = 6, heads: int = 6):
        super().__init__()
        self.patch = patch
        n_patches = (64 // patch) ** 2
        self.embed = nn.Conv2d(in_ch, dim, kernel_size=patch, stride=patch)
        self.pos = nn.Parameter(torch.randn(1, n_patches, dim) * 0.02)
        layer = nn.TransformerEncoderLayer(
            d_model=dim,
            nhead=heads,
            dim_feedforward=dim * 4,
            dropout=0.05,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(layer, num_layers=depth)
        self.norm = nn.LayerNorm(dim)
        self.dec = nn.Sequential(
            nn.ConvTranspose2d(dim, 128, kernel_size=2, stride=2),
            nn.GELU(),
            nn.ConvTranspose2d(128, 64, kernel_size=2, stride=2),
            nn.GELU(),
            nn.ConvTranspose2d(64, 32, kernel_size=2, stride=2),
            nn.GELU(),
            nn.Conv2d(32, 3, kernel_size=3, padding=1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        tok = self.embed(x).flatten(2).transpose(1, 2) + self.pos  # (B, 64, dim)
        tok = self.norm(self.encoder(tok))
        feat = tok.transpose(1, 2).reshape(x.shape[0], -1, 8, 8)
        return (x[:, 6:9] * 30.0 - 60.0) + self.dec(feat) * 15.0


def load_radiounet(device: str = "cuda", path: str | Path = "checkpoints/baseline_radiounet.pt") -> RadioUNet2D:
    net = RadioUNet2D()
    net.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return net.to(device).eval().requires_grad_(False)


def load_vit(device: str = "cuda", path: str | Path = "checkpoints/baseline_vit.pt") -> ViTREM2D:
    net = ViTREM2D()
    net.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return net.to(device).eval().requires_grad_(False)


@torch.no_grad()
def predict_slice_model(
    model: nn.Module,
    path: np.ndarray,
    obs: np.ndarray,
    h: np.ndarray,
    outdoor_mask: np.ndarray,
    device: str = "cuda",
    wall_dist_2d: np.ndarray | None = None,
) -> np.ndarray:
    x = build_slice_baseline_inputs(path, obs, h, outdoor_mask, device=device, wall_dist_2d=wall_dist_2d)  # (64, 11, 64, 64)
    if str(device).startswith("cuda"):
        with torch.amp.autocast("cuda", dtype=torch.bfloat16):
            pred = model(x).float()
    else:
        pred = model(x).float()
    vol = pred.permute(1, 0, 2, 3).cpu().numpy().astype(np.float32)  # (3, 64, 64, 64)
    vol[:, outdoor_mask < 0.5] = np.nan
    return vol


def _load_baseline_split(blocks: list[int]):
    geo_map = {}
    truth_map = {}
    items = []
    for blk in blocks:
        assert blk not in TEST_BLOCKS, f"Test block {blk} must NEVER enter baseline training!"
        d = Path(f"dataset/block{blk}")
        g = np.load(d / "geo.npz")
        h = g["H"].astype(np.float32)
        outdoor = (g["z"][:, None, None] > h).astype(np.float32)
        wd = compute_signed_wall_dist(h)
        geo_map[blk] = (h, outdoor, wd)
        for i, mf in enumerate(sorted(d.glob("map*.npz"))):
            truth_map[(blk, i)] = np.load(mf)["rss_dbm"].astype(np.float32)
        for f in sorted((CACHE / f"block{blk}").glob("*.npz")):
            items.append((blk, f))
    return items, geo_map, truth_map


def train_slice_baseline(
    arch: str,
    epochs: int = 24,
    lr: float = 1e-3,
    device: str = "cuda:1",
) -> None:
    assert arch in ("radiounet", "vit")
    torch.manual_seed(909 if arch == "radiounet" else 910)
    rng = np.random.default_rng(909 if arch == "radiounet" else 910)
    dev = torch.device(device)
    if dev.type == "cuda":
        torch.cuda.set_device(dev)

    train_items, geo_tr, truth_tr = _load_baseline_split(list(TRAIN_BLOCKS))
    val_items, geo_va, truth_va = _load_baseline_split(list(VAL_BLOCKS))
    net: nn.Module = RadioUNet2D().to(dev) if arch == "radiounet" else ViTREM2D().to(dev)
    ckpt_path = f"checkpoints/baseline_{arch}.pt"
    print(f"[{arch}] params={sum(p.numel() for p in net.parameters()):,} train={len(train_items)} val={len(val_items)}", flush=True)

    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs, eta_min=5e-5)

    # Prebuild val inputs
    val_data = []
    for blk, f in val_items:
        a = np.load(f)
        mid = int(a["map_id"])
        h, outdoor, wd = geo_va[blk]
        xv = build_slice_baseline_inputs(a["path"], a["obs"], h, outdoor, device=dev, wall_dist_2d=wd).cpu()
        tv = torch.as_tensor(truth_va[(blk, mid)], dtype=torch.float32).permute(1, 0, 2, 3)  # (64, 3, 64, 64)
        val_data.append((xv, tv))

    best_rmse = 1e9
    t0 = time.time()
    for ep in range(1, epochs + 1):
        net.train()
        order = rng.permutation(len(train_items))
        ep_loss = 0.0
        steps = 0
        # 1 volume = 64 slices batch
        for idx in order:
            blk, f = train_items[int(idx)]
            a = np.load(f)
            mid = int(a["map_id"])
            h, outdoor, wd = geo_tr[blk]
            x = build_slice_baseline_inputs(a["path"], a["obs"], h, outdoor, device=dev, wall_dist_2d=wd)  # (64, 11, 64, 64)
            y = torch.as_tensor(truth_tr[(blk, mid)], device=dev, dtype=torch.float32).permute(1, 0, 2, 3)
            m = y.isfinite()
            y_clean = y.masked_fill(~m, 0.0)
            k = int(rng.integers(4))
            flip = bool(rng.integers(2))
            if k:
                x = torch.rot90(x, k, dims=(-2, -1))
                y_clean = torch.rot90(y_clean, k, dims=(-2, -1))
                m = torch.rot90(m, k, dims=(-2, -1))
            if flip:
                x = torch.flip(x, dims=(-1,))
                y_clean = torch.flip(y_clean, dims=(-1,))
                m = torch.flip(m, dims=(-1,))

            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                pred = net(x)
            pred = pred.float()
            loss = F.smooth_l1_loss(pred[m], y_clean[m], beta=2.0) + 0.05 * F.mse_loss(pred[m], y_clean[m])
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
            opt.step()
            ep_loss += loss.item()
            steps += 1
        sched.step()

        if ep == 1 or ep % 3 == 0 or ep == epochs:
            net.eval()
            sse = cnt = lsse = lcnt = 0.0
            with torch.no_grad():
                for xv, tv in val_data:
                    xv_g = xv.to(dev)
                    tv_g = tv.to(dev)
                    mv = tv_g.isfinite()
                    with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                        pr = net(xv_g).float()
                    e2 = (pr - tv_g.masked_fill(~mv, 0.0)).square()
                    sse += e2[mv].sum().item()
                    cnt += mv.sum().item()
                    ml = mv[:15]
                    lsse += e2[:15][ml].sum().item()
                    lcnt += ml.sum().item()
            f_r = float(np.sqrt(sse / max(cnt, 1.0)))
            l_r = float(np.sqrt(lsse / max(lcnt, 1.0)))
            tag = ""
            if f_r < best_rmse:
                best_rmse = f_r
                torch.save(net.state_dict(), ckpt_path)
                tag = " *BEST*"
            print(f"[{arch}] ep {ep:02d}/{epochs} ({time.time()-t0:5.1f}s) loss={ep_loss/steps:.4f} | val full={f_r:.4f} low={l_r:.4f} dB{tag}", flush=True)


if __name__ == "__main__":
    arch = sys.argv[1]
    ep = int(sys.argv[2]) if len(sys.argv) > 2 else 24
    dev = sys.argv[3] if len(sys.argv) > 3 else "cuda:1"
    train_slice_baseline(arch=arch, epochs=ep, device=dev)
