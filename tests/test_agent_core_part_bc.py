"""AgentCore Part B (dos / aimd) & Part C (sockets CLI / wake_event anomaly packets / reused_from 保护) TDD 测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.contract import ProtocolContract
from server.matcalc.agent_core.engine import Engine, validate_spec_dict
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.verify import parse_incar
from server.matcalc.structures import _to_vasp5_poscar


def _nacl_poscar(a: float = 5.64) -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(a), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def _base_contract(**kw):
    c = {
        "name": "mp_gga_nacl", "scheme": "GGA", "align_mp": True,
        "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
        "u_map": {}, "u_source": "none",
        "kpoints_grid": [3, 3, 3], "ispin": 1,
    }
    c.update(kw)
    return c


# ═══════════════════════ B1：DOS 阶段（独立运行 + 静态后自动派生 + 带隙提取） ═══════════════════════

def test_B1_relax_static_dos_auto_fanout_and_gap_reporting(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    spec = {
        "project": "proj_dos", "task_id": "nacl_dos_chain", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [
            {
                "id": "nacl", "group": "bulk", "stage": "relax",
                "want_static": True, "want_dos": True,
                "dos_kpoints_grid": [6, 6, 6], "nedos": 2500,
                "coeff": 1.0, "poscar_text": _nacl_poscar(),
            }
        ],
    }
    v = validate_spec_dict(spec)
    assert v["errors"] == [], v["errors"]

    b = SimulatedBackend(
        energy_table={"nacl": -28.10, "nacl__static": -28.73, "nacl__dos": -28.735},
        behaviors={"nacl__dos": [{"kind": "ok", "dos_gap_eV": 5.18, "efermi_eV": 1.25}]},
    )
    eng = Engine(backend=b)
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_dos", st["run_id"], poll_interval=0)
    assert wake["reason"] == "done", wake

    led = RunLedger("proj_dos", st["run_id"], task_id="nacl_dos_chain")
    st_end = led.load()
    assert "nacl__static" in st_end["branches"]
    assert "nacl__dos" in st_end["branches"]
    assert st_end["branches"]["nacl__dos"]["status"] == "verified"

    # 检查 DOS 输入：NSW=0, IBRION=-1, LORBIT=11, NEDOS=2500, 独立密网格 6 6 6
    dos_in = led.branch_dir("nacl__dos") / "a1" / "input"
    inc = parse_incar((dos_in / "INCAR").read_text(encoding="utf-8"))
    kpt = (dos_in / "KPOINTS").read_text(encoding="utf-8")
    assert inc["NSW"] == "0" and inc["IBRION"] == "-1"
    assert inc["LORBIT"] == "11" and int(float(inc["NEDOS"])) == 2500
    assert "6 6 6" in kpt

    # 静态网格仍为 3 3 3，不被 DOS 污染；且组能量只取 nacl__static（-28.73），不混入 dos
    stat_kpt = (led.branch_dir("nacl__static") / "a1" / "input" / "KPOINTS").read_text(encoding="utf-8")
    assert "3 3 3" in stat_kpt

    summary = eng.synthesize("proj_dos", st["run_id"], write=True)
    assert summary["groups"]["bulk"]["value_eV"] == pytest.approx(-28.73)
    assert "nacl__dos" in summary["dos_results"]
    dos_res = summary["dos_results"]["nacl__dos"]
    assert dos_res["has_doscar"] is True
    assert dos_res["band_gap_eV"] == pytest.approx(5.18)
    assert dos_res["efermi_eV"] == pytest.approx(1.25)

    rep = (led.dir / "report.md").read_text(encoding="utf-8")
    assert "DOS" in rep and "5.18" in rep

    # 确认 ProtocolContract.for_branch 对 dos_kpoints_grid 生成独立指纹（避免与粗网格 static 缓存撞键）
    c_main = ProtocolContract.from_dict(spec["contract"])
    c_dos = c_main.for_branch({"stage": "dos", "dos_kpoints_grid": [6, 6, 6]})
    assert c_dos.physics_fingerprint() != c_main.physics_fingerprint()


def test_B1_standalone_dos_branch_and_real_vasprun_extraction(tmp_path, monkeypatch, nacl_vasprun):
    """独立 dos 分支 + 用仓库真实 NaCl_vasprun.xml 锚点验证带隙提取（≈5.18 eV）与 TDOS 出图。"""
    from server.matcalc.agent_core.verify import extract_dos_summary

    info = extract_dos_summary(nacl_vasprun.parent, vasprun_override=nacl_vasprun, plot_out_dir=tmp_path)
    assert info["has_vasprun"] is True
    assert info["band_gap_eV"] == pytest.approx(5.18, abs=0.15)
    assert info["efermi_eV"] is not None
    assert info["tdos_png"] and Path(info["tdos_png"]).is_file()

    # 独立 stage="dos" 分支可完整跑通，且 SshBackend.collect_outputs 会尝试拉 vasprun.xml 与 DOSCAR
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    spec = {
        "project": "proj_dos_only", "task_id": "t_dos", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "nacl_dos", "stage": "dos", "dos_kpoints_grid": [5, 5, 5], "poscar_text": _nacl_poscar()}],
    }
    eng = Engine(backend=SimulatedBackend(energy_table={"nacl_dos": -28.73}))
    st = eng.init_run(spec)
    w = eng.run_loop("proj_dos_only", st["run_id"], poll_interval=0)
    assert w["reason"] == "done", w
    s = eng.synthesize("proj_dos_only", st["run_id"], write=False)
    assert "nacl_dos" in s["dos_results"]


# ═══════════════════════ B2：AIMD 阶段（步数/温度真审计 + CONTCAR 断点续算 + XDATCAR 分段回收） ═══════════════════════

def test_B2_aimd_truncated_continuation_step_audit_and_xdatcar_segments(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    # 含 H 体系 POTIM > 0.5 fs 应给出警告
    h_pos = _to_vasp5_poscar(Structure(Lattice.cubic(6.0), ["Li", "H", "O"], [[0, 0, 0], [0.5, 0.5, 0.5], [0.5, 0, 0]]))
    v_h = validate_spec_dict({
        "project": "proj_h_warn", "node": "simnode",
        "contract": _base_contract(),
        "branches": [{"id": "md_h", "stage": "aimd", "aimd_steps": 100, "aimd_temp": 600.0, "aimd_potim": 1.0, "poscar_text": h_pos}],
    })
    assert "AIMD_H_POTIM_TOO_LARGE" in [w["code"] for w in v_h["warnings"]]

    spec = {
        "project": "proj_aimd", "task_id": "nacl_600k_md", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(kpoints_grid=None),
        "branches": [
            {
                "id": "md_600k", "group": "md", "stage": "aimd",
                "aimd_steps": 100, "aimd_temp": 600.0, "aimd_potim": 1.0, "aimd_ensemble": "nvt",
                "poscar_text": _nacl_poscar(),
            }
        ],
    }
    v = validate_spec_dict(spec)
    assert v["errors"] == [], v["errors"]

    # attempt 1 跑 60 步后超时中断（无 normal_end，但有 CONTCAR + XDATCAR）；attempt 2 自动续跑剩余 40 步并正常完成
    b = SimulatedBackend(
        behaviors={"md_600k": [
            {"kind": "aimd_partial", "md_steps_done": 60, "md_temp_K": 605.0},
            {"kind": "ok", "md_steps_done": 40, "md_temp_K": 598.0},
        ]},
    )
    eng = Engine(backend=b)
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_aimd", st["run_id"], poll_interval=0)
    assert wake["reason"] == "done", wake

    led = RunLedger("proj_aimd", st["run_id"], task_id="nacl_600k_md")
    br = led.load()["branches"]["md_600k"]
    assert br["status"] == "verified"
    assert br["attempt"] == 2
    assert br["aimd_resumes"] == 1
    assert br["aimd_completed_steps"] == 100
    assert len(br["aimd_xdatcar_segments"]) == 2
    assert all(Path(p).is_file() for p in br["aimd_xdatcar_segments"])

    inc1 = parse_incar((led.branch_dir("md_600k") / "a1" / "input" / "INCAR").read_text(encoding="utf-8"))
    inc2 = parse_incar((led.branch_dir("md_600k") / "a2" / "input" / "INCAR").read_text(encoding="utf-8"))
    kpt1 = (led.branch_dir("md_600k") / "a1" / "input" / "KPOINTS").read_text(encoding="utf-8")
    assert inc1["IBRION"] == "0" and int(float(inc1["NSW"])) == 100
    assert float(inc1["TEBEG"]) == pytest.approx(600.0) and int(float(inc1["ISIF"])) == 2
    assert "1 1 1" in kpt1
    assert int(float(inc2["NSW"])) == 40  # 断点续算自动扣除前段已完成步数

    summary = eng.synthesize("proj_aimd", st["run_id"], write=True)
    assert "md_600k" in summary["aimd_results"]
    ar = summary["aimd_results"]["md_600k"]
    assert ar["completed_steps"] == 100 and ar["target_steps"] == 100
    assert len(ar["xdatcar_segments"]) == 2
    rep = (led.dir / "report.md").read_text(encoding="utf-8")
    assert "AIMD" in rep and "100/100" in rep


def test_B2_aimd_fake_complete_short_steps_and_temp_drift_audit():
    """027 教训：哪怕 OUTCAR 有正常结束行，只要实跑步数 < 目标步数仍判 AIMD_STEPS_INCOMPLETE；温度偏离 >15% 报警告。"""
    from server.matcalc.agent_core.policy import classify_outcar_failure
    from server.matcalc.agent_core.verify import audit_outcar

    c = ProtocolContract(encut=520, ismear=-5, ivdw=11, ispin=1)
    outcar_fake_ok = (
        " TITEL  = PAW_PBE Na_pv 19Sep2006\n TITEL  = PAW_PBE Cl 06Sep2000\n"
        "   ENCUT  =  520.0 eV\n   ISMEAR = -5\n   IVDW = 11\n   NSW = 5000\n"
        "   IBRION = 0\n"
        " Iteration   1(  1)\n aborting loop because EDIFF is reached\n"
        " free  energy   TOTEN  = -28.0 eV\n energy(sigma->0) = -28.0\n"
        " General timing and accounting informations for this job:\n"
    )
    osz_short = "\n".join(f"  {i} T=   850.0 E= -28.0 F= -28.0 E0= -28.0 EK= 0.1" for i in range(1, 2775)) + "\n"
    xdat_short = "NaCl\n1.0\n5 0 0\n0 5 0\n0 0 5\nNa Cl\n1 1\n" + "".join(
        f"Direct configuration= {i}\n  0.0 0.0 0.0\n  0.5 0.5 0.5\n" for i in range(1, 2775)
    )
    fs = audit_outcar(
        outcar_fake_ok, c, ["Na", "Cl"], "aimd",
        oszicar_text=osz_short, xdatcar_text=xdat_short,
        aimd_spec={"target_steps": 5000, "prior_steps": 0, "target_temp": 600.0, "temp_end": 600.0, "temp_tol_pct": 15.0},
    )
    codes_err = {f.code for f in fs if f.severity == "error"}
    codes_warn = {f.code for f in fs if f.severity == "warn"}
    assert "AIMD_STEPS_INCOMPLETE" in codes_err
    assert "AIMD_TEMP_DRIFT" in codes_warn
    assert classify_outcar_failure(fs) == "aimd_incomplete"

    # 零步假完成不得走自动续算，必须归为 aborted_or_crash 升闸门
    fs0 = audit_outcar(
        outcar_fake_ok, c, ["Na", "Cl"], "aimd",
        oszicar_text="", xdatcar_text="",
        aimd_spec={"target_steps": 5000, "prior_steps": 0, "target_temp": 600.0, "temp_end": 600.0},
    )
    assert classify_outcar_failure(fs0) == "aborted_or_crash"


# ═══════════════════════ Part C：wake_event 异常证据包、CLI 接地门禁与 reused_from 清理保护 ═══════════════════════

def test_C1_wake_event_attaches_bounded_anomaly_packets_and_cli_anomaly_packet(tmp_path, monkeypatch, capsys):
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    mn_pos = _to_vasp5_poscar(Structure(Lattice.cubic(5.0), ["Na", "Mn", "O"], [[0, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]]))
    spec = {
        "project": "proj_anom", "task_id": "t_anom", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(u_map={"Mn": 3.9}, u_source="mp_official", ispin=2),
        "branches": [{"id": "bad_u", "stage": "static", "poscar_text": mn_pos}],
    }
    eng = Engine(backend=SimulatedBackend(behaviors={"bad_u": ["u_corrupt"]}))
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_anom", st["run_id"], poll_interval=0)
    assert wake["reason"] == "human_gate"
    pkts = wake.get("anomaly_packets") or {}
    assert "bad_u" in pkts
    assert "OUTCAR_U_MISMATCH" in (pkts["bad_u"].get("error_codes") or [])
    assert "NELM" in (pkts["bad_u"].get("allowed_solver_keys") or [])
    assert len(json.dumps(pkts["bad_u"], ensure_ascii=False)) <= 2600

    # CLI anomaly-packet 只读命令
    rc = ac_cli.main(["anomaly-packet", "--project", "proj_anom", "--run", st["run_id"]])
    assert rc == 0
    out_j = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out_j["ok"] is True and "bad_u" in out_j["packets"]


def test_C2_cli_check_grounding_accepts_verified_numbers_and_catches_hallucination(tmp_path, monkeypatch, capsys):
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    spec = {
        "project": "proj_grd", "task_id": "t_grd", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "nacl", "group": "bulk", "stage": "static", "want_dos": True, "poscar_text": _nacl_poscar()}],
    }
    eng = Engine(backend=SimulatedBackend(
        energy_table={"nacl": -28.73, "nacl__dos": -28.735},
        behaviors={"nacl__dos": [{"kind": "ok", "dos_gap_eV": 5.18, "efermi_eV": 1.25}]},
    ))
    st = eng.init_run(spec)
    assert eng.run_loop("proj_grd", st["run_id"], poll_interval=0)["reason"] == "done"

    # 正确引用已核验的能量与 DOS 带隙 → exit 0, grounded=True
    rc_ok = ac_cli.main([
        "check-grounding", "--project", "proj_grd", "--run", st["run_id"],
        "--text", "计算完成：NaCl 能量为 -28.73 eV，DOS 带隙约 5.18 eV。",
    ])
    assert rc_ok == 0
    j_ok = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert j_ok["grounded"] is True and j_ok["ungrounded_numbers"] == []

    # 编造未核验数值 9.99 → exit 2, grounded=False
    txt_f = tmp_path / "draft.txt"
    txt_f.write_text("NaCl 能量为 -28.73 eV，预测带隙高达 9.99 eV。", encoding="utf-8")
    rc_bad = ac_cli.main([
        "check-grounding", "--project", "proj_grd", "--run", st["run_id"],
        "--text-file", str(txt_f),
    ])
    assert rc_bad == 2
    j_bad = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert j_bad["grounded"] is False and 9.99 in j_bad["ungrounded_numbers"]


def test_C3_cleanup_protects_runs_referenced_by_kept_reused_from(tmp_path, monkeypatch):
    from server.matcalc.agent_core.housekeep import plan_cleanup

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(energy_table={"s1": -28.73, "s_old": -10.0}))

    # r001: 独立旧测试（无引用，应可被清）
    st0 = eng.init_run({
        "project": "proj_refkeep", "task_id": "t_ref", "run_id": "r001", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s_old", "stage": "static", "poscar_text": _nacl_poscar(5.80)}],
    })
    assert eng.run_loop("proj_refkeep", st0["run_id"], poll_interval=0)["reason"] == "done"

    # r002: 真正算 s1 并落盘 OUTCAR
    st1 = eng.init_run({
        "project": "proj_refkeep", "task_id": "t_ref", "run_id": "r002", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _nacl_poscar(5.64)}],
    })
    assert eng.run_loop("proj_refkeep", st1["run_id"], poll_interval=0)["reason"] == "done"

    # r003: 命中缓存复用 r002 的 OUTCAR（current）
    st2 = eng.init_run({
        "project": "proj_refkeep", "task_id": "t_ref", "run_id": "r003", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _nacl_poscar(5.64)}],
    })
    assert eng.run_loop("proj_refkeep", st2["run_id"], poll_interval=0)["reason"] == "done"

    plan = plan_cleanup("proj_refkeep", "t_ref", keep_last=1, min_age_hours=0.0)
    cand_ids = {c["run_id"] for c in plan["candidates"]}
    kept_map = {k["run_id"]: k["reason"] for k in plan["kept"]}
    assert "r003" in kept_map
    assert "r002" in kept_map and "reused_from" in kept_map["r002"]
    assert "r002" not in cand_ids
    assert "r001" in cand_ids  # 未被任何保留批次引用，正常进入候选清理


def test_C4_same_run_id_across_multiple_tasks_disambiguated_by_task_id(tmp_path, monkeypatch, capsys):
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(energy_table={"b_a": -11.11, "b_b": -22.22}))

    st_a = eng.init_run({
        "project": "proj_multi_t", "task_id": "task_alpha", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "b_a", "group": "ga", "stage": "static", "poscar_text": _nacl_poscar(5.64)}],
    })
    st_b = eng.init_run({
        "project": "proj_multi_t", "task_id": "task_beta", "node": "simnode", "auto_submit": True,
        "contract": _base_contract(),
        "branches": [{"id": "b_b", "group": "gb", "stage": "static", "poscar_text": _nacl_poscar(5.70)}],
    })
    # 两个不同任务家都自动分配了 r001
    assert st_a["run_id"] == "r001" and st_b["run_id"] == "r001"
    assert eng.run_loop("proj_multi_t", "r001", poll_interval=0, task_id="task_alpha")["reason"] == "done"
    assert eng.run_loop("proj_multi_t", "r001", poll_interval=0, task_id="task_beta")["reason"] == "done"

    # CLI 通过 --task 精确消歧 status 与 check-grounding
    assert ac_cli.main(["status", "--project", "proj_multi_t", "--task", "task_alpha", "--run", "r001"]) == 0
    ja = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ja["task_id"] == "task_alpha" and ja["branches"][0]["id"] == "b_a"

    assert ac_cli.main([
        "check-grounding", "--project", "proj_multi_t", "--task", "task_alpha", "--run", "r001",
        "--text", "任务 alpha 能量为 -11.11 eV。",
    ]) == 0
    capsys.readouterr()
    assert ac_cli.main([
        "check-grounding", "--project", "proj_multi_t", "--task", "task_beta", "--run", "r001",
        "--text", "任务 beta 能量为 -22.22 eV。",
    ]) == 0
    capsys.readouterr()
    # 串台（拿 beta 的 -22.22 去校验 alpha）必须报错
    assert ac_cli.main([
        "check-grounding", "--project", "proj_multi_t", "--task", "task_alpha", "--run", "r001",
        "--text", "误引用 -22.22 eV。",
    ]) == 2


def test_B2_aimd_skips_outcar_cache_and_preserves_contcar_velocities_on_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos = _nacl_poscar()
    # 先跑 10 步 NVT，验证不会污染后续 20 步 AIMD 缓存
    eng1 = Engine(backend=SimulatedBackend(energy_table={"md1": -26.5}))
    st1 = eng1.init_run({
        "project": "proj_md_cache", "task_id": "t_md", "node": "simnode", "auto_submit": True,
        "contract": {**_base_contract(), "kpoints_grid": [1, 1, 1], "ismear": 0},
        "branches": [{"id": "md1", "stage": "aimd", "aimd_steps": 10, "aimd_temp": 300.0, "poscar_text": pos}],
    })
    assert eng1.run_loop("proj_md_cache", st1["run_id"], poll_interval=0, task_id="t_md")["reason"] == "done"

    # 往第一段 collected/CONTCAR 写入带原子速度块的真实 VASP5 续算格式，再用 existing_outcar 续算到 20 步
    led1 = RunLedger("proj_md_cache", st1["run_id"], task_id="t_md")
    cdir = led1.branch_dir("md1") / "a1" / "collected"
    vel_block = "\n\n  0.0040 -0.0020 -0.0010\n  0.0003  0.0002 -0.0015\n" + "  0.0001  0.0001  0.0001\n" * 6
    (cdir / "CONTCAR").write_text(pos.rstrip("\n") + vel_block, encoding="utf-8")

    backend2 = SimulatedBackend(energy_table={"md2": -26.6})
    eng2 = Engine(backend=backend2)
    st2 = eng2.init_run({
        "project": "proj_md_cache", "task_id": "t_md_resume", "node": "simnode", "auto_submit": True,
        "contract": {**_base_contract(), "kpoints_grid": [1, 1, 1], "ismear": 0},
        "branches": [{
            "id": "md2", "stage": "aimd", "aimd_steps": 20, "aimd_temp": 300.0,
            "poscar_text": pos, "existing_outcar": str(cdir / "OUTCAR"),
        }],
    })
    w2 = eng2.run_loop("proj_md_cache", st2["run_id"], poll_interval=0, task_id="t_md_resume")
    assert w2["reason"] == "done"
    assert backend2.actual_sbatch_count == 1  # 未被 10 步缓存误命中，且只补跑剩余 10 步
    led2 = RunLedger("proj_md_cache", st2["run_id"], task_id="t_md_resume")
    st2_end = led2.load()
    br2 = st2_end["branches"]["md2"]
    assert br2["status"] == "verified"
    assert br2["aimd_resumes"] == 1
    assert br2["aimd_completed_steps"] == 20
    assert len(br2["aimd_xdatcar_segments"]) == 2
    # a1 的输入 INCAR 为剩余 NSW=10，且 POSCAR 保留了速度续算块
    assert "NSW = 10" in (led2.branch_dir("md2") / "a1" / "input" / "INCAR").read_text(encoding="utf-8")
    assert "0.0040 -0.0020 -0.0010" in (led2.branch_dir("md2") / "a1" / "input" / "POSCAR").read_text(encoding="utf-8")



