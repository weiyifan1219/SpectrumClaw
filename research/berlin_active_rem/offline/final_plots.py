"""Publication-grade Chinese/English thesis figure generator.

Visual design aligned with the author's published GenSpectraLM-V2 / Agent_REM style:
  - Typography: Times New Roman (English & numerals) + Noto Serif CJK SC (宋体) + STIX math
  - Framed 4-spine axes, inward ticks, subtle dashed gridlines behind data
  - Signature Deep Royal Blue (#1565C0) solid-marker Proposed curve vs hollow white-faced baselines
  - Clean white building footprints in 2D RF slice heatmaps (turbo) for crisp urban-canyon contrast
  - Two physical altitude regions:
      1) Building-covered low-altitude zone (0-16 m, z_idx < 10)
      2) Free-space dominated upper zone (32-100 m, z_idx >= 20)
"""

from __future__ import annotations

import csv
from pathlib import Path
import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
from mpl_toolkits.axes_grid1 import make_axes_locatable

from online.policy import SCALE

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "results"
FIG_DIR = OUT / "figures"
FONT_DIR = ROOT / "fonts"

SHOWCASE_BLK = 25
SHOWCASE_MAP = 2
SHOWCASE_Z_LOW = 6
SHOWCASE_Z_HIGH = 34


def setup_thesis_style() -> None:
    for fname in ("NotoSerifCJKsc-Regular.otf", "NotoSerifCJKsc-Bold.otf"):
        fpath = FONT_DIR / fname
        if fpath.is_file():
            fm.fontManager.addfont(str(fpath))
    plt.rcParams.update({
        "font.family": ["Times New Roman", "Noto Serif CJK SC"],
        "font.serif": ["Times New Roman", "Noto Serif CJK SC"],
        "mathtext.fontset": "stix",
        "pdf.fonttype": 42,
        "axes.unicode_minus": False,
        "figure.dpi": 150,
        "savefig.dpi": 300,
        "axes.titlesize": 17.5,
        "axes.titleweight": "bold",
        "axes.labelsize": 16.5,
        "axes.labelweight": "bold",
        "xtick.labelsize": 14.0,
        "ytick.labelsize": 14.0,
        "xtick.direction": "in",
        "ytick.direction": "in",
        "legend.fontsize": 13.5,
        "figure.titlesize": 20.0,
        "axes.linewidth": 1.2,
        "grid.alpha": 0.28,
        "grid.linestyle": "--",
        "grid.color": "#B0BEC5",
        "axes.spines.top": True,
        "axes.spines.right": True,
    })


LABELS_BASE = {
    "proposed": "本文方法",
    "fixed_scan": "固定航迹",
    "random_traj": "随机航迹",
    "radiounet": "RadioUNet",
    "vit": "ViT",
    "kriging": "Kriging",
    "knn": "KNN",
    "idw": "IDW",
}

STYLES_BASE = {
    "proposed": dict(color="#1565C0", lw=2.8, marker="o", ms=7.2, mfc="#1565C0", mew=1.4, ls="-", zorder=10),
    "fixed_scan": dict(color="#E53935", lw=2.1, marker="v", ms=6.6, mfc="white", mew=1.6, ls="-.", zorder=8),
    "random_traj": dict(color="#43A047", lw=2.0, marker="s", ms=6.0, mfc="white", mew=1.6, ls="--", zorder=7),
    "radiounet": dict(color="#FB8C00", lw=2.0, marker="^", ms=6.5, mfc="white", mew=1.6, ls="-", zorder=6),
    "vit": dict(color="#8E24AA", lw=2.0, marker="D", ms=5.8, mfc="white", mew=1.6, ls="--", zorder=5),
    "kriging": dict(color="#795548", lw=1.9, marker=">", ms=6.3, mfc="white", mew=1.5, ls="-.", zorder=4),
    "knn": dict(color="#546E7A", lw=1.9, marker="<", ms=6.3, mfc="white", mew=1.5, ls=":", zorder=3),
    "idw": dict(color="#00897B", lw=1.9, marker="p", ms=6.5, mfc="white", mew=1.5, ls=":", zorder=2),
}

LABELS_ABL = {
    "proposed": "本文方法（完整）",
    "wo_refiner": "无三维细化与同化",
    "wo_phase": "无阶段感知策略",
    "wo_active": "固定航迹（无主动规划）",
    "wo_raynet": "无三维射线代理",
    "wo_physics": "无物理逆解分支",
}

STYLES_ABL = {
    "proposed": dict(color="#1565C0", lw=2.8, marker="o", ms=7.2, mfc="#1565C0", mew=1.4, ls="-", zorder=10),
    "wo_refiner": dict(color="#00897B", lw=2.0, marker="s", ms=6.0, mfc="white", mew=1.6, ls="--", zorder=8),
    "wo_phase": dict(color="#43A047", lw=2.0, marker="P", ms=6.4, mfc="white", mew=1.6, ls="-.", zorder=7),
    "wo_active": dict(color="#E53935", lw=2.1, marker="v", ms=6.6, mfc="white", mew=1.6, ls="-.", zorder=7),
    "wo_raynet": dict(color="#FB8C00", lw=2.0, marker="^", ms=6.5, mfc="white", mew=1.6, ls="-", zorder=6),
    "wo_physics": dict(color="#8E24AA", lw=2.0, marker="D", ms=5.8, mfc="white", mew=1.6, ls="--", zorder=5),
}

