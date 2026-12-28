"""Engine：AgentCore 四拍闭环引擎（Sense → Verify → Decide → Act）。

铁律：
- status / plan 纯本地只读（不碰网络、不改盘、不创建目录）；
- run 级 advance.lock 推进互斥：同一时刻只有一个进程推进该 run（approve 不受影响）；
- 常驻政策闸门持续有效；一次性事件闸门每次唯一 ID、消费即落 consumed，绝不自动重放；
- 每次提交分配不可变 attempt N（锁内重检状态与 attempt），独立目录 a<N>/，绝不在同一目录起两个 VASP；
- 弛豫收敛且 want_static=True 时自动派生静态子任务，组能量强制只用静态能量。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional

try:
    from .backends import SshBackend, make_job_name, remote_attempt_path
    from .cache import CacheIndex, cache_key
    from .contract import ProtocolContract
    from .inputs import (
        ALLOWED_RENDER_OVERRIDES,
        bader_post_vasp_lines,
        node_needs_ld_library,
        render_incar,
        render_job_script,
        render_kpoints,
    )
    from .layout import allocate_run, is_v2_run_dir, update_current_pointers
    from .ledger import RunLedger, _atomic_write_json, safe_component
    from .policy import (
        DEFAULT_BUDGETS,
        MAX_SUBMIT_UNCONFIRMED,
        STANDING_GATE_KINDS,
        apply_gate_choice,
        approve_gate_record,
        build_gate,
        classify_outcar_failure,
        decide_next,
        make_gate_id,
    )
    from .types import Finding
    from .verify import (
        audit_input_set,
        audit_neb_outputs,
        audit_outcar,
        extract_bader_summary,
        extract_dos_summary,
        parse_aimd_trace,
        parse_outcar,
    )
except ImportError:  # pragma: no cover
    from matcalc.agent_core.backends import SshBackend, make_job_name, remote_attempt_path
    from matcalc.agent_core.cache import CacheIndex, cache_key
    from matcalc.agent_core.contract import ProtocolContract
    from matcalc.agent_core.inputs import (
        ALLOWED_RENDER_OVERRIDES,
        bader_post_vasp_lines,
        node_needs_ld_library,
        render_incar,
        render_job_script,
        render_kpoints,
    )
    from matcalc.agent_core.layout import allocate_run, is_v2_run_dir, update_current_pointers
    from matcalc.agent_core.ledger import RunLedger, _atomic_write_json, safe_component
    from matcalc.agent_core.policy import (
        DEFAULT_BUDGETS,
        MAX_SUBMIT_UNCONFIRMED,
        STANDING_GATE_KINDS,
        apply_gate_choice,
        approve_gate_record,
        build_gate,
        classify_outcar_failure,
        decide_next,
        make_gate_id,
    )
    from matcalc.agent_core.types import Finding
    from matcalc.agent_core.verify import (
        audit_input_set,
        audit_neb_outputs,
        audit_outcar,
        extract_bader_summary,
        extract_dos_summary,
        parse_aimd_trace,
        parse_outcar,
    )


ALLOWED_SPEC_TOP_KEYS = {
    "project", "run_id", "node", "ppn", "mem_gb", "auto_submit", "use_vasp6",
    "contract", "budgets", "group_modes", "branches", "equations",
    "task_id", "task", "label", "pinned", "title", "mlip_preopt", "recipe_meta",
}


class SpecValidationError(ValueError):
    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__("RunSpec 契约校验未通过: " + "; ".join(e.get("code", "?") for e in errors))


class _Rollback(Exception):
    def __init__(self, payload: Any):
        super().__init__("rollback")
        self.payload = payload


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha256_file(p: Path) -> str:
    return _sha256_bytes(p.read_bytes())


def _canonical_poscar_and_meta(poscar_text: Optional[str] = None, poscar_path: Optional[str] = None) -> tuple[str, str, list[str], list[int]]:
    from pymatgen.io.vasp import Poscar

    if poscar_text:
        raw = poscar_text
    elif poscar_path:
        raw = Path(poscar_path).read_text(encoding="utf-8", errors="replace")
    else:
        raise ValueError("分支必须提供 poscar_text 或 poscar_path")
    first = raw.splitlines()[0] if raw.splitlines() else ""
    if "占位" in first or "placeholder" in first.lower():
        raise ValueError("POSCAR 首行含占位标记，拒绝作为真实计算结构")
    pos = Poscar.from_str(raw)
    st = pos.structure
    sd = pos.selective_dynamics
    if sd is not None and len(sd) == len(st):
        # 按 VASP5 元素分组并无损保留每原子的 Selective dynamics (T/F) 标志
        order: list[str] = []
        groups: dict[str, list[int]] = {}
        for idx, site in enumerate(st):
            el = site.specie.symbol
            if el not in groups:
                order.append(el)
                groups[el] = []
            groups[el].append(idx)
        out_lines = [st.composition.reduced_formula, "1.0"]
        for row in st.lattice.matrix:
            out_lines.append(" ".join(f"{float(x):.10f}" for x in row))
        out_lines.append(" ".join(order))
        out_lines.append(" ".join(str(len(groups[el])) for el in order))
        out_lines.append("Selective dynamics")
        out_lines.append("direct")
        for el in order:
            for idx in groups[el]:
                fc = st[idx].frac_coords
                fl = " ".join("T" if bool(v) else "F" for v in sd[idx])
                out_lines.append(" ".join(f"{float(x):.10f}" for x in fc) + f" {fl}")
        canon = "\n".join(out_lines) + "\n"
    else:
        try:
            from ..structures import _to_vasp5_poscar
        except ImportError:  # pragma: no cover
            from matcalc.structures import _to_vasp5_poscar
        canon = _to_vasp5_poscar(st)
    lines = canon.splitlines()
    species_order = lines[5].split()
    counts = [int(x) for x in lines[6].split()]
    return canon, _sha256_bytes(canon.encode("utf-8")), species_order, counts


def _normalize_mlip_preopt(raw: Any, label: str = "mlip_preopt") -> Optional[dict[str, Any]]:
    if not raw:
        return None
    try:
        from .mlip import SUPPORTED_MLIP_ENGINES
    except ImportError:  # pragma: no cover
        from matcalc.agent_core.mlip import SUPPORTED_MLIP_ENGINES
    if raw is True:
        cfg: dict[str, Any] = {}
    elif isinstance(raw, dict):
        cfg = dict(raw)
    else:
        raise ValueError(f"{label} 须为 bool 或配置对象，收到 {raw!r}")
    eng = str(cfg.get("engine") or "mattersim").strip().lower()
    if eng not in SUPPORTED_MLIP_ENGINES:
        raise ValueError(f"{label}.engine 不支持 {eng!r}，可选 {list(SUPPORTED_MLIP_ENGINES)}")
    fmax = float(cfg.get("fmax", 0.03))
    if not math.isfinite(fmax) or fmax <= 0:
        raise ValueError(f"{label}.fmax 须为正有限数")
    steps = int(cfg.get("steps", 300))
    if steps < 0 or steps > 5000:
        raise ValueError(f"{label}.steps 须在 0..5000")
    return {
        "engine": eng,
        "model": str(cfg["model"]) if cfg.get("model") else None,
        "device": str(cfg.get("device") or "auto"),
        "fmax": fmax,
        "steps": steps,
        "relax_cell": bool(cfg.get("relax_cell", False)),
        "optimizer": str(cfg.get("optimizer") or "FIRE").upper(),
        "python_exe": str(cfg["python_exe"]) if cfg.get("python_exe") else None,
    }


def _anions_of(species_order: list[str]) -> list[str]:
    # 氧化物/氟化物之外的非金属阴离子指标（硫化物 S、氮化物 N、卤化物 Cl/Se/Br/I 等）
    return [e for e in species_order if e in {"O", "F", "S", "N", "Cl", "Se", "Br", "I"}]


def _topological_sort_branches(
    ids_in_order: list[str],
    deps_by_id: dict[str, list[str]],
) -> tuple[list[str], Optional[list[str]]]:
    """对分支依赖图做拓扑排序与环检测；若有环返回 ([], cycle_path)。"""
    state: dict[str, int] = {bid: 0 for bid in ids_in_order}  # 0=未访, 1=栈上, 2=完成
    stack: list[str] = []
    topo: list[str] = []

    def _dfs(u: str) -> Optional[list[str]]:
        state[u] = 1
        stack.append(u)
        for dep in deps_by_id.get(u, []):
            if dep not in state:
                continue
            if state[dep] == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if state[dep] == 0:
                cyc = _dfs(dep)
                if cyc is not None:
                    return cyc
        stack.pop()
        state[u] = 2
        topo.append(u)
        return None

    for bid in ids_in_order:
        if state[bid] == 0:
            cyc = _dfs(bid)
            if cyc is not None:
                return [], cyc
    return topo, None


def _eval_branch_deps(st: dict[str, Any], b: dict[str, Any]) -> tuple[str, Optional[str]]:
    """运行期评估上游依赖状态：返回 ('ok', None) | ('waiting', dep_id) | ('failed', dep_id)。"""
    deps = list(b.get("depends_on") or [])
    if not deps:
        return "ok", None
    branches = st.get("branches") or {}
    neb_ep_refs = {b.get("neb_init_branch"), b.get("neb_final_branch")} - {None}
    for dep_id in deps:
        db = branches.get(dep_id)
        if not db:
            return "failed", dep_id
        dst = db.get("status")
        if dst == "failed_terminal":
            return "failed", dep_id
        if dst not in ("verified", "reused"):
            return "waiting", dep_id
        # 若 NEB 关联的端点参考分支派生了统一静态子分支，须等待该静态子分支也完成以便读取端点静态能量
        if dep_id in neb_ep_refs and db.get("static_child_id"):
            scid = db["static_child_id"]
            sb = branches.get(scid)
            if not sb or sb.get("status") == "failed_terminal":
                return "failed", scid
            if sb.get("status") not in ("verified", "reused"):
                return "waiting", scid
    return "ok", None


def validate_spec_dict(spec: dict[str, Any]) -> dict[str, Any]:
    """纯离线规格校验（不读 clusters.json、不写文件、不发网络）。"""
    if not isinstance(spec, dict):
        raise ValueError("spec 须为 JSON object")
    unknown_top = sorted(set(spec) - ALLOWED_SPEC_TOP_KEYS)
    if unknown_top:
        raise ValueError(f"spec 含未知顶层字段（拒绝拼写错误被静默忽略）: {', '.join(unknown_top)}")
    project = safe_component(str(spec.get("project") or "").strip(), "project")
    contract = ProtocolContract.from_dict(spec.get("contract") or {})
    contract_hash = contract.physics_fingerprint()
    raw_branches = spec.get("branches") or []
    if not isinstance(raw_branches, list) or not raw_branches:
        raise ValueError("spec.branches 须为非空列表")

    top_mlip = _normalize_mlip_preopt(spec.get("mlip_preopt"), "spec.mlip_preopt")
    seen_ids: set[str] = set()
    ids_in_order: list[str] = []
    pre_by_id: dict[str, dict[str, Any]] = {}
    deps_by_id: dict[str, list[str]] = {}
    parsed_branches: list[dict[str, Any]] = []
    structures: dict[str, str] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # 第一遍：解析全部基本元数据与依赖边（支持下游分支仅写 poscar_from 而不重复贴 POSCAR）
    for rb in raw_branches:
        if not isinstance(rb, dict):
            raise ValueError("spec.branches 每项须为对象")
        bid = safe_component(str(rb.get("id") or "").strip(), "branch_id")
        if bid in seen_ids:
            raise ValueError(f"重复的 branch id: {bid}")
        seen_ids.add(bid)
        ids_in_order.append(bid)

        stage = str(rb.get("stage", "relax"))
        if stage not in ("relax", "static", "dos", "aimd", "bader", "neb"):
            raise ValueError(f"分支 {bid} stage 须为 relax / static / dos / aimd / bader / neb，收到 {stage!r}")
        want_static = bool(rb.get("want_static", stage == "relax"))
        want_dos = bool(rb.get("want_dos", False))
        want_bader = bool(rb.get("want_bader", False))
        neb_images = int(rb.get("neb_images", 5)) if stage == "neb" else None
        if stage == "neb" and (neb_images is None or neb_images < 1 or neb_images > 32):
            raise ValueError(f"分支 {bid} neb_images 须在 1..32")
        neb_method = str(rb.get("neb_method", "linear")).lower() if stage == "neb" else None
        if neb_method is not None and neb_method not in ("linear", "idpp"):
            raise ValueError(f"分支 {bid} neb_method 须为 linear 或 idpp")
        neb_ci = bool(rb.get("neb_ci", True)) if stage == "neb" else None
        neb_spring = float(rb.get("neb_spring", -5.0)) if stage == "neb" else None
        neb_ediffg = float(rb.get("neb_ediffg", -0.05)) if stage == "neb" else None
        neb_potim = float(rb.get("neb_potim", 0.2)) if stage == "neb" else None
        neb_nsw = int(rb.get("neb_nsw", 200)) if stage == "neb" else None
        neb_init_energy = float(rb["neb_init_energy_eV"]) if rb.get("neb_init_energy_eV") is not None else None
        neb_final_energy = float(rb["neb_final_energy_eV"]) if rb.get("neb_final_energy_eV") is not None else None
        neb_init_branch = str(rb["neb_init_branch"]).strip() if rb.get("neb_init_branch") else None
        neb_final_branch = str(rb["neb_final_branch"]).strip() if rb.get("neb_final_branch") else None
        neb_final_from = str(rb["neb_final_from"]).strip() if rb.get("neb_final_from") else None
        if neb_final_from and stage != "neb":
            raise ValueError(f"分支 {bid} 非 neb 阶段不能设置 neb_final_from")

        poscar_from = str(rb["poscar_from"]).strip() if rb.get("poscar_from") else None
        inherit_velocities = bool(rb.get("inherit_velocities", False))
        raw_deps = rb.get("depends_on") or []
        if not isinstance(raw_deps, list):
            raise ValueError(f"分支 {bid} depends_on 须为字符串列表")
        merged_deps: list[str] = []
        for d_raw in [*raw_deps, poscar_from, neb_final_from, neb_init_branch, neb_final_branch]:
            if d_raw:
                ds = str(d_raw).strip()
                if ds and ds not in merged_deps:
                    merged_deps.append(ds)
        deps_by_id[bid] = merged_deps

        dos_kpts = rb.get("dos_kpoints_grid")
        if dos_kpts is not None:
            if not isinstance(dos_kpts, list) or len(dos_kpts) != 3 or any(int(x) <= 0 for x in dos_kpts):
                raise ValueError(f"分支 {bid} dos_kpoints_grid 须为 3 个正整数")
            dos_kpts = [int(x) for x in dos_kpts]
        nedos = int(rb.get("nedos", 2000))
        if nedos < 100 or nedos > 100000:
            raise ValueError(f"分支 {bid} nedos 须在 100..100000，收到 {nedos}")
        aimd_steps = int(rb["aimd_steps"]) if rb.get("aimd_steps") is not None else (1000 if stage == "aimd" else None)
        if stage == "aimd" and (aimd_steps is None or aimd_steps < 1):
            raise ValueError(f"分支 {bid} aimd_steps 须为正整数")
        aimd_temp = float(rb.get("aimd_temp", 300.0)) if stage == "aimd" else None
        if aimd_temp is not None and (not math.isfinite(aimd_temp) or aimd_temp <= 0):
            raise ValueError(f"分支 {bid} aimd_temp 须为正数")
        aimd_temp_end = (float(rb["aimd_temp_end"]) if rb.get("aimd_temp_end") is not None else aimd_temp) if stage == "aimd" else None
        if aimd_temp_end is not None and (not math.isfinite(aimd_temp_end) or aimd_temp_end <= 0):
            raise ValueError(f"分支 {bid} aimd_temp_end 须为正数")
        aimd_potim = float(rb.get("aimd_potim", 1.0)) if stage == "aimd" else None
        if aimd_potim is not None and (not math.isfinite(aimd_potim) or aimd_potim <= 0 or aimd_potim > 10.0):
            raise ValueError(f"分支 {bid} aimd_potim 须在 (0, 10] fs")
        aimd_ensemble = str(rb.get("aimd_ensemble", "nvt")).lower() if stage == "aimd" else None
        if aimd_ensemble is not None and aimd_ensemble not in ("nvt", "npt"):
            raise ValueError(f"分支 {bid} aimd_ensemble 须为 nvt 或 npt，收到 {aimd_ensemble!r}")
        aimd_temp_tol_pct = float(rb.get("aimd_temp_tol_pct", 15.0)) if stage == "aimd" else None
        aimd_diff_sp = (str(rb["aimd_diffusion_species"]).strip() if rb.get("aimd_diffusion_species") else None) if stage == "aimd" else None
        aimd_dim = int(rb.get("aimd_dim", 3)) if stage == "aimd" else None
        if aimd_dim is not None and aimd_dim not in (1, 2, 3):
            raise ValueError(f"分支 {bid} aimd_dim 须为 1 / 2 / 3，收到 {aimd_dim!r}")
        aimd_fit_win: Optional[list[float]] = None
        if stage == "aimd":
            raw_fw = rb.get("aimd_fit_window")
            if raw_fw is not None:
                if not isinstance(raw_fw, list) or len(raw_fw) != 2 or not (0.0 <= float(raw_fw[0]) < float(raw_fw[1]) <= 1.0):
                    raise ValueError(f"分支 {bid} aimd_fit_window 须为 [start, end] 且满足 0 <= start < end <= 1")
                aimd_fit_win = [float(raw_fw[0]), float(raw_fw[1])]
            else:
                aimd_fit_win = [0.2, 0.8]
        aimd_carrier_q = (float(rb["aimd_carrier_charge"]) if rb.get("aimd_carrier_charge") is not None else None) if stage == "aimd" else None

        is_ref = bool(rb.get("is_reference", False))
        ref_mode = rb.get("reference_mode")
        ref_kpts = rb.get("ref_kpoints_grid")
        ref_ismear = rb.get("ref_ismear")
        ref_sigma = rb.get("ref_sigma")
        has_ref_override = any(x is not None for x in (ref_mode, ref_kpts, ref_ismear, ref_sigma))
        if has_ref_override and not is_ref:
            raise ValueError(f"分支 {bid} 非参考态（is_reference=False），禁止设置 reference_mode / ref_* 覆盖（保护体相物理可比性）")
        if ref_mode is not None and ref_mode not in ("molecule",):
            raise ValueError(f"分支 {bid} 未知 reference_mode={ref_mode!r}（当前仅支持 'molecule'）")
        if ref_kpts is not None:
            if not isinstance(ref_kpts, list) or len(ref_kpts) != 3 or any(int(x) <= 0 for x in ref_kpts):
                raise ValueError(f"分支 {bid} ref_kpoints_grid 须为 3 个正整数")
            ref_kpts = [int(x) for x in ref_kpts]
        if ref_ismear is not None:
            ref_ismear = int(ref_ismear)
        if ref_sigma is not None:
            ref_sigma = float(ref_sigma)
            if not math.isfinite(ref_sigma) or ref_sigma <= 0:
                raise ValueError(f"分支 {bid} ref_sigma 须为正有限数")

        raw_b_mlip = rb.get("mlip_preopt")
        if raw_b_mlip is False:
            b_mlip = None
        elif raw_b_mlip is not None:
            b_mlip = _normalize_mlip_preopt(raw_b_mlip, f"分支 {bid} mlip_preopt")
        elif top_mlip is not None and stage == "relax" and not is_ref:
            b_mlip = dict(top_mlip)
        else:
            b_mlip = None

        b_node = safe_component(str(rb["node"]).strip(), "node") if rb.get("node") else None
        b_ppn = max(1, int(rb["ppn"])) if rb.get("ppn") is not None else None
        b_v6 = bool(rb["use_vasp6"]) if "use_vasp6" in rb and rb["use_vasp6"] is not None else None

        pre_by_id[bid] = {
            "raw": rb,
            "meta": {
                "id": bid, "group": str(rb.get("group") or "default"),
                "node": b_node, "ppn": b_ppn, "use_vasp6": b_v6,
                "stage": stage, "want_static": want_static,
                "want_dos": want_dos, "dos_kpoints_grid": dos_kpts, "nedos": nedos,
                "want_bader": want_bader,
                "depends_on": merged_deps, "poscar_from": poscar_from,
                "neb_final_from": neb_final_from, "inherit_velocities": inherit_velocities,
                "neb_images": neb_images, "neb_method": neb_method, "neb_ci": neb_ci,
                "neb_spring": neb_spring, "neb_ediffg": neb_ediffg, "neb_potim": neb_potim, "neb_nsw": neb_nsw,
                "neb_init_energy_eV": neb_init_energy, "neb_final_energy_eV": neb_final_energy,
                "neb_init_branch": neb_init_branch, "neb_final_branch": neb_final_branch,
                "aimd_steps": aimd_steps, "aimd_temp": aimd_temp, "aimd_temp_end": aimd_temp_end,
                "aimd_potim": aimd_potim, "aimd_ensemble": aimd_ensemble, "aimd_temp_tol_pct": aimd_temp_tol_pct,
                "aimd_diffusion_species": aimd_diff_sp, "aimd_dim": aimd_dim,
                "aimd_fit_window": aimd_fit_win, "aimd_carrier_charge": aimd_carrier_q,
                "coeff": float(rb.get("coeff", 1.0)),
                "is_reference": is_ref,
                "reference_mode": ref_mode,
                "ref_kpoints_grid": ref_kpts,
                "ref_ismear": ref_ismear,
                "ref_sigma": ref_sigma,
                "mlip_preopt": b_mlip,
                "existing_outcar": str(rb["existing_outcar"]) if rb.get("existing_outcar") else None,
                "use_cache": bool(rb.get("use_cache", True)),
            },
        }

    # 校验依赖边存在性与 DAG 无环性
    for bid in ids_in_order:
        for dep_id in deps_by_id[bid]:
            if dep_id not in seen_ids:
                errors.append({
                    "code": "DAG_UNKNOWN_DEPENDENCY", "severity": "error",
                    "message": f"分支 {bid} 依赖了不存在的上游分支 '{dep_id}'",
                    "detail": {"branch_id": bid, "missing_dependency": dep_id}, "branch_id": bid,
                })
    topo_order, cycle = _topological_sort_branches(ids_in_order, deps_by_id)
    if cycle is not None:
        errors.append({
            "code": "DAG_CYCLE_DETECTED", "severity": "error",
            "message": f"分支依赖图存在循环依赖: {' -> '.join(cycle)}",
            "detail": {"cycle": cycle}, "branch_id": cycle[0],
        })
        topo_order = []

    # 第二遍：按拓扑序解析初始或继承原型结构（无环时下游 poscar_from 自动继承上游物种/原型用于编译期物理核验）
    resolved_pos_by_id: dict[str, tuple[str, str, list[str], list[int]]] = {}
    parsed_by_id: dict[str, dict[str, Any]] = {}
    for bid in topo_order:
        rb = pre_by_id[bid]["raw"]
        meta = dict(pre_by_id[bid]["meta"])
        stage = meta["stage"]
        p_from = meta["poscar_from"]
        if rb.get("poscar_text") or rb.get("poscar_path"):
            try:
                canon, pos_sha, species_order, counts = _canonical_poscar_and_meta(
                    poscar_text=rb.get("poscar_text"), poscar_path=rb.get("poscar_path"),
                )
            except Exception as e:  # noqa: BLE001
                errors.append({"code": "POSCAR_INVALID", "severity": "error", "message": f"{type(e).__name__}: {e}", "branch_id": bid})
                continue
        elif p_from and p_from in resolved_pos_by_id:
            canon, pos_sha, species_order, counts = resolved_pos_by_id[p_from]
        else:
            errors.append({
                "code": "POSCAR_INVALID", "severity": "error",
                "message": f"分支 {bid} 未提供 poscar_text/poscar_path 且无法从 poscar_from={p_from!r} 解析原型结构",
                "branch_id": bid,
            })
            continue

        neb_final_sha = None
        if stage == "neb":
            nf_from = meta["neb_final_from"]
            if rb.get("neb_final_poscar") or rb.get("neb_final_path"):
                try:
                    fin_canon, fin_sha, _, _ = _canonical_poscar_and_meta(
                        poscar_text=rb.get("neb_final_poscar"), poscar_path=rb.get("neb_final_path"),
                    )
                except Exception as e:  # noqa: BLE001
                    errors.append({"code": "NEB_FINAL_POSCAR_INVALID", "severity": "error", "message": f"{type(e).__name__}: {e}", "branch_id": bid})
                    continue
            elif nf_from and nf_from in resolved_pos_by_id:
                fin_canon, fin_sha, _, _ = resolved_pos_by_id[nf_from]
            else:
                errors.append({
                    "code": "NEB_FINAL_POSCAR_INVALID", "severity": "error",
                    "message": f"NEB 分支 {bid} 未提供 neb_final_poscar/neb_final_path 且无法从 neb_final_from={nf_from!r} 解析终点",
                    "branch_id": bid,
                })
                continue
            try:
                from ..neb import _endpoint_check
            except ImportError:  # pragma: no cover
                from matcalc.neb import _endpoint_check
            ep_errs, ep_warns, _, _, _ = _endpoint_check(canon, fin_canon)
            for e_msg in ep_errs:
                errors.append({"code": "NEB_ENDPOINT_MISMATCH", "severity": "error", "message": e_msg, "branch_id": bid})
            for w_msg in ep_warns:
                warnings.append({"code": "NEB_ENDPOINT_WARN", "severity": "warn", "message": w_msg, "branch_id": bid})
            ppn_spec = int(meta["ppn"]) if meta.get("ppn") is not None else max(1, int(spec.get("ppn", 16)))
            neb_images = meta["neb_images"]
            if neb_images and (ppn_spec % neb_images != 0):
                errors.append({
                    "code": "NEB_PPN_NOT_DIVISIBLE", "severity": "error",
                    "message": f"NEB 要求 MPI 总核数 ppn={ppn_spec} 必须能被 neb_images={neb_images} 整除",
                    "detail": {"ppn": ppn_spec, "neb_images": neb_images}, "branch_id": bid,
                })
            structures[fin_sha] = fin_canon
            neb_final_sha = fin_sha

        if stage == "aimd" and meta.get("aimd_diffusion_species"):
            dsp = meta["aimd_diffusion_species"]
            if dsp not in species_order:
                errors.append({
                    "code": "AIMD_DIFFUSION_SPECIES_MISSING", "severity": "error",
                    "message": f"AIMD 分支 {bid} 目标扩散物种 {dsp!r} 不在结构元素 {species_order} 中",
                    "detail": {"species": dsp, "species_order": species_order}, "branch_id": bid,
                })

        resolved_pos_by_id[bid] = (canon, pos_sha, species_order, counts)
        structures[pos_sha] = canon
        meta.update({
            "neb_final_poscar_sha256": neb_final_sha,
            "poscar_sha256": pos_sha,
            "input_poscar_sha256": pos_sha,
            "species_order": species_order,
            "counts": counts,
        })
        parsed_by_id[bid] = meta

    for bid in ids_in_order:
        if bid in parsed_by_id:
            parsed_branches.append(parsed_by_id[bid])

    # 跨分支物种并集：允许单分支为 O2/N2/未掺杂母体，同时仍捕获整个 run 里完全不存在的孤儿 U 元素
    all_species: set[str] = set()
    for nb in parsed_branches:
        all_species.update(nb["species_order"])

    norm_branches: list[dict[str, Any]] = []
    for nb in parsed_branches:
        b_contract = contract.for_branch(nb)
        u_scope = None if nb.get("reference_mode") == "molecule" else all_species
        findings = b_contract.validate(
            species_order=nb["species_order"],
            anions=_anions_of(nb["species_order"]),
            allowed_u_elements=u_scope,
        )
        for f in findings:
            if f.severity == "error":
                errors.append({**f.to_dict(), "branch_id": nb["id"]})
            elif f.severity == "warn":
                warnings.append({**f.to_dict(), "branch_id": nb["id"]})
        if nb["stage"] == "aimd" and "H" in nb["species_order"] and (nb.get("aimd_potim") or 1.0) > 0.5:
            warnings.append({
                "severity": "warn", "code": "AIMD_H_POTIM_TOO_LARGE",
                "message": f"含 H 体系 AIMD 建议 POTIM<=0.5 fs，当前为 {nb.get('aimd_potim')} fs",
                "detail": {"potim": nb.get("aimd_potim")}, "branch_id": nb["id"],
            })
        norm_branches.append(nb)

    if all_species:
        # 兜底检查主契约自身是否含全 run 都不存在的孤儿 U/LDAUL 元素
        existing_u_err = {(e.get("code"), (e.get("detail") or {}).get("element")) for e in errors}
        for el in (contract.u_map or {}):
            if el not in all_species and ("U_ELEMENT_NOT_IN_STRUCTURE", el) not in existing_u_err:
                errors.append({
                    "severity": "error", "code": "U_ELEMENT_NOT_IN_STRUCTURE",
                    "message": f"u_map 中的元素 {el} 不在当前 run 任何分支结构物种 {sorted(all_species)} 中",
                    "detail": {"element": el},
                })
        for el in (contract.ldau_l or {}):
            if el not in all_species and ("LDAUL_ELEMENT_NOT_IN_STRUCTURE", el) not in existing_u_err:
                errors.append({
                    "severity": "error", "code": "LDAUL_ELEMENT_NOT_IN_STRUCTURE",
                    "message": f"ldau_l 中的元素 {el} 不在当前 run 任何分支结构物种 {sorted(all_species)} 中",
                    "detail": {"element": el},
                })

    # 可选顶层方程表 equations：允许多个形成能/对比方程共享同一母体与参考态分支
    norm_equations: dict[str, dict[str, float]] = {}
    raw_eqs = spec.get("equations")
    if raw_eqs is not None:
        if not isinstance(raw_eqs, dict) or not raw_eqs:
            raise ValueError("spec.equations 须为非空对象 {方程名: {分支id: 系数}}")
        for eq_name_raw, terms in raw_eqs.items():
            eq_name = safe_component(str(eq_name_raw).strip(), "equation")
            if not isinstance(terms, dict) or not terms:
                raise ValueError(f"方程 {eq_name} 须为非空 {{branch_id: coeff}} 映射")
            clean_terms: dict[str, float] = {}
            for t_bid, t_coeff in terms.items():
                tb = str(t_bid).strip()
                if tb not in seen_ids:
                    raise ValueError(f"方程 {eq_name} 引用了不存在的分支 '{tb}'（可用分支: {sorted(seen_ids)}）")
                cf = float(t_coeff)
                if not math.isfinite(cf) or cf == 0.0:
                    raise ValueError(f"方程 {eq_name} 中分支 '{tb}' 的系数须为非零有限实数，收到 {t_coeff!r}")
                clean_terms[tb] = cf
            norm_equations[eq_name] = clean_terms

    node = str(spec.get("node") or "master")
    ppn = max(1, int(spec.get("ppn", 16)))
    mem_gb = int(spec.get("mem_gb") or max(16, math.ceil(ppn * 1.0)))
    budgets = {**DEFAULT_BUDGETS, **dict(spec.get("budgets") or {})}
    raw_tid = spec.get("task_id") or spec.get("task")
    task_id = safe_component(str(raw_tid), "task_id") if raw_tid else None
    return {
        "project": project, "node": node, "ppn": ppn, "mem_gb": mem_gb,
        "auto_submit": bool(spec.get("auto_submit", False)),
        "use_vasp6": (bool(spec["use_vasp6"]) if "use_vasp6" in spec and spec["use_vasp6"] is not None else None),
        "budgets": budgets, "group_modes": dict(spec.get("group_modes") or {}),
        "equations": norm_equations,
        "contract": contract, "contract_hash": contract_hash,
        "norm_branches": norm_branches, "structures": structures,
        "errors": errors, "warnings": warnings,
        "task_id": task_id, "label": str(spec.get("label") or "")[:80],
        "pinned": bool(spec.get("pinned", False)), "title": spec.get("title"),
    }


def _branch_sig(b: dict[str, Any]) -> tuple:
    """用于判断一次动作是否带来真实状态推进的签名（计数抖动不算推进）。"""
    return (
        b.get("status"), int(b.get("attempt", 0)), b.get("job_id"),
        b.get("gate_id"), b.get("static_child_id"), b.get("dos_child_id"),
        int(b.get("scf_retries", 0)), int(b.get("ionic_resumes", 0)),
        int(b.get("aimd_resumes", 0)), int(b.get("aimd_completed_steps", 0)),
    )


def _is_uncertain_submit(msg: str) -> bool:
    return any(k in msg for k in ("SUBMIT_TIMEOUT_124", "SUBMIT_TRANSPORT_UNCERTAIN", "Connection timed out", "Connection reset"))


class Engine:
    def __init__(self, backend: Any = None, mlip_runner: Any = None):
        self.backend = backend if backend is not None else SshBackend()
        self.mlip_runner = mlip_runner

    @staticmethod
    def _branch_node(st: dict[str, Any], b: dict[str, Any]) -> str:
        return str(b.get("node") or st.get("node") or "master")

    @staticmethod
    def _branch_ppn(st: dict[str, Any], b: dict[str, Any]) -> int:
        return max(1, int(b["ppn"])) if b.get("ppn") is not None else max(1, int(st.get("ppn", 16)))

    @staticmethod
    def _branch_use_vasp6(st: dict[str, Any], b: dict[str, Any], node_cfg: dict[str, Any]) -> bool:
        if b.get("use_vasp6") is not None:
            return bool(b["use_vasp6"])
        if st.get("use_vasp6_explicit"):
            return bool(st.get("use_vasp6", False))
        return bool(node_cfg.get("default_use_vasp6", st.get("use_vasp6", False)))

    def _node_cfg_safe(self, node_name: str) -> dict[str, Any]:
        try:
            return dict(self.backend.node_cfg(node_name))
        except Exception:  # noqa: BLE001
            return {"scheduler": "slurm", "max_ppn": 64}

    @staticmethod
    def _node_policy_of(cfg: dict[str, Any]) -> dict[str, Any]:
        return {
            "scheduler": str(cfg.get("scheduler", "slurm")),
            "max_ppn": int(cfg.get("max_ppn", 64)),
            "vasp_quarantined": (
                bool(cfg["vasp_quarantined"])
                if "vasp_quarantined" in cfg and cfg["vasp_quarantined"] is not None
                else None
            ),
        }

    def _effective_active_for_node(self, st: dict[str, Any], node_name: str) -> int:
        """折算全局与单节点并发额度（支持 budgets.max_parallel_per_node = int 或 {node: int}）。"""
        global_active = 0
        node_active = 0
        for x in (st.get("branches") or {}).values():
            if x.get("status") in ("submitted", "running"):
                global_active += 1
                if self._branch_node(st, x) == node_name:
                    node_active += 1
        budgets = st.get("budgets") or {}
        global_max = int(budgets.get("max_parallel_jobs", 16))
        per_node = budgets.get("max_parallel_per_node")
        node_max = global_max
        if isinstance(per_node, dict) and node_name in per_node:
            node_max = int(per_node[node_name])
        elif isinstance(per_node, int):
            node_max = int(per_node)
        if node_active >= node_max:
            return max(global_active, global_max)
        return global_active

    # ─────────────────── 初始化与只读查询 ───────────────────

    def init_run(self, spec: dict[str, Any]) -> dict[str, Any]:
        v = validate_spec_dict(spec)
        if v["errors"]:
            raise SpecValidationError(v["errors"])
        project, node, ppn, mem_gb = v["project"], v["node"], v["ppn"], v["mem_gb"]
        budgets, contract, contract_hash = v["budgets"], v["contract"], v["contract_hash"]
        norm_branches, structures, init_warnings = v["norm_branches"], v["structures"], v["warnings"]

        distinct_nodes = sorted({nb.get("node") or node for nb in norm_branches} | {node})
        node_cfgs_map = {n: self._node_cfg_safe(n) for n in distinct_nodes}
        node_cfg = node_cfgs_map[node]
        node_policies = {n: self._node_policy_of(cfg) for n, cfg in node_cfgs_map.items()}
        use_vasp6_explicit = v["use_vasp6"] is not None
        use_vasp6 = bool(v["use_vasp6"]) if use_vasp6_explicit else bool(node_cfg.get("default_use_vasp6", False))

        # spec_hash 纳入完整 contract.to_dict()（即使只改求解器 NELM 或 use_vasp6 也不能静默复用旧 run_id）
        canon_spec_for_hash = {
            "project": project, "node": node, "ppn": ppn, "mem_gb": mem_gb,
            "auto_submit": v["auto_submit"], "use_vasp6": use_vasp6,
            "budgets": budgets, "contract": contract.to_dict(),
            "group_modes": v["group_modes"], "equations": v["equations"],
            "branches": norm_branches,
        }
        spec_hash = _sha256_bytes(json.dumps(canon_spec_for_hash, ensure_ascii=True, sort_keys=True).encode("utf-8"))

        # 任务家 task_id：显式指定优先；未指定时按唯一非 default group 名或 project 聚族
        groups_present = sorted({nb["group"] for nb in norm_branches})
        default_task = groups_present[0] if (len(groups_present) == 1 and groups_present[0] != "default") else project
        task_id = v["task_id"] or default_task
        explicit_rid = spec.get("run_id")
        node_policy = node_policies[node]

        b_map: dict[str, Any] = {}
        b_order: list[str] = []
        for nb in norm_branches:
            b_map[nb["id"]] = {
                **nb, "overrides": {}, "attempt": 0, "status": "planned",
                "static_child_id": None, "static_child_spawned": False,
                "dos_child_id": None, "dos_child_spawned": False, "dos_root_id": nb["id"],
                "bader_child_id": None, "bader_child_spawned": False, "bader_root_id": nb["id"],
                "parent_id": None,
                "energy_for_group": not ((nb["stage"] == "relax" and nb["want_static"]) or nb["stage"] in ("dos", "aimd", "bader", "neb")),
                "scf_retries": 0, "ionic_resumes": 0, "aimd_resumes": 0,
                "extra_scf_budget": 0, "extra_ionic_budget": 0, "extra_aimd_budget": 0,
                "aimd_completed_steps": 0, "aimd_xdatcar_segments": [],
                "last_neb_contcars": {}, "neb_image_poscars": {},
                "gate_seq": 0, "collect_attempts": 0, "recollect_seq": 0,
            }
            b_order.append(nb["id"])

        if explicit_rid:
            pre_rid = safe_component(str(explicit_rid), "run_id")
            pre_led = RunLedger(project, pre_rid, task_id=task_id)
            if pre_led.exists():
                # 幂等命中已有 run 时先验契约与 spec_hash，失败绝不动 CURRENT 指针
                existing = pre_led.load()
                if existing.get("contract_hash") != contract_hash:
                    raise ValueError(f"run_id '{pre_rid}' 已存在且物理契约哈希不同，拒绝混算；请省略 run_id 自动分配新批次")
                if existing.get("spec_hash") != spec_hash:
                    raise ValueError(f"run_id '{pre_rid}' 已存在但任务定义 spec_hash 不同，拒绝覆盖；如需重测请省略 run_id 或换 run_id")
                allocate_run(project, task_id, run_id=pre_rid, label=v["label"], title=v["title"])
                return existing
            run_id, _, task_id = allocate_run(project, task_id, run_id=pre_rid, label=v["label"], title=v["title"])
        else:
            run_id, _, task_id = allocate_run(project, task_id, run_id=None, label=v["label"], title=v["title"])
        led = RunLedger(project, run_id, task_id=task_id)

        initial = {
            "schema_version": 1, "dir_layout_version": 2, "project": project, "run_id": run_id,
            "task_id": task_id, "run_label": v["label"], "pinned": v["pinned"],
            "node": node, "ppn": ppn, "mem_gb": mem_gb,
            "auto_submit": v["auto_submit"], "use_vasp6": use_vasp6,
            "use_vasp6_explicit": use_vasp6_explicit,
            "budgets": budgets, "group_modes": v["group_modes"], "equations": v["equations"],
            "contract": contract.to_dict(), "contract_hash": contract_hash,
            "spec_hash": spec_hash, "node_policy": node_policy, "node_policies": node_policies,
            "status": "running", "branches": b_map, "branch_order": b_order,
            "structures": structures, "gates": {}, "receipts": [],
            "init_warnings": init_warnings,
            "simulated": bool(getattr(self.backend, "is_simulated", False)),
        }
        created = led.create(initial)
        for n_sync in distinct_nodes:
            self._sync_remote_task_pointer(n_sync, project, task_id, run_id, None)
        return created

    def _sync_remote_task_pointer(self, node_name: str, project: str, task_id: Optional[str],
                                  current_run: Optional[str], latest_verified_run: Optional[str]) -> None:
        """远端 latest/latest_verified 软链与 CURRENT.json（best-effort，仅后端支持时触发）。"""
        if not task_id or not hasattr(self.backend, "maintain_remote_task_links"):
            return
        try:
            from .layout import read_current_pointers
            cur = read_current_pointers(project, task_id)
            cr = cur.get("current_run") or current_run
            lv = latest_verified_run or cur.get("latest_verified_run")
            self.backend.maintain_remote_task_links(node_name, project, task_id, cr, lv)
        except Exception:  # noqa: BLE001
            pass

    def status(self, project: str, run_id: str, task_id: Optional[str] = None) -> dict[str, Any]:
        led = RunLedger(project, run_id, task_id=task_id)
        if not led.exists():
            return {"ok": False, "error": f"未找到运行账本 {project}/{run_id}"}
        st = led.load()
        counts: dict[str, int] = {}
        b_rows = []
        for bid in st["branch_order"]:
            b = st["branches"].get(bid)
            if not b:
                continue
            s = b.get("status", "?")
            counts[s] = counts.get(s, 0) + 1
            ev = b.get("verified_evidence") or b.get("last_evidence") or {}
            b_rows.append({
                "id": bid, "status": s, "stage": b.get("stage"), "group": b.get("group"),
                "node": self._branch_node(st, b),
                "job_id": b.get("job_id"), "attempt": b.get("attempt"),
                "audit_class": b.get("audit_class"), "gate_id": b.get("gate_id"),
                "energy_eV": ev.get("energy_ev"),
            })
        open_gates = [
            {"gate_id": b["gate_id"], "kind": b.get("gate_kind"), "branch_id": bid}
            for bid in st["branch_order"] for b in [st["branches"][bid]]
            if b.get("status") == "waiting_human" and b.get("gate_id")
        ]
        terminal = all(b.get("status") in ("verified", "reused", "failed_terminal") for b in st["branches"].values())
        nodes_used = sorted({self._branch_node(st, b) for b in st["branches"].values()} | {st["node"]})
        return {
            "ok": True, "project": project, "task_id": st.get("task_id"), "run_id": run_id, "status": st.get("status"),
            "node": st.get("node"), "nodes": nodes_used,
            "simulated": st.get("simulated"), "contract_hash": st.get("contract_hash"),
            "revision": st.get("revision"), "branch_counts": counts, "branches": b_rows,
            "open_gates": open_gates, "is_terminal": terminal,
        }

    def plan(self, project: str, run_id: str, task_id: Optional[str] = None) -> dict[str, Any]:
        led = RunLedger(project, run_id, task_id=task_id)
        if not led.exists():
            return {"ok": False, "error": f"未找到运行账本 {project}/{run_id}"}
        st = led.load()
        contract = ProtocolContract.from_dict(st["contract"])
        ch = contract.physics_fingerprint()
        default_policy = st.get("node_policy") or {"scheduler": "slurm", "max_ppn": 64}
        node_policies = st.get("node_policies") or {}
        actions = []
        for bid in st["branch_order"]:
            b = st["branches"][bid]
            b_node = self._branch_node(st, b)
            b_policy = node_policies.get(b_node) or (default_policy if b_node == st.get("node") else {"scheduler": "slurm", "max_ppn": 64})
            eff_active = self._effective_active_for_node(st, b_node)
            dep_st, dep_tgt = _eval_branch_deps(st, b)
            dec = decide_next(b, contract, st["budgets"], st["gates"], st["auto_submit"],
                              ch, b_node, b_policy, eff_active,
                              dep_status=dep_st, dep_target=dep_tgt)
            actions.append({"branch_id": bid, "node": b_node, "action": dec["action"], "status": b.get("status"),
                            "detail": {k: v for k, v in dec.items() if k not in ("branch_id", "action", "gate", "overrides")}})
        return {"ok": True, "project": project, "run_id": run_id, "contract_hash": ch, "branch_actions": actions}

    # ─────────────────── 四拍执行 ───────────────────

    def tick(self, project: str, run_id: str, max_transitions: int = 300,
             task_id: Optional[str] = None) -> dict[str, Any]:
        led = RunLedger(project, run_id, task_id=task_id)
        try:
            with led.advance_lock(timeout=0.0):
                return self._tick_locked(led, max_transitions=max_transitions)
        except TimeoutError:
            return {
                "ok": False, "busy": True, "progressed": False, "transitions": 0,
                "error": "另一进程正在推进该运行（advance.lock 占用），本次 tick 未执行",
            }

    def _tick_locked(self, led: RunLedger, max_transitions: int = 300) -> dict[str, Any]:
        st0 = led.load()
        contract = ProtocolContract.from_dict(st0["contract"])
        ch = ProtocolContract.from_dict(st0["contract"]).physics_fingerprint()
        node_cfg_cache: dict[str, dict[str, Any]] = {}

        def _cfg_for(n_name: str) -> dict[str, Any]:
            if n_name not in node_cfg_cache:
                node_cfg_cache[n_name] = self._node_cfg_safe(n_name)
            return node_cfg_cache[n_name]

        transitions: list[dict[str, Any]] = []
        total_steps = 0
        any_progress = False

        while total_steps < max_transitions:
            changed_pass = False

            # A. 批量轮询（每节点一次 SSH；网络失败返回 active 不误判）
            poll_map: dict[str, dict[str, Any]] = {}
            node_items: dict[str, list[dict[str, Any]]] = {}
            st_poll = led.load()
            for bid in st_poll["branch_order"]:
                b = st_poll["branches"].get(bid)
                if not b or b.get("status") not in ("submitted", "running"):
                    continue
                b_node = b.get("node") or st_poll["node"]
                node_items.setdefault(b_node, []).append({
                    "branch_id": bid, "job_id": b.get("job_id"),
                    "remote_dir": b.get("remote_dir"), "submitted_ts": b.get("submitted_ts"),
                    "attempt": b.get("attempt"),
                })
            for n_name, items in node_items.items():
                try:
                    res = self.backend.poll_jobs(n_name, items)
                except Exception:  # noqa: BLE001
                    res = {it["branch_id"]: {"state": "POLL_EXCEPTION", "active": True, "done": False, "failed": False} for it in items}
                for bid, r in (res or {}).items():
                    poll_map[bid] = r

            if poll_map:
                with led.edit() as s:
                    for bid, r in poll_map.items():
                        b = s["branches"].get(bid)
                        if not b or b.get("status") not in ("submitted", "running"):
                            continue
                        old_st = b["status"]
                        if r.get("active"):
                            if b["status"] != "running":
                                b["status"] = "running"
                            b["last_poll_state"] = r.get("state")
                        elif r.get("done"):
                            b["status"] = "ready_collect"
                        elif r.get("failed"):
                            b["status"] = "audited"
                            b["audit_class"] = "scheduler_failed"
                            b["last_audit_class"] = "scheduler_failed"
                            b["last_error_codes"] = [f"SCHEDULER_{r.get('state', 'FAILED')}"]
                            b["last_scheduler_state"] = {"state": r.get("state"), "exit_code": r.get("exit_code")}
                        if b["status"] != old_st:
                            changed_pass = True

            # B. 其它分支动作（每个动作前后比对签名，签名不变立即停止该分支内层循环，防空转）
            st_view = led.load()
            for bid in list(st_view["branch_order"]):
                if total_steps >= max_transitions:
                    break
                branch_steps = 0
                while branch_steps < 6 and total_steps < max_transitions:
                    st_now = led.load()
                    b_now = st_now["branches"].get(bid)
                    if not b_now:
                        break
                    sig_before = _branch_sig(b_now)
                    b_node = self._branch_node(st_now, b_now)
                    b_node_cfg = _cfg_for(b_node)
                    b_node_policy = self._node_policy_of(b_node_cfg)
                    eff_active = self._effective_active_for_node(st_now, b_node)
                    dep_st, dep_tgt = _eval_branch_deps(st_now, b_now)
                    dec = decide_next(b_now, contract, st_now["budgets"], st_now["gates"], st_now["auto_submit"],
                                      ch, b_node, b_node_policy, eff_active,
                                      dep_status=dep_st, dep_target=dep_tgt)
                    action = dec["action"]
                    if action in ("NOOP", "WAIT_GATE", "WAIT_CAPACITY", "WAIT_BACKOFF", "WAIT_DEPENDENCY", "POLL"):
                        break
                    try:
                        ok = self._exec_action(led, bid, dec, contract, ch, b_node_cfg)
                    except Exception as e:  # noqa: BLE001 —— 单分支异常隔离为闸门而不是炸掉整轮 tick
                        with led.edit() as s:
                            bb = s["branches"].get(bid)
                            if bb and bb.get("status") not in ("verified", "reused", "failed_terminal"):
                                bb["status"] = "audited"
                                bb["audit_class"] = "other_error"
                                bb["last_audit_class"] = "other_error"
                                bb["last_error_codes"] = [f"ACTION_EXCEPTION:{action}:{type(e).__name__}"]
                        ok = True
                    st_after_b = led.load()["branches"].get(bid, {})
                    sig_after = _branch_sig(st_after_b)
                    if action == "SUBMIT" and st_after_b.get("status") == "submitting":
                        # 未确认提交本轮只试一次，交给下一轮 run_loop（按 poll_interval 间隔）认领
                        transitions.append({"branch_id": bid, "action": action, "applied": True, "note": "submitting_retry_later"})
                        any_progress = True
                        break
                    if sig_after != sig_before and ok:
                        total_steps += 1
                        branch_steps += 1
                        any_progress = True
                        changed_pass = True
                        transitions.append({"branch_id": bid, "action": action, "applied": True})
                    else:
                        break

            if not changed_pass:
                break

        st_end = led.load()
        all_terminal = all(b.get("status") in ("verified", "reused", "failed_terminal") for b in st_end["branches"].values())
        st_end_status = "done" if all_terminal else "running"
        if st_end.get("status") != st_end_status:
            with led.edit() as s:
                s["status"] = st_end_status
        return {
            "ok": True, "project": led.project, "run_id": led.run_id,
            "progressed": any_progress,
            "transitions": len(transitions), "details": transitions[:50],
            "status": self.status(led.project, led.run_id),
        }

    def _exec_action(self, led: RunLedger, bid: str, dec: dict[str, Any],
                     contract: ProtocolContract, ch: str, node_cfg: dict[str, Any]) -> bool:
        try:
            return self._exec_action_inner(led, bid, dec, contract, ch, node_cfg)
        except _Rollback as rb:
            return bool(rb.payload)

    def _exec_action_inner(self, led: RunLedger, bid: str, dec: dict[str, Any],
                           contract: ProtocolContract, ch: str, node_cfg: dict[str, Any]) -> bool:
        action = dec["action"]
        if action == "ABORT_FAILED_DEP":
            with led.edit() as s:
                bb = s["branches"].get(bid)
                if not bb or bb.get("status") in ("verified", "reused", "failed_terminal"):
                    raise _Rollback(False)
                bb["status"] = "failed_terminal"
                bb["terminal_reason"] = f"上游依赖分支 {dec.get('failed_dep')} 失败终止"
            return True

        if action == "CONSUME_GATE":
            with led.edit() as s:
                b = s["branches"].get(bid)
                if not b or b.get("status") != "waiting_human":
                    raise _Rollback(False)
                gid = b.get("gate_id")
                g = s["gates"].get(gid)
                if not g or g.get("status") != "approved":
                    raise _Rollback(False)
                apply_gate_choice(b, g)
                if g.get("kind") not in STANDING_GATE_KINDS:
                    # 一次性事件闸门消费后落 consumed，绝不二次生效
                    g["status"] = "consumed"
                    g["consumed_ts"] = time.time()
            return True

        if action == "ASK_HUMAN":
            g = dec["gate"]
            kind = g["kind"]
            meta = dict(g.get("meta") or {})
            with led.edit() as s:
                b = s["branches"][bid]
                prev_status = b.get("status") if b.get("status") != "waiting_human" else b.get("resume_status")
                meta.setdefault("resume_status", prev_status or "inputs_ready")
                if kind in STANDING_GATE_KINDS:
                    gid = make_gate_id(kind, bid, ch)
                    prev = s["gates"].get(gid)
                    if prev and prev.get("status") == "approved":
                        # 常驻政策闸门已批准：直接按批准态恢复（恢复后 preflight 放行，不会再弹同闸门）
                        b["resume_status"] = prev.get("meta", {}).get("resume_status") or meta.get("resume_status")
                        apply_gate_choice(b, prev)
                        return True
                    rec = {**build_gate(kind, bid, ch, meta=meta), "status": "open"}
                    s["gates"][gid] = rec
                else:
                    # 一次性事件闸门：铸造全新未使用过的 gate_id，绝不复用任何旧批准！
                    seq = int(b.get("gate_seq", 0))
                    g2 = build_gate(kind, bid, ch, meta=meta, seq=seq)
                    while g2["gate_id"] in s["gates"]:
                        seq += 1
                        g2 = build_gate(kind, bid, ch, meta=meta, seq=seq)
                    b["gate_seq"] = seq + 1
                    s["gates"][g2["gate_id"]] = g2
                    gid = g2["gate_id"]
                b["resume_status"] = meta.get("resume_status")
                b["status"] = "waiting_human"
                b["gate_id"] = gid
                b["gate_kind"] = kind
            return True

        if action == "GENERATE_INPUT":
            return self._prepare_draft(led, bid, contract, node_cfg)

        if action == "SUBMIT":
            return self._submit_branch(led, bid, contract, ch, node_cfg, resume_attempt=bool(dec.get("resume_attempt")))

        if action == "COLLECT":
            return self._collect_and_audit(led, bid, contract, node_cfg)

        if action == "AUDIT_EXISTING":
            return self._audit_existing(led, bid, contract)

        if action == "RETRY_SCF":
            # SCF 重试：若弛豫已有 CONTCAR 则接着最后几何重试电子自洽，否则用原输入几何
            st = led.load()
            b = st["branches"][bid]
            use_pos_text = None
            cp = Path(b.get("last_contcar_path") or "")
            if b.get("stage") == "relax" and cp.is_file():
                canon_c, _, _, _ = _canonical_poscar_and_meta(poscar_text=cp.read_text(encoding="utf-8", errors="replace"))
                use_pos_text = canon_c
            with led.edit() as s:
                bb = s["branches"][bid]
                if bb.get("status") != "audited":
                    raise _Rollback(False)
                merged = dict(bb.get("overrides") or {})
                merged.update(dec.get("overrides") or {})
                bb["overrides"] = merged
                bb["scf_retries"] = int(bb.get("scf_retries", 0)) + 1
                if use_pos_text is not None:
                    canon, pos_sha, _, _ = _canonical_poscar_and_meta(poscar_text=use_pos_text)
                    s["structures"][pos_sha] = canon
                    bb["input_poscar_sha256"] = pos_sha
                else:
                    bb["input_poscar_sha256"] = bb["poscar_sha256"]
            self._prepare_draft(led, bid, contract, node_cfg, poscar_text=use_pos_text, keep_status="inputs_ready")
            return True

        if action == "RESUME_IONIC":
            st = led.load()
            b = st["branches"][bid]
            contcar_p = Path(b["last_contcar_path"])
            canon, pos_sha, _, _ = _canonical_poscar_and_meta(poscar_text=contcar_p.read_text(encoding="utf-8", errors="replace"))
            with led.edit() as s:
                bb = s["branches"][bid]
                if bb.get("status") != "audited":
                    raise _Rollback(False)
                s["structures"][pos_sha] = canon
                bb["input_poscar_sha256"] = pos_sha
                bb["ionic_resumes"] = int(bb.get("ionic_resumes", 0)) + 1
                bb["resumed_from_contcar"] = True
            self._prepare_draft(led, bid, contract, node_cfg, poscar_text=canon, keep_status="inputs_ready")
            return True

        if action == "RESUME_AIMD":
            st = led.load()
            b = st["branches"][bid]
            contcar_p = Path(b["last_contcar_path"])
            raw_contcar = contcar_p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            canon, canon_sha, sp_order, _ = _canonical_poscar_and_meta(poscar_text=raw_contcar)
            # 真实 VASP AIMD 的 CONTCAR 末尾包含原子速度与热浴预测-校正块：只要头行与物种序合法，原样保留实现无热冲击连续续算
            raw_nonempty = [ln.strip() for ln in raw_contcar.splitlines() if ln.strip()]
            keep_raw = (
                len(raw_nonempty) >= 7
                and raw_nonempty[5].split() == list(sp_order)
                and len(raw_contcar.splitlines()) > len(canon.splitlines())
            )
            resume_poscar = (raw_contcar.rstrip("\n") + "\n") if keep_raw else canon
            pos_sha = _sha256_bytes(resume_poscar.encode("utf-8")) if keep_raw else canon_sha
            last_aimd = (b.get("last_evidence") or {}).get("aimd") or {}
            seg_steps = int(last_aimd.get("steps_done") or 0)
            seg_xdat = last_aimd.get("xdatcar_path")
            with led.edit() as s:
                bb = s["branches"][bid]
                if bb.get("status") != "audited":
                    raise _Rollback(False)
                s["structures"][pos_sha] = resume_poscar
                bb["input_poscar_sha256"] = pos_sha
                bb["aimd_resumes"] = int(bb.get("aimd_resumes", 0)) + 1
                bb["aimd_completed_steps"] = int(bb.get("aimd_completed_steps", 0)) + seg_steps
                segs = list(bb.get("aimd_xdatcar_segments") or [])
                if seg_xdat and seg_xdat not in segs:
                    segs.append(seg_xdat)
                bb["aimd_xdatcar_segments"] = segs
                bb["resumed_from_contcar"] = True
            self._prepare_draft(led, bid, contract, node_cfg, poscar_text=resume_poscar, keep_status="inputs_ready")
            return True

        if action == "FAN_OUT_STATIC":
            return self._spawn_static_child(led, bid)

        if action == "FAN_OUT_DOS":
            return self._spawn_dos_child(led, bid)

        if action == "FAN_OUT_BADER":
            return self._spawn_bader_child(led, bid)

        if action == "RESUME_NEB":
            st = led.load()
            b = st["branches"][bid]
            cmap = dict(b.get("last_neb_contcars") or {})
            if not cmap:
                return False
            new_imgs: dict[str, str] = {}
            for tag, p_str in sorted(cmap.items()):
                cp = Path(p_str)
                if cp.is_file():
                    c_txt, _, _, _ = _canonical_poscar_and_meta(poscar_text=cp.read_text(encoding="utf-8", errors="replace"))
                    new_imgs[tag] = c_txt
            if not new_imgs:
                return False
            with led.edit() as s:
                bb = s["branches"][bid]
                if bb.get("status") != "audited":
                    raise _Rollback(False)
                bb["neb_image_poscars"] = new_imgs
                bb["ionic_resumes"] = int(bb.get("ionic_resumes", 0)) + 1
                bb["resumed_from_contcar"] = True
            self._prepare_draft(led, bid, contract, node_cfg, keep_status="inputs_ready")
            return True

        if action == "MARK_VERIFIED":
            with led.edit() as s:
                b = s["branches"][bid]
                if b.get("status") == "verified":
                    raise _Rollback(False)
                b["status"] = "verified"
                b["verified_at"] = time.time()
                if b.get("audit_class") == "ok":
                    ev = b.get("last_evidence")
                    if ev:
                        b["verified_evidence"] = ev
            st_after = led.load()
            self._store_cache_if_eligible(st_after, bid)
            return True

        return False

    def _check_cache_hit(self, project: str, b: dict[str, Any],
                         contract: ProtocolContract, ch: str) -> Optional[dict[str, Any]]:
        if not b.get("use_cache", True):
            return None
        if b.get("stage") in ("aimd", "neb"):
            return None
        if b.get("stage") == "relax" and b.get("want_static"):
            return None
        b_contract = contract.for_branch(b)
        b_ch = b_contract.physics_fingerprint() if b_contract is not contract else ch
        simulated = bool(getattr(self.backend, "is_simulated", False))
        ckey = cache_key(b_ch, b["stage"], bool(b.get("want_static")), b["poscar_sha256"], simulated=simulated)
        rec = CacheIndex(project).get(ckey)
        if not rec or rec.get("simulated", False) != simulated:
            return None
        p = Path(rec.get("outcar_path") or "")
        if not p.is_file():
            return None
        try:
            raw = p.read_bytes()
        except OSError:
            return None
        if _sha256_bytes(raw) != rec.get("outcar_sha256"):
            return None
        findings = audit_outcar(raw.decode("utf-8", "replace"), b_contract, b["species_order"], b["stage"],
                                expected_cores=None, vasp_out_text="")
        if classify_outcar_failure(findings) != "ok":
            return None
        if any(f.code == "OUTCAR_FIELDS_INCOMPLETE" for f in findings):
            return None
        ev = dict(rec.get("evidence") or {})
        ev["reused"] = True
        ev["reused_from"] = str(p)
        ev["outcar_path"] = str(p)
        ev["outcar_sha256"] = _sha256_bytes(raw)
        return ev

    def _store_cache_if_eligible(self, st: dict[str, Any], bid: str) -> None:
        b = st["branches"].get(bid)
        if not b or not b.get("use_cache", True) or not b.get("energy_for_group") or b.get("stage") in ("aimd", "neb"):
            return
        ev = b.get("verified_evidence")
        if not ev or not ev.get("outcar_path"):
            return
        b_ch = ev.get("branch_contract_hash")
        if not b_ch:
            c = ProtocolContract.from_dict(st["contract"]).for_branch(b)
            b_ch = c.physics_fingerprint()
        simulated = bool(getattr(self.backend, "is_simulated", False))
        ckey = cache_key(b_ch, b["stage"], bool(b.get("want_static")), b["poscar_sha256"],
                         simulated=simulated)
        CacheIndex(st["project"]).put(ckey, {
            "outcar_path": ev["outcar_path"],
            "outcar_sha256": ev.get("outcar_sha256"),
            "contract_hash": b_ch,
            "stage": b["stage"],
            "evidence": ev,
            "simulated": simulated,
        })

    def _render_input_dir(self, target_dir: Path, pos_text: str, contract: ProtocolContract,
                          b: dict[str, Any], node_cfg: dict[str, Any], st: dict[str, Any],
                          job_name: str) -> tuple[list[str], str]:
        b_contract = contract.for_branch(b)
        target_dir.mkdir(parents=True, exist_ok=False)
        (target_dir / "POSCAR").write_text(pos_text, encoding="utf-8", newline="\n")
        stage_params: dict[str, Any] = {"nedos": b.get("nedos", 2000)}
        if b.get("stage") == "aimd":
            target_s = int(b.get("aimd_steps") or 1000)
            done_s = int(b.get("aimd_completed_steps") or 0)
            stage_params.update({
                "aimd_steps": target_s,
                "remaining_steps": max(1, target_s - done_s),
                "aimd_temp": b.get("aimd_temp", 300.0),
                "aimd_temp_end": b.get("aimd_temp_end"),
                "aimd_potim": b.get("aimd_potim", 1.0),
                "aimd_ensemble": b.get("aimd_ensemble", "nvt"),
            })
        if b.get("stage") == "neb":
            n_img = max(1, int(b.get("neb_images") or 5))
            stage_params.update({
                "neb_images": n_img,
                "neb_ci": bool(b.get("neb_ci", True)),
                "neb_spring": b.get("neb_spring", -5.0),
                "neb_ediffg": b.get("neb_ediffg", -0.05),
                "neb_potim": b.get("neb_potim", 0.2),
                "neb_nsw": b.get("neb_nsw", 200),
            })
            fin_sha = b.get("neb_final_poscar_sha256")
            fin_text = st["structures"].get(fin_sha, pos_text) if fin_sha else pos_text
            resumed_imgs = dict(b.get("neb_image_poscars") or {})
            img_texts = self._build_neb_image_poscars(
                pos_text, fin_text, n_img, method=str(b.get("neb_method") or "linear"),
                resumed_images=resumed_imgs,
            )
            for idx, txt in enumerate(img_texts):
                sub_d = target_dir / f"{idx:02d}"
                sub_d.mkdir(parents=True, exist_ok=True)
                (sub_d / "POSCAR").write_text(txt, encoding="utf-8", newline="\n")
        incar_text = render_incar(b_contract, b["species_order"], b["stage"],
                                  overrides=b.get("overrides") or {}, counts=b.get("counts"),
                                  stage_params=stage_params)
        (target_dir / "INCAR").write_text(incar_text, encoding="utf-8", newline="\n")
        kpts_text = render_kpoints(b_contract, pos_text, b["stage"])
        if kpts_text:
            (target_dir / "KPOINTS").write_text(kpts_text, encoding="utf-8", newline="\n")

        scheduler = str(node_cfg.get("scheduler", "slurm")).lower()
        script_name = self.backend.script_name(node_cfg) if hasattr(self.backend, "script_name") else (
            "job.sbatch" if scheduler == "slurm" else "job.pbs"
        )
        b_node = self._branch_node(st, b)
        b_ppn = self._branch_ppn(st, b)
        b_v6 = self._branch_use_vasp6(st, b, node_cfg)
        ppn_eff = min(b_ppn, int(node_cfg.get("max_ppn", 64)))
        post_lines = bader_post_vasp_lines() if b.get("stage") == "bader" else None
        job_script = render_job_script(
            node_cfg, job_name=job_name, ppn=ppn_eff,
            mem_gb=int(st["mem_gb"]) if scheduler == "slurm" else None,
            require_ld_library=node_needs_ld_library(node_cfg),
            use_vasp6=b_v6,
            post_vasp_lines=post_lines,
        )
        (target_dir / script_name).write_text(job_script, encoding="utf-8", newline="\n")

        pmode = self.backend.potcar_mode(b_node)
        potcar_err: list[str] = []
        if pmode == "local_upload":
            try:
                ok_p, msg_p = self.backend.ensure_local_potcar(
                    target_dir, b_contract, b["species_order"],
                    node_cfg=node_cfg, use_vasp6=b_v6,
                )
            except TypeError:
                ok_p, msg_p = self.backend.ensure_local_potcar(target_dir, b_contract, b["species_order"])
            if not ok_p:
                potcar_err.append(f"POTCAR_BUILD_FAIL: {msg_p}")
        audit = audit_input_set(
            target_dir, b_contract, b["species_order"], b["stage"],
            require_local_potcar=(pmode == "local_upload"),
            scheduler=scheduler, script_name=script_name, node_cfg=node_cfg,
        )
        errs = [f"{f.code}: {f.message}" for f in audit if f.severity == "error"] + potcar_err
        return errs, script_name

    def _resolve_upstream_branch_poscar(self, st: dict[str, Any], src_bid: str,
                                        keep_aimd_velocities: bool = False) -> tuple[str, str, list[str], list[int]]:
        """提取已核验上游分支的输出几何（优先 CONTCAR；可选无损保留 AIMD 末态速度与热浴块）。"""
        up_b = st["branches"][src_bid]
        cp = Path(up_b.get("last_contcar_path") or "")
        if cp.is_file() and cp.stat().st_size > 20:
            raw_cc = cp.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            canon_cc, sha_cc, sp_ord, cnts = _canonical_poscar_and_meta(poscar_text=raw_cc)
            if keep_aimd_velocities and up_b.get("stage") == "aimd":
                raw_nonempty = [ln.strip() for ln in raw_cc.splitlines() if ln.strip()]
                if (
                    len(raw_nonempty) >= 7
                    and raw_nonempty[5].split() == list(sp_ord)
                    and len(raw_cc.splitlines()) > len(canon_cc.splitlines())
                ):
                    kept = raw_cc.rstrip("\n") + "\n"
                    return kept, _sha256_bytes(kept.encode("utf-8")), sp_ord, cnts
            return canon_cc, sha_cc, sp_ord, cnts
        up_sha = up_b.get("input_poscar_sha256") or up_b["poscar_sha256"]
        up_txt = st["structures"][up_sha]
        canon_u, sha_u, sp_ord, cnts = _canonical_poscar_and_meta(poscar_text=up_txt)
        return (up_txt if keep_aimd_velocities else canon_u), (up_sha if keep_aimd_velocities else sha_u), sp_ord, cnts

    def _prepare_draft(self, led: RunLedger, bid: str, contract: ProtocolContract,
                       node_cfg: dict[str, Any], poscar_text: Optional[str] = None,
                       keep_status: Optional[str] = None) -> bool:
        st = led.load()
        b = st["branches"][bid]
        if not keep_status and (b.get("poscar_from") or b.get("neb_final_from")) and not b.get("upstream_poscar_resolved"):
            new_pos_tuple = None
            new_fin_tuple = None
            if b.get("poscar_from"):
                want_vel = bool(b.get("stage") == "aimd" and b.get("inherit_velocities"))
                new_pos_tuple = self._resolve_upstream_branch_poscar(st, b["poscar_from"], keep_aimd_velocities=want_vel)
            if b.get("neb_final_from"):
                new_fin_tuple = self._resolve_upstream_branch_poscar(st, b["neb_final_from"], keep_aimd_velocities=False)
            with led.edit() as s:
                bb = s["branches"][bid]
                if new_pos_tuple is not None:
                    u_txt, u_sha, u_sp, u_cnt = new_pos_tuple
                    s["structures"][u_sha] = u_txt
                    bb["poscar_sha256"] = u_sha
                    bb["input_poscar_sha256"] = u_sha
                    bb["species_order"] = u_sp
                    bb["counts"] = u_cnt
                if new_fin_tuple is not None:
                    f_txt, f_sha, _, _ = new_fin_tuple
                    s["structures"][f_sha] = f_txt
                    bb["neb_final_poscar_sha256"] = f_sha
                bb["upstream_poscar_resolved"] = True
            st = led.load()
            b = st["branches"][bid]

        if not keep_status:
            cache_ev = self._check_cache_hit(st["project"], b, contract, st["contract_hash"])
            if cache_ev is not None:
                with led.edit() as s:
                    bb = s["branches"][bid]
                    if bb.get("status") != "planned":
                        raise _Rollback(False)
                    bb["status"] = "reused"
                    bb["verified_at"] = time.time()
                    bb["verified_evidence"] = cache_ev
                    bb["last_evidence"] = cache_ev
                    bb["audit_class"] = "ok"
                return True
        else:
            cache_ev = None

        pos_sha_use = b.get("input_poscar_sha256") or b["poscar_sha256"]
        pos_text = poscar_text or st["structures"][pos_sha_use]
        # 可选提交前 MLIP 预优化（仅首次建稿执行一次，绝不覆盖 CONTCAR 续算或混入 DFT 能量）
        mlip_cfg = b.get("mlip_preopt")
        if (
            not keep_status
            and not poscar_text
            and isinstance(mlip_cfg, dict)
            and not b.get("mlip_preopt_done")
            and not b.get("existing_outcar")
            and int(b.get("attempt", 0)) == 0
        ):
            try:
                if self.mlip_runner is not None:
                    runner = self.mlip_runner
                else:
                    try:
                        from .mlip import relax_structures as runner
                    except ImportError:  # pragma: no cover
                        from matcalc.agent_core.mlip import relax_structures as runner
                batch = runner(
                    [{"id": bid, "poscar_text": pos_text}],
                    engine=mlip_cfg["engine"], model=mlip_cfg.get("model"),
                    device=mlip_cfg.get("device", "auto"),
                    fmax=float(mlip_cfg.get("fmax", 0.03)),
                    steps=int(mlip_cfg.get("steps", 300)),
                    relax_cell=bool(mlip_cfg.get("relax_cell", False)),
                    optimizer=str(mlip_cfg.get("optimizer", "FIRE")),
                    python_exe=mlip_cfg.get("python_exe"),
                )
                r0 = (batch.get("results") or [{}])[0]
                meta = {k: v for k, v in r0.items() if k != "poscar_text"}
                meta["source"] = "mlip_preopt_not_dft"
                if r0.get("ok") and r0.get("poscar_text"):
                    canon_m, sha_m, sp_m, _ = _canonical_poscar_and_meta(poscar_text=r0["poscar_text"])
                    if sp_m == list(b["species_order"]):
                        pos_text = canon_m
                        with led.edit() as s:
                            s["structures"][sha_m] = canon_m
                            bb = s["branches"][bid]
                            bb["input_poscar_sha256"] = sha_m
                            bb["mlip_preopt_done"] = True
                            bb["mlip_preopt_result"] = meta
                    else:
                        meta["ok"] = False
                        meta["error"] = f"MLIP 输出物种序 {sp_m} 与原结构 {b['species_order']} 不一致，已回退原 POSCAR"
                        with led.edit() as s:
                            bb = s["branches"][bid]
                            bb["mlip_preopt_done"] = True
                            bb["mlip_preopt_result"] = meta
                else:
                    with led.edit() as s:
                        bb = s["branches"][bid]
                        bb["mlip_preopt_done"] = True
                        bb["mlip_preopt_result"] = meta
            except Exception as e:  # noqa: BLE001 —— MLIP 异常优雅降级，不阻塞 VASP 提交
                with led.edit() as s:
                    bb = s["branches"][bid]
                    bb["mlip_preopt_done"] = True
                    bb["mlip_preopt_result"] = {
                        "ok": False, "engine": mlip_cfg.get("engine"),
                        "source": "mlip_preopt_not_dft", "error": f"{type(e).__name__}: {e}",
                    }
            st = led.load()
            b = st["branches"][bid]

        tmp_draft = led.branch_dir(bid) / f"draft.tmp.{os.getpid()}.{int(time.time()*1000)}"
        if tmp_draft.exists():
            shutil.rmtree(tmp_draft)
        errs, _ = self._render_input_dir(tmp_draft, pos_text, contract, b, node_cfg, st, job_name="draftjob")
        draft = led.branch_dir(bid) / "draft"
        # 原子目录交换（仅推进锁内单写者执行）
        old_draft = led.branch_dir(bid) / f"draft.old.{os.getpid()}"
        if draft.exists():
            os.rename(draft, old_draft)
        os.rename(tmp_draft, draft)
        if old_draft.exists():
            shutil.rmtree(old_draft, ignore_errors=True)

        with led.edit() as s:
            bb = s["branches"][bid]
            bb["status"] = keep_status or "inputs_ready"
            bb["input_audit_errors"] = errs
        return True

    def _submit_branch(self, led: RunLedger, bid: str, contract: ProtocolContract, ch: str,
                       node_cfg: dict[str, Any], resume_attempt: bool = False) -> bool:
        st = led.load()
        b = st["branches"][bid]
        if b.get("status") not in ("inputs_ready", "submitting"):
            return False
        if b.get("input_audit_errors"):
            return False

        project, run_id = st["project"], st["run_id"]
        node_name = self._branch_node(st, b)
        pmode = self.backend.potcar_mode(node_name)
        scheduler = str(node_cfg.get("scheduler", "slurm")).lower()
        script_name = self.backend.script_name(node_cfg) if hasattr(self.backend, "script_name") else (
            "job.sbatch" if scheduler == "slurm" else "job.pbs"
        )

        resume_now = resume_attempt and b.get("status") == "submitting"
        # Phase 1：锁内原子认领 attempt N 并二次重检状态（防并发覆盖已提交分支）
        with led.edit() as s:
            bb = s["branches"][bid]
            if resume_now:
                if bb.get("status") != "submitting":
                    raise _Rollback(False)
                N = int(bb["attempt"])
            else:
                if bb.get("status") != "inputs_ready":
                    raise _Rollback(False)
                N = int(bb.get("attempt", 0)) + 1
                bb["attempt"] = N
            bb["status"] = "submitting"
            bb["node"] = node_name
            bb["remote_dir"] = remote_attempt_path(
                node_cfg, project, run_id, bid, N,
                task_id=st.get("task_id") if st.get("dir_layout_version", 2) == 2 else None,
            )
            bb["job_name"] = make_job_name(run_id, bid, N)

        st2 = led.load()
        b2 = st2["branches"][bid]
        remote_dir, job_name = b2["remote_dir"], b2["job_name"]
        attempt_dir = led.branch_dir(bid) / f"a{N}"
        in_dir = attempt_dir / "input"

        if in_dir.exists():
            # resume 情形目录已建好；仅当尚未确认上传完成时补齐缺失文件，绝不动已上传运行中的内容
            if int(b2.get("upload_done_for_attempt") or 0) != N:
                src_draft = led.branch_dir(bid) / "draft"
                for f in src_draft.iterdir():
                    if f.is_file():
                        shutil.copy2(f, in_dir / f.name)
                    elif f.is_dir():
                        shutil.copytree(f, in_dir / f.name, dirs_exist_ok=True)
        else:
            src_draft = led.branch_dir(bid) / "draft"
            tmp_in = attempt_dir / f"input.tmp.{os.getpid()}"
            if tmp_in.exists():
                shutil.rmtree(tmp_in)
            shutil.copytree(src_draft, tmp_in)
            in_dir.parent.mkdir(parents=True, exist_ok=True)
            os.rename(tmp_in, in_dir)

        b2_ppn = self._branch_ppn(st2, b2)
        b2_v6 = self._branch_use_vasp6(st2, b2, node_cfg)
        ppn_eff = min(b2_ppn, int(node_cfg.get("max_ppn", 64)))
        post_lines = bader_post_vasp_lines() if b2.get("stage") == "bader" else None
        job_script = render_job_script(
            node_cfg, job_name=job_name, ppn=ppn_eff,
            mem_gb=int(st2["mem_gb"]) if scheduler == "slurm" else None,
            require_ld_library=node_needs_ld_library(node_cfg),
            use_vasp6=b2_v6,
            post_vasp_lines=post_lines,
        )
        (in_dir / script_name).write_text(job_script, encoding="utf-8", newline="\n")

        b_contract = contract.for_branch(b2)
        audit = audit_input_set(
            in_dir, b_contract, b2["species_order"], b2["stage"],
            require_local_potcar=(pmode == "local_upload"),
            scheduler=scheduler, script_name=script_name, node_cfg=node_cfg,
        )
        errs = [f"{f.code}: {f.message}" for f in audit if f.severity == "error"]
        if errs:
            with led.edit() as s:
                bb = s["branches"][bid]
                bb["status"] = "inputs_ready"
                bb["input_audit_errors"] = errs
            return True

        already_uploaded = int(b2.get("upload_done_for_attempt") or 0) == N
        if not already_uploaded:
            try:
                ok_up, msg_up = self.backend.upload_inputs(node_name, in_dir, remote_dir, script_name)
            except Exception as e:  # noqa: BLE001
                ok_up, msg_up = False, f"upload exception: {e}"
            if not ok_up:
                # 上传失败（作业尚未提交）：进入 submit_failed 闸门，不在 submitting 里死循环
                with led.edit() as s:
                    bb = s["branches"][bid]
                    bb["submit_error"] = msg_up
                    bb["status"] = "submit_failed"
                return True
            with led.edit() as s:
                s["branches"][bid]["upload_done_for_attempt"] = N

        variants = [b_contract.potcar_for(el) for el in b2["species_order"]]
        try:
            ok_s, res_s = self.backend.submit_job(
                node_name, remote_dir, script_name, job_name, variants, pmode,
                meta={"branch_id": bid, "stage": b2["stage"], "attempt": N, "ppn": ppn_eff, "contract": b_contract.to_dict()},
            )
        except Exception as e:  # noqa: BLE001
            ok_s, res_s = False, f"SUBMIT_TRANSPORT_UNCERTAIN: submit exception {e}"

        with led.edit() as s:
            bb = s["branches"][bid]
            if int(bb.get("attempt", N)) != N or bb.get("status") != "submitting":
                raise _Rollback(False)
            if ok_s:
                bb["job_id"] = res_s
                bb["status"] = "submitted"
                bb["submitted_ts"] = time.time()
                bb["submit_error"] = None
                s["receipts"].append({
                    "ts": bb["submitted_ts"], "branch_id": bid, "attempt": N,
                    "node": node_name, "job_id": res_s, "remote_dir": remote_dir, "type": "submit",
                })
                s["receipts"] = s["receipts"][-100:]
            elif _is_uncertain_submit(str(res_s)):
                # SSH 超时/连接不确定：远端可能已接单，下一轮走 .job_id/队列/sacct 认领
                unconfirmed = int(bb.get("submit_unconfirmed_count", 0)) + 1
                bb["submit_unconfirmed_count"] = unconfirmed
                bb["submit_error"] = str(res_s)[:300]
                if unconfirmed > MAX_SUBMIT_UNCONFIRMED:
                    bb["status"] = "submit_failed"
                else:
                    bb["status"] = "submitting"
            else:
                # 确定性 sbatch/qsub 拒绝：立即升 submit_failed 闸门，绝不自动重投！
                bb["submit_error"] = str(res_s)[:300]
                bb["status"] = "submit_failed"
        return True

    def _audit_text_for_branch(self, text: str, vasp_out_text: str, b: dict[str, Any],
                               contract: ProtocolContract, node_cfg: dict[str, Any],
                               st: dict[str, Any], check_cores: bool = True,
                               oszicar_text: str = "", xdatcar_text: str = "") -> tuple[str, dict[str, Any], list[Finding]]:
        b_contract = contract.for_branch(b)
        b_ppn = self._branch_ppn(st, b)
        expected_cores = min(b_ppn, int(node_cfg.get("max_ppn", 64))) if check_cores else None
        aimd_spec = None
        if b.get("stage") == "aimd":
            aimd_spec = {
                "target_steps": int(b.get("aimd_steps") or 1000),
                "prior_steps": int(b.get("aimd_completed_steps") or 0),
                "target_temp": float(b.get("aimd_temp") or 300.0),
                "temp_end": float(b["aimd_temp_end"]) if b.get("aimd_temp_end") is not None else float(b.get("aimd_temp") or 300.0),
                "temp_tol_pct": float(b.get("aimd_temp_tol_pct") or 15.0),
            }
        findings = audit_outcar(text, b_contract, b["species_order"], b["stage"],
                                expected_nkpts=b.get("expected_nkpts"), expected_cores=expected_cores,
                                vasp_out_text=vasp_out_text, oszicar_text=oszicar_text,
                                xdatcar_text=xdatcar_text, aimd_spec=aimd_spec)
        cls = classify_outcar_failure(findings)
        d = parse_outcar(text, species_order=b["species_order"], vasp_out_text=vasp_out_text)
        energy = d["sigma0_ev"] if d["sigma0_ev"] is not None else d["toten_ev"]
        energy_source = "sigma0" if d["sigma0_ev"] is not None else "toten_fallback"
        ev: dict[str, Any] = {
            "energy_ev": energy, "energy_source": energy_source,
            "toten_ev": d["toten_ev"], "sigma0_ev": d["sigma0_ev"],
            "tot_mag": d.get("tot_mag"), "ionic_steps": d.get("ionic_steps"),
            "max_force_ev_a": d.get("max_force_ev_a"),
            "u_observed": d.get("u_observed"), "potcar_variants": d.get("potcar_variants"),
            "potcar_titels_full": d.get("potcar_titels_full"),
            "ismear": d.get("ismear"), "encut": d.get("encut"), "nkpts": d.get("nkpts"),
            "nsw": d.get("nsw"), "cores": d.get("cores"),
            "audit_class": cls, "contract_hash": st["contract_hash"],
            "branch_contract_hash": b_contract.physics_fingerprint(),
            "simulated": bool(getattr(self.backend, "is_simulated", False)),
            "ts": time.time(),
        }
        if b.get("stage") == "aimd":
            tr = parse_aimd_trace(text, oszicar_text=oszicar_text, xdatcar_text=xdatcar_text)
            prior_s = int(b.get("aimd_completed_steps") or 0)
            ev["aimd"] = {
                **tr,
                "prior_steps": prior_s,
                "total_steps": prior_s + tr["steps_done"],
                "target_steps": int(b.get("aimd_steps") or 1000),
                "target_temp_K": float(b.get("aimd_temp") or 300.0),
                "ensemble": b.get("aimd_ensemble", "nvt"),
                "potim_fs": float(b.get("aimd_potim") or 1.0),
            }
        return cls, ev, findings

    def _build_neb_image_poscars(self, init_poscar: str, final_poscar: str, images: int,
                                 method: str = "linear",
                                 resumed_images: Optional[dict[str, str]] = None) -> list[str]:
        """生成 00..0{images+1} 全部 POSCAR 文本（优先使用续算 CONTCAR，否则 IDPP/linear 插值并保留 SD）。"""
        from pymatgen.core import Lattice, Structure
        from pymatgen.io.vasp import Poscar
        p_i = Poscar.from_str(init_poscar)
        p_f = Poscar.from_str(final_poscar)
        s_i, s_f = p_i.structure, p_f.structure
        sd = p_i.selective_dynamics

        mids_st: Optional[list[Structure]] = None
        if method == "idpp":
            try:
                try:
                    from ..neb import _idpp_intermediate_structures
                except ImportError:  # pragma: no cover
                    from matcalc.neb import _idpp_intermediate_structures
                mids_st = _idpp_intermediate_structures(s_i, s_f, images)
            except Exception:  # noqa: BLE001
                mids_st = None
        if mids_st is None:
            mids_st = []
            for k in range(1, images + 1):
                t = k / (images + 1)
                lat = Lattice((1.0 - t) * s_i.lattice.matrix + t * s_f.lattice.matrix)
                fc = []
                for r0, r1 in zip(s_i.frac_coords, s_f.frac_coords):
                    dr = [float(b) - float(a) for a, b in zip(r0, r1)]
                    dr = [d - round(d) for d in dr]
                    fc.append([float(a) + t * d for a, d in zip(r0, dr)])
                mids_st.append(Structure(lat, list(s_i.species), fc))

        def _fmt(st_obj: Structure) -> str:
            if sd is not None and len(sd) == len(st_obj):
                raw_pos = Poscar(st_obj, selective_dynamics=sd).get_str()
                c_txt, _, _, _ = _canonical_poscar_and_meta(poscar_text=raw_pos)
                return c_txt
            try:
                from ..structures import _to_vasp5_poscar
            except ImportError:  # pragma: no cover
                from matcalc.structures import _to_vasp5_poscar
            return _to_vasp5_poscar(st_obj)

        out = [init_poscar]
        for k, mst in enumerate(mids_st, start=1):
            tag = f"{k:02d}"
            out.append(resumed_images[tag] if (resumed_images and tag in resumed_images) else _fmt(mst))
        out.append(final_poscar)
        return out

    def _collect_and_audit(self, led: RunLedger, bid: str,
                           contract: ProtocolContract, node_cfg: dict[str, Any]) -> bool:
        st = led.load()
        b = st["branches"][bid]
        attempt = int(b.get("attempt", 1))
        recollect_seq = int(b.get("recollect_seq", 0))
        attempt_dir = led.branch_dir(bid) / f"a{attempt}"
        collected = attempt_dir / ("collected" if recollect_seq == 0 else f"collected_r{recollect_seq}")

        node_name = self._branch_node(st, b)
        if not collected.is_dir():
            try:
                ok, msg = self.backend.collect_outputs(node_name, b["remote_dir"], collected, stage=b["stage"])
            except TypeError:
                ok, msg = self.backend.collect_outputs(node_name, b["remote_dir"], collected)
            if not ok:
                with led.edit() as s:
                    bb = s["branches"][bid]
                    cnt = int(bb.get("collect_attempts", 0)) + 1
                    backoff = min(300.0, 30.0 * (2 ** min(cnt - 1, 3)))
                    bb["collect_attempts"] = cnt
                    bb["next_collect_ts"] = time.time() + backoff
                    bb["collect_error"] = msg
                    bb["status"] = "ready_collect"
                return True

        vout_p = collected / "vasp.out"
        vout = vout_p.read_text(encoding="utf-8", errors="replace") if vout_p.is_file() else ""
        if b.get("stage") == "neb":
            b_contract = contract.for_branch(b)
            expected_cores = min(self._branch_ppn(st, b), int(node_cfg.get("max_ppn", 64)))
            e_init = b.get("neb_init_energy_eV")
            e_final = b.get("neb_final_energy_eV")
            for key_b, is_init in ((b.get("neb_init_branch"), True), (b.get("neb_final_branch"), False)):
                if key_b and key_b in st["branches"]:
                    ref_b = st["branches"][key_b]
                    if ref_b.get("static_child_id") and ref_b["static_child_id"] in st["branches"]:
                        ref_b = st["branches"][ref_b["static_child_id"]]
                    ref_ev = ref_b.get("verified_evidence") or ref_b.get("last_evidence") or {}
                    if ref_ev.get("energy_ev") is not None:
                        if is_init and e_init is None:
                            e_init = float(ref_ev["energy_ev"])
                        elif (not is_init) and e_final is None:
                            e_final = float(ref_ev["energy_ev"])
            neb_spec = {
                "neb_images": int(b.get("neb_images") or 5),
                "neb_ediffg": float(b.get("neb_ediffg") or -0.05),
                "init_energy_eV": e_init,
                "final_energy_eV": e_final,
            }
            findings, neb_sum = audit_neb_outputs(
                collected, b_contract, b["species_order"], neb_spec,
                expected_cores=expected_cores, vasp_out_text=vout,
            )
            cls = classify_outcar_failure(findings)
            ev: dict[str, Any] = {
                "energy_ev": neb_sum.get("saddle_energy_eV"),
                "energy_source": "neb_saddle",
                "audit_class": cls,
                "contract_hash": st["contract_hash"],
                "branch_contract_hash": b_contract.physics_fingerprint(),
                "simulated": bool(getattr(self.backend, "is_simulated", False)),
                "neb": neb_sum,
                "ts": time.time(),
            }
            _atomic_write_json(attempt_dir / f"evidence_r{recollect_seq}.json", {
                "branch_id": bid, "attempt": attempt, "audit_class": cls, "evidence": ev,
                "findings": [f.to_dict() for f in findings],
            })
            with led.edit() as s:
                bb = s["branches"][bid]
                bb["status"] = "audited"
                bb["audit_class"] = cls
                bb["last_audit_class"] = cls
                bb["last_evidence"] = ev
                bb["last_error_codes"] = [f.code for f in findings if f.severity == "error"]
                bb["last_findings"] = [f.to_dict() for f in findings[:20]]
                bb["last_neb_contcars"] = neb_sum.get("neb_contcars") or bb.get("last_neb_contcars") or {}
                bb["next_collect_ts"] = 0.0
                if cls == "ok":
                    bb["verified_evidence"] = ev
            return True

        outcar_p = collected / "OUTCAR"
        text = outcar_p.read_text(encoding="utf-8", errors="replace")
        osz_p = collected / "OSZICAR"
        osz_txt = osz_p.read_text(encoding="utf-8", errors="replace") if (b.get("stage") == "aimd" and osz_p.is_file()) else ""
        xdat_p = collected / "XDATCAR"
        xdat_txt = xdat_p.read_text(encoding="utf-8", errors="replace") if (b.get("stage") == "aimd" and xdat_p.is_file()) else ""
        cls, ev, findings = self._audit_text_for_branch(
            text, vout, b, contract, node_cfg, st, check_cores=True,
            oszicar_text=osz_txt, xdatcar_text=xdat_txt,
        )
        ev["outcar_path"] = str(outcar_p.resolve())
        ev["outcar_sha256"] = _sha256_file(outcar_p)
        if b.get("stage") == "dos" and cls == "ok":
            ev["dos"] = extract_dos_summary(collected, plot_out_dir=collected)
        if b.get("stage") == "bader" and cls == "ok":
            ev["bader"] = extract_bader_summary(
                collected, b["species_order"], b["counts"], outcar_text=text,
            )
        if b.get("stage") == "aimd" and isinstance(ev.get("aimd"), dict):
            xp_now = str(xdat_p.resolve()) if xdat_p.is_file() else None
            ev["aimd"]["xdatcar_path"] = xp_now
            ev["aimd"]["oszicar_path"] = (str(osz_p.resolve()) if osz_p.is_file() else None)
            if cls == "ok" and b.get("aimd_diffusion_species"):
                all_segs = list(b.get("aimd_xdatcar_segments") or [])
                if xp_now and xp_now not in all_segs:
                    all_segs.append(xp_now)
                if all_segs:
                    try:
                        try:
                            from .diffusion import analyze_aimd_diffusion
                        except ImportError:  # pragma: no cover
                            from matcalc.agent_core.diffusion import analyze_aimd_diffusion
                        fw = b.get("aimd_fit_window") or [0.2, 0.8]
                        ev["diffusion"] = analyze_aimd_diffusion(
                            all_segs,
                            species=str(b["aimd_diffusion_species"]),
                            timestep_fs=float(b.get("aimd_potim") or 1.0),
                            temp_K=float(b.get("aimd_temp") or 300.0),
                            dim=int(b.get("aimd_dim") or 3),
                            fit_window=(float(fw[0]), float(fw[1])),
                            carrier_charge=b.get("aimd_carrier_charge"),
                            out_dir=collected,
                        )
                    except Exception as e:  # noqa: BLE001
                        ev["diffusion"] = {
                            "ok": False, "species": b.get("aimd_diffusion_species"),
                            "error": f"{type(e).__name__}: {e}",
                        }

        contcar_p = collected / "CONTCAR"
        contcar_path = str(contcar_p.resolve()) if contcar_p.is_file() and contcar_p.stat().st_size > 0 else None

        _atomic_write_json(attempt_dir / f"evidence_r{recollect_seq}.json", {
            "branch_id": bid, "attempt": attempt, "audit_class": cls, "evidence": ev,
            "findings": [f.to_dict() for f in findings],
        })

        with led.edit() as s:
            bb = s["branches"][bid]
            bb["status"] = "audited"
            bb["audit_class"] = cls
            bb["last_audit_class"] = cls
            bb["last_evidence"] = ev
            bb["last_error_codes"] = [f.code for f in findings if f.severity == "error"]
            bb["last_findings"] = [f.to_dict() for f in findings[:20]]
            bb["last_contcar_path"] = contcar_path or bb.get("last_contcar_path")
            bb["next_collect_ts"] = 0.0
            if cls == "ok":
                bb["verified_evidence"] = ev
                if bb.get("stage") == "aimd" and isinstance(ev.get("aimd"), dict):
                    bb["aimd_completed_steps"] = int(ev["aimd"].get("total_steps") or bb.get("aimd_completed_steps", 0))
                    segs = list(bb.get("aimd_xdatcar_segments") or [])
                    xp = ev["aimd"].get("xdatcar_path")
                    if xp and xp not in segs:
                        segs.append(xp)
                    bb["aimd_xdatcar_segments"] = segs
        return True

    def _audit_existing(self, led: RunLedger, bid: str, contract: ProtocolContract) -> bool:
        st = led.load()
        b = st["branches"][bid]
        p = Path(b["existing_outcar"])
        if not p.is_file():
            with led.edit() as s:
                bb = s["branches"][bid]
                bb["status"] = "audited"
                bb["audit_class"] = "aborted_or_crash"
                bb["last_error_codes"] = [f"EXISTING_OUTCAR_NOT_FOUND: {p}"]
            return True
        text = p.read_text(encoding="utf-8", errors="replace")
        osz_p = p.with_name("OSZICAR")
        xdat_p = p.with_name("XDATCAR")
        contcar_p = p.with_name("CONTCAR")
        osz_text = osz_p.read_text(encoding="utf-8", errors="replace") if osz_p.is_file() else ""
        xdat_text = xdat_p.read_text(encoding="utf-8", errors="replace") if xdat_p.is_file() else ""
        cls, ev, findings = self._audit_text_for_branch(
            text, "", b, contract, st["node_policy"], st, check_cores=False,
            oszicar_text=osz_text, xdatcar_text=xdat_text,
        )
        ev["outcar_path"] = str(p.resolve())
        ev["outcar_sha256"] = _sha256_file(p)
        ev["existing_file_audit"] = True
        if b.get("stage") == "aimd" and isinstance(ev.get("aimd"), dict) and xdat_p.is_file():
            xp_now = str(xdat_p.resolve())
            ev["aimd"]["xdatcar_path"] = xp_now
            if cls == "ok" and b.get("aimd_diffusion_species"):
                all_segs = list(b.get("aimd_xdatcar_segments") or [])
                if xp_now not in all_segs:
                    all_segs.append(xp_now)
                try:
                    try:
                        from .diffusion import analyze_aimd_diffusion
                    except ImportError:  # pragma: no cover
                        from matcalc.agent_core.diffusion import analyze_aimd_diffusion
                    fw = b.get("aimd_fit_window") or [0.2, 0.8]
                    ev["diffusion"] = analyze_aimd_diffusion(
                        all_segs,
                        species=str(b["aimd_diffusion_species"]),
                        timestep_fs=float(b.get("aimd_potim") or 1.0),
                        temp_K=float(b.get("aimd_temp") or 300.0),
                        dim=int(b.get("aimd_dim") or 3),
                        fit_window=(float(fw[0]), float(fw[1])),
                        carrier_charge=b.get("aimd_carrier_charge"),
                        out_dir=led.branch_dir(bid) / "existing_diffusion",
                    )
                except Exception as e:  # noqa: BLE001
                    ev["diffusion"] = {
                        "ok": False, "species": b.get("aimd_diffusion_species"),
                        "error": f"{type(e).__name__}: {e}",
                    }
        with led.edit() as s:
            bb = s["branches"][bid]
            bb["existing_outcar_audited"] = True
            bb["status"] = "audited"
            bb["audit_class"] = cls
            bb["last_audit_class"] = cls
            bb["last_evidence"] = ev
            bb["last_error_codes"] = [f.code for f in findings if f.severity == "error"]
            bb["last_findings"] = [f.to_dict() for f in findings[:20]]
            if contcar_p.is_file() and contcar_p.stat().st_size > 20:
                bb["last_contcar_path"] = str(contcar_p.resolve())
            if cls == "ok":
                bb["verified_evidence"] = ev
                if bb.get("stage") == "aimd" and isinstance(ev.get("aimd"), dict):
                    bb["aimd_completed_steps"] = int(ev["aimd"].get("total_steps") or bb.get("aimd_completed_steps", 0))
                    segs = list(bb.get("aimd_xdatcar_segments") or [])
                    xp = ev["aimd"].get("xdatcar_path")
                    if xp and xp not in segs:
                        segs.append(xp)
                    bb["aimd_xdatcar_segments"] = segs
        return True

    def _spawn_static_child(self, led: RunLedger, bid: str) -> bool:
        st = led.load()
        b = st["branches"][bid]
        contcar_p = Path(b.get("last_contcar_path") or "")
        if not contcar_p.is_file():
            with led.edit() as s:
                bb = s["branches"][bid]
                bb["status"] = "audited"
                bb["audit_class"] = "aborted_or_crash"
                bb["last_error_codes"] = ["CONTCAR_MISSING_FOR_STATIC"]
            return True
        canon, pos_sha, sp_order, counts = _canonical_poscar_and_meta(
            poscar_text=contcar_p.read_text(encoding="utf-8", errors="replace")
        )
        child_id = f"{bid}__static"
        inherit_overrides = {k: v for k, v in (b.get("overrides") or {}).items() if k in ALLOWED_RENDER_OVERRIDES}
        with led.edit() as s:
            if child_id not in s["branches"]:
                s["branches"][child_id] = {
                    "id": child_id, "group": b["group"],
                    "node": b.get("node"), "ppn": b.get("ppn"), "use_vasp6": b.get("use_vasp6"),
                    "stage": "static", "want_static": False,
                    "want_dos": bool(b.get("want_dos", False)),
                    "dos_kpoints_grid": b.get("dos_kpoints_grid"),
                    "nedos": int(b.get("nedos", 2000)),
                    "dos_child_id": None, "dos_child_spawned": False,
                    "dos_root_id": b.get("dos_root_id") or bid,
                    "want_bader": bool(b.get("want_bader", False)),
                    "bader_child_id": None, "bader_child_spawned": False,
                    "bader_root_id": b.get("bader_root_id") or bid,
                    "coeff": b["coeff"], "is_reference": b["is_reference"],
                    "reference_mode": b.get("reference_mode"),
                    "ref_kpoints_grid": b.get("ref_kpoints_grid"),
                    "ref_ismear": b.get("ref_ismear"),
                    "ref_sigma": b.get("ref_sigma"),
                    "poscar_sha256": pos_sha, "input_poscar_sha256": pos_sha,
                    "species_order": sp_order, "counts": counts,
                    "overrides": inherit_overrides, "attempt": 0, "status": "planned",
                    "static_child_id": None, "static_child_spawned": True, "parent_id": bid,
                    "energy_for_group": True, "use_cache": b.get("use_cache", True),
                    "scf_retries": 0, "ionic_resumes": 0,
                    "extra_scf_budget": 0, "extra_ionic_budget": 0,
                    "gate_seq": 0, "collect_attempts": 0, "recollect_seq": 0,
                }
                s["branch_order"].append(child_id)
            s["structures"][pos_sha] = canon
            bb = s["branches"][bid]
            bb["static_child_id"] = child_id
            bb["static_child_spawned"] = True
            bb["dos_child_spawned"] = True  # 交由 static 子分支在收敛后派生 DOS
            bb["bader_child_spawned"] = True  # 交由 static 子分支在收敛后派生 Bader
            bb["status"] = "verified"
            bb["verified_at"] = time.time()
            bb["energy_for_group"] = False
            if bb.get("last_evidence"):
                bb["verified_evidence"] = bb["last_evidence"]
        return True

    def _spawn_dos_child(self, led: RunLedger, bid: str) -> bool:
        st = led.load()
        b = st["branches"][bid]
        contcar_p = Path(b.get("last_contcar_path") or "")
        if contcar_p.is_file():
            canon, pos_sha, sp_order, counts = _canonical_poscar_and_meta(
                poscar_text=contcar_p.read_text(encoding="utf-8", errors="replace")
            )
        else:
            pos_sha = b["poscar_sha256"]
            canon = st["structures"][pos_sha]
            sp_order, counts = b["species_order"], b["counts"]
        root_id = b.get("dos_root_id") or bid
        child_id = f"{root_id}__dos"
        inherit_overrides = {k: v for k, v in (b.get("overrides") or {}).items() if k in ALLOWED_RENDER_OVERRIDES}
        with led.edit() as s:
            if child_id not in s["branches"]:
                s["branches"][child_id] = {
                    "id": child_id, "group": b["group"],
                    "node": b.get("node"), "ppn": b.get("ppn"), "use_vasp6": b.get("use_vasp6"),
                    "stage": "dos", "want_static": False,
                    "want_dos": False, "dos_kpoints_grid": b.get("dos_kpoints_grid"),
                    "nedos": int(b.get("nedos", 2000)),
                    "dos_child_id": None, "dos_child_spawned": True, "dos_root_id": root_id,
                    "coeff": 0.0, "is_reference": False,
                    "reference_mode": None, "ref_kpoints_grid": None,
                    "ref_ismear": None, "ref_sigma": None,
                    "poscar_sha256": pos_sha, "input_poscar_sha256": pos_sha,
                    "species_order": sp_order, "counts": counts,
                    "overrides": inherit_overrides, "attempt": 0, "status": "planned",
                    "static_child_id": None, "static_child_spawned": True, "parent_id": bid,
                    "energy_for_group": False, "use_cache": b.get("use_cache", True),
                    "scf_retries": 0, "ionic_resumes": 0,
                    "extra_scf_budget": 0, "extra_ionic_budget": 0,
                    "gate_seq": 0, "collect_attempts": 0, "recollect_seq": 0,
                }
                s["branch_order"].append(child_id)
            s["structures"][pos_sha] = canon
            bb = s["branches"][bid]
            bb["dos_child_id"] = child_id
            bb["dos_child_spawned"] = True
            # 若同一父分支还设了 want_bader，留待下一拍继续派生 Bader，不急着标 verified
            if not (bb.get("want_bader") and not bb.get("bader_child_spawned")):
                bb["status"] = "verified"
                bb["verified_at"] = time.time()
                if bb.get("last_evidence"):
                    bb["verified_evidence"] = bb["last_evidence"]
        if not (led.load()["branches"][bid].get("want_bader") and not led.load()["branches"][bid].get("bader_child_spawned")):
            self._store_cache_if_eligible(led.load(), bid)
        return True

    def _spawn_bader_child(self, led: RunLedger, bid: str) -> bool:
        st = led.load()
        b = st["branches"][bid]
        contcar_p = Path(b.get("last_contcar_path") or "")
        if contcar_p.is_file():
            canon, pos_sha, sp_order, counts = _canonical_poscar_and_meta(
                poscar_text=contcar_p.read_text(encoding="utf-8", errors="replace")
            )
        else:
            pos_sha = b["poscar_sha256"]
            canon = st["structures"][pos_sha]
            sp_order, counts = b["species_order"], b["counts"]
        root_id = b.get("bader_root_id") or bid
        child_id = f"{root_id}__bader"
        inherit_overrides = {k: v for k, v in (b.get("overrides") or {}).items() if k in ALLOWED_RENDER_OVERRIDES}
        with led.edit() as s:
            if child_id not in s["branches"]:
                s["branches"][child_id] = {
                    "id": child_id, "group": b["group"],
                    "node": b.get("node"), "ppn": b.get("ppn"), "use_vasp6": b.get("use_vasp6"),
                    "stage": "bader", "want_static": False,
                    "want_dos": False, "want_bader": False,
                    "dos_child_id": None, "dos_child_spawned": True, "dos_root_id": root_id,
                    "bader_child_id": None, "bader_child_spawned": True, "bader_root_id": root_id,
                    "coeff": 0.0, "is_reference": False,
                    "reference_mode": None, "ref_kpoints_grid": None,
                    "ref_ismear": None, "ref_sigma": None,
                    "poscar_sha256": pos_sha, "input_poscar_sha256": pos_sha,
                    "species_order": sp_order, "counts": counts,
                    "overrides": inherit_overrides, "attempt": 0, "status": "planned",
                    "static_child_id": None, "static_child_spawned": True, "parent_id": bid,
                    "energy_for_group": False, "use_cache": b.get("use_cache", True),
                    "scf_retries": 0, "ionic_resumes": 0,
                    "extra_scf_budget": 0, "extra_ionic_budget": 0,
                    "gate_seq": 0, "collect_attempts": 0, "recollect_seq": 0,
                }
                s["branch_order"].append(child_id)
            s["structures"][pos_sha] = canon
            bb = s["branches"][bid]
            bb["bader_child_id"] = child_id
            bb["bader_child_spawned"] = True
            bb["status"] = "verified"
            bb["verified_at"] = time.time()
            if bb.get("last_evidence"):
                bb["verified_evidence"] = bb["last_evidence"]
        self._store_cache_if_eligible(led.load(), bid)
        return True

    # ─────────────────── 人工控制：闸门批准与主动终止 ───────────────────

    def approve(self, project: str, run_id: str, gate_id: str, choice: str, by: str = "user",
                task_id: Optional[str] = None) -> dict[str, Any]:
        led = RunLedger(project, run_id, task_id=task_id)
        if not led.exists():
            return {"ok": False, "error": f"未找到运行账本 {project}/{run_id}"}
        st_pre = led.load()
        rec_pre = (st_pre.get("gates") or {}).get(gate_id)
        if not rec_pre:
            return {"ok": False, "error": f"未找到闸门 {gate_id}"}
        opts = [o.get("choice") for o in (rec_pre.get("options") or [])]
        if opts and choice not in opts:
            return {"ok": False, "error": f"非法 choice '{choice}'，可选: {opts}"}

        to_cancel: list[tuple[str, list[str]]] = []
        try:
            with led.edit() as s:
                live_ch = ProtocolContract.from_dict(s["contract"]).physics_fingerprint()
                if live_ch != s.get("contract_hash"):
                    raise _Rollback({"ok": False, "error": "契约已变更（物理参数哈希与账本不一致），旧闸门审批失效，请重新审核"})
                res = approve_gate_record(s, gate_id, choice, by=by, current_contract_hash=live_ch)
                if not res.get("ok"):
                    raise _Rollback(res)
                if (rec_pre.get("kind") == "non_mp_u") and choice == "approve":
                    bid = rec_pre.get("branch_id")
                    if bid in s["branches"]:
                        s["branches"][bid]["u_user_confirmed_via_gate"] = True
                s["status"] = "running"
                # 若用户在事件闸门选择 abort，且该分支仍有在跑作业号 → 记录待锁外取消
                if choice in ("abort", "reject") and rec_pre.get("branch_id") in s["branches"]:
                    bb = s["branches"][rec_pre["branch_id"]]
                    if bb.get("job_id") and bb.get("status") in ("submitted", "running"):
                        to_cancel.append((self._branch_node(s, bb), [str(bb["job_id"])]))
        except _Rollback as rb:
            return rb.payload

        for node, ids in to_cancel:
            try:
                self.backend.cancel_jobs(node, ids)
            except Exception:  # noqa: BLE001
                pass
        return res

    def abort_branches(self, project: str, run_id: str,
                       branch_ids: Optional[list[str]] = None,
                       task_id: Optional[str] = None) -> dict[str, Any]:
        """主动终止分支：在跑作业先记 failed_terminal，再在锁外调调度器取消（不留孤儿作业）。"""
        led = RunLedger(project, run_id, task_id=task_id)
        if not led.exists():
            return {"ok": False, "error": f"未找到运行账本 {project}/{run_id}"}
        cancel_groups: dict[str, list[str]] = {}
        aborted: list[str] = []
        with led.edit() as s:
            bids = list(branch_ids) if branch_ids else list(s["branch_order"])
            for bid in bids:
                b = s["branches"].get(bid)
                if not b or b.get("status") == "verified":
                    continue
                if b.get("job_id") and b.get("status") in ("submitted", "running", "submitting"):
                    cancel_groups.setdefault(self._branch_node(s, b), []).append(str(b["job_id"]))
                b["status"] = "failed_terminal"
                b["terminal_reason"] = "用户主动终止 (abort_branches)"
                aborted.append(bid)
            s["status"] = "running"

        cancelled = []
        for node, ids in cancel_groups.items():
            try:
                ok_c, msg_c = self.backend.cancel_jobs(node, ids)
            except Exception as e:  # noqa: BLE001
                ok_c, msg_c = False, str(e)
            cancelled.append({"node": node, "job_ids": ids, "ok": bool(ok_c), "detail": msg_c})
        return {"ok": True, "aborted": aborted, "cancelled": cancelled}

    # ─────────────────── 结果合成与闸门唤醒循环 ───────────────────

    def synthesize(self, project: str, run_id: str, write: bool = False,
                   write_note: bool = False, task_id: Optional[str] = None) -> dict[str, Any]:
        led = RunLedger(project, run_id, task_id=task_id)
        st = led.load()
        branches = st["branches"]
        groups: dict[str, dict[str, Any]] = {}
        equations_out: dict[str, dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []

        def _resolve_slot(bid: str, gname: str, coeff_override: Optional[float] = None):
            """解析单个分支槽位的最终能量证据：want_static 弛豫分支强制只取静态子分支。"""
            b = branches[bid]
            target = b
            if b.get("stage") == "relax" and b.get("want_static"):
                cid = b.get("static_child_id")
                if cid and cid in branches:
                    target = branches[cid]
                else:
                    return None, (bid if b.get("status") == "failed_terminal" else None), (None if b.get("status") == "failed_terminal" else bid)
            if target.get("status") in ("verified", "reused") and target.get("verified_evidence"):
                ev = target["verified_evidence"]
                e_val = ev.get("energy_ev")
                eff_coeff = float(coeff_override) if coeff_override is not None else float(target.get("coeff", b.get("coeff", 1.0)))
                row = {
                    "branch_id": target["id"], "slot_branch_id": bid, "group": gname,
                    "coeff": eff_coeff,
                    "is_reference": bool(target.get("is_reference", b.get("is_reference"))),
                    "energy_eV": e_val, "energy_source": ev.get("energy_source"),
                    "toten_eV": ev.get("toten_ev"), "sigma0_eV": ev.get("sigma0_ev"),
                    "status": target["status"], "audit_class": target.get("audit_class"),
                    "tot_mag_uB": ev.get("tot_mag"), "outcar_path": ev.get("outcar_path"),
                    "outcar_sha256": ev.get("outcar_sha256"),
                }
                pid = target.get("parent_id")
                if pid and pid in branches:
                    pev = branches[pid].get("verified_evidence") or {}
                    pmag, cmag = pev.get("tot_mag"), ev.get("tot_mag")
                    pe = pev.get("energy_ev")
                    row["relax_static_mag_shift_uB"] = (round(abs(cmag - pmag), 4)
                                                       if pmag is not None and cmag is not None else None)
                    row["relax_static_dE_eV"] = (round(abs(e_val - pe), 6)
                                                 if pe is not None and e_val is not None else None)
                if e_val is None:
                    return None, None, f"{target['id']}(energy_unparsed)"
                return row, None, None
            if target.get("status") == "failed_terminal" or b.get("status") == "failed_terminal":
                return None, target["id"], None
            return None, None, f"{target['id']}(status={target.get('status')})"

        def _common_reasons(complete: bool, contribs: list[dict[str, Any]]) -> list[str]:
            rs: list[str] = []
            if not complete:
                rs.append("槽位未全部完成核验，当前值仅部分汇总，不可作最终结论")
            if any(r.get("energy_source") != "sigma0" for r in contribs):
                rs.append("存在 energy(sigma->0) 缺失回退 TOTEN 的行")
            if any((r.get("relax_static_mag_shift_uB") or 0.0) > 1.0 for r in contribs):
                rs.append("部分位点弛豫末态与统一静态总磁矩差 >1 μB，建议核对磁构型")
            for r in contribs:
                if branches.get(r["branch_id"], {}).get("stage") == "relax" and branches.get(r["branch_id"], {}).get("want_static") is False:
                    rs.append(f"{r['branch_id']} 未派生统一静态（want_static=False），能量口径需人工注意")
                    break
            return rs

        raw_eqs = st.get("equations") or {}
        if raw_eqs:
            # 方程模式：多个形成能/对比方程共享同一母体与参考态分支，按参考化学计量族内比较 peer gap
            stoich_buckets: dict[tuple, list[tuple[str, float]]] = {}
            stoich_by_eq: dict[str, tuple] = {}
            for eq_name, terms in raw_eqs.items():
                contribs: list[dict[str, Any]] = []
                missing: list[str] = []
                failed_slots: list[str] = []
                for bid, cf in terms.items():
                    if bid not in branches:
                        missing.append(bid)
                        continue
                    row, fail_id, miss_id = _resolve_slot(bid, eq_name, coeff_override=float(cf))
                    if row is not None:
                        contribs.append(row)
                        rows.append(row)
                    elif fail_id is not None:
                        failed_slots.append(fail_id)
                    elif miss_id is not None:
                        missing.append(miss_id)
                complete = (not missing and not failed_slots and bool(contribs))
                val = round(sum(float(r["coeff"]) * float(r["energy_eV"]) for r in contribs), 8) if contribs else None
                coeff_sum = sum(float(r["coeff"]) for r in contribs)
                sig = tuple(sorted(
                    (bid, round(float(cf), 6)) for bid, cf in terms.items()
                    if float(cf) < 0 or (bid in branches and branches[bid].get("is_reference"))
                ))
                stoich_by_eq[eq_name] = sig
                if complete and val is not None and sig:
                    stoich_buckets.setdefault(sig, []).append((eq_name, val))
                equations_out[eq_name] = {
                    "group": eq_name, "kind": "equation", "mode": "equation", "terms": dict(terms),
                    "complete": complete, "partial": not complete,
                    "value_eV": val, "energy_contribution_count": len(contribs),
                    "missing_slots": missing, "failed_slots": failed_slots,
                    "min_peer_gap_eV": None, "ranking_confidence": "low",
                    "reasons": _common_reasons(complete, contribs), "rows": contribs,
                    "coeff_sum_check": round(coeff_sum, 6),
                }
            for eq_name, entry in equations_out.items():
                sig = stoich_by_eq.get(eq_name)
                peers = [v for other, v in stoich_buckets.get(sig, []) if other != eq_name] if sig else []
                min_gap = None
                if peers and entry["value_eV"] is not None:
                    min_gap = round(min(abs(float(entry["value_eV"]) - pv) for pv in peers), 8)
                entry["min_peer_gap_eV"] = min_gap
                if min_gap is not None and min_gap < 0.1:
                    entry["reasons"].append(
                        f"同化学计量族方程最小能量差 {min_gap:.4f} eV < 0.1 eV，排序在电子/磁态误差内不可靠（024 规则）"
                    )
                entry["ranking_confidence"] = "high" if (entry["complete"] and not entry["reasons"]) else "low"
            groups = dict(equations_out)
        else:
            group_names = sorted({b.get("group", "default") for b in branches.values() if not b.get("parent_id")})
            for gname in group_names:
                mode = (st.get("group_modes") or {}).get(gname, "sum")
                contribs = []
                missing = []
                failed_slots = []
                for bid in st["branch_order"]:
                    b = branches[bid]
                    if b.get("group", "default") != gname or b.get("parent_id"):
                        continue
                    row, fail_id, miss_id = _resolve_slot(bid, gname)
                    if row is not None:
                        contribs.append(row)
                        rows.append(row)
                    elif fail_id is not None:
                        failed_slots.append(fail_id)
                    elif miss_id is not None:
                        missing.append(miss_id)

                complete = (not missing and not failed_slots and bool(contribs))
                vals = [float(r["energy_eV"]) for r in contribs if r["energy_eV"] is not None]
                coeff_sum = sum(float(r["coeff"]) for r in contribs if r["energy_eV"] is not None)
                val = None
                if vals:
                    val = (sum(vals) / len(vals)) if mode == "mean" else sum(
                        float(r["coeff"]) * float(r["energy_eV"]) for r in contribs if r["energy_eV"] is not None
                    )
                    val = round(val, 8)

                peer_buckets: dict[float, list[float]] = {}
                for r in contribs:
                    if r.get("is_reference") or r["energy_eV"] is None:
                        continue
                    peer_buckets.setdefault(round(float(r["coeff"]), 6), []).append(float(r["energy_eV"]))
                gaps: list[float] = []
                for pv in peer_buckets.values():
                    for i in range(len(pv)):
                        for j in range(i + 1, len(pv)):
                            gaps.append(abs(pv[i] - pv[j]))
                min_gap = round(min(gaps), 8) if gaps else None

                reasons = _common_reasons(complete, contribs)
                if min_gap is not None and min_gap < 0.1:
                    reasons.insert(1 if not complete else 0,
                                   f"同组同系数最小能量差 {min_gap:.4f} eV < 0.1 eV，排序在电子/磁态误差内不可靠（024 规则）")

                ranking_conf = "high" if (complete and not reasons) else "low"
                groups[gname] = {
                    "group": gname, "mode": mode, "complete": complete, "partial": not complete,
                    "value_eV": val, "energy_contribution_count": len(contribs),
                    "missing_slots": missing, "failed_slots": failed_slots,
                    "min_peer_gap_eV": min_gap, "ranking_confidence": ranking_conf,
                    "reasons": reasons, "rows": contribs,
                    "coeff_sum_check": round(coeff_sum, 6),
                }

        dos_results: dict[str, dict[str, Any]] = {}
        for bid in st["branch_order"]:
            b = branches.get(bid)
            if not b or b.get("stage") != "dos":
                continue
            ev = b.get("verified_evidence") or b.get("last_evidence") or {}
            dinfo = dict(ev.get("dos") or {})
            dos_results[bid] = {
                "branch_id": bid, "parent_id": b.get("parent_id"),
                "status": b.get("status"), "audit_class": b.get("audit_class"),
                "energy_eV": ev.get("energy_ev"),
                "has_vasprun": bool(dinfo.get("has_vasprun")),
                "has_doscar": bool(dinfo.get("has_doscar")),
                "band_gap_eV": dinfo.get("band_gap_eV"),
                "cbm_eV": dinfo.get("cbm_eV"), "vbm_eV": dinfo.get("vbm_eV"),
                "is_direct": dinfo.get("is_direct"), "efermi_eV": dinfo.get("efermi_eV"),
                "tdos_png": dinfo.get("tdos_png"), "tdos_txt": dinfo.get("tdos_txt"),
                "vasprun_path": dinfo.get("vasprun_path"), "doscar_path": dinfo.get("doscar_path"),
            }

        aimd_results: dict[str, dict[str, Any]] = {}
        arr_buckets: dict[str, list[dict[str, Any]]] = {}
        for bid in st["branch_order"]:
            b = branches.get(bid)
            if not b or b.get("stage") != "aimd":
                continue
            ev = b.get("verified_evidence") or b.get("last_evidence") or {}
            ainfo = dict(ev.get("aimd") or {})
            diff_info = ev.get("diffusion") if isinstance(ev.get("diffusion"), dict) else None
            t_beg = float(b.get("aimd_temp") or 300.0)
            t_end = float(b["aimd_temp_end"]) if b.get("aimd_temp_end") is not None else t_beg
            is_const_t = abs(t_beg - t_end) < 1e-3
            aimd_results[bid] = {
                "branch_id": bid, "status": b.get("status"), "audit_class": b.get("audit_class"),
                "completed_steps": int(b.get("aimd_completed_steps") or ainfo.get("total_steps") or 0),
                "target_steps": int(b.get("aimd_steps") or ainfo.get("target_steps") or 0),
                "resumes": int(b.get("aimd_resumes") or 0),
                "mean_temp_K": ainfo.get("mean_temp_K"), "std_temp_K": ainfo.get("std_temp_K"),
                "target_temp_K": b.get("aimd_temp"), "temp_end_K": t_end,
                "is_constant_temp": is_const_t,
                "ensemble": b.get("aimd_ensemble", "nvt"),
                "potim_fs": b.get("aimd_potim", 1.0),
                "xdatcar_segments": list(b.get("aimd_xdatcar_segments") or []),
                "diffusion_species": b.get("aimd_diffusion_species"),
                "diffusion": diff_info,
            }
            if (
                is_const_t
                and b.get("status") in ("verified", "reused")
                and diff_info
                and diff_info.get("D_A2_per_ps") is not None
                and float(diff_info["D_A2_per_ps"]) > 0
                and diff_info.get("species")
            ):
                arr_buckets.setdefault(str(diff_info["species"]), []).append({
                    **diff_info,
                    "branch_id": bid,
                    "temperature_K": t_beg,
                })

        arrhenius_results: dict[str, dict[str, Any]] = {}
        if arr_buckets:
            try:
                from .diffusion import fit_arrhenius_campaign
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.diffusion import fit_arrhenius_campaign
            for sp_key, pts in sorted(arr_buckets.items()):
                if len({round(float(p["temperature_K"]), 2) for p in pts}) >= 2:
                    arrhenius_results[sp_key] = fit_arrhenius_campaign(
                        pts, species=sp_key, out_dir=(led.dir if write else None),
                    )

        bader_results: dict[str, dict[str, Any]] = {}
        for bid in st["branch_order"]:
            b = branches.get(bid)
            if not b or b.get("stage") != "bader":
                continue
            ev = b.get("verified_evidence") or b.get("last_evidence") or {}
            bi = dict(ev.get("bader") or {})
            bader_results[bid] = {
                "branch_id": bid, "parent_id": b.get("parent_id"),
                "status": b.get("status"), "audit_class": b.get("audit_class"),
                "energy_eV": ev.get("energy_ev"),
                "has_acf": bool(bi.get("has_acf")),
                "n_atoms": bi.get("n_atoms", 0),
                "total_electrons": bi.get("total_electrons"),
                "vacuum_charge": bi.get("vacuum_charge"),
                "total_dq_sum": bi.get("total_dq_sum"),
                "species_stats": bi.get("species_stats") or {},
                "bader_csv": bi.get("bader_csv"),
                "bader_json": bi.get("bader_json"),
            }

        neb_results: dict[str, dict[str, Any]] = {}
        for bid in st["branch_order"]:
            b = branches.get(bid)
            if not b or b.get("stage") != "neb":
                continue
            ev = b.get("verified_evidence") or b.get("last_evidence") or {}
            ni = dict(ev.get("neb") or {})
            neb_results[bid] = {
                "branch_id": bid, "status": b.get("status"), "audit_class": b.get("audit_class"),
                "n_images": int(b.get("neb_images") or ni.get("n_images") or 0),
                "resumes": int(b.get("ionic_resumes") or 0),
                "init_energy_eV": ni.get("init_energy_eV"),
                "final_energy_eV": ni.get("final_energy_eV"),
                "saddle_image": ni.get("saddle_image"),
                "saddle_energy_eV": ni.get("saddle_energy_eV"),
                "forward_barrier_eV": ni.get("forward_barrier_eV"),
                "reverse_barrier_eV": ni.get("reverse_barrier_eV"),
                "reaction_energy_eV": ni.get("reaction_energy_eV"),
                "max_force_eV_A": ni.get("max_force_eV_A"),
                "images": ni.get("images") or [],
                "profile_png": ni.get("profile_png"),
                "profile_txt": ni.get("profile_txt"),
            }

        failed_branches = [bid for bid, b in branches.items() if b.get("status") == "failed_terminal"]
        open_gates = [
            {k: g.get(k) for k in ("gate_id", "kind", "branch_id", "question", "options")}
            for bid in st["branch_order"] for b in [branches[bid]]
            if b.get("status") == "waiting_human" and b.get("gate_id") in st["gates"]
            for g in [st["gates"][b["gate_id"]]]
        ]
        all_done = all(b.get("status") in ("verified", "reused") for b in branches.values())
        result = {
            "project": project, "task_id": st.get("task_id"), "run_id": run_id,
            "complete": all_done and all(g["complete"] for g in groups.values()),
            "simulated": bool(st.get("simulated")),
            "contract_hash": st.get("contract_hash"),
            "contract": dict(st.get("contract") or {}),
            "verified_or_reused_count": sum(1 for b in branches.values() if b.get("status") in ("verified", "reused")),
            "failed_branches": failed_branches, "open_gates_count": len(open_gates),
            "open_gates": open_gates, "groups": groups, "equations": equations_out,
            "dos_results": dos_results, "aimd_results": aimd_results,
            "arrhenius_results": arrhenius_results,
            "bader_results": bader_results, "neb_results": neb_results,
            "rows": rows,
            "generated_at": time.time(),
        }
        if write:
            _write_reports(led.dir, result, st, write_note=write_note)
        return result

    def anomaly_packets(self, project: str, run_id: str,
                        branch_ids: Optional[list[str]] = None,
                        max_chars: int = 2500,
                        task_id: Optional[str] = None) -> dict[str, dict[str, Any]]:
        """只读构造有界异常证据包（供 wake_event.json 与宿主 LLM 诊断插座直接消费）。"""
        try:
            from .sockets import build_anomaly_packet
        except ImportError:  # pragma: no cover
            from matcalc.agent_core.sockets import build_anomaly_packet

        led = RunLedger(project, run_id, task_id=task_id)
        if not led.exists():
            return {}
        st = led.load()
        branches = st.get("branches") or {}
        if branch_ids:
            targets = [bid for bid in branch_ids if bid in branches]
        else:
            targets = [
                bid for bid in st.get("branch_order") or []
                for b in [branches.get(bid) or {}]
                if b.get("status") in ("waiting_human", "failed_terminal", "submit_failed")
                or (b.get("audit_class") and b.get("audit_class") != "ok")
            ][:8]
        out: dict[str, dict[str, Any]] = {}
        for bid in targets:
            b = branches[bid]
            tail = ""
            ev = b.get("last_evidence") or {}
            op = ev.get("outcar_path")
            if op:
                p_out = Path(op)
                p_vout = p_out.with_name("vasp.out")
                cand_log = p_vout if p_vout.is_file() else (p_out if p_out.is_file() else None)
                if cand_log is not None:
                    try:
                        tail = cand_log.read_text(encoding="utf-8", errors="replace")[-1200:]
                    except OSError:
                        tail = ""
            elif b.get("submit_error"):
                tail = str(b.get("submit_error"))[-800:]
            raw_pkt = build_anomaly_packet(b, b.get("last_findings") or [], tail_log=tail, max_chars=max_chars)
            try:
                out[bid] = json.loads(raw_pkt)
            except ValueError:
                out[bid] = {"branch_id": bid, "raw": raw_pkt[:max_chars]}
        return out

    def run_loop(self, project: str, run_id: str, poll_interval: float = 30.0,
                 max_wall_seconds: float = 86400.0,
                 task_id: Optional[str] = None) -> dict[str, Any]:
        t0 = time.monotonic()
        led = RunLedger(project, run_id, task_id=task_id)
        reason = "error"
        err_msg = None
        st: Optional[dict[str, Any]] = None
        try:
            while True:
                t_res = (
                    self.tick(project, run_id, task_id=task_id)
                    if task_id is not None
                    else self.tick(project, run_id)
                )
                if t_res.get("busy"):
                    reason = "busy"
                    break
                st = led.load()
                waiting = [b for b in st["branches"].values() if b.get("status") == "waiting_human"]
                if waiting:
                    reason = "human_gate"
                    break
                terminal_statuses = {"verified", "reused", "failed_terminal"}
                if all(b.get("status") in terminal_statuses for b in st["branches"].values()):
                    has_failed = any(b.get("status") == "failed_terminal" for b in st["branches"].values())
                    reason = "done_with_failures" if has_failed else "done"
                    break
                if time.monotonic() - t0 >= max_wall_seconds:
                    reason = "budget_walltime"
                    break
                active_subs = any(b.get("status") in ("submitted", "running", "submitting") for b in st["branches"].values())
                if not active_subs and not t_res.get("progressed"):
                    # 有工作没完成、没人工等待、没在跑作业、且本轮零推进 → 明确停滞退出
                    reason = "stalled"
                    break
                simulated = bool(st.get("simulated")) or bool(getattr(self.backend, "is_simulated", False))
                if simulated:
                    sleep_s = max(0.0, float(poll_interval))
                else:
                    # 真实集群强制最小 5 秒轮询间隔，防 SSH 风暴
                    sleep_s = max(5.0, float(poll_interval)) if poll_interval else 5.0
                if sleep_s > 0:
                    time.sleep(sleep_s)
        except Exception as e:  # noqa: BLE001 —— 任何未预期异常都必须写 wake_event.json 留痕退出
            reason = "error"
            err_msg = f"{type(e).__name__}: {e}"
            try:
                with led.edit() as s:
                    s["status"] = "error"
                    s["last_loop_error"] = err_msg
            except Exception:  # noqa: BLE001
                pass

        if reason != "busy":
            try:
                with led.edit() as s:
                    if reason in ("done", "done_with_failures"):
                        s["status"] = "done"
                    elif reason == "human_gate":
                        s["status"] = "paused_gate"
            except Exception:  # noqa: BLE001
                pass

        synth_kw: dict[str, Any] = {
            "write": (reason != "busy"),
            "write_note": (reason in ("done", "done_with_failures")),
        }
        if task_id is not None:
            synth_kw["task_id"] = task_id
        summary = self.synthesize(project, run_id, **synth_kw)
        if st is None:
            try:
                st = led.load()
            except Exception:  # noqa: BLE001
                st = {}
        tid = (st or {}).get("task_id")
        if tid and reason not in ("busy", "error"):
            try:
                update_current_pointers(
                    project, tid, current_run=run_id,
                    latest_verified_run=(run_id if summary["complete"] else None),
                )
                sync_nodes = sorted(
                    {self._branch_node(st or {}, b) for b in ((st or {}).get("branches") or {}).values()}
                    | {str((st or {}).get("node") or "master")}
                )
                for n_sync in sync_nodes:
                    self._sync_remote_task_pointer(
                        n_sync, project, tid, run_id,
                        run_id if summary["complete"] else None,
                    )
            except Exception:  # noqa: BLE001
                pass
        wake: dict[str, Any] = {
            "reason": reason, "project": project, "task_id": tid, "run_id": run_id,
            "simulated": summary["simulated"], "complete": summary["complete"],
            "gates": summary["open_gates"], "summary_groups": {
                k: {"complete": g["complete"], "value_eV": g["value_eV"],
                    "ranking_confidence": g["ranking_confidence"], "reasons": g["reasons"]}
                for k, g in summary["groups"].items()
            },
            "run_dir": str(led.dir.resolve()),
            "elapsed_seconds": round(time.monotonic() - t0, 3),
            "ts": time.time(),
        }
        if err_msg:
            wake["error"] = err_msg
        if reason in ("human_gate", "done_with_failures", "error"):
            try:
                pkt_kw: dict[str, Any] = {"max_chars": 2500}
                if task_id is not None:
                    pkt_kw["task_id"] = task_id
                wake["anomaly_packets"] = self.anomaly_packets(project, run_id, **pkt_kw)
            except Exception:  # noqa: BLE001
                wake["anomaly_packets"] = {}
        if reason != "busy":
            _atomic_write_json(led.dir / "wake_event.json", wake)
        return wake


def _write_reports(rdir: Path, summary: dict[str, Any], st: dict[str, Any], write_note: bool = False) -> None:
    rdir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(rdir / "summary.json", summary)
    # 每个分支一张「最终结果卡」：一眼看出该分支采用了哪个 attempt 或直接复用了哪份证据
    v2 = st.get("dir_layout_version", 2) == 2 or is_v2_run_dir(rdir)
    for bid, b in (st.get("branches") or {}).items():
        ev = b.get("verified_evidence") or b.get("last_evidence") or {}
        att = int(b.get("attempt") or 0)
        bdir = (rdir / "work" / bid) if v2 else (rdir / bid)
        card = {
            "branch_id": bid, "group": b.get("group"), "stage": b.get("stage"),
            "node": b.get("node") or st.get("node"),
            "status": b.get("status"), "audit_class": b.get("audit_class"),
            "adopted_attempt": (att if att > 0 and b.get("status") != "reused" else None),
            "attempts_total": att,
            "reused": bool(b.get("status") == "reused" or ev.get("reused")),
            "reused_from": ev.get("reused_from"),
            "job_id": b.get("job_id"), "energy_eV": ev.get("energy_ev"),
            "energy_source": ev.get("energy_source"),
            "outcar_path": ev.get("outcar_path"),
            "mlip_preopt": b.get("mlip_preopt_result"),
            "updated_at": time.time(),
        }
        try:
            _atomic_write_json(bdir / "branch_result.json", card)
        except OSError:
            pass

    cols = [
        "group", "branch_id", "slot_branch_id", "coeff", "is_reference", "energy_eV",
        "energy_source", "status", "audit_class", "tot_mag_uB", "relax_static_mag_shift_uB",
        "relax_static_dE_eV", "outcar_sha256", "outcar_path",
    ]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in summary["rows"]:
        w.writerow(r)
    (rdir / "comparison.csv").write_text(buf.getvalue(), encoding="utf-8-sig", newline="\n")

    manifest_files = []
    for r in summary["rows"]:
        op = r.get("outcar_path")
        if op and Path(op).is_file():
            manifest_files.append({
                "branch_id": r["branch_id"], "outcar_path": op,
                "outcar_sha256": _sha256_file(Path(op)), "recorded_sha256": r.get("outcar_sha256"),
            })
    _atomic_write_json(rdir / "manifest.json", {
        "project": summary["project"], "run_id": summary["run_id"],
        "contract": st.get("contract"), "contract_hash": summary["contract_hash"],
        "simulated": summary["simulated"], "generated_at": summary["generated_at"],
        "files": manifest_files,
    })

    lines: list[str] = [
        f"# AgentCore 计算报告：{summary['project']} / {summary['run_id']}", "",
    ]
    if summary["simulated"]:
        lines += ["> ⚠️ **本报告来自 SimulatedBackend 仿真闭环演示，所有数值均为合成数据，不是真实 DFT 结果！**", ""]
    lines += [
        f"- 契约物理指纹: `{summary['contract_hash']}`",
        f"- 全部槽位完成并核验: `{summary['complete']}`；已核验/复用分支数: {summary['verified_or_reused_count']}",
    ]
    if summary["failed_branches"]:
        lines.append(f"- 失败/终止分支: {', '.join(summary['failed_branches'])}")
    lines += ["", "## 分组结算（仅静态或指定能量供给分支入算；want_static 弛豫能量绝不混入）", ""]
    for gname, g in summary["groups"].items():
        lines.append(f"### 组 `{gname}`（{g['mode']}）")
        lines.append(f"- 完成度: `{g['complete']}` | 数值: **{g['value_eV'] if g['value_eV'] is not None else 'N/A'} eV**"
                     + ("（部分/未齐，禁止作最终结论！）" if g["partial"] else ""))
        lines.append(f"- 同组最小同系数差值: {g['min_peer_gap_eV']} eV | 排序置信度: **{g['ranking_confidence']}**")
        for rs in g["reasons"]:
            lines.append(f"- ⚠️ {rs}")
        lines.append("")
    lines += [
        "## 逐分支能量与审计", "",
        "| 组 | 分支 | 系数 | 能量(eV) | 能量来源 | 审计 | 弛豫→静态磁矩偏移(μB) | 弛豫→静态ΔE(eV) |",
        "|---|---|---:|---:|---|---|---:|---:|",
    ]
    for r in summary["rows"]:
        ms, de = r.get("relax_static_mag_shift_uB"), r.get("relax_static_dE_eV")
        lines.append(f"| {r['group']} | {r['branch_id']} | {r['coeff']:g} | {r['energy_eV']} | {r['energy_source']} | "
                     f"{r['status']}/{r['audit_class']} | {'' if ms is None else ms} | {'' if de is None else de} |")
    if summary.get("dos_results"):
        lines += [
            "", "## 态密度 / 带隙结果（DOS）", "",
            "| 分支 | 状态 | 带隙(eV) | 费米能(eV) | DOSCAR | vasprun | TDOS 图 |",
            "|---|---|---:|---:|---|---|---|",
        ]
        for bid, dr in summary["dos_results"].items():
            bg = "" if dr.get("band_gap_eV") is None else f"{dr['band_gap_eV']}"
            ef = "" if dr.get("efermi_eV") is None else f"{dr['efermi_eV']}"
            lines.append(
                f"| {bid} | {dr.get('status')}/{dr.get('audit_class')} | {bg} | {ef} | "
                f"{'✓' if dr.get('has_doscar') else '✗'} | {'✓' if dr.get('has_vasprun') else '✗'} | "
                f"{dr.get('tdos_png') or ''} |"
            )
    if summary.get("aimd_results"):
        lines += [
            "", "## 分子动力学轨迹与离子输运（AIMD）", "",
            "| 分支 | 系综 | 状态 | 步数(完成/目标) | 续算次数 | 平均温度(K) | XDATCAR 段数 | 物种 | D(cm²/s) | σ(mS/cm) | MSD R² |",
            "|---|---|---|---|---:|---:|---:|---|---:|---:|---:|",
        ]
        for bid, ar in summary["aimd_results"].items():
            mt = "" if ar.get("mean_temp_K") is None else f"{ar['mean_temp_K']}"
            diff = ar.get("diffusion") if isinstance(ar.get("diffusion"), dict) else {}
            d_txt = "" if diff.get("D_cm2_per_s") is None else f"{float(diff['D_cm2_per_s']):.3e}"
            s_txt = "" if diff.get("sigma_mS_per_cm") is None else f"{float(diff['sigma_mS_per_cm']):.4g}"
            r2_txt = "" if diff.get("fit_R2") is None else f"{float(diff['fit_R2']):.3f}"
            lines.append(
                f"| {bid} | {ar.get('ensemble')} | {ar.get('status')}/{ar.get('audit_class')} | "
                f"{ar.get('completed_steps')}/{ar.get('target_steps')} | {ar.get('resumes')} | "
                f"{mt} | {len(ar.get('xdatcar_segments') or [])} | {diff.get('species') or ''} | "
                f"{d_txt} | {s_txt} | {r2_txt} |"
            )
    if summary.get("arrhenius_results"):
        lines += [
            "", "## 多温 Arrhenius 激活能与室温电导率外推", "",
            "| 物种 | 温度点数 | Ea(eV) | D0(cm²/s) | R² | D@300K(cm²/s) | σ@300K(mS/cm) | 高置信 |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for sp, arr in summary["arrhenius_results"].items():
            if not isinstance(arr, dict) or not arr.get("ok"):
                continue
            lines.append(
                f"| {sp} | {arr.get('distinct_temps_count')} | {arr.get('Ea_eV')} | "
                f"{arr.get('D0_cm2_per_s')} | {arr.get('fit_R2')} | "
                f"{arr.get('D_extrap_cm2_per_s')} | {arr.get('sigma_extrap_mS_per_cm')} | "
                f"{'✓' if arr.get('high_confidence') else '⚠️'} |"
            )
            for w in (arr.get("warnings") or []):
                lines.append(f"- ⚠️ `{sp}`: {w}")
    if summary.get("bader_results"):
        lines += [
            "", "## Bader 电荷转移结果（Δq = ZVAL − n_Bader，正为失电子）", "",
            "| 分支 | 状态 | ACF | 原子数 | ΣΔq(e) | 物种平均净电荷 | CSV |",
            "|---|---|---|---:|---:|---|---|",
        ]
        for bid, br in summary["bader_results"].items():
            sp_txt = ", ".join(f"{el}: {st_v['mean_dq']:+.3f}" for el, st_v in (br.get("species_stats") or {}).items())
            dq_s = "" if br.get("total_dq_sum") is None else f"{br['total_dq_sum']:+.4f}"
            lines.append(
                f"| {bid} | {br.get('status')}/{br.get('audit_class')} | {'✓' if br.get('has_acf') else '✗'} | "
                f"{br.get('n_atoms', 0)} | {dq_s} | {sp_txt} | {br.get('bader_csv') or ''} |"
            )
    if summary.get("neb_results"):
        lines += [
            "", "## 迁移势垒结果（CI-NEB）", "",
            "| 分支 | 状态 | 图像数 | 续算 | 鞍点 | 正向势垒(eV) | 逆向势垒(eV) | 最大受力(eV/Å) | 剖面图 |",
            "|---|---|---:|---:|---|---:|---:|---:|---|",
        ]
        for bid, nr in summary["neb_results"].items():
            fb = "" if nr.get("forward_barrier_eV") is None else f"{nr['forward_barrier_eV']:.4f}"
            rb = "" if nr.get("reverse_barrier_eV") is None else f"{nr['reverse_barrier_eV']:.4f}"
            mf = "" if nr.get("max_force_eV_A") is None else f"{nr['max_force_eV_A']:.4f}"
            lines.append(
                f"| {bid} | {nr.get('status')}/{nr.get('audit_class')} | {nr.get('n_images')} | {nr.get('resumes')} | "
                f"{nr.get('saddle_image') or ''} | {fb} | {rb} | {mf} | {nr.get('profile_png') or ''} |"
            )
    lines += [
        "", "---",
        "知识成熟度说明：本报告为工程计算产物；长期结论须按 Vault 门禁以 `candidate` 片段进入，经人工核验后才可晋升。",
    ]
    (rdir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    if write_note and not summary["simulated"]:
        try:
            try:
                from ..vault_note import save_result_note
            except ImportError:  # pragma: no cover
                from matcalc.vault_note import save_result_note
            note_rows = [(r["branch_id"], f"{r['energy_eV']} eV ({r['status']})") for r in summary["rows"]]
            if note_rows:
                save_result_note(
                    project=st["project"], source_job=f"AgentCore:{summary['run_id']}",
                    rows=note_rows,
                    params_chain=[f"contract_hash={summary['contract_hash']}",
                                  f"ENCUT={st['contract'].get('encut')}", f"ISMEAR={st['contract'].get('ismear')}",
                                  f"U={st['contract'].get('u_map')}", f"u_source={st['contract'].get('u_source')}"],
                    extra_experience=[
                        f"组 {k}: value_eV={v['value_eV']}, ranking_confidence={v['ranking_confidence']}"
                        for k, v in summary["groups"].items()
                    ],
                )
        except Exception:  # noqa: BLE001
            pass
