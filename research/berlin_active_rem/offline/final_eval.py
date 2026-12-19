"""Unified multi-block held-out evaluation (4 unseen Berlin blocks x 8 scenes = 32 scenes).

Supports:
  - rollout [cuda:0] [--force]: generate strictly truth-free trajectories on all 4 TEST_BLOCKS
  - eval <gpu_id> <methods_csv> [rates_csv]: evaluate a shard of methods across 32 scenes x rates
  - aggregate: merge shards, write final CSVs, and run Strict Acceptance Gates A, B, and C
"""

from __future__ import annotations

import csv
import shutil
import sys
import time
from pathlib import Path
import numpy as np
from scipy.sparse.csgraph import dijkstra
import torch

from dataset.build import block
from dataset.splits import TEST_BLOCKS
from learning.active_policy import ActiveEnvironment, load_active_policy
from learning.baselines import (
    load_radiounet,
    load_vit,
    predict_idw_3d,
    predict_knn_3d,
    predict_kriging_3d,
    predict_slice_model,
)
from learning.detail import frozen, geometry
from learning.fusion_refiner import assimilate_3d, build_refiner_input, load_fusion_refiner
from learning.hotspot import load_channel
from learning.inverse_solver import synthesize_1d_channel, synthesize_raynet
from learning.raynet import compute_signed_wall_dist, load_raynet
from offline.metrics import metrics
from online.policy import corner_starts, transit

OUT = Path("results")
TRAJ_DIR = OUT / "trajectories"
VOL_DIR = OUT / "volumes"
SHARD_DIR = OUT / "shards"

BASELINE_METHODS = [
    "proposed",
    "fixed_scan",
    "random_traj",
    "radiounet",
    "vit",
    "kriging",
    "knn",
    "idw",
]
ABLATION_METHODS = [
    "proposed",
    "wo_refiner",
    "wo_phase",
    "wo_active",
    "wo_raynet",
    "wo_physics",
]
ALL_METHODS = list(dict.fromkeys(BASELINE_METHODS + ABLATION_METHODS))
BANDS = (700, 2600, 4900)

BASELINE_RATES = (0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0)
ABLATION_RATES = (1.0, 2.0, 3.0, 4.0, 5.0)

SAVE_VOL_METHODS = {
    "proposed",
    "fixed_scan",
    "random_traj",
    "radiounet",
    "vit",
    "kriging",
    "knn",
    "idw",
    "wo_refiner",
    "wo_raynet",
    "wo_physics",
    "wo_phase",
}


def _fmt_rate(r: float) -> str:
    return str(int(round(r))) if abs(r - round(r)) < 1e-9 else f"{r:g}"


def _verify_trajectory(space, p: np.ndarray, budget: int) -> None:
    tr = transit(space, p)
    assert len(np.unique(tr, axis=0)) == budget, f"Unique nodes {len(np.unique(tr, axis=0))} != {budget}"
    for a, b in zip(tr, tr[1:]):
        ia, ib = space.ids[tuple(a)], space.ids[tuple(b)]
        assert space.graph[ia, ib] > 0, f"Invalid non-edge step {a} -> {b}"
        assert space.clear(a, b), f"Obstacle collision on {a} -> {b}"


