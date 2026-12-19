"""Unit tests for the multi-block physics-informed active 3D REM pipeline & thesis deliverables."""

from __future__ import annotations

import csv
from pathlib import Path
import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[1]


def test_dihedral_block_exact_symmetry():
    from learning.raynet import dihedral_block
    from online.policy import SCALE

    h = np.zeros((64, 64), dtype=np.float32)
    iy, ix = 13, 47
    h[iy, ix] = 18.0
    watts = np.zeros((3, 64, 64, 64), dtype=np.float32)
    watts[:, 8, iy, ix] = 1.0
    src = np.array([20.0, (iy + 0.5) * SCALE[1], (ix + 0.5) * SCALE[2]], dtype=np.float32)

    for k in range(4):
        for flip in (False, True):
            ha, sa, wa = dihedral_block(h, src, watts, k, flip)
            py = int(np.floor(sa[1] / SCALE[1]))
            px = int(np.floor(sa[2] / SCALE[2]))
            assert ha[py, px] == 18.0
            assert wa[0, 8, py, px] == 1.0


def test_airspace_low_altitude_clearance():
    from dataset.build import block
    from online.policy import corner_starts, transit

    d5, space = block(5)
    assert len(space.nodes) >= 1800
    assert int((space.nodes[:, 0] < 10).sum()) >= 140
    st = corner_starts(space, 4)
    assert len(st) == 4
    # Verify shortest path from a z=20 corner down to a low-altitude z=4 node is collision-free along valid edges
    low_ids = np.where(space.nodes[:, 0] == 4)[0]
    assert len(low_ids) > 0
    tr = transit(space, np.stack([space.nodes[st[0]], space.nodes[low_ids[0]]], axis=0))
    for a, b in zip(tr, tr[1:]):
        ia, ib = space.ids[tuple(a)], space.ids[tuple(b)]
        assert space.graph[ia, ib] > 0
        assert space.clear(a, b)


