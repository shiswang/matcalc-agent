"""确定性输入与作业脚本生成（纯文本进文本出，不生成随机时间戳目录）。

- INCAR 键先汇总成有序 dict 再统一渲染，杜绝同名键重复追加导致 VASP 前后歧义；
- extra_incar 与 overrides 一律走白名单 + 值校验（禁止换行/分号注入物理键）。
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional

try:
    from .contract import ALLOWED_SOLVER_TAGS, ProtocolContract, validate_solver_value
except ImportError:  # pragma: no cover
    from matcalc.agent_core.contract import ALLOWED_SOLVER_TAGS, ProtocolContract, validate_solver_value

ALLOWED_RENDER_OVERRIDES = set(ALLOWED_SOLVER_TAGS)


def _fmt_val(v: Any) -> str:
    if isinstance(v, bool):
        return ".TRUE." if v else ".FALSE."
    if isinstance(v, float):
        return f"{v:g}"
    s = str(v)
    if any(ch in s for ch in ("\r", "\n", ";", "#", "!")):
        raise ValueError(f"INCAR 值含换行/分号/注释符，拒绝注入: {s!r}")
    return s


def _expand_magmom(contract: ProtocolContract, species_order: list[str],
                   counts: Optional[list[int]] = None) -> Optional[str]:
    if not contract.magmom:
        return None
    parts: list[str] = []
    for i, el in enumerate(species_order):
        n = int(counts[i]) if counts and i < len(counts) else 1
        mu = float(contract.magmom.get(el, 0.6))
        parts.append(f"{n}*{mu:g}")
    return " ".join(parts)


def render_incar(contract: ProtocolContract, species_order: list[str], stage: str,
                 overrides: Optional[dict[str, Any]] = None,
                 counts: Optional[list[int]] = None,
                 stage_params: Optional[dict[str, Any]] = None) -> str:
    """由契约生成单文件 INCAR 文本；overrides 仅限白名单求解器参数且值合法。"""
    if stage not in ("relax", "static", "dos", "aimd", "bader", "neb"):
        raise ValueError(f"stage 须为 relax / static / dos / aimd / bader / neb，收到 {stage!r}")
    sp = dict(stage_params or {})

    d: dict[str, Any] = {
        "SYSTEM": f"AgentCore {contract.name} {' '.join(species_order)}",
        "ENCUT": int(contract.encut),
        "PREC": "Accurate",
        "EDIFF": contract.ediff,
        "LREAL": ".FALSE.",
    }
    if stage == "relax":
        d.update({"NSW": 200, "IBRION": 2, "ISIF": 3, "EDIFFG": -0.02, "ISTART": 0, "ICHARG": 2})
    elif stage == "dos":
        nedos = max(100, int(sp.get("nedos") or 2000))
        d.update({
            "NSW": 0, "IBRION": -1, "ISIF": 2, "ISTART": 0, "ICHARG": 2,
            "LORBIT": 11, "NEDOS": nedos,
            "LWAVE": ".FALSE.", "LCHARG": ".FALSE.",
        })
        if sp.get("emin") is not None:
            d["EMIN"] = float(sp["emin"])
        if sp.get("emax") is not None:
            d["EMAX"] = float(sp["emax"])
    elif stage == "aimd":
        nsw_rem = max(1, int(sp.get("remaining_steps") or sp.get("aimd_steps") or 1000))
        tebeg = float(sp.get("aimd_temp") or 300.0)
        teend = float(sp["aimd_temp_end"]) if sp.get("aimd_temp_end") is not None else tebeg
        potim = float(sp.get("aimd_potim") or 1.0)
        ens = str(sp.get("aimd_ensemble") or "nvt").lower()
        d.update({
            "IBRION": 0, "NSW": nsw_rem, "POTIM": potim,
            "TEBEG": tebeg, "TEEND": teend,
            "ISYM": 0, "ALGO": "Fast",
            "ISTART": 0, "ICHARG": 2,
            "LWAVE": ".FALSE.", "LCHARG": ".FALSE.",
            "NBLOCK": 1, "KBLOCK": 10,
        })
        if ens == "npt":
            d.update({
                "ISIF": 3, "MDALGO": 3,
                "LANGEVIN_GAMMA": " ".join(["10"] * max(1, len(species_order))),
                "LANGEVIN_GAMMA_L": 10, "PMASS": 1000,
            })
        else:
            d.update({"ISIF": 2, "MDALGO": 2, "SMASS": 0})
    elif stage == "bader":
        d.update({
            "NSW": 0, "IBRION": -1, "ISIF": 2, "ISTART": 0, "ICHARG": 2,
            "LCHARG": ".TRUE.", "LAECHG": ".TRUE.", "LWAVE": ".FALSE.",
        })
    elif stage == "neb":
        n_img = max(1, int(sp.get("neb_images") or 5))
        d.update({
            "IBRION": 3,
            "NSW": max(1, int(sp.get("neb_nsw") or 200)),
            "POTIM": float(sp.get("neb_potim") if sp.get("neb_potim") is not None else 0.2),
            "EDIFFG": float(sp.get("neb_ediffg") if sp.get("neb_ediffg") is not None else -0.05),
            "ISYM": 0,
            "IMAGES": n_img,
            "SPRING": float(sp.get("neb_spring") if sp.get("neb_spring") is not None else -5.0),
            "ICHAIN": 0,
            "ISTART": 0, "ICHARG": 2,
            "LWAVE": ".FALSE.", "LCHARG": ".FALSE.",
        })
        if sp.get("neb_ci", True):
            d["LCLIMB"] = ".TRUE."
    else:
        d.update({
            "NSW": 0, "IBRION": -1, "ISIF": 2, "ISTART": 0, "ICHARG": 2,
            "LWAVE": ".FALSE.", "LCHARG": ".FALSE.",
        })
    d.update({
        "ISPIN": int(contract.ispin),
        "ISMEAR": int(contract.ismear),
        "SIGMA": float(contract.sigma),
    })
    if str(contract.scheme).lower().startswith("r2scan"):
        d["METAGGA"] = "R2SCAN"
        d["LASPH"] = ".TRUE."
    eff_ks = contract.effective_kspacing(stage)
    if eff_ks is not None:
        d["KSPACING"] = round(float(eff_ks), 6)
        d["KGAMMA"] = ".TRUE."
    if contract.ivdw is not None:
        d["IVDW"] = int(contract.ivdw)

    mm = _expand_magmom(contract, species_order, counts)
    if mm is not None:
        d["MAGMOM"] = mm

    uv = contract.u_vectors(species_order)
    if uv["LDAU"] == ".TRUE.":
        d["LDAU"] = ".TRUE."
        d["LDAUTYPE"] = uv["LDAUTYPE"]
        d["LDAUL"] = " ".join(str(int(x)) for x in uv["LDAUL"])
        d["LDAUU"] = " ".join(f"{float(x):.2f}" for x in uv["LDAUU"])
        d["LDAUJ"] = " ".join(f"{float(x):.2f}" for x in uv["LDAUJ"])
    if uv["LDAU"] == ".TRUE." or uv["LMAXMIX"] == 6:
        d["LMAXMIX"] = uv["LMAXMIX"]

    for k, v in (contract.extra_incar or {}).items():
        uk = str(k).upper()
        d[uk] = validate_solver_value(uk, v)

    for k, v in (overrides or {}).items():
        uk = str(k).upper()
        d[uk] = validate_solver_value(uk, v)

    lines = [f"{k} = {_fmt_val(v)}" for k, v in d.items()]
    return "\n".join(lines) + "\n"


def render_kpoints(contract: ProtocolContract, poscar_text: str = "", stage: str = "relax") -> str:
    """生成 VASP KPOINTS 文本：
    1. 显式 kpoints_grid -> Gamma 中心网格；
    2. stage == 'aimd' -> Gamma 1x1x1；
    3. 启用 KSPACING（如 MP r2SCAN）-> 返回空串（由 INCAR 的 KSPACING/KGAMMA 控制，不写 KPOINTS 文件）；
    4. MP 模式（align_mp=True 或 kpoints_mode='mp'）-> 按 pymatgen/MP Kpoints.automatic_density_by_vol
       （relax=64 / static=100 / dos=200 Å⁻³，六方/三方自动 Gamma）；
    5. 其余 -> 按 kpoint_density 估算（六方晶系自动 Gamma，常规 Monkhorst-Pack）。
    """
    if contract.kpoints_grid:
        g = [int(x) for x in contract.kpoints_grid]
        return f"Automatic Gamma k-mesh\n0\nGamma\n{g[0]} {g[1]} {g[2]}\n0 0 0\n"
    if stage == "aimd":
        return "Automatic Gamma k-mesh\n0\nGamma\n1 1 1\n0 0 0\n"
    if contract.uses_kspacing(stage):
        return ""
    st = None
    try:
        from pymatgen.io.vasp import Poscar
        st = Poscar.from_str(poscar_text).structure
    except Exception:  # noqa: BLE001
        st = None

    if contract.uses_mp_kpoints():
        if st is not None:
            from pymatgen.io.vasp.inputs import Kpoints
            rec_dens = contract.mp_density_for_stage(stage)
            kpts = Kpoints.automatic_density_by_vol(st, rec_dens)
            mesh = [max(1, int(x)) for x in kpts.kpts[0]]
            style = "Gamma" if str(kpts.style).lower().startswith("g") else "Monkhorst-Pack"
            return (
                f"MP automatic_density_by_vol ({rec_dens:g} A^-3, stage={stage})\n"
                f"0\n{style}\n{mesh[0]} {mesh[1]} {mesh[2]}\n0 0 0\n"
            )
        return f"MP fallback Gamma k-mesh (stage={stage})\n0\nGamma\n3 3 3\n0 0 0\n"

    if st is not None:
        lengths = st.lattice.abc
        density = float(contract.kpoint_density)
        grid = [max(1, int(math.ceil(2.0 * math.pi / (density * L)))) for L in lengths]
        is_hex = abs(float(st.lattice.gamma) - 120.0) < 0.2 or abs(float(st.lattice.gamma) - 60.0) < 0.2
        style = "Gamma" if is_hex else "Monkhorst-Pack"
    else:
        grid = [3, 3, 3]
        style = "Monkhorst-Pack"
    return f"Automatic {'Gamma' if style == 'Gamma' else 'MP'} k-mesh\n0\n{style}\n{grid[0]} {grid[1]} {grid[2]}\n0 0 0\n"


def node_needs_ld_library(node_cfg: dict[str, Any]) -> bool:
    """节点配置/备注提示必须补 LD_LIBRARY_PATH（如 Slurm 节点缺新 libstdc++）。"""
    if node_cfg.get("require_ld_library") is True or node_cfg.get("ld_library_prepend"):
        return True
    blob = "\n".join(str(x) for x in (node_cfg.get("notes") or [])) + "\n" + str(node_cfg.get("vasp_setup", ""))
    return ("LD_LIBRARY_PATH" in blob and ("SIGSEGV" in blob or "libstdc++" in blob))


def _render_extra_env_lines(node_cfg: dict[str, Any]) -> list[str]:
    raw = node_cfg.get("extra_env")
    if not isinstance(raw, dict):
        return []
    out: list[str] = []
    for k, v in raw.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ks):
            raise ValueError(f"extra_env 环境变量名非法: {k!r}")
        if any(ch in vs for ch in ("\r", "\n", ";", "`", "$(")):
            raise ValueError(f"extra_env 环境变量值含非法字符: {k}={v!r}")
        out.append(f"export {ks}={vs}")
    return out


def bader_post_vasp_lines() -> list[str]:
    """集群端 Bader 后处理脚本段（有 bader/chgsum.pl 则就地算 ACF.dat，避免回传 1.5GB 电荷网格）。"""
    return [
        "if [ -f AECCAR0 ] && [ -f AECCAR2 ] && [ -f CHGCAR ]; then",
        "  if command -v chgsum.pl >/dev/null 2>&1 && command -v bader >/dev/null 2>&1; then",
        "    chgsum.pl AECCAR0 AECCAR2 > chgsum.out 2>&1 && bader CHGCAR -ref CHGCAR_sum > bader.out 2>&1 || true",
        "  elif command -v bader >/dev/null 2>&1; then",
        "    bader CHGCAR > bader.out 2>&1 || true",
        "  fi",
        "fi",
    ]


def render_job_script(node_cfg: dict[str, Any], job_name: str, ppn: int,
                      mem_gb: Optional[int] = None,
                      potcar_remote_lines: Optional[list[str]] = None,
                      require_ld_library: bool = False,
                      use_vasp6: bool = False,
                      post_vasp_lines: Optional[list[str]] = None) -> str:
    """按集群调度族生成作业脚本（Slurm 必带显式 --mem；Torque 必带 machinefile）。"""
    scheduler = str(node_cfg.get("scheduler", "slurm")).lower()
    exe = (node_cfg.get("vasp6_exe") if use_vasp6 and node_cfg.get("vasp6_exe") else None) or node_cfg.get("vasp_exe", "vasp_std")
    setup = node_cfg.get("vasp_setup", "")
    if use_vasp6 and node_cfg.get("vasp6_setup"):
        setup = node_cfg["vasp6_setup"]
    max_ppn = int(node_cfg.get("max_ppn", 64))
    nproc = max(1, min(int(ppn), max_ppn))
    remote_lines = list(potcar_remote_lines or [])
    lib_prepend = node_cfg.get("ld_library_prepend") or "$HOME/.conda/envs/casm/lib"
    extra_env_lines = _render_extra_env_lines(node_cfg)

    if scheduler == "torque":
        mpirun = (node_cfg.get("vasp6_mpirun") if use_vasp6 and node_cfg.get("vasp6_mpirun") else None) or "mpirun"
        lines = [
            "#!/bin/bash",
            f"#PBS -q {node_cfg.get('queue', '')}".rstrip(),
            f"#PBS -N {job_name}",
            f"#PBS -l nodes=1:ppn={nproc}",
            "#PBS -l walltime=99:00:00",
            "#PBS -j oe",
            "",
            "cd $PBS_O_WORKDIR",
        ]
        if setup:
            lines.append(setup)
        if require_ld_library or node_needs_ld_library(node_cfg):
            lines.append(f"export LD_LIBRARY_PATH={lib_prepend}:$LD_LIBRARY_PATH")
        if use_vasp6 and node_cfg.get("vasp6_exe"):
            lines.append("export MKL_ENABLE_INSTRUCTIONS=AVX2")
            lines.append("export MKL_CBWR=AUTO")
        lines.extend(extra_env_lines)
        lines.extend(remote_lines)
        lines += [
            "NP=$(cat $PBS_NODEFILE | wc -l)",
            'echo "started $(date) NP=$NP"',
            f"{mpirun} -np $NP -machinefile $PBS_NODEFILE {exe} > vasp.out 2>&1",
        ]
        lines.extend(list(post_vasp_lines or []))
        lines += [
            'echo "finished $(date)"',
            "",
        ]
        return "\n".join(lines)

    lines = [
        "#!/bin/bash",
        f"#SBATCH -J {job_name}",
        f"#SBATCH -p {node_cfg.get('queue', '')}".rstrip(),
    ]
    if node_cfg.get("account"):
        lines.append(f"#SBATCH -A {node_cfg['account']}")
    lines += [
        "#SBATCH -N 1",
        f"#SBATCH -n {nproc}",
        f"#SBATCH --mem={int(mem_gb)}G" if mem_gb else "#SBATCH --mem=16G",
        "#SBATCH --time=48:00:00",
        "#SBATCH -o scheduler-%j.out",
        "#SBATCH -e scheduler-%j.err",
        "set -eo pipefail",
        'cd "$SLURM_SUBMIT_DIR"',
    ]
    if setup:
        lines.append(setup)
    if require_ld_library or node_needs_ld_library(node_cfg):
        lines.append(f"export LD_LIBRARY_PATH={lib_prepend}:$LD_LIBRARY_PATH")
    lines += ["export OMP_NUM_THREADS=1", "export MKL_NUM_THREADS=1"]
    lines.extend(extra_env_lines)
    lines.extend(remote_lines)
    lines.append(f"mpirun -np \"$SLURM_NTASKS\" {exe} > vasp.out 2>&1")
    lines.extend(list(post_vasp_lines or []))
    return "\n".join(lines) + "\n"
