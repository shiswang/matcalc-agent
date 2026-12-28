"""ProtocolContract：计算物理参数与 MP 准则的唯一声明处。

- 一切影响能量可比性的物理参数都是本 dataclass 的一等字段，进入 physics_fingerprint；
- extra_incar 只允许纯迭代求解器白名单键（ALLOWED_SOLVER_TAGS），物理键连塞都塞不进来；
- LDAU/LDAUL/LDAUU/LDAUJ 只允许由 u_vectors(species_order) 生成，长度恒等于物种数；
- MP 准则：对接 MP（align_mp）时必须把该体系适用的全部 MP 过渡金属 U 给齐给准。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Optional

try:
    from .types import Finding, make_finding
except ImportError:  # pragma: no cover
    from matcalc.agent_core.types import Finding, make_finding

# docs/赝势与U值准则.md §2.1（Materials Project 官方 U，仅 d 轨道，氧化物/氟化物）
MP_U_VALUES: dict[str, float] = {
    "Co": 3.32, "Cr": 3.70, "Fe": 5.30, "Mn": 3.90,
    "Mo": 4.38, "Ni": 6.20, "V": 3.25, "W": 6.20,
}

# docs/赝势与U值准则.md §1.2（元素 → POTCAR 目录名，非裸元素符号）
MP_POTCAR_MAP: dict[str, str] = {
    "Li": "Li_sv", "Na": "Na_pv", "K": "K_sv",
    "Rb": "Rb_sv", "Cs": "Cs_sv", "Be": "Be_sv",
    "Mg": "Mg_pv", "Ca": "Ca_sv", "Sr": "Sr_sv",
    "Ba": "Ba_sv", "Sc": "Sc_sv", "Y": "Y_sv",
    "Ti": "Ti_pv", "Zr": "Zr_sv", "Hf": "Hf_pv",
    "V": "V_pv", "Nb": "Nb_pv", "Ta": "Ta_pv",
    "Cr": "Cr_pv", "Mo": "Mo_pv", "W": "W_pv",
    "Mn": "Mn_pv", "Fe": "Fe_pv", "Co": "Co",
    "Ni": "Ni_pv", "Cu": "Cu_pv", "Zn": "Zn",
    "Ru": "Ru_pv", "Rh": "Rh_pv", "Pd": "Pd",
    "Os": "Os_pv", "Al": "Al", "Ga": "Ga_d",
    "Ge": "Ge_d", "In": "In_d", "Sn": "Sn_d",
    "Tl": "Tl_d", "Pb": "Pb_d", "Bi": "Bi",
    "Ce": "Ce", "Pr": "Pr_3", "Nd": "Nd_3",
    "Pm": "Pm_3", "Sm": "Sm_3", "Eu": "Eu",
    "Gd": "Gd", "Tb": "Tb_3", "Dy": "Dy_3",
    "Ho": "Ho_3", "Er": "Er_3", "Tm": "Tm_3",
    "Yb": "Yb_3", "Lu": "Lu_3", "La": "La",
    "H": "H", "B": "B", "C": "C", "N": "N", "O": "O", "F": "F",
    "Si": "Si", "P": "P", "S": "S", "Cl": "Cl",
}

# docs/赝势与U值准则.md §1.4 & pymatgen MPScanRelaxSet：r2SCAN (PBE PAW v54) 差异映射
MP_R2SCAN_POTCAR_MAP: dict[str, str] = {
    **MP_POTCAR_MAP,
    "W": "W_sv",
    "Po": "Po_d",
    "Fr": "Fr_sv",
    "Ra": "Ra_sv",
    "Rn": "Rn",
    "At": "At",
    "Am": "Am",
    "Cm": "Cm",
    "Cf": "Cf",
}

# Materials Project 官方倒空间体积密度标准（Å⁻³，对照 pymatgen MPRelaxSet/MPStaticSet/MPDOS）
MP_STAGE_RECIPROCAL_DENSITY: dict[str, float] = {
    "relax": 64.0,
    "static": 100.0,
    "bader": 100.0,
    "dos": 200.0,
    "neb": 64.0,
}

KPOINTS_MODES = {"auto", "mp", "density"}

F_ELEMENTS = {
    "La", "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb", "Lu",
    "Ac", "Th", "Pa", "U", "Np", "Pu", "Am", "Cm",
}

U_SOURCES = {"none", "mp_official", "advisory", "user_confirmed"}

# extra_incar 与 INCAR overrides 共同的白名单：只含纯迭代求解器旋钮（不含 EDIFFG —— 它改变弛豫几何终点）
ALLOWED_SOLVER_TAGS = {
    "NELM", "NELMIN", "NELMDL", "ALGO", "AMIX", "BMIX", "AMIX_MAG", "BMIX_MAG",
    "POTIM", "NCORE", "NSIM", "MAXMIX",
}

PHYSICS_LOCKED_TAGS = {
    "LDAU", "LDAUL", "LDAUU", "LDAUJ", "LDAUTYPE", "LMAXMIX",
    "ENCUT", "ISMEAR", "SIGMA", "IVDW", "EDIFF", "EDIFFG", "ISPIN", "MAGMOM",
    "NSW", "IBRION", "ISIF", "ICHARG", "ISTART", "LWAVE", "LCHARG", "SYSTEM",
    "LHFCALC", "AEXX", "METAGGA", "GGA", "LASPH", "NUPDOWN", "VOSKOWN",
}


def validate_solver_value(key: str, value: Any) -> Any:
    """校验纯求解器键的值：拒绝换行/分号/注释符注入与越界值；返回规范化数值/枚举字符串。"""
    k = str(key).upper()
    if k not in ALLOWED_SOLVER_TAGS:
        raise ValueError(f"{key} 不在纯求解器参数白名单内")
    if k == "ALGO":
        s = str(value).strip()
        if not re.fullmatch(r"[A-Za-z]{2,20}", s):
            raise ValueError(f"ALGO 只允许字母枚举字符串，收到 {value!r}")
        return s
    if isinstance(value, str):
        if re.search(r"[\r\n;#!\s]", value):
            raise ValueError(f"{key} 数值字符串含非法字符/空白: {value!r}")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} 须为数值，收到 {value!r}") from None
    if not math.isfinite(v):
        raise ValueError(f"{key} 非有限数值")
    if k == "NELM" and not (1 <= v <= 10000):
        raise ValueError(f"NELM 须在 1..10000，收到 {v}")
    if k == "NELMIN" and not (0 <= v <= 1000):
        raise ValueError(f"NELMIN 须在 0..1000，收到 {v}")
    if k == "NELMDL" and not (-100 <= v <= 100):
        raise ValueError(f"NELMDL 须在 -100..100，收到 {v}")
    if k in ("NCORE", "NSIM") and (v < 1 or v != int(v)):
        raise ValueError(f"{key} 须为正整数")
    if k in ("AMIX", "AMIX_MAG") and not (0.0 < v <= 2.0):
        raise ValueError(f"{key} 须在 (0, 2] 区间，收到 {v}")
    if k in ("BMIX", "BMIX_MAG") and not (0.0 <= v <= 2.0):
        raise ValueError(f"{key} 须在 [0, 2] 区间，收到 {v}")
    if k == "POTIM" and not (0.0 < v <= 10.0):
        raise ValueError(f"POTIM 须在 (0, 10] fs，收到 {v}")
    return v


def default_potcar_name(element: str, scheme: str = "GGA") -> str:
    if str(scheme).lower().startswith("r2scan"):
        return MP_R2SCAN_POTCAR_MAP.get(element, element)
    return MP_POTCAR_MAP.get(element, element)


@dataclass
class ProtocolContract:
    name: str = "default"
    scheme: str = "GGA"
    align_mp: bool = False
    encut: int = 520
    ismear: int = -5
    sigma: float = 0.05
    ediff: float = 1e-5
    ivdw: Optional[int] = 11
    potcar: dict[str, str] = field(default_factory=dict)
    u_map: dict[str, float] = field(default_factory=dict)
    u_source: str = "none"
    ldau_l: dict[str, int] = field(default_factory=dict)
    kpoints_grid: Optional[list[int]] = None
    kpoint_density: float = 0.04
    kpoints_mode: str = "auto"
    mp_reciprocal_density: Optional[float] = None
    kspacing: Optional[float] = None
    ispin: int = 2
    magmom: dict[str, float] = field(default_factory=dict)
    extra_incar: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "ProtocolContract":
        d = dict(data or {})
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - known)
        if unknown:
            raise ValueError(f"ProtocolContract 未知字段: {', '.join(unknown)}（拒绝静默忽略拼写错误）")
        obj = cls(**d)
        obj.u_map = {str(k): float(v) for k, v in (obj.u_map or {}).items()}
        obj.magmom = {str(k): float(v) for k, v in (obj.magmom or {}).items()}
        obj.ldau_l = {str(k): int(v) for k, v in (obj.ldau_l or {}).items()}
        obj.potcar = {str(k): str(v) for k, v in (obj.potcar or {}).items()}
        obj.kpoints_mode = str(obj.kpoints_mode or "auto").strip().lower()
        if obj.kpoints_grid is not None:
            obj.kpoints_grid = [int(x) for x in obj.kpoints_grid]
        if obj.mp_reciprocal_density is not None:
            obj.mp_reciprocal_density = float(obj.mp_reciprocal_density)
        if obj.kspacing is not None:
            obj.kspacing = float(obj.kspacing)
        return obj

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def for_branch(self, branch: Optional[dict[str, Any]] = None) -> "ProtocolContract":
        """返回该分支实际生效的契约。
        - 非参考态 relax/static 分支恒返回主契约本身（零偏差）；
        - 参考态分支（如 O2/N2 分子参考）允许按 reference_mode='molecule' 或显式 ref_*
          覆盖 k 点/展宽并关闭 +U，同时仍锁定 ENCUT/IVDW/POTCAR/scheme/ISPIN；
        - DOS 分支允许使用更密的 dos_kpoints_grid（独立物理指纹，不与粗网格 static 缓存撞键）。
        """
        if not branch:
            return self
        is_ref = bool(branch.get("is_reference"))
        mode = branch.get("reference_mode") if is_ref else None
        has_explicit_ref = is_ref and any(branch.get(k) is not None for k in ("ref_kpoints_grid", "ref_ismear", "ref_sigma"))
        has_dos_k = (branch.get("stage") == "dos") and (branch.get("dos_kpoints_grid") is not None)
        if not mode and not has_explicit_ref and not has_dos_k:
            return self
        d = self.to_dict()
        if mode == "molecule":
            d["kpoints_grid"] = [1, 1, 1]
            d["kspacing"] = None
            d["ismear"] = 0
            d["sigma"] = 0.01
            d["u_map"] = {}
            d["ldau_l"] = {}
            d["u_source"] = "none"
        if is_ref and branch.get("ref_kpoints_grid") is not None:
            d["kpoints_grid"] = [int(x) for x in branch["ref_kpoints_grid"]]
            d["kspacing"] = None
        if is_ref and branch.get("ref_ismear") is not None:
            d["ismear"] = int(branch["ref_ismear"])
        if is_ref and branch.get("ref_sigma") is not None:
            d["sigma"] = float(branch["ref_sigma"])
        if has_dos_k:
            d["kpoints_grid"] = [int(x) for x in branch["dos_kpoints_grid"]]
            d["kspacing"] = None
        return ProtocolContract.from_dict(d)

    def effective_kspacing(self, stage: str = "relax") -> Optional[float]:
        """返回生效的 VASP KSPACING (Å⁻¹)；若显式指定 kpoints_grid 或为 aimd 则返回 None。"""
        if self.kpoints_grid is not None or stage == "aimd":
            return None
        if self.kspacing is not None:
            return float(self.kspacing)
        if self.align_mp and str(self.scheme).lower().startswith("r2scan") and self.kpoints_mode in ("auto", "mp"):
            return 0.22
        return None

    def uses_kspacing(self, stage: str = "relax") -> bool:
        return self.effective_kspacing(stage) is not None

    def uses_mp_kpoints(self) -> bool:
        """是否按 Materials Project 倒空间体积密度标准（Kpoints.automatic_density_by_vol）生成 KPOINTS。"""
        if self.kpoints_grid is not None or self.uses_kspacing():
            return False
        return self.kpoints_mode == "mp" or (self.kpoints_mode == "auto" and bool(self.align_mp))

    def mp_density_for_stage(self, stage: str = "relax") -> float:
        if self.mp_reciprocal_density is not None:
            return float(self.mp_reciprocal_density)
        return float(MP_STAGE_RECIPROCAL_DENSITY.get(stage, 64.0))

    def resolved_potcar(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        base_map = MP_R2SCAN_POTCAR_MAP if str(self.scheme).lower().startswith("r2scan") else MP_POTCAR_MAP
        keys = set(base_map) | set(self.potcar)
        for el in sorted(keys):
            merged[el] = self.potcar.get(el) or default_potcar_name(el, self.scheme)
        return merged

    def potcar_for(self, element: str) -> str:
        return self.potcar.get(element) or default_potcar_name(element, self.scheme)

    def l_channel_for(self, element: str) -> int:
        if element in self.ldau_l:
            return int(self.ldau_l[element])
        u = float(self.u_map.get(element, 0.0))
        if u != 0.0:
            return 3 if element in F_ELEMENTS else 2  # f 元素默认 f(3) 通道，d 金属默认 d(2)
        return -1

    def u_vectors(self, species_order: list[str]) -> dict[str, Any]:
        """按 POSCAR 物种序展开 LDAUL/LDAUU/LDAUJ；含 f 元素体系统一 LMAXMIX=6。"""
        l_vec = [self.l_channel_for(el) for el in species_order]
        u_vec = [round(float(self.u_map.get(el, 0.0)), 6) if lv != -1 else 0.0
                 for el, lv in zip(species_order, l_vec)]
        lmax = 6 if any(el in F_ELEMENTS for el in species_order) else 4
        active = any(lv != -1 for lv in l_vec)
        return {
            "LDAU": ".TRUE." if active else ".FALSE.",
            "LDAUTYPE": 2,
            "LDAUL": l_vec,
            "LDAUU": u_vec,
            "LDAUJ": [0.0 for _ in species_order],
            "LMAXMIX": lmax,
        }

    def physics_fingerprint(self) -> str:
        """影响收敛能量可比性的参数指纹（不含 NELM/AMIX 等纯迭代参数）。"""
        u_norm = {k: round(float(v), 6) for k, v in sorted(self.u_map.items()) if float(v) != 0.0}
        l_norm = {
            el: self.l_channel_for(el)
            for el in sorted(set(self.u_map) | set(self.ldau_l))
            if self.l_channel_for(el) != -1
        }
        lmax_mix = 6 if any(v == 3 for v in l_norm.values()) else 4
        eff_ks = self.effective_kspacing()
        if self.kpoints_grid is not None:
            k_spec: Any = [int(x) for x in self.kpoints_grid]
        elif eff_ks is not None:
            k_spec = ["kspacing", round(float(eff_ks), 6)]
        elif self.uses_mp_kpoints():
            k_spec = [
                "mp_vol",
                round(float(self.mp_reciprocal_density), 4) if self.mp_reciprocal_density is not None else "stage_default",
            ]
        else:
            k_spec = ["density", round(float(self.kpoint_density), 6)]
        payload = {
            "scheme": self.scheme,
            "align_mp": bool(self.align_mp),
            "encut": int(self.encut),
            "ismear": int(self.ismear),
            "sigma": round(float(self.sigma), 6),
            "ediff": float(f"{self.ediff:.12g}"),
            "ivdw": self.ivdw,
            "u_map": u_norm,
            "ldau_l": l_norm,
            "lmaxmix_min": lmax_mix,
            "potcar": self.resolved_potcar(),
            "kpoints": k_spec,
            "ispin": int(self.ispin),
            "magmom": {k: round(float(v), 6) for k, v in sorted(self.magmom.items()) if float(v) != 0.0},
        }
        blob = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def contract_hash(self) -> str:
        return self.physics_fingerprint()

    def min_encut(self) -> int:
        return 680 if str(self.scheme).lower().startswith("r2scan") else 520

    def validate(self, species_order: Optional[list[str]] = None,
                 anions: Optional[list[str]] = None,
                 allowed_u_elements: Optional[set[str]] = None) -> list[Finding]:
        out: list[Finding] = []
        if self.scheme not in ("GGA", "r2SCAN"):
            out.append(make_finding("error", "SCHEME_INVALID", f"scheme 须为 GGA 或 r2SCAN，收到 {self.scheme!r}"))
        if self.ismear not in (-5, -1, 0, 1):
            out.append(make_finding("warn", "ISMEAR_UNUSUAL", f"ISMEAR={self.ismear} 非典型取值，请确认体系类型"))
        if self.kpoints_mode not in KPOINTS_MODES:
            out.append(make_finding("error", "KPOINTS_MODE_INVALID",
                                   f"kpoints_mode 须为 auto / mp / density，收到 {self.kpoints_mode!r}"))
        if self.mp_reciprocal_density is not None:
            if not math.isfinite(float(self.mp_reciprocal_density)) or float(self.mp_reciprocal_density) <= 0:
                out.append(make_finding("error", "MP_RECIPROCAL_DENSITY_INVALID",
                                       f"mp_reciprocal_density 须为正有限数，收到 {self.mp_reciprocal_density!r}"))
        if self.kspacing is not None:
            ks = float(self.kspacing)
            if not math.isfinite(ks) or not (0.05 <= ks <= 2.0):
                out.append(make_finding("error", "KSPACING_INVALID",
                                       f"kspacing 须在 [0.05, 2.0] Å⁻¹ 范围内，收到 {self.kspacing!r}"))
            elif self.align_mp and str(self.scheme).lower().startswith("r2scan") and not (0.18 <= ks <= 0.50):
                out.append(make_finding("warn", "MP_R2SCAN_KSPACING_UNUSUAL",
                                       f"MP r2SCAN 常规 KSPACING 在 0.22–0.44 Å⁻¹，当前为 {ks}"))
        if not (0.005 <= float(self.kpoint_density) <= 1.0):
            out.append(make_finding("warn", "KPOINT_DENSITY_UNUSUAL", f"kpoint_density={self.kpoint_density} 超出常见范围"))
        if self.kpoints_grid is not None:
            if len(self.kpoints_grid) != 3 or any(int(x) <= 0 for x in self.kpoints_grid):
                out.append(make_finding("error", "KPOINTS_GRID_INVALID", "kpoints_grid 须为 3 个正整数"))
        if int(self.encut) < self.min_encut():
            sev = "error" if self.align_mp else "warn"
            out.append(make_finding(sev, "ENCUT_BELOW_SCHEME_MIN",
                                   f"ENCUT={self.encut} 低于 {self.scheme} 方案建议最低 {self.min_encut()} eV"))
        if self.ispin == 1 and (self.u_map or self.magmom):
            out.append(make_finding("warn", "SPIN_OFF_WITH_U_OR_MAGMOM", "给了 U/MAGMOM 但 ISPIN=1，确认是否需要自旋极化"))

        bad_extra = sorted(k for k in self.extra_incar if str(k).upper() not in ALLOWED_SOLVER_TAGS)
        if bad_extra:
            out.append(make_finding("error", "EXTRA_INCAR_FORBIDDEN_KEY",
                                   f"extra_incar 只允许纯求解器白名单键，拒绝: {', '.join(map(str, bad_extra))}", keys=bad_extra))
        else:
            for k, v in self.extra_incar.items():
                try:
                    validate_solver_value(str(k), v)
                except ValueError as e:
                    out.append(make_finding("error", "EXTRA_INCAR_VALUE_INVALID", str(e), key=k))

        if self.u_source not in U_SOURCES:
            out.append(make_finding("error", "U_SOURCE_INVALID", f"未知 u_source={self.u_source!r}"))

        for el, u in (self.u_map or {}).items():
            if not (0.0 <= float(u) <= 12.0):
                out.append(make_finding("error", "U_VALUE_OUT_OF_RANGE", f"元素 {el} 的 U={u} 超出 0–12 eV 合法范围"))

        for el, lv in (self.ldau_l or {}).items():
            if int(lv) not in (-1, 2, 3):
                out.append(make_finding("error", "LDAUL_INVALID", f"元素 {el} 的 ldau_l={lv} 非法（只允许 -1/2/3）"))

        if species_order is not None:
            u_scope = set(allowed_u_elements) if allowed_u_elements is not None else set(species_order)
            for el in (self.u_map or {}):
                if el not in u_scope:
                    out.append(make_finding("error", "U_ELEMENT_NOT_IN_STRUCTURE",
                                           f"u_map 中的元素 {el} 不在当前结构物种 {sorted(u_scope)} 中", element=el))
            for el in (self.ldau_l or {}):
                if el not in u_scope:
                    out.append(make_finding("error", "LDAUL_ELEMENT_NOT_IN_STRUCTURE",
                                           f"ldau_l 中的元素 {el} 不在当前结构物种 {sorted(u_scope)} 中", element=el))

        for el, u in (self.u_map or {}).items():
            if float(u) != 0.0 and self.l_channel_for(el) == -1:
                out.append(make_finding("error", "LDAUL_CONFLICT_WITH_U",
                                       f"{el} 给了非零 U={u} 但 ldau_l 指定为 -1（通道自相矛盾）", element=el))

        elements = list(species_order) if species_order is not None else sorted(set(self.potcar) | set(self.u_map))
        for el in elements:
            variant = self.potcar_for(el)
            mp_def = default_potcar_name(el, self.scheme)
            if variant.endswith("_h"):
                out.append(make_finding("error", "POTCAR_HARD_VARIANT_FORBIDDEN", f"{el} 使用 _h 硬赝势 {variant}（易出 ghost state）"))
            if el == "Yb" and variant == "Yb_2":
                out.append(make_finding("error", "POTCAR_YB2_FORBIDDEN", "Yb 须用 Yb_3（MP 2023 修正），禁用 Yb_2"))
            if el == "Bi" and variant == "Bi_d":
                out.append(make_finding("warn", "POTCAR_BI_D_RISK", "Bi_d 有已知收敛问题，MP 默认搁置；请确认已做收敛测试"))
            if el == "Na" and variant == "Na_sv":
                out.append(make_finding("warn", "POTCAR_NA_SV_COST", "Na_sv ENMAX≈700 eV 性价比低，MP 方案用 Na_pv"))
            # MP 表中需要带后缀的赝势（如 Fe_pv/Na_pv），裸元素目录名价电子数不同，禁止误用
            if "_" in mp_def and variant == el:
                out.append(make_finding("error", "POTCAR_BARE_ELEMENT_FORBIDDEN",
                                       f"{el} 不能使用裸元素目录名 '{variant}'（MP 方案对应目录为 '{mp_def}'，价电子数不同）",
                                       element=el, expected=mp_def))
            if self.align_mp and variant != mp_def:
                out.append(make_finding("error", "MP_POTCAR_VARIANT_MISMATCH",
                                       f"对接 MP 时 {el} 须用赝势目录 {mp_def}，收到 {variant}",
                                       element=el, expected=mp_def, observed=variant))

        nonzero_u = {el: float(u) for el, u in (self.u_map or {}).items() if float(u) != 0.0}
        if nonzero_u and self.u_source == "none":
            out.append(make_finding("warn", "U_SOURCE_UNSPECIFIED", "给了 u_map 但未标注 u_source（mp_official/advisory/user_confirmed）"))

        if self.align_mp and species_order is not None:
            anion_set = set(anions) if anions is not None else (
                set(species_order) & {"O", "F", "S", "N", "Cl", "Se", "Br", "I"}
            )
            is_oxide_fluoride = bool(anion_set) and anion_set <= {"O", "F"}
            if is_oxide_fluoride:
                # 该体系所有 MP 8 元素都必须按官方 U 给齐（不能 Mn 给了 Fe 忘给，也不能漏写）
                for el in species_order:
                    if el in MP_U_VALUES:
                        u_given = float(self.u_map.get(el, 0.0))
                        ref = MP_U_VALUES[el]
                        if abs(u_given - ref) > 1e-6:
                            code = "MP_U_MISSING_FOR_ELEMENT" if u_given == 0.0 else "MP_U_VALUE_MISMATCH"
                            out.append(make_finding("error", code,
                                                   f"对接 MP 的氧化物/氟化物中 {el} 须加官方 U={ref} eV，当前为 {u_given}",
                                                   element=el, expected=ref, observed=u_given))
                if nonzero_u and self.u_source != "mp_official":
                    out.append(make_finding("error", "MP_U_SOURCE_NOT_OFFICIAL",
                                           f"align_mp=True 时 u_source 必须为 mp_official，收到 {self.u_source}"))
            else:
                # 非氧化物/氟化物（如硫化物 FeSO4 含 S）：仅对该分支真实含有的 MP 元素报错，
                # 避免纯元素/分子参考分支（如 N2）因主契约里的 Mn U 被误判。
                for el in nonzero_u:
                    if el in MP_U_VALUES and el in species_order:
                        out.append(make_finding("error", "MP_U_ANION_MISMATCH",
                                               f"MP 的 {el} U 仅适用于纯氧化物/氟化物，当前阴离子含 {sorted(anion_set)}",
                                               element=el))
            # 非 MP 8 元素给了 U
            for el in nonzero_u:
                if el not in MP_U_VALUES:
                    out.append(make_finding("error", "MP_U_UNSUPPORTED_ELEMENT",
                                           f"MP 官方未对 {el} 校准 U（对接 MP 不应给 {el} 加 U）", element=el))
        elif self.align_mp and species_order is None and nonzero_u:
            if self.u_source != "mp_official":
                out.append(make_finding("error", "MP_U_SOURCE_NOT_OFFICIAL", "align_mp=True 时 u_source 须为 mp_official"))
        return out
