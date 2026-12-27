"""AgentCore MLIP 预优化与 Top-K 粗筛引擎（隔离 conda 子进程，零主环境 torch 依赖）。

核心原则：
1. 隔离执行：主 .venv 无需安装 torch/mattersim/mace；自动发现本机 conda 环境
   （或由 MATCALC_MLIP_PYTHON / MATCALC_MLIP_PYTHON_<ENGINE> / --python 指定），
   单次子进程批量加载模型，避免每个结构重复冷启动 torch（省去 N×8s）。
2. 物理约束保真：无损保留 POSCAR 的 Selective dynamics（F F F → FixAtoms，部分自由度
   → FixScaled），输出标准 VASP5 分组 POSCAR 供 AgentCore 无缝接管 VASP 精修。
3. 能量红线隔离：MLIP 能量仅用于预弛豫与 Top-K 粗排元数据，绝不混入 DFT 组/方程结算。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

SUPPORTED_MLIP_ENGINES = ("mattersim", "mace", "emt")

_DEFAULT_TIMEOUT_PER_STRUCT = 300.0


def _conda_env_candidates(env_names: list[str]) -> list[Path]:
    """按通用规则探测本机 conda 环境下的 python 可执行文件（不硬编码个人盘符）。"""
    cands: list[Path] = []
    roots: list[Path] = []
    conda_bin = shutil.which("conda")
    if conda_bin:
        p = Path(conda_bin).resolve()
        # ...\Miniconda3\Library\bin\conda.bat 或 ...\miniconda3\condabin\conda.bat
        for anc in (p.parent.parent, p.parent.parent.parent):
            if (anc / "envs").is_dir() and anc not in roots:
                roots.append(anc)
    for var in ("CONDA_PREFIX", "MAMBA_ROOT_PREFIX", "CONDA_HOME"):
        v = os.environ.get(var)
        if v:
            vp = Path(v)
            for anc in (vp, vp.parent, vp.parent.parent):
                if (anc / "envs").is_dir() and anc not in roots:
                    roots.append(anc)
    home = Path.home()
    for sub in ("miniconda3", "anaconda3", "miniforge3", "mambaforge", ".conda"):
        hp = home / sub
        if (hp / "envs").is_dir() and hp not in roots:
            roots.append(hp)
    for root in roots:
        for name in env_names:
            for rel in ("python.exe", "bin/python"):
                cand = root / "envs" / name / rel
                if cand.is_file() and cand not in cands:
                    cands.append(cand)
    return cands


def discover_mlip_python(engine: str = "mattersim", python_exe: Optional[str] = None) -> Optional[str]:
    """解析用于运行指定 MLIP 引擎的 Python 解释器路径。"""
    eng = str(engine or "mattersim").strip().lower()
    if eng not in SUPPORTED_MLIP_ENGINES:
        raise ValueError(f"不支持的 MLIP 引擎 {engine!r}，可选: {', '.join(SUPPORTED_MLIP_ENGINES)}")

    if python_exe:
        p = Path(python_exe)
        return str(p) if p.is_file() else None

    env_specific = os.environ.get(f"MATCALC_MLIP_PYTHON_{eng.upper()}")
    if env_specific and Path(env_specific).is_file():
        return env_specific
    env_global = os.environ.get("MATCALC_MLIP_PYTHON")
    if env_global and Path(env_global).is_file():
        return env_global

    if eng == "emt":
        return sys.executable

    # 先试当前解释器是否已装
    try:
        __import__(eng)
        return sys.executable
    except Exception:  # noqa: BLE001
        pass

    env_names = [eng, f"{eng}-env"]
    if eng == "mattersim":
        env_names = ["mattersim", "mattersim-train", "ms"]
    elif eng == "mace":
        env_names = ["mace", "mace-mp"]
    cands = _conda_env_candidates(env_names)
    return str(cands[0]) if cands else None


def mlip_info(engine: str = "mattersim", python_exe: Optional[str] = None,
              timeout: float = 30.0) -> dict[str, Any]:
    """只读检查指定 MLIP 引擎及对应隔离 Python 环境是否可用。"""
    eng = str(engine or "mattersim").strip().lower()
    if eng not in SUPPORTED_MLIP_ENGINES:
        return {"ok": False, "engine": eng, "error": f"未知引擎 {eng}，可选 {list(SUPPORTED_MLIP_ENGINES)}"}
    py = discover_mlip_python(eng, python_exe=python_exe)
    if not py:
        return {
            "ok": False, "engine": eng, "python_exe": None,
            "error": f"未找到可用的 {eng} Python 环境（可通过 --python 或 MATCALC_MLIP_PYTHON_{eng.upper()} 指定）",
        }
    probe = (
        "import json, sys\n"
        f"eng = {eng!r}\n"
        "info = {'ok': False, 'engine': eng, 'python_version': sys.version.split()[0]}\n"
        "try:\n"
        "    import ase; info['ase_version'] = getattr(ase, '__version__', '?')\n"
        "    if eng == 'emt':\n"
        "        from ase.calculators.emt import EMT\n"
        "        info['ok'] = True; info['package_version'] = info['ase_version']\n"
        "    elif eng == 'mattersim':\n"
        "        import torch, mattersim\n"
        "        info['torch_version'] = getattr(torch, '__version__', '?')\n"
        "        info['cuda'] = bool(torch.cuda.is_available())\n"
        "        info['package_version'] = getattr(mattersim, '__version__', '?')\n"
        "        info['ok'] = True\n"
        "    elif eng == 'mace':\n"
        "        import torch, mace\n"
        "        info['torch_version'] = getattr(torch, '__version__', '?')\n"
        "        info['cuda'] = bool(torch.cuda.is_available())\n"
        "        info['package_version'] = getattr(mace, '__version__', '?')\n"
        "        info['ok'] = True\n"
        "except Exception as e:\n"
        "    info['error'] = f'{type(e).__name__}: {e}'\n"
        "print('__MLIP_JSON__' + json.dumps(info, ensure_ascii=True))\n"
    )
    try:
        r = subprocess.run([py, "-c", probe], capture_output=True, text=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "engine": eng, "python_exe": py, "error": f"{type(e).__name__}: {e}"}
    for ln in reversed((r.stdout or "").splitlines()):
        if ln.startswith("__MLIP_JSON__"):
            try:
                data = json.loads(ln[len("__MLIP_JSON__"):])
                data["python_exe"] = py
                return data
            except ValueError:
                pass
    return {
        "ok": False, "engine": eng, "python_exe": py,
        "error": (r.stderr or r.stdout or f"probe exited {r.returncode}")[-400:],
    }


def parse_poscar_selective_dynamics(poscar_text: str) -> Optional[list[list[str]]]:
    """从 VASP5 POSCAR 提取每原子的 Selective dynamics 标志（如 ['F','F','F']）；无则返回 None。"""
    lines = [ln.rstrip() for ln in poscar_text.replace("\r\n", "\n").splitlines()]
    if len(lines) < 9:
        return None
    idx = 7
    if not lines[idx].strip().lower().startswith("s"):
        return None
    try:
        counts = [int(x) for x in lines[6].split()]
    except ValueError:
        return None
    n_atoms = sum(counts)
    coord_start = 9
    if len(lines) < coord_start + n_atoms:
        return None
    flags: list[list[str]] = []
    for i in range(n_atoms):
        parts = lines[coord_start + i].split()
        if len(parts) >= 6:
            flags.append([p.upper()[0] for p in parts[3:6]])
        else:
            flags.append(["T", "T", "T"])
    return flags


# 独立运行于隔离 conda Python 内的批量预弛豫脚本（通过 JSON 文件通信，避免 stdout 杂音干扰）
_MLIP_WORKER_CODE = r'''
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

import numpy as np
from ase.constraints import FixAtoms, FixScaled
from ase.io import read
from ase.optimize import BFGS, FIRE, LBFGS


def parse_sd_flags(poscar_text):
    lines = [ln.rstrip() for ln in poscar_text.replace("\r\n", "\n").splitlines()]
    if len(lines) < 9 or not lines[7].strip().lower().startswith("s"):
        return None
    try:
        n_atoms = sum(int(x) for x in lines[6].split())
    except ValueError:
        return None
    if len(lines) < 9 + n_atoms:
        return None
    flags = []
    for i in range(n_atoms):
        parts = lines[9 + i].split()
        if len(parts) >= 6:
            flags.append([p.upper()[0] for p in parts[3:6]])
        else:
            flags.append(["T", "T", "T"])
    return flags


def format_vasp5(atoms, sd_flags=None):
    cell = atoms.cell.array
    frac = atoms.cell.scaled_positions(atoms.positions)
    frac = frac - np.floor(frac)
    syms = atoms.get_chemical_symbols()
    order = []
    groups = {}
    for idx, s in enumerate(syms):
        if s not in groups:
            order.append(s)
            groups[s] = []
        groups[s].append(idx)
    lines = [
        atoms.get_chemical_formula() or "MLIP_preopt",
        "1.00000000000000",
    ]
    for row in cell:
        lines.append("  " + "  ".join(f"{float(x):.12f}" for x in row))
    lines.append(" " + " ".join(order))
    lines.append(" " + " ".join(str(len(groups[s])) for s in order))
    if sd_flags is not None:
        lines.append("Selective dynamics")
    lines.append("Direct")
    for s in order:
        for idx in groups[s]:
            xyz = "  ".join(f"{float(v):.12f}" for v in frac[idx])
            if sd_flags is not None:
                fl = " ".join(sd_flags[idx])
                lines.append(f"  {xyz}   {fl}")
            else:
                lines.append(f"  {xyz}")
    return "\n".join(lines) + "\n"


def build_calc(engine, model_name, device):
    if engine == "emt":
        from ase.calculators.emt import EMT
        return EMT()
    if engine == "mattersim":
        from mattersim.forcefield.potential import MatterSimCalculator
        kw = {}
        if model_name:
            kw["load_path"] = model_name
        if device and device != "auto":
            kw["device"] = device
        return MatterSimCalculator(**kw)
    if engine == "mace":
        from mace.calculators import mace_mp
        dev = device
        if not dev or dev == "auto":
            import torch
            dev = "cuda" if torch.cuda.is_available() else "cpu"
        kw = {"device": dev, "default_dtype": "float32"}
        if model_name:
            kw["model"] = model_name
        return mace_mp(**kw)
    raise ValueError(f"Unknown MLIP engine: {engine}")


def run_batch(cfg):
    engine = cfg["engine"]
    model_name = cfg.get("model")
    device = cfg.get("device", "auto")
    fmax = float(cfg.get("fmax", 0.03))
    steps = int(cfg.get("steps", 300))
    relax_cell = bool(cfg.get("relax_cell", False))
    opt_name = str(cfg.get("optimizer", "FIRE")).upper()

    t_load0 = time.monotonic()
    calc = build_calc(engine, model_name, device)
    load_s = round(time.monotonic() - t_load0, 3)

    opt_cls = {"FIRE": FIRE, "LBFGS": LBFGS, "BFGS": BFGS}.get(opt_name, FIRE)
    results = []
    for item in cfg["items"]:
        bid = item["id"]
        poscar_text = item["poscar_text"]
        t0 = time.monotonic()
        try:
            sd_flags = parse_sd_flags(poscar_text)
            with tempfile.TemporaryDirectory(prefix="mlip_item_") as td:
                p = Path(td) / "POSCAR"
                p.write_text(poscar_text, encoding="utf-8", newline="\n")
                atoms = read(str(p), format="vasp")
            constraints = []
            free_mask = np.ones((len(atoms), 3), dtype=bool)
            if sd_flags is not None:
                all_fixed = []
                for idx, fl in enumerate(sd_flags):
                    mask_fix = [x != "T" for x in fl]
                    free_mask[idx] = [x == "T" for x in fl]
                    if all(mask_fix):
                        all_fixed.append(idx)
                    elif any(mask_fix):
                        constraints.append(FixScaled(atoms.cell, idx, mask=mask_fix))
                if all_fixed:
                    constraints.append(FixAtoms(indices=all_fixed))
                if constraints:
                    atoms.set_constraint(constraints)

            atoms.calc = calc
            e0 = float(atoms.get_potential_energy())
            forces0 = np.asarray(atoms.get_forces(), dtype=float)
            eff0 = np.where(free_mask, forces0, 0.0)
            fmax0 = float(np.linalg.norm(eff0, axis=1).max()) if len(eff0) else 0.0

            target = atoms
            if relax_cell and sd_flags is None:
                try:
                    from ase.filters import FrechetCellFilter
                    target = FrechetCellFilter(atoms)
                except Exception:
                    from ase.constraints import ExpCellFilter
                    target = ExpCellFilter(atoms)

            if steps > 0:
                opt = opt_cls(target, logfile=None)
                conv = bool(opt.run(fmax=fmax, steps=steps))
                nsteps = int(opt.get_number_of_steps())
            else:
                conv = fmax0 <= fmax
                nsteps = 0

            e1 = float(atoms.get_potential_energy())
            forces1 = np.asarray(atoms.get_forces(), dtype=float)
            eff1 = np.where(free_mask, forces1, 0.0)
            fmax1 = float(np.linalg.norm(eff1, axis=1).max()) if len(eff1) else 0.0
            out_pos = format_vasp5(atoms, sd_flags=sd_flags)
            results.append({
                "id": bid,
                "ok": True,
                "engine": engine,
                "model": model_name,
                "source": "mlip_preopt_not_dft",
                "e0_eV": round(e0, 6),
                "e1_eV": round(e1, 6),
                "dE_eV": round(e1 - e0, 6),
                "fmax0_eV_A": round(fmax0, 5),
                "fmax1_eV_A": round(fmax1, 5),
                "steps": nsteps,
                "converged": bool(conv or fmax1 <= fmax),
                "elapsed_s": round(time.monotonic() - t0, 3),
                "poscar_text": out_pos,
            })
        except Exception as e:
            results.append({
                "id": bid,
                "ok": False,
                "engine": engine,
                "source": "mlip_preopt_not_dft",
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()[-800:],
                "elapsed_s": round(time.monotonic() - t0, 3),
                "poscar_text": poscar_text,
            })
    return {"ok": True, "engine": engine, "model_load_s": load_s, "results": results}


if __name__ == "__main__":
    in_path, out_path = sys.argv[1], sys.argv[2]
    cfg = json.loads(Path(in_path).read_text(encoding="utf-8"))
    out = run_batch(cfg)
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
'''


def relax_structures(
    items: list[dict[str, Any]],
    *,
    engine: str = "mattersim",
    model: Optional[str] = None,
    device: str = "auto",
    fmax: float = 0.03,
    steps: int = 300,
    relax_cell: bool = False,
    optimizer: str = "FIRE",
    python_exe: Optional[str] = None,
    timeout: Optional[float] = None,
) -> dict[str, Any]:
    """批量 MLIP 预弛豫：单次加载模型完成全部结构，无损保留 Selective dynamics。"""
    eng = str(engine or "mattersim").strip().lower()
    if eng not in SUPPORTED_MLIP_ENGINES:
        raise ValueError(f"不支持的 MLIP 引擎 {engine!r}，可选: {', '.join(SUPPORTED_MLIP_ENGINES)}")
    if not items:
        return {"ok": True, "engine": eng, "model_load_s": 0.0, "results": []}

    py = discover_mlip_python(eng, python_exe=python_exe)
    if not py:
        return {
            "ok": False, "engine": eng,
            "error": f"未找到 {eng} Python 环境（可通过 python_exe 或 MATCALC_MLIP_PYTHON_{eng.upper()} 指定）",
            "results": [
                {"id": it["id"], "ok": False, "engine": eng, "error": "MLIP_ENV_NOT_FOUND", "poscar_text": it["poscar_text"]}
                for it in items
            ],
        }

    eff_timeout = float(timeout) if timeout is not None else max(120.0, _DEFAULT_TIMEOUT_PER_STRUCT * len(items))
    payload = {
        "engine": eng, "model": model, "device": device,
        "fmax": float(fmax), "steps": int(steps),
        "relax_cell": bool(relax_cell), "optimizer": str(optimizer),
        "items": [{"id": str(it["id"]), "poscar_text": str(it["poscar_text"])} for it in items],
    }

    with tempfile.TemporaryDirectory(prefix="matcalc_mlip_") as td:
        td_p = Path(td)
        worker_p = td_p / "worker.py"
        in_p = td_p / "in.json"
        out_p = td_p / "out.json"
        worker_p.write_text(_MLIP_WORKER_CODE, encoding="utf-8", newline="\n")
        in_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        try:
            r = subprocess.run(
                [py, str(worker_p), str(in_p), str(out_p)],
                capture_output=True, text=True, timeout=eff_timeout,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False, "engine": eng, "python_exe": py,
                "error": f"MLIP 子进程超时（>{eff_timeout:.0f}s）",
                "results": [
                    {"id": it["id"], "ok": False, "engine": eng, "error": "MLIP_TIMEOUT", "poscar_text": it["poscar_text"]}
                    for it in items
                ],
            }
        if r.returncode != 0 or not out_p.is_file():
            err_tail = (r.stderr or r.stdout or f"worker exited {r.returncode}")[-800:]
            return {
                "ok": False, "engine": eng, "python_exe": py,
                "error": err_tail,
                "results": [
                    {"id": it["id"], "ok": False, "engine": eng, "error": err_tail[:240], "poscar_text": it["poscar_text"]}
                    for it in items
                ],
            }
        data = json.loads(out_p.read_text(encoding="utf-8"))
        data["python_exe"] = py
        return data


def _structures_equivalent(poscar_a: str, poscar_b: str, ltol: float = 0.2, stol: float = 0.25, angle_tol: float = 5.0) -> bool:
    """用 pymatgen StructureMatcher 判断两个弛豫后构型是否结构等价（避免误删能量简并的不同位点）。"""
    try:
        from pymatgen.analysis.structure_matcher import StructureMatcher
        from pymatgen.io.vasp import Poscar
        sa = Poscar.from_str(poscar_a).structure
        sb = Poscar.from_str(poscar_b).structure
        if sa.composition != sb.composition:
            return False
        return bool(StructureMatcher(ltol=ltol, stol=stol, angle_tol=angle_tol, primitive_cell=False).fit(sa, sb))
    except Exception:  # noqa: BLE001
        return False


def screen_candidates(
    items: list[dict[str, Any]],
    *,
    engine: str = "mattersim",
    model: Optional[str] = None,
    device: str = "auto",
    fmax: float = 0.03,
    steps: int = 300,
    relax_cell: bool = False,
    optimizer: str = "FIRE",
    top_k: Optional[int] = None,
    energy_window_eV: Optional[float] = None,
    dedup_energy_tol_eV: float = 0.01,
    dedup_structure: bool = True,
    python_exe: Optional[str] = None,
    timeout: Optional[float] = None,
    runner: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """批量 MLIP 预弛豫 + 能量排序 + 结构等价去重 + Top-K/能量窗口筛选。"""
    t0 = time.monotonic()
    fn = runner or relax_structures
    batch = fn(
        items, engine=engine, model=model, device=device,
        fmax=fmax, steps=steps, relax_cell=relax_cell, optimizer=optimizer,
        python_exe=python_exe, timeout=timeout,
    )
    results = list(batch.get("results") or [])
    meta_by_id = {str(it["id"]): {k: v for k, v in it.items() if k not in ("id", "poscar_text")} for it in items}

    ok_rows = []
    dropped = []
    for r in results:
        row = {**meta_by_id.get(str(r["id"]), {}), **r}
        if r.get("ok") and r.get("e1_eV") is not None:
            ok_rows.append(row)
        else:
            dropped.append({**row, "drop_reason": f"mlip_failed: {r.get('error', 'unknown')}"})

    # 收敛优先，其次按 MLIP 末态总能由低到高排序
    ok_rows.sort(key=lambda x: (0 if x.get("converged") else 1, float(x["e1_eV"]), str(x["id"])))

    e_min = float(ok_rows[0]["e1_eV"]) if ok_rows else None
    unique_rows: list[dict[str, Any]] = []
    for row in ok_rows:
        row["rel_eV"] = round(float(row["e1_eV"]) - e_min, 6) if e_min is not None else 0.0
        dup_of = None
        if dedup_energy_tol_eV and dedup_energy_tol_eV > 0:
            for prev in unique_rows:
                if abs(float(row["e1_eV"]) - float(prev["e1_eV"])) <= float(dedup_energy_tol_eV):
                    if (not dedup_structure) or _structures_equivalent(row["poscar_text"], prev["poscar_text"]):
                        dup_of = prev["id"]
                        break
        if dup_of is not None:
            dropped.append({**row, "drop_reason": f"duplicate_of:{dup_of}"})
            continue
        unique_rows.append(row)

    selected: list[dict[str, Any]] = []
    for row in unique_rows:
        if energy_window_eV is not None and float(row["rel_eV"]) > float(energy_window_eV):
            dropped.append({**row, "drop_reason": f"exceeds_energy_window:{energy_window_eV}"})
            continue
        if top_k is not None and len(selected) >= int(top_k):
            dropped.append({**row, "drop_reason": f"exceeds_top_k:{top_k}"})
            continue
        selected.append(row)

    return {
        "ok": bool(batch.get("ok", False)) or bool(selected),
        "engine": engine,
        "python_exe": batch.get("python_exe"),
        "model_load_s": batch.get("model_load_s"),
        "notice": "MLIP 粗筛结果仅用于预优化与候选排序，最终物理能量须由 VASP 核验",
        "total_candidates": len(items),
        "selected_count": len(selected),
        "dropped_count": len(dropped),
        "e_min_eV": e_min,
        "selected": selected,
        "dropped": dropped,
        "ranked": ok_rows,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "error": batch.get("error"),
    }