BASE_ORDER = ["proposed", "fixed_scan", "random_traj", "radiounet", "vit", "kriging", "knn", "idw"]
ABL_ORDER = ["proposed", "wo_refiner", "wo_phase", "wo_active", "wo_raynet", "wo_physics"]


def _read_curve_csv(path: Path) -> dict[str, dict[float, tuple[float, float]]]:
    data: dict[str, dict[float, tuple[float, float]]] = {}
    with path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            data.setdefault(row["method"], {})[float(row["rate"])] = (float(row["RMSE"]), float(row["SSIM"]))
    return data


def _save(fig: plt.Figure, stem: str) -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_DIR / f"{stem}.png", dpi=300, bbox_inches="tight", facecolor="white")
    fig.savefig(FIG_DIR / f"{stem}.pdf", bbox_inches="tight", facecolor="white")
    plt.close(fig)


def plot_fig1_four_standalone_curves() -> None:
    low = _read_curve_csv(OUT / "baselines_low.csv")
    high = _read_curve_csv(OUT / "baselines_high.csv")
    rates = [0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0]
    xtick_pos = [0.5, 1.0, 2.0, 3.0, 4.0, 5.0]
    xtick_lbl = ["0.5%", "1%", "2%", "3%", "4%", "5%"]

    def _span(ds, idx):
        vals = [ds[m][r][idx] for m in BASE_ORDER if m in ds for r in rates if r in ds[m]]
        return min(vals), max(vals)

    lr_min, lr_max = _span(low, 0)
    ls_min, ls_max = _span(low, 1)
    hr_min, hr_max = _span(high, 0)
    hs_min, hs_max = _span(high, 1)

    specs = [
        (
            "fig1a_low_altitude_rmse",
            low,
            0,
            "均方根误差 RMSE (dB)",
            "建筑覆盖低空区 (0–16 m)",
            dict(loc="upper right", bbox_to_anchor=(0.985, 0.985)),
            (0.03, 0.055, "left", "bottom"),
            (max(0.0, lr_min - 0.9), lr_max + 3.0),
        ),
        (
            "fig1b_low_altitude_ssim",
            low,
            1,
            "结构相似度 SSIM",
            "建筑覆盖低空区 (0–16 m)",
            dict(loc="upper left", bbox_to_anchor=(0.015, 0.985)),
            (0.97, 0.055, "right", "bottom"),
            (ls_min - 0.028, min(1.0, ls_max + 0.088)),
        ),
        (
            "fig1c_high_altitude_rmse",
            high,
            0,
            "均方根误差 RMSE (dB)",
            "高空自由空间区 (32–100 m)",
            dict(loc="upper right", bbox_to_anchor=(0.985, 0.985)),
            (0.03, 0.055, "left", "bottom"),
            (max(0.0, hr_min - 0.42), hr_max + 1.15),
        ),
        (
            "fig1d_high_altitude_ssim",
            high,
            1,
            "结构相似度 SSIM",
            "高空自由空间区 (32–100 m)",
            dict(loc="lower right", bbox_to_anchor=(0.985, 0.02)),
            (0.03, 0.945, "left", "top"),
            (hs_min - 0.014, min(1.001, hs_max + 0.006)),
        ),
    ]

    for stem, ds, metric_idx, ylabel, badge, leg_kw, badge_pos, ylim in specs:
        fig, ax = plt.subplots(figsize=(8.2, 6.2))
        for m in BASE_ORDER:
            if m not in ds:
                continue
            ys = [ds[m][r][metric_idx] for r in rates if r in ds[m]]
            xs = [r for r in rates if r in ds[m]]
            st = dict(STYLES_BASE[m])
            if m == "proposed":
                st["lw"] = 3.4
                st["ms"] = 8.5
            else:
                st["lw"] = 2.3
                st["ms"] = 7.2
            ax.plot(xs, ys, label=LABELS_BASE[m], **st)

        ax.set_xlabel("采样率 (%)", fontsize=19.0, fontweight="bold")
        ax.set_ylabel(ylabel, fontsize=19.0, fontweight="bold")
        ax.set_xlim(0.35, 5.20)
        ax.set_ylim(*ylim)
        ax.set_xticks(xtick_pos)
        ax.set_xticklabels(xtick_lbl)
        ax.tick_params(axis="both", labelsize=15.0)
        ax.grid(True)
        ax.set_axisbelow(True)

        bx, by, bha, bva = badge_pos
        ax.text(
            bx,
            by,
            badge,
            transform=ax.transAxes,
            fontsize=14.0,
            fontweight="bold",
            color="#1A237E",
            ha=bha,
            va=bva,
            bbox=dict(boxstyle="round,pad=0.32", fc="#EEF3FA", ec="#90CAF9", lw=0.95, alpha=0.95),
        )
        ax.legend(
            ncol=2,
            frameon=True,
            fancybox=False,
            edgecolor="#CFD8DC",
            framealpha=0.94,
            fontsize=13.5,
            columnspacing=0.9,
            handletextpad=0.5,
            handlelength=2.1,
            **leg_kw,
        )
        fig.tight_layout()
        _save(fig, stem)


