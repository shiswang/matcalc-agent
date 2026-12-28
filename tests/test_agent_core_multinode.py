"""阶段 5（分支级异构多集群路由、单节点并发配额隔离、跨集群清理与 doctor --all）离线回归测试。"""
from __future__ import annotations

import json
import time

from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core import Engine, collect_dashboard_data
from server.matcalc.agent_core.backends import SimulatedBackend, SshBackend
from server.matcalc.agent_core.housekeep import apply_cleanup, plan_cleanup
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.structures import _to_vasp5_poscar


def _nacl_poscar(a: float = 5.64) -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(a), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def _neb_pair() -> tuple[str, str]:
    lat = Lattice.cubic(6.0)
    s_i = Structure(lat, ["Na", "Cl"], [[0.15, 0.5, 0.5], [0.5, 0.0, 0.0]])
    s_f = Structure(lat, ["Na", "Cl"], [[0.85, 0.5, 0.5], [0.5, 0.0, 0.0]])
    return _to_vasp5_poscar(s_i), _to_vasp5_poscar(s_f)


def test_multinode_heterogeneous_slurm_and_torque_routing_quarantine_and_cleanup(tmp_path, monkeypatch):
    """单次运行同时跨 Slurm(remote_cat) + Torque(local_upload) + 隔离节点 hzw，含分支级 ppn 与跨集群远端清理。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos_bulk = _nacl_poscar(5.64)
    pos_i, pos_f = _neb_pair()

    backend = SimulatedBackend(
        node_cfgs={
            "slurm_fast": {
                "scheduler": "slurm", "queue": "cpu64", "max_ppn": 48,
                "vasp_exe": "vasp_std", "vasp_setup": "module load vasp/6.4",
                "workroot": "/slurm/work", "vasp_quarantined": False,
            },
            "pbs_small": {
                "scheduler": "torque", "queue": "batch", "max_ppn": 16,
                "vasp_exe": "vasp_std", "vasp_setup": "source /opt/intel/setvars.sh",
                "workroot": "/pbs/work", "vasp_quarantined": False,
            },
            "hzw": {
                "scheduler": "torque", "queue": "batch", "max_ppn": 24,
                "vasp_exe": "vasp_std", "vasp_setup": "source /opt/intel/setvars.sh",
                "workroot": "/hzw/work", "vasp_quarantined": True,
            },
        },
        potcar_modes={
            "slurm_fast": "remote_cat",
            "pbs_small": "local_upload",
            "hzw": "local_upload",
        },
    )
    eng = Engine(backend=backend)
    spec = {
        "project": "proj_multi", "task_id": "t_multi", "run_id": "r_old_multi",
        "node": "slurm_fast", "ppn": 16, "auto_submit": True,
        "contract": {
            "name": "c_multi", "scheme": "GGA", "align_mp": True,
            "encut": 520, "ismear": 0, "sigma": 0.05, "ivdw": 11,
            "u_map": {}, "u_source": "none", "kpoints_grid": [2, 2, 2], "ispin": 1,
        },
        "branches": [
            # 默认走 slurm_fast（且派生 __static 子分支也须继承节点）
            {"id": "bulk_slurm", "group": "g1", "stage": "relax", "want_static": True, "poscar_text": pos_bulk},
            # 显式路由到 Torque 节点 pbs_small
            {"id": "ref_pbs", "group": "g1", "node": "pbs_small", "ppn": 8, "stage": "static", "coeff": -1.0,
             "is_reference": True, "poscar_text": pos_bulk, "use_cache": False},
            # 分支级 ppn=15 整除 neb_images=3（顶层 ppn=16 不整除也不误拦）
            {"id": "neb_slurm", "group": "neb", "node": "slurm_fast", "ppn": 15, "stage": "neb",
             "neb_images": 3, "poscar_text": pos_i, "neb_final_poscar": pos_f},
            # 显式路由到隔离节点 hzw -> 仅此分支挂起等待 node_quarantine 闸门
            {"id": "probe_hzw", "group": "hzw_g", "node": "hzw", "ppn": 12, "stage": "static",
             "poscar_text": pos_bulk, "use_cache": False},
        ],
    }
    st = eng.init_run(spec)
    w1 = eng.run_loop("proj_multi", st["run_id"], poll_interval=0, task_id="t_multi")
    assert w1["reason"] == "human_gate"
    # 非隔离节点上的分支（含派生的 bulk_slurm__static）应当全部已自动跑完并核验！
    st_mid = RunLedger("proj_multi", st["run_id"], task_id="t_multi").load()
    assert st_mid["branches"]["bulk_slurm"]["status"] == "verified"
    assert st_mid["branches"]["bulk_slurm__static"]["status"] == "verified"
    assert st_mid["branches"]["ref_pbs"]["status"] == "verified"
    assert st_mid["branches"]["neb_slurm"]["status"] == "verified"
    assert st_mid["branches"]["probe_hzw"]["status"] == "waiting_human"
    assert st_mid["branches"]["probe_hzw"]["gate_kind"] == "node_quarantine"

    # 放行 hzw 隔离闸门后全部完成
    gid = w1["gates"][0]["gate_id"]
    eng.approve("proj_multi", st["run_id"], gid, "approve", task_id="t_multi")
    w2 = eng.run_loop("proj_multi", st["run_id"], poll_interval=0, task_id="t_multi")
    assert w2["reason"] == "done" and w2["complete"] is True

    # 校验各节点作业脚本类型与 POTCAR 模式完全隔离正确
    led = RunLedger("proj_multi", st["run_id"], task_id="t_multi")
    assert (led.branch_dir("bulk_slurm") / "a1" / "input" / "job.sbatch").is_file()
    assert not (led.branch_dir("bulk_slurm") / "a1" / "input" / "POTCAR").exists()  # remote_cat
    pbs_script = (led.branch_dir("ref_pbs") / "a1" / "input" / "job.pbs")
    assert pbs_script.is_file()
    assert "-machinefile $PBS_NODEFILE" in pbs_script.read_text(encoding="utf-8")
    assert (led.branch_dir("ref_pbs") / "a1" / "input" / "POTCAR").is_file()  # local_upload

    assert set(backend.submissions_by_node["slurm_fast"]) == {"bulk_slurm", "bulk_slurm__static", "neb_slurm"}
    assert backend.submissions_by_node["pbs_small"] == ["ref_pbs"]
    assert backend.submissions_by_node["hzw"] == ["probe_hzw"]

    # 看板聚合显示多节点标记
    snap = collect_dashboard_data(project="proj_multi")
    assert snap["runs"][0]["node"] == "hzw+pbs_small+slurm_fast"

    # 再造一个更新的 current run，并将 r_old_multi 创建时间拨回 24h 前，测试跨 3 集群同步远端回收站清理
    with led.edit() as s_age:
        s_age["created_at"] = time.time() - 86400
    spec_new = {
        **spec, "run_id": "r_newer",
        "branches": [{"id": "b_new", "stage": "static", "poscar_text": pos_bulk, "use_cache": False}],
    }
    eng.init_run(spec_new)
    eng.run_loop("proj_multi", "r_newer", poll_interval=0, task_id="t_multi")

    cplan = plan_cleanup("proj_multi", "t_multi", keep_last=1, min_age_hours=1.0, mode="trash")
    assert [c["run_id"] for c in cplan["candidates"]] == ["r_old_multi"]
    cres = apply_cleanup("proj_multi", cplan, apply_local=True, apply_remote=True, backend=backend, mode="trash")
    assert "r_old_multi" in cres["remote_trashed"]
    assert set(backend.trashed_by_node.keys()) == {"slurm_fast", "pbs_small", "hzw"}


def test_per_node_concurrency_budget_isolation_and_multinode_abort(tmp_path, monkeypatch):
    """budgets.max_parallel_per_node 限制慢节点并发而不阻塞另一空闲节点；abort 按实际节点精准撤单。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos = _nacl_poscar()
    backend = SimulatedBackend(
        node_cfgs={
            "node_a": {"scheduler": "slurm", "max_ppn": 32, "workroot": "/na", "vasp_quarantined": False},
            "node_b": {"scheduler": "slurm", "max_ppn": 32, "workroot": "/nb", "vasp_quarantined": False},
        },
        behaviors={
            "a1": [{"kind": "ok", "finish_polls": 5}],
            "a2": [{"kind": "ok", "finish_polls": 5}],
            "b1": [{"kind": "ok", "finish_polls": 5}],
            "b2": [{"kind": "ok", "finish_polls": 5}],
        },
    )
    eng = Engine(backend=backend)
    spec = {
        "project": "proj_cap", "task_id": "t_cap", "node": "node_a", "auto_submit": True,
        "budgets": {"max_parallel_jobs": 8, "max_parallel_per_node": {"node_a": 1, "node_b": 2}},
        "contract": {
            "name": "c_cap", "scheme": "GGA", "align_mp": True,
            "encut": 520, "ismear": 0, "sigma": 0.05, "u_map": {}, "u_source": "none",
            "kpoints_grid": [2, 2, 2], "ispin": 1,
        },
        "branches": [
            {"id": "a1", "node": "node_a", "stage": "static", "poscar_text": pos, "use_cache": False},
            {"id": "a2", "node": "node_a", "stage": "static", "poscar_text": pos, "use_cache": False},
            {"id": "b1", "node": "node_b", "stage": "static", "poscar_text": pos, "use_cache": False},
            {"id": "b2", "node": "node_b", "stage": "static", "poscar_text": pos, "use_cache": False},
        ],
    }
    st = eng.init_run(spec)
    eng.tick("proj_cap", st["run_id"], task_id="t_cap")

    st_now = eng.status("proj_cap", st["run_id"], task_id="t_cap")
    by_id = {b["id"]: b for b in st_now["branches"]}
    assert by_id["a1"]["status"] in ("submitted", "running")
    assert by_id["a2"]["status"] == "inputs_ready"  # node_a 已满 1 个并发槽
    assert by_id["b1"]["status"] in ("submitted", "running")
    assert by_id["b2"]["status"] in ("submitted", "running")  # node_b 未受 node_a 阻塞

    pl = eng.plan("proj_cap", st["run_id"], task_id="t_cap")
    p_map = {x["branch_id"]: x for x in pl["branch_actions"]}
    assert p_map["a2"]["action"] == "WAIT_CAPACITY" and p_map["a2"]["node"] == "node_a"

    ab = eng.abort_branches("proj_cap", st["run_id"], task_id="t_cap")
    assert ab["ok"] is True
    assert len(backend.cancels_by_node["node_a"]) == 1
    assert len(backend.cancels_by_node["node_b"]) == 2


