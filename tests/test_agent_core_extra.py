"""AgentCore 扩展测试：预算耗尽恢复、离子续算、并发锁、LLM 插座、CLI 子进程。"""
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.engine import Engine
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.sockets import (
    build_anomaly_packet,
    diagnose_with_llm,
    draft_summary_prose,
)

REPO = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO / "scripts" / "agent_core.py"


def _poscar_text(offset=0.0):
    from pymatgen.core import Lattice, Structure
    from server.matcalc.structures import _to_vasp5_poscar
    st = Structure(Lattice.cubic(5.0), ["Na", "Mn", "O"], [[offset, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
    return _to_vasp5_poscar(st)


def _contract():
    return {
        "name": "extra_test", "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
        "u_map": {"Mn": 3.9}, "u_source": "mp_official", "kpoints_grid": [5, 5, 1],
    }


def test_retry_exhausted_human_grants_extra_budget_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    # 3 次 SC F 失败（初始 + 2 次预算内重试都失败），第 4 次（人工追加预算）成功
    b = SimulatedBackend(behaviors={"r1": ["scf_fail", "scf_fail", "scf_fail", "ok"]})
    eng = Engine(backend=b)
    spec = {
        "project": "pytest_ac_exh", "run_id": "exh1", "node": "simnode", "auto_submit": True,
        "contract": _contract(), "budgets": {"max_scf_retries": 2},
        "branches": [{"id": "r1", "stage": "static", "want_static": False, "poscar_text": _poscar_text()}],
    }
    eng.init_run(spec)
    w1 = eng.run_loop("pytest_ac_exh", "exh1", poll_interval=0)
    assert w1["reason"] == "human_gate"
    g = next(x for x in w1["gates"] if x["kind"] == "retry_exhausted")
    assert b.actual_sbatch_count == 3  # 初始 + 2 次预算内重试，严格停在预算上限

    r = eng.approve("pytest_ac_exh", "exh1", g["gate_id"], choice="retry_once_more")
    assert r["ok"] is True
    w2 = eng.run_loop("pytest_ac_exh", "exh1", poll_interval=0)
    assert w2["reason"] == "done"
    assert b.actual_sbatch_count == 4
    st = RunLedger("pytest_ac_exh", "exh1").load()
    assert st["branches"]["r1"]["status"] == "verified"
    assert st["branches"]["r1"]["attempt"] == 4
    # 第 3、4 次 attempt 应该都用上了 NELM=240 + 保守混合（不可变目录各自独立）
    inc4 = (Path(st["branches"]["r1"]["verified_evidence"]["outcar_path"]).parent.parent / "input" / "INCAR").read_text(encoding="utf-8")
    assert "NELM = 240" in inc4 and "AMIX = 0.2" in inc4


def test_ionic_non_convergence_resumes_from_contcar(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend(behaviors={"rlx": ["ionic_fail", "ok"]})
    eng = Engine(backend=b)
    spec = {
        "project": "pytest_ac_ion", "run_id": "ion1", "node": "simnode", "auto_submit": True,
        "contract": _contract(),
        "branches": [{"id": "rlx", "stage": "relax", "want_static": True, "poscar_text": _poscar_text()}],
    }
    eng.init_run(spec)
    w = eng.run_loop("pytest_ac_ion", "ion1", poll_interval=0)
    assert w["reason"] == "done"
    st = RunLedger("pytest_ac_ion", "ion1").load()
    rlx = st["branches"]["rlx"]
    assert rlx["ionic_resumes"] == 1
    assert rlx["status"] == "verified"
    # 第 2 次 attempt 的 POSCAR 来自第 1 次回收的 CONTCAR（而非原始结构）
    rlx_dir = RunLedger("pytest_ac_ion", "ion1").branch_dir("rlx")
    p1 = (rlx_dir / "a1" / "input" / "POSCAR").read_text(encoding="utf-8")
    p2 = (rlx_dir / "a2" / "input" / "POSCAR").read_text(encoding="utf-8")
    assert p1 != p2  # _perturbed_contcar 改变了坐标，续算输入坐标变了
    assert rlx["static_child_id"] in st["branches"]


def test_concurrent_edits_have_no_lost_updates(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    led = RunLedger("pytest_ac_conc", "c_lock")
    led.create({"counter": 0, "branches": {}})

    def worker():
        with led.edit(timeout=10.0) as st:
            st["counter"] = int(st.get("counter", 0)) + 1
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: worker(), range(32)))
    assert all(results)
    assert led.load()["counter"] == 32  # 32 次并发 +1 零丢失


def test_sockets_bound_anomaly_and_strip_physics_patch():
    b = {"id": "b1", "attempt": 1, "stage": "relax"}
    findings = []
    from server.matcalc.agent_core.types import make_finding
    for i in range(30):
        findings.append(make_finding("error", f"CODE_{i}", "很长的错误描述" * 20, idx=i))
    pkt = build_anomaly_packet(b, findings, tail_log="x" * 9000, max_chars=4000)
    assert len(pkt) <= 4000

    # LLM 企图改 ENCUT / LDAUU（物理参数）→ 必须被剥掉拒绝；NELM/AMIX 纯求解器参数可保留
    fake_llm = lambda prompt: json.dumps({
        "suggested_action": "scf_retry",
        "incar_patch": {"NELM": 240, "AMIX": 0.2, "ENCUT": 300, "LDAUU": "0 0 0"},
        "rationale": "尝试保守混合",
    }, ensure_ascii=False)
    res = diagnose_with_llm(pkt, fake_llm)
    assert res["ok"] is True
    assert res["incar_patch"] == {"NELM": 240, "AMIX": 0.2}
    assert sorted(res["rejected_keys"]) == ["ENCUT", "LDAUU"]

    # LLM 返回非 JSON → 安全降级 ASK_HUMAN 而不是崩溃或乱改
    res_bad = diagnose_with_llm(pkt, lambda p: "我觉得应该改改 U 值")
    assert res_bad["ok"] is False
    assert res_bad["fallback_action"]["action"] == "ASK_HUMAN"


def test_socket_summary_numeric_grounding_fallback():
    summary = {
        "groups": {
            "vac": {"value_eV": -2.7, "complete": True, "ranking_confidence": "high", "min_peer_gap_eV": 0.25}
        },
        "rows": [{"branch_id": "d1", "energy_eV": -97.2}],
        "simulated": False,
    }
    # 模型编造了一个不存在的能量 5.55 eV
    bad_llm = lambda p: "计算结果表明该空位形成能为 5.55 eV，结论明确。"
    out = draft_summary_prose(summary, bad_llm)
    assert out["grounded"] is False and out["used_llm"] is False
    assert 5.55 in out["ungrounded_numbers"]
    assert "5.55" not in out["text"]  # 返回给用户的文本绝不含未接地数字

    ok_llm = lambda p: "本组计算的能量变化为 -2.7000 eV，最小同系数间距 0.25 eV，排序置信度较高。"
    out2 = draft_summary_prose(summary, ok_llm)
    assert out2["grounded"] is True and out2["used_llm"] is True


def _run_cli(args, env_extra=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(CLI_SCRIPT), *args],
        cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def test_cli_validate_init_status_plan_and_demo(tmp_path):
    valid_spec = {
        "project": "pytest_ac_cli", "run_id": "cli1", "node": "simnode",
        "contract": _contract(),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar_text()}],
    }
    sp = tmp_path / "spec.json"
    sp.write_text(json.dumps(valid_spec, ensure_ascii=False), encoding="utf-8")
    env_sandbox = {"MATCALC_OUTPUTS_DIR": str(tmp_path / "sandbox")}

    p_val = _run_cli(["validate-spec", "--spec", str(sp)], env_sandbox)
    assert p_val.returncode == 0, p_val.stderr + p_val.stdout
    vobj = json.loads(p_val.stdout.strip().splitlines()[-1])
    assert vobj["ok"] is True and vobj["contract_hash"]

    p_init = _run_cli(["init", "--spec", str(sp), "--simulate"], env_sandbox)
    assert p_init.returncode == 0, p_init.stderr + p_init.stdout
    iobj = json.loads(p_init.stdout.strip().splitlines()[-1])
    assert iobj["ok"] is True and iobj["run_id"] == "cli1"

    p_st = _run_cli(["status", "--project", "pytest_ac_cli", "--run", "cli1"], env_sandbox)
    assert p_st.returncode == 0
    sobj = json.loads(p_st.stdout.strip().splitlines()[-1])
    assert sobj["ok"] is True and sobj["branches"][0]["status"] == "planned"

    p_plan = _run_cli(["plan", "--project", "pytest_ac_cli", "--run", "cli1"], env_sandbox)
    assert p_plan.returncode == 0
    plobj = json.loads(p_plan.stdout.strip().splitlines()[-1])
    assert plobj["branch_actions"][0]["action"] == "GENERATE_INPUT"

    # 非法 MP U spec 校验退出码 2
    bad_spec = dict(valid_spec, contract=dict(_contract(), align_mp=True, u_map={"Mn": 4.0}))
    badp = tmp_path / "bad.json"
    badp.write_text(json.dumps(bad_spec, ensure_ascii=False), encoding="utf-8")
    p_bad = _run_cli(["validate-spec", "--spec", str(badp)], env_sandbox)
    assert p_bad.returncode == 2

    # demo 完全离线且输出到指定目录
    demo_dir = tmp_path / "demo_out"
    p_demo = _run_cli(["demo", "--out-dir", str(demo_dir)])
    assert p_demo.returncode == 0, p_demo.stderr + p_demo.stdout
    dobj = json.loads(p_demo.stdout.strip().splitlines()[-1])
    assert dobj["reason"] == "done" and dobj["simulated"] is True
    assert Path(dobj["report_path"]).is_file()