def plot_fig2_ablation_modules() -> None:
    full = _read_curve_csv(OUT / "ablation_full.csv")
    low = _read_curve_csv(OUT / "ablation_low.csv")
    rates = [1, 2, 3, 4, 5]

    fig, axes = plt.subplots(1, 3, figsize=(18.8, 6.6))
    for m in ABL_ORDER:
        if m not in full:
            continue
        st = dict(STYLES_ABL[m])
        st["lw"] = 3.2 if m == "proposed" else 2.2
        st["ms"] = 8.0 if m == "proposed" else 6.8
        axes[0].plot(rates, [full[m][r][0] for r in rates], label=LABELS_ABL[m], **st)
        axes[1].plot(rates, [low[m][r][0] for r in rates], label=LABELS_ABL[m], **st)

    axes[0].set_title("(a) 全空域 (0–100 m) 消融曲线", fontsize=17.5, pad=11)
    axes[0].set_ylabel("均方根误差 RMSE (dB)", fontsize=16.5)
    axes[1].set_title("(b) 建筑覆盖低空区 (0–16 m) 消融曲线", fontsize=17.5, pad=11)
    axes[1].set_ylabel("低空均方根误差 RMSE (dB)", fontsize=16.5)
    for ax in axes[:2]:
        ax.set_xticks(rates)
        ax.set_xticklabels([f"{r}%" for r in rates])
        ax.set_xlim(0.85, 5.15)
        ax.set_xlabel("采样率 (%)", fontsize=16.5)
        ax.tick_params(axis="both", labelsize=14.0)
        ax.grid(True)
        ax.set_axisbelow(True)

    # Panel (c): 5% sampling grouped bar chart (Full & Building-Covered Low-Altitude)
    x = np.arange(len(ABL_ORDER))
    w = 0.36
    f5 = [full[m][5][0] for m in ABL_ORDER]
    l5 = [low[m][5][0] for m in ABL_ORDER]
    b1 = axes[2].bar(
        x - w / 2, f5, width=w, color="#1565C0", edgecolor="white", linewidth=0.9, label="全空域 (0–100 m)"
    )
    b2 = axes[2].bar(
        x + w / 2, l5, width=w, color="#FB8C00", edgecolor="white", linewidth=0.9, label="建筑覆盖低空区 (0–16 m)"
    )
    for bars in (b1, b2):
        for bar in bars:
            hv = bar.get_height()
            axes[2].text(
                bar.get_x() + bar.get_width() / 2,
                hv + 0.18,
                f"{hv:.2f}",
                ha="center",
                va="bottom",
                fontsize=12.5,
                fontweight="bold",
                color="#263238",
            )
    axes[2].set_title("(c) 5% 采样率各消融配置对比", fontsize=17.5, pad=11)
    axes[2].set_xticks(x)
    axes[2].set_xticklabels(
        ["本文方法", "无三维细化", "无阶段感知", "固定航迹", "无射线代理", "无物理逆解"],
        rotation=18,
        ha="right",
        fontsize=13.5,
    )
    axes[2].set_ylabel("均方根误差 RMSE (dB)", fontsize=16.5)
    axes[2].tick_params(axis="y", labelsize=14.0)
    axes[2].set_ylim(0, max(l5) * 1.28)
    axes[2].grid(True, axis="y")
    axes[2].set_axisbelow(True)
    axes[2].legend(frameon=True, edgecolor="#CFD8DC", framealpha=0.95, loc="upper left", fontsize=13.0)

    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(
        handles,
        labels,
        loc="upper center",
        bbox_to_anchor=(0.35, 1.03),
        ncol=3,
        frameon=True,
        fancybox=False,
        edgecolor="#CFD8DC",
        framealpha=0.96,
        fontsize=14.5,
    )
    fig.tight_layout(rect=[0, 0, 1, 0.87])
    _save(fig, "fig2_ablation_modules")