def test_doctor_all_aggregation_and_cli_flags(monkeypatch, capsys):
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setattr(
        SshBackend, "list_configured_nodes",
        lambda self: (["bkzhang", "deadnode", "hzw"], "hzw"),
    )
    fake_reports = {
        "bkzhang": {"ok": True, "node": "bkzhang", "quarantined": False, "scheduler": "slurm", "errors": [], "warnings": []},
        "hzw": {"ok": True, "node": "hzw", "quarantined": True, "scheduler": "torque", "errors": [], "warnings": ["quarantined"]},
        "deadnode": {"ok": False, "node": "deadnode", "quarantined": False, "scheduler": "slurm", "errors": ["timeout"], "warnings": []},
    }
    monkeypatch.setattr(
        SshBackend, "doctor",
        lambda self, node_name, use_vasp6=False: dict(fake_reports[node_name]),
    )

    rc_missing = ac_cli.main(["doctor"])
    assert rc_missing == 2
    assert "doctor 需要指定" in json.loads(capsys.readouterr().out.strip())["error"]

    rc_all = ac_cli.main(["doctor", "--all"])
    assert rc_all == 2  # 存在 deadnode 时整体 ok=False，但 any_healthy=True 且推荐非隔离健康节点 bkzhang
    out = json.loads(capsys.readouterr().out.strip())
    assert out["any_healthy"] is True
    assert out["healthy_nodes"] == ["bkzhang"]
    assert out["quarantined_ok_nodes"] == ["hzw"]
    assert out["failed_nodes"] == ["deadnode"]
    assert out["recommended_node"] == "bkzhang"
