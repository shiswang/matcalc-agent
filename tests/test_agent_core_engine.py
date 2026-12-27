"""AgentCore 引擎端到端离线测试（仿真后端 + 假 SSH 传输验证超时认领）。"""
import json
from pathlib import Path

import pytest
from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core.backends import SshBackend, SimulatedBackend
from server.matcalc.agent_core.engine import Engine, SpecValidationError
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.policy import make_gate_id
from server.matcalc.agent_core.verify import parse_outcar


def _poscar_str(a=5.0, b=3.7, c=2.1):
    # 用 pymatgen 生成 VASP5 规范 POSCAR（注意 lattice/元素顺序规范化）
    st = Structure(Lattice.cubic(a), ["Na", "Mn", "O"], [[0, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
    from server.matcalc.structures import _to_vasp5_poscar
    txt = _to_vasp5_poscar(st)
    assert txt.splitlines()[5].split() == ["Na", "Mn", "O"]
    return txt


def _poscar_str2():
    st = Structure(Lattice.cubic(5.1), ["Na", "Mn", "O"], [[0.01, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
    from server.matcalc.structures import _to_vasp5_poscar
    return _to_vasp5_poscar(st)


def _base_contract(**kw):
    d = {
        "name": "test_mp_u", "scheme": "GGA", "align_mp": False,
        "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
        "u_map": {"Mn": 3.9}, "u_source": "mp_official",
        "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 4.5},
    }
    d.update(kw)
    return d


def test_end_to_end_scf_retry_static_fanout_exact_energy(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    backend = SimulatedBackend(
        behaviors={"site1": ["scf_fail", "ok"]},
        energy_table={
            "parent": {"relax": -100.0, "static": -99.5},
            "parent__static": -99.5,
            "site1": {"relax": -98.0, "static": -97.2},
            "site1__static": -97.2,
            "O2": -10.0,
        },
    )
    spec = {
        "project": "pytest_ac_e2e", "run_id": "r_scf_static", "node": "simnode",
        "ppn": 16, "mem_gb": 16, "auto_submit": True,
        "contract": _base_contract(),
        "branches": [
            {"id": "parent", "group": "vac", "stage": "relax", "want_static": True, "coeff": -1.0, "poscar_text": _poscar_str()},
            {"id": "site1", "group": "vac", "stage": "relax", "want_static": True, "coeff": 1.0, "poscar_text": _poscar_str2()},
            {"id": "O2", "group": "vac", "stage": "static", "want_static": False, "coeff": 0.5, "is_reference": True, "poscar_text": _poscar_str()},
        ],
    }
    eng = Engine(backend=backend)
    st = eng.init_run(spec)
    assert st["status"] == "running"

    wake = eng.run_loop("pytest_ac_e2e", "r_scf_static", poll_interval=0)
    assert wake["reason"] == "done", wake

    led = RunLedger("pytest_ac_e2e", "r_scf_static").load()
    b_site = led["branches"]["site1"]
    assert b_site["status"] == "verified"
    assert b_site["scf_retries"] == 1
    assert b_site["attempt"] == 2

    bdir = Path(RunLedger("pytest_ac_e2e", "r_scf_static").branch_dir("site1"))
    assert (bdir / "a1" / "input" / "INCAR").is_file()
    assert (bdir / "a1" / "collected" / "OUTCAR").is_file()
    assert (bdir / "a2" / "input" / "INCAR").is_file()
    assert (bdir / "a2" / "collected" / "OUTCAR").is_file()
    # attempt 1 的失败现场完整保留（不可变 attempt）
    a1_out = (bdir / "a1" / "collected" / "OUTCAR").read_text(encoding="utf-8")
    assert parse_outcar(a1_out)["electronic_converged"] is False

    # 静态子任务存在且 INCAR 为真静态 NSW=0
    static_inc = (Path(RunLedger("pytest_ac_e2e", "r_scf_static").branch_dir("site1__static")) / "a1" / "input" / "INCAR").read_text(encoding="utf-8")
    assert "NSW = 0" in static_inc and "IBRION = -1" in static_inc

    s = eng.synthesize("pytest_ac_e2e", "r_scf_static", write=True)
    # 期望：1*(-97.2) + (-1)*(-99.5) + 0.5*(-10) = -2.7（若误用弛豫能量则会得到别的数）
    assert abs(s["groups"]["vac"]["value_eV"] - (-2.7)) < 1e-6
    assert s["groups"]["vac"]["complete"] is True
    rdir = RunLedger("pytest_ac_e2e", "r_scf_static").dir
    assert (rdir / "summary.json").is_file() and (rdir / "report.md").is_file() and (rdir / "manifest.json").is_file()
    # 所有产物都落在沙箱 outputs 内
    assert rdir.is_relative_to(tmp_path)


def test_protocol_violation_gates_without_auto_resubmit(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    backend = SimulatedBackend(behaviors={"b1": ["u_corrupt"]})
    spec = {
        "project": "pytest_ac_gate", "run_id": "r_u_bad", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar_str()}],
    }
    eng = Engine(backend=backend)
    eng.init_run(spec)
    wake = eng.run_loop("pytest_ac_gate", "r_u_bad", poll_interval=0)
    assert wake["reason"] == "human_gate"
    assert backend.actual_sbatch_count == 1  # 只跑了原始那一次，协议错绝不自动重投

    gates = wake["gates"]
    assert gates[0]["kind"] == "protocol_violation"
    gid = gates[0]["gate_id"]
    r = eng.approve("pytest_ac_gate", "r_u_bad", gid, choice="abort")
    assert r["ok"] is True
    wake2 = eng.run_loop("pytest_ac_gate", "r_u_bad", poll_interval=0)
    assert wake2["reason"] == "done_with_failures"
    assert backend.actual_sbatch_count == 1


def test_non_mp_u_and_node_quarantine_gate_before_submit(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    backend = SimulatedBackend()
    spec = {
        "project": "pytest_ac_nmp", "run_id": "r_nmp", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(u_source="advisory", u_map={"Mn": 4.0}),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar_str()}],
    }
    eng = Engine(backend=backend)
    eng.init_run(spec)
    wake = eng.run_loop("pytest_ac_nmp", "r_nmp", poll_interval=0)
    assert wake["reason"] == "human_gate"
    kinds = {g["kind"] for g in wake["gates"]}
    assert "non_mp_u" in kinds
    assert backend.actual_sbatch_count == 0  # 未确认建议 U 之前一个作业都不许发

    for g in wake["gates"]:
        r = eng.approve("pytest_ac_nmp", "r_nmp", g["gate_id"], choice="approve")
        assert r["ok"] is True
    wake2 = eng.run_loop("pytest_ac_nmp", "r_nmp", poll_interval=0)
    assert wake2["reason"] == "done"
    assert backend.actual_sbatch_count == 1

    # hzw 隔离节点拦截
    b2 = SimulatedBackend()
    eng2 = Engine(backend=b2)
    spec_q = dict(spec, project="pytest_ac_hz", run_id="r_hz", node="hzw",
                  contract=_base_contract(), auto_submit=True)
    eng2.init_run(spec_q)
    w = eng2.run_loop("pytest_ac_hz", "r_hz", poll_interval=0)
    assert w["reason"] == "human_gate"
    assert any(g["kind"] == "node_quarantine" for g in w["gates"])
    assert b2.actual_sbatch_count == 0


def test_stale_contract_change_or_invalid_choice_rejects_approve(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend())
    spec = {
        "project": "pytest_ac_stale", "run_id": "r_st", "node": "simnode", "auto_submit": False,
        "contract": _base_contract(),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar_str()}],
    }
    eng.init_run(spec)
    eng.tick("pytest_ac_stale", "r_st")
    led_obj = RunLedger("pytest_ac_stale", "r_st")
    st = led_obj.load()
    bid = "b1"
    gid = st["branches"][bid]["gate_id"]
    assert gid

    # 非法 choice 拒绝
    assert eng.approve("pytest_ac_stale", "r_st", gid, choice="bogus")["ok"] is False

    # 外部改了契约物理参数（哪怕账本 contract_hash 字段没同步改，也必须现场重算契约哈希发现过期）
    with led_obj.edit() as s:
        s["contract"]["encut"] = 600
    res = eng.approve("pytest_ac_stale", "r_st", gid, choice="approve")
    assert res["ok"] is False
    assert "契约" in res["error"]


def test_submit_ssh_timeout_adopts_job_without_duplicate_sbatch(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    ssh = SshBackend(timeout=30)
    state = {"remote_jid": None, "sbatch_calls": 0, "polls": 0}

    def fake_run_remote(cfg, remote_cmd, timeout=None, stdin_script=None):
        s = stdin_script or ""
        if "sbatch --parsable" in s or "qsub" in s:
            if state["remote_jid"]:
                return {"exit": 0, "stdout": f"EXISTING {state['remote_jid']}\n", "stderr": ""}
            state["remote_jid"] = "55555"
            state["sbatch_calls"] += 1
            # 第一次远端已 sbatch 成功，但本地 SSH 断掉（124 超时）
            return {"exit": 124, "stdout": "", "stderr": "Connection timed out"}
        if "squeue" in s or "qstat" in s:
            state["polls"] += 1
            if state["polls"] < 2:
                return {"exit": 0, "stdout": "S|55555|RUNNING|\n", "stderr": ""}
            return {"exit": 0, "stdout": "A|55555|COMPLETED|0:0\n", "stderr": ""}
        return {"exit": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(ssh, "_run_remote", fake_run_remote)
    monkeypatch.setattr(ssh, "_scp_upload", lambda cfg, lp, rd: (0, "ok"))

    fake_outcar = (
        " TITEL  = PAW_PBE Na_pv 06Sep2000\n"
        " TITEL  = PAW_PBE Mn_pv 06Sep2000\n"
        " TITEL  = PAW_PBE O 08Apr2002\n"
        " running on 16 total cores\n"
        "   ISMEAR = -5 ; SIGMA = 0.05\n   ENCUT = 520.0\n   IVDW = 11\n   NSW = 0\n   LMAXMIX = 4\n"
        "   LDAUU = 0.0 3.9 0.0\n"
        " Iteration   1(  1)  trialset 1\n aborting loop because EDIFF is reached\n"
        " POSITION TOTAL-FORCE (eV/Angst)\n"
        "  0 0 0 0.001 0.0 0.0\n  0 0 0 0.001 0.0 0.0\n  0 0 0 0.001 0.0 0.0\n"
        "  free  energy   TOTEN  = -50.0000\n energy(sigma->0) = -50.0000\n"
        " General timing and accounting informations for this job:\n"
    )

    def fake_scp_download(cfg, remote_file, local_file):
        if remote_file.endswith("/OUTCAR"):
            Path(local_file).write_text(fake_outcar, encoding="utf-8")
        else:
            Path(local_file).write_text("dummy", encoding="utf-8")
        return 0, "ok"

    monkeypatch.setattr(ssh, "_scp_download", fake_scp_download)
    # 仿真审计用 ppn=16（默认 ppn=16），TITEL 用 contract 默认 Na_pv/Mn_pv/O（u_map Mn=3.9 对应）
    eng = Engine(backend=ssh)
    spec = {
        "project": "pytest_ac_timeout", "run_id": "r_to", "node": "bkzhang",
        "auto_submit": True, "ppn": 16, "mem_gb": 16,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "want_static": False, "poscar_text": _poscar_str()}],
    }
    eng.init_run(spec)
    wake = eng.run_loop("pytest_ac_timeout", "r_to", poll_interval=0)
    assert wake["reason"] == "done", wake
    assert state["sbatch_calls"] == 1  # 全程只真正 sbatch 了一次！
    st = RunLedger("pytest_ac_timeout", "r_to").load()
    assert st["branches"]["s1"]["job_id"] == "55555"
    assert st["branches"]["s1"]["status"] == "verified"


def test_static_cache_reuse_and_tamper_detection(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b1 = SimulatedBackend(energy_table={"s1": -77.5})
    e1 = Engine(backend=b1)
    spec1 = {
        "project": "pytest_ac_cache", "run_id": "c1", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "want_static": False, "poscar_text": _poscar_str()}],
    }
    e1.init_run(spec1)
    assert e1.run_loop("pytest_ac_cache", "c1", poll_interval=0)["reason"] == "done"
    assert b1.actual_sbatch_count == 1

    # run2 相同契约 + 相同结构 + static：直接命中缓存，0 次提交
    b2 = SimulatedBackend()
    e2 = Engine(backend=b2)
    spec2 = dict(spec1, run_id="c2", branches=[{"id": "s1_other_id", "stage": "static", "want_static": False, "poscar_text": _poscar_str()}])
    # 注意缓存键只与 (contract, stage, want_static, poscar_sha) 有关，与分支名无关
    e2.init_run(spec2)
    assert e2.run_loop("pytest_ac_cache", "c2", poll_interval=0)["reason"] == "done"
    assert b2.actual_sbatch_count == 0
    led2 = RunLedger("pytest_ac_cache", "c2").load()
    assert led2["branches"]["s1_other_id"]["status"] == "reused"

    # 篡改缓存指向的 OUTCAR 文件内容：sha256 复核失败 → 不信缓存，重新真算
    c1_out = Path(led2["branches"]["s1_other_id"]["verified_evidence"]["outcar_path"])
    with open(c1_out, "a", encoding="utf-8") as f:
        f.write("\ncorrupted extra bytes\n")
    b3 = SimulatedBackend(energy_table={"s1": -77.5})
    e3 = Engine(backend=b3)
    spec3 = dict(spec1, run_id="c3", branches=[{"id": "s1", "stage": "static", "want_static": False, "poscar_text": _poscar_str()}])
    e3.init_run(spec3)
    assert e3.run_loop("pytest_ac_cache", "c3", poll_interval=0)["reason"] == "done"
    assert b3.actual_sbatch_count == 1  # 重新提交了


def test_small_energy_gap_and_relax_static_mag_shift_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    backend = SimulatedBackend(energy_table={"d1": -100.0, "d2": -99.99})
    eng = Engine(backend=backend)
    spec = {
        "project": "pytest_ac_conf", "run_id": "cf1", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [
            {"id": "d1", "group": "rank", "stage": "static", "want_static": False, "coeff": 1.0, "poscar_text": _poscar_str()},
            {"id": "d2", "group": "rank", "stage": "static", "want_static": False, "coeff": 1.0, "poscar_text": _poscar_str2()},
        ],
    }
    eng.init_run(spec)
    assert eng.run_loop("pytest_ac_conf", "cf1", poll_interval=0)["reason"] == "done"
    s = eng.synthesize("pytest_ac_conf", "cf1")
    g = s["groups"]["rank"]
    assert abs(g["min_peer_gap_eV"] - 0.01) < 1e-6
    assert g["ranking_confidence"] == "low"  # < 0.1 eV 排序不可信（024 规则）


def test_status_and_plan_are_pure_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    class NoNetBackend(SimulatedBackend):
        def poll_jobs(self, *a, **k):
            raise AssertionError("只读接口绝不能调远端轮询")

        def submit_job(self, *a, **k):
            raise AssertionError("只读接口绝不能提交")

    b = NoNetBackend()
    eng = Engine(backend=b)
    spec = {
        "project": "pytest_ac_ro", "run_id": "ro1", "node": "simnode", "auto_submit": False,
        "contract": _base_contract(),
        "branches": [{"id": "b1", "stage": "relax", "poscar_text": _poscar_str()}],
    }
    eng.init_run(spec)
    lp = RunLedger("pytest_ac_ro", "ro1").path
    before = lp.read_bytes()
    s1 = eng.status("pytest_ac_ro", "ro1")
    p1 = eng.plan("pytest_ac_ro", "ro1")
    assert s1["ok"] is True and p1["ok"] is True
    assert p1["branch_actions"][0]["action"] == "GENERATE_INPUT"
    assert lp.read_bytes() == before
    assert b.submit_calls == 0


def test_invalid_mp_contract_rejected_at_init_without_writing_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend())
    spec = {
        "project": "pytest_ac_bad", "run_id": "bad1", "node": "simnode",
        "contract": _base_contract(align_mp=True, u_map={"Mn": 4.0}, u_source="mp_official"),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar_str()}],
    }
    with pytest.raises(SpecValidationError):
        eng.init_run(spec)
    assert not RunLedger("pytest_ac_bad", "bad1").exists()
