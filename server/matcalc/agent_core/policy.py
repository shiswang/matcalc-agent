"""纯函数决策策略：白名单修复阶梯、闸门生命周期（常驻 vs 一次性事件）、预检隔离与分支下一动作。

闸门语义：
- 常驻政策闸门（STANDING_GATE_KINDS：node_quarantine / non_mp_u / submit_approval）：
  按 (kind, branch, contract_hash) 稳定 ID，一旦获批在该契约下持续有效（用于防重复打扰人工提交确认）；
- 一次性事件闸门（protocol_violation / scheduler_failure / retry_exhausted / submit_failed /
  collect_failed / input_invalid）：每次失败实例分配唯一新 gate_id，消费后落 status="consumed"，
  绝不自动重放旧批准——每次再失败必须重新由人拍板。
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Optional

try:
    from .contract import ProtocolContract
    from .verify import PROTOCOL_ERROR_CODES
except ImportError:  # pragma: no cover
    from matcalc.agent_core.contract import ProtocolContract
    from matcalc.agent_core.verify import PROTOCOL_ERROR_CODES

STANDING_GATE_KINDS = {"node_quarantine", "non_mp_u", "submit_approval"}

SCF_RUNGS: list[dict[str, Any]] = [
    {},
    {"NELM": 240},
    {"NELM": 240, "ALGO": "Normal", "AMIX": 0.2, "BMIX": 0.0001, "AMIX_MAG": 0.8, "BMIX_MAG": 0.0001},
]

DEFAULT_BUDGETS: dict[str, int] = {
    "max_scf_retries": 2,
    "max_ionic_resumes": 2,
    "max_aimd_resumes": 3,
    "max_parallel_jobs": 16,
}

DEFAULT_QUARANTINED_VASP_NODES = {"hzw"}
MAX_COLLECT_ATTEMPTS = 8
MAX_SUBMIT_UNCONFIRMED = 5


def scf_overrides_for_retry(retry_number: int) -> dict[str, Any]:
    r = int(retry_number)
    if r <= 0:
        return {}
    if r == 1:
        return dict(SCF_RUNGS[1])
    return dict(SCF_RUNGS[2])


def classify_outcar_failure(findings: list) -> str:
    codes = {f.code for f in findings if getattr(f, "severity", "") == "error"}
    if not codes:
        return "ok"
    if codes & PROTOCOL_ERROR_CODES:
        return "protocol_violation"
    if "AIMD_ZERO_STEPS" in codes:
        return "aborted_or_crash"
    if "AIMD_STEPS_INCOMPLETE" in codes and codes <= {
        "AIMD_STEPS_INCOMPLETE", "OUTCAR_NO_NORMAL_END", "OUTCAR_SCF_NOT_CONVERGED",
    }:
        return "aimd_incomplete"
    if codes <= {"OUTCAR_SCF_NOT_CONVERGED"}:
        return "scf_failed"
    if codes <= {"OUTCAR_IONIC_NOT_CONVERGED"}:
        return "ionic_not_converged"
    if "OUTCAR_SCF_NOT_CONVERGED" in codes and codes <= {
        "OUTCAR_NO_NORMAL_END", "OUTCAR_SCF_NOT_CONVERGED", "OUTCAR_IONIC_NOT_CONVERGED",
    }:
        return "scf_failed"
    if codes <= {"OUTCAR_NO_NORMAL_END", "OUTCAR_NO_ENERGY"}:
        return "aborted_or_crash"
    return "other_error"


def make_gate_id(kind: str, branch_id: str, contract_hash: str, seq: Optional[int] = None) -> str:
    raw = f"{kind}|{branch_id}|{contract_hash}" + ("" if seq is None else f"|{int(seq)}")
    return f"{kind}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


_GATE_TEXT = {
    "node_quarantine": (
        "目标节点在 VASP 批处理隔离名单（历史 SIGSEGV 未根除）",
        [{"label": "确认放行到该节点", "choice": "approve"}, {"label": "放弃此分支", "choice": "abort"}],
    ),
    "non_mp_u": (
        "当前使用的 DFT+U 来自建议表而非 MP 官方或用户已确认值",
        [{"label": "确认采用此 U 值", "choice": "approve"}, {"label": "放弃此分支", "choice": "abort"}],
    ),
    "submit_approval": (
        "输入已通过确定性审计，当前 auto_submit=False，是否放行提交该计算？",
        [{"label": "放行提交", "choice": "approve"}, {"label": "暂不提交/放弃", "choice": "abort"}],
    ),
    "retry_exhausted": (
        "自动修复阶梯（SCF 混合参数或离子续算）已耗尽仍未收敛",
        [{"label": "追加一次修复预算再试", "choice": "retry_once_more"}, {"label": "标记失败并停止", "choice": "abort"}],
    ),
    "protocol_violation": (
        "OUTCAR 协议核验失败（U/POTCAR/展宽/截断能/阶段/核数与契约不符），重投同参数无意义",
        [{"label": "我已知情，授权重跑一次", "choice": "retry_once_more"},
         {"label": "仅重新下载原远端产物复核（不重算）", "choice": "retry_collect"},
         {"label": "停止该分支待人工修", "choice": "abort"}],
    ),
    "scheduler_failure": (
        "集群调度层异常退出或调度记录缺失（如 OOM/TIMEOUT/SIGSEGV/作业号查不到）",
        [{"label": "授权重新提交一次", "choice": "retry_once_more"},
         {"label": "仅尝试下载原远端目录产物核验", "choice": "retry_collect"},
         {"label": "放弃该分支", "choice": "abort"}],
    ),
    "submit_failed": (
        "提交或上传被明确拒绝（非 SSH 超时类：如 sbatch 分区/账户拒绝、远端 POTCAR 拼错、权限失败），未进入运行",
        [{"label": "问题已排查，批准新建 attempt 重新提交", "choice": "retry_submit"},
         {"label": "放弃该分支", "choice": "abort"}],
    ),
    "collect_failed": (
        "作业已结束，但多次退避后仍未能把远端 OUTCAR 完整回收到本地（产物未下载，不是计算本身失败）",
        [{"label": "仅重试下载产物（绝不重算）", "choice": "retry_collect"},
         {"label": "放弃该分支", "choice": "abort"}],
    ),
    "input_invalid": (
        "本地输入预检未通过确定性规则审计",
        [{"label": "我已知情，确认放行当前输入", "choice": "approve"}, {"label": "放弃该分支", "choice": "abort"}],
    ),
}


def build_gate(kind: str, branch_id: str, contract_hash: str,
               meta: Optional[dict[str, Any]] = None, seq: Optional[int] = None) -> dict[str, Any]:
    title, options = _GATE_TEXT.get(kind, ("需要人工决策", [{"label": "批准", "choice": "approve"}, {"label": "放弃", "choice": "abort"}]))
    return {
        "gate_id": make_gate_id(kind, branch_id, contract_hash, seq=seq),
        "kind": kind,
        "branch_id": branch_id,
        "contract_hash": contract_hash,
        "seq": seq,
        "standing": kind in STANDING_GATE_KINDS,
        "status": "open",
        "question": title,
        "options": options,
        "meta": dict(meta or {}),
    }


def preflight_gates(contract: ProtocolContract, node_name: str, branch_id: str,
                    contract_hash: str, gates: dict[str, dict],
                    node_cfg: Optional[dict[str, Any]] = None,
                    quarantine: Optional[set[str]] = None) -> list[dict[str, Any]]:
    qset = set(DEFAULT_QUARANTINED_VASP_NODES if quarantine is None else quarantine)
    if node_cfg and node_cfg.get("vasp_quarantined") is True:
        qset.add(node_name)
    elif node_cfg and node_cfg.get("vasp_quarantined") is False:
        qset.discard(node_name)
    cand: list[str] = []
    if node_name in qset:
        cand.append("node_quarantine")
    has_u = any(float(u) != 0.0 for u in contract.u_map.values())
    if has_u and contract.u_source not in ("mp_official", "user_confirmed"):
        cand.append("non_mp_u")
    out: list[dict[str, Any]] = []
    for kind in cand:
        gid = make_gate_id(kind, branch_id, contract_hash)
        rec = gates.get(gid)
        if rec and rec.get("status") == "approved":
            continue
        out.append(build_gate(kind, branch_id, contract_hash, meta={"node": node_name, "u_source": contract.u_source}))
    return out


def is_gate_approved(gates: dict[str, dict], kind: str, branch_id: str, contract_hash: str) -> bool:
    gid = make_gate_id(kind, branch_id, contract_hash)
    return gates.get(gid, {}).get("status") == "approved"


def approve_gate_record(ledger: dict[str, Any], gate_id: str, choice: str,
                        by: str = "user", current_contract_hash: Optional[str] = None) -> dict[str, Any]:
    rec = (ledger.get("gates") or {}).get(gate_id)
    if not rec:
        return {"ok": False, "error": f"未找到闸门 {gate_id}"}
    if rec.get("status") == "consumed":
        return {"ok": False, "error": "该一次性事件闸门已被消费，不能重复批准；若再次发生同类问题会生成新闸门"}
    ch_now = current_contract_hash or ledger.get("contract_hash")
    if ch_now and rec.get("contract_hash") and rec["contract_hash"] != ch_now:
        return {"ok": False, "error": "契约哈希已变更（物理参数已改），旧审批失效，请重新审核当前输入"}
    if ledger.get("contract_hash") and current_contract_hash and ledger["contract_hash"] != current_contract_hash:
        return {"ok": False, "error": "提交时契约与账本契约不一致"}
    if rec.get("status") == "approved":
        if rec.get("choice") == choice:
            return {"ok": True, "idempotent": True, "gate": rec}
        return {"ok": False, "error": f"闸门已批准为 {rec.get('choice')}，不能改批为 {choice}"}
    rec["status"] = "approved"
    rec["choice"] = choice
    rec["by"] = by
    rec["approved_ts"] = time.time()
    return {"ok": True, "gate": rec}


def apply_gate_choice(br: dict[str, Any], gate: dict[str, Any]) -> dict[str, Any]:
    """消费已批准闸门选择并修改分支状态（不负责 ledger gates 状态落 consumed，由调用方标记）。"""
    choice = gate.get("choice", "approve")
    kind = gate.get("kind")
    meta = gate.get("meta") or {}
    br.pop("gate_id", None)
    br.pop("gate_kind", None)

    if choice in ("abort", "reject", "cancel"):
        br["status"] = "failed_terminal"
        br["terminal_reason"] = f"用户选择 {choice}（闸门 {kind}）"
        return br

    if choice == "retry_collect":
        br["status"] = "ready_collect"
        br["collect_attempts"] = 0
        br["next_collect_ts"] = 0.0
        br["recollect_seq"] = int(br.get("recollect_seq", 0)) + 1
        return br

    if choice == "retry_submit":
        br["status"] = "inputs_ready"
        br["submit_error"] = None
        br["submit_unconfirmed_count"] = 0
        br["input_audit_errors"] = []
        return br

    if kind == "input_invalid" and choice == "approve":
        br["input_audit_errors"] = []

    resume = meta.get("resume_status") or br.get("resume_status") or "inputs_ready"
    br["status"] = resume

    if kind == "retry_exhausted" and choice == "retry_once_more":
        axis = meta.get("axis") or (
            "aimd" if br.get("last_audit_class") == "aimd_incomplete"
            else ("ionic" if br.get("last_audit_class") == "ionic_not_converged" else "scf")
        )
        if axis == "aimd":
            br["extra_aimd_budget"] = int(br.get("extra_aimd_budget", 0)) + 1
            if not br.get("last_contcar_path"):
                br["status"] = "ready_collect"
                br["collect_attempts"] = 0
                br["next_collect_ts"] = 0.0
                br["recollect_seq"] = int(br.get("recollect_seq", 0)) + 1
        elif axis == "ionic":
            br["extra_ionic_budget"] = int(br.get("extra_ionic_budget", 0)) + 1
            if not br.get("last_contcar_path"):
                # 缺 CONTCAR 时先尝试重新回收，绝不空自增预算
                br["status"] = "ready_collect"
                br["collect_attempts"] = 0
                br["next_collect_ts"] = 0.0
                br["recollect_seq"] = int(br.get("recollect_seq", 0)) + 1
        else:
            br["extra_scf_budget"] = int(br.get("extra_scf_budget", 0)) + 1
    elif choice == "retry_once_more" and kind in ("protocol_violation", "scheduler_failure"):
        br["status"] = "inputs_ready"
    return br


def decide_next(br: dict[str, Any], contract: ProtocolContract, budgets: dict[str, int],
                gates: dict[str, dict], auto_submit: bool, contract_hash: str,
                node_name: str, node_cfg: Optional[dict[str, Any]] = None,
                active_jobs_count: int = 0,
                dep_status: Optional[str] = None,
                dep_target: Optional[str] = None) -> dict[str, Any]:
    bid = br.get("id", "")
    st = br.get("status", "planned")

    def act(action: str, **kw: Any) -> dict[str, Any]:
        return {"branch_id": bid, "action": action, **kw}

    if st in ("verified", "reused", "failed_terminal"):
        return act("NOOP")
    if st in ("planned", "inputs_ready"):
        if dep_status == "failed":
            return act("ABORT_FAILED_DEP", failed_dep=dep_target)
        if dep_status == "waiting":
            return act("WAIT_DEPENDENCY", waiting_on=dep_target)
    if st == "planned":
        return act("GENERATE_INPUT")
    if st == "waiting_human":
        gid = br.get("gate_id")
        g = gates.get(gid) if gid else None
        if g and g.get("status") == "approved":
            return act("CONSUME_GATE", gate=g)
        return act("WAIT_GATE", gate_id=gid)

    if st == "submitting":
        return act("SUBMIT", resume_attempt=True)
    if st in ("submitted", "running"):
        return act("POLL")
    if st == "ready_collect":
        if int(br.get("collect_attempts", 0)) >= MAX_COLLECT_ATTEMPTS:
            return act("ASK_HUMAN", gate=build_gate("collect_failed", bid, contract_hash, meta={
                "resume_status": "ready_collect", "collect_attempts": br.get("collect_attempts"),
            }))
        if float(br.get("next_collect_ts") or 0.0) > time.time():
            return act("WAIT_BACKOFF")
        return act("COLLECT")

    if st == "submit_failed":
        return act("ASK_HUMAN", gate=build_gate("submit_failed", bid, contract_hash, meta={
            "resume_status": "inputs_ready", "submit_error": str(br.get("submit_error") or "")[:200],
        }))

    if st == "inputs_ready":
        pre_errors = br.get("input_audit_errors") or []
        if pre_errors:
            return act("ASK_HUMAN", gate=build_gate("input_invalid", bid, contract_hash, meta={
                "resume_status": "inputs_ready", "errors": pre_errors[:10],
            }))

        pg = preflight_gates(contract, node_name, bid, contract_hash, gates, node_cfg=node_cfg)
        if pg:
            return act("ASK_HUMAN", gate=pg[0])

        if br.get("existing_outcar") and not br.get("existing_outcar_audited"):
            return act("AUDIT_EXISTING")

        sub_gid = make_gate_id("submit_approval", bid, contract_hash)
        if not auto_submit:
            if sub_gid not in gates or gates[sub_gid].get("status") != "approved":
                return act("ASK_HUMAN", gate=build_gate("submit_approval", bid, contract_hash,
                                                        meta={"resume_status": "inputs_ready"}))

        max_par = int(budgets.get("max_parallel_jobs", 16))
        if active_jobs_count >= max_par:
            return act("WAIT_CAPACITY")
        return act("SUBMIT")

    if st == "audited":
        cls = br.get("audit_class") or "other_error"
        if cls == "ok":
            if br.get("stage") == "relax" and br.get("want_static", True) and not br.get("static_child_spawned"):
                return act("FAN_OUT_STATIC")
            if br.get("want_dos") and not br.get("dos_child_spawned") and br.get("stage") in ("relax", "static"):
                return act("FAN_OUT_DOS")
            if br.get("want_bader") and not br.get("bader_child_spawned") and br.get("stage") in ("relax", "static"):
                return act("FAN_OUT_BADER")
            return act("MARK_VERIFIED")

        if cls == "scf_failed":
            max_r = int(budgets.get("max_scf_retries", 2)) + int(br.get("extra_scf_budget", 0))
            used = int(br.get("scf_retries", 0))
            if used < max_r:
                return act("RETRY_SCF", overrides=scf_overrides_for_retry(used + 1), next_retry_index=used + 1)
            return act("ASK_HUMAN", gate=build_gate("retry_exhausted", bid, contract_hash, meta={
                "resume_status": "audited", "axis": "scf", "used": used,
            }))

        if cls == "ionic_not_converged":
            max_r = int(budgets.get("max_ionic_resumes", 2)) + int(br.get("extra_ionic_budget", 0))
            used = int(br.get("ionic_resumes", 0))
            if br.get("stage") == "neb":
                if used < max_r and br.get("last_neb_contcars"):
                    return act("RESUME_NEB", next_resume_index=used + 1)
            elif used < max_r and br.get("last_contcar_path"):
                return act("RESUME_IONIC", next_resume_index=used + 1)
            return act("ASK_HUMAN", gate=build_gate("retry_exhausted", bid, contract_hash, meta={
                "resume_status": "audited", "axis": "ionic", "used": used,
            }))

        if cls == "aimd_incomplete":
            max_r = int(budgets.get("max_aimd_resumes", 3)) + int(br.get("extra_aimd_budget", 0))
            used = int(br.get("aimd_resumes", 0))
            if used < max_r and br.get("last_contcar_path"):
                return act("RESUME_AIMD", next_resume_index=used + 1)
            return act("ASK_HUMAN", gate=build_gate("retry_exhausted", bid, contract_hash, meta={
                "resume_status": "audited", "axis": "aimd", "used": used,
            }))

        if cls == "protocol_violation":
            g = build_gate("protocol_violation", bid, contract_hash, meta={
                "resume_status": "inputs_ready", "codes": br.get("last_error_codes", []),
            })
        else:
            g = build_gate("scheduler_failure", bid, contract_hash, meta={
                "resume_status": "inputs_ready", "audit_class": cls,
            })
        return act("ASK_HUMAN", gate=g)

    return act("NOOP", note=f"unhandled status {st}")
