"""任务目录 v2 与重复测试收纳的 TDD 测试（本地/远程镜像、指针、可恢复清理）。"""
import json
import time
from pathlib import Path

import pytest

from server.matcalc.agent_core.backends import SshBackend, SimulatedBackend
from server.matcalc.agent_core.engine import Engine
from server.matcalc.agent_core.housekeep import (
    apply_cleanup,
    list_runs,
    list_tasks,
    plan_cleanup,
)
from server.matcalc.agent_core.layout import (
    local_branch_rel,
    remote_branch_dir,
    remote_run_dir,
)
from server.matcalc.agent_core.ledger import RunLedger


def _poscar(d=0.0):
    from pymatgen.core import Lattice, Structure
    from server.matcalc.structures import _to_vasp5_poscar
    st = Structure(Lattice.cubic(5.0), ["Na", "Mn", "O"], [[d, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
    return _to_vasp5_poscar(st)


def _contract(nelm=100):
    return {
        "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
        "u_map": {"Mn": 3.9}, "u_source": "mp_official", "kpoints_grid": [5, 5, 1],
        "extra_incar": ({"NELM": nelm} if nelm != 100 else {}),
    }


def test_v2_repeated_tests_group_under_task_with_sequential_ids_and_pointers(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend(energy_table={"s1": -77.5})
    eng = Engine(backend=b)

    # 同一个任务连续测两次：不显式给 run_id，给稳定 task_id + 版本标签；两次 spec 略不同（NELM 不同）也不冲突
    ids = []
    for idx, nelm in enumerate((100, 120), start=1):
        spec = {
            "project": "proj_layout", "task_id": "MnO_vac_test", "label": f"test_{idx}",
            "node": "simnode", "auto_submit": True,
            "contract": _contract(nelm=nelm),
            "branches": [{"id": "s1", "stage": "static", "poscar_text": _poscar()}],
        }
        st = eng.init_run(spec)
        ids.append(st["run_id"])
        # 直接跑完（两次静态相同结构第二次会命中缓存复用）
        w = eng.run_loop("proj_layout", st["run_id"], poll_interval=0)
        assert w["reason"] == "done", w

    assert ids == ["r001", "r002"]  # 人类可读的顺序编号，不是难懂的时间戳/哈希
    base_task = tmp_path / "proj_layout" / "tasks" / "MnO_vac_test"
    r1_dir = base_task / "runs" / "r001"
    r2_dir = base_task / "runs" / "r002"
    assert r1_dir.is_dir() and r2_dir.is_dir()

    # run 根目录只放元数据/账本/报告 + 唯一 work/ 子目录，不堆满几十个分支文件夹
    subdirs = [p.name for p in r2_dir.iterdir() if p.is_dir()]
    assert subdirs == ["work"], f"run 根目录混入了非 work 分支目录: {subdirs}"
    assert (r2_dir / "report.md").is_file() and (r2_dir / "ledger.json").is_file()
    # 分支目录在 work/ 下，且有最终采用卡片 branch_result.json
    assert (r2_dir / "work" / "s1" / "branch_result.json").is_file()
    bcard = json.loads((r2_dir / "work" / "s1" / "branch_result.json").read_text(encoding="utf-8"))
    assert bcard["status"] == "reused"  # 相同结构+契约第二次直接复用，不重复计算
    assert bcard["adopted_attempt"] is None or bcard.get("reused")

    # CURRENT.json 指针指向最新 r002（Windows 不依赖符号链接）
    cur = json.loads((base_task / "CURRENT.json").read_text(encoding="utf-8"))
    assert cur["current_run"] == "r002"
    assert cur["latest_verified_run"] == "r002"
    task_meta = json.loads((base_task / "task.json").read_text(encoding="utf-8"))
    assert task_meta["next_run_seq"] == 3

    # 不带 task_id 的外部调用方仍能解析到正确目录（兼容旧调用方式），并兼容 v1 老目录
    assert RunLedger("proj_layout", "r002").path == r2_dir / "ledger.json"
    legacy = RunLedger("proj_layout", "legacy_old").create({"branches": {}, "legacy": True})
    assert RunLedger("proj_layout", "legacy_old").load()["legacy"] is True
    assert "agent_runs" in str(RunLedger("proj_layout", "legacy_old").dir)


def test_remote_path_exact_mirror_of_local_relative_tree():
    local_rel = local_branch_rel("proj", "taskA", "r003", "branchX", attempt=2)
    assert local_rel == "tasks/taskA/runs/r003/work/branchX/a2"
    rdir = remote_run_dir("/remote/work", "proj", "taskA", "r003")
    assert rdir == "/remote/work/proj/tasks/taskA/runs/r003"
    bdir = remote_branch_dir("/remote/work", "proj", "taskA", "r003", "branchX", attempt=2)
    assert bdir.endswith("proj/" + local_rel)
    # 未给 attempt 时给任务/运行级目录
    assert remote_run_dir("/remote/work", "proj", "taskA", None).endswith("tasks/taskA")


def test_remote_job_submission_uses_task_mirror_path(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b = SimulatedBackend()
    eng = Engine(backend=b)
    st = eng.init_run({
        "project": "proj_remote", "task_id": "taskR", "run_id": "r001",
        "node": "simnode", "auto_submit": True, "contract": _contract(),
        "branches": [{"id": "b1", "stage": "static", "poscar_text": _poscar()}],
    })
    eng.run_loop("proj_remote", "r001", poll_interval=0)
    led = RunLedger("proj_remote", "r001", task_id="taskR")
    s = led.load()
    b1 = s["branches"]["b1"]
    assert "/tasks/taskR/runs/r001/work/b1/a1" in b1["remote_dir"].replace("\\", "/")


def test_list_runs_and_tasks_overview(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(energy_table={"s1": -50.0}))
    for i, tag in enumerate(("base", "retest_scf"), start=1):
        eng.init_run({
            "project": "proj_list", "task_id": "taskL", "label": tag,
            "node": "simnode", "auto_submit": True, "contract": _contract(nelm=100 + i),
            "branches": [{"id": "s1", "stage": "static", "poscar_text": _poscar()}],
        })
        eng.run_loop("proj_list", f"r{i:03d}", poll_interval=0)

    t = list_tasks("proj_list")
    assert t["ok"] is True and len(t["tasks"]) == 1
    assert t["tasks"][0]["task_id"] == "taskL" and t["tasks"][0]["run_count"] == 2

    r = list_runs("proj_list", "taskL")
    assert r["ok"] is True and [x["run_id"] for x in r["runs"]] == ["r001", "r002"]
    assert r["runs"][0]["label"] == "base" and r["runs"][1]["label"] == "retest_scf"
    assert r["runs"][1]["is_current"] is True and r["runs"][1]["is_latest_verified"] is True


def test_plan_cleanup_dry_run_protects_current_latest_pinned_and_active(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    # 手工建 5 个受控状态的 run（直接写 ledger，精确控制状态与年龄）
    eng = Engine(backend=SimulatedBackend())
    ledgers = []
    for i in range(1, 6):
        rid = f"r{i:03d}"
        st = eng.init_run({
            "project": "proj_clean", "task_id": "cleanT", "run_id": rid, "label": f"case{i}",
            "node": "simnode", "auto_submit": True, "contract": _contract(nelm=100 + i),
            "branches": [{"id": "b", "stage": "static", "poscar_text": _poscar()}],
        })
        ledgers.append((rid, RunLedger("proj_clean", rid)))

    # 给每个 run 设定不同状态与标签：r001 普通已完成旧任务（可被清理）、r002 pinned、r003 latest_verified、r004 running、r005 最新 current
    statuses = {"r001": "verified", "r002": "verified", "r003": "verified", "r004": "running", "r005": "verified"}
    t_old = time.time() - 5 * 86400
    for rid, led in ledgers:
        with led.edit() as s:
            s["status"] = "done" if statuses[rid] != "running" else "running"
            b = s["branches"]["b"]
            b["status"] = statuses[rid]
            if statuses[rid] == "verified":
                b["verified_evidence"] = {"energy_ev": -50.0, "outcar_path": None}
                s["branches"]["b"]["verified_at"] = t_old
        # 手工回写 created_at / updated_at 到老时间以便测试 min_age_hours
        p = led.path
        d = json.loads(p.read_text(encoding="utf-8"))
        d["created_at"] = t_old
        d["updated_at"] = t_old
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

    # pinned 标记在 run.json 或 ledger
    with ledgers[1][1].edit() as s:
        s["pinned"] = True
    # 设置 CURRENT 指针：current=r005, latest_verified=r003
    task_dir = tmp_path / "proj_clean" / "tasks" / "cleanT"
    cur_p = task_dir / "CURRENT.json"
    cur_p.write_text(json.dumps({"current_run": "r005", "latest_verified_run": "r003"}), encoding="utf-8")

    before_snapshot = {p: p.read_bytes() for p in task_dir.rglob("*.json")}
    plan = plan_cleanup("proj_clean", "cleanT", keep_last=1, min_age_hours=24)
    # 只读计划绝不改任何文件
    for p, raw in before_snapshot.items():
        assert p.read_bytes() == raw

    cand_ids = [c["run_id"] for c in plan["candidates"]]
    assert cand_ids == ["r001"], f"候选清理列表不符合预期: {cand_ids}, kept={plan['kept']}"
    kept_reasons = {k["run_id"]: k["reason"] for k in plan["kept"]}
    assert "pinned" in kept_reasons["r002"].lower() or "钉" in kept_reasons["r002"] or "保护" in kept_reasons["r002"]
    assert kept_reasons["r003"]  # latest_verified 保护原因非空
    assert kept_reasons["r004"]  # 在跑/未终结保护原因非空
    assert kept_reasons["r005"]  # current/keep_last 保护原因非空


def test_apply_cleanup_trash_reversible_and_remote_guards_running_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend())
    for i, st_mode in enumerate(("verified", "running", "verified"), start=1):
        rid = f"r{i:03d}"
        eng.init_run({
            "project": "proj_trash", "task_id": "trashT", "run_id": rid,
            "node": "simnode", "auto_submit": True, "contract": _contract(nelm=100 + i),
            "branches": [{"id": "b", "stage": "static", "poscar_text": _poscar()}],
        })
        led = RunLedger("proj_trash", rid)
        with led.edit() as s:
            b = s["branches"]["b"]
            b["status"] = st_mode
            b["remote_dir"] = f"/fake/remote/tasks/trashT/runs/{rid}/work/b/a1"
            if st_mode == "verified":
                b["verified_evidence"] = {"energy_ev": -50.0}
        # 设成老时间
        p = led.path
        d = json.loads(p.read_text(encoding="utf-8"))
        d["created_at"] = d["updated_at"] = time.time() - 10 * 86400
        p.write_text(json.dumps(d), encoding="utf-8")

    # r001 本地+远端都可清；r003 本地可清但其远端作业仍在跑（测试 poll_jobs 返回 RUNNING 活跃）→ 远端拒绝动！
    class RemoteCheckBackend(SimulatedBackend):
        def __init__(self):
            super().__init__()
            self.trash_remote_calls = []

        def poll_jobs(self, node_name, items):
            out = {}
            for it in items:
                if "r003" in str(it.get("remote_dir")):
                    out[it["branch_id"]] = {"state": "RUNNING", "active": True, "done": False, "failed": False}
                else:
                    out[it["branch_id"]] = {"state": "COMPLETED", "active": False, "done": True, "failed": False}
            return out

        def trash_remote_run(self, node_name, remote_run_dir):
            self.trash_remote_calls.append(remote_run_dir)
            return True, "simulated mv to _trash"

    rb = RemoteCheckBackend()
    # 显式指定当前批次指针为 r002，让 r001/r003 进入候选（r003 的远端作业模拟仍在跑，须被远端守卫拦下）
    cur_p = tmp_path / "proj_trash" / "tasks" / "trashT" / "CURRENT.json"
    cur_p.write_text(json.dumps({"current_run": "r002", "latest_verified_run": None}), encoding="utf-8")
    plan = plan_cleanup("proj_trash", "trashT", keep_last=0, min_age_hours=1)
    res = apply_cleanup("proj_trash", plan, apply_local=True, apply_remote=True, backend=rb, mode="trash")

    # r001 本地移入回收站（不永久删除，回收站里 ledger 完好）
    assert "r001" in res["local_moved"]
    assert not (tmp_path / "proj_trash" / "tasks" / "trashT" / "runs" / "r001").exists()
    trash_root = tmp_path / "proj_trash" / "agent_trash"
    moved_ledgers = list(trash_root.rglob("ledger.json"))
    assert moved_ledgers and any("r001" in str(p) for p in moved_ledgers)

    # r001 远端已回收（mv 到 _trash），r003 远端因在跑被保护未回收
    assert any("r001" in p for p in rb.trash_remote_calls)
    assert not any("r003" in p for p in rb.trash_remote_calls)
    assert any(s["run_id"] == "r003" for s in res["remote_skipped"])


def test_cli_tasks_runs_and_cleanup_dry_run(tmp_path):
    import os
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "agent_core.py"
    env = dict(os.environ, PYTHONIOENCODING="utf-8", MATCALC_OUTPUTS_DIR=str(tmp_path))

    def run_cli(args):
        return subprocess.run([sys.executable, str(script), *args], cwd=str(repo), env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=90)

    for i in (1, 2):
        spec = {
            "project": "proj_cli_h", "task_id": "cliTask", "run_id": f"v{i}", "label": f"lbl{i}",
            "node": "simnode", "auto_submit": True, "contract": _contract(nelm=100 + i),
            "branches": [{"id": "b", "stage": "static", "poscar_text": _poscar()}],
        }
        sp = tmp_path / f"spec_{i}.json"
        sp.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        p = run_cli(["init", "--spec", str(sp), "--simulate"])
        assert p.returncode == 0, p.stderr + p.stdout
        iobj = json.loads(p.stdout.strip().splitlines()[-1])
        assert iobj["ok"] is True

    p_t = run_cli(["tasks", "--project", "proj_cli_h"])
    assert p_t.returncode == 0
    tobj = json.loads(p_t.stdout.strip().splitlines()[-1])
    assert tobj["tasks"][0]["task_id"] == "cliTask"

    p_r = run_cli(["runs", "--project", "proj_cli_h", "--task", "cliTask"])
    robj = json.loads(p_r.stdout.strip().splitlines()[-1])
    assert [r["run_id"] for r in robj["runs"]] == ["v1", "v2"]

    # dry-run 默认不清理
    p_c = run_cli(["cleanup", "--project", "proj_cli_h", "--task", "cliTask", "--keep-last", "1", "--min-age-hours", "0"])
    cobj = json.loads(p_c.stdout.strip().splitlines()[-1])
    assert cobj["dry_run"] is True
    assert (tmp_path / "proj_cli_h" / "tasks" / "cliTask" / "runs" / "v1").exists()


def test_remote_task_links_script_has_latest_symlink_and_current_json():
    import shutil as _sh
    import subprocess as _sp
    ssh = SshBackend()
    captured = {}
    ssh.node_cfg = lambda n: {"scheduler": "slurm", "workroot": "/data/work", "vasp_exe": "vasp_std"}
    def fake_run(cfg, rc, timeout=None, stdin_script=None):
        captured["s"] = stdin_script or ""
        return {"exit": 0, "stdout": "LINKS_OK\n", "stderr": ""}
    ssh._run_remote = fake_run
    ok, _ = ssh.maintain_remote_task_links("bkzhang", "projA", "taskX", current_run="r003", latest_verified_run="r002")
    assert ok is True
    s = captured["s"]
    assert "ln -sfn" in s and "CURRENT.json" in s and "runs/r003" in s
    bash = _find_working_bash()
    if bash:
        p = _sp.run([bash, "-n"], input=s.encode("utf-8"), capture_output=True, timeout=20)
        assert p.returncode == 0, p.stderr


def _find_working_bash():
    import os as _os
    import shutil as _sh
    import subprocess as _sp
    cands = []
    first = _sh.which("bash")
    if first:
        cands.append(first)
    for d in _os.environ.get("PATH", "").split(_os.pathsep):
        if not d:
            continue
        for name in ("bash", "bash.exe"):
            p = _os.path.join(d, name)
            if _os.path.isfile(p) and p not in cands:
                cands.append(p)
    for cand in cands:
        try:
            probe = _sp.run([cand, "-n"], input=b"true\n", capture_output=True, timeout=3)
            if probe.returncode == 0:
                return cand
        except (OSError, _sp.SubprocessError):
            continue
    return None


def test_run_loop_first_iter_busy_and_exception_no_unbound_local(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(energy_table={"s1": -50.0}))
    st = eng.init_run({
        "project": "proj_loop_guard", "task_id": "tguard", "node": "simnode", "auto_submit": True,
        "contract": _contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _poscar()}],
    })
    rid = st["run_id"]
    led = RunLedger("proj_loop_guard", rid, task_id="tguard")

    # 场景 1：首轮即遇 busy（另一进程持有推进锁）→ 不得抛 UnboundLocalError
    monkeypatch.setattr(eng, "tick", lambda p, r: {"busy": True})
    w_busy = eng.run_loop("proj_loop_guard", rid, poll_interval=0)
    assert w_busy["reason"] == "busy"

    # 场景 2：首轮 tick 抛未预期异常 → 不得抛 UnboundLocalError，且必须写 wake_event.json(reason="error")
    def _boom(p, r):
        raise RuntimeError("simulated tick crash")
    monkeypatch.setattr(eng, "tick", _boom)
    w_err = eng.run_loop("proj_loop_guard", rid, poll_interval=0)
    assert w_err["reason"] == "error"
    assert "simulated tick crash" in w_err.get("error", "")
    wake_disk = json.loads((led.dir / "wake_event.json").read_text(encoding="utf-8"))
    assert wake_disk["reason"] == "error"