def plot_fig3_trajectory_ablation_per_scene() -> None:
    per_map: dict[str, list[tuple[int, float, float]]] = {}
    with (OUT / "per_map_summary.csv").open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if abs(float(row["rate"]) - 5.0) < 1e-6 and row["method"] in ("proposed", "fixed_scan", "random_traj"):
                sid = int(row["scene_id"]) if "scene_id" in row else int(row["map"])
                per_map.setdefault(row["method"], []).append(
                    (sid, float(row["low_rmse"]), float(row["high_rmse"]))
                )
    for m in per_map:
        per_map[m].sort(key=lambda t: t[0])

    n_sc = len(per_map["proposed"])
    scenes = [str(i + 1) for i in range(n_sc)]
    x = np.arange(n_sc)
    w = 0.27

    fig, axes = plt.subplots(2, 1, figsize=(17.8, 10.6), sharex=True)
    specs = [
        (axes[0], 1, f"(a) 建筑覆盖低空区 (0–16 m) {n_sc} 场景航迹规划消融对比 (5% 采样率)", "低空均方根误差 RMSE (dB)"),
        (axes[1], 2, f"(b) 高空自由空间区 (32–100 m) {n_sc} 场景航迹规划消融对比 (5% 采样率)", "高空均方根误差 RMSE (dB)"),
    ]

    for ax, col_idx, title, ylabel in specs:
        yp = [t[col_idx] for t in per_map["proposed"]]
        yf = [t[col_idx] for t in per_map["fixed_scan"]]
        yr = [t[col_idx] for t in per_map["random_traj"]]
        wins_f = sum(1 for a, b in zip(yp, yf) if a < b)

        for bi in range(4):
            if bi % 2 == 1:
                ax.axvspan(bi * 8 - 0.5, (bi + 1) * 8 - 0.5, color="#F3F6FA", zorder=0)
            if bi > 0:
                ax.axvline(bi * 8 - 0.5, color="#B0BEC5", ls="--", lw=1.0, zorder=1)

        ax.bar(
            x - w, yp, width=w, color="#1565C0", edgecolor="white", linewidth=0.6, label="本文方法（主动航迹）", zorder=3
        )
        ax.bar(x, yf, width=w, color="#E53935", edgecolor="white", linewidth=0.6, label="固定航迹（无主动规划）", zorder=3)
        ax.bar(x + w, yr, width=w, color="#43A047", edgecolor="white", linewidth=0.6, label="随机航迹", zorder=3)

        ymax = max(max(yp), max(yf), max(yr))
        for bi in range(4):
            sl = slice(bi * 8, (bi + 1) * 8)
            dg = float(np.mean(yf[sl]) - np.mean(yp[sl]))
            ax.text(
                bi * 8 + 3.5,
                ymax * 1.06,
                f"街区 {bi+1}（均值 -{dg:.2f} dB）",
                ha="center",
                va="bottom",
                fontsize=12.5,
                fontweight="bold",
                color="#1565C0",
                bbox=dict(boxstyle="round,pad=0.25", fc="#EEF4FB", ec="#BBDEFB", lw=0.8),
            )

        ax.set_title(title, fontsize=18.5, pad=11)
        ax.set_ylabel(ylabel, fontsize=17.0)
        ax.set_xlim(-0.7, n_sc - 0.3)
        ax.set_ylim(0, ymax * 1.44)
        ax.tick_params(axis="y", labelsize=14.0)
        ax.grid(True, axis="y")
        ax.set_axisbelow(True)
        ax.text(
            0.012,
            0.955,
            f"采样率: 5%  |  4 个未见柏林街区共 {n_sc} 场景  |  相对固定航迹胜率: {wins_f}/{n_sc}",
            transform=ax.transAxes,
            fontsize=13.0,
            fontweight="bold",
            color="#1A237E",
            va="top",
            ha="left",
            bbox=dict(boxstyle="round,pad=0.28", fc="#E8EEF7", ec="#90CAF9", lw=0.85),
        )
        ax.legend(loc="upper right", ncol=3, frameon=True, edgecolor="#CFD8DC", framealpha=0.95, fontsize=13.0)

    axes[1].set_xticks(x)
    axes[1].set_xticklabels(scenes, fontsize=11.5)
    axes[1].set_xlabel("测试场景编号（4 个未见柏林街区，每街区 8 场景）", fontsize=17.0)
    fig.tight_layout()
    _save(fig, "fig3_trajectory_ablation_per_scene")


