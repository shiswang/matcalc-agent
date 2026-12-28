"""LLM 窄插座（可选）：异常归因与结论文案草稿——都带确定性兜底，绝不把自由文本直接变动作。

- 插座 B `diagnose_with_llm`：LLM 输出必须是 JSON，键与值都过求解器白名单+值校验；
- 插座 C `draft_summary_prose`：LLM 文案过数值接地校验，发现未接地数字立即整段回退为确定性模板文本；
- `llm_fn` 由宿主注入（签名 `(prompt: str) -> str`），本包自身不持有 API Key、不发网络请求。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

try:
    from .contract import ALLOWED_SOLVER_TAGS, validate_solver_value
    from .verify import check_numeric_grounding
except ImportError:  # pragma: no cover
    from matcalc.agent_core.contract import ALLOWED_SOLVER_TAGS, validate_solver_value
    from matcalc.agent_core.verify import check_numeric_grounding

LLMFn = Callable[[str], str]


def build_anomaly_packet(branch: dict[str, Any], findings: list,
                         tail_log: str = "", max_chars: int = 4000) -> str:
    """构造有界合法 JSON 证据包（通过缩减字段保证合法且不超 max_chars，绝不硬切 JSON 字符串）。"""
    compact_findings = []
    for f in (findings or [])[:8]:
        if hasattr(f, "to_dict"):
            d = f.to_dict()
        else:
            d = dict(f) if isinstance(f, dict) else {"message": str(f)}
        compact_findings.append({
            "code": d.get("code", "?"), "severity": d.get("severity", "?"),
            "message": str(d.get("message", ""))[:160],
            "detail": {k: v for k, v in (d.get("detail") or {}).items() if k in ("element", "expected", "observed", "mismatches")},
        })

    def _build(tail_n: int, nf: int) -> dict[str, Any]:
        return {
            "branch_id": str(branch.get("id", ""))[:40],
            "attempt": branch.get("attempt"), "stage": branch.get("stage"),
            "audit_class": branch.get("audit_class"),
            "error_codes": list(branch.get("last_error_codes") or [])[:12],
            "findings": compact_findings[:nf],
            "log_tail": (tail_log or "")[-max(0, tail_n):] if tail_n > 0 else "",
            "allowed_solver_keys": sorted(ALLOWED_SOLVER_TAGS),
        }

    tail_n, nf = 1200, len(compact_findings)
    pkt = _build(tail_n, nf)
    s = json.dumps(pkt, ensure_ascii=False)
    while len(s) > max_chars and (nf > 0 or tail_n > 0):
        if tail_n > 0:
            tail_n = 0 if tail_n <= 300 else tail_n // 2
        else:
            nf -= 1
        pkt = _build(tail_n, nf)
        s = json.dumps(pkt, ensure_ascii=False)
    if len(s) > max_chars:
        # 极端极小 max_chars 下，返回最小合法 JSON 对象（仅空字段骨架仍超上限时压 error_codes）
        pkt["error_codes"] = []
        pkt["branch_id"] = pkt["branch_id"][:8]
        s = json.dumps(pkt, ensure_ascii=False)
    return s


def _parse_json_obj(text: str) -> Optional[dict[str, Any]]:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        i, j = t.find("{"), t.rfind("}")
        if 0 <= i < j:
            try:
                obj = json.loads(t[i:j + 1])
                return obj if isinstance(obj, dict) else None
            except ValueError:
                return None
        return None


def diagnose_with_llm(packet_json: str, llm_fn: LLMFn) -> dict[str, Any]:
    """请求 LLM 归因；键与值都经求解器白名单+值校验，非法一律剔除并报告。"""
    prompt = (
        "你是材料计算异常归因助手。以下是某计算分支的有界失败证据包 JSON。\n"
        "只允许返回一个 JSON 对象（不要 Markdown 代码块），字段：\n"
        '  {"suggested_action": "scf_retry"|"ionic_resume"|"ask_human", '
        '"incar_patch": {"键": 数值}, "rationale": "简短中文理由"}\n'
        "铁律：incar_patch 只能包含证据包 allowed_solver_keys 里的纯迭代求解器键且值为合法有限数值；"
        "绝对不要建议修改 ENCUT/ISMEAR/SIGMA/U/MAGMOM/POTCAR/k 点。无法确定或超范围就选 ask_human。\n"
        f"证据包：\n{packet_json}\n"
    )
    try:
        raw = llm_fn(prompt)
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False, "error": f"LLM 调用异常: {e}",
            "fallback_action": {"action": "ASK_HUMAN"},
        }
    obj = _parse_json_obj(str(raw or ""))
    if obj is None:
        return {
            "ok": False, "error": "LLM 未返回合法 JSON",
            "fallback_action": {"action": "ASK_HUMAN"},
            "raw_preview": str(raw)[:200],
        }
    sug = str(obj.get("suggested_action") or "ask_human")
    if sug not in ("scf_retry", "ionic_resume", "ask_human"):
        sug = "ask_human"
    raw_patch = obj.get("incar_patch") if isinstance(obj.get("incar_patch"), dict) else {}
    accepted: dict[str, Any] = {}
    rejected: list[str] = []
    for k, v in raw_patch.items():
        uk = str(k).upper()
        try:
            accepted[uk] = validate_solver_value(uk, v)
        except ValueError:
            rejected.append(str(k))
    if rejected and not accepted and sug != "ask_human":
        sug = "ask_human"
    return {
        "ok": True, "suggested_action": sug,
        "incar_patch": accepted, "rejected_keys": sorted(rejected),
        "rationale": str(obj.get("rationale") or "")[:400],
    }


def _fallback_prose(summary: dict[str, Any]) -> str:
    parts = []
    for gname, g in (summary.get("groups") or {}).items():
        if g.get("value_eV") is not None:
            parts.append(
                f"组 {gname} 结算值 {float(g['value_eV']):.4f} eV（完成度={g.get('complete')}，"
                f"排序置信度={g.get('ranking_confidence')}）。"
            )
        else:
            parts.append(f"组 {gname} 暂无完整数值。")
    if summary.get("simulated"):
        parts.insert(0, "【仿真演示数据，非真实 DFT 结果】")
    return " ".join(parts) or "当前尚无可汇总结算值。"


def collect_verified_numbers(summary: dict[str, Any]) -> list[float]:
    """提取 summary 中所有已核验数值（协议参数、组/方程能量、逐分支能量、DOS/AIMD/Arrhenius/Bader/NEB）。"""
    verified: set[float] = set()
    c = summary.get("contract") or {}
    if isinstance(c, dict):
        for key in ("encut", "ismear", "sigma", "ivdw", "ediff", "ediffg", "kspacing", "mp_reciprocal_density", "ispin"):
            if c.get(key) is not None:
                val = float(c[key])
                verified.add(val)
                if key == "ediffg":
                    verified.add(abs(val))
        if str(c.get("scheme", "")).lower().startswith("r2scan") and c.get("align_mp") and c.get("kpoints_grid") is None and c.get("kspacing") is None:
            verified.add(0.22)
        if c.get("kpoints_grid") is None and c.get("kspacing") is None and (
            c.get("kpoints_mode") == "mp" or (c.get("kpoints_mode", "auto") == "auto" and c.get("align_mp"))
        ):
            verified.update({64.0, 100.0, 200.0})
        for k_int in (c.get("kpoints_grid") or []):
            if k_int is not None:
                verified.add(float(k_int))
        for u_val in (c.get("u_map") or {}).values():
            if u_val is not None:
                verified.add(float(u_val))
        for m_val in (c.get("magmom") or {}).values():
            if m_val is not None:
                verified.add(float(m_val))
    for g in (summary.get("groups") or {}).values():
        for key in ("value_eV", "min_peer_gap_eV"):
            if g.get(key) is not None:
                verified.add(float(g[key]))
        for r in (g.get("rows") or []):
            for key in ("energy_eV", "toten_eV", "sigma0_eV", "relax_static_mag_shift_uB", "relax_static_dE_eV"):
                if r.get(key) is not None:
                    verified.add(float(r[key]))
    for r in (summary.get("rows") or []):
        for key in ("energy_eV", "toten_eV", "sigma0_eV"):
            if r.get(key) is not None:
                verified.add(float(r[key]))
    for dr in (summary.get("dos_results") or {}).values():
        for key in ("energy_eV", "band_gap_eV", "cbm_eV", "vbm_eV", "efermi_eV"):
            if dr.get(key) is not None:
                verified.add(float(dr[key]))
    for ar in (summary.get("aimd_results") or {}).values():
        for key in ("completed_steps", "target_steps", "mean_temp_K", "std_temp_K", "target_temp_K", "potim_fs"):
            if ar.get(key) is not None:
                verified.add(float(ar[key]))
        diff = ar.get("diffusion") or {}
        if isinstance(diff, dict):
            for key in ("n_ions", "total_time_ps", "fit_R2", "msd_last_A2", "D_A2_per_ps",
                        "D_cm2_per_s", "D_m2_per_s", "sigma_mS_per_cm", "sigma_S_per_m"):
                if diff.get(key) is not None:
                    verified.add(float(diff[key]))
    for arr in (summary.get("arrhenius_results") or {}).values():
        for key in ("points_count", "distinct_temps_count", "Ea_eV", "D0_A2_per_ps", "D0_cm2_per_s",
                    "fit_R2", "extrap_temp_K", "D_extrap_cm2_per_s", "sigma_extrap_mS_per_cm"):
            if arr.get(key) is not None:
                verified.add(float(arr[key]))
    for br in (summary.get("bader_results") or {}).values():
        for key in ("energy_eV", "n_atoms", "total_electrons", "vacuum_charge", "total_dq_sum"):
            if br.get(key) is not None:
                verified.add(float(br[key]))
        for sp_st in (br.get("species_stats") or {}).values():
            for key in ("mean_dq", "min_dq", "max_dq"):
                if sp_st.get(key) is not None:
                    verified.add(float(sp_st[key]))
    for nr in (summary.get("neb_results") or {}).values():
        for key in ("n_images", "init_energy_eV", "final_energy_eV", "saddle_energy_eV",
                    "forward_barrier_eV", "reverse_barrier_eV", "reaction_energy_eV", "max_force_eV_A"):
            if nr.get(key) is not None:
                verified.add(float(nr[key]))
        for img in (nr.get("images") or []):
            if img.get("energy_eV") is not None:
                verified.add(float(img["energy_eV"]))
            if img.get("max_force_eV_A") is not None:
                verified.add(float(img["max_force_eV_A"]))
    for eq in (summary.get("equations") or {}).values():
        for key in ("value_eV", "min_peer_gap_eV"):
            if eq.get(key) is not None:
                verified.add(float(eq[key]))
    return sorted(verified)


def draft_summary_prose(summary: dict[str, Any], llm_fn: Optional[LLMFn] = None) -> dict[str, Any]:
    """LLM 生成文字总结 + 确定性数值接地门禁；任一数字对不上则整段弃用模型稿。"""
    fallback = _fallback_prose(summary)
    verified_numbers = collect_verified_numbers(summary)

    if llm_fn is None:
        return {"text": fallback, "grounded": True, "used_llm": False, "ungrounded_numbers": []}

    data_brief = json.dumps({
        "simulated": summary.get("simulated"),
        "complete": summary.get("complete"),
        "groups": {k: {kk: v.get(kk) for kk in ("value_eV", "complete", "ranking_confidence", "min_peer_gap_eV")}
                   for k, v in (summary.get("groups") or {}).items()},
        "rows": [{"branch_id": r.get("branch_id"), "energy_eV": r.get("energy_eV")} for r in (summary.get("rows") or [])[:30]],
    }, ensure_ascii=False)
    prompt = (
        "请用不超过 250 字中文总结下面这份材料计算结果（面向科研人员）。\n"
        "严格要求：不得编造或心算任何未在给定 JSON 中出现的数值；可引用原有数值；解释置信度提示含义。\n"
        f"JSON：\n{data_brief}\n"
    )
    try:
        prose = str(llm_fn(prompt) or "").strip()
    except Exception:
        return {"text": fallback, "grounded": False, "used_llm": False, "ungrounded_numbers": [],
                "error": "llm_failed_fallback"}
    ungrounded = check_numeric_grounding(prose, verified_numbers)
    if ungrounded:
        return {
            "text": fallback, "grounded": False, "used_llm": False,
            "ungrounded_numbers": ungrounded, "rejected_llm_text": prose[:600],
        }
    return {"text": prose, "grounded": True, "used_llm": True, "ungrounded_numbers": []}
