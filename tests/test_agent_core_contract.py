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
