"""AgentCore 契约层测试：MP 赝势/U 准则、向量长度铁律、物理指纹边界。"""
import pytest

from server.matcalc.agent_core.contract import (
    MP_POTCAR_MAP,
    MP_U_VALUES,
    ProtocolContract,
)
from server.matcalc.agent_core.inputs import render_incar, render_kpoints
from server.matcalc.agent_core.types import error_codes, has_errors


def test_mp_u_table_matches_mp_methodology_exactly():
    assert MP_U_VALUES == {
        "Co": 3.32, "Cr": 3.70, "Fe": 5.30, "Mn": 3.90,
        "Mo": 4.38, "Ni": 6.20, "V": 3.25, "W": 6.20,
    }


def test_mp_potcar_table_uses_directory_variants_not_bare_symbols():
    assert MP_POTCAR_MAP["Na"] == "Na_pv"
    assert MP_POTCAR_MAP["Mn"] == "Mn_pv"
    assert MP_POTCAR_MAP["Fe"] == "Fe_pv"
    assert MP_POTCAR_MAP["Co"] == "Co"
    assert MP_POTCAR_MAP["Yb"] == "Yb_3"
    assert MP_POTCAR_MAP["Bi"] == "Bi"
    assert MP_POTCAR_MAP["O"] == "O"
    assert MP_POTCAR_MAP["Cl"] == "Cl"


def test_ldau_vectors_length_matches_species_and_f_channel_sets_lmaxmix():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="user_confirmed")
    v = c.u_vectors(["Na", "Mn", "O"])
    assert v["LDAUL"] == [-1, 2, -1]
    assert v["LDAUU"] == [0.0, 3.9, 0.0]
    assert v["LDAUJ"] == [0.0, 0.0, 0.0]
    assert v["LMAXMIX"] == 4

    f_c = ProtocolContract(u_map={"Ce": 4.5}, ldau_l={"Ce": 3}, u_source="user_confirmed")
    fv = f_c.u_vectors(["Ce", "O"])
    assert fv["LDAUL"] == [3, -1]
    assert fv["LMAXMIX"] == 6


def test_mp_align_enforces_exact_mp_u_and_potcar_variants():
    c = ProtocolContract(
        align_mp=True,
        u_map={"Mn": 4.0},  # advisory value 4.0, MP is 3.90
        u_source="mp_official",
        potcar={"Na": "Na_sv", "Mn": "Mn_pv", "O": "O"},
    )
    codes = error_codes(c.validate(species_order=["Na", "Mn", "O"], anions=["O"]))
    assert "MP_U_VALUE_MISMATCH" in codes
    assert "MP_POTCAR_VARIANT_MISMATCH" in codes

    ok = ProtocolContract(
        align_mp=True, u_map={"Mn": 3.9}, u_source="mp_official",
        potcar={"Na": "Na_pv", "Mn": "Mn_pv", "O": "O"},
    )
    assert not has_errors(ok.validate(species_order=["Na", "Mn", "O"], anions=["O"]))


def test_mp_u_not_allowed_for_non_oxide_fluoride_when_align_mp():
    c = ProtocolContract(
        align_mp=True, u_map={"Mn": 3.9}, u_source="mp_official",
        potcar={"Mn": "Mn_pv", "S": "S"},
    )
    codes = error_codes(c.validate(species_order=["Mn", "S"], anions=["S"]))
    assert "MP_U_ANION_MISMATCH" in codes


def test_extra_incar_cannot_bypass_physics_or_ldau_fields():
    c = ProtocolContract(extra_incar={"LDAUU": "0 3 0", "NSW": "50"})
    codes = error_codes(c.validate())
    assert "EXTRA_INCAR_FORBIDDEN_KEY" in codes


def test_physics_fingerprint_ignores_pure_solver_knobs_but_catches_physics_change():
    base = ProtocolContract(u_map={"Mn": 3.9}, u_source="user_confirmed", kpoints_grid=[5, 5, 1])
    retry = ProtocolContract(
        u_map={"Mn": 3.9}, u_source="user_confirmed", kpoints_grid=[5, 5, 1],
        extra_incar={"NELM": 240, "AMIX": 0.2, "BMIX": 0.0001},
    )
    assert base.physics_fingerprint() == retry.physics_fingerprint()

    for field, val in [
        ("encut", 600), ("ismear", 1), ("sigma", 0.1), ("ivdw", 12),
        ("kpoints_grid", [7, 7, 1]), ("u_map", {"Mn": 4.5}), ("potcar", {"Mn": "Mn"}),
    ]:
        d = base.to_dict()
        d[field] = val
        assert ProtocolContract.from_dict(d).physics_fingerprint() != base.physics_fingerprint(), field


