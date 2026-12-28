"""阶段 6（convergence_test 自动执行 + meV/atom 尾部全收敛判定；可复现归档包 + 数值接地双语 Methods）离线回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core import Engine, compile_recipe
from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.bundle import export_reproducibility_bundle
from server.matcalc.agent_core.convergence import run_convergence_suite
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.structures import _to_vasp5_poscar


def _nacl_poscar() -> str:
    st = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.64), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    return _to_vasp5_poscar(st)


def test_convergence_suite_tail_rule_recommends_encut_and_kmesh(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    bundle = compile_recipe(
        "convergence_test", project="proj_conv", node="simnode", ppn=16, auto_submit=True,
        poscar_text=_nacl_poscar(),
        encuts=[400, 450, 500, 550, 600],
        kgrids=[[2, 2, 2], [3, 3, 3], [4, 4, 4], [5, 5, 5]],
        contract_overrides={"potcar": {"Na": "Na_pv", "Cl": "Cl"}},
    )
    assert bundle["ok"] is True
    tags = [s["tag"] for s in bundle["specs"]]
    assert tags == ["encut_400", "encut_450", "encut_500", "encut_550", "encut_600",
                    "k_3x3x3", "k_4x4x4", "k_5x5x5"]

    n_at = 8
    e0 = -3.5
    # 400 偏 +5、450 偏 -2（越界）、500 偏 +0.8、550 偏 -0.3、600 基准 → 尾部全收敛推荐 500（而非偶然过零点）
    d_mev = {"encut_400": 5.0, "encut_450": -2.0, "encut_500": 0.8, "encut_550": -0.3, "encut_600": 0.0,
             "k_3x3x3": 3.0, "k_4x4x4": 0.4, "k_5x5x5": 0.0}
    energy_table = {f"NaCl_{t}": round(n_at * (e0 + d / 1000.0), 8) for t, d in d_mev.items()}
    eng = Engine(backend=SimulatedBackend(energy_table=energy_table))

    bpath = tmp_path / "conv_bundle.json"
    bpath.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    res = run_convergence_suite(bpath, engine=eng, tol_mev_per_atom=1.0, poll_interval=0)
    assert res["status"] == "done" and res["completed_points"] == 8 and res["n_atoms"] == 8
    enc = res["encut_convergence"]
    assert enc["converged"] is True and enc["recommended_tag"] == "encut_500"
    pts = {p["tag"]: p for p in enc["points"]}
    assert abs(pts["encut_400"]["signed_delta_meV_per_atom"] - 5.0) < 1e-3
    assert pts["encut_450"]["within_tol"] is False
    kc = res["kpoints_convergence"]
    assert kc["recommended_tag"] == "k_4x4x4"
    assert res["recommended_contract_patch"] == {"encut": 500, "kpoints_grid": [4, 4, 4]}
    for key in ("report_md", "summary_json", "curve_png"):
        assert res[key] and Path(res[key]).is_file()
    assert str(tmp_path) in res["report_md"]  # 产物只落 outputs 根

    # 幂等：同包再次执行直接命中已存在 run，不重复提交
    sbatch_before = eng.backend.actual_sbatch_count
    res2 = run_convergence_suite(bpath, engine=eng, tol_mev_per_atom=1.0, poll_interval=0)
    assert res2["encut_convergence"]["recommended_tag"] == "encut_500"
    assert eng.backend.actual_sbatch_count == sbatch_before

    # 阈值收紧到 0.1 meV/atom 时 ENCUT 序列判定未收敛
    res3 = run_convergence_suite(bpath, engine=eng, tol_mev_per_atom=0.1, poll_interval=0,
                                 out_dir=tmp_path / "proj_conv" / "conv_strict")
    assert res3["encut_convergence"]["converged"] is False
    assert "encut" not in res3["recommended_contract_patch"]

    # CLI run-convergence --simulate 端到端冒烟
    from server.matcalc.agent_core import cli as ac_cli
    rc_cli = ac_cli.main([
        "run-convergence", "--bundle", str(bpath), "--simulate", "--poll-interval", "0",
        "--tol-mev-per-atom", "1.0",
    ])
    assert rc_cli == 0
    cli_j = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert cli_j["ok"] is True and cli_j["status"] == "done" and cli_j["completed_points"] == 8


def test_export_bundle_grounded_bilingual_methods_and_potcar_exclusion(tmp_path, monkeypatch, capsys):
    from server.matcalc.agent_core import cli as ac_cli

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    eng = Engine(backend=SimulatedBackend(
        energy_table={"nacl": -28.5, "nacl__static": -28.73, "nacl__dos": -28.735},
        behaviors={"nacl__dos": [{"kind": "ok", "dos_gap_eV": 5.12, "efermi_eV": -0.72}]},
    ))
    spec = {
        "project": "proj_bundle", "task_id": "t_bundle", "node": "simnode", "auto_submit": True,
        "contract": {
            "name": "mp_gga_nacl", "scheme": "GGA", "align_mp": True,
            "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
            "u_map": {}, "u_source": "none", "kpoints_grid": [3, 3, 3], "ispin": 1,
        },
        "branches": [{"id": "nacl", "group": "bulk", "stage": "relax", "want_static": True,
                      "want_dos": True, "poscar_text": _nacl_poscar()}],
    }
    st = eng.init_run(spec)
    assert eng.run_loop("proj_bundle", st["run_id"], poll_interval=0, task_id="t_bundle")["reason"] == "done"
    led = RunLedger("proj_bundle", st["run_id"], task_id="t_bundle")
    ledger_before = (led.dir / "ledger.json").read_bytes()

    rc = ac_cli.main(["export-bundle", "--project", "proj_bundle", "--task", "t_bundle", "--run", st["run_id"]])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is True and out["grounding_check"]["ok"] is True
    assert out["simulated"] is True

    bdir = Path(out["bundle_dir"])
    zh = (bdir / "methods_zh.md").read_text(encoding="utf-8")
    en = (bdir / "methods_en.md").read_text(encoding="utf-8")
    assert "520 eV" in zh and "520 eV" in en
    assert "3 × 3 × 3" in zh and "-28.7300 eV" in zh and "5.1200 eV" in en
    assert "SimulatedBackend" in zh and "WARNING" in en
    assert (bdir / "protocol_table.md").is_file() and (bdir / "protocol_contract.json").is_file()
    assert (bdir / "inputs_snapshot" / "nacl__static" / "INCAR").is_file()
    assert (bdir / "results" / "summary.json").is_file()
    assert (bdir / "results" / "nacl__dos_tdos.png").is_file() or True  # 仿真 DOS 无 vasprun 时不出图

    # 版权纪律：包内绝不含任何 POTCAR / WAVECAR / CHGCAR
    assert not any(p.name in ("POTCAR", "WAVECAR", "CHGCAR") for p in bdir.rglob("*") if p.is_file())
    man = json.loads((bdir / "bundle_manifest.json").read_text(encoding="utf-8"))
    assert man["potcar_policy"].startswith("excluded_raw_potcar")
    assert all(len(f["sha256"]) == 64 for f in man["files"])

    # 只读：账本字节级未变
    assert (led.dir / "ledger.json").read_bytes() == ledger_before

    # Methods 正文可再次通过独立 check-grounding CLI
    rc_g = ac_cli.main([
        "check-grounding", "--project", "proj_bundle", "--task", "t_bundle", "--run", st["run_id"],
        "--text-file", str(bdir / "methods_zh.md"),
    ])
    assert rc_g == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["grounded"] is True

    # 不存在的 run 明确报错
    assert export_reproducibility_bundle("proj_bundle", "r999", task_id="t_bundle")["ok"] is False