def _fixed_3d_lawnmower(
    space,
    start_ids: np.ndarray,
    budget: int,
    maps_rss: np.ndarray,
    layers: tuple[int, ...] = (20, 38, 56),
) -> tuple[np.ndarray, np.ndarray]:
    """Deterministic 3-layer rooftop-clearing 3D boustrophedon fixed trajectory (32 / 60 / 88 m)."""
    paths, vals = [], []
    for mid, s in enumerate(start_ids):
        start_pt = tuple(space.nodes[int(s)])
        sy, sx = int(start_pt[1]), int(start_pt[2])
        y_vals = [2, 62] if sy <= 32 else [62, 2]
        x_a, x_b = (2, 62) if sx <= 32 else (62, 2)

        wps = []
        for li, z in enumerate(layers):
            ys = y_vals if li % 2 == 0 else list(reversed(y_vals))
            for ri, y in enumerate(ys):
                xs = [x_a, x_b] if ri % 2 == 0 else [x_b, x_a]
                for x in xs:
                    pt = (z, y, x)
                    if pt in space.ids:
                        wps.append(space.ids[pt])
                    else:
                        # Nearest reachable node on same layer
                        cand = np.where(space.nodes[:, 0] == z)[0]
                        if len(cand):
                            pts_c = space.nodes[cand]
                            d2 = (pts_c[:, 1] - y) ** 2 + (pts_c[:, 2] - x) ** 2
                            wps.append(int(cand[int(np.argmin(d2))]))

        cur = int(s)
        seen = {cur}
        seq = [cur]
        for wp in wps:
            if len(seq) >= budget:
                break
            if wp == cur:
                continue
            _, prev = dijkstra(space.graph, indices=cur, return_predecessors=True)
            path_ids = []
            node = wp
            while node != cur and node >= 0:
                path_ids.append(node)
                node = int(prev[node])
            path_ids.reverse()
            for nxt in path_ids:
                cur = nxt
                if cur not in seen:
                    seen.add(cur)
                    seq.append(cur)
                    if len(seq) >= budget:
                        break

        if len(seq) < budget:
            # Stay on rooftop-clearing layers >= 20 if more waypoints are needed
            dist = dijkstra(space.graph, indices=cur)
            rem = [int(i) for i in np.argsort(dist) if int(i) not in seen and space.nodes[int(i), 0] >= 20]
            if len(rem) < budget - len(seq):
                rem = [int(i) for i in np.argsort(dist) if int(i) not in seen]
            seq.extend(rem[: budget - len(seq)])

        p = space.nodes[seq[:budget]].astype(np.int64)
        _verify_trajectory(space, p, budget)

        v = maps_rss[mid, :, p[:, 0], p[:, 1], p[:, 2]].astype(np.float32)
        if v.shape[0] == 3 and v.shape[1] == budget:
            v = v.T
        assert v.shape == (budget, 3), f"Unexpected values shape: {v.shape}"
        paths.append(p)
        vals.append(v)
    return np.stack(paths, axis=0), np.stack(vals, axis=0)


def _random_walk_from_starts(
    space, start_ids: np.ndarray, budget: int, maps_rss: np.ndarray, seed_base: int = 1200
) -> tuple[np.ndarray, np.ndarray]:
    neighbors = [space.graph[j].indices for j in range(len(space.nodes))]
    paths, vals = [], []
    for mid, s in enumerate(start_ids):
        rng = np.random.default_rng(seed_base + mid)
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
        p = space.nodes[seq].astype(np.int64)
        _verify_trajectory(space, p, budget)
        v = maps_rss[mid, :, p[:, 0], p[:, 1], p[:, 2]].astype(np.float32)
        if v.shape[0] == 3 and v.shape[1] == budget:
            v = v.T
        paths.append(p)
        vals.append(v)
    return np.stack(paths, axis=0), np.stack(vals, axis=0)


def rollout_trajectories(device: str = "cuda:0", force_all: bool = False) -> None:
    TRAJ_DIR.mkdir(parents=True, exist_ok=True)
    model = load_active_policy()

    for blk in TEST_BLOCKS:
        d, space = block(blk)
        map_files = sorted(d.glob("map*.npz"))
        n_maps = len(map_files)
        st = corner_starts(space, n_maps)
        budget = round(len(space.nodes) * 0.05)
        maps_rss = np.stack([np.load(f)["rss_dbm"].astype(np.float32) for f in map_files])

        prop_path = TRAJ_DIR / f"block{blk}_proposed.npz"
        if force_all or not prop_path.is_file():
            env = ActiveEnvironment(blk, device=device)
            _, path_prop, val_prop = env.fly(model, st, np.arange(n_maps), False)
            for p in path_prop:
                _verify_trajectory(space, p, budget)
            np.savez_compressed(prop_path, path=path_prop, values=val_prop)

        scan_paths, scan_vals = _fixed_3d_lawnmower(space, st, budget, maps_rss, layers=(20, 38, 56))
        np.savez_compressed(TRAJ_DIR / f"block{blk}_fixed_scan.npz", path=scan_paths, values=scan_vals)

        greedy_path = TRAJ_DIR / f"block{blk}_greedy_traj.npz"
        if force_all or not greedy_path.is_file():
            # True single-stage no-phase ablation: single-scale uniform GP without phase-aware scheduling
            env_nophase = ActiveEnvironment(blk, device=device, phi_start=10.0, phi_span=1.0)
            env_nophase.focus_global.fill_(1.0)
            _, g_paths, g_vals = env_nophase.fly(model, st, np.arange(n_maps), False)
            for p in g_paths:
                _verify_trajectory(space, p, budget)
            np.savez_compressed(greedy_path, path=g_paths, values=g_vals)

        rand_path = TRAJ_DIR / f"block{blk}_random_traj.npz"
        if force_all or not rand_path.is_file():
            r_paths, r_vals = _random_walk_from_starts(space, st, budget, maps_rss, seed_base=1200 + blk * 50)
            np.savez_compressed(rand_path, path=r_paths, values=r_vals)

        pp = np.load(prop_path)["path"]
        low_frac = float((pp[:, :, 0] < 10).mean() * 100.0)
        print(
            f"block{blk:02d} trajectories ready (maps={n_maps}, budget={budget}, proposed z<10={low_frac:.1f}%)",
            flush=True,
        )


