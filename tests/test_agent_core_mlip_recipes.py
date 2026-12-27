"""阶段 1（MLIP 预优化/Top-K 粗筛 + 科研配方编译器 + Selective dynamics 保真）离线回归测试。"""
from __future__ import annotations

import json
import sys

import numpy as np
from pymatgen.core import Lattice, Structure
from pymatgen.io.vasp import Poscar

from server.matcalc.agent_core import (
    Engine,
    compile_recipe,
    mlip_info,
    relax_structures,
    screen_candidates,
    validate_spec_dict,
)
from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.mlip import parse_poscar_selective_dynamics
from server.matcalc.structures import _to_vasp5_poscar


def _cu_slab_with_sd() -> str:
    """构造 2 层 Cu(001) 小板（底 2 原子 F F F 固定，顶 2 原子 T T T 略偏移）。"""
    lat = Lattice.from_parameters(3.61, 3.61, 14.0, 90, 90, 90)
    coords = [
        [0.0, 0.0, 0.10],
        [0.5, 0.5, 0.10],
        [0.5, 0.0, 0.25],   # 略偏高，待弛豫
        [0.0, 0.5, 0.25],
    ]
    flags = ["F F F", "F F F", "T T T", "T T T"]
    lines = ["Cu_slab_sd", "1.0"]
    for row in lat.matrix:
        lines.append(" ".join(f"{x:.10f}" for x in row))
    lines += ["Cu", "4", "Selective dynamics", "Direct"]
    for fc, fl in zip(coords, flags):
        lines.append(" ".join(f"{x:.10f}" for x in fc) + f"  {fl}")
    return "\n".join(lines) + "\n"


def _oxide_bulk() -> str:
    """含 2 个不等价 O 位点的层状氧化物原型（用于空位/替位配方测试）。"""
    lat = Lattice.tetragonal(4.0, 6.0)
    st = Structure(
        lat,
        ["Na", "Mn", "O", "O", "O"],
        [[0.0, 0.0, 0.0], [0.5, 0.5, 0.5], [0.5, 0.5, 0.18], [0.5, 0.0, 0.5], [0.0, 0.5, 0.5]],
    )
    return _to_vasp5_poscar(st)


def _nacl_bulk() -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.64), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def test_mlip_emt_subprocess_preserves_selective_dynamics_and_screens():
    """真实 ASE EMT 子进程预弛豫：固定层绝对不动、自由层收敛、能量下降且 Top-K 与去重生效。"""
    info = mlip_info("emt", python_exe=sys.executable)
    assert info["ok"] is True and info["engine"] == "emt"

    slab_a = _cu_slab_with_sd()
    slab_b = slab_a.replace("0.2500000000  T T T", "0.2700000000  T T T")  # 更高初始 z，弛豫到同一极小
    slab_c = slab_a.replace("0.2500000000  T T T", "0.3100000000  T T T")

    batch = relax_structures(
        [{"id": "s_a", "poscar_text": slab_a}],
        engine="emt", fmax=0.05, steps=80, python_exe=sys.executable,
    )
    assert batch["ok"] is True
    r0 = batch["results"][0]
    assert r0["ok"] is True and r0["source"] == "mlip_preopt_not_dft"
    assert r0["e1_eV"] <= r0["e0_eV"] + 1e-6
    sd_after = parse_poscar_selective_dynamics(r0["poscar_text"])
    assert sd_after == [["F", "F", "F"], ["F", "F", "F"], ["T", "T", "T"], ["T", "T", "T"]]

    # 校验固定层坐标保持不变（< 1e-6 Å）
    st0 = Poscar.from_str(slab_a).structure
    st1 = Poscar.from_str(r0["poscar_text"]).structure
    for i in (0, 1):
        assert float(np.linalg.norm(st1[i].coords - st0[i].coords)) < 1e-6

    # Top-K 与去重测试
    scr = screen_candidates(
        [
            {"id": "c1", "poscar_text": slab_a},
            {"id": "c2", "poscar_text": slab_b},
            {"id": "c3", "poscar_text": slab_c},
        ],
        engine="emt", fmax=0.05, steps=80, top_k=2, dedup_energy_tol_eV=0.02,
        python_exe=sys.executable,
    )
    assert scr["ok"] is True
    assert scr["total_candidates"] == 3
    assert 1 <= scr["selected_count"] <= 2
    assert scr["selected_count"] + scr["dropped_count"] == 3