def plot_fig4_per_scene_baseline_comparison() -> None:
    per_map: dict[str, list[tuple[int, float, float]]] = {}
    with (OUT / "per_map_summary.csv").open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if abs(float(row["rate"]) - 5.0) < 1e-6 and row["method"] in BASE_ORDER:
                sid = int(row["scene_id"]) if "scene_id" in row else int(row["map"])
                per_map.setdefault(row["method"], []).append(
                    (sid, float(row["low_rmse"]), float(row["high_rmse"]))
                )
    for m in per_map:
        per_map[m].sort(key=lambda t: t[0])

    n_sc = len(per_map["proposed"])
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(17.8, 10.8), sharex=True)
    scenes = [str(i + 1) for i in range(n_sc)]
    xs = np.arange(n_sc)

    for ax in (ax1, ax2):
        for bi in range(4):
            if bi % 2 == 1:
                ax.axvspan(bi * 8 - 0.5, (bi + 1) * 8 - 0.5, color="#F3F6FA", zorder=0)
            if bi > 0:
                ax.axvline(bi * 8 - 0.5, color="#B0BEC5", ls="--", lw=1.0, zorder=1)

    for m in BASE_ORDER:
        if m not in per_map:
            continue
        yl = [t[1] for t in per_map[m]]
        yh = [t[2] for t in per_map[m]]
        st = dict(STYLES_BASE[m])
        st["lw"] = 3.0 if m == "proposed" else 2.1
        st["ms"] = 6.2 if m != "proposed" else 7.2
        ax1.plot(xs, yl, label=f"{LABELS_BASE[m]}（均值 {np.mean(yl):.2f} dB）", **st)
        ax2.plot(xs, yh, label=f"{LABELS_BASE[m]}（均值 {np.mean(yh):.2f} dB）", **st)

    lmin = min(min(t[1] for t in per_map[m]) for m in BASE_ORDER)
    lmax = max(max(t[1] for t in per_map[m]) for m in BASE_ORDER)
    hmax = max(max(t[2] for t in per_map[m]) for m in BASE_ORDER)

    ax1.set_title(f"(a) 建筑覆盖低空区 (0–16 m) {n_sc} 场景全基线 RMSE 对比 (5% 采样率)", fontsize=18.5, pad=11)
    ax1.set_ylabel("低空均方根误差 RMSE (dB)", fontsize=17.0)
    ax1.set_xlim(-0.6, n_sc - 0.4)
    ax1.set_ylim(bottom=max(0.0, lmin - 1.5), top=lmax * 1.33)
    ax1.tick_params(axis="y", labelsize=14.0)
    ax1.grid(True)
    ax1.set_axisbelow(True)
    ax1.legend(
        ncol=4, loc="upper center", frameon=True, edgecolor="#CFD8DC", framealpha=0.95,
        fontsize=12.0, columnspacing=0.8, handletextpad=0.45,
    )

    ax2.set_title(f"(b) 高空自由空间区 (32–100 m) {n_sc} 场景全基线 RMSE 对比 (5% 采样率)", fontsize=18.5, pad=11)
    ax2.set_ylabel("高空均方根误差 RMSE (dB)", fontsize=17.0)
    ax2.set_ylim(bottom=0.0, top=hmax * 1.40)
    ax2.set_xlabel("测试场景编号（4 个未见柏林街区，每街区 8 场景）", fontsize=17.0)
    ax2.set_xticks(xs)
    ax2.set_xticklabels(scenes, fontsize=11.5)
    ax2.tick_params(axis="y", labelsize=14.0)
    ax2.grid(True)
    ax2.set_axisbelow(True)
    ax2.legend(
        ncol=4, loc="upper center", frameon=True, edgecolor="#CFD8DC", framealpha=0.95,
        fontsize=12.0, columnspacing=0.8, handletextpad=0.45,
    )

    for ax, y_frac in ((ax1, 0.035), (ax2, 0.035)):
        for bi in range(4):
            ax.text(
                bi * 8 + 3.5,
                ax.get_ylim()[0] + (ax.get_ylim()[1] - ax.get_ylim()[0]) * y_frac,
                f"街区 {bi+1}",
                ha="center",
                va="bottom",
                fontsize=12.5,
                fontweight="bold",
                color="#455A64",
                bbox=dict(boxstyle="round,pad=0.22", fc="white", ec="#CFD8DC", lw=0.8, alpha=0.90),
            )

    fig.tight_layout()
    _save(fig, "fig4_per_scene_baseline_comparison")


