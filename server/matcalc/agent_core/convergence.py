"""AgentCore 自动收敛性测试执行与 <1 meV/atom 阈值判定器（消费 convergence_test 规格包）。

设计原则：
- 每个测试点具有独立物理契约指纹（contract_hash）与独立 run_id，严禁混入同一账本；
- 按最高截断能（ENCUT 序列）或最密 k 网格（KPOINTS 序列）为基准，采用“尾部单调全收敛”判据：
  推荐最小参数 i 必须满足对所有 j >= i 均有 |E(j) - E_ref| / N_atoms <= tol_mev_per_atom，杜绝偶然过零伪收敛；
- 所有输出（convergence_summary.json / convergence_report.md / convergence_curve.png）严格写入 outputs/<project>/。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

from pymatgen.io.vasp import Poscar

try:
    from .backends import SimulatedBackend, SshBackend
    from .engine import Engine
    from .layout import outputs_root, task_dir
except ImportError:  # pragma: no cover
    from matcalc.agent_core.backends import SimulatedBackend, SshBackend
    from matcalc.agent_core.engine import Engine
    from matcalc.agent_core.layout import outputs_root, task_dir


def _count_atoms_in_spec(sp: dict[str, Any]) -> int:
    br0 = (sp.get("branches") or [{}])[0]
    if br0.get("poscar_text"):
        return len(Poscar.from_str(br0["poscar_text"]).structure)
    if br0.get("poscar_path"):
        return len(Poscar.from_file(br0["poscar_path"]).structure)
    return 1


def _evaluate_series(
    rows: list[dict[str, Any]],
    sort_key_fn,
    tol_mev_per_atom: float,
) -> dict[str, Any]:
    """对单轴扫描序列计算相对最高精度参考点的 meV/atom 偏差，并给出尾部全收敛推荐点。"""
    done_rows = [r for r in rows if r.get("energy_per_atom_eV") is not None]
    done_rows.sort(key=sort_key_fn)
    if len(done_rows) < 2:
        return {
            "count": len(done_rows),
            "converged": False,
            "recommended_tag": None,
            "recommended": None,
            "reference_tag": done_rows[-1]["tag"] if done_rows else None,
            "points": done_rows,
        }
    ref = done_rows[-1]
    e_ref = float(ref["energy_per_atom_eV"])
    evaluated: list[dict[str, Any]] = []
    for r in done_rows:
        de_mev = (float(r["energy_per_atom_eV"]) - e_ref) * 1000.0
        evaluated.append({
            **r,
            "signed_delta_meV_per_atom": round(de_mev, 4),
            "abs_delta_meV_per_atom": round(abs(de_mev), 4),
            "within_tol": abs(de_mev) <= float(tol_mev_per_atom) + 1e-9,
        })

    # 尾部全收敛判据：从左向右找第一个 i，使得 i..N-1 全部 within_tol（排除最高参考点自身单独充当收敛点）
    rec_idx: Optional[int] = None
    for i in range(len(evaluated) - 1):
        if all(pt["within_tol"] for pt in evaluated[i:]):
            rec_idx = i
            break

    rec_pt = evaluated[rec_idx] if rec_idx is not None else None
    return {
        "count": len(evaluated),
        "tol_mev_per_atom": float(tol_mev_per_atom),
        "converged": rec_pt is not None,
        "recommended_tag": rec_pt["tag"] if rec_pt else None,
        "recommended": (
            {
                "tag": rec_pt["tag"],
                "encut": rec_pt["encut"],
                "kpoints_grid": rec_pt["kpoints_grid"],
                "abs_delta_meV_per_atom": rec_pt["abs_delta_meV_per_atom"],
            }
            if rec_pt else None
        ),
        "reference_tag": ref["tag"],
        "reference_energy_per_atom_eV": round(e_ref, 6),
        "points": evaluated,
    }


def run_convergence_suite(
    bundle: dict[str, Any] | str | Path,
    *,
    engine: Optional[Engine] = None,
    simulate: bool = False,
    tol_mev_per_atom: float = 1.0,
    poll_interval: float = 30.0,
    max_wall_seconds: float = 86400.0,
    out_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """顺序/幂等推进 convergence_test 全部规格点并输出 <tol meV/atom 收敛判定报告与曲线。"""
    if isinstance(bundle, (str, Path)):
        data = json.loads(Path(bundle).read_text(encoding="utf-8"))
    else:
        data = dict(bundle)

    items = data.get("specs") or []
    if not items:
        raise ValueError("收敛测试包不含有效的 specs 列表（请先用 recipe --kind convergence_test 生成）")

    eng = engine or Engine(backend=SimulatedBackend() if simulate else SshBackend())
    first_spec = items[0]["spec"]
    project = str(first_spec["project"])
    tid = str(first_spec.get("task_id") or f"conv_{project}")
    n_atoms = max(1, _count_atoms_in_spec(first_spec))

    point_records: list[dict[str, Any]] = []
    open_gates: list[dict[str, Any]] = []
    any_simulated = False

    for entry in items:
        tag = str(entry["tag"])
        sp = dict(entry["spec"])
        st = eng.init_run(sp)
        rid = st["run_id"]
        r_tid = st.get("task_id") or tid
        wake = eng.run_loop(
            project, rid, poll_interval=poll_interval,
            max_wall_seconds=max_wall_seconds, task_id=r_tid,
        )
        summ = eng.synthesize(project, rid, write=True, task_id=r_tid)
        any_simulated = any_simulated or bool(summ.get("simulated"))
        for g in (wake.get("gates") or []):
            open_gates.append({**g, "run_id": rid, "task_id": r_tid, "point_tag": tag})

        e_total: Optional[float] = None
        if summ.get("rows"):
            e_val = summ["rows"][0].get("energy_eV")
            if e_val is not None:
                e_total = float(e_val)
        kg = [int(x) for x in (entry.get("kpoints_grid") or sp["contract"].get("kpoints_grid") or [1, 1, 1])]
        point_records.append({
            "tag": tag,
            "run_id": rid,
            "task_id": r_tid,
            "encut": int(entry.get("encut") or sp["contract"].get("encut", 520)),
            "kpoints_grid": kg,
            "k_product": int(kg[0] * kg[1] * kg[2]),
            "contract_hash": summ.get("contract_hash"),
            "wake_reason": wake.get("reason"),
            "complete": bool(summ.get("complete")),
            "n_atoms": n_atoms,
            "energy_eV": round(e_total, 8) if e_total is not None else None,
            "energy_per_atom_eV": round(e_total / n_atoms, 8) if e_total is not None else None,
        })

    # 自动识别 ENCUT 扫描点与 KPOINTS 扫描点
    enc_rows = [r for r in point_records if r["tag"].startswith("encut_")]
    k_rows = [r for r in point_records if r["tag"].startswith("k_")]
    if not enc_rows and not k_rows:
        distinct_e = {r["encut"] for r in point_records}
        if len(distinct_e) > 1:
            enc_rows = list(point_records)
        else:
            k_rows = list(point_records)

    enc_eval = _evaluate_series(enc_rows, lambda r: r["encut"], tol_mev_per_atom) if enc_rows else None
    k_eval = _evaluate_series(k_rows, lambda r: (r["k_product"], r["kpoints_grid"]), tol_mev_per_atom) if k_rows else None

    if out_dir is not None:
        od = Path(out_dir)
    else:
        base_td = task_dir(project, tid)
        od = (base_td / "convergence") if base_td.exists() else (outputs_root() / project / "convergence")
    od.mkdir(parents=True, exist_ok=True)

    png_str: Optional[str] = None
    active_panels = [
        ("ENCUT (eV)", enc_eval, lambda p: p["encut"], lambda p: str(p["encut"]))
        for _ in [0] if enc_eval and enc_eval["count"] >= 2
    ] + [
        ("K-mesh", k_eval, lambda p: list(range(len(k_eval["points"]))), lambda p: "x".join(str(x) for x in p["kpoints_grid"]))
        for _ in [0] if k_eval and k_eval["count"] >= 2
    ]
    if active_panels:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            n_pan = len(active_panels)
            fig, axes = plt.subplots(1, n_pan, figsize=(5.8 * n_pan, 4.0), dpi=140)
            if n_pan == 1:
                axes = [axes]
            for ax, (xlabel, ev_obj, _, lbl_fn) in zip(axes, active_panels):
                pts = ev_obj["points"]
                xs = [p["encut"] for p in pts] if xlabel.startswith("ENCUT") else list(range(len(pts)))
                ys = [p["signed_delta_meV_per_atom"] for p in pts]
                ax.axhspan(-tol_mev_per_atom, tol_mev_per_atom, color="#c6f6d5", alpha=0.45,
                           label=f"±{tol_mev_per_atom:g} meV/atom")
                ax.axhline(0.0, color="gray", ls="--", lw=0.8)
                ax.plot(xs, ys, "o-", color="#2b6cb0", lw=1.6, ms=6, label="ΔE / atom")
                if ev_obj.get("recommended_tag"):
                    for idx_p, p in enumerate(pts):
                        if p["tag"] == ev_obj["recommended_tag"]:
                            ax.plot([xs[idx_p]], [ys[idx_p]], "*", color="#c53030", ms=12,
                                    label=f"Recommended: {lbl_fn(p)}")
                if not xlabel.startswith("ENCUT"):
                    ax.set_xticks(xs)
                    ax.set_xticklabels([lbl_fn(p) for p in pts], rotation=20)
                ax.set_xlabel(xlabel)
                ax.set_ylabel("ΔE vs finest ref (meV/atom)")
                ax.set_title(f"Convergence — {xlabel.split()[0]}")
                ax.grid(True, ls=":", alpha=0.4)
                ax.legend(loc="best", fontsize=8)
            fig.tight_layout()
            png_p = od / "convergence_curve.png"
            fig.savefig(str(png_p))
            plt.close(fig)
            png_str = str(png_p.resolve())
        except Exception:  # noqa: BLE001
            pass

    all_complete = all(r["complete"] for r in point_records) and not open_gates
    rec_contract_patch: dict[str, Any] = {}
    if enc_eval and enc_eval.get("recommended"):
        rec_contract_patch["encut"] = enc_eval["recommended"]["encut"]
    if k_eval and k_eval.get("recommended"):
        rec_contract_patch["kpoints_grid"] = k_eval["recommended"]["kpoints_grid"]

    summary: dict[str, Any] = {
        "ok": True,
        "status": "paused_gate" if open_gates else ("done" if all_complete else "incomplete"),
        "project": project,
        "task_id": tid,
        "simulated": any_simulated,
        "n_atoms": n_atoms,
        "tol_mev_per_atom": float(tol_mev_per_atom),
        "total_points": len(point_records),
        "completed_points": sum(1 for r in point_records if r["complete"]),
        "open_gates_count": len(open_gates),
        "open_gates": open_gates,
        "encut_convergence": enc_eval,
        "kpoints_convergence": k_eval,
        "recommended_contract_patch": rec_contract_patch,
        "curve_png": png_str,
        "generated_at": time.time(),
    }

    md_lines = [f"# 收敛性测试评估报告：{project} / {tid}", ""]
    if any_simulated:
        md_lines += ["> ⚠️ **仿真演示数据（SimulatedBackend），非真实 DFT 计算结果！**", ""]
    md_lines += [
        f"- 原子数: `{n_atoms}` | 收敛判据阈值: **`±{tol_mev_per_atom:g} meV/atom`**（尾部单调全收敛）",
        f"- 完成点数: `{summary['completed_points']}/{summary['total_points']}` | 状态: `{summary['status']}`",
        "",
    ]
    for title, ev_obj in (("ENCUT 截断能收敛序列", enc_eval), ("KPOINTS 网格收敛序列", k_eval)):
        if not ev_obj or not ev_obj.get("points"):
            continue
        md_lines += [
            f"## {title}", "",
            f"- 基准点: `{ev_obj.get('reference_tag')}` | 是否达标: `{ev_obj.get('converged')}` | "
            f"**推荐采用**: `{ev_obj.get('recommended_tag') or '尚未收敛（建议加密上限）'}`",
            "",
            "| 点标识 | ENCUT(eV) | K-grid | 总能(eV) | 单原子能量(eV/atom) | ΔE(meV/atom) | 达标 |",
            "|---|---:|---|---:|---:|---:|---|",
        ]
        for pt in ev_obj["points"]:
            kg_s = "×".join(str(x) for x in pt["kpoints_grid"])
            de_s = f"{pt['signed_delta_meV_per_atom']:+.3f}" if "signed_delta_meV_per_atom" in pt else "N/A"
            ok_s = "✓" if pt.get("within_tol") else "✗"
            md_lines.append(
                f"| `{pt['tag']}` | {pt['encut']} | {kg_s} | {pt['energy_eV']} | "
                f"{pt['energy_per_atom_eV']} | {de_s} | {ok_s} |"
            )
        md_lines.append("")
    if rec_contract_patch:
        md_lines += [
            "## 推荐写入正式计算 `contract` 的收敛参数", "",
            "```json",
            json.dumps(rec_contract_patch, ensure_ascii=False, indent=2),
            "```",
        ]

    rep_p = od / "convergence_report.md"
    rep_p.write_text("\n".join(md_lines) + "\n", encoding="utf-8", newline="\n")
    sum_p = od / "convergence_summary.json"
    summary["report_md"] = str(rep_p.resolve())
    summary["summary_json"] = str(sum_p.resolve())
    sum_p.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary
