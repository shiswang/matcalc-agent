"""确定性核验器：输入审计、作业脚本审计、OUTCAR 协议反解与数值接地。

原则：
- 运行时协议只信 OUTCAR/vasp.out 自报值，不信 INCAR 文本；
- U 按位置逐物种全量比对（既抓漏加/错值，也抓多给未约定元素的 U）；LDAUL 通道一并核对；
- 每条 Finding 带稳定机器错误码；纯函数不抛未捕获业务异常。
"""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    from .contract import ProtocolContract
    from .inputs import node_needs_ld_library
    from .types import Finding, make_finding
except ImportError:  # pragma: no cover
    from matcalc.agent_core.contract import ProtocolContract
    from matcalc.agent_core.inputs import node_needs_ld_library
    from matcalc.agent_core.types import Finding, make_finding

PROTOCOL_ERROR_CODES = {
    "OUTCAR_U_MISMATCH", "OUTCAR_U_MISSING", "OUTCAR_LDAU_LENGTH", "OUTCAR_LDAUL_MISMATCH",
    "OUTCAR_POTCAR_ORDER_MISMATCH", "OUTCAR_POTCAR_VARIANT_MISMATCH",
    "OUTCAR_STAGE_MISMATCH", "OUTCAR_ENCUT_MISMATCH", "OUTCAR_ISMEAR_MISMATCH",
    "OUTCAR_IVDW_MISMATCH", "OUTCAR_NKPTS_MISMATCH", "SINGLE_CORE_MPI",
    "OUTCAR_UNEXPECTED_U",
}

_RE_TOTEN = re.compile(r"free\s+energy\s+TOTEN\s*=\s*([-\d.eE+]+)")
_RE_SIGMA0 = re.compile(r"energy\(sigma->0\)\s*=\s*([-\d.eE+]+)")
_RE_CORES_TOT = re.compile(r"running on\s+(\d+)\s+total cores")
_RE_CORES_MPI = re.compile(r"running\s+(\d+)\s+mpi-ranks")
_NUM_ONLY_LINE = re.compile(r"^[\s\d.eE+\-]+$")


def parse_incar(text: str) -> dict[str, str]:
    """解析 INCAR 文本（去注释、分号多语句、后赋值覆盖先赋值，键大写）。"""
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = re.split(r"[#!]", raw, maxsplit=1)[0]
        for piece in line.split(";"):
            p = piece.strip()
            if not p:
                continue
            m = re.match(r"^([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.+)$", p)
            if m:
                out[m.group(1).upper()] = m.group(2).strip()
    return out


def _parse_float_list(raw: str) -> list[float]:
    vals: list[float] = []
    for tok in (raw or "").split():
        if "*" in tok:
            n_s, v_s = tok.split("*", 1)
            try:
                n, v = int(float(n_s)), float(v_s)
            except ValueError:
                continue
            vals.extend([v] * n)
        else:
            try:
                vals.append(float(tok))
            except ValueError:
                pass
    return vals


def _parse_ldau_vector(text: str, key: str, expected_len: Optional[int] = None) -> list[float]:
    """解析 OUTCAR 里的 LDAUU/LDAUL，兼容 Fortran 多行折行（仅拼接纯数字续行，到 expected_len 即停）。"""
    t = text or ""
    matches = list(re.finditer(rf"^\s*{re.escape(key)}\s*=\s*([^\n]+)$", t, re.M))
    if not matches:
        return []
    last = matches[-1]
    vals = _parse_float_list(last.group(1))
    tail = t[last.end():].splitlines()
    for ln in tail:
        if expected_len is not None and len(vals) >= expected_len:
            break
        s = ln.strip()
        if not s:
            continue
        if "=" in s or not _NUM_ONLY_LINE.match(s):
            break
        vals.extend(_parse_float_list(s))
    return vals[:expected_len] if expected_len is not None else vals


def _extract_titels(text: str) -> list[str]:
    variants: list[str] = []
    for m in re.finditer(r"TITEL\s*=\s*([^\n]+)", text or ""):
        tokens = m.group(1).strip().split()
        if not tokens:
            continue
        cand = tokens[1] if tokens[0].startswith("PAW") and len(tokens) > 1 else tokens[0]
        if cand.upper().startswith("PAW"):
            cand = tokens[1] if len(tokens) > 1 else cand
        variants.append(cand)
    return variants


def _max_force_from_block(text: str) -> Optional[float]:
    blocks = list(re.finditer(r"TOTAL-FORCE\s*\(eV/Angst\)", text or ""))
    if not blocks:
        return None
    tail = text[blocks[-1].end():]
    rows: list[tuple[float, float, float]] = []
    for line in tail.splitlines():
        parts = line.split()
        if len(parts) == 6:
            try:
                vec = (float(parts[3]), float(parts[4]), float(parts[5]))
            except ValueError:
                if rows:
                    break
                continue
            rows.append(vec)
        elif rows:
            break
    if not rows:
        return None
    return max(math.sqrt(fx * fx + fy * fy + fz * fz) for fx, fy, fz in rows)


def _last_moments(text: str) -> list[float]:
    idx = (text or "").rfind("magnetization (x)")
    if idx < 0:
        return []
    vals: list[float] = []
    started = False
    for line in text[idx:].splitlines()[1:]:
        a = line.split()
        if len(a) == 5 and a[0].lstrip("-").isdigit():
            try:
                vals.append(float(a[-1]))
            except ValueError:
                if started:
                    break
                continue
            started = True
        elif started:
            break
    return vals


def parse_outcar(text: str, species_order: Optional[list[str]] = None,
                 vasp_out_text: str = "") -> dict[str, Any]:
    t = text or ""
    totens = [float(x) for x in _RE_TOTEN.findall(t)]
    sig0s = [float(x) for x in _RE_SIGMA0.findall(t)]

    raw_variants = _extract_titels(t)
    n_sp = len(species_order) if species_order else len(raw_variants)
    variants = raw_variants[:n_sp] if n_sp else raw_variants
    titel_symbols = [v.split("_")[0] for v in variants]
    full_titels = [m.group(1).strip() for m in re.finditer(r"TITEL\s*=\s*([^\n]+)", t)][: (n_sp or len(raw_variants))]

    u_list = _parse_ldau_vector(t, "LDAUU", n_sp if species_order else None)
    l_list = _parse_ldau_vector(t, "LDAUL", n_sp if species_order else None)
    u_len_mismatch = bool(u_list) and bool(n_sp) and len(u_list) != n_sp
    l_len_mismatch = bool(l_list) and bool(n_sp) and len(l_list) != n_sp
    u_obs: dict[str, float] = {}
    if u_list and not u_len_mismatch and species_order:
        u_obs = {el: val for el, val in zip(species_order, u_list)}
    elif u_list and not u_len_mismatch and titel_symbols:
        u_obs = {sym: val for sym, val in zip(titel_symbols, u_list)}

    def _int_or_none(pat: str) -> Optional[int]:
        m = re.findall(pat, t)
        return int(m[-1]) if m else None

    def _float_or_none(pat: str) -> Optional[float]:
        m = re.findall(pat, t)
        return float(m[-1]) if m else None

    cores_m = (
        _RE_CORES_MPI.findall(vasp_out_text or "")
        or _RE_CORES_TOT.findall(vasp_out_text or "")
        or _RE_CORES_TOT.findall(t)
        or _RE_CORES_MPI.findall(t)
    )
    cores = int(cores_m[-1]) if cores_m else None

    iters = list(re.finditer(r"Iteration\s+\d+\(\s*\d+\)", t))
    final_elec_segment = t[iters[-1].start():] if iters else t
    elec_conv = "aborting loop because EDIFF is reached" in final_elec_segment
    moments = _last_moments(t)

    err_lines = [ln.strip()[:200] for ln in t.splitlines() if re.search(r"Fatal error|Error EDDDAV|ZBRENT: fatal|Segmentation fault", ln)][:5]

    return {
        "toten_ev": totens[-1] if totens else None,
        "sigma0_ev": sig0s[-1] if sig0s else None,
        "n_toten": len(totens),
        "ionic_steps": t.count("TOTAL-FORCE"),
        "max_force_ev_a": _max_force_from_block(t),
        "ionic_converged": "reached required accuracy" in t,
        "electronic_converged": elec_conv,
        "electronic_converged_count": t.count("aborting loop because EDIFF is reached"),
        "moments": moments,
        "tot_mag": (round(sum(moments), 6) if moments else None),
        "normal_end": "General timing and accounting informations" in t,
        "ismear": _int_or_none(r"\bISMEAR\s*=\s*(-?\d+)"),
        "encut": _float_or_none(r"\bENCUT\s*=\s*([-\d.]+)"),
        "ivdw": _int_or_none(r"\bIVDW\s*=\s*(-?\d+)"),
        "nkpts": _int_or_none(r"NKPTS\s*=\s*(\d+)"),
        "nsw": _int_or_none(r"\bNSW\s*=\s*(-?\d+)"),
        "lmaxmix": _int_or_none(r"\bLMAXMIX\s*=\s*(\d+)"),
        "cores": cores,
        "potcar_variants": variants,
        "potcar_titels_full": full_titels,
        "titel_species": titel_symbols,
        "u_list": u_list,
        "u_observed": u_obs,
        "u_length_mismatch": u_len_mismatch,
        "u_has_line": bool(u_list),
        "l_list": l_list,
        "l_length_mismatch": l_len_mismatch,
        "l_has_line": bool(l_list),
        "error_lines": err_lines,
    }


def audit_job_script(script_text: str, scheduler: str,
                     require_ld_library: bool = False) -> list[Finding]:
    s = script_text or ""
    out: list[Finding] = []
    sched = (scheduler or "").lower()
    if sched == "slurm":
        if "#SBATCH" not in s:
            out.append(make_finding("error", "SCRIPT_SCHEDULER_MISMATCH", "Slurm 脚本缺少 #SBATCH 指令"))
        has_ntasks = bool(re.search(r"#SBATCH\s+(?:-n\s+|--ntasks(?:=|\s+))\s*\d+", s))
        has_mem = bool(re.search(r"#SBATCH\s+--mem(?:ory)?(?:=|\s+)\S+", s, re.I))
        if has_ntasks and not has_mem:
            out.append(make_finding("error", "SLURM_MEM_MISSING",
                                   "Slurm 指定 -n/--ntasks 但未显式给 --mem，会被 MinMemoryCPU 推高导致永远 PENDING"))
        if "mpirun" not in s and "srun" not in s:
            out.append(make_finding("error", "MPI_LAUNCH_MISSING", "作业脚本未见 mpirun/srun 启动命令"))
        if require_ld_library and "LD_LIBRARY_PATH" not in s:
            out.append(make_finding("error", "SLURM_LD_LIBRARY_MISSING",
                                   "该 Slurm 节点需显式补 LD_LIBRARY_PATH（缺新 libstdc++ 会在 SETDIJ 段错误）"))
    elif sched == "torque":
        if "#PBS" not in s:
            out.append(make_finding("error", "SCRIPT_SCHEDULER_MISMATCH", "Torque/PBS 脚本缺少 #PBS 指令"))
        if "mpirun" not in s:
            out.append(make_finding("error", "MPI_LAUNCH_MISSING", "Torque 作业脚本缺 mpirun"))
        if "-machinefile" not in s or "PBS_NODEFILE" not in s:
            out.append(make_finding("error", "TORQUE_MPI_MACHINEFILE_MISSING",
                                   "PBS 多核必须带 -machinefile $PBS_NODEFILE，否则可能单核/错核运行"))
    return out


