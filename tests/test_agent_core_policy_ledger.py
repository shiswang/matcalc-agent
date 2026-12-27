"""AgentCore 策略与账本测试：有界修复、闸门绑定哈希、文件锁 CAS 与回滚。"""
import copy
import json
from pathlib import Path

import pytest

from server.matcalc.agent_core.contract import PHYSICS_LOCKED_TAGS, ProtocolContract
from server.matcalc.agent_core.ledger import RevisionConflictError, RunLedger
from server.matcalc.agent_core.policy import (
    apply_gate_choice,
    approve_gate_record,
    classify_outcar_failure,
    make_gate_id,
    preflight_gates,
    scf_overrides_for_retry,
)
from server.matcalc.agent_core.types import make_finding
from server.matcalc.agent_core.inputs import render_incar


def test_scf_ladder_only_touches_solver_knobs_and_preserves_fingerprint():
    base = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    assert scf_overrides_for_retry(0) == {}
    r1 = scf_overrides_for_retry(1)
    assert r1["NELM"] == 240
    r2 = scf_overrides_for_retry(2)
    assert r2["NELM"] == 240 and "AMIX" in r2 and "BMIX" in r2
    for r in (r1, r2):
        assert not (set(r) & PHYSICS_LOCKED_TAGS)
        merged = dict(base.extra_incar)
        merged.update(r)
        retry_c = ProtocolContract.from_dict({**base.to_dict(), "extra_incar": merged})
        assert retry_c.physics_fingerprint() == base.physics_fingerprint()
        render_incar(base, ["Na", "Mn", "O"], "static", overrides=r)


def test_classify_outcar_failure_protocol_first_and_separates_crash_from_scf():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    scf_only = [make_finding("error", "OUTCAR_SCF_NOT_CONVERGED", "x")]
    assert classify_outcar_failure(scf_only) == "scf_failed"
    scf_and_ionic = scf_only + [make_finding("error", "OUTCAR_IONIC_NOT_CONVERGED", "y")]
    assert classify_outcar_failure(scf_and_ionic) == "scf_failed"

    ionic = [make_finding("error", "OUTCAR_IONIC_NOT_CONVERGED", "x")]
    assert classify_outcar_failure(ionic) == "ionic_not_converged"

    # U 错配 + SCF 未收敛同时出现：协议违规优先，绝不自动重投
    both = scf_only + [make_finding("error", "OUTCAR_U_MISMATCH", "u")]
    assert classify_outcar_failure(both) == "protocol_violation"

    crash = [make_finding("error", "OUTCAR_NO_NORMAL_END", "no end")]
    assert classify_outcar_failure(crash) == "aborted_or_crash"
    assert classify_outcar_failure([]) == "ok"


def test_preflight_gates_quarantine_and_non_mp_u_with_approval():
    c_advisory = ProtocolContract(u_map={"Mn": 4.0}, u_source="advisory")
    gates = preflight_gates(c_advisory, node_name="hzw", branch_id="b1",
                            contract_hash="H1", gates={})
    kinds = {g["kind"] for g in gates}
    assert kinds == {"node_quarantine", "non_mp_u"}
    for g in gates:
        g["status"] = "approved"
        gates_map = {g["gate_id"]: g}
        again = preflight_gates(c_advisory, node_name="hzw", branch_id="b1",
                                contract_hash="H1", gates=gates_map)
        assert g["kind"] not in {x["kind"] for x in again}

    # b1 的批准绝不影响 b2
    only_b1 = {make_gate_id("node_quarantine", "b1", "H1"): {"gate_id": make_gate_id("node_quarantine", "b1", "H1"), "status": "approved"}}
    b2_gates = preflight_gates(c_advisory, node_name="hzw", branch_id="b2",
                               contract_hash="H1", gates=only_b1)
    assert "node_quarantine" in {g["kind"] for g in b2_gates}


def test_approve_gate_rejects_stale_contract_hash():
    ch1 = "a" * 64
    gid = make_gate_id("submit_approval", "b1", ch1)
    ledger = {"contract_hash": ch1, "gates": {gid: {"gate_id": gid, "kind": "submit_approval", "status": "open", "contract_hash": ch1}}}
    res = approve_gate_record(ledger, gid, choice="approve", by="tester", current_contract_hash=ch1)
    assert res["ok"] is True
    assert ledger["gates"][gid]["status"] == "approved"

    ledger2 = {"contract_hash": "b" * 64, "gates": {gid: {"gate_id": gid, "kind": "submit_approval", "status": "open", "contract_hash": ch1}}}
    res2 = approve_gate_record(ledger2, gid, choice="approve", by="tester", current_contract_hash="b" * 64)
    assert res2["ok"] is False
    assert "契约" in res2["error"]


def test_apply_gate_choice_resume_and_abort_and_extra_budget():
    gate = {"gate_id": "g1", "kind": "retry_exhausted", "branch_id": "b1", "status": "approved", "choice": "retry_once_more", "meta": {"resume_status": "audited"}}
    br = {"id": "b1", "status": "waiting_human", "gate_id": "g1"}
    apply_gate_choice(br, gate)
    assert br["status"] == "audited"
    assert br.get("extra_scf_budget", 0) >= 1
    assert "gate_id" not in br or br["gate_id"] is None

    br2 = {"id": "b2", "status": "waiting_human", "gate_id": "g2"}
    g_abort = {"gate_id": "g2", "kind": "protocol_violation", "status": "approved", "choice": "abort", "meta": {"resume_status": "audited"}}
    apply_gate_choice(br2, g_abort)
    assert br2["status"] == "failed_terminal"


def test_ledger_transaction_cas_and_rollback_on_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    led = RunLedger("pytest_proj", "run1")
    assert led.path.is_relative_to(tmp_path)
    s0 = led.create({"project": "pytest_proj", "run_id": "run1", "branches": {}})
    assert s0["revision"] == 1

    # CAS 正确
    with led.edit(expected_revision=1) as st:
        st["branches"]["b1"] = {"status": "planned"}
    assert led.load()["revision"] == 2

    # 陈旧 expected_revision 拒绝写，文件字节不变
    before = led.path.read_bytes()
    with pytest.raises(RevisionConflictError):
        with led.edit(expected_revision=1) as st:
            st["branches"]["b2"] = {"status": "planned"}
    assert led.path.read_bytes() == before

    # 块内抛异常整体回滚，revision 不变、内容不变
    with pytest.raises(RuntimeError):
        with led.edit() as st:
            st["branches"]["b1"]["status"] = "corrupted"
            raise RuntimeError("boom")
    assert led.path.read_bytes() == before

    # create 幂等：再次 create 不覆盖已有进度
    again = led.create({"project": "pytest_proj", "run_id": "run1", "branches": {}})
    assert again["revision"] == 2 and "b1" in again["branches"]


def test_ledger_path_traversal_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    for proj, rid in [("../evil", "r"), ("a/b", "r"), ("p", "x\\y"), ("p", "..")]:
        with pytest.raises(ValueError):
            RunLedger(proj, rid)
