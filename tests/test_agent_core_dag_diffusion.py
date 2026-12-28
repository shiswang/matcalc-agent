"""阶段 4（分支依赖 DAG depends_on/poscar_from/neb_final_from + 多段 AIMD 扩散/电导率/Arrhenius 闭环）离线回归测试。"""
from __future__ import annotations

import json
import math
from pathlib import Path

from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core import (
    Engine,
    analyze_aimd_diffusion,
    compile_recipe,
    validate_spec_dict,
    write_dashboard_html,
)
from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.diffusion import KB_EV_PER_K, parse_single_xdatcar
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.structures import _to_vasp5_poscar


def _licl_poscar() -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.14), ["Li", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def _neb_endpoints() -> tuple[str, str]:
    lat = Lattice.cubic(6.0)
    s_i = Structure(lat, ["Li", "Cl"], [[0.12, 0.5, 0.5], [0.5, 0.0, 0.0]])
    s_f = Structure(lat, ["Li", "Cl"], [[0.88, 0.5, 0.5], [0.5, 0.0, 0.0]])
    return _to_vasp5_poscar(s_i), _to_vasp5_poscar(s_f)


def test_dag_validation_cycle_unknown_and_missing_diffusion_species():
    pos = _licl_poscar()
    base_contract = {
        "name": "c_dag", "scheme": "GGA", "align_mp": False,
        "encut": 450, "ismear": 0, "sigma": 0.05,
        "potcar": {"Li": "Li_sv", "Cl": "Cl"}, "kpoints_grid": [1, 1, 1], "ispin": 1,
    }

    # 1. 循环依赖检测 a -> b -> a
    v_cyc = validate_spec_dict({
        "project": "p_dag", "node": "simnode", "contract": base_contract,
        "branches": [
            {"id": "a", "stage": "relax", "poscar_from": "b"},
            {"id": "b", "stage": "relax", "poscar_from": "a"},
        ],
    })
    assert any(e["code"] == "DAG_CYCLE_DETECTED" for e in v_cyc["errors"])

    # 2. 引用不存在的上游分支
    v_unk = validate_spec_dict({
        "project": "p_dag", "node": "simnode", "contract": base_contract,
        "branches": [
            {"id": "a", "stage": "static", "poscar_text": pos, "depends_on": ["ghost_branch"]},
        ],
    })
    assert any(e["code"] == "DAG_UNKNOWN_DEPENDENCY" for e in v_unk["errors"])

    # 3. AIMD 扩散目标物种不在结构中
    v_sp = validate_spec_dict({
        "project": "p_dag", "node": "simnode", "contract": base_contract,
        "branches": [
            {"id": "md1", "stage": "aimd", "aimd_steps": 20, "aimd_diffusion_species": "Na", "poscar_text": pos},
        ],
    })
    assert any(e["code"] == "AIMD_DIFFUSION_SPECIES_MISSING" for e in v_sp["errors"])


def test_dag_poscar_from_neb_final_from_and_failed_dep_propagation(tmp_path, monkeypatch):
    """端点弛豫 -> 统一静态 -> 下游 CI-NEB 自动继承弛豫后 CONTCAR 与端点静态能量；以及上游失败自动级联终止。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos_i, pos_f = _neb_endpoints()
    spec = {
        "project": "proj_dag_neb", "task_id": "t_dag_neb", "node": "simnode",
        "ppn": 12, "auto_submit": True,
        "contract": {
            "name": "c_neb_dag", "scheme": "GGA", "align_mp": False,
            "encut": 450, "ismear": 0, "sigma": 0.05,
            "potcar": {"Li": "Li_sv", "Cl": "Cl"}, "kpoints_grid": [1, 1, 1], "ispin": 1,
        },
        "branches": [
            {"id": "relax_init", "group": "ep", "stage": "relax", "want_static": True, "poscar_text": pos_i},
            {"id": "relax_final", "group": "ep", "stage": "relax", "want_static": True, "poscar_text": pos_f},
            {
                "id": "neb_hop", "group": "neb", "stage": "neb", "neb_images": 3,
                "poscar_from": "relax_init", "neb_final_from": "relax_final",
                "neb_init_branch": "relax_init", "neb_final_branch": "relax_final",
            },
        ],
    }
    backend = SimulatedBackend(
        energy_table={
            "relax_init": -14.90, "relax_init__static": -15.00,
            "relax_final": -14.70, "relax_final__static": -14.80,
            "neb_hop": -15.00,
        },
        behaviors={"neb_hop": [{"kind": "ok", "neb_barrier_eV": 0.42}]},
    )
    eng = Engine(backend=backend)
    st = eng.init_run(spec)

    # plan 只读预览：neb_hop 在上游完成前必须处于 WAIT_DEPENDENCY
    pl = eng.plan("proj_dag_neb", st["run_id"], task_id="t_dag_neb")
    act_map = {row["branch_id"]: row["action"] for row in pl["branch_actions"]}
    assert act_map["relax_init"] == "GENERATE_INPUT"
    assert act_map["neb_hop"] == "WAIT_DEPENDENCY"

    wake = eng.run_loop("proj_dag_neb", st["run_id"], poll_interval=0, task_id="t_dag_neb")
    assert wake["reason"] == "done" and wake["complete"] is True

    led = RunLedger("proj_dag_neb", st["run_id"], task_id="t_dag_neb")
    st_end = led.load()
    # 验证 neb_hop 的 00/POSCAR 与 04/POSCAR 确实继承自上游弛豫后的 CONTCAR（而非未弛豫初始 POSCAR）
    cc_init = Path(st_end["branches"]["relax_init"]["last_contcar_path"]).read_text(encoding="utf-8")
    p00 = (led.branch_dir("neb_hop") / "a1" / "input" / "00" / "POSCAR").read_text(encoding="utf-8")
    assert p00.strip() == cc_init.strip() and p00.strip() != pos_i.strip()

    summ = eng.synthesize("proj_dag_neb", st["run_id"], write=True, task_id="t_dag_neb")
    nr = summ["neb_results"]["neb_hop"]
    assert nr["init_energy_eV"] == -15.00 and nr["final_energy_eV"] == -14.80
    assert abs(nr["forward_barrier_eV"] - 0.42) < 1e-4
    assert abs(nr["reverse_barrier_eV"] - 0.22) < 1e-4

    # 测试上游失败自动级联终止下游 (ABORT_FAILED_DEP)
    backend2 = SimulatedBackend()
    eng2 = Engine(backend=backend2)
    spec_fail = {
        "project": "proj_dag_neb", "task_id": "t_dag_fail", "node": "simnode",
        "ppn": 12, "auto_submit": False,
        "contract": spec["contract"],
        "branches": [
            {"id": "up", "stage": "relax", "want_static": False, "poscar_text": pos_i},
            {"id": "down", "stage": "static", "poscar_from": "up"},
        ],
    }
    st2 = eng2.init_run(spec_fail)
    w1 = eng2.run_loop("proj_dag_neb", st2["run_id"], poll_interval=0, task_id="t_dag_fail")
    assert w1["reason"] == "human_gate"
    gid = w1["gates"][0]["gate_id"]
    eng2.approve("proj_dag_neb", st2["run_id"], gid, "abort", task_id="t_dag_fail")
    w2 = eng2.run_loop("proj_dag_neb", st2["run_id"], poll_interval=0, task_id="t_dag_fail")
    assert w2["reason"] == "done_with_failures"
    st2_end = RunLedger("proj_dag_neb", st2["run_id"], task_id="t_dag_fail").load()
    assert st2_end["branches"]["down"]["status"] == "failed_terminal"
    assert "up" in st2_end["branches"]["down"]["terminal_reason"]
    assert backend2.actual_sbatch_count == 0


def test_aimd_melt_quench_velocity_inheritance_and_multisegment_arrhenius_grounding(tmp_path, monkeypatch, capsys):
    """熔融->淬火->平衡->3温度并行 NVT（含跨边界多段续算）-> MSD/电导率/Arrhenius 拟合精确还原理论 Ea + 接地与看板。"""
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos = _licl_poscar()
    compiled = compile_recipe(
        "aimd_arrhenius",
        project="proj_arr",
        node="simnode",
        ppn=16,
        auto_submit=True,
        poscar_text=pos,
        temps=[600, 800, 1000],
        steps=40,
        potim=2.0,
        melt_temp_K=1500.0,
        melt_steps=10,
        quench_steps=10,
        equil_steps=10,
        contract_overrides={"potcar": {"Li": "Li_sv", "Cl": "Cl"}},
    )
    assert compiled["ok"] is True
    spec = compiled["spec"]
    assert [b["id"] for b in spec["branches"]] == [
        "aimd_melt", "aimd_quench", "aimd_equil", "aimd_600K", "aimd_800K", "aimd_1000K",
    ]

    # 按理论 Arrhenius 定律构造 3 个温区的扩散系数：Ea = 0.3200 eV, D0 = 8.0 Å²/ps
    ea_true = 0.3200
    d0_true = 8.0
    d_by_t = {t: d0_true * math.exp(-ea_true / (KB_EV_PER_K * t)) for t in (600.0, 800.0, 1000.0)}

    backend = SimulatedBackend(behaviors={
        "aimd_melt": [{"kind": "ok", "md_temp_K": 1500.0, "with_velocities": True}],
        "aimd_quench": [{"kind": "ok", "md_temp_K": 1050.0, "with_velocities": True}],
        "aimd_equil": [{"kind": "ok", "md_temp_K": 600.0, "with_velocities": True}],
        "aimd_600K": [{"kind": "ok", "md_temp_K": 600.0, "diff_D_A2_ps": d_by_t[600.0], "diff_species": "Li"}],
        # 800K 故意拆为两段（20步中断 -> 自动 RESUME_AIMD 续算 20步），验证多段 XDATCAR 无缝拼接与周期解卷绕
        "aimd_800K": [
            {"kind": "aimd_partial", "md_steps_done": 20, "md_temp_K": 800.0, "diff_D_A2_ps": d_by_t[800.0], "diff_species": "Li"},
            {"kind": "ok", "md_steps_done": 20, "md_temp_K": 800.0, "diff_D_A2_ps": d_by_t[800.0], "diff_species": "Li"},
        ],
        "aimd_1000K": [{"kind": "ok", "md_temp_K": 1000.0, "diff_D_A2_ps": d_by_t[1000.0], "diff_species": "Li"}],
    })
    eng = Engine(backend=backend)
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_arr", st["run_id"], poll_interval=0, task_id=st["task_id"])
    assert wake["reason"] == "done" and wake["complete"] is True

    led = RunLedger("proj_arr", st["run_id"], task_id=st["task_id"])
    # 验证淬火分支 INCAR 同时含 TEBEG=1500 与 TEEND=600，且 POSCAR 保留了上游熔融末态速度块！
    q_in = led.branch_dir("aimd_quench") / "a1" / "input"
    q_incar = (q_in / "INCAR").read_text(encoding="utf-8")
    assert "TEBEG = 1500" in q_incar and "TEEND = 600" in q_incar
    q_pos_lines = (q_in / "POSCAR").read_text(encoding="utf-8").splitlines()
    canon_lines = pos.splitlines()
    assert len(q_pos_lines) > len(canon_lines) + 4  # 8 原子速度块无损继承

    summ = eng.synthesize("proj_arr", st["run_id"], write=True, task_id=st["task_id"])
    ar800 = summ["aimd_results"]["aimd_800K"]
    assert ar800["resumes"] == 1 and len(ar800["xdatcar_segments"]) == 2
    diff800 = ar800["diffusion"]
    assert diff800["segment_count"] == 2 and diff800["segment_frames"] == [20, 20]
    assert abs(diff800["D_A2_per_ps"] - d_by_t[800.0]) / d_by_t[800.0] < 1e-3
    assert diff800["fit_R2"] > 0.999
    assert diff800["sigma_mS_per_cm"] > 0
    assert Path(diff800["msd_png"]).is_file() and Path(diff800["msd_csv"]).is_file()

    # 验证 Arrhenius 拟合仅纳入 3 条恒温生产分支，精确还原 Ea = 0.3200 eV
    arr_li = summ["arrhenius_results"]["Li"]
    assert arr_li["ok"] is True and arr_li["distinct_temps_count"] == 3 and arr_li["high_confidence"] is True
    assert abs(arr_li["Ea_eV"] - ea_true) < 1e-3
    assert arr_li["fit_R2"] > 0.999
    assert Path(arr_li["arrhenius_png"]).is_file()

    # 验证看板内联 MSD 与 Arrhenius 图
    db = write_dashboard_html(project="proj_arr", embed_images=True)
    html_txt = Path(db["html_path"]).read_text(encoding="utf-8")
    assert "Arrhenius · Li" in html_txt and "MSD · aimd_800K" in html_txt

    # 验证 check-grounding 与独立 CLI analyze-diffusion
    rc_g = ac_cli.main([
        "check-grounding", "--project", "proj_arr", "--task", st["task_id"], "--run", st["run_id"],
        "--text", f"Li 离子多温 AIMD 拟合激活能 Ea = {arr_li['Ea_eV']:.4f} eV，线性度 R² = {arr_li['fit_R2']:.4f}。",
    ])
    assert rc_g == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["grounded"] is True

    rc_ad = ac_cli.main([
        "analyze-diffusion",
        "--xdatcar", ar800["xdatcar_segments"][0],
        "--xdatcar", ar800["xdatcar_segments"][1],
        "--species", "Li", "--temp", "800", "--potim", "2.0",
    ])
    assert rc_ad == 0
    ad_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ad_out["ok"] is True and ad_out["segment_count"] == 2
    assert abs(ad_out["D_A2_per_ps"] - d_by_t[800.0]) / d_by_t[800.0] < 1e-3


def test_parse_npt_repeated_header_xdatcar(tmp_path):
    """兼容 NPT (ISIF=3) 每帧重复 7 行晶格头的 XDATCAR 解析与扩散计算。"""
    hdr_tpl = (
        "LiCl NPT\n1.0\n"
        "  {a:.6f}  0.000000  0.000000\n"
        "  0.000000  {a:.6f}  0.000000\n"
        "  0.000000  0.000000  {a:.6f}\n"
        "Li Cl\n1 1\n"
    )
    chunks = []
    for k in range(25):
        a_lat = 5.10 + 0.001 * k
        # 令 Li 沿 x 轴做 MSD(t) = 6*D*t 位移，跨越分数坐标 1.0 周期边界
        disp = math.sqrt(6.0 * 0.25 * (k * 0.002))
        fx = (0.90 + disp / 5.112) % 1.0
        chunks.append(
            hdr_tpl.format(a=a_lat)
            + f"Direct configuration= {k + 1}\n  {fx:.8f}  0.10000000  0.10000000\n  0.50000000  0.50000000  0.50000000\n"
        )
    xp = tmp_path / "XDATCAR_npt"
    xp.write_text("".join(chunks), encoding="utf-8")
    labs, fr, mean_lat = parse_single_xdatcar(xp)
    assert labs == ["Li", "Cl"] and fr.shape == (25, 2, 3)
    assert abs(float(mean_lat[0, 0]) - 5.112) < 1e-3
    res = analyze_aimd_diffusion([xp], species="Li", timestep_fs=2.0, temp_K=900.0)
    assert abs(res["D_A2_per_ps"] - 0.25) < 0.005 and res["fit_R2"] > 0.999
