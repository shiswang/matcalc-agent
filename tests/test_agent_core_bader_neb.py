"""阶段 2（want_bader 电荷转移 + stage='neb' CI-NEB 迁移势垒）离线回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core import Engine, compile_recipe, validate_spec_dict
from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.structures import _to_vasp5_poscar


def _nacl_poscar() -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.64), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def _neb_pair() -> tuple[str, str]:
    """Li 离子在简单立方晶胞中迁移的起点/终点结构对。"""
    lat = Lattice.cubic(6.0)
    s_i = Structure(lat, ["Li", "Na", "Cl"], [[0.15, 0.5, 0.5], [0.0, 0.0, 0.0], [0.5, 0.0, 0.0]])
    s_f = Structure(lat, ["Li", "Na", "Cl"], [[0.85, 0.5, 0.5], [0.0, 0.0, 0.0], [0.5, 0.0, 0.0]])
    return _to_vasp5_poscar(s_i), _to_vasp5_poscar(s_f)


def test_bader_auto_fanout_alongside_dos_and_grounding(tmp_path, monkeypatch, capsys):
    """relax 同时开 want_static + want_dos + want_bader：依次派生全部子分支，Bader 电荷守恒且不污染组能量。"""
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(
        energy_table={"nacl": -28.5, "nacl__static": -28.73, "nacl__dos": -28.735, "nacl__bader": -28.731},
        behaviors={"nacl__dos": [{"kind": "ok", "dos_gap_eV": 5.12, "efermi_eV": -0.72}]},
    ))
    spec = {
        "project": "proj_bader", "task_id": "t_bader", "node": "simnode", "auto_submit": True,
        "contract": {
            "name": "mp_gga_nacl", "scheme": "GGA", "align_mp": True,
            "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
            "u_map": {}, "u_source": "none", "kpoints_grid": [3, 3, 3], "ispin": 1,
        },
        "branches": [{
            "id": "nacl", "group": "bulk", "stage": "relax",
            "want_static": True, "want_dos": True, "want_bader": True,
            "poscar_text": _nacl_poscar(),
        }],
    }
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_bader", st["run_id"], poll_interval=0, task_id="t_bader")
    assert wake["reason"] == "done" and wake["complete"] is True
    # 组能量严格为 static 值（绝不被 __dos / __bader 污染）
    assert wake["summary_groups"]["bulk"]["value_eV"] == -28.73

    led = RunLedger("proj_bader", st["run_id"], task_id="t_bader")
    st_end = led.load()
    assert {"nacl", "nacl__static", "nacl__dos", "nacl__bader"} <= set(st_end["branches"])
    # 校验 Bader 输入 INCAR 与集群侧后处理脚本
    b_inc = (led.branch_dir("nacl__bader") / "a1" / "input" / "INCAR").read_text(encoding="utf-8")
    assert "LAECHG = .TRUE." in b_inc and "LCHARG = .TRUE." in b_inc and "NSW = 0" in b_inc
    b_job = (led.branch_dir("nacl__bader") / "a1" / "input" / "job.sbatch").read_text(encoding="utf-8")
    assert "chgsum.pl" in b_job and "bader" in b_job

    summary = eng.synthesize("proj_bader", st["run_id"], write=True, task_id="t_bader")
    br = summary["bader_results"]["nacl__bader"]
    assert br["has_acf"] is True and br["n_atoms"] == 8
    assert abs(br["total_dq_sum"]) < 1e-3
    assert br["species_stats"]["Na"]["mean_dq"] == 0.8
    assert br["species_stats"]["Cl"]["mean_dq"] == -0.8
    assert Path(br["bader_csv"]).is_file() and Path(br["bader_json"]).is_file()
    rep = (led.dir / "report.md").read_text(encoding="utf-8")
    assert "Bader 电荷转移结果" in rep

    # check-grounding 识别 Bader 净电荷数值
    rc = ac_cli.main([
        "check-grounding", "--project", "proj_bader", "--task", "t_bader", "--run", st["run_id"],
        "--text", "NaCl 静态能量 -28.73 eV，Na 平均净电荷 +0.80 e，Cl 平均净电荷 -0.80 e。",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["grounded"] is True


def test_neb_spec_validation_blocks_ppn_not_divisible_and_endpoint_mismatch():
    pos_i, pos_f = _neb_pair()
    # ppn=16 不能被 neb_images=5 整除 → 硬拦截
    v1 = validate_spec_dict({
        "project": "p_neb_err", "node": "simnode", "ppn": 16,
        "contract": {"name": "c", "scheme": "GGA", "align_mp": False, "encut": 450, "ismear": 0, "sigma": 0.05,
                     "potcar": {"Li": "Li_sv", "Na": "Na_pv", "Cl": "Cl"}, "kpoints_grid": [1, 1, 1], "ispin": 1},
        "branches": [{"id": "n1", "stage": "neb", "neb_images": 5, "poscar_text": pos_i, "neb_final_poscar": pos_f}],
    })
    assert any(e["code"] == "NEB_PPN_NOT_DIVISIBLE" for e in v1["errors"])

    # 起点/终点原子数不一致 → NEB_ENDPOINT_MISMATCH
    v2 = validate_spec_dict({
        "project": "p_neb_err2", "node": "simnode", "ppn": 15,
        "contract": {"name": "c", "scheme": "GGA", "align_mp": False, "encut": 450, "ismear": 0, "sigma": 0.05,
                     "potcar": {"Li": "Li_sv", "Na": "Na_pv", "Cl": "Cl"}, "kpoints_grid": [1, 1, 1], "ispin": 1},
        "branches": [{"id": "n1", "stage": "neb", "neb_images": 5, "poscar_text": pos_i, "neb_final_poscar": _nacl_poscar()}],
    })
    assert any(e["code"] == "NEB_ENDPOINT_MISMATCH" for e in v2["errors"])


def test_neb_recipe_full_loop_with_ionic_resume_and_barrier_extraction(tmp_path, monkeypatch, capsys):
    """neb_barrier 配方 + 首次受力未收敛自动 RESUME_NEB 续算 + 正/逆势垒与剖面图生成 + 数值接地。"""
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    pos_i, pos_f = _neb_pair()
    compiled = compile_recipe(
        "neb_barrier", project="proj_neb", node="simnode", ppn=12, auto_submit=True,
        poscar_text=pos_i, final_poscar_text=pos_f, images=3, method="linear", ci=True,
        contract_overrides={"potcar": {"Li": "Li_sv", "Na": "Na_pv", "Cl": "Cl"}},
    )
    assert compiled["ok"] is True
    spec = compiled["spec"]
    neb_bid = [b["id"] for b in spec["branches"] if b["stage"] == "neb"][0]

    eng = Engine(backend=SimulatedBackend(
        energy_table={"ep_init": -20.00, "ep_final": -19.80, neb_bid: -20.00},
        behaviors={neb_bid: [
            {"kind": "ionic_fail", "neb_barrier_eV": 0.65},
            {"kind": "ok", "neb_barrier_eV": 0.64},
        ]},
    ))
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_neb", st["run_id"], poll_interval=0, task_id=st["task_id"])
    assert wake["reason"] == "done" and wake["complete"] is True

    led = RunLedger("proj_neb", st["run_id"], task_id=st["task_id"])
    st_end = led.load()
    nb = st_end["branches"][neb_bid]
    assert nb["attempt"] == 2 and nb["ionic_resumes"] == 1
    # 验证 00..04 目录与 LCLIMB/IMAGES 齐全
    for idx in range(5):
        assert (led.branch_dir(neb_bid) / "a2" / "input" / f"{idx:02d}" / "POSCAR").is_file()
    inc2 = (led.branch_dir(neb_bid) / "a2" / "input" / "INCAR").read_text(encoding="utf-8")
    assert "IMAGES = 3" in inc2 and "LCLIMB = .TRUE." in inc2

    summary = eng.synthesize("proj_neb", st["run_id"], write=True, task_id=st["task_id"])
    nr = summary["neb_results"][neb_bid]
    assert nr["n_images"] == 3 and nr["resumes"] == 1
    assert nr["saddle_image"] == "02"
    assert abs(nr["forward_barrier_eV"] - 0.64) < 1e-4
    assert abs(nr["reverse_barrier_eV"] - 0.44) < 1e-4
    assert abs(nr["reaction_energy_eV"] - 0.20) < 1e-4
    assert Path(nr["profile_png"]).is_file() and Path(nr["profile_txt"]).is_file()
    assert "迁移势垒结果（CI-NEB）" in (led.dir / "report.md").read_text(encoding="utf-8")

    # check-grounding 校验势垒数值
    rc = ac_cli.main([
        "check-grounding", "--project", "proj_neb", "--task", st["task_id"], "--run", st["run_id"],
        "--text", "CI-NEB 正向迁移势垒 0.64 eV，逆向势垒 0.44 eV，反应能 0.20 eV。",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["grounded"] is True