def audit_input_set(input_dir: os.PathLike | str, contract: ProtocolContract,
                    species_order: list[str], stage: str,
                    require_local_potcar: bool = True,
                    scheduler: str = "slurm",
                    script_name: Optional[str] = None,
                    node_cfg: Optional[dict[str, Any]] = None) -> list[Finding]:
    d = Path(input_dir)
    out: list[Finding] = []
    for fn in ("INCAR", "KPOINTS", "POSCAR"):
        if not (d / fn).is_file():
            out.append(make_finding("error", "INPUT_FILE_MISSING", f"缺少输入文件 {fn}", path=str(d / fn)))
    if out:
        return out

    poscar_text = (d / "POSCAR").read_text(encoding="utf-8", errors="replace")
    plines = poscar_text.splitlines()
    if plines and ("占位" in plines[0] or "placeholder" in plines[0].lower()):
        out.append(make_finding("error", "PLACEHOLDER_POSCAR", "POSCAR 首行带占位标记，拒绝提交真实集群计算"))
    try:
        lines = [ln.strip() for ln in plines if ln.strip()]
        pos_species = lines[5].split()
        if pos_species != list(species_order):
            out.append(make_finding("warn", "POSCAR_SPECIES_LINE_DIFFERS",
                                   f"POSCAR 第6行物种 {pos_species} 与契约物种 {species_order} 不完全一致"))
    except Exception:  # noqa: BLE001
        out.append(make_finding("error", "POSCAR_MALFORMED", "POSCAR 行数不足，无法读取物种行"))

    incar = parse_incar((d / "INCAR").read_text(encoding="utf-8", errors="replace"))
    uv_expect = contract.u_vectors(species_order)
    expect_u = uv_expect["LDAU"] == ".TRUE."
    if expect_u:
        for key in ("LDAUL", "LDAUU", "LDAUJ"):
            if key not in incar:
                out.append(make_finding("error", "LDAU_VECTOR_MISSING", f"开启 +U 但 INCAR 缺 {key}"))
            else:
                vec = _parse_float_list(incar[key])
                if len(vec) != len(species_order):
                    out.append(make_finding("error", "LDAU_VECTOR_LENGTH_MISMATCH",
                                           f"INCAR {key} 长度 {len(vec)} != POSCAR 物种数 {len(species_order)}",
                                           key=key, length=len(vec), species_count=len(species_order)))
        if "LDAUU" in incar:
            u_vec = _parse_float_list(incar["LDAUU"])
            if len(u_vec) == len(species_order):
                for el, val in zip(species_order, u_vec):
                    want = float(contract.u_map.get(el, 0.0))
                    if abs(val - want) > 1e-6:
                        out.append(make_finding("error", "INPUT_U_MISMATCH",
                                               f"INCAR 中 {el} 的 LDAUU={val} 与契约 {want} 不符"))
        if "LDAUL" in incar:
            l_vec = _parse_float_list(incar["LDAUL"])
            if len(l_vec) == len(species_order):
                bad_l = [(el, int(lv), want_l) for el, lv, want_l in zip(species_order, l_vec, uv_expect["LDAUL"])
                         if int(round(lv)) != int(want_l)]
                if bad_l:
                    out.append(make_finding("error", "INPUT_LDAUL_MISMATCH",
                                           f"INCAR LDAUL 通道与契约不符 (元素, 实际, 期望): {bad_l}", bad=bad_l))
    if "ENCUT" in incar:
        try:
            if abs(float(incar["ENCUT"].split()[0]) - contract.encut) > 0.5:
                out.append(make_finding("error", "INPUT_ENCUT_MISMATCH", "INCAR ENCUT 与契约不一致"))
        except (ValueError, IndexError):
            out.append(make_finding("error", "INPUT_INCAR_VALUE_INVALID", "INCAR ENCUT 无法解析"))
    if "ISMEAR" in incar:
        try:
            if int(float(incar["ISMEAR"].split()[0])) != contract.ismear:
                out.append(make_finding("error", "INPUT_ISMEAR_MISMATCH", "INCAR ISMEAR 与契约不一致"))
        except (ValueError, IndexError):
            pass
    if "NSW" in incar:
        try:
            nsw = int(float(incar["NSW"].split()[0]))
            if stage == "static" and nsw != 0:
                out.append(make_finding("error", "INPUT_STAGE_MISMATCH", f"static 阶段但 INCAR NSW={nsw}（非 0）"))
            if stage == "relax" and nsw == 0:
                out.append(make_finding("error", "INPUT_STAGE_MISMATCH", "relax 阶段但 INCAR NSW=0"))
        except (ValueError, IndexError):
            pass

    potcar_file = d / "POTCAR"
    if potcar_file.is_file():
        ptxt = potcar_file.read_text(encoding="utf-8", errors="replace")
        pvars = _extract_titels(ptxt)
        psym = [v.split("_")[0] for v in pvars]
        if psym != list(species_order):
            out.append(make_finding("error", "INPUT_POTCAR_ORDER_MISMATCH",
                                   f"POTCAR TITEL 物种序 {psym} 与 POSCAR 物种序 {species_order} 不一致", observed=psym, expected=species_order))
        if contract.potcar or contract.align_mp:
            for el, pv in zip(species_order, pvars):
                want_v = contract.potcar_for(el)
                if pv != want_v:
                    out.append(make_finding("error", "INPUT_POTCAR_VARIANT_MISMATCH",
                                           f"本地 POTCAR 中 {el} 变体 {pv} 与契约 {want_v} 不符"))
    elif require_local_potcar:
        out.append(make_finding("error", "INPUT_POTCAR_MISSING", "未找到本地 POTCAR（本地拼接模式必须先生成）"))

    script_path: Optional[Path] = None
    candidates = [script_name] if script_name else ["job.pbs", "run.pbs", "run.sbatch", "job.sbatch"]
    for cand in candidates:
        if cand and (d / cand).is_file():
            script_path = d / cand
            break
    if script_path is not None:
        out.extend(audit_job_script(script_path.read_text(encoding="utf-8", errors="replace"),
                                   scheduler=scheduler,
                                   require_ld_library=node_needs_ld_library(node_cfg or {})))
    return out


def audit_outcar(text: str, contract: ProtocolContract, species_order: list[str],
                 stage: str, expected_nkpts: Optional[int] = None,
                 expected_cores: Optional[int] = None, vasp_out_text: str = "",
                 u_tol: float = 0.06) -> list[Finding]:
    d = parse_outcar(text, species_order=species_order, vasp_out_text=vasp_out_text)
    out: list[Finding] = []

    # 1. POTCAR 段序与变体（本引擎生成端就按 potcar_for 拼接，审计端同样严格核对变体）
    if d["titel_species"] and len(d["titel_species"]) == len(species_order):
        got_order = d["titel_species"]
        if got_order != list(species_order):
            out.append(make_finding("error", "OUTCAR_POTCAR_ORDER_MISMATCH",
                                   f"OUTCAR TITEL 物种序 {got_order} 与 POSCAR {list(species_order)} 不一致",
                                   expected=list(species_order), observed=got_order))
        for el, pv in zip(species_order, d["potcar_variants"]):
            want_v = contract.potcar_for(el)
            if pv != want_v:
                out.append(make_finding("error", "OUTCAR_POTCAR_VARIANT_MISMATCH",
                                       f"OUTCAR 中位置物种 {el} 实际赝势为 {pv}，契约要求 {want_v}",
                                       element=el, expected=want_v, observed=pv))
    else:
        out.append(make_finding("warn", "OUTCAR_FIELDS_INCOMPLETE", "OUTCAR 未解析到完整 TITEL 段（无法核验 POTCAR 顺序）"))

    # 2. U 向量全量逐位置比对（漏加、错值、多给未约定 U 一律抓出）
    if d["u_has_line"] and not d["u_length_mismatch"] and len(d["u_list"]) == len(species_order):
        bad = {}
        for i, el in enumerate(species_order):
            got = float(d["u_list"][i])
            want = float(contract.u_map.get(el, 0.0))
            if abs(got - want) > u_tol:
                bad[el] = {"expected": want, "observed": got}
        if bad:
            out.append(make_finding("error", "OUTCAR_U_MISMATCH",
                                   f"OUTCAR 实际 U 与契约逐物种比对不符: {bad}", mismatches=bad, u_list=d["u_list"]))
    else:
        has_u_expected = any(float(v) != 0.0 for v in contract.u_map.values())
        if d["u_length_mismatch"]:
            out.append(make_finding("error", "OUTCAR_LDAU_LENGTH", "OUTCAR 中 LDAUU 个数与物种数不一致"))
        elif has_u_expected and not d["u_has_line"]:
            out.append(make_finding("error", "OUTCAR_U_MISSING", "契约要求 +U，但 OUTCAR 未找到 LDAUU 行"))

    # LDAUL 通道核验（OUTCAR 打印了 LDAUL 时逐位比对）
    if d["l_has_line"] and not d["l_length_mismatch"] and len(d["l_list"]) == len(species_order):
        want_l = contract.u_vectors(species_order)["LDAUL"]
        bad_ch = [(el, int(round(got)), int(wl)) for el, got, wl in zip(species_order, d["l_list"], want_l)
                  if int(round(got)) != int(wl)]
        if bad_ch:
            out.append(make_finding("error", "OUTCAR_LDAUL_MISMATCH",
                                   f"OUTCAR LDAUL 通道与契约不符 (元素, 实际, 期望): {bad_ch}", bad=bad_ch))

    # 3. 标量参数
    if d["encut"] is not None and abs(d["encut"] - contract.encut) > 0.5:
        out.append(make_finding("error", "OUTCAR_ENCUT_MISMATCH", f"OUTCAR ENCUT={d['encut']} != 契约 {contract.encut}"))
    if d["ismear"] is not None and d["ismear"] != contract.ismear:
        out.append(make_finding("error", "OUTCAR_ISMEAR_MISMATCH", f"OUTCAR ISMEAR={d['ismear']} != 契约 {contract.ismear}"))
    if contract.ivdw is not None and d["ivdw"] is not None and d["ivdw"] != contract.ivdw:
        out.append(make_finding("error", "OUTCAR_IVDW_MISMATCH", f"OUTCAR IVDW={d['ivdw']} != 契约 {contract.ivdw}"))
    if expected_nkpts is not None and d["nkpts"] is not None and d["nkpts"] != expected_nkpts:
        out.append(make_finding("error", "OUTCAR_NKPTS_MISMATCH", f"OUTCAR NKPTS={d['nkpts']} != 预期 {expected_nkpts}"))
    want_lmax = contract.u_vectors(species_order)["LMAXMIX"]
    if d["lmaxmix"] is not None and want_lmax == 6 and d["lmaxmix"] != 6:
        out.append(make_finding("warn", "OUTCAR_LMAXMIX_DIFFERS", f"f 体系期望 LMAXMIX=6，OUTCAR 为 {d['lmaxmix']}"))
    missing_scalars = [k for k in ("encut", "ismear", "nsw") if d.get(k) is None]
    if missing_scalars:
        out.append(make_finding("warn", "OUTCAR_FIELDS_INCOMPLETE",
                               f"OUTCAR 缺关键标量字段: {', '.join(missing_scalars)}"))

    # 4. 核数核验
    if expected_cores and expected_cores > 1 and d["cores"] is not None:
        if d["cores"] < 2:
            out.append(make_finding("error", "SINGLE_CORE_MPI",
                                   f"期望多核 {expected_cores}，实际运行核数 {d['cores']}（疑似裸跑 vasp_std）",
                                   expected=expected_cores, observed=d["cores"]))
        elif abs(d["cores"] - expected_cores) > 0:
            out.append(make_finding("warn", "CORE_COUNT_DIFFERS", f"预期 {expected_cores} 核，实际报告 {d['cores']} 核"))

    # 5. 阶段一致性（NSW=-1 属弛豫合法值；static 必须 NSW=0；relax 不能 NSW=0）
    if d["nsw"] is not None:
        if stage == "static" and d["nsw"] != 0:
            out.append(make_finding("error", "OUTCAR_STAGE_MISMATCH", f"期望 static，OUTCAR NSW={d['nsw']} 非 0"))
        elif stage == "relax" and d["nsw"] == 0:
            out.append(make_finding("error", "OUTCAR_STAGE_MISMATCH", "期望 relax，OUTCAR NSW=0"))

    # 6. 收敛与结束状态
    if not d["normal_end"]:
        out.append(make_finding("error", "OUTCAR_NO_NORMAL_END", "OUTCAR 未见正常结束行（General timing...），任务未完成或被中断"))
    if not d["electronic_converged"]:
        out.append(make_finding("error", "OUTCAR_SCF_NOT_CONVERGED", "最后一段电子自洽未出现 EDIFF 收敛标记"))
    if stage == "relax" and not d["ionic_converged"]:
        out.append(make_finding("error", "OUTCAR_IONIC_NOT_CONVERGED", "弛豫未达 required accuracy（离子未收敛）"))

    if d["toten_ev"] is None and d["sigma0_ev"] is None:
        out.append(make_finding("error", "OUTCAR_NO_ENERGY", "OUTCAR 未解析到任何能量行（可能空跑或未进入 SCF）"))
    return out


_NUM_RE = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])")


def _grounded(token: str, verified: list[float]) -> bool:
    try:
        val = float(token)
    except ValueError:
        return True
    low = token.lower()
    if "e" in low:
        mant, exp_s = low.split("e")
        try:
            exp = int(exp_s)
        except ValueError:
            return True
        m_dec = len(mant.split(".")[1]) if "." in mant else 0
        tol = 0.5 * (10.0 ** (-m_dec + exp)) + 1e-12
    else:
        dec = len(token.split(".")[1]) if "." in token else 0
        tol = 0.5 * (10.0 ** (-dec)) + 1e-9
    return any(abs(val - v) <= tol for v in verified)


def check_numeric_grounding(text: str, verified_values: Iterable[float],
                            allowed_small_int_max: int = 3) -> list[float]:
    verified = [float(v) for v in verified_values if v is not None]
    ungrounded: list[float] = []
    for m in _NUM_RE.finditer(text or ""):
        tok = m.group(0)
        val = float(tok)
        if "e" not in tok.lower() and "." not in tok:
            iv = int(val)
            if -abs(allowed_small_int_max) <= iv <= abs(allowed_small_int_max):
                continue
            # 年份豁免仅在后面不紧跟 eV/meV 单位时生效
            if 1900 <= iv <= 2100 and not re.match(r"\s*(?:meV|eV)\b", text[m.end():], re.I):
                continue
        if not _grounded(tok, verified):
            ungrounded.append(val)
    return ungrounded