def test_render_incar_expands_magmom_and_rejects_physics_override():
    c = ProtocolContract(
        u_map={"Mn": 3.9}, u_source="mp_official",
        magmom={"Mn": 5.0}, ivdw=11, kpoints_grid=[5, 5, 1],
    )
    txt = render_incar(c, ["Na", "Mn", "O"], "relax")
    assert "NSW = 200" in txt and "IBRION = 2" in txt
    assert "MAGMOM = 1*0.60 1*5.00 1*0.60" in txt or "1*0.6 1*5 1*0.6" in txt or "1*0.60 1*5.0" in txt
    assert "LDAUL = -1 2 -1" in txt
    assert "LDAUU = 0.00 3.90 0.00" in txt

    s_txt = render_incar(c, ["Na", "Mn", "O"], "static")
    assert "NSW = 0" in s_txt and "IBRION = -1" in s_txt and "ICHARG = 2" in s_txt

    with pytest.raises(ValueError):
        render_incar(c, ["Na", "Mn", "O"], "static", overrides={"ENCUT": 300})
    with pytest.raises(ValueError):
        render_incar(c, ["Na", "Mn", "O"], "relax", overrides={"LDAUU": "0 0 0"})


def test_render_kpoints_explicit_grid_and_density():
    assert "5 5 1" in render_kpoints(ProtocolContract(kpoints_grid=[5, 5, 1]), "unused", "relax")