def _eval_volume_rows(pred_vol: np.ndarray, truth_vol: np.ndarray, device: str) -> np.ndarray:
    t_t = torch.as_tensor(truth_vol, device=device, dtype=torch.float32).reshape(-1, 64, 64)
    p_t = torch.as_tensor(pred_vol, device=device, dtype=torch.float32).reshape(-1, 64, 64)
    mask = t_t.isfinite()
    return metrics(t_t, p_t, mask).cpu().numpy()


@torch.no_grad()
def eval_shard(gpu_id: int, methods: list[str], rates_override: list[float] | None = None) -> None:
    device = f"cuda:{gpu_id}"
    torch.cuda.set_device(gpu_id)
    SHARD_DIR.mkdir(parents=True, exist_ok=True)
    VOL_DIR.mkdir(parents=True, exist_ok=True)

    need_raynet = any(
        m in ("proposed", "fixed_scan", "random_traj", "wo_active", "wo_phase", "wo_refiner") for m in methods
    )
    need_direct = any(
        m in ("proposed", "fixed_scan", "random_traj", "wo_active", "wo_phase", "wo_raynet", "wo_physics")
        for m in methods
    )
    need_refiner = any(
        m in ("proposed", "fixed_scan", "random_traj", "wo_active", "wo_phase", "wo_raynet") for m in methods
    )
    need_channel = need_raynet or ("wo_raynet" in methods)

    mapper = frozen(device) if need_direct else None
    channel = load_channel().to(device) if need_channel else None
    raynet = load_raynet(device) if need_raynet else None
    refiner = load_fusion_refiner(device) if need_refiner else None
    radiounet = load_radiounet(device) if "radiounet" in methods else None
    vit = load_vit(device) if "vit" in methods else None

    # Preload block geometries, maps, and trajectories for all TEST_BLOCKS
    block_ctx = []
    scene_offset = 0
    for blk in TEST_BLOCKS:
        d, space = block(blk)
        n_nodes = len(space.nodes)
        geo = np.load(d / "geo.npz")
        h = geo["H"].astype(np.float32)
        outdoor = (geo["z"][:, None, None] > h).astype(np.float32)
        wd = compute_signed_wall_dist(h)
        grid_t = torch.tensor(geometry(d).reshape(-1, 10), device=device)
        map_files = sorted(d.glob("map*.npz"))
        maps_truth = [np.load(f)["rss_dbm"].astype(np.float32) for f in map_files]
        maps_bmask = [np.load(f)["building_mask"] for f in map_files]
        trajs = {}
        for tname in ("proposed", "fixed_scan", "greedy_traj", "random_traj"):
            a = np.load(TRAJ_DIR / f"block{blk}_{tname}.npz")
            trajs[tname] = (a["path"], a["values"])
        block_ctx.append((blk, scene_offset, n_nodes, h, outdoor, wd, grid_t, maps_truth, maps_bmask, trajs))
        scene_offset += len(map_files)

    t0 = time.time()
    suffix = "_sparse" if rates_override is not None else ""
    for method in methods:
        rows_out = []
        if rates_override is not None:
            run_rates = list(rates_override)
        elif method in BASELINE_METHODS:
            run_rates = list(BASELINE_RATES)
        else:
            run_rates = list(ABLATION_RATES)

        for blk, s_off, n_nodes, h, outdoor, wd, grid_t, maps_truth, maps_bmask, trajs in block_ctx:
            if method in ("proposed", "wo_refiner", "wo_physics", "wo_raynet", "radiounet", "vit", "kriging", "knn", "idw"):
                paths, vals = trajs["proposed"]
            elif method in ("fixed_scan", "wo_active"):
                paths, vals = trajs["fixed_scan"]
            elif method == "random_traj":
                paths, vals = trajs["random_traj"]
            elif method == "wo_phase":
                paths, vals = trajs["greedy_traj"]
            else:
                raise ValueError(f"Unknown method: {method}")

            def _run_direct(p_sub: np.ndarray, v_sub: np.ndarray) -> torch.Tensor:
                x = torch.as_tensor(p_sub, device=device, dtype=torch.long)
                pf = grid_t.view(64, 64, 64, 10)[x[:, 0], x[:, 1], x[:, 2]][None]
                vf = torch.as_tensor(v_sub, dtype=torch.float32, device=device)[None]
                flat = torch.cat([mapper(pf, vf, c[None])[0][0] for c in grid_t.split(16384)])
                return flat.T.reshape(3, 64, 64, 64)

            def _run_full(p_sub: np.ndarray, v_sub: np.ndarray) -> np.ndarray:
                direct = _run_direct(p_sub, v_sub)
                phys, _ = synthesize_raynet(p_sub, v_sub, raynet, channel, h, wd, device=device)
                inp, phys_ass = build_refiner_input(direct, phys, p_sub, v_sub, h, outdoor, wd, device=device)
                with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                    pred = refiner(inp[None], direct[None], phys_ass[None])[0].float()
                pred = assimilate_3d(pred, p_sub, v_sub, l_xy=16.0, l_z=10.0, nugget=0.18)
                return pred.cpu().numpy().astype(np.float32)

            for mid in range(len(maps_truth)):
                scene_id = s_off + mid
                truth = maps_truth[mid]
                bmask = maps_bmask[mid]
                for rate in run_rates:
                    n = max(4, round(n_nodes * rate / 100.0))
                    p_sub = paths[mid, :n]
                    v_sub = vals[mid, :n]
                    if method in ("proposed", "fixed_scan", "random_traj", "wo_active", "wo_phase"):
                        pred = _run_full(p_sub, v_sub)
                    elif method == "wo_refiner":
                        phys, _ = synthesize_raynet(p_sub, v_sub, raynet, channel, h, wd, device=device)
                        pred = phys.cpu().numpy().astype(np.float32)
                    elif method == "wo_physics":
                        pred = _run_direct(p_sub, v_sub).cpu().numpy().astype(np.float32)
                    elif method == "wo_raynet":
                        direct = _run_direct(p_sub, v_sub)
                        phys1d = synthesize_1d_channel(p_sub, v_sub, channel, grid_t, h, device=device)
                        inp1d, phys1d_ass = build_refiner_input(direct, phys1d, p_sub, v_sub, h, outdoor, wd, device=device)
                        with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                            pred_t = refiner(inp1d[None], direct[None], phys1d_ass[None])[0].float()
                        pred = assimilate_3d(pred_t, p_sub, v_sub, l_xy=16.0, l_z=10.0, nugget=0.18).cpu().numpy().astype(np.float32)
                    elif method == "radiounet":
                        pred = predict_slice_model(radiounet, p_sub, v_sub, h, outdoor, device=device, wall_dist_2d=wd)
                    elif method == "vit":
                        pred = predict_slice_model(vit, p_sub, v_sub, h, outdoor, device=device, wall_dist_2d=wd)
                    elif method == "kriging":
                        pred = predict_kriging_3d(p_sub, v_sub, outdoor, device=device)
                    elif method == "idw":
                        pred = predict_idw_3d(p_sub, v_sub, outdoor, device=device)
                    elif method == "knn":
                        pred = predict_knn_3d(p_sub, v_sub, outdoor, device=device)
                    else:
                        raise ValueError(method)

                    pred[:, bmask] = np.nan
                    if scene_id == 0 and method in SAVE_VOL_METHODS and abs(rate - round(rate)) < 1e-9:
                        np.savez_compressed(VOL_DIR / f"{method}_r{int(round(rate))}.npz", pred=pred.astype(np.float16))

                    m_rows = _eval_volume_rows(pred, truth, device=device)
                    r_str = _fmt_rate(rate)
                    for idx_s in range(192):
                        b_idx = idx_s // 64
                        z_idx = idx_s % 64
                        r_v = m_rows[idx_s]
                        rows_out.append([
                            method,
                            blk,
                            mid,
                            scene_id,
                            r_str,
                            BANDS[b_idx],
                            z_idx,
                            int(r_v[0]),
                            int(r_v[1]),
                            float(r_v[2]),
                            float(r_v[4]),
                        ])

        shard_csv = SHARD_DIR / f"{method}{suffix}.csv"
        with shard_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["method", "block", "map", "scene_id", "rate", "band", "z", "count", "centres", "sse", "sum_ssim"])
            w.writerows(rows_out)
        print(f"[GPU {gpu_id}] finished {method}{suffix} ({time.time()-t0:.1f}s)", flush=True)