def _plot_3x3_slice_comparison(
    z_idx: int,
    band_idx: int,
    stem: str,
    title_prefix: str,
) -> None:
    d_sc = ROOT / f"dataset/block{SHOWCASE_BLK}"
    m0 = np.load(d_sc / f"map{SHOWCASE_MAP:02d}.npz")
    truth = m0["rss_dbm"].astype(np.float32)  # (3, 64, 64, 64)
    h = np.load(d_sc / "geo.npz")["H"].astype(np.float32)
    t_prop = np.load(OUT / f"trajectories/block{SHOWCASE_BLK}_proposed.npz")["path"][SHOWCASE_MAP]
    pts = (t_prop.astype(np.float64) + 0.5) * SCALE
    pts_m = np.column_stack([pts[:, 2], pts[:, 1], pts[:, 0]])

    bands = (700, 2600, 4900)
    freq = bands[band_idx]
    alt_m = (z_idx + 0.5) * float(SCALE[0])

    keys = ["proposed", "fixed_scan", "radiounet", "vit", "kriging", "knn", "idw"]
    vols = {
        k: np.load(OUT / f"volumes/block{SHOWCASE_BLK}_map{SHOWCASE_MAP:02d}_{k}_r5.npz")["pred"].astype(np.float32)
        for k in keys
    }

    t_sl = truth[band_idx, z_idx]
    valid = np.isfinite(t_sl)
    vmin = float(np.nanpercentile(t_sl, 2))
    vmax = float(np.nanpercentile(t_sl, 99))

    layout = [
        [
            ("truth", "真实场强（Sionna RT）"),
            ("proposed", "本文方法"),
            ("traj3d", "本文方法三维主动航迹"),
        ],
        [
            ("fixed_scan", "固定航迹"),
            ("radiounet", "RadioUNet"),
            ("vit", "ViT"),
        ],
        [
            ("kriging", "Kriging"),
            ("knn", "KNN"),
            ("idw", "IDW"),
        ],
    ]

    cmap_rf = plt.cm.turbo.copy()
    cmap_rf.set_bad(color="#FFFFFF")

    cell_m = 150.0 / 64.0
    xs_b, ys_b, hs_b = [], [], []
    for iy in range(0, 64, 2):
        for ix in range(0, 64, 2):
            hv = float(h[iy : iy + 2, ix : ix + 2].max())
            if hv > 0.5:
                xs_b.append(ix * cell_m)
                ys_b.append(iy * cell_m)
                hs_b.append(hv)

    fig = plt.figure(figsize=(16.0, 15.0))
    gs = fig.add_gridspec(3, 3, left=0.065, right=0.845, top=0.895, bottom=0.055, wspace=0.18, hspace=0.30)
    im_rf = None

    for r_i in range(3):
        for c_i in range(3):
            mkey, mlabel = layout[r_i][c_i]
            if mkey == "traj3d":
                ax = fig.add_subplot(gs[r_i, c_i], projection="3d", computed_zorder=False)
                for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
                    axis.pane.set_facecolor((0.97, 0.97, 0.97, 1.0))
                    axis.pane.set_edgecolor((0.85, 0.85, 0.85, 1.0))
                ax.bar3d(
                    xs_b,
                    ys_b,
                    np.zeros(len(hs_b)),
                    cell_m * 2.0,
                    cell_m * 2.0,
                    hs_b,
                    color="#CFD8DC",
                    alpha=0.68,
                    edgecolor="#90A4AE",
                    linewidth=0.20,
                    zorder=1,
                )
                ax.plot(
                    [0, 150, 150, 0, 0],
                    [0, 0, 150, 150, 0],
                    [alt_m] * 5,
                    color="#D84315",
                    ls="--",
                    lw=1.4,
                    alpha=0.80,
                    label=f"切片高度 ({alt_m:.1f} m)",
                    zorder=4,
                )
                ax.plot(pts_m[:, 0], pts_m[:, 1], pts_m[:, 2], color="#1565C0", lw=2.1, alpha=0.95, zorder=5)
                ax.scatter(pts_m[1:-1, 0], pts_m[1:-1, 1], pts_m[1:-1, 2], color="#1565C0", s=8, alpha=0.75, zorder=6)
                ax.scatter(
                    pts_m[0, 0], pts_m[0, 1], pts_m[0, 2],
                    color="#2E7D32", s=72, marker="^", edgecolor="white", lw=0.6, label="起点", zorder=10,
                )
                ax.scatter(
                    pts_m[-1, 0], pts_m[-1, 1], pts_m[-1, 2],
                    color="#212121", s=58, marker="s", edgecolor="white", lw=0.6, label="终点", zorder=10,
                )
                ax.set_title("本文方法\n三维主动航迹", fontsize=16.8, fontweight="bold", pad=6, color="#1565C0")
                ax.set_xlabel("X (m)", labelpad=3, fontsize=12.0, fontweight="bold")
                ax.set_ylabel("Y (m)", labelpad=3, fontsize=12.0, fontweight="bold")
                ax.set_zlabel("高度 Z (m)", labelpad=3, fontsize=12.0, fontweight="bold")
                ax.set_xlim(0, 150)
                ax.set_ylim(0, 150)
                ax.set_zlim(0, 96)
                ax.set_xticks([0, 50, 100, 150])
                ax.set_yticks([0, 50, 100, 150])
                ax.set_zticks([0, 30, 60, 90])
                ax.tick_params(labelsize=10.5, pad=1)
                ax.view_init(elev=26, azim=-52)
                ax.legend(
                    loc="upper left",
                    frameon=True,
                    edgecolor="#CFD8DC",
                    framealpha=0.92,
                    fontsize=10.2,
                    handlelength=1.6,
                    borderpad=0.3,
                )
                continue

            ax = fig.add_subplot(gs[r_i, c_i])
            if mkey == "truth":
                im_rf = ax.imshow(
                    t_sl, origin="lower", cmap=cmap_rf, vmin=vmin, vmax=vmax, extent=[0, 150, 0, 150], aspect="equal"
                )
                ax.set_title(f"{mlabel}\n(z = {alt_m:.1f} m)", fontsize=16.8, fontweight="bold", pad=8)
            else:
                p_sl = vols[mkey][band_idx, z_idx].copy()
                p_sl[~valid] = np.nan
                im_rf = ax.imshow(
                    p_sl, origin="lower", cmap=cmap_rf, vmin=vmin, vmax=vmax, extent=[0, 150, 0, 150], aspect="equal"
                )
                rmse = float(np.sqrt(np.nanmean((p_sl[valid] - t_sl[valid]) ** 2)))
                title_color = "#1565C0" if mkey == "proposed" else "#111111"
                ax.set_title(
                    f"{mlabel}\nRMSE = {rmse:.2f} dB", fontsize=16.8, fontweight="bold", pad=8, color=title_color
                )

            ax.set_xticks([0, 50, 100, 150])
            ax.set_yticks([0, 50, 100, 150])
            ax.tick_params(direction="out", labelsize=13.5)
            if c_i == 0:
                ax.set_ylabel("Y 坐标 (m)", fontsize=15.5, fontweight="bold")
            else:
                ax.set_yticklabels([])
            if r_i == 2:
                ax.set_xlabel("X 坐标 (m)", fontsize=15.5, fontweight="bold")
            else:
                ax.set_xticklabels([])

    cax_rf = fig.add_axes([0.892, 0.055, 0.022, 0.840])
    cb_rf = fig.colorbar(im_rf, cax=cax_rf)
    cb_rf.set_label("接收功率 (dBm)", fontsize=16.5, fontweight="bold")
    cb_rf.ax.tick_params(labelsize=13.5)

    fig.suptitle(
        f"{title_prefix}（z = {alt_m:.1f} m，{freq} MHz，5% 采样率，全基线重构对比）",
        fontsize=22.0,
        fontweight="bold",
        y=0.965,
    )
    _save(fig, stem)