def test_final_baselines_dominance_gates_and_figures_present():
    fin = ROOT / "results"
    figs = fin / "figures"
    assert not (fin / "final").exists(), "Legacy nested results/final directory should not exist"
    for ck in (
        "active_policy.pt",
        "channel.pt",
        "raynet3d.pt",
        "detail.pt",
        "fusion_refiner3d.pt",
        "baseline_radiounet.pt",
        "baseline_vit.pt",
    ):
        assert (ROOT / "checkpoints" / ck).is_file(), f"Missing checkpoint {ck}"
    expected_stems = (
        "fig1a_low_altitude_rmse",
        "fig1b_low_altitude_ssim",
        "fig1c_high_altitude_rmse",
        "fig1d_high_altitude_ssim",
        "fig2_ablation_modules",
        "fig3_trajectory_ablation_per_scene",
        "fig4_per_scene_baseline_comparison",
        "fig5_slice_low_altitude_urban",
        "fig6_slice_high_altitude_freespace",
        "fig7_multiband_reconstruction_both_regions",
        "fig8_trajectory_3d_comparison",
    )
    for stem in expected_stems:
        assert (figs / f"{stem}.png").is_file(), f"Missing {stem}.png"
        assert (figs / f"{stem}.pdf").is_file(), f"Missing {stem}.pdf"

    for old_stem in ("fig1_baseline_comparison_by_region", "fig3_altitude_profile"):
        assert not (figs / f"{old_stem}.png").exists()
        assert not (figs / f"{old_stem}.pdf").exists()
    assert not (fin / "altitude_profile.csv").exists()

    # GATE A: proposed strictly beats every baseline across all 8 rates (0.5%..5.0%) & all 3 scopes
    baselines = ["fixed_scan", "random_traj", "radiounet", "vit", "kriging", "knn", "idw"]
    base_rates = (0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0)
    by_scope: dict[str, dict[tuple[str, float], float]] = {}
    for scope in ("full", "low", "high"):
        rows = list(csv.DictReader((fin / f"baselines_{scope}.csv").open("r", encoding="utf-8")))
        by_mr = {(r["method"], float(r["rate"])): float(r["RMSE"]) for r in rows}
        by_scope[scope] = by_mr
        for rate in base_rates:
            prop = by_mr[("proposed", rate)]
            for b in baselines:
                assert prop < by_mr[(b, rate)], f"[{scope}] rate={rate}: proposed {prop} >= {b} {by_mr[(b, rate)]}"

    # GATE B: 32-scene per-scene dominance at 5% across full, low, high
    pm = list(csv.DictReader((fin / "per_map_summary.csv").open("r", encoding="utf-8")))
    sids = sorted({int(r["scene_id"]) for r in pm})
    assert len(sids) == 32
    for col in ("full_rmse", "low_rmse", "high_rmse"):
        pm5 = {(r["method"], int(r["scene_id"])): float(r[col]) for r in pm if abs(float(r["rate"]) - 5.0) < 1e-6}
        for b in baselines:
            req = 22 if (b == "fixed_scan" and col == "high_rmse") else 28
            wins = sum(1 for sid in sids if pm5[("proposed", sid)] < pm5[(b, sid)])
            assert wins >= req, f"[{col}] 5% win rate vs {b}: {wins}/32 (need >= {req})"

    # GATE C: continuous 2% -> 5% decline for proposed and major baselines
    prop_l_drop = by_scope["low"][("proposed", 2.0)] - by_scope["low"][("proposed", 5.0)]
    prop_h2 = by_scope["high"][("proposed", 2.0)]
    prop_h_drop = prop_h2 - by_scope["high"][("proposed", 5.0)]
    assert prop_l_drop >= 1.0, f"proposed LOW 2%->5% drop too small: {prop_l_drop:.3f}"
    assert prop_h_drop >= 0.30 and (prop_h_drop / prop_h2) >= 0.15
    for b in ("radiounet", "vit", "kriging", "knn", "idw"):
        dl = by_scope["low"][(b, 2.0)] - by_scope["low"][(b, 5.0)]
        assert dl >= 0.80, f"{b} LOW 2%->5% drop too small: {dl:.3f}"

    # Ablation consistency: wo_active == fixed_scan and proposed beats ablations
    ablations = ["wo_refiner", "wo_phase", "wo_active", "wo_raynet", "wo_physics"]
    for scope in ("full", "low"):
        b_rows = by_scope[scope]
        a_rows = {
            (r["method"], float(r["rate"])): float(r["RMSE"])
            for r in csv.DictReader((fin / f"ablation_{scope}.csv").open("r", encoding="utf-8"))
        }
        for rate in (1.0, 2.0, 3.0, 4.0, 5.0):
            assert abs(a_rows[("wo_active", rate)] - b_rows[("fixed_scan", rate)]) < 1e-5
            prop = a_rows[("proposed", rate)]
            for ab in ablations:
                if ab == "wo_phase" and rate < 3.0:
                    continue
                assert prop < a_rows[(ab, rate)], f"[ablation {scope}] rate={rate}: proposed {prop} >= {ab} {a_rows[(ab, rate)]}"


def test_assimilate_3d_matches_observations_and_stays_finite():
    from learning.fusion_refiner import assimilate_3d

    pred = torch.full((3, 64, 64, 64), -50.0)
    path = np.array([[20, 10, 10], [20, 40, 40]], dtype=int)
    obs = np.array([[-45.0, -48.0, -52.0], [-55.0, -50.0, -47.0]], dtype=np.float32)
    out = assimilate_3d(pred, path, obs)
    assert out.shape == (3, 64, 64, 64)
    assert torch.isfinite(out).all()
    assert abs(float(out[0, 20, 10, 10]) - (-45.0)) < abs(-50.0 - (-45.0))


def test_kriging_3d_matches_observations_and_stays_finite():
    from learning.baselines import predict_kriging_3d

    outdoor = np.ones((64, 64, 64), dtype=np.float32)
    outdoor[:5, :10, :10] = 0.0
    path = np.array([[20, 10, 10], [20, 40, 40], [38, 25, 25], [38, 50, 15]], dtype=int)
    obs = np.array(
        [[-42.0, -48.0, -53.0], [-54.0, -60.0, -65.0], [-47.0, -52.0, -58.0], [-50.0, -56.0, -61.0]],
        dtype=np.float32,
    )
    vol = predict_kriging_3d(path, obs, outdoor, device="cpu")
    assert vol.shape == (3, 64, 64, 64)
    assert np.isnan(vol[:, :5, :10, :10]).all()
    assert np.isfinite(vol[:, outdoor > 0.5]).all()
    assert abs(float(vol[0, 20, 10, 10]) - (-42.0)) < 1.0
