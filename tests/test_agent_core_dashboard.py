"""阶段 3（AgentCore 只读 HTML 看板 + dsh_bridge 接通）离线回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from pymatgen.core import Lattice, Structure

from server.matcalc import dsh_bridge
from server.matcalc.agent_core import (
    Engine,
    collect_dashboard_data,
    write_dashboard_html,
)
from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.structures import _to_vasp5_poscar


def _nacl() -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.64), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def test_dashboard_collect_render_and_cli_readonly(tmp_path, monkeypatch, capsys):
    """看板只读聚合已完成批次与挂起闸门批次，输出含 approve 命令与内联图的自包含 HTML，绝不改账本。"""
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    # Run 1：完整跑完 static + bader + dos
    eng_ok = Engine(backend=SimulatedBackend(
        energy_table={"s1": -28.73, "s1__dos": -28.735, "s1__bader": -28.731},
        behaviors={"s1__dos": [{"kind": "ok", "dos_gap_eV": 5.11, "efermi_eV": -0.72}]},
    ))
    st1 = eng_ok.init_run({
        "project": "proj_dash", "task_id": "t_done", "node": "simnode", "auto_submit": True,
        "contract": {"name": "mp_nacl", "scheme": "GGA", "align_mp": True, "encut": 520, "ismear": -5, "sigma": 0.05,
                     "ivdw": 11, "u_map": {}, "u_source": "none", "kpoints_grid": [3, 3, 3], "ispin": 1},
        "branches": [{"id": "s1", "group": "g1", "stage": "static", "want_dos": True, "want_bader": True, "poscar_text": _nacl()}],
    })
    assert eng_ok.run_loop("proj_dash", st1["run_id"], poll_interval=0, task_id="t_done")["reason"] == "done"

    # Run 2：auto_submit=False 停在 submit_approval 闸门
    eng_gate = Engine(backend=SimulatedBackend())
    st2 = eng_gate.init_run({
        "project": "proj_dash", "task_id": "t_gate", "node": "simnode", "auto_submit": False,
        "contract": {"name": "mp_nacl", "scheme": "GGA", "align_mp": True, "encut": 520, "ismear": -5, "sigma": 0.05,
                     "ivdw": 11, "u_map": {}, "u_source": "none", "kpoints_grid": [3, 3, 3], "ispin": 1},
        "branches": [{"id": "s_wait", "group": "g2", "stage": "static", "use_cache": False, "poscar_text": _nacl()}],
    })
    assert eng_gate.run_loop("proj_dash", st2["run_id"], poll_interval=0, task_id="t_gate")["reason"] == "human_gate"

    led2 = RunLedger("proj_dash", st2["run_id"], task_id="t_gate")
    rev_before = led2.load()["revision"]

    snap = collect_dashboard_data(project="proj_dash")
    assert snap["project_count"] == 1 and snap["task_count"] == 2 and snap["run_count"] == 2
    assert snap["open_gates_count"] == 1
    assert "--task t_gate" in snap["open_gates"][0]["approve_cmd"]

    out_html = tmp_path / "custom_dash.html"
    res = write_dashboard_html(project="proj_dash", out_path=str(out_html))
    assert res["ok"] is True and out_html.is_file()
    html_txt = out_html.read_text(encoding="utf-8")
    assert "MatCalcAgent" in html_txt and "submit_approval" in html_txt and "t_gate" in html_txt
    assert "Bader" in html_txt and "DOS" in html_txt
    # 严格只读：账本 revision 不变
    assert led2.load()["revision"] == rev_before

    # CLI dashboard 返回单行合法 JSON
    rc = ac_cli.main(["dashboard", "--project", "proj_dash"])
    assert rc == 0
    j = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert j["ok"] is True and j["open_gates_count"] == 1 and Path(j["html_path"]).is_file()


def test_dsh_bridge_agent_core_ops_readonly(tmp_path, monkeypatch):
    """dsh_bridge 新增 agent_core_list / agent_core_gates 及 list_tasks 附带 AgentCore 字段。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend())
    st = eng.init_run({
        "project": "proj_bridge", "task_id": "t_br", "node": "simnode", "auto_submit": False,
        "contract": {"name": "c", "scheme": "GGA", "align_mp": True, "encut": 520, "ismear": -5, "sigma": 0.05,
                     "ivdw": 11, "u_map": {}, "u_source": "none", "kpoints_grid": [3, 3, 3], "ispin": 1},
        "branches": [{"id": "b1", "group": "g", "stage": "static", "poscar_text": _nacl()}],
    })
    assert eng.run_loop("proj_bridge", st["run_id"], poll_interval=0, task_id="t_br")["reason"] == "human_gate"

    r_list = dsh_bridge.handle({"op": "agent_core_list", "project": "proj_bridge"})
    assert r_list["ok"] is True and r_list["count"] == 1 and r_list["open_gates_count"] == 1

    r_gates = dsh_bridge.handle({"op": "agent_core_gates"})
    assert r_gates["ok"] is True and r_gates["open_gates_count"] == 1
    assert r_gates["open_gates"][0]["project"] == "proj_bridge"

    r_tasks = dsh_bridge.handle({"op": "list_tasks", "project": "proj_bridge"})
    assert r_tasks["ok"] is True and len(r_tasks["agent_core_tasks"]) == 1 and len(r_tasks["agent_core_open_gates"]) == 1