def test_engine_branch_mlip_preopt_and_selective_dynamics_preservation(tmp_path, monkeypatch):
    """Engine 分支级 mlip_preopt：只更新初猜 POSCAR（保留 SD），绝不把 MLIP 能量混入 DFT 结算；异常时优雅降级。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    slab_sd = _cu_slab_with_sd()
    shifted_sd = slab_sd.replace("0.2500000000  T T T", "0.2420000000  T T T")

    def fake_runner(items, **kw):
        out = []
        for it in items:
            if it["id"] == "ok_br":
                out.append({
                    "id": "ok_br", "ok": True, "engine": "mattersim",
                    "e0_eV": -99.0, "e1_eV": -100.5, "dE_eV": -1.5,
                    "fmax0_eV_A": 0.8, "fmax1_eV_A": 0.015, "steps": 25,
                    "converged": True, "poscar_text": shifted_sd,
                })
            else:
                out.append({"id": it["id"], "ok": False, "engine": "mattersim", "error": "mock_fail", "poscar_text": it["poscar_text"]})
        return {"ok": True, "engine": "mattersim", "results": out}

    eng = Engine(
        backend=SimulatedBackend(energy_table={"ok_br": -15.1, "ok_br__static": -15.25, "fb_br": -15.0, "fb_br__static": -15.20}),
        mlip_runner=fake_runner,
    )
    spec = {
        "project": "proj_mlip_hook", "task_id": "t_hook", "node": "simnode", "auto_submit": True,
        "mlip_preopt": {"engine": "mattersim", "fmax": 0.03, "steps": 100},
        "contract": {
            "name": "cu_slab", "scheme": "GGA", "align_mp": False,
            "encut": 450, "ismear": 1, "sigma": 0.1, "ivdw": 11,
            "potcar": {"Cu": "Cu_pv"}, "u_map": {}, "u_source": "none",
            "kpoints_grid": [3, 3, 1], "ispin": 1,
        },
        "branches": [
            {"id": "ok_br", "group": "g1", "stage": "relax", "want_static": True, "poscar_text": slab_sd},
            {"id": "fb_br", "group": "g2", "stage": "relax", "want_static": True, "poscar_text": slab_sd},
        ],
    }
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_mlip_hook", st["run_id"], poll_interval=0, task_id="t_hook")
    assert wake["reason"] == "done"

    # DFT 结算严格为 -15.25（绝非 MLIP 的 -100.5）
    assert wake["summary_groups"]["g1"]["value_eV"] == -15.25
    assert wake["summary_groups"]["g2"]["value_eV"] == -15.20

    led = RunLedger("proj_mlip_hook", st["run_id"], task_id="t_hook")
    pos_used = (led.branch_dir("ok_br") / "a1" / "input" / "POSCAR").read_text(encoding="utf-8")
    assert "Selective dynamics" in pos_used
    assert "0.2420000000" in pos_used
    card = json.loads((led.branch_dir("ok_br") / "branch_result.json").read_text(encoding="utf-8"))
    assert card["mlip_preopt"]["source"] == "mlip_preopt_not_dft" and card["mlip_preopt"]["ok"] is True
    # 失败分支优雅降级回原 POSCAR，照常跑完 VASP
    card_fb = json.loads((led.branch_dir("fb_br") / "branch_result.json").read_text(encoding="utf-8"))
    assert card_fb["mlip_preopt"]["ok"] is False


def test_recipes_defect_and_adsorption_compile_screen_and_run(tmp_path, monkeypatch):
    """defect_formation 与 adsorption_sites 配方一键编译 + MLIP 粗筛 + SimulatedBackend 闭环结算。"""
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    # 1. 空位形成能配方（含对称去重不等价 O 位点 + 自动 O2 分子参考 + equations + 假 MLIP Top-1 筛选）
    def mock_defect_mlip(items, **kw):
        res = []
        for i, it in enumerate(items):
            res.append({
                "id": it["id"], "ok": True, "engine": "mattersim",
                "e0_eV": -50.0, "e1_eV": -51.0 + 0.3 * i, "dE_eV": -1.0,
                "fmax0_eV_A": 0.5, "fmax1_eV_A": 0.01, "steps": 12,
                "converged": True, "poscar_text": it["poscar_text"],
            })
        return {"ok": True, "engine": "mattersim", "results": res}

    c_def = compile_recipe(
        "defect_formation",
        project="proj_rec_def", node="simnode", auto_submit=True,
        poscar_text=_oxide_bulk(), species="O",
        mlip_engine="mattersim", mlip_top_k=1, mlip_runner=mock_defect_mlip,
    )
    assert c_def["ok"] is True
    sp_def = c_def["spec"]
    assert sp_def["contract"]["u_map"] == {"Mn": 3.9}
    assert sp_def["recipe_meta"]["total_inequivalent_sites"] == 2
    assert sp_def["recipe_meta"]["selected_sites"] == 1
    assert any(b.get("reference_mode") == "molecule" for b in sp_def["branches"])
    assert len(sp_def["equations"]) == 1

    eng = Engine(backend=SimulatedBackend(energy_table={
        "parent": -40.0, "parent__static": -40.5,
        "O2_ref": -9.8,
        "vac_O_s01": -33.0, "vac_O_s01__static": -33.4,
    }))
    st = eng.init_run(sp_def)
    wake = eng.run_loop("proj_rec_def", st["run_id"], poll_interval=0, task_id=st["task_id"])
    assert wake["reason"] == "done"
    summary = eng.synthesize("proj_rec_def", st["run_id"], write=False, task_id=st["task_id"])
    eq_val = summary["equations"]["Ef_vac_O_s01"]["value_eV"]
    assert abs(eq_val - (-33.4 - (-40.5) + 0.5 * (-9.8))) < 1e-6

    # 2. 吸附配方（保留 slab Selective dynamics + 自动生成 H2O 分子参考 + equations）
    c_ads = compile_recipe(
        "adsorption_sites",
        project="proj_rec_ads", node="simnode", auto_submit=True,
        slab_poscar_text=_cu_slab_with_sd(), adsorbate="H2O", max_sites=4,
        contract_overrides={"align_mp": False, "potcar": {"Cu": "Cu_pv", "O": "O", "H": "H"}},
    )
    assert c_ads["ok"] is True
    assert c_ads["spec"]["recipe_meta"]["slab_has_selective_dynamics"] is True
    assert len(c_ads["spec"]["equations"]) >= 2
    ads_br = [b for b in c_ads["spec"]["branches"] if b["id"].startswith("ads_")][0]
    assert "Selective dynamics" in ads_br["poscar_text"]
    assert validate_spec_dict(c_ads["spec"])["errors"] == []


def test_recipes_dos_aimd_convergence_and_cli(tmp_path, monkeypatch, capsys):
    """dos_band / aimd_arrhenius / convergence_test 配方与 CLI mlip-info/mlip-preopt/recipe。"""
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    nacl_p = tmp_path / "NaCl.vasp"
    nacl_p.write_text(_nacl_bulk(), encoding="utf-8")

    # dos_band
    c_dos = compile_recipe("dos_band", project="p_dos", poscar_path=str(nacl_p), dos_kpoints_grid=[4, 4, 4])
    assert c_dos["ok"] is True and c_dos["spec"]["branches"][0]["want_dos"] is True

    # aimd_arrhenius（含 H 体系自动选 POTIM=0.5 fs）
    h_st = _to_vasp5_poscar(Structure(Lattice.cubic(6.0), ["Li", "H"], [[0, 0, 0], [0.5, 0.5, 0.5]]))
    c_md = compile_recipe("aimd_arrhenius", project="p_md", poscar_text=h_st, temps=[600, 900], steps=500)
    assert c_md["ok"] is True and len(c_md["spec"]["branches"]) == 2
    assert c_md["spec"]["branches"][0]["aimd_potim"] == 0.5

    # convergence_test（每点独立 contract_hash）
    c_conv = compile_recipe("convergence_test", project="p_cv", poscar_path=str(nacl_p), encuts=[400, 520, 600])
    assert c_conv["ok"] is True and c_conv["count"] == 3
    hashes = {x["contract_hash"] for x in c_conv["specs"]}
    assert len(hashes) == 3

    # CLI mlip-info + recipe
    assert ac_cli.main(["mlip-info", "--engine", "emt", "--python", sys.executable]) == 0
    j_info = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert j_info["ok"] is True

    spec_out = tmp_path / "out_dos_spec.json"
    assert ac_cli.main([
        "recipe", "--kind", "dos_band", "--project", "p_cli", "--poscar", str(nacl_p),
        "--out", str(spec_out), "--dos-kgrid", "5,5,5",
    ]) == 0
    j_rec = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert j_rec["ok"] is True and spec_out.is_file()