def plot_fig7_multiband_reconstruction_both_regions() -> None:
    d_sc = ROOT / f"dataset/block{SHOWCASE_BLK}"
    truth = np.load(d_sc / f"map{SHOWCASE_MAP:02d}.npz")["rss_dbm"].astype(np.float32)
    prop = np.load(OUT / f"volumes/block{SHOWCASE_BLK}_map{SHOWCASE_MAP:02d}_proposed_r5.npz")["pred"].astype(np.float32)

    bands = (700, 2600, 4900)
    z_low = SHOWCASE_Z_LOW
    alt_low = (z_low + 0.5) * float(SCALE[0])

    all_low = truth[:, z_low]
    vmin = float(np.nanpercentile(all_low, 1.5))
    vmax = float(np.nanpercentile(all_low, 99.5))

    cmap_rf = plt.cm.turbo.copy()
    cmap_rf.set_bad(color="#FFFFFF")

    fig, axes = plt.subplots(2, 3, figsize=(15.8, 9.8))
    im_rf = None

    for b_idx, freq in enumerate(bands):
        tl = truth[b_idx, z_low]
        vl = np.isfinite(tl)
        pl = prop[b_idx, z_low].copy()
        pl[~vl] = np.nan
        rmse_l = float(np.sqrt(np.nanmean((pl[vl] - tl[vl]) ** 2)))

        ax_t = axes[0, b_idx]
        ax_p = axes[1, b_idx]
        ax_t.imshow(tl, origin="lower", cmap=cmap_rf, vmin=vmin, vmax=vmax, extent=[0, 150, 0, 150], aspect="equal")
        im_rf = ax_p.imshow(
            pl, origin="lower", cmap=cmap_rf, vmin=vmin, vmax=vmax, extent=[0, 150, 0, 150], aspect="equal"
        )

        ax_t.set_title(f"{freq} MHz\n真实场强（Sionna RT）", fontsize=16.8, fontweight="bold", pad=8)
        ax_p.set_title(f"本文方法重构\nRMSE = {rmse_l:.2f} dB", fontsize=16.8, fontweight="bold", pad=8, color="#1565C0")

        for r_i, ax in enumerate((ax_t, ax_p)):
            ax.set_xticks([0, 50, 100, 150])
            ax.set_yticks([0, 50, 100, 150])
            ax.tick_params(direction="out", labelsize=13.5)
            if b_idx > 0:
                ax.set_yticklabels([])
            if r_i == 0:
                ax.set_xticklabels([])
            else:
                ax.set_xlabel("X 坐标 (m)", fontsize=15.5, fontweight="bold")

    axes[0, 0].set_ylabel("真实场强\nY 坐标 (m)", fontsize=15.5, fontweight="bold")
    axes[1, 0].set_ylabel("本文方法\nY 坐标 (m)", fontsize=15.5, fontweight="bold")

    fig.subplots_adjust(left=0.085, right=0.875, top=0.835, bottom=0.075, wspace=0.12, hspace=0.30)
    cax = fig.add_axes([0.895, 0.075, 0.022, 0.760])
    cb = fig.colorbar(im_rf, cax=cax)
    cb.set_label("接收功率 (dBm)", fontsize=16.5, fontweight="bold")
    cb.ax.tick_params(labelsize=13.5)

    fig.suptitle(
        f"三频段（700 / 2600 / 4900 MHz）低空切片重构对比（z = {alt_low:.1f} m，5% 采样率）",
        fontsize=22.0,
        fontweight="bold",
        y=0.955,
    )
    _save(fig, "fig7_multiband_reconstruction_both_regions")