def test_mp_standard_kpoints_r2scan_potcar_kspacing_and_bundle(tmp_path, monkeypatch):
    """对齐 Materials Project 官方标准：GGA/r2SCAN 赝势映射、分阶段 MP 倒空间体积密度 KPOINTS、r2SCAN KSPACING 与只读归档接地。"""
    from pymatgen.core import Lattice, Structure
    from server.matcalc.agent_core import (
        Engine,
        MP_R2SCAN_POTCAR_MAP,
        export_reproducibility_bundle,
    )
    from server.matcalc.agent_core.backends import SimulatedBackend
    from server.matcalc.agent_core.ledger import RunLedger
    from server.matcalc.agent_core.verify import audit_input_set
    from server.matcalc.structures import _to_vasp5_poscar

    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))

    # 1. r2SCAN 赝势差异映射（W: GGA->W_pv, r2SCAN->W_sv）
    assert MP_R2SCAN_POTCAR_MAP["W"] == "W_sv"
    assert ProtocolContract(scheme="GGA").potcar_for("W") == "W_pv"
    assert ProtocolContract(scheme="r2SCAN").potcar_for("W") == "W_sv"
    c_scan_w = ProtocolContract(scheme="r2SCAN", align_mp=True, encut=680, u_map={"W": 6.20}, u_source="mp_official")
    assert not [f for f in c_scan_w.validate(species_order=["W", "O"]) if f.severity == "error"]

    # 2. MP GGA 自动 KPOINTS：relax=64 / static=100 / dos=200 Å⁻³，六方自动 Gamma
    st_nacl = Structure.from_spacegroup("Fm-3m", Lattice.cubic(5.64), ["Na", "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]])
    pos_nacl = _to_vasp5_poscar(st_nacl)
    c_mp = ProtocolContract(align_mp=True, encut=520, u_map={}, u_source="none", ispin=1)
    assert c_mp.uses_mp_kpoints() is True
    assert "4 4 4" in render_kpoints(c_mp, pos_nacl, "relax")
    assert "5 5 5" in render_kpoints(c_mp, pos_nacl, "static")
    assert "6 6 6" in render_kpoints(c_mp, pos_nacl, "dos")

    st_hex = Structure.from_spacegroup("P6_3/mmc", Lattice.hexagonal(3.0, 11.0), ["Na", "O"], [[0, 0, 0], [1 / 3, 2 / 3, 0.25]])
    k_hex = render_kpoints(c_mp, _to_vasp5_poscar(st_hex), "relax")
    assert "Gamma" in k_hex and "8 8 2" in k_hex

    # 改 mp_reciprocal_density 改变物理指纹
    c_mp_dense = ProtocolContract(align_mp=True, encut=520, mp_reciprocal_density=120.0, u_map={}, u_source="none", ispin=1)
    assert c_mp_dense.physics_fingerprint() != c_mp.physics_fingerprint()

    # 3. MP r2SCAN 自动切 KSPACING=0.22 + METAGGA=R2SCAN + LASPH=.TRUE.，且不写 KPOINTS 文件；分子参考态则清 KSPACING 写 1x1x1 Gamma
    c_r2 = ProtocolContract(scheme="r2SCAN", align_mp=True, encut=680, ismear=0, sigma=0.05, ispin=1)
    assert c_r2.uses_kspacing("relax") is True and c_r2.effective_kspacing("relax") == 0.22
    assert render_kpoints(c_r2, pos_nacl, "relax") == ""
    inc_r2 = render_incar(c_r2, ["Na", "Cl"], "relax")
    assert "METAGGA = R2SCAN" in inc_r2 and "LASPH = .TRUE." in inc_r2
    assert "KSPACING = 0.22" in inc_r2 and "KGAMMA = .TRUE." in inc_r2

    # 完整端到端 Engine 运行 + 输入审计 + 冲突拦截 + export-bundle 双语接地
    o2_pos = _to_vasp5_poscar(Structure(Lattice.cubic(15.0), ["O", "O"], [[0.5, 0.5, 0.46], [0.5, 0.5, 0.54]]))
    eng = Engine(backend=SimulatedBackend(energy_table={"bulk": -28.6, "bulk__static": -28.75, "O2_ref": -9.85}))
    spec = {
        "project": "proj_mp_r2", "task_id": "t_r2", "node": "simnode", "auto_submit": True,
        "contract": {
            "name": "mp_r2scan_demo", "scheme": "r2SCAN", "align_mp": True,
            "encut": 680, "ismear": 0, "sigma": 0.05, "ivdw": 11,
            "u_map": {}, "u_source": "none", "ispin": 1,
        },
        "branches": [
            {"id": "bulk", "group": "g", "stage": "relax", "want_static": True, "poscar_text": pos_nacl},
            {"id": "O2_ref", "group": "g", "stage": "static", "want_static": False,
             "is_reference": True, "reference_mode": "molecule", "coeff": 0.5, "poscar_text": o2_pos},
        ],
    }
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_mp_r2", st["run_id"], poll_interval=0, task_id="t_r2")
    assert wake["reason"] == "done" and wake["complete"] is True

    led = RunLedger("proj_mp_r2", st["run_id"], task_id="t_r2")
    bulk_in = led.branch_dir("bulk") / "a1" / "input"
    assert not (bulk_in / "KPOINTS").exists()  # r2SCAN 用 KSPACING，不写 KPOINTS
    assert "KSPACING = 0.22" in (bulk_in / "INCAR").read_text(encoding="utf-8")
    o2_in = led.branch_dir("O2_ref") / "a1" / "input"
    assert (o2_in / "KPOINTS").is_file() and "1 1 1" in (o2_in / "KPOINTS").read_text(encoding="utf-8")
    assert "KSPACING" not in (o2_in / "INCAR").read_text(encoding="utf-8")

    # 人工混入 KPOINTS 与 KSPACING 共存时，audit_input_set 必须拦截
    (bulk_in / "KPOINTS").write_text("bad\n0\nGamma\n2 2 2\n0 0 0\n", encoding="utf-8")
    f_conflict = audit_input_set(bulk_in, c_r2, ["Na", "Cl"], "relax", require_local_potcar=False)
    assert any(f.code == "INPUT_KPOINTS_CONFLICTS_KSPACING" for f in f_conflict)
    (bulk_in / "KPOINTS").unlink()

    eb = export_reproducibility_bundle("proj_mp_r2", st["run_id"], task_id="t_r2")
    assert eb["ok"] is True and eb["grounding_check"]["ok"] is True
    assert "KSPACING = 0.22" in (led.dir / "repro_bundle" / "methods_zh.md").read_text(encoding="utf-8")
