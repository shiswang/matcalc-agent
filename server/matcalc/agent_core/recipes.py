"""AgentCore 科研配方编译器（Recipe Compiler）：高阶意图 → 已过审 VASP spec.json。

支持 5 类高频确定性配方：
- defect_formation : 空位 / 替位掺杂形成能（对称去重不等价位点 + 分子参考态 + equations + 可选 MLIP Top-K 粗筛）
- adsorption_sites : 表面吸附多构型筛选（保留 Selective dynamics + top/bridge/hollow 位点 + 分子参考 + equations + 可选 MLIP 预弛豫）
- dos_band         : 弛豫 → 统一静态 → 密 k 点 DOS（或独立 DOS）
- aimd_arrhenius   : 多温度 NVT/NPT AIMD 扩散批次
- convergence_test : ENCUT / KPOINTS 梯度收敛测试规格包（每点独立物理契约）

所有生成的 spec 均经 validate_spec_dict 确定性核验后才返回，绝不生成未校验参数。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
from pymatgen.core import Lattice, Structure
from pymatgen.io.vasp import Poscar
from pymatgen.symmetry.analyzer import SpacegroupAnalyzer

try:
    from ..structures import _to_vasp5_poscar
    from .contract import MP_U_VALUES
    from .engine import validate_spec_dict
    from .ledger import safe_component
    from .mlip import parse_poscar_selective_dynamics, screen_candidates
except ImportError:  # pragma: no cover
    from matcalc.structures import _to_vasp5_poscar
    from matcalc.agent_core.contract import MP_U_VALUES
    from matcalc.agent_core.engine import validate_spec_dict
    from matcalc.agent_core.ledger import safe_component
    from matcalc.agent_core.mlip import parse_poscar_selective_dynamics, screen_candidates


SUPPORTED_RECIPES = (
    "defect_formation",
    "adsorption_sites",
    "dos_band",
    "aimd_arrhenius",
    "convergence_test",
    "neb_barrier",
)

# 常见气相小分子/单原子参考态几何（笛卡尔坐标 Å，用于自动装入 15 Å 立方盒）
_MOLECULE_TEMPLATES: dict[str, tuple[list[str], list[list[float]], float]] = {
    # key -> (species, cartesian coords Å around origin, stoichiometry per 1 atom in defect equation)
    "O2": (["O", "O"], [[0.0, 0.0, -0.605], [0.0, 0.0, 0.605]], 0.5),
    "N2": (["N", "N"], [[0.0, 0.0, -0.550], [0.0, 0.0, 0.550]], 0.5),
    "H2": (["H", "H"], [[0.0, 0.0, -0.370], [0.0, 0.0, 0.370]], 0.5),
    "F2": (["F", "F"], [[0.0, 0.0, -0.710], [0.0, 0.0, 0.710]], 0.5),
    "Cl2": (["Cl", "Cl"], [[0.0, 0.0, -0.995], [0.0, 0.0, 0.995]], 0.5),
    "H2O": (["O", "H", "H"], [[0.0, 0.0, 0.0], [0.757, 0.0, 0.586], [-0.757, 0.0, 0.586]], 1.0),
    "OH": (["O", "H"], [[0.0, 0.0, 0.0], [0.0, 0.0, 0.970]], 1.0),
    "CO": (["C", "O"], [[0.0, 0.0, 0.0], [0.0, 0.0, 1.130]], 1.0),
    "CO2": (["C", "O", "O"], [[0.0, 0.0, 0.0], [0.0, 0.0, 1.160], [0.0, 0.0, -1.160]], 1.0),
    "NH3": (
        ["N", "H", "H", "H"],
        [[0.0, 0.0, 0.0], [0.94, 0.0, -0.38], [-0.47, 0.814, -0.38], [-0.47, -0.814, -0.38]],
        1.0,
    ),
}

_ELEMENT_TO_GAS_REF: dict[str, str] = {"O": "O2", "N": "N2", "H": "H2", "F": "F2", "Cl": "Cl2"}
_TRANSITION_MAG_DEFAULTS: dict[str, float] = {
    "V": 3.0, "Cr": 4.0, "Mn": 5.0, "Fe": 4.5, "Co": 3.0, "Ni": 2.0, "Cu": 1.0, "Mo": 3.0, "W": 2.0,
}


def _load_poscar_text(poscar_text: Optional[str] = None, poscar_path: Optional[str] = None) -> str:
    if poscar_text:
        return str(poscar_text)
    if poscar_path:
        return Path(poscar_path).read_text(encoding="utf-8", errors="replace")
    raise ValueError("必须提供 poscar_text 或 poscar_path")


def _structure_to_vasp5(st: Structure, sd_flags: Optional[list[list[str]]] = None) -> str:
    """标准 VASP5 分组 POSCAR；若给 sd_flags 则按分组序无损保留 Selective dynamics。"""
    if sd_flags is None:
        return _to_vasp5_poscar(st)
    order: list[str] = []
    groups: dict[str, list[int]] = {}
    for idx, site in enumerate(st):
        el = site.specie.symbol
        if el not in groups:
            order.append(el)
            groups[el] = []
        groups[el].append(idx)
    lines = [st.composition.reduced_formula, "1.0"]
    for row in st.lattice.matrix:
        lines.append(" ".join(f"{float(x):.10f}" for x in row))
    lines.append(" ".join(order))
    lines.append(" ".join(str(len(groups[el])) for el in order))
    lines.append("Selective dynamics")
    lines.append("Direct")
    for el in order:
        for idx in groups[el]:
            fc = st[idx].frac_coords
            fl = " ".join(sd_flags[idx])
            lines.append(" ".join(f"{float(x):.10f}" for x in fc) + f"  {fl}")
    return "\n".join(lines) + "\n"


def make_molecule_box_poscar(name: str, box_size: float = 15.0) -> tuple[str, float]:
    """把内置分子或单原子装入 box_size Å 立方盒，返回 (VASP5 POSCAR, 默认化学计量系数)。"""
    key = str(name).strip()
    if key in _MOLECULE_TEMPLATES:
        species, coords, coeff = _MOLECULE_TEMPLATES[key]
    else:
        # 允许单元素（如 Li / Na / Fe / Cu）放盒子中心作为孤立原子参考或吸附质
        from pymatgen.core import Element
        el = Element(key)
        species, coords, coeff = [el.symbol], [[0.0, 0.0, 0.0]], 1.0
    lat = Lattice.cubic(float(box_size))
    center = np.array([box_size / 2.0] * 3)
    st = Structure(lat, species, [center + np.array(c) for c in coords], coords_are_cartesian=True)
    return _to_vasp5_poscar(st), coeff


def default_contract_for_species(
    species: set[str],
    *,
    align_mp: bool = True,
    encut: int = 520,
    ismear: int = -5,
    sigma: float = 0.05,
    ivdw: Optional[int] = 11,
    kpoints_grid: Optional[list[int]] = None,
    ispin: Optional[int] = None,
    u_map: Optional[dict[str, float]] = None,
    u_source: Optional[str] = None,
    name: str = "recipe_mp_gga",
) -> dict[str, Any]:
    """按体系元素自动组装符合 MP 准则的确定性物理契约（非氧化物/氟化物不擅自加 U）。"""
    has_ox_fl = bool(species & {"O", "F"})
    if u_map is None:
        if align_mp and has_ox_fl:
            u_map = {el: MP_U_VALUES[el] for el in sorted(species) if el in MP_U_VALUES}
            u_source = "mp_official" if u_map else "none"
        else:
            u_map = {}
            u_source = "none"
    else:
        if u_source is None:
            u_source = "mp_official" if (align_mp and has_ox_fl and u_map) else ("advisory" if u_map else "none")

    tm_present = sorted(species & set(_TRANSITION_MAG_DEFAULTS))
    if ispin is None:
        ispin = 2 if (tm_present or "O" in species) else 1
    magmom = {el: _TRANSITION_MAG_DEFAULTS[el] for el in tm_present} if ispin == 2 and tm_present else {}

    c: dict[str, Any] = {
        "name": name, "scheme": "GGA", "align_mp": bool(align_mp),
        "encut": int(encut), "ismear": int(ismear), "sigma": float(sigma),
        "u_map": u_map, "u_source": u_source,
        "ispin": int(ispin),
    }
    if ivdw is not None:
        c["ivdw"] = int(ivdw)
    if kpoints_grid:
        c["kpoints_grid"] = [int(x) for x in kpoints_grid]
    if magmom:
        c["magmom"] = magmom
    return c


def _apply_supercell(st: Structure, supercell: Optional[list[int]]) -> Structure:
    if not supercell:
        return st.copy()
    sc = [int(x) for x in supercell]
    if len(sc) != 3 or any(x < 1 for x in sc):
        raise ValueError(f"supercell 须为 3 个正整数，收到 {supercell!r}")
    out = st.copy()
    if sc != [1, 1, 1]:
        out.make_supercell(sc)
    return out


def _inequivalent_site_indices(st: Structure, species_symbol: str, symprec: float = 0.05) -> list[tuple[int, int]]:
    """返回指定元素的对称不等价位点列表 [(代表原子索引, 简并度), ...]。"""
    try:
        sga = SpacegroupAnalyzer(st, symprec=symprec)
        symm = sga.get_symmetrized_structure()
        out: list[tuple[int, int]] = []
        for eq_indices in symm.equivalent_indices:
            rep = int(eq_indices[0])
            if st[rep].specie.symbol == species_symbol:
                out.append((rep, len(eq_indices)))
        if out:
            return out
    except Exception:  # noqa: BLE001
        pass
    # 兜底：结构无对称性或解析失败时取全部该元素位点
    return [(i, 1) for i, s in enumerate(st) if s.specie.symbol == species_symbol]


def compile_defect_formation(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 16,
    poscar_text: Optional[str] = None,
    poscar_path: Optional[str] = None,
    species: str = "O",
    substitute_with: Optional[str] = None,
    supercell: Optional[list[int]] = None,
    max_sites: Optional[int] = None,
    ref_poscar_text: Optional[str] = None,
    ref_poscar_path: Optional[str] = None,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
    mlip_engine: Optional[str] = None,
    mlip_top_k: Optional[int] = None,
    mlip_fmax: float = 0.03,
    mlip_steps: int = 200,
    mlip_python: Optional[str] = None,
    mlip_runner: Optional[Callable[..., dict[str, Any]]] = None,
    branch_mlip_preopt: bool = False,
) -> dict[str, Any]:
    """编译空位或替位缺陷形成能计算规格（含共享母体、分子参考态、equations 及可选 MLIP 粗筛）。"""
    raw = _load_poscar_text(poscar_text, poscar_path)
    base_st = _apply_supercell(Poscar.from_str(raw).structure, supercell)
    target_el = str(species).strip()
    sub_el = str(substitute_with).strip() if substitute_with else None
    eq_sites = _inequivalent_site_indices(base_st, target_el)
    if not eq_sites:
        raise ValueError(f"母体结构中不存在元素 {target_el!r}")
    if max_sites is not None and max_sites > 0:
        eq_sites = eq_sites[: int(max_sites)]

    candidates: list[dict[str, Any]] = []
    for k, (idx, mult) in enumerate(eq_sites, start=1):
        st_def = base_st.copy()
        if sub_el:
            st_def.replace(idx, sub_el)
            bid = safe_component(f"sub_{target_el}_to_{sub_el}_s{k:02d}", "branch_id")
        else:
            st_def.remove_sites([idx])
            bid = safe_component(f"vac_{target_el}_s{k:02d}", "branch_id")
        candidates.append({
            "id": bid, "site_index": idx, "multiplicity": mult,
            "poscar_text": _to_vasp5_poscar(st_def),
        })

    mlip_report: Optional[dict[str, Any]] = None
    if mlip_engine:
        mlip_report = screen_candidates(
            candidates, engine=mlip_engine, fmax=mlip_fmax, steps=mlip_steps,
            top_k=mlip_top_k, python_exe=mlip_python, runner=mlip_runner,
        )
        chosen = mlip_report["selected"] if mlip_report["selected"] else candidates
    else:
        chosen = candidates

    all_sp = {s.specie.symbol for s in base_st}
    if sub_el:
        all_sp.add(sub_el)

    contract = default_contract_for_species(all_sp, name=f"recipe_{'sub' if sub_el else 'vac'}_{target_el}")
    if contract_overrides:
        contract.update(contract_overrides)

    # 构造参考态分支
    ref_branches: list[dict[str, Any]] = []
    ref_terms: dict[str, float] = {}
    if ref_poscar_text or ref_poscar_path:
        r_text = _load_poscar_text(ref_poscar_text, ref_poscar_path)
        ref_id = safe_component(f"ref_{target_el}", "branch_id")
        ref_branches.append({
            "id": ref_id, "group": "references", "stage": "static", "want_static": False,
            "coeff": 1.0, "is_reference": True, "poscar_text": r_text,
        })
        ref_terms[ref_id] = 1.0
    elif target_el in _ELEMENT_TO_GAS_REF:
        gas = _ELEMENT_TO_GAS_REF[target_el]
        r_pos, r_coeff = make_molecule_box_poscar(gas)
        ref_id = safe_component(f"{gas}_ref", "branch_id")
        ref_branches.append({
            "id": ref_id, "group": "references", "stage": "static", "want_static": False,
            "coeff": r_coeff, "is_reference": True, "reference_mode": "molecule",
            "poscar_text": r_pos,
        })
        ref_terms[ref_id] = r_coeff

    if sub_el and sub_el in _ELEMENT_TO_GAS_REF:
        gas_sub = _ELEMENT_TO_GAS_REF[sub_el]
        r_pos_s, r_coeff_s = make_molecule_box_poscar(gas_sub)
        ref_sub_id = safe_component(f"{gas_sub}_sub_ref", "branch_id")
        ref_branches.append({
            "id": ref_sub_id, "group": "references", "stage": "static", "want_static": False,
            "coeff": -r_coeff_s, "is_reference": True, "reference_mode": "molecule",
            "poscar_text": r_pos_s,
        })
        ref_terms[ref_sub_id] = -r_coeff_s

    branches: list[dict[str, Any]] = [
        {
            "id": "parent", "group": "parent", "stage": "relax", "want_static": True,
            "coeff": -1.0, "poscar_text": _to_vasp5_poscar(base_st),
        },
        *ref_branches,
    ]
    equations: dict[str, dict[str, float]] = {}
    for ch in chosen:
        bid = ch["id"]
        br: dict[str, Any] = {
            "id": bid, "group": "defects", "stage": "relax", "want_static": True,
            "coeff": 1.0, "poscar_text": ch["poscar_text"],
        }
        if branch_mlip_preopt:
            br["mlip_preopt"] = True
        branches.append(br)
        eq_terms = {bid: 1.0, "parent": -1.0, **ref_terms}
        equations[safe_component(f"Ef_{bid}", "equation")] = eq_terms

    tid = safe_component(task_id or f"{'sub' if sub_el else 'vac'}_{target_el}", "task_id")
    spec: dict[str, Any] = {
        "project": safe_component(project, "project"),
        "task_id": tid,
        "label": f"recipe_defect_{target_el}",
        "node": str(node),
        "ppn": int(ppn),
        "auto_submit": bool(auto_submit),
        "contract": contract,
        "branches": branches,
        "equations": equations,
        "recipe_meta": {
            "recipe": "defect_formation",
            "target_species": target_el,
            "substitute_with": sub_el,
            "total_inequivalent_sites": len(eq_sites),
            "selected_sites": len(chosen),
            "mlip_screen": (
                {k: v for k, v in mlip_report.items() if k not in ("selected", "dropped", "ranked")}
                if mlip_report else None
            ),
        },
    }
    if run_id:
        spec["run_id"] = safe_component(run_id, "run_id")
    val = validate_spec_dict(spec)
    return {"ok": not val["errors"], "spec": spec, "validation": val, "mlip_screen": mlip_report}


def _find_surface_adsorption_xy(st: Structure, top_tol_A: float = 0.8, min_dist_A: float = 1.6,
                                max_sites: int = 12) -> list[tuple[str, np.ndarray, float]]:
    """从 slab 顶层原子确定性生成 top / bridge / hollow 候选吸附坐标（笛卡尔 Å）。"""
    cart = st.cart_coords
    zs = cart[:, 2]
    z_max = float(zs.max())
    top_idx = [i for i, z in enumerate(zs) if (z_max - float(z)) <= top_tol_A]
    if not top_idx:
        top_idx = [int(np.argmax(zs))]

    raw_cands: list[tuple[str, np.ndarray, float]] = []
    # 1. top sites
    for i in top_idx:
        raw_cands.append((f"top_{st[i].specie.symbol}", cart[i].copy(), float(cart[i, 2])))
    # 2. bridge sites (nearest neighbor pairs on top layer)
    lat = st.lattice
    for a_pos, i in enumerate(top_idx):
        for j in top_idx[a_pos + 1:]:
            d, img = st[i].distance_and_image(st[j])
            if 1.2 <= d <= 4.2:
                p_i = st[i].coords
                p_j = st[j].coords + lat.get_cartesian_coords(img)
                mid = 0.5 * (p_i + p_j)
                raw_cands.append(("bridge", mid, max(float(p_i[2]), float(p_j[2]))))
    # 3. hollow sites (triplets of close top atoms)
    if len(top_idx) >= 3:
        for a_pos, i in enumerate(top_idx[:8]):
            for b_pos, j in enumerate(top_idx[a_pos + 1:8], start=a_pos + 1):
                dij, img_ij = st[i].distance_and_image(st[j])
                if not (1.2 <= dij <= 4.2):
                    continue
                for k in top_idx[b_pos + 1:8]:
                    dik, img_ik = st[i].distance_and_image(st[k])
                    if not (1.2 <= dik <= 4.2):
                        continue
                    p_i = st[i].coords
                    p_j = st[j].coords + lat.get_cartesian_coords(img_ij)
                    p_k = st[k].coords + lat.get_cartesian_coords(img_ik)
                    if float(np.linalg.norm(p_j - p_k)) <= 4.5:
                        cen = (p_i + p_j + p_k) / 3.0
                        raw_cands.append(("hollow", cen, max(float(p_i[2]), float(p_j[2]), float(p_k[2]))))

    # 周期性 xy 最小镜像去重
    selected: list[tuple[str, np.ndarray, float]] = []
    kept_frac: list[np.ndarray] = []
    for label, pos, zref in raw_cands:
        fc = lat.get_fractional_coords(pos) % 1.0
        too_close = False
        for pf in kept_frac:
            df = fc - pf
            df -= np.round(df)
            df[2] = 0.0
            d_xy = float(np.linalg.norm(lat.get_cartesian_coords(df)))
            if d_xy < min_dist_A:
                too_close = True
                break
        if not too_close:
            kept_frac.append(fc)
            selected.append((label, lat.get_cartesian_coords(fc), zref))
            if len(selected) >= max_sites:
                break
    return selected


def compile_adsorption_sites(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 16,
    slab_poscar_text: Optional[str] = None,
    slab_poscar_path: Optional[str] = None,
    adsorbate: str = "H2O",
    adsorbate_poscar_text: Optional[str] = None,
    adsorbate_poscar_path: Optional[str] = None,
    height_A: float = 2.0,
    max_sites: int = 8,
    min_site_dist_A: float = 1.6,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
    mlip_engine: Optional[str] = None,
    mlip_top_k: Optional[int] = None,
    mlip_fmax: float = 0.03,
    mlip_steps: int = 250,
    mlip_python: Optional[str] = None,
    mlip_runner: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """编译表面多吸附位点形成能规格（自动保留 slab Selective dynamics，可选 MLIP Top-K 预筛）。"""
    raw_slab = _load_poscar_text(slab_poscar_text, slab_poscar_path)
    slab_st = Poscar.from_str(raw_slab).structure
    slab_sd = parse_poscar_selective_dynamics(raw_slab)

    if adsorbate_poscar_text or adsorbate_poscar_path:
        ads_ref_poscar = _load_poscar_text(adsorbate_poscar_text, adsorbate_poscar_path)
        ads_st = Poscar.from_str(ads_ref_poscar).structure
        ads_species = [s.specie.symbol for s in ads_st]
        ads_cart = ads_st.cart_coords - ads_st.cart_coords.mean(axis=0)
        ads_tag = safe_component(ads_st.composition.reduced_formula, "branch_id")
    else:
        ads_ref_poscar, _ = make_molecule_box_poscar(adsorbate)
        ads_st = Poscar.from_str(ads_ref_poscar).structure
        ads_species = [s.specie.symbol for s in ads_st]
        ads_cart = ads_st.cart_coords - ads_st.cart_coords.mean(axis=0)
        ads_tag = safe_component(str(adsorbate), "branch_id")

    # 吸附质最低原子移到 z=0，再抬高 height_A
    ads_cart = ads_cart.copy()
    ads_cart[:, 2] -= float(ads_cart[:, 2].min())

    sites = _find_surface_adsorption_xy(slab_st, min_dist_A=min_site_dist_A, max_sites=max_sites)
    candidates: list[dict[str, Any]] = []
    for k, (kind_lbl, pos, zref) in enumerate(sites, start=1):
        comb = slab_st.copy()
        comb_sd = [list(x) for x in slab_sd] if slab_sd is not None else None
        anchor = np.array([pos[0], pos[1], zref + float(height_A)])
        for sp, rel in zip(ads_species, ads_cart):
            comb.append(sp, anchor + rel, coords_are_cartesian=True)
            if comb_sd is not None:
                comb_sd.append(["T", "T", "T"])
        bid = safe_component(f"ads_{ads_tag}_{kind_lbl}_{k:02d}", "branch_id")
        candidates.append({
            "id": bid, "site_kind": kind_lbl,
            "poscar_text": _structure_to_vasp5(comb, sd_flags=comb_sd),
        })

    mlip_report: Optional[dict[str, Any]] = None
    if mlip_engine:
        mlip_report = screen_candidates(
            candidates, engine=mlip_engine, fmax=mlip_fmax, steps=mlip_steps,
            top_k=mlip_top_k, relax_cell=False, python_exe=mlip_python, runner=mlip_runner,
        )
        chosen = mlip_report["selected"] if mlip_report["selected"] else candidates
    else:
        chosen = candidates

    all_sp = {s.specie.symbol for s in slab_st} | set(ads_species)
    contract = default_contract_for_species(all_sp, ismear=0, sigma=0.05, kpoints_grid=[3, 3, 1], name=f"recipe_ads_{ads_tag}")
    if contract_overrides:
        contract.update(contract_overrides)

    ads_ref_id = safe_component(f"{ads_tag}_ref", "branch_id")
    branches: list[dict[str, Any]] = [
        {
            "id": "slab", "group": "slab", "stage": "relax", "want_static": True,
            "coeff": -1.0, "poscar_text": _structure_to_vasp5(slab_st, sd_flags=slab_sd),
        },
        {
            "id": ads_ref_id, "group": "references", "stage": "static", "want_static": False,
            "coeff": -1.0, "is_reference": True, "reference_mode": "molecule",
            "poscar_text": ads_ref_poscar,
        },
    ]
    equations: dict[str, dict[str, float]] = {}
    for ch in chosen:
        bid = ch["id"]
        branches.append({
            "id": bid, "group": "adsorption", "stage": "relax", "want_static": True,
            "coeff": 1.0, "poscar_text": ch["poscar_text"],
        })
        equations[safe_component(f"Eads_{bid}", "equation")] = {bid: 1.0, "slab": -1.0, ads_ref_id: -1.0}

    tid = safe_component(task_id or f"ads_{ads_tag}", "task_id")
    spec: dict[str, Any] = {
        "project": safe_component(project, "project"),
        "task_id": tid,
        "label": f"recipe_ads_{ads_tag}",
        "node": str(node),
        "ppn": int(ppn),
        "auto_submit": bool(auto_submit),
        "contract": contract,
        "branches": branches,
        "equations": equations,
        "recipe_meta": {
            "recipe": "adsorption_sites",
            "adsorbate": ads_tag,
            "height_A": float(height_A),
            "slab_has_selective_dynamics": slab_sd is not None,
            "total_candidates": len(candidates),
            "selected_sites": len(chosen),
            "mlip_screen": (
                {k: v for k, v in mlip_report.items() if k not in ("selected", "dropped", "ranked")}
                if mlip_report else None
            ),
        },
    }
    if run_id:
        spec["run_id"] = safe_component(run_id, "run_id")
    val = validate_spec_dict(spec)
    return {"ok": not val["errors"], "spec": spec, "validation": val, "mlip_screen": mlip_report}


def compile_dos_band(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 16,
    poscar_text: Optional[str] = None,
    poscar_path: Optional[str] = None,
    dos_kpoints_grid: Optional[list[int]] = None,
    nedos: int = 2000,
    skip_relax: bool = False,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
    mlip_preopt: bool = False,
) -> dict[str, Any]:
    """编译弛豫→统一静态→密 k 点 DOS（或独立 DOS）规格。"""
    raw = _load_poscar_text(poscar_text, poscar_path)
    st = Poscar.from_str(raw).structure
    formula = safe_component(st.composition.reduced_formula, "branch_id")
    all_sp = {s.specie.symbol for s in st}
    contract = default_contract_for_species(all_sp, name=f"recipe_dos_{formula}")
    if contract_overrides:
        contract.update(contract_overrides)

    if skip_relax:
        br: dict[str, Any] = {
            "id": f"{formula}_dos", "group": formula, "stage": "dos",
            "dos_kpoints_grid": dos_kpoints_grid or [6, 6, 6], "nedos": int(nedos),
            "poscar_text": _to_vasp5_poscar(st),
        }
    else:
        br = {
            "id": formula, "group": formula, "stage": "relax", "want_static": True,
            "want_dos": True, "dos_kpoints_grid": dos_kpoints_grid or [6, 6, 6], "nedos": int(nedos),
            "poscar_text": _to_vasp5_poscar(st),
        }
        if mlip_preopt:
            br["mlip_preopt"] = True

    spec: dict[str, Any] = {
        "project": safe_component(project, "project"),
        "task_id": safe_component(task_id or f"dos_{formula}", "task_id"),
        "label": f"recipe_dos_{formula}",
        "node": str(node),
        "ppn": int(ppn),
        "auto_submit": bool(auto_submit),
        "contract": contract,
        "branches": [br],
        "recipe_meta": {"recipe": "dos_band", "skip_relax": bool(skip_relax)},
    }
    if run_id:
        spec["run_id"] = safe_component(run_id, "run_id")
    val = validate_spec_dict(spec)
    return {"ok": not val["errors"], "spec": spec, "validation": val}


def compile_aimd_arrhenius(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 16,
    poscar_text: Optional[str] = None,
    poscar_path: Optional[str] = None,
    temps: Optional[list[float]] = None,
    steps: int = 2000,
    potim: Optional[float] = None,
    ensemble: str = "nvt",
    supercell: Optional[list[int]] = None,
    mobile_species: Optional[str] = None,
    melt_temp_K: Optional[float] = None,
    melt_steps: int = 1000,
    quench_steps: int = 1000,
    equil_temp_K: Optional[float] = None,
    equil_steps: int = 500,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """编译多温度 NVT/NPT AIMD 批次规格（支持自动离子扩散追踪与可选熔融-淬火-平衡前序 DAG）。"""
    raw = _load_poscar_text(poscar_text, poscar_path)
    st = _apply_supercell(Poscar.from_str(raw).structure, supercell)
    formula = safe_component(st.composition.reduced_formula, "branch_id")
    all_sp = {s.specie.symbol for s in st}
    t_list = [float(t) for t in (temps or [600.0, 800.0, 1000.0, 1200.0])]
    eff_potim = float(potim) if potim is not None else (0.5 if "H" in all_sp else 1.0)
    ens = str(ensemble).lower()

    eff_mobile: Optional[str] = None
    if mobile_species is not None:
        eff_mobile = str(mobile_species).strip() or None
    else:
        common_carriers = [el for el in ("Li", "Na", "K", "Ag", "H") if el in all_sp]
        if len(common_carriers) == 1:
            eff_mobile = common_carriers[0]

    contract = default_contract_for_species(
        all_sp, align_mp=False, encut=450, ismear=0, sigma=0.05,
        kpoints_grid=[1, 1, 1], ispin=1, name=f"recipe_aimd_{formula}",
    )
    if contract_overrides:
        contract.update(contract_overrides)

    pos_v5 = _to_vasp5_poscar(st)
    branches: list[dict[str, Any]] = []
    prod_poscar_from: Optional[str] = None
    if melt_temp_K is not None:
        t_melt = float(melt_temp_K)
        t_q_end = float(equil_temp_K) if equil_temp_K is not None else min(t_list)
        branches.append({
            "id": "aimd_melt", "group": "prep_melt_quench", "stage": "aimd",
            "aimd_steps": int(melt_steps), "aimd_temp": t_melt,
            "aimd_potim": eff_potim, "aimd_ensemble": ens,
            "poscar_text": pos_v5,
        })
        branches.append({
            "id": "aimd_quench", "group": "prep_melt_quench", "stage": "aimd",
            "aimd_steps": int(quench_steps), "aimd_temp": t_melt, "aimd_temp_end": t_q_end,
            "aimd_potim": eff_potim, "aimd_ensemble": ens,
            "poscar_from": "aimd_melt", "inherit_velocities": True,
        })
        prod_poscar_from = "aimd_quench"
        if int(equil_steps) > 0:
            branches.append({
                "id": "aimd_equil", "group": "prep_melt_quench", "stage": "aimd",
                "aimd_steps": int(equil_steps), "aimd_temp": t_q_end,
                "aimd_potim": eff_potim, "aimd_ensemble": ens,
                "poscar_from": "aimd_quench", "inherit_velocities": True,
            })
            prod_poscar_from = "aimd_equil"

    for t_val in t_list:
        t_lbl = str(int(round(t_val))) if abs(t_val - round(t_val)) < 1e-6 else str(t_val).replace(".", "p")
        br: dict[str, Any] = {
            "id": safe_component(f"aimd_{t_lbl}K", "branch_id"),
            "group": f"aimd_{t_lbl}K",
            "stage": "aimd",
            "aimd_steps": int(steps),
            "aimd_temp": float(t_val),
            "aimd_potim": eff_potim,
            "aimd_ensemble": ens,
        }
        if prod_poscar_from:
            br["poscar_from"] = prod_poscar_from
        else:
            br["poscar_text"] = pos_v5
        if eff_mobile:
            br["aimd_diffusion_species"] = eff_mobile
        branches.append(br)

    spec: dict[str, Any] = {
        "project": safe_component(project, "project"),
        "task_id": safe_component(task_id or f"aimd_{formula}", "task_id"),
        "label": f"recipe_aimd_{formula}",
        "node": str(node),
        "ppn": int(ppn),
        "auto_submit": bool(auto_submit),
        "contract": contract,
        "branches": branches,
        "recipe_meta": {
            "recipe": "aimd_arrhenius", "temps_K": t_list, "steps": int(steps),
            "potim_fs": eff_potim, "ensemble": ens,
            "mobile_species": eff_mobile,
            "melt_quench": bool(melt_temp_K is not None),
        },
    }
    if run_id:
        spec["run_id"] = safe_component(run_id, "run_id")
    val = validate_spec_dict(spec)
    return {"ok": not val["errors"], "spec": spec, "validation": val}


def compile_convergence_test(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 16,
    poscar_text: Optional[str] = None,
    poscar_path: Optional[str] = None,
    encuts: Optional[list[int]] = None,
    kgrids: Optional[list[list[int]]] = None,
    task_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """编译 ENCUT / KPOINTS 梯度收敛性测试规格包（每点独立物理指纹，严格禁止混算）。"""
    raw = _load_poscar_text(poscar_text, poscar_path)
    st = Poscar.from_str(raw).structure
    pos_v5 = _to_vasp5_poscar(st)
    formula = safe_component(st.composition.reduced_formula, "branch_id")
    all_sp = {s.specie.symbol for s in st}

    enc_list = [int(e) for e in encuts] if encuts else ([400, 450, 500, 520, 550, 600] if not kgrids else [520])
    k_list = [[int(x) for x in kg] for kg in kgrids] if kgrids else ([[3, 3, 3]] if encuts else [[2, 2, 2], [3, 3, 3], [4, 4, 4]])
    # 若同时给两组则分别扫描：先固定默认 k 扫 ENCUT，再固定最高/中间 ENCUT 扫 k
    points: list[tuple[str, int, list[int]]] = []
    if encuts and kgrids:
        base_k = k_list[0]
        base_e = enc_list[-1]
        for e in enc_list:
            points.append((f"encut_{e}", e, base_k))
        for kg in k_list:
            tag = f"k_{kg[0]}x{kg[1]}x{kg[2]}"
            if not (kg == base_k and base_e in enc_list):
                points.append((tag, base_e, kg))
    elif kgrids:
        e0 = enc_list[0]
        for kg in k_list:
            points.append((f"k_{kg[0]}x{kg[1]}x{kg[2]}", e0, kg))
    else:
        k0 = k_list[0]
        for e in enc_list:
            points.append((f"encut_{e}", e, k0))

    specs: list[dict[str, Any]] = []
    all_ok = True
    for tag, enc, kg in points:
        c = default_contract_for_species(
            all_sp, align_mp=False, encut=enc, kpoints_grid=kg, name=f"conv_{formula}_{tag}",
        )
        if contract_overrides:
            c.update(contract_overrides)
            c["encut"] = enc
            c["kpoints_grid"] = kg
        rid = safe_component(tag, "run_id")
        sp = {
            "project": safe_component(project, "project"),
            "task_id": safe_component(task_id or f"conv_{formula}", "task_id"),
            "run_id": rid,
            "label": tag,
            "node": str(node),
            "ppn": int(ppn),
            "auto_submit": bool(auto_submit),
            "contract": c,
            "branches": [{"id": f"{formula}_{tag}", "group": "conv", "stage": "static", "poscar_text": pos_v5}],
            "recipe_meta": {"recipe": "convergence_test", "point": tag, "encut": enc, "kpoints_grid": kg},
        }
        val = validate_spec_dict(sp)
        if val["errors"]:
            all_ok = False
        specs.append({"tag": tag, "encut": enc, "kpoints_grid": kg, "contract_hash": val["contract_hash"],
                      "ok": not val["errors"], "errors": val["errors"], "warnings": val["warnings"], "spec": sp})
    return {
        "ok": all_ok,
        "recipe": "convergence_test",
        "count": len(specs),
        "specs": specs,
    }


def compile_neb_barrier(
    *,
    project: str,
    node: str = "hzw",
    ppn: int = 15,
    poscar_text: Optional[str] = None,
    poscar_path: Optional[str] = None,
    final_poscar_text: Optional[str] = None,
    final_poscar_path: Optional[str] = None,
    images: int = 5,
    method: str = "linear",
    ci: bool = True,
    ediffg: float = -0.05,
    include_endpoints: bool = True,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    auto_submit: bool = False,
    contract_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """编译 CI-NEB 迁移势垒规格（自动校验端点一致性、对齐 ppn 为 images 整数倍，可选关联端点静态参考）。"""
    raw_i = _load_poscar_text(poscar_text, poscar_path)
    raw_f = _load_poscar_text(final_poscar_text, final_poscar_path)
    st_i = Poscar.from_str(raw_i).structure
    sd_i = parse_poscar_selective_dynamics(raw_i)
    st_f = Poscar.from_str(raw_f).structure
    sd_f = parse_poscar_selective_dynamics(raw_f)
    pos_i = _structure_to_vasp5(st_i, sd_flags=sd_i)
    pos_f = _structure_to_vasp5(st_f, sd_flags=sd_f)

    n_img = max(1, int(images))
    eff_ppn = max(n_img, (max(1, int(ppn)) // n_img) * n_img)
    all_sp = {s.specie.symbol for s in st_i}
    formula = safe_component(st_i.composition.reduced_formula, "branch_id")
    contract = default_contract_for_species(
        all_sp, align_mp=False, encut=450, ismear=0, sigma=0.05,
        kpoints_grid=[1, 1, 1], name=f"recipe_neb_{formula}",
    )
    if contract_overrides:
        contract.update(contract_overrides)

    branches: list[dict[str, Any]] = []
    neb_br: dict[str, Any] = {
        "id": f"neb_{formula}", "group": "neb", "stage": "neb",
        "neb_images": n_img, "neb_method": str(method).lower(),
        "neb_ci": bool(ci), "neb_ediffg": float(ediffg),
        "poscar_text": pos_i, "neb_final_poscar": pos_f,
    }
    if include_endpoints:
        branches.append({"id": "ep_init", "group": "endpoints", "stage": "static", "coeff": -1.0, "poscar_text": pos_i})
        branches.append({"id": "ep_final", "group": "endpoints", "stage": "static", "coeff": 1.0, "poscar_text": pos_f})
        neb_br["neb_init_branch"] = "ep_init"
        neb_br["neb_final_branch"] = "ep_final"
    branches.append(neb_br)

    spec: dict[str, Any] = {
        "project": safe_component(project, "project"),
        "task_id": safe_component(task_id or f"neb_{formula}", "task_id"),
        "label": f"recipe_neb_{formula}_{n_img}img",
        "node": str(node),
        "ppn": eff_ppn,
        "auto_submit": bool(auto_submit),
        "contract": contract,
        "branches": branches,
        "recipe_meta": {"recipe": "neb_barrier", "images": n_img, "method": str(method).lower(), "ci": bool(ci)},
    }
    if run_id:
        spec["run_id"] = safe_component(run_id, "run_id")
    val = validate_spec_dict(spec)
    return {"ok": not val["errors"], "spec": spec, "validation": val}


def compile_recipe(kind: str, **kwargs: Any) -> dict[str, Any]:
    k = str(kind or "").strip().lower()
    dispatch = {
        "defect_formation": compile_defect_formation,
        "adsorption_sites": compile_adsorption_sites,
        "dos_band": compile_dos_band,
        "aimd_arrhenius": compile_aimd_arrhenius,
        "convergence_test": compile_convergence_test,
        "neb_barrier": compile_neb_barrier,
    }
    if k not in dispatch:
        raise ValueError(f"不支持的配方类型 {kind!r}，可选: {', '.join(SUPPORTED_RECIPES)}")
    return dispatch[k](**kwargs)