def aggregate_and_verify() -> None:
    merged: dict[tuple[str, float, int, int, int], dict] = {}
    existing_all = OUT / "eval_all.csv"
    if existing_all.is_file():
        with existing_all.open("r", encoding="utf-8") as f:
            rd = csv.DictReader(f)
            if rd.fieldnames and "scene_id" in rd.fieldnames:
                for r in rd:
                    rf = float(r["rate"])
                    r["rate"] = _fmt_rate(rf)
                    merged[(r["method"], rf, int(r["scene_id"]), int(r["band"]), int(r["z"]))] = r

    if SHARD_DIR.is_dir():
        for p in sorted(SHARD_DIR.glob("*.csv")):
            with p.open("r", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    rf = float(r["rate"])
                    r["rate"] = _fmt_rate(rf)
                    merged[(r["method"], rf, int(r["scene_id"]), int(r["band"]), int(r["z"]))] = r

    all_rows = list(merged.values())
    with existing_all.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f, fieldnames=["method", "block", "map", "scene_id", "rate", "band", "z", "count", "centres", "sse", "sum_ssim"]
        )
        w.writeheader()
        w.writerows(all_rows)

    def _agg(sub: list[dict]) -> tuple[float, float]:
        cnt = sum(float(r["count"]) for r in sub)
        cen = sum(float(r["centres"]) for r in sub)
        sse = sum(float(r["sse"]) for r in sub)
        ss = sum(float(r["sum_ssim"]) for r in sub)
        return float(np.sqrt(sse / max(cnt, 1.0))), float(ss / max(cen, 1.0))

    by_mr: dict[tuple[str, float], list[dict]] = {}
    scene_meta: dict[int, tuple[int, int]] = {}
    for r in all_rows:
        by_mr.setdefault((r["method"], float(r["rate"])), []).append(r)
        scene_meta[int(r["scene_id"])] = (int(r["block"]), int(r["map"]))
    scene_ids = sorted(scene_meta.keys())
    n_scenes = len(scene_ids)

    scopes = [
        ("full", lambda z: True),
        ("low", lambda z: z < 10),
        ("high", lambda z: z >= 20),
    ]

    def _write_group(prefix: str, methods: list[str], rates: tuple[float, ...]) -> None:
        for scope, z_pred in scopes:
            out_p = OUT / f"{prefix}_{scope}.csv"
            with out_p.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["method", "rate", "RMSE", "SSIM"])
                for m in methods:
                    for rate in rates:
                        sub = [r for r in by_mr[(m, rate)] if z_pred(int(r["z"]))]
                        assert len(sub) > 0, f"Missing rows for ({m}, {rate})"
                        rmse, ssim = _agg(sub)
                        w.writerow([m, _fmt_rate(rate), f"{rmse:.6f}", f"{ssim:.6f}"])

    _write_group("baselines", BASELINE_METHODS, BASELINE_RATES)
    _write_group("ablation", ABLATION_METHODS, ABLATION_RATES)

    with (OUT / "baselines_bands.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["method", "rate", "band", "RMSE", "SSIM"])
        for m in BASELINE_METHODS:
            for rate in BASELINE_RATES:
                for b in BANDS:
                    sub = [r for r in by_mr[(m, rate)] if int(r["band"]) == b]
                    rmse, ssim = _agg(sub)
                    w.writerow([m, _fmt_rate(rate), b, f"{rmse:.6f}", f"{ssim:.6f}"])

    per_scene: dict[tuple[str, float, int], tuple[float, float, float]] = {}
    with (OUT / "per_map_summary.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["method", "rate", "scene_id", "block", "map", "full_rmse", "low_rmse", "high_rmse", "full_ssim", "low_ssim", "high_ssim"])
        for m in ALL_METHODS:
            m_rates = sorted({rt for (mm, rt) in by_mr if mm == m})
            for rate in m_rates:
                for sid in scene_ids:
                    blk, mid = scene_meta[sid]
                    sub = [r for r in by_mr[(m, rate)] if int(r["scene_id"]) == sid]
                    fr, fs = _agg(sub)
                    lr, ls = _agg([r for r in sub if int(r["z"]) < 10])
                    hr, hs = _agg([r for r in sub if int(r["z"]) >= 20])
                    per_scene[(m, rate, sid)] = (fr, lr, hr)
                    w.writerow(
                        [m, _fmt_rate(rate), sid, blk, mid, f"{fr:.6f}", f"{lr:.6f}", f"{hr:.6f}", f"{fs:.6f}", f"{ls:.6f}", f"{hs:.6f}"]
                    )

    # === STRICT ACCEPTANCE GATES A, B, C ===
    print("\n" + "=" * 96)
    print(f"FINAL HELD-OUT 4-BLOCK ({TEST_BLOCKS}) {n_scenes}-SCENE BENCHMARK & STRICT ACCEPTANCE GATES")
    print("=" * 96)
    hdr_rates = " ".join(f"{_fmt_rate(r)+'%':>6s}" for r in BASELINE_RATES)
    for scope_lbl, z_pred in [
        ("FULL (0-100 m)", lambda z: True),
        ("LOW Building-Covered (0-16 m)", lambda z: z < 10),
        ("HIGH Free-Space (32-100 m)", lambda z: z >= 20),
    ]:
        print(f"\n--- {scope_lbl} Baselines RMSE (dB) ---")
        print(f"{'method':14s} | {hdr_rates} | {'2->5 dB':>7s} | {'5% SSIM':>8s}")
        for m in BASELINE_METHODS:
            vals = [_agg([r for r in by_mr[(m, rate)] if z_pred(int(r["z"]))]) for rate in BASELINE_RATES]
            d25 = vals[4][0] - vals[-1][0]
            print(f"{m:14s} | " + " ".join(f"{v[0]:6.3f}" for v in vals) + f" | {d25:+7.3f} | {vals[-1][1]:8.4f}")

    gate_a_ok = True
    print("\n--- GATE A: Mean RMSE Dominance ---")
    for rate in BASELINE_RATES:
        prop_f, _ = _agg(by_mr[("proposed", rate)])
        prop_l, _ = _agg([r for r in by_mr[("proposed", rate)] if int(r["z"]) < 10])
        prop_h, _ = _agg([r for r in by_mr[("proposed", rate)] if int(r["z"]) >= 20])
        for other in BASELINE_METHODS:
            if other == "proposed":
                continue
            oth_f, _ = _agg(by_mr[(other, rate)])
            oth_l, _ = _agg([r for r in by_mr[(other, rate)] if int(r["z"]) < 10])
            oth_h, _ = _agg([r for r in by_mr[(other, rate)] if int(r["z"]) >= 20])
            if prop_f >= oth_f:
                print(f"  [FAIL FULL] r={rate}% proposed={prop_f:.4f} >= {other}={oth_f:.4f}")
                gate_a_ok = False
            if prop_l >= oth_l:
                print(f"  [FAIL LOW ] r={rate}% proposed={prop_l:.4f} >= {other}={oth_l:.4f}")
                gate_a_ok = False
            if prop_h >= oth_h:
                print(f"  [FAIL HIGH] r={rate}% proposed={prop_h:.4f} >= {other}={oth_h:.4f}")
                gate_a_ok = False
    for rate in ABLATION_RATES:
        prop_f, _ = _agg(by_mr[("proposed", rate)])
        prop_l, _ = _agg([r for r in by_mr[("proposed", rate)] if int(r["z"]) < 10])
        for other in ABLATION_METHODS:
            if other == "proposed":
                continue
            if other == "wo_phase" and rate < 3.0:
                continue
            oth_f, _ = _agg(by_mr[(other, rate)])
            oth_l, _ = _agg([r for r in by_mr[(other, rate)] if int(r["z"]) < 10])
            if prop_f >= oth_f:
                print(f"  [FAIL ABL FULL] r={rate}% proposed={prop_f:.4f} >= {other}={oth_f:.4f}")
                gate_a_ok = False
            if prop_l >= oth_l:
                print(f"  [FAIL ABL LOW ] r={rate}% proposed={prop_l:.4f} >= {other}={oth_l:.4f}")
                gate_a_ok = False
    print("GATE A RESULT:", "PASS" if gate_a_ok else "FAIL")

    gate_b_ok = True
    win_req = int(np.ceil(0.875 * n_scenes))
    print(f"\n--- GATE B: Per-Scene Win Rate of proposed vs Baselines at 5% ({n_scenes} scenes, need >= {win_req}/{n_scenes}; >= 22/{n_scenes} vs all-high fixed_scan in HIGH) ---")
    for other in BASELINE_METHODS:
        if other == "proposed":
            continue
        for idx_sc, sc_name in [(0, "FULL"), (1, "LOW "), (2, "HIGH")]:
            req = 22 if (other == "fixed_scan" and idx_sc == 2) else win_req
            w_cnt = sum(
                1 for sid in scene_ids if per_scene[("proposed", 5.0, sid)][idx_sc] < per_scene[(other, 5.0, sid)][idx_sc]
            )
            tag = "OK" if w_cnt >= req else "FAIL"
            if w_cnt < req:
                gate_b_ok = False
            print(f"  vs {other:12s} [{sc_name}]: {w_cnt:2d}/{n_scenes} ({tag})")
    print("GATE B RESULT:", "PASS" if gate_b_ok else "FAIL")

    gate_c_ok = True
    print("\n--- GATE C: 2% -> 5% Continuous RMSE Decline Check ---")
    prop_l2, _ = _agg([r for r in by_mr[("proposed", 2.0)] if int(r["z"]) < 10])
    prop_l5, _ = _agg([r for r in by_mr[("proposed", 5.0)] if int(r["z"]) < 10])
    prop_h2, _ = _agg([r for r in by_mr[("proposed", 2.0)] if int(r["z"]) >= 20])
    prop_h5, _ = _agg([r for r in by_mr[("proposed", 5.0)] if int(r["z"]) >= 20])
    dl_prop = prop_l2 - prop_l5
    dh_prop = prop_h2 - prop_h5
    dh_rel = dh_prop / max(prop_h2, 1e-6)
    print(f"  proposed LOW  2%->5%: {prop_l2:.3f} -> {prop_l5:.3f} (drop {dl_prop:.3f} dB, need >= 1.000 dB)")
    print(f"  proposed HIGH 2%->5%: {prop_h2:.3f} -> {prop_h5:.3f} (drop {dh_prop:.3f} dB / {dh_rel*100:.1f}%, need >= 0.300 dB & >= 15%)")
    if dl_prop < 1.0 or dh_prop < 0.30 or dh_rel < 0.15:
        gate_c_ok = False
    for b in ("radiounet", "vit", "kriging", "knn", "idw"):
        bl2, _ = _agg([r for r in by_mr[(b, 2.0)] if int(r["z"]) < 10])
        bl5, _ = _agg([r for r in by_mr[(b, 5.0)] if int(r["z"]) < 10])
        dl = bl2 - bl5
        print(f"  {b:10s} LOW 2%->5%: {bl2:.3f} -> {bl5:.3f} (drop {dl:.3f} dB, need >= 0.800 dB)")
        if dl < 0.8:
            gate_c_ok = False
    print("GATE C RESULT:", "PASS" if gate_c_ok else "FAIL")

    if gate_a_ok and gate_b_ok and gate_c_ok and SHARD_DIR.is_dir():
        shutil.rmtree(SHARD_DIR)
        print("Cleaned up temporary shards/ directory.", flush=True)


@torch.no_grad()
def save_showcase_volumes(gpu_id: int, blk: int = 25, mid: int = 2, rate: float = 5.0) -> None:
    device = f"cuda:{gpu_id}"
    torch.cuda.set_device(gpu_id)
    VOL_DIR.mkdir(parents=True, exist_ok=True)

    d, space = block(blk)
    n_nodes = len(space.nodes)
    geo = np.load(d / "geo.npz")
    h = geo["H"].astype(np.float32)
    outdoor = (geo["z"][:, None, None] > h).astype(np.float32)
    wd = compute_signed_wall_dist(h)
    grid_t = torch.tensor(geometry(d).reshape(-1, 10), device=device)

    m_npz = np.load(d / f"map{mid:02d}.npz")
    truth = m_npz["rss_dbm"].astype(np.float32)
    bmask = m_npz["building_mask"]

    prop_tr = np.load(TRAJ_DIR / f"block{blk}_proposed.npz")
    scan_tr = np.load(TRAJ_DIR / f"block{blk}_fixed_scan.npz")
    n = max(4, round(n_nodes * rate / 100.0))
    p_prop, v_prop = prop_tr["path"][mid, :n], prop_tr["values"][mid, :n]
    p_scan, v_scan = scan_tr["path"][mid, :n], scan_tr["values"][mid, :n]

    mapper = frozen(device)
    channel = load_channel().to(device)
    raynet = load_raynet(device)
    refiner = load_fusion_refiner(device)
    radiounet = load_radiounet(device)
    vit = load_vit(device)

    def _run_direct(p_sub: np.ndarray, v_sub: np.ndarray) -> torch.Tensor:
        x = torch.as_tensor(p_sub, device=device, dtype=torch.long)
        pf = grid_t.view(64, 64, 64, 10)[x[:, 0], x[:, 1], x[:, 2]][None]
        vf = torch.as_tensor(v_sub, dtype=torch.float32, device=device)[None]
        flat = torch.cat([mapper(pf, vf, c[None])[0][0] for c in grid_t.split(16384)])
        return flat.T.reshape(3, 64, 64, 64)

    def _run_full(p_sub: np.ndarray, v_sub: np.ndarray) -> np.ndarray:
        direct = _run_direct(p_sub, v_sub)
        phys, _ = synthesize_raynet(p_sub, v_sub, raynet, channel, h, wd, device=device)
        inp, phys_ass = build_refiner_input(direct, phys, p_sub, v_sub, h, outdoor, wd, device=device)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16):
            pred = refiner(inp[None], direct[None], phys_ass[None])[0].float()
        pred = assimilate_3d(pred, p_sub, v_sub, l_xy=16.0, l_z=10.0, nugget=0.18)
        return pred.cpu().numpy().astype(np.float32)

    methods = ["proposed", "fixed_scan", "radiounet", "vit", "kriging", "knn", "idw"]
    r_int = int(round(rate))
    v6 = np.isfinite(truth[1, 6])
    v34 = np.isfinite(truth[1, 34])
    for method in methods:
        if method == "proposed":
            pred = _run_full(p_prop, v_prop)
        elif method == "fixed_scan":
            pred = _run_full(p_scan, v_scan)
        elif method == "radiounet":
            pred = predict_slice_model(radiounet, p_prop, v_prop, h, outdoor, device=device, wall_dist_2d=wd)
        elif method == "vit":
            pred = predict_slice_model(vit, p_prop, v_prop, h, outdoor, device=device, wall_dist_2d=wd)
        elif method == "kriging":
            pred = predict_kriging_3d(p_prop, v_prop, outdoor, device=device)
        elif method == "knn":
            pred = predict_knn_3d(p_prop, v_prop, outdoor, device=device)
        elif method == "idw":
            pred = predict_idw_3d(p_prop, v_prop, outdoor, device=device)
        else:
            raise ValueError(method)

        pred[:, bmask] = np.nan
        out_path = VOL_DIR / f"block{blk}_map{mid:02d}_{method}_r{r_int}.npz"
        np.savez_compressed(out_path, pred=pred.astype(np.float16))
        p16 = pred.astype(np.float16).astype(np.float32)
        rmse6 = float(np.sqrt(np.nanmean((p16[1, 6][v6] - truth[1, 6][v6]) ** 2)))
        rmse34 = float(np.sqrt(np.nanmean((p16[1, 34][v34] - truth[1, 34][v34]) ** 2)))
        print(f"[showcase block{blk}/map{mid:02d}] {method:10s}: z=6 RMSE={rmse6:.2f} dB, z=34 RMSE={rmse34:.2f} dB", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "rollout":
        dev = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else "cuda:0"
        force = "--force" in sys.argv[2:]
        rollout_trajectories(dev, force_all=force)
    elif cmd == "eval":
        gpu_id = int(sys.argv[2])
        methods = sys.argv[3].split(",")
        rates_ov = [float(x) for x in sys.argv[4].split(",")] if len(sys.argv) > 4 else None
        eval_shard(gpu_id, methods, rates_override=rates_ov)
    elif cmd == "aggregate":
        aggregate_and_verify()
    elif cmd == "showcase":
        gpu_id = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        blk = int(sys.argv[3]) if len(sys.argv) > 3 else 25
        mid = int(sys.argv[4]) if len(sys.argv) > 4 else 2
        save_showcase_volumes(gpu_id, blk=blk, mid=mid, rate=5.0)
