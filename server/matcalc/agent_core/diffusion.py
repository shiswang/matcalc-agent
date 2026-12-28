"""AgentCore AIMD 离子输运后处理：多段 XDATCAR 拼接 → MSD → 扩散系数 D → 电导率 σ → 多温 Arrhenius 拟合 E_a。

物理与工程约定：
- 仅依赖 numpy 与 matplotlib(Agg)，不依赖 pymatgen 已移除的 DiffusionAnalyzer；
- 自动顺序拼接 RESUME_AIMD 产生的多段 XDATCAR（兼容 NVT 单头与 NPT 逐帧晶格头）；
- 最小镜像解卷绕在分数坐标差分上执行（fdisp -= round(fdisp)），再投影到笛卡尔位移；
- Nernst-Einstein 离子电导率：σ = n·(z·e)^2·D / (k_B·T)，输出 mS/cm 与 S/m；
- 自动审计线性区拟合 R²、短轨迹统计不足与骨架原子熔化偏移警告。
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any, Optional

import numpy as np

KB_EV_PER_K = 8.617333262e-5
KB_J_PER_K = 1.380649e-23
ELEM_CHARGE_C = 1.602176634e-19

DEFAULT_CARRIER_CHARGES: dict[str, float] = {
    "H": 1.0, "Li": 1.0, "Na": 1.0, "K": 1.0, "Rb": 1.0, "Cs": 1.0, "Ag": 1.0, "Cu": 1.0,
    "Mg": 2.0, "Ca": 2.0, "Sr": 2.0, "Ba": 2.0, "Zn": 2.0,
    "Al": 3.0, "Y": 3.0,
    "F": -1.0, "Cl": -1.0, "Br": -1.0, "I": -1.0,
    "O": -2.0, "S": -2.0, "Se": -2.0,
}


def _is_direct_line(ln: str) -> bool:
    s = ln.strip().lower()
    return s.startswith("direct")


def parse_single_xdatcar(path: str | Path) -> tuple[list[str], np.ndarray, np.ndarray]:
    """解析单个 XDATCAR（兼容 NVT 单晶格头与 NPT 逐帧晶格头）。

    返回 (逐原子物种列表 labels, 分数坐标序列 [nframes, natoms, 3], 平均笛卡尔晶格矩阵 3x3 Å)。
    """
    p = Path(path)
    lines = [ln.rstrip("\r\n") for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()]
    if len(lines) < 8:
        raise ValueError(f"XDATCAR 行数过少: {p}")

    def _read_header(start: int) -> tuple[np.ndarray, list[str], int, int]:
        scale = float(lines[start + 1].split()[0])
        lat_rows = [[float(x) for x in lines[start + 2 + r].split()[:3]] for r in range(3)]
        lat = np.asarray(lat_rows, dtype=float) * scale
        sp = lines[start + 5].split()
        cnts = [int(x) for x in lines[start + 6].split()]
        labs: list[str] = []
        for s_el, c in zip(sp, cnts):
            labs.extend([s_el] * c)
        return lat, labs, sum(cnts), start + 7

    lat0, labels, natoms, idx = _read_header(0)
    lattices = [lat0]
    frames: list[list[list[float]]] = []
    n_lines = len(lines)

    while idx < n_lines:
        ln = lines[idx].strip()
        if not ln:
            idx += 1
            continue
        if _is_direct_line(ln):
            idx += 1
            coords: list[list[float]] = []
            for _ in range(natoms):
                if idx >= n_lines:
                    break
                parts = lines[idx].split()
                if len(parts) < 3:
                    break
                try:
                    coords.append([float(parts[0]), float(parts[1]), float(parts[2])])
                except ValueError:
                    break
                idx += 1
            if len(coords) == natoms:
                frames.append(coords)
            continue
        # NPT 模式：下一帧之前重复出现 7 行晶格头（第 idx+5 行为全字母物种名，idx+6 行为全整数计数，idx+7 为 Direct）
        if (
            idx + 7 < n_lines
            and _is_direct_line(lines[idx + 7])
            and all(tok.replace("_", "").isalpha() for tok in lines[idx + 5].split())
            and lines[idx + 5].split()
        ):
            try:
                lat_i, labs_i, nat_i, next_idx = _read_header(idx)
                if nat_i == natoms and labs_i == labels:
                    lattices.append(lat_i)
                    idx = next_idx
                    continue
            except (ValueError, IndexError):
                pass
        idx += 1

    if not frames:
        raise ValueError(f"XDATCAR 未解析到有效坐标帧: {p}")
    mean_lat = np.mean(np.stack(lattices, axis=0), axis=0)
    return labels, np.asarray(frames, dtype=float), mean_lat


def parse_xdatcar_segments(paths: list[str | Path]) -> tuple[list[str], np.ndarray, np.ndarray, list[int]]:
    """按顺序拼接多段 XDATCAR，返回 (labels, frac[N_total, natoms, 3], mean_lattice, per_segment_frames)。"""
    valid_paths = [Path(p) for p in paths if p and Path(p).is_file()]
    if not valid_paths:
        raise ValueError("未提供任何存在的 XDATCAR 轨迹文件")
    all_frames: list[np.ndarray] = []
    all_lats: list[np.ndarray] = []
    seg_counts: list[int] = []
    ref_labels: Optional[list[str]] = None

    for p in valid_paths:
        labs, fr, lat = parse_single_xdatcar(p)
        if ref_labels is None:
            ref_labels = labs
        elif labs != ref_labels:
            raise ValueError(f"分段 XDATCAR 物种序列不一致: {p} ({labs[:6]} vs {ref_labels[:6]})")
        all_frames.append(fr)
        all_lats.append(lat)
        seg_counts.append(int(fr.shape[0]))

    assert ref_labels is not None
    weights = np.asarray(seg_counts, dtype=float)
    mean_lat = sum(w * m for w, m in zip(weights, all_lats)) / max(1.0, float(weights.sum()))
    return ref_labels, np.concatenate(all_frames, axis=0), mean_lat, seg_counts


def compute_msd(frac: np.ndarray, atom_indices: list[int], lattice: np.ndarray) -> np.ndarray:
    """最小镜像分数坐标解卷绕后计算选定原子的均方位移 MSD(t) [Å²]。"""
    sel = frac[:, atom_indices, :]
    fdisp = np.diff(sel, axis=0)
    fdisp -= np.round(fdisp)
    cdisp = fdisp @ lattice
    unwrapped = np.concatenate([np.zeros_like(cdisp[:1]), np.cumsum(cdisp, axis=0)], axis=0)
    sq = np.sum(unwrapped ** 2, axis=2)
    return sq.mean(axis=1)


def _linear_fit(t_ps: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    A = np.vstack([t_ps, np.ones(len(t_ps))]).T
    slope, intercept = np.linalg.lstsq(A, y, rcond=None)[0]
    pred = slope * t_ps + intercept
    ss_res = float(np.sum((y - pred) ** 2))
    ss_tot = float(np.sum((y - float(np.mean(y))) ** 2))
    r2 = (1.0 - ss_res / ss_tot) if ss_tot > 1e-15 else 0.0
    return float(slope), float(intercept), float(r2)


def nernst_einstein_conductivity(
    d_m2_per_s: float,
    n_carriers: int,
    volume_A3: float,
    temp_K: float,
    carrier_charge: float = 1.0,
) -> tuple[float, float]:
    """由扩散系数 D (m²/s) 计算 Nernst-Einstein 电导率，返回 (sigma_mS_per_cm, sigma_S_per_m)。"""
    if d_m2_per_s <= 0 or n_carriers <= 0 or volume_A3 <= 0 or temp_K <= 0:
        return 0.0, 0.0
    vol_m3 = float(volume_A3) * 1e-30
    n_density = float(n_carriers) / vol_m3
    q_c = abs(float(carrier_charge)) * ELEM_CHARGE_C
    sigma_s_per_m = (n_density * (q_c ** 2) * float(d_m2_per_s)) / (KB_J_PER_K * float(temp_K))
    sigma_ms_per_cm = sigma_s_per_m * 10.0  # 1 S/m = 1000 mS / 100 cm = 10 mS/cm
    return sigma_ms_per_cm, sigma_s_per_m


def analyze_aimd_diffusion(
    xdatcar_paths: list[str | Path],
    *,
    species: str,
    timestep_fs: float = 1.0,
    temp_K: float = 300.0,
    dim: int = 3,
    fit_window: tuple[float, float] = (0.2, 0.8),
    carrier_charge: Optional[float] = None,
    out_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """对多段 XDATCAR 执行完整离子扩散与电导率后处理，落盘 CSV/JSON/PNG。"""
    sp = str(species).strip()
    if dim not in (1, 2, 3):
        raise ValueError(f"扩散维度 dim 须为 1/2/3，收到 {dim!r}")
    w0, w1 = float(fit_window[0]), float(fit_window[1])
    if not (0.0 <= w0 < w1 <= 1.0):
        raise ValueError(f"非法拟合区间 fit_window={fit_window!r}，须满足 0 <= start < end <= 1")

    labels, frac, lattice, seg_counts = parse_xdatcar_segments(xdatcar_paths)
    mobile_idx = [i for i, el in enumerate(labels) if el == sp]
    if not mobile_idx:
        raise ValueError(f"XDATCAR 中未找到目标迁移物种 {sp!r}（存在物种: {sorted(set(labels))}）")

    n_frames = int(frac.shape[0])
    dt_ps = float(timestep_fs) / 1000.0
    t_ps = np.arange(n_frames, dtype=float) * dt_ps
    total_ps = float(t_ps[-1]) if n_frames > 1 else 0.0
    vol_A3 = abs(float(np.linalg.det(lattice)))

    msd = compute_msd(frac, mobile_idx, lattice)
    lo = max(1, int(math.floor(n_frames * w0)))
    hi = min(n_frames, max(lo + 3, int(math.ceil(n_frames * w1))))
    if hi > n_frames or hi - lo < 2:
        lo, hi = 0, n_frames
    if hi - lo < 2:
        raise ValueError(f"XDATCAR 总帧数过少 ({n_frames})，无法拟合 MSD 斜率")

    slope, intercept, r2 = _linear_fit(t_ps[lo:hi], msd[lo:hi])
    d_a2_ps = slope / (2.0 * float(dim))
    d_m2_s = d_a2_ps * 1e-12
    d_cm2_s = d_a2_ps * 1e-4

    z_val = float(carrier_charge) if carrier_charge is not None else DEFAULT_CARRIER_CHARGES.get(sp, 1.0)
    sigma_ms_cm, sigma_s_m = nernst_einstein_conductivity(
        max(0.0, d_m2_s), len(mobile_idx), vol_A3, float(temp_K), carrier_charge=z_val,
    )

    warnings: list[str] = []
    if d_a2_ps <= 0:
        warnings.append("MSD_NON_POSITIVE_SLOPE: 拟合斜率 <= 0（温度过低或采样时间不足，未发生有效离子跳迁）")
    elif r2 < 0.85:
        warnings.append(f"MSD_FIT_LOW_R2: 线性区 R²={r2:.3f} < 0.85，扩散统计尚未充分收敛")
    if total_ps < 2.0:
        warnings.append(f"MSD_SHORT_TRAJECTORY: 总轨迹仅 {total_ps:.2f} ps（生产级扩散建议 >= 10~20 ps）")

    # 骨架稳定性体检：非迁移物种的末态 MSD 若过大提示晶格坍塌/整体熔化
    frame_idx = [i for i, el in enumerate(labels) if el != sp]
    framework_msd_last = None
    if frame_idx:
        f_msd = compute_msd(frac, frame_idx, lattice)
        framework_msd_last = round(float(f_msd[-1]), 4)
        if framework_msd_last > 5.0:
            warnings.append(f"FRAMEWORK_MELTED_WARN: 非迁移骨架末态 MSD={framework_msd_last:.2f} Å² > 5 Å²（可能发生副晶格熔化或质心漂移）")

    csv_p_str = None
    json_p_str = None
    png_p_str = None
    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        csv_p = od / f"msd_{sp}.csv"
        with open(csv_p, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["frame", "time_ps", f"msd_{sp}_A2"])
            for idx_f in range(n_frames):
                w.writerow([idx_f, f"{t_ps[idx_f]:.6f}", f"{msd[idx_f]:.6f}"])
        csv_p_str = str(csv_p.resolve())

        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            fig, ax = plt.subplots(figsize=(6.0, 4.0), dpi=140)
            ax.plot(t_ps, msd, color="#2b6cb0", lw=1.5, label=f"MSD ({sp})")
            ax.plot(t_ps[lo:hi], slope * t_ps[lo:hi] + intercept, "--", color="#c53030", lw=1.4,
                    label=f"Fit [{w0:g}-{w1:g}] (R²={r2:.3f})")
            ax.axvspan(float(t_ps[lo]), float(t_ps[hi - 1]), color="#fbd38d", alpha=0.20)
            ax.set_xlabel("Time (ps)")
            ax.set_ylabel("MSD (Å²)")
            ax.set_title(f"MSD — {sp} @ {temp_K:g} K (D = {d_cm2_s:.2e} cm²/s)")
            ax.legend(loc="best", fontsize=8)
            fig.tight_layout()
            png_p = od / f"msd_{sp}.png"
            fig.savefig(str(png_p))
            plt.close(fig)
            png_p_str = str(png_p.resolve())
        except Exception:  # noqa: BLE001
            pass

    res: dict[str, Any] = {
        "species": sp,
        "carrier_charge": z_val,
        "n_ions": len(mobile_idx),
        "n_frames": n_frames,
        "segment_count": len(seg_counts),
        "segment_frames": seg_counts,
        "timestep_fs": float(timestep_fs),
        "total_time_ps": round(total_ps, 4),
        "temperature_K": float(temp_K),
        "dimension": int(dim),
        "volume_A3": round(vol_A3, 4),
        "fit_window": [w0, w1],
        "msd_slope_A2_per_ps": round(slope, 6),
        "fit_R2": round(r2, 4),
        "msd_last_A2": round(float(msd[-1]), 4),
        "framework_msd_last_A2": framework_msd_last,
        "D_A2_per_ps": round(d_a2_ps, 8),
        "D_cm2_per_s": float(f"{d_cm2_s:.6e}"),
        "D_m2_per_s": float(f"{d_m2_s:.6e}"),
        "sigma_mS_per_cm": round(sigma_ms_cm, 4),
        "sigma_S_per_m": round(sigma_s_m, 5),
        "warnings": warnings,
        "msd_csv": csv_p_str,
        "msd_png": png_p_str,
    }
    if out_dir is not None:
        jp = Path(out_dir) / f"diffusion_{sp}.json"
        jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        json_p_str = str(jp.resolve())
    res["diffusion_json"] = json_p_str
    return res


def fit_arrhenius_campaign(
    points: list[dict[str, Any]],
    *,
    species: str,
    extrap_temp_K: float = 300.0,
    out_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """多温度点 Arrhenius 拟合 ln D = ln D0 - E_a / (k_B T) 并外推室温 D 与电导率 σ(300K)。"""
    valid = [
        p for p in points
        if p.get("temperature_K") and float(p["temperature_K"]) > 0
        and p.get("D_A2_per_ps") is not None and float(p["D_A2_per_ps"]) > 0
    ]
    # 按温度升序合并（若同一温度多条分支取几何平均或保留全部采样点）
    valid.sort(key=lambda x: float(x["temperature_K"]))
    distinct_temps = sorted({round(float(p["temperature_K"]), 2) for p in valid})
    if len(valid) < 2 or len(distinct_temps) < 2:
        return {
            "ok": False, "species": species,
            "error": f"有效正扩散系数温度点不足（需 >=2 个不同温度，当前 {len(distinct_temps)} 个）",
            "points_count": len(valid),
        }

    temps = np.asarray([float(p["temperature_K"]) for p in valid], dtype=float)
    d_a2 = np.asarray([float(p["D_A2_per_ps"]) for p in valid], dtype=float)
    ln_d = np.log(d_a2)
    x_var = -1.0 / (KB_EV_PER_K * temps)
    A = np.vstack([x_var, np.ones(len(temps))]).T
    ea_ev, ln_d0 = np.linalg.lstsq(A, ln_d, rcond=None)[0]
    pred = ea_ev * x_var + ln_d0
    ss_res = float(np.sum((ln_d - pred) ** 2))
    ss_tot = float(np.sum((ln_d - float(np.mean(ln_d))) ** 2))
    r2 = (1.0 - ss_res / ss_tot) if ss_tot > 1e-15 else 1.0

    d0_a2_ps = math.exp(float(ln_d0))
    d0_cm2_s = d0_a2_ps * 1e-4

    t_ref = float(extrap_temp_K)
    ln_d_ref = float(ln_d0) - float(ea_ev) / (KB_EV_PER_K * t_ref)
    d_ref_a2_ps = math.exp(max(-700.0, min(700.0, ln_d_ref)))
    d_ref_m2_s = d_ref_a2_ps * 1e-12
    d_ref_cm2_s = d_ref_a2_ps * 1e-4

    # 用第一条记录的晶胞体积、载流子个数和电荷估算室温 Nernst-Einstein 电导率
    ref_pt = valid[0]
    n_ions = int(ref_pt.get("n_ions") or 0)
    vol_A3 = float(ref_pt.get("volume_A3") or 0.0)
    z_val = float(ref_pt.get("carrier_charge") or DEFAULT_CARRIER_CHARGES.get(species, 1.0))
    sigma_ref_ms_cm, _ = nernst_einstein_conductivity(d_ref_m2_s, n_ions, vol_A3, t_ref, carrier_charge=z_val)

    warnings: list[str] = []
    if len(distinct_temps) < 3:
        warnings.append("ARRHENIUS_TWO_POINT_ONLY: 仅 2 个温度点，拟合自由度为 0（生产级结论建议 >= 3 个温度点）")
    if r2 < 0.90 and len(distinct_temps) >= 3:
        warnings.append(f"ARRHENIUS_LOW_R2: ln(D) vs 1/T 线性拟合 R²={r2:.3f} < 0.90（可能存在相变或低温段统计未收敛）")
    if ea_ev < 0:
        warnings.append(f"ARRHENIUS_NEGATIVE_EA: 拟合激活能 Ea={ea_ev:.4f} eV < 0，物理异常请复核各温区 MSD 斜率")

    png_str = None
    json_str = None
    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            inv_1000 = 1000.0 / temps
            d_cm2_pts = d_a2 * 1e-4
            fig, ax = plt.subplots(figsize=(6.0, 4.2), dpi=140)
            ax.semilogy(inv_1000, d_cm2_pts, "o", color="#2b6cb0", ms=7, label="AIMD D(T)")
            t_grid = np.linspace(min(float(temps.min()), t_ref), float(temps.max()), 80)
            d_fit_cm2 = np.exp(float(ln_d0) - float(ea_ev) / (KB_EV_PER_K * t_grid)) * 1e-4
            ax.semilogy(1000.0 / t_grid, d_fit_cm2, "--", color="#c53030", lw=1.5,
                        label=f"Arrhenius Fit (Ea={ea_ev:.3f} eV, R²={r2:.3f})")
            ax.set_xlabel("1000 / T (K⁻¹)")
            ax.set_ylabel("Diffusivity D (cm²/s)")
            ax.set_title(f"Arrhenius Plot — {species} (σ@{t_ref:g}K ≈ {sigma_ref_ms_cm:.3g} mS/cm)")
            ax.grid(True, which="both", ls=":", alpha=0.4)
            ax.legend(loc="best", fontsize=8)
            fig.tight_layout()
            png_p = od / f"arrhenius_{species}.png"
            fig.savefig(str(png_p))
            plt.close(fig)
            png_str = str(png_p.resolve())
        except Exception:  # noqa: BLE001
            pass

    res: dict[str, Any] = {
        "ok": True,
        "species": species,
        "points_count": len(valid),
        "distinct_temps_count": len(distinct_temps),
        "high_confidence": bool(len(distinct_temps) >= 3 and r2 >= 0.90 and ea_ev > 0),
        "Ea_eV": round(float(ea_ev), 4),
        "D0_A2_per_ps": float(f"{d0_a2_ps:.6e}"),
        "D0_cm2_per_s": float(f"{d0_cm2_s:.6e}"),
        "fit_R2": round(r2, 4),
        "extrap_temp_K": t_ref,
        "D_extrap_cm2_per_s": float(f"{d_ref_cm2_s:.6e}"),
        "sigma_extrap_mS_per_cm": float(f"{sigma_ref_ms_cm:.4e}"),
        "points": [
            {
                "branch_id": p.get("branch_id"),
                "temperature_K": float(p["temperature_K"]),
                "D_A2_per_ps": float(p["D_A2_per_ps"]),
                "D_cm2_per_s": p.get("D_cm2_per_s"),
                "sigma_mS_per_cm": p.get("sigma_mS_per_cm"),
                "fit_R2": p.get("fit_R2"),
            }
            for p in valid
        ],
        "warnings": warnings,
        "arrhenius_png": png_str,
    }
    if out_dir is not None:
        jp = Path(out_dir) / f"arrhenius_{species}.json"
        jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        json_str = str(jp.resolve())
    res["arrhenius_json"] = json_str
    return res
