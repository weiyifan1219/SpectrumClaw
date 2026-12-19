"""Multi-layout Sionna RT ray tracing + 3GPP TR 38.901 correlated 3D urban shadow fading builder.

Usage:
  python -m dataset.generate trace <gpu_id> <blocks_csv>   # trace missing layout{k}.npz via Sionna RT
  python -m dataset.generate build                         # build map*.npz + manifest.json for all 28 blocks
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import numpy as np
from scipy.ndimage import gaussian_filter

from dataset.build import block
from dataset.splits import ALL_BLOCKS, LAYOUTS_PER_SPLIT, REALIZATIONS_PER_LAYOUT, split_of
from online.policy import SCALE


def _sample_emitters(h: np.ndarray, x: np.ndarray, seed: int) -> list[list[float]]:
    """Sample 4 spatially separated urban emitters: 3 elevated rooftop/facade + 1 lower urban micro/facade."""
    rng = np.random.default_rng(seed)
    quads = [(6, 6), (6, 38), (38, 6), (38, 38)]
    low_quad = int(rng.integers(4))
    sources: list[list[float]] = []
    for j, (y0, x0) in enumerate(quads):
        sub_h = h[y0 : y0 + 20, x0 : x0 + 20]
        if j == low_quad:
            # Lower urban micro/facade emitter (outdoor street/courtyard, 8..18 m, always > H + 1.5 m)
            out_sites = np.argwhere(sub_h < 6.0)
            if len(out_sites):
                dy, dx = out_sites[int(rng.integers(len(out_sites)))]
                y, u = int(y0 + dy), int(x0 + dx)
            else:
                y, u = y0 + 10, x0 + 10
            local_h = float(h[y, u])
            alt = float(np.clip(max(local_h + 2.5, rng.uniform(8.0, 16.0)), 8.0, 22.0))
        else:
            sites = np.argwhere((sub_h > 5.0) & (sub_h < 35.0))
            if len(sites):
                dy, dx = sites[int(rng.integers(len(sites)))]
                y, u = int(y0 + dy), int(x0 + dx)
            else:
                y, u = y0 + 10, x0 + 10
            local_max = float(h[max(0, y - 1) : y + 2, max(0, u - 1) : u + 2].max())
            alt = float(max(14.0, local_max + rng.uniform(3.0, 9.0)))
        sources.append([float(x[u]), float(x[y]), alt])
    return sources


def trace_layouts(gpu_id: int, blocks: list[int]) -> None:
    import os
    os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    import mitsuba as mi
    mi.set_variant("cuda_ad_mono_polarized")
    from sionna.rt import PlanarArray, RadioMapSolver, Transmitter, load_scene

    t0 = time.time()
    for blk in blocks:
        sp = split_of(blk)
        n_lay = LAYOUTS_PER_SPLIT[sp]
        folder = Path("dataset") / f"block{blk}"
        geo = np.load(folder / "geo.npz")
        h, x, z = geo["H"].astype(np.float32), geo["x"], geo["z"]

        for lid in range(n_lay):
            out_file = folder / f"layout{lid}.npz"
            if out_file.is_file():
                continue

            scene = load_scene(str(folder / "city.xml"))
            scene.tx_array = scene.rx_array = PlanarArray(
                num_rows=1, num_cols=1, pattern="iso", polarization="V"
            )
            seed = 7800 + blk * 31 + lid * 7
            sources = _sample_emitters(h, x, seed=seed)
            for j, pos in enumerate(sources):
                scene.add(Transmitter(name=f"tx{j}", position=pos, power_dbm=30))

            solver = RadioMapSolver()
            ts = time.time()
            bank = []
            for f in (700, 2600, 4900):
                scene.frequency = f * 1e6
                planes = []
                for k, alt in enumerate(z):
                    a = solver(
                        scene,
                        center=[0, 0, float(alt)],
                        orientation=[0, 0, 0],
                        size=[150, 150],
                        cell_size=[150 / 64] * 2,
                        samples_per_tx=2097152,
                        max_depth=3,
                        los=True,
                        specular_reflection=True,
                        diffuse_reflection=False,
                        refraction=False,
                        diffraction=False,
                        seed=seed * 100 + k,
                    )
                    w = a.rss.numpy()
                    assert w.shape == (4, 64, 64) and np.isfinite(w).all()
                    planes.append(w)
                bank.append(np.stack(planes, axis=1))
            np.savez_compressed(
                out_file,
                watts=np.asarray(bank, dtype=np.float32),
                tx=np.asarray(sources, dtype=np.float32),
                freq_mhz=np.array([700, 2600, 4900], dtype=np.int32),
            )
            print(
                f"[GPU {gpu_id}] block{blk:02d} layout{lid} traced in {time.time()-ts:.1f}s (total {time.time()-t0:.1f}s)",
                flush=True,
            )


def make_3gpp_shadowing(
    h: np.ndarray,
    seed: int,
    sigma_low: float = 3.5,
    sigma_high: float = 1.6,
    l_xy_m: float = 22.0,
    l_z_m: float = 12.0,
    rho: float = 0.75,
) -> np.ndarray:
    """3GPP TR 38.901 spatially-correlated 3D log-normal urban shadow fading (clutter/foliage/material heterogeneity)."""
    rng = np.random.default_rng(seed)
    sig_xy = l_xy_m / (float(SCALE[1]) * np.sqrt(2.0))
    sig_z = l_z_m / (float(SCALE[0]) * np.sqrt(2.0))

    common = gaussian_filter(rng.standard_normal((64, 64, 64)), sigma=(sig_z, sig_xy, sig_xy))
    common = (common - common.mean()) / (common.std() + 1e-6)

    sf = np.zeros((3, 64, 64, 64), dtype=np.float32)
    c_w = float(np.sqrt(rho))
    i_w = float(np.sqrt(1.0 - rho))
    for b in range(3):
        indep = gaussian_filter(rng.standard_normal((64, 64, 64)), sigma=(sig_z, sig_xy, sig_xy))
        indep = (indep - indep.mean()) / (indep.std() + 1e-6)
        sf[b] = c_w * common + i_w * indep

    z_m = (np.arange(64, dtype=np.float32) + 0.5) * float(SCALE[0])
    w_low = 1.0 / (1.0 + np.exp((z_m - 24.0) / 5.0))
    sigma_z = sigma_high + (sigma_low - sigma_high) * w_low
    return (sf * sigma_z[None, :, None, None]).astype(np.float32)


def build_maps() -> None:
    manifest: list[dict] = []
    for blk in ALL_BLOCKS:
        sp = split_of(blk)
        n_lay = LAYOUTS_PER_SPLIT[sp]
        n_real = REALIZATIONS_PER_LAYOUT[sp]
        d, space = block(blk)
        geo = np.load(d / "geo.npz")
        h = geo["H"].astype(np.float32)
        outside = geo["z"][:, None, None] > h
        n_low = int((space.nodes[:, 0] < 10).sum())

        map_idx = 0
        for lid in range(n_lay):
            c = np.load(d / f"layout{lid}.npz")
            w = c["watts"].astype(np.float32)  # (3, 4, 64, 64, 64)
            tx = c["tx"].astype(np.float32)
            freq_mhz = c["freq_mhz"]
            for rid in range(n_real):
                rng = np.random.default_rng(202600 + blk * 100 + lid * 10 + rid)
                powers = rng.uniform(18.0, 38.0, (3, 4)).astype(np.float32)
                for b in range(3):
                    powers[b, int(rng.integers(4))] = -np.inf
                total = np.einsum("ft,ftzyx->fzyx", np.power(10.0, (powers - 30.0) / 10.0), w)
                rss_rt = 10.0 * np.log10(np.where(outside & (total > 0.0), total * 1000.0, np.nan))
                shadow_db = make_3gpp_shadowing(h, seed=302600 + blk * 100 + lid * 10 + rid)
                rss_dbm = np.where(np.isfinite(rss_rt), rss_rt + shadow_db, np.nan).astype(np.float32)
                valid = np.isfinite(rss_dbm).all(0)

                out_file = d / f"map{map_idx:02d}.npz"
                np.savez_compressed(
                    out_file,
                    rss_dbm=rss_dbm,
                    shadow_db=shadow_db.astype(np.float16),
                    valid_mask=valid,
                    building_mask=~outside,
                    tx_dbm=powers,
                    tx_xyz=tx,
                    freq_mhz=freq_mhz,
                    x=geo["x"],
                    y=geo["x"],
                    z=geo["z"],
                    layout_id=np.int32(lid),
                    block_id=np.int32(blk),
                )
                manifest.append(
                    dict(
                        file=str(out_file),
                        block=blk,
                        split=sp,
                        layout_id=lid,
                        map_id=map_idx,
                        reachable=int(len(space.nodes)),
                        low_nodes=n_low,
                        valid=int(valid.sum()),
                        missing_sites=int((~valid[tuple(space.nodes.T)]).sum()),
                    )
                )
                map_idx += 1
        print(
            f"block{blk:02d} [{sp:5s}] H_max={h.max():4.1f}m bldg={(h>0.5).mean()*100:4.1f}% "
            f"nodes={len(space.nodes):4d} low(z<10)={n_low:3d} maps={map_idx}",
            flush=True,
        )

    Path("dataset/manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"Wrote dataset/manifest.json with {len(manifest)} maps across {len(ALL_BLOCKS)} blocks.", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "trace":
        gpu_id = int(sys.argv[2])
        blks = [int(x) for x in sys.argv[3].split(",")]
        trace_layouts(gpu_id, blks)
    elif cmd == "build":
        build_maps()
    else:
        raise ValueError(f"Unknown command: {cmd}")
