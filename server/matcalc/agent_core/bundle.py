"""AgentCore 可复现归档包与数值接地论文 Methods 双语导出器（纯本地只读账本，不写账本、不拷贝版权 POTCAR）。

导出包结构（默认位于 <run_dir>/repro_bundle/）：
- protocol_table.md / protocol_contract.json : 完整计算协议、泛函、截断能、展宽、色散修正、逐元素 POTCAR TITEL 与有效 U 值表；
- methods_zh.md / methods_en.md              : 确定性生成的论文「计算方法与结果摘要」（中英双语），强制通过 check_numeric_grounding 零幻觉校验；
- inputs_snapshot/<branch>/                  : 各分支最终采纳 attempt 的 INCAR / KPOINTS / POSCAR / CONTCAR（严格排除 POTCAR 原始赝势文件以遵守版权纪律）；
- results/                                   : summary.json / comparison.csv / report.md / manifest.json 及全部图表（TDOS/NEB/MSD/Arrhenius）；
- bundle_manifest.json                       : 全文件 SHA256 清单、接地校验凭证与赝势版权脱敏声明。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any, Optional

try:
    from .contract import ProtocolContract
    from .engine import Engine
    from .ledger import RunLedger
    from .sockets import collect_verified_numbers
    from .verify import check_numeric_grounding
except ImportError:  # pragma: no cover
    from matcalc.agent_core.contract import ProtocolContract
    from matcalc.agent_core.engine import Engine
    from matcalc.agent_core.ledger import RunLedger
    from matcalc.agent_core.sockets import collect_verified_numbers
    from matcalc.agent_core.verify import check_numeric_grounding

_FORBIDDEN_SNAPSHOT_FILENAMES = {"POTCAR", "WAVECAR", "CHGCAR", "AECCAR0", "AECCAR1", "AECCAR2"}

_IVDW_NAMES_ZH = {11: "DFT-D3 零阻尼色散修正", 12: "DFT-D3(BJ) 阻尼色散修正", 20: "Tkatchenko-Scheffler 色散修正"}
_IVDW_NAMES_EN = {
    11: "Grimme DFT-D3 zero-damping dispersion correction",
    12: "Grimme DFT-D3(BJ) dispersion correction",
    20: "Tkatchenko-Scheffler dispersion correction",
}


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _draft_grounded_methods_zh(st: dict[str, Any], summary: dict[str, Any],
                               contract: ProtocolContract, all_species: list[str],
                               stages_used: set[str]) -> str:
    lines: list[str] = ["# 计算方法与核验结果摘要（中文版）", ""]
    if summary.get("simulated"):
        lines += [
            "> **警告：以下文本基于 SimulatedBackend 离线仿真数据自动生成，仅供工程闭环测试，不可作为真实 DFT 论文数据发表！**",
            "",
        ]
    scheme_desc = "广义梯度近似 PBE 泛函" if contract.scheme.upper() == "GGA" else f"{contract.scheme} 泛函"
    pot_pairs = "、".join(f"{el} (`{contract.potcar_for(el)}`)" for el in all_species)
    p1 = (
        f"所有密度泛函理论（DFT）第一性原理计算均基于投影缀加波（PAW）方法与 {scheme_desc} 执行。"
        f"各元素采用标准 PAW 赝势配置：{pot_pairs}。"
        f"平面波基组截断能（ENCUT）统一设为 {int(contract.encut)} eV，"
        f"电子自洽迭代能量收敛判据（EDIFF）设为 {contract.ediff:.1e} eV。"
    )
    if contract.ismear == -5:
        p1 += f" 体相总能与态密度采用四面体展宽法（ISMEAR = {int(contract.ismear)}），展宽参数 SIGMA = {contract.sigma:g} eV。"
    else:
        p1 += f" 费米面电子占据采用展宽方案 ISMEAR = {int(contract.ismear)}，展宽宽度 SIGMA = {contract.sigma:g} eV。"
    if contract.kpoints_grid:
        kg = contract.kpoints_grid
        p1 += f" 布里渊区采用以 Gamma 点为中心的 {kg[0]} × {kg[1]} × {kg[2]} k 点网格采样。"
    elif contract.effective_kspacing() is not None:
        p1 += f" 布里渊区采样按 VASP KSPACING = {contract.effective_kspacing():g} Å⁻¹（Gamma 中心）自动生成。"
    elif contract.uses_mp_kpoints():
        if contract.mp_reciprocal_density is not None:
            p1 += f" 布里渊区采用 Materials Project 倒空间体积密度标准（{contract.mp_reciprocal_density:g} Å⁻³）自动生成 k 点网格。"
        else:
            p1 += " 布里渊区采用 Materials Project 倒空间体积密度标准（弛豫 64 Å⁻³、静态 100 Å⁻³）自动生成 k 点网格。"
    if contract.ivdw:
        vdw_zh = _IVDW_NAMES_ZH.get(int(contract.ivdw), "范德华色散修正")
        p1 += f" 弱相互作用采用 {vdw_zh}（IVDW = {int(contract.ivdw)}）。"
    if contract.ispin == 2:
        p1 += f" 体系开启共线自旋极化计算（ISPIN = {int(contract.ispin)}）。"
    if contract.u_map:
        u_txt = "、".join(f"{el} = {float(val):.2f} eV" for el, val in sorted(contract.u_map.items()) if float(val) != 0.0)
        if u_txt:
            src_zh = "Materials Project 标准校准值" if contract.u_source == "mp_official" else "固定有效 Hubbard 参数"
            p1 += f" 强关联局域电子采用 Dudarev DFT+U 方法描述，有效 U 值（{src_zh}）设为：{u_txt}。"
    lines += ["## 计算方法（Computational Methods）", "", p1, ""]

    stage_notes: list[str] = []
    if "relax" in stages_used:
        stage_notes.append("结构弛豫收敛后，在收敛几何上进一步派生统一静态单点计算以消除 Pulay 应力误差，组能量仅取静态能量。")
    if "dos" in stages_used:
        stage_notes.append("电子态密度（DOS）在静态收敛结构上采用固定电荷或加密 k 点网格单点计算提取。")
    if "bader" in stages_used:
        stage_notes.append("Bader 电荷转移基于全电子核心加价电子重构电荷密度网格进行拓扑盆积分获得。")
    if "neb" in stages_used:
        stage_notes.append("离子迁移路径与过渡态鞍点采用爬坡图像弹性带（CI-NEB）方法搜索确定。")
    if "aimd" in stages_used:
        stage_notes.append("从头算分子动力学（AIMD）轨迹经最小镜像周期解卷绕后拟合均方位移（MSD）、Nernst-Einstein 电导率与 Arrhenius 激活能。")
    if stage_notes:
        lines += [" ".join(stage_notes), ""]

    res_bullets: list[str] = []
    for gname, g in (summary.get("groups") or {}).items():
        if g.get("value_eV") is not None and g.get("complete"):
            res_bullets.append(f"- 组/方程 `{gname}` 核验结算能量为 {float(g['value_eV']):.4f} eV（排序置信度：`{g.get('ranking_confidence')}`）。")
    for bid, dr in (summary.get("dos_results") or {}).items():
        if dr.get("band_gap_eV") is not None:
            res_bullets.append(f"- 分支 `{bid}` 态密度带隙为 {float(dr['band_gap_eV']):.4f} eV。")
    for bid, nr in (summary.get("neb_results") or {}).items():
        if nr.get("forward_barrier_eV") is not None:
            res_bullets.append(f"- 分支 `{bid}` CI-NEB 正向迁移势垒为 {float(nr['forward_barrier_eV']):.4f} eV。")
    for sp, arr in (summary.get("arrhenius_results") or {}).items():
        if isinstance(arr, dict) and arr.get("ok") and arr.get("Ea_eV") is not None:
            res_bullets.append(
                f"- 迁移物种 `{sp}` 多温 AIMD 拟合激活能 Ea = {float(arr['Ea_eV']):.4f} eV（R² = {float(arr['fit_R2']):.4f}）。"
            )
    if res_bullets:
        lines += ["## 已核验核心数值（Verified Key Quantities）", "", *res_bullets, ""]
    return "\n".join(lines).rstrip() + "\n"


def _draft_grounded_methods_en(st: dict[str, Any], summary: dict[str, Any],
                               contract: ProtocolContract, all_species: list[str],
                               stages_used: set[str]) -> str:
    lines: list[str] = ["# Computational Methods and Verified Results Summary", ""]
    if summary.get("simulated"):
        lines += [
            "> **WARNING: Generated from SimulatedBackend synthetic test outputs. Do NOT publish as real DFT results.**",
            "",
        ]
    scheme_en = (
        "Perdew-Burke-Ernzerhof (PBE) generalized gradient approximation (GGA)"
        if contract.scheme.upper() == "GGA"
        else f"{contract.scheme} exchange-correlation functional"
    )
    pot_pairs = ", ".join(f"{el} (`{contract.potcar_for(el)}`)" for el in all_species)
    p1 = (
        f"First-principles density functional theory (DFT) calculations were performed within the projector augmented-wave (PAW) "
        f"formalism using the {scheme_en}. Standard PAW datasets were employed for {pot_pairs}. "
        f"The plane-wave kinetic energy cutoff (ENCUT) was set to {int(contract.encut)} eV, "
        f"and the electronic self-consistent energy convergence threshold (EDIFF) was set to {contract.ediff:.1e} eV."
    )
    if contract.ismear == -5:
        p1 += f" Electronic occupancies were treated with the tetrahedron method with Blöchl corrections (ISMEAR = {int(contract.ismear)}, SIGMA = {contract.sigma:g} eV)."
    else:
        p1 += f" Electronic smearing used ISMEAR = {int(contract.ismear)} with a smearing width SIGMA = {contract.sigma:g} eV."
    if contract.kpoints_grid:
        kg = contract.kpoints_grid
        p1 += f" Brillouin-zone integration used a Gamma-centered {kg[0]} × {kg[1]} × {kg[2]} k-point mesh."
    elif contract.effective_kspacing() is not None:
        p1 += f" Brillouin-zone sampling was controlled via VASP KSPACING = {contract.effective_kspacing():g} Å⁻¹ (Gamma-centered)."
    elif contract.uses_mp_kpoints():
        if contract.mp_reciprocal_density is not None:
            p1 += f" Brillouin-zone integration used the Materials Project reciprocal-volume density scheme ({contract.mp_reciprocal_density:g} Å⁻³)."
        else:
            p1 += " Brillouin-zone integration used the Materials Project reciprocal-volume density scheme (64 Å⁻³ for relaxation and 100 Å⁻³ for static evaluations)."
    if contract.ivdw:
        vdw_en = _IVDW_NAMES_EN.get(int(contract.ivdw), "van der Waals dispersion correction")
        p1 += f" Long-range dispersion interactions were included via the {vdw_en} (IVDW = {int(contract.ivdw)})."
    if contract.ispin == 2:
        p1 += f" Collinear spin polarization was enabled (ISPIN = {int(contract.ispin)})."
    if contract.u_map:
        u_txt = ", ".join(f"{el} = {float(val):.2f} eV" for el, val in sorted(contract.u_map.items()) if float(val) != 0.0)
        if u_txt:
            p1 += f" Localized d/f states were treated with the Dudarev DFT+U scheme using effective U values of {u_txt}."
    lines += ["## Computational Methods", "", p1, ""]

    stage_notes: list[str] = []
    if "relax" in stages_used:
        stage_notes.append(
            "Converged structural relaxations were followed by uniform static single-point evaluations to eliminate Pulay stress errors; "
            "only static energies enter the reported group energies."
        )
    if "dos" in stages_used:
        stage_notes.append("Electronic density of states (DOS) was evaluated on the relaxed static geometry.")
    if "bader" in stages_used:
        stage_notes.append("Atomic charge transfer was quantified via Bader topological partitioning on reconstructed all-electron charge densities.")
    if "neb" in stages_used:
        stage_notes.append("Migration pathways and saddle-point barriers were determined using climbing-image nudged elastic band (CI-NEB) calculations.")
    if "aimd" in stages_used:
        stage_notes.append(
            "Ab initio molecular dynamics (AIMD) trajectories were unwrapped under minimum-image periodicity to extract mean-squared displacements (MSD), Nernst-Einstein ionic conductivities, and Arrhenius activation barriers."
        )
    if stage_notes:
        lines += [" ".join(stage_notes), ""]

    res_bullets: list[str] = []
    for gname, g in (summary.get("groups") or {}).items():
        if g.get("value_eV") is not None and g.get("complete"):
            res_bullets.append(f"- Group/Equation `{gname}`: verified energy = {float(g['value_eV']):.4f} eV (confidence: `{g.get('ranking_confidence')}`).")
    for bid, dr in (summary.get("dos_results") or {}).items():
        if dr.get("band_gap_eV") is not None:
            res_bullets.append(f"- Branch `{bid}`: DOS band gap = {float(dr['band_gap_eV']):.4f} eV.")
    for bid, nr in (summary.get("neb_results") or {}).items():
        if nr.get("forward_barrier_eV") is not None:
            res_bullets.append(f"- Branch `{bid}`: CI-NEB forward migration barrier = {float(nr['forward_barrier_eV']):.4f} eV.")
    for sp, arr in (summary.get("arrhenius_results") or {}).items():
        if isinstance(arr, dict) and arr.get("ok") and arr.get("Ea_eV") is not None:
            res_bullets.append(
                f"- Mobile species `{sp}`: Arrhenius activation energy Ea = {float(arr['Ea_eV']):.4f} eV (R² = {float(arr['fit_R2']):.4f})."
            )
    if res_bullets:
        lines += ["## Verified Key Quantities", "", *res_bullets, ""]
    return "\n".join(lines).rstrip() + "\n"


def export_reproducibility_bundle(
    project: str,
    run_id: str,
    *,
    task_id: Optional[str] = None,
    out_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """只读读取指定 run 账本与已审计产物，打包可复现 SI 归档包与双语数值接地 Methods。"""
    led = RunLedger(project, run_id, task_id=task_id)
    if not led.exists():
        return {"ok": False, "error": f"未找到运行账本 {project}/{run_id}"}
    st = led.load()
    contract = ProtocolContract.from_dict(st["contract"])

    # 只读调用 synthesize(write=False) 获取内存最新汇总，绝不改写原账本目录
    eng = Engine()
    summary = eng.synthesize(project, run_id, write=False, task_id=task_id)
    verified_nums = collect_verified_numbers(summary)

    bdir = Path(out_dir) if out_dir is not None else (led.dir / "repro_bundle")
    bdir.mkdir(parents=True, exist_ok=True)
    in_snap_root = bdir / "inputs_snapshot"
    res_root = bdir / "results"
    in_snap_root.mkdir(parents=True, exist_ok=True)
    res_root.mkdir(parents=True, exist_ok=True)

    branches = st.get("branches") or {}
    all_species_set: set[str] = set()
    stages_used: set[str] = set()
    potcar_audit_records: list[dict[str, Any]] = []
    copied_inputs: list[str] = []

    for bid in st.get("branch_order") or list(branches.keys()):
        b = branches.get(bid) or {}
        all_species_set.update(b.get("species_order") or [])
        if b.get("stage"):
            stages_used.add(str(b["stage"]))
        att = int(b.get("attempt") or 0)
        ev = b.get("verified_evidence") or b.get("last_evidence") or {}
        potcar_audit_records.append({
            "branch_id": bid,
            "stage": b.get("stage"),
            "status": b.get("status"),
            "adopted_attempt": att if att > 0 else None,
            "reused": bool(b.get("status") == "reused" or ev.get("reused")),
            "species_order": b.get("species_order"),
            "potcar_variants": ev.get("potcar_variants") or [contract.potcar_for(el) for el in (b.get("species_order") or [])],
            "potcar_titels_full": ev.get("potcar_titels_full"),
            "outcar_sha256": ev.get("outcar_sha256"),
        })

        # 归档最终采纳 attempt 的非版权轻量输入与收敛 CONTCAR（严格排除 POTCAR/WAVECAR/CHGCAR）
        src_in = (led.branch_dir(bid) / f"a{att}" / "input") if att > 0 else (led.branch_dir(bid) / "draft")
        dest_b = in_snap_root / bid
        if src_in.is_dir():
            dest_b.mkdir(parents=True, exist_ok=True)
            for p in sorted(src_in.rglob("*")):
                if not p.is_file() or p.name in _FORBIDDEN_SNAPSHOT_FILENAMES:
                    continue
                if p.name in ("INCAR", "KPOINTS", "POSCAR"):
                    rel = p.relative_to(src_in)
                    dp = dest_b / rel
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dp)
                    copied_inputs.append(dp.relative_to(bdir).as_posix())
        cp_str = b.get("last_contcar_path")
        if cp_str and Path(cp_str).is_file():
            dest_b.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(cp_str), dest_b / "CONTCAR")
            copied_inputs.append((dest_b / "CONTCAR").relative_to(bdir).as_posix())

    all_species = sorted(all_species_set)

    # 1. 写入协议参数表 protocol_contract.json + protocol_table.md
    proto_json = {
        "project": project,
        "task_id": st.get("task_id"),
        "run_id": run_id,
        "contract_hash": st.get("contract_hash"),
        "simulated": bool(summary.get("simulated")),
        "contract": contract.to_dict(),
        "potcar_policy": "excluded_raw_potcar_copyright_titel_fingerprints_only",
        "branches_potcar_audit": potcar_audit_records,
    }
    (bdir / "protocol_contract.json").write_text(json.dumps(proto_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    pt_lines = [
        f"# DFT 计算协议与赝势指纹表：{project} / {run_id}", "",
        f"- 物理契约指纹 (`contract_hash`): `{st.get('contract_hash')}`",
        f"- 交换关联泛函: `{contract.scheme}` | 对接 MP 标准: `{contract.align_mp}`",
        f"- 截断能 `ENCUT`: `{contract.encut} eV` | `ISMEAR`: `{contract.ismear}` | `SIGMA`: `{contract.sigma} eV`",
        f"- `EDIFF`: `{contract.ediff}` | `IVDW`: `{contract.ivdw}` | `ISPIN`: `{contract.ispin}`",
        f"- `kpoints_grid`: `{contract.kpoints_grid}` | `kpoints_mode`: `{contract.kpoints_mode}` | `KSPACING`: `{contract.effective_kspacing()}` | `u_source`: `{contract.u_source}`",
        "",
        "## 元素赝势与有效 U 值（原始 POTCAR 因版权不随包分发，仅记录反解 TITEL）", "",
        "| 元素 | 契约赝势变体 | U_eff (eV) | LDAUL |",
        "|---|---|---:|---:|",
    ]
    for el in all_species:
        uv = float(contract.u_map.get(el, 0.0))
        lv = int(contract.ldau_l.get(el, 2 if uv != 0.0 else -1))
        pt_lines.append(f"| {el} | `{contract.potcar_for(el)}` | {uv:.2f} | {lv} |")
    (bdir / "protocol_table.md").write_text("\n".join(pt_lines) + "\n", encoding="utf-8", newline="\n")

    # 2. 生成并强制数值接地核验中英双语论文 Methods
    methods_zh = _draft_grounded_methods_zh(st, summary, contract, all_species, stages_used)
    methods_en = _draft_grounded_methods_en(st, summary, contract, all_species, stages_used)
    ungrounded_zh = check_numeric_grounding(methods_zh, verified_nums)
    ungrounded_en = check_numeric_grounding(methods_en, verified_nums)
    grounding_ok = (len(ungrounded_zh) == 0 and len(ungrounded_en) == 0)

    p_zh = bdir / "methods_zh.md"
    p_en = bdir / "methods_en.md"
    p_zh.write_text(methods_zh, encoding="utf-8", newline="\n")
    p_en.write_text(methods_en, encoding="utf-8", newline="\n")

    # 3. 归档汇总结果与图表文件
    (res_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for fn in ("report.md", "comparison.csv", "manifest.json"):
        src_f = led.dir / fn
        if src_f.is_file():
            shutil.copy2(src_f, res_root / fn)

    artifact_candidates: list[tuple[str, Optional[str]]] = []
    for bid, dr in (summary.get("dos_results") or {}).items():
        artifact_candidates.extend([(f"{bid}_tdos.png", dr.get("tdos_png")), (f"{bid}_tdos.txt", dr.get("tdos_txt"))])
    for bid, nr in (summary.get("neb_results") or {}).items():
        artifact_candidates.extend([(f"{bid}_neb_profile.png", nr.get("profile_png")), (f"{bid}_neb_profile.txt", nr.get("profile_txt"))])
    for bid, br in (summary.get("bader_results") or {}).items():
        artifact_candidates.extend([(f"{bid}_bader_charges.csv", br.get("bader_csv")), (f"{bid}_bader_summary.json", br.get("bader_json"))])
    for bid, ar in (summary.get("aimd_results") or {}).items():
        diff = ar.get("diffusion") if isinstance(ar.get("diffusion"), dict) else {}
        artifact_candidates.extend([(f"{bid}_msd.png", diff.get("msd_png")), (f"{bid}_msd.csv", diff.get("msd_csv"))])
    for sp, arr in (summary.get("arrhenius_results") or {}).items():
        if isinstance(arr, dict):
            artifact_candidates.extend([(f"arrhenius_{sp}.png", arr.get("arrhenius_png")), (f"arrhenius_{sp}.json", arr.get("arrhenius_json"))])

    for dest_name, src_str in artifact_candidates:
        if src_str and Path(src_str).is_file():
            shutil.copy2(Path(src_str), res_root / dest_name)

    # 4. 生成全包文件 SHA256 清单
    bundle_files = []
    for fp in sorted(bdir.rglob("*")):
        if fp.is_file() and fp.name != "bundle_manifest.json":
            assert fp.name not in _FORBIDDEN_SNAPSHOT_FILENAMES, f"严禁打包受限文件: {fp}"
            bundle_files.append({
                "path": fp.relative_to(bdir).as_posix(),
                "bytes": fp.stat().st_size,
                "sha256": _sha256(fp),
            })

    manifest_out = {
        "ok": grounding_ok,
        "project": project,
        "task_id": st.get("task_id"),
        "run_id": run_id,
        "contract_hash": st.get("contract_hash"),
        "simulated": bool(summary.get("simulated")),
        "potcar_policy": "excluded_raw_potcar_copyright_titel_fingerprints_only",
        "grounding_check": {
            "ok": grounding_ok,
            "verified_numbers_count": len(verified_nums),
            "ungrounded_zh": ungrounded_zh,
            "ungrounded_en": ungrounded_en,
        },
        "file_count": len(bundle_files),
        "files": bundle_files,
        "generated_at": time.time(),
    }
    (bdir / "bundle_manifest.json").write_text(json.dumps(manifest_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": grounding_ok,
        "bundle_dir": str(bdir.resolve()),
        "methods_zh": str(p_zh.resolve()),
        "methods_en": str(p_en.resolve()),
        "protocol_table": str((bdir / "protocol_table.md").resolve()),
        "file_count": len(bundle_files),
        "copied_inputs_count": len(copied_inputs),
        "grounding_check": manifest_out["grounding_check"],
        "simulated": bool(summary.get("simulated")),
    }