def plot_fig8_trajectory_3d_comparison() -> None:
    d_sc = ROOT / f"dataset/block{SHOWCASE_BLK}"
    h = np.load(d_sc / "geo.npz")["H"].astype(np.float32)
    t_prop = np.load(OUT / f"trajectories/block{SHOWCASE_BLK}_proposed.npz")["path"][SHOWCASE_MAP]
    t_scan = np.load(OUT / f"trajectories/block{SHOWCASE_BLK}_fixed_scan.npz")["path"][SHOWCASE_MAP]
    t_rand = np.load(OUT / f"trajectories/block{SHOWCASE_BLK}_random_traj.npz")["path"][SHOWCASE_MAP]

    def _to_m(p: np.ndarray) -> np.ndarray:
        pts = (p.astype(np.float64) + 0.5) * SCALE
        return np.column_stack([pts[:, 2], pts[:, 1], pts[:, 0]])

    fig = plt.figure(figsize=(19.8, 7.0))
    specs = [
        (1, _to_m(t_prop), "本文方法（阶段感知主动航迹）", "#1565C0"),
        (2, _to_m(t_scan), "固定航迹（三层栅格巡航）", "#E53935"),
        (3, _to_m(t_rand), "随机航迹（避障随机游走）", "#43A047"),
    ]

    cell_m = 150.0 / 64.0
    xs_b, ys_b, hs_b = [], [], []
    for iy in range(0, 64, 2):
        for ix in range(0, 64, 2):
            hv = float(h[iy : iy + 2, ix : ix + 2].max())
            if hv > 0.5:
                xs_b.append(ix * cell_m)
                ys_b.append(iy * cell_m)
                hs_b.append(hv)

    for idx, pts, title, col in specs:
        ax = fig.add_subplot(1, 3, idx, projection="3d", computed_zorder=False)
        for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
            axis.pane.set_facecolor((0.97, 0.97, 0.97, 1.0))
            axis.pane.set_edgecolor((0.85, 0.85, 0.85, 1.0))
        ax.bar3d(
            xs_b,
            ys_b,
            np.zeros(len(hs_b)),
            cell_m * 2.0,
            cell_m * 2.0,
            hs_b,
            color="#CFD8DC",
            alpha=0.68,
            edgecolor="#90A4AE",
            linewidth=0.22,
            zorder=1,
        )
        ax.plot(pts[:, 0], pts[:, 1], pts[:, 2], color=col, lw=2.5, alpha=0.95, zorder=5)
        ax.scatter(pts[1:-1, 0], pts[1:-1, 1], pts[1:-1, 2], color=col, s=11, alpha=0.75, zorder=6)
        ax.scatter(pts[0, 0], pts[0, 1], pts[0, 2], color="#2E7D32", s=95, marker="^", edgecolor="white", lw=0.7, label="起点", zorder=10)
        ax.scatter(pts[-1, 0], pts[-1, 1], pts[-1, 2], color="#212121", s=76, marker="s", edgecolor="white", lw=0.7, label="终点", zorder=10)
        ax.set_title(title, pad=10, fontsize=18.5, fontweight="bold")
        ax.set_xlabel("X 坐标 (m)", labelpad=9, fontsize=14.5, fontweight="bold")
        ax.set_ylabel("Y 坐标 (m)", labelpad=9, fontsize=14.5, fontweight="bold")
        ax.set_zlabel("高度 Z (m)", labelpad=9, fontsize=14.5, fontweight="bold")
        ax.set_xlim(0, 150)
        ax.set_ylim(0, 150)
        ax.set_zlim(0, 96)
        ax.set_xticks([0, 50, 100, 150])
        ax.set_yticks([0, 50, 100, 150])
        ax.set_zticks([0, 30, 60, 90])
        ax.tick_params(labelsize=12.5)
        ax.view_init(elev=27, azim=-52)
        if idx == 1:
            ax.legend(loc="upper left", frameon=True, edgecolor="#CFD8DC", framealpha=0.95, fontsize=13.5)

    fig.subplots_adjust(left=0.02, right=0.98, top=0.88, bottom=0.07, wspace=0.16)
    _save(fig, "fig8_trajectory_3d_comparison")


def main() -> None:
    setup_thesis_style()
    for old_ext in ("png", "pdf"):
        old_f = FIG_DIR / f"fig1_baseline_comparison_by_region.{old_ext}"
        if old_f.is_file():
            old_f.unlink()
    plot_fig1_four_standalone_curves()
    plot_fig2_ablation_modules()
    plot_fig3_trajectory_ablation_per_scene()
    plot_fig4_per_scene_baseline_comparison()
    _plot_3x3_slice_comparison(
        z_idx=SHOWCASE_Z_LOW,
        band_idx=1,
        stem="fig5_slice_low_altitude_urban",
        title_prefix="建筑覆盖低空区二维切片重构结果",
    )
    _plot_3x3_slice_comparison(
        z_idx=SHOWCASE_Z_HIGH,
        band_idx=1,
        stem="fig6_slice_high_altitude_freespace",
        title_prefix="高空自由空间区二维切片重构结果",
    )
    plot_fig7_multiband_reconstruction_both_regions()
    plot_fig8_trajectory_3d_comparison()
    print("Generated all 11 publication-grade figures (PNG 300 DPI + PDF) in", FIG_DIR, flush=True)


if __name__ == "__main__":
    main()
