"""对抗性审查 12 条的 Prove-It 回归测试（先红后绿，钉死每个漏洞）。"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from server.matcalc.agent_core.backends import SshBackend, SimulatedBackend
from server.matcalc.agent_core.contract import ProtocolContract
from server.matcalc.agent_core.engine import Engine, SpecValidationError, validate_spec_dict
from server.matcalc.agent_core.inputs import render_incar
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.policy import make_gate_id
from server.matcalc.agent_core.sockets import (
    build_anomaly_packet,
    diagnose_with_llm,
)
from server.matcalc.agent_core.verify import (
    audit_input_set,
    audit_outcar,
    check_numeric_grounding,
    parse_outcar,
)


def _pos(formula_spec):
    from pymatgen.core import Lattice, Structure
    from server.matcalc.structures import _to_vasp5_poscar
    # formula_spec: list of (el, frac_coord)
    els = [x[0] for x in formula_spec]
    coords = [x[1] for x in formula_spec]
    st = Structure(Lattice.cubic(5.0), els, coords)
    return _to_vasp5_poscar(st)


def _simple_pos(d=0.0):
    from pymatgen.core import Lattice, Structure
    from server.matcalc.structures import _to_vasp5_poscar
    st = Structure(Lattice.cubic(5.0), ["Na", "Mn", "O"], [[d, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
    return _to_vasp5_poscar(st)


def _base_contract(**kw):
    d = {"encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
         "u_map": {"Mn": 3.9}, "u_source": "mp_official", "kpoints_grid": [5, 5, 1]}
    d.update(kw)
    return d


# ── B1：事件闸门一次性消费，绝不自动重放 ──

def test_B1_protocol_gate_retry_once_more_consumed_not_auto_replayed(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend(behaviors={"b1": ["u_corrupt", "u_corrupt", "u_corrupt"]})
    eng = Engine(backend=b)
    eng.init_run({
        "project": "pytest_rev_b1", "run_id": "b1", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    w1 = eng.run_loop("pytest_rev_b1", "b1", poll_interval=0)
    assert w1["reason"] == "human_gate"
    g1 = w1["gates"][0]["gate_id"]
    assert eng.approve("pytest_rev_b1", "b1", g1, choice="retry_once_more")["ok"] is True

    # 第二次也失败：必须再次停下等人，绝不能自动重放 g1 的批准！
    w2 = eng.run_loop("pytest_rev_b1", "b1", poll_interval=0, max_wall_seconds=20)
    assert w2["reason"] == "human_gate", f"闸门被自动重放导致未停: {w2}"
    assert b.actual_sbatch_count == 2, f"自动多投了作业: {b.actual_sbatch_count}"
    g2 = w2["gates"][0]["gate_id"]
    assert g2 != g1, "新一轮失败必须产生新的事件闸门 ID"

    # 连续 tick 5 次也不应自行重投
    for _ in range(5):
        eng.tick("pytest_rev_b1", "b1")
    assert b.actual_sbatch_count == 2
    # 已消费旧闸门不可二次批准改写状态
    assert eng.approve("pytest_rev_b1", "b1", g1, choice="abort")["ok"] is False


def test_B1_retry_exhausted_budget_not_infinitely_self_extended(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend(behaviors={"r1": ["scf_fail"] * 10})
    eng = Engine(backend=b)
    eng.init_run({
        "project": "pytest_rev_b1b", "run_id": "b1b", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(), "budgets": {"max_scf_retries": 2},
        "branches": [{"id": "r1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    w1 = eng.run_loop("pytest_rev_b1b", "b1b", poll_interval=0)
    gid = next(g for g in w1["gates"] if g["kind"] == "retry_exhausted")["gate_id"]
    eng.approve("pytest_rev_b1b", "b1b", gid, choice="retry_once_more")
    w2 = eng.run_loop("pytest_rev_b1b", "b1b", poll_interval=0, max_wall_seconds=20)
    assert w2["reason"] == "human_gate"
    assert b.actual_sbatch_count == 4  # 初始 1 + 预算 2 + 人工追加 1 = 4，绝不多投


# ── B2：确定性提交拒绝立即升闸门，不进入 submitting 死循环 ──

def test_B2_deterministic_sbatch_rejection_gates_immediately(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    ssh = SshBackend(timeout=10)
    calls = {"sbatch": 0}

    def fake_run(cfg, remote_cmd, timeout=None, stdin_script=None):
        s = stdin_script or ""
        if "sbatch --parsable" in s:
            calls["sbatch"] += 1
            return {"exit": 5, "stdout": "SBATCH_ERR sbatch: error: Invalid partition\n", "stderr": ""}
        return {"exit": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(ssh, "_run_remote", fake_run)
    monkeypatch.setattr(ssh, "_scp_upload", lambda cfg, lp, rd: (0, "ok"))
    # 远端 cat 模式需要 remote_potcar_lib 或在脚本里处理（此处 fake_run 直接模拟 sbatch 失败）
    eng = Engine(backend=ssh)
    eng.init_run({
        "project": "pytest_rev_b2", "run_id": "b2", "node": "bkzhang", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    t0 = time.monotonic()
    w = eng.run_loop("pytest_rev_b2", "b2", poll_interval=0, max_wall_seconds=20)
    dt = time.monotonic() - t0
    assert w["reason"] == "human_gate", w
    assert any(g["kind"] == "submit_failed" for g in w["gates"])
    assert calls["sbatch"] == 1, f"确定性失败被重复提交 {calls['sbatch']} 次"
    assert dt < 15


# ── B3：并发与推进互斥 ──

def test_B3_advance_lock_blocks_second_ticker_but_allows_approve(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend()
    eng = Engine(backend=b)
    eng.init_run({
        "project": "pytest_rev_b3", "run_id": "b3", "node": "simnode", "auto_submit": False,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    led = RunLedger("pytest_rev_b3", "b3")
    with led.advance_lock():
        # 另一个推进者在持锁期间不能跑 tick
        r = eng.tick("pytest_rev_b3", "b3")
        assert r.get("busy") is True or r.get("ok") is False
        assert b.actual_sbatch_count == 0

    # 并发 8 个 tick：不重复提交同一分支
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: eng.tick("pytest_rev_b3", "b3"), range(8)))
    st = led.load()
    s1 = st["branches"]["s1"]
    # auto_submit=False 时只产生 submit_approval 闸门，不会真提交
    assert s1["status"] == "waiting_human"
    gid = s1["gate_id"]
    assert eng.approve("pytest_rev_b3", "b3", gid, choice="approve")["ok"] is True


def test_B3_remote_submit_script_atomic_lock_and_sacct(tmp_path, monkeypatch):
    ssh = SshBackend()
    captured = {}

    def fake_run(cfg, remote_cmd, timeout=None, stdin_script=None):
        captured["script"] = stdin_script or ""
        return {"exit": 0, "stdout": "SUBMITTED 999\n", "stderr": ""}

    monkeypatch.setattr(ssh, "_run_remote", fake_run)
    monkeypatch.setattr(ssh, "node_cfg", lambda node: {
        "scheduler": "slurm", "queue": "q", "account": "acc", "workroot": "~/matcalc",
        "remote_potcar_lib": "/remote/lib", "vasp_exe": "vasp_std", "vasp_setup": "module load x",
    })
    ok, jid = ssh.submit_job("bkzhang", "~/matcalc/x/a1", "job.sbatch", "mcabc", ["Na_pv", "O"], "remote_cat")
    assert ok and jid == "999"
    sc = captured["script"]
    assert ".submit_lock" in sc and ("mkdir" in sc or "flock" in sc)
    assert ".job_id.tmp.$$" in sc
    assert "sacct" in sc  # 短期已离队作业也能认领

    # 若本机有可用 bash（跳过 Windows 下无 WSL 权限的存根），做 bash -n 语法级验证
    bash = _find_working_bash()
    if bash:
        p = subprocess.run([bash, "-n"], input=sc.encode("utf-8"), capture_output=True, timeout=20)
        assert p.returncode == 0, p.stderr.decode("utf-8", "replace")


def _find_working_bash():
    cands = []
    first = shutil.which("bash")
    if first:
        cands.append(first)
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        for name in ("bash", "bash.exe"):
            p = os.path.join(d, name)
            if os.path.isfile(p) and p not in cands:
                cands.append(p)
    for cand in cands:
        try:
            probe = subprocess.run([cand, "-n"], input=b"true\n", capture_output=True, timeout=3)
            if probe.returncode == 0:
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    return None


# ── S4：指纹与 spec_hash 覆盖物理字段 ──

def test_S4_extra_incar_whitelist_only_and_ldau_l_in_fingerprint():
    bad = ProtocolContract(extra_incar={"LHFCALC": True})
    assert "EXTRA_INCAR_FORBIDDEN_KEY" in [f.code for f in bad.validate() if f.severity == "error"]
    bad2 = ProtocolContract(extra_incar={"EDIFFG": -0.005})
    assert "EXTRA_INCAR_FORBIDDEN_KEY" in [f.code for f in bad2.validate() if f.severity == "error"]

    c0 = ProtocolContract(u_map={"Mn": 3.9}, u_source="user_confirmed")
    c1 = ProtocolContract(u_map={"Mn": 3.9}, u_source="user_confirmed", ldau_l={"Mn": 3})
    assert c0.physics_fingerprint() != c1.physics_fingerprint()


def test_S4_same_run_id_with_different_spec_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend())
    base = {
        "project": "pytest_rev_s4", "run_id": "sameid", "node": "simnode",
        "contract": _base_contract(extra_incar={"NELM": 100}),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _simple_pos()}],
    }
    eng.init_run(base)
    # 只改 NELM（不改物理指纹，但 spec 变了）→ 同 run_id 也必须拒绝静默复用
    changed = dict(base, contract=_base_contract(extra_incar={"NELM": 240}))
    with pytest.raises(ValueError):
        eng.init_run(changed)


# ── S5：MP U 完整性、结构外 U、阴离子混合、裸后缀名、未知 spec 键 ──

def test_S5_mp_u_missing_elements_and_mixed_anions_and_unknown_spec_keys():
    fe2o3 = _pos([("Fe", [0, 0, 0]), ("Fe", [0.5, 0.5, 0.5]), ("O", [0.25, 0.25, 0.25]), ("O", [0.75, 0.75, 0.75]), ("O", [0.3, 0.3, 0.3]), ("O", [0.6, 0.6, 0.6])])
    # align_mp=True 氧化物缺 MP 元素 U（u_map 为空）
    s1 = {
        "project": "p", "contract": _base_contract(align_mp=True, u_map={}, u_source="mp_official"),
        "branches": [{"id": "b", "stage": "static", "poscar_text": fe2o3}],
    }
    codes = [e["code"] for e in validate_spec_dict(s1)["errors"]]
    assert "MP_U_MISSING_FOR_ELEMENT" in codes

    # MnFe2O4 只给 Mn 不给 Fe
    spinel = _pos([("Mn", [0, 0, 0]), ("Fe", [0.5, 0.5, 0.5]), ("Fe", [0.25, 0.25, 0.25]), ("O", [0.1, 0.1, 0.1]), ("O", [0.6, 0.6, 0.6]), ("O", [0.7, 0.7, 0.7]), ("O", [0.8, 0.8, 0.8])])
    s2 = dict(s1, contract=_base_contract(align_mp=True, u_map={"Mn": 3.9}, u_source="mp_official"),
              branches=[{"id": "b", "stage": "static", "poscar_text": spinel}])
    codes2 = [e["code"] for e in validate_spec_dict(s2)["errors"]]
    assert "MP_U_MISSING_FOR_ELEMENT" in codes2

    # FeSO4 含 S：不能因含 O 就放行 MP U
    feso4 = _pos([("Fe", [0, 0, 0]), ("S", [0.5, 0.5, 0.5]), ("O", [0.1, 0.1, 0.1]), ("O", [0.2, 0.2, 0.2]), ("O", [0.8, 0.8, 0.8]), ("O", [0.9, 0.9, 0.9])])
    s3 = dict(s1, contract=_base_contract(align_mp=True, u_map={"Fe": 5.3}, u_source="mp_official"),
              branches=[{"id": "b", "stage": "static", "poscar_text": feso4}])
    codes3 = [e["code"] for e in validate_spec_dict(s3)["errors"]]
    assert "MP_U_ANION_MISMATCH" in codes3

    # u_map 含结构外元素 Fe
    s4 = dict(s1, contract=_base_contract(u_map={"Mn": 3.9, "Fe": 5.3}))
    assert "U_ELEMENT_NOT_IN_STRUCTURE" in [e["code"] for e in validate_spec_dict(s4)["errors"]]

    # 裸元素目录名（Fe 而非 Fe_pv）禁止
    bare_c = ProtocolContract(u_map={}, potcar={"Fe": "Fe"}, align_mp=False)
    assert "POTCAR_BARE_ELEMENT_FORBIDDEN" in [f.code for f in bare_c.validate() if f.severity == "error"]

    # 未知顶层 spec 键拒绝（如拼错 autoSubmit）
    with pytest.raises(ValueError):
        validate_spec_dict(dict(s4, autoSubmit=True))


# ── S6：OUTCAR U 全向量/额外 U/NSW=-1/LDAUL/折行核验 ──

def test_S6_outcar_extra_u_and_ldaul_and_nsw_negative_and_wrap(tmp_path):
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    base_txt = (
        " TITEL  = PAW_PBE Na_pv 06Sep2000\n TITEL  = PAW_PBE Mn_pv 06Sep2000\n TITEL  = PAW_PBE O 08Apr2002\n"
        "   ISMEAR = -5 ; SIGMA = 0.05\n   ENCUT = 520.0\n   IVDW = 11\n   NSW = 0\n   LMAXMIX = 4\n"
        "   LDAUL = -1 2 -1\n"
        " Iteration   1(  1)\n aborting loop because EDIFF is reached\n"
        " energy(sigma->0) = -50.0\n General timing and accounting informations\n"
    )
    # 给未约定的 O 也加了 U=5.3
    extra_u = base_txt + " LDAUU = 0.0 3.9 5.3\n"
    codes = [f.code for f in audit_outcar(extra_u, c, ["Na", "Mn", "O"], "static") if f.severity == "error"]
    assert "OUTCAR_U_MISMATCH" in codes

    # LDAUL 把 Mn 错写成 f 通道 3（OUTCAR 若打印 LDAUL）
    wrong_l = base_txt.replace("LDAUL = -1 2 -1", "LDAUL = -1 3 -1") + " LDAUU = 0.0 3.9 0.0\n"
    codes_l = [f.code for f in audit_outcar(wrong_l, c, ["Na", "Mn", "O"], "static") if f.severity == "error"]
    assert "OUTCAR_LDAUL_MISMATCH" in codes_l

    # NSW = -1 必须解析出 -1 而不是 None；static 遇到 NSW=-1 判阶段不符
    nsw_neg = base_txt.replace("NSW = 0", "NSW = -1") + " LDAUU = 0.0 3.9 0.0\n"
    assert parse_outcar(nsw_neg)["nsw"] == -1
    assert "OUTCAR_STAGE_MISMATCH" in [f.code for f in audit_outcar(nsw_neg, c, ["Na", "Mn", "O"], "static")]

    # LDAUU 折行（第二行纯数字续行）不误报长度错
    wrapped = base_txt + " LDAUU = 0.0 3.9\n 0.0\n next parameter = 1.0\n"
    codes_w = [f.code for f in audit_outcar(wrapped, c, ["Na", "Mn", "O"], "static") if f.severity == "error"]
    assert "OUTCAR_LDAU_LENGTH" not in codes_w, codes_w
    assert "OUTCAR_U_MISMATCH" not in codes_w, codes_w

    # 输入端 LDAUL 与期望不符拦截
    from server.matcalc.agent_core.inputs import render_kpoints
    tmp_in = tmp_path / "in_test"
    tmp_in.mkdir(parents=True, exist_ok=True)
    (tmp_in / "INCAR").write_text(render_incar(c, ["Na", "Mn", "O"], "relax").replace("LDAUL = -1 2 -1", "LDAUL = -1 3 -1"), encoding="utf-8")
    (tmp_in / "KPOINTS").write_text(render_kpoints(c, _simple_pos(), "relax"), encoding="utf-8")
    (tmp_in / "POSCAR").write_text(_simple_pos(), encoding="utf-8")
    ic = [f.code for f in audit_input_set(tmp_in, c, ["Na", "Mn", "O"], "relax", require_local_potcar=False) if f.severity == "error"]
    assert "INPUT_LDAUL_MISMATCH" in ic


# ── S9：f 电子通道与 LMAXMIX ──

def test_S9_f_element_default_l3_and_lmaxmix6():
    c = ProtocolContract(u_map={"Ce": 4.5}, u_source="user_confirmed")
    v = c.u_vectors(["Ce", "O"])
    assert v["LDAUL"] == [3, -1] and v["LMAXMIX"] == 6

    bad = ProtocolContract(u_map={"Mn": 3.9}, ldau_l={"Mn": -1}, u_source="user_confirmed")
    assert "LDAUL_CONFLICT_WITH_U" in [f.code for f in bad.validate() if f.severity == "error"]

    nf = ProtocolContract(u_map={})
    fv = nf.u_vectors(["Ce", "O"])
    assert fv["LMAXMIX"] == 6
    inc = render_incar(nf, ["Ce", "O"], "static")
    assert "LMAXMIX = 6" in inc


# ── S12：换行/分号注入与 JSON 截断、年份误豁免 ──

def test_S12_incar_value_injection_and_socket_values_and_json_bound():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    with pytest.raises(ValueError):
        render_incar(c, ["Na", "Mn", "O"], "relax", overrides={"AMIX": "0.2\nENCUT = 300"})
    c_bad = ProtocolContract(extra_incar={"AMIX": "0.2; ENCUT=300"})
    with pytest.raises(ValueError):
        render_incar(c_bad, ["Na", "Mn", "O"], "relax")

    res = diagnose_with_llm("{}", lambda p: json.dumps({
        "suggested_action": "scf_retry",
        "incar_patch": {"AMIX": "0.2\nENCUT = 300", "NELM": -5},
    }))
    assert res["incar_patch"] == {}
    assert set(res["rejected_keys"]) == {"AMIX", "NELM"}

    from server.matcalc.agent_core.types import make_finding
    big_fs = [make_finding("error", f"C{i}", "x" * 200, detail_big="y" * 200) for i in range(30)]
    pkt = build_anomaly_packet({"id": "b1"}, big_fs, tail_log="z" * 5000, max_chars=1500)
    assert len(pkt) <= 1500
    json.loads(pkt)  # 必须是合法 JSON，不能硬切字符串

    assert 2000.0 in check_numeric_grounding("该能量约为 2000 eV", [100.0])


# ── 中 8：collect 退避 + retry_collect 只重下不重算 ──

def test_M8_collect_failure_backoff_and_retry_collect_no_recompute(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    class FlakyCollectBackend(SimulatedBackend):
        def __init__(self, fail_times):
            super().__init__()
            self.fail_times = fail_times
            self.collect_calls = 0

        def collect_outputs(self, node_name, remote_dir, local_collected_dir):
            self.collect_calls += 1
            if self.collect_calls <= self.fail_times:
                return False, "transient scp timeout"
            return super().collect_outputs(node_name, remote_dir, local_collected_dir)

    b = FlakyCollectBackend(fail_times=2)
    eng = Engine(backend=b)
    eng.init_run({
        "project": "pytest_rev_col", "run_id": "col1", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    eng.tick("pytest_rev_col", "col1")
    # 一次 tick 内不能毫秒内连烧 5 次收集失败！第一次失败后应退避
    assert b.collect_calls <= 2, f"单次 tick 内退避失效，连调了 {b.collect_calls} 次 collect"
    assert b.actual_sbatch_count == 1

    # 持久失败到上限 → collect_failed 闸门，批准 retry_collect 后只重下不重算
    b2 = FlakyCollectBackend(fail_times=999)
    eng2 = Engine(backend=b2)
    eng2.init_run({
        "project": "pytest_rev_col2", "run_id": "col2", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    # 用 time 推进绕过真实等待
    t_now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: t_now[0])
    for _ in range(12):
        t_now[0] += 400
        eng2.tick("pytest_rev_col2", "col2")
    st = RunLedger("pytest_rev_col2", "col2").load()
    br = st["branches"]["s1"]
    if br["status"] == "waiting_human":
        g = st["gates"][br["gate_id"]]
        assert g["kind"] == "collect_failed"
        choices = [o["choice"] for o in g["options"]]
        assert "retry_collect" in choices and "retry_once_more" not in choices
        sb_before = b2.actual_sbatch_count
        eng2.approve("pytest_rev_col2", "col2", g["gate_id"], choice="retry_collect")
        b2.fail_times = 0
        for _ in range(3):
            t_now[0] += 400
            eng2.tick("pytest_rev_col2", "col2")
        assert b2.actual_sbatch_count == sb_before  # 重下产物绝不重算 VASP！
    else:
        pytest.fail(f"持久收集失败未升 collect_failed 闸门: status={br['status']}, collect_attempts={b2.collect_calls}")


# ── 中 10：OS 锁在进程被杀后内核自动释放（无陈旧锁问题）──

def test_M10_os_lock_auto_released_when_holder_process_killed(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    led = RunLedger("pytest_rev_oslock", "lck")
    led.create({"branches": {}})
    code = (
        "import os, sys, time\n"
        "sys.path.insert(0, r'" + str(REPO_SERVER()) + "')\n"
        "from matcalc.agent_core.ledger import RunLedger\n"
        "l = RunLedger('pytest_rev_oslock', 'lck')\n"
        "with l.locked():\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(60)\n"
    )
    env = dict(os.environ, MATCALC_OUTPUTS_DIR=str(tmp_path), PYTHONIOENCODING="utf-8")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        line = p.stdout.readline()
        assert "LOCKED" in line, p.stderr.read()
        # 在子进程持锁期间主进程拿不到锁
        with pytest.raises(TimeoutError):
            with led.locked(timeout=0.3):
                pass
    finally:
        p.kill()
        p.wait(timeout=10)
    # 进程被强杀后 OS 立即释放锁，主进程应立刻拿到（无需等 stale_after）
    t0 = time.monotonic()
    with led.edit(timeout=3.0) as st:
        st["ok_after_kill"] = True
    assert time.monotonic() - t0 < 3.0


def REPO_SERVER():
    return Path(__file__).resolve().parents[1] / "server"


# ── 中 11：poll 故障不误判 GONE + abort 真取消在跑作业 ──

def test_M11_poll_failure_and_abort_cancels_remote_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    ssh = SshBackend()
    monkeypatch.setattr(ssh, "node_cfg", lambda n: {"scheduler": "slurm", "max_ppn": 48})
    monkeypatch.setattr(ssh, "_run_remote", lambda cfg, cmd, timeout=None, stdin_script=None: {"exit": 21, "stdout": "", "stderr": "squeue down"})
    r = ssh.poll_jobs("bkzhang", [{"branch_id": "b", "job_id": "123", "submitted_ts": time.time() - 1000}])
    assert r["b"]["active"] is True and r["b"]["done"] is False and r["b"]["failed"] is False

    # SimulatedBackend 在跑作业被 abort_branches 时真调 cancel_jobs（不留下孤儿作业）
    b = SimulatedBackend(behaviors={"long1": [{"kind": "ok", "finish_polls": 999}]})
    eng = Engine(backend=b)
    eng.init_run({
        "project": "pytest_rev_abort", "run_id": "ab1", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "long1", "stage": "static", "poscar_text": _simple_pos()}],
    })
    eng.tick("pytest_rev_abort", "ab1")
    st = RunLedger("pytest_rev_abort", "ab1").load()
    assert st["branches"]["long1"]["status"] in ("submitted", "running")
    assert st["branches"]["long1"].get("job_id")
    eng.abort_branches("pytest_rev_abort", "ab1", ["long1"])
    assert b.cancel_calls == 1
    st2 = RunLedger("pytest_rev_abort", "ab1").load()
    assert st2["branches"]["long1"]["status"] == "failed_terminal"


def test_M12_slurm_poll_uses_user_filter_so_purged_job_reaches_sacct(monkeypatch):
    """Slurm 作业离队后 squeue -j <id> 返回非零退出码；poll_jobs 须用 -u 过滤，确保顺利回落到 sacct。"""
    ssh = SshBackend()
    captured = {}
    monkeypatch.setattr(ssh, "node_cfg", lambda n: {"scheduler": "slurm", "max_ppn": 48})

    def fake_run(cfg, cmd, timeout=None, stdin_script=None):
        captured["script"] = stdin_script or ""
        return {"exit": 0, "stdout": "A|12345|COMPLETED|0:0\n", "stderr": ""}

    monkeypatch.setattr(ssh, "_run_remote", fake_run)
    r = ssh.poll_jobs("bkzhang", [{"branch_id": "b1", "job_id": "12345", "submitted_ts": time.time() - 600}])
    assert r["b1"]["done"] is True and r["b1"]["failed"] is False and r["b1"]["state"] == "COMPLETED"
    sc = captured["script"]
    assert "squeue -h -o '%i|%T' -u" in sc
    assert "squeue -h -o '%i|%T' -j" not in sc
    assert 'sacct -X -n -P -j "12345"' in sc
