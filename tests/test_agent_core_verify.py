"""AgentCore 核验器测试：OUTCAR 反解协议、TITEL 序、Slurm 预检、数值接地。"""
from pathlib import Path

from server.matcalc.agent_core.contract import ProtocolContract
from server.matcalc.agent_core.inputs import render_incar, render_job_script, render_kpoints
from server.matcalc.agent_core.types import error_codes, warning_codes
from server.matcalc.agent_core.verify import (
    audit_input_set,
    audit_job_script,
    audit_outcar,
    check_numeric_grounding,
    parse_outcar,
)


SPECIES = ["Na", "Mn", "O"]


def _poscar_text() -> str:
    return "\n".join([
        "NaMnO2 test",
        "1.0",
        "5.0 0.0 0.0",
        "0.0 5.0 0.0",
        "0.0 0.0 5.0",
        "Na Mn O",
        "1 1 1",
        "Direct",
        "0.0 0.0 0.0",
        "0.5 0.5 0.5",
        "0.25 0.25 0.25",
        "",
    ])


def _outcar_text(uu=(0.0, 3.9, 0.0), ismear=-5, encut=520, nsw=200, ionic_conv=True, elec_conv=True, normal_end=True, titels=None, cores=16, species=("Na_pv", "Mn_pv", "O")) -> str:
    chosen = list(titels) if titels is not None else list(species)
    tlines = "\n".join(f"   TITEL  = PAW_PBE {t} 06Sep2000" for t in chosen if t)
    blocks = []
    for s in range(3):
        rows = "\n".join(
            f"  {i*1.0:.6f} 0.0 0.0   0.001 0.002 0.003" for i in range(3)
        )
        blocks.append(
            " POSITION                                       TOTAL-FORCE (eV/Angst)\n"
            " -----------------------------------------------------------------------------------\n"
            f"{rows}\n"
            " -----------------------------------------------------------------------------------\n"
            "    total drift:                                0.000       0.000       0.000\n"
            f"  free  energy   TOTEN  =      {-(100 + s * 0.5):.8f} eV\n"
            f"  energy  without entropy=     -{100 + s * 0.5:.3f}  energy(sigma->0) =     -{100 + s * 0.5:.8f}\n"
        )
    parts = [
        " vasp.6.6.0",
        tlines,
        f" running on {cores} total cores",
        f"   ISMEAR =  {ismear} ;   SIGMA  =   0.05",
        f"   ENCUT  = {encut}.0 eV",
        "   IVDW   =  11",
        " k-points           NKPTS =       13 k-points in BZ",
        f"   NSW    = {nsw}",
        "   LMAXMIX =     4",
        f"   LDAUU =  {uu[0]:.3f}  {uu[1]:.1f}  {uu[2]:.3f}",
        *blocks,
    ]
    if elec_conv:
        parts.append(" aborting loop because EDIFF is reached")
    if ionic_conv:
        parts.append(" reached required accuracy - stopping structural energy minimisation")
    if normal_end:
        parts.append(" General timing and accounting informations for this job:")
    return "\n".join(parts) + "\n"


def test_parse_outcar_extracts_structured_fields():
    d = parse_outcar(_outcar_text(), species_order=SPECIES)
    assert d["normal_end"] and d["ionic_converged"] and d["electronic_converged"]
    assert d["ionic_steps"] == 3
    assert d["nkpts"] == 13 and d["ismear"] == -5 and d["encut"] == 520 and d["ivdw"] == 11
    assert abs(d["toten_ev"] - (-101.0)) < 1e-6
    assert abs(d["sigma0_ev"] - (-101.0)) < 1e-6
    assert d["potcar_variants"] == ["Na_pv", "Mn_pv", "O"]
    assert d["u_observed"] == {"Na": 0.0, "Mn": 3.9, "O": 0.0}
    assert d["max_force_ev_a"] > 0


def test_outcar_u_tolerance_allows_one_decimal_but_catches_permutation():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    ok = audit_outcar(_outcar_text(uu=(0.0, 3.9, 0.0)), c, SPECIES, "relax")
    assert not error_codes(ok), [f.__dict__ for f in ok]

    # 把 Mn 的 U 错放到 Na 上（024 v1 同类事故）
    perm = audit_outcar(_outcar_text(uu=(3.9, 0.0, 0.0)), c, SPECIES, "relax")
    assert "OUTCAR_U_MISMATCH" in error_codes(perm)

    # VASP 把 3.25 印成 3.2（容差 0.06 内应放行）
    c325 = ProtocolContract(u_map={"Mn": 3.25}, u_source="mp_official")
    rounded = audit_outcar(_outcar_text(uu=(0.0, 3.2, 0.0)), c325, SPECIES, "relax")
    assert not error_codes(rounded), [f.__dict__ for f in rounded]


def test_outcar_stage_and_single_core_and_potcar_order_detected():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    # static 期望 NSW=0，OUTCAR 却是 NSW=200（跑了弛豫）
    st = audit_outcar(_outcar_text(nsw=200), c, SPECIES, "static")
    assert "OUTCAR_STAGE_MISMATCH" in error_codes(st)

    # INCAR 写 16 核，OUTCAR/vasp.out 只有单核
    sc = audit_outcar(_outcar_text(), c, SPECIES, "relax", expected_cores=16, vasp_out_text="running 1 mpi-ranks")
    assert "SINGLE_CORE_MPI" in error_codes(sc)

    # POTCAR 段序与 POSCAR 不符
    po = audit_outcar(_outcar_text(species=("Mn_pv", "Na_pv", "O")), c, SPECIES, "relax")
    assert "OUTCAR_POTCAR_ORDER_MISMATCH" in error_codes(po)


def test_unconverged_scf_flagged_separately_from_protocol_error():
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="mp_official")
    f = audit_outcar(_outcar_text(elec_conv=False, normal_end=True), c, SPECIES, "static")
    codes = error_codes(f)
    assert "OUTCAR_SCF_NOT_CONVERGED" in codes
    assert "OUTCAR_U_MISMATCH" not in codes


def test_audit_input_set_checks_ldau_length_potcar_and_placeholder(tmp_path: Path):
    c = ProtocolContract(u_map={"Mn": 3.9}, u_source="user_confirmed")
    d = tmp_path / "in"
    d.mkdir()
    (d / "INCAR").write_text(render_incar(c, SPECIES, "relax").replace("-1 2 -1", "-1 2"), encoding="utf-8")
    (d / "KPOINTS").write_text(render_kpoints(c, _poscar_text(), "relax"), encoding="utf-8")
    (d / "POSCAR").write_text(_poscar_text(), encoding="utf-8")
    codes = error_codes(audit_input_set(d, c, SPECIES, "relax", require_local_potcar=False))
    assert "LDAU_VECTOR_LENGTH_MISMATCH" in codes

    (d / "INCAR").write_text(render_incar(c, SPECIES, "relax"), encoding="utf-8")
    (d / "POSCAR").write_text("占位 POSCAR\n" + "\n".join(_poscar_text().splitlines()[1:]), encoding="utf-8")
    codes2 = error_codes(audit_input_set(d, c, SPECIES, "relax", require_local_potcar=False))
    assert "PLACEHOLDER_POSCAR" in codes2


def test_slurm_preflight_requires_mem_and_ld_library_and_mpi():
    bad = "#!/bin/bash\n#SBATCH -n 32\nmpirun -np $SLURM_NTASKS vasp_std > vasp.out 2>&1\n"
    codes = error_codes(audit_job_script(bad, "slurm", require_ld_library=True))
    assert "SLURM_MEM_MISSING" in codes
    assert "SLURM_LD_LIBRARY_MISSING" in codes or "SLURM_LD_LIBRARY_MISSING" in warning_codes(
        audit_job_script(bad, "slurm", require_ld_library=True)
    )

    c = ProtocolContract()
    script = render_job_script(
        {"scheduler": "slurm", "queue": "q1", "max_ppn": 48, "vasp_exe": "/opt/vasp_std", "vasp_setup": "module load m"},
        job_name="testjob", ppn=16, mem_gb=16,
        potcar_remote_lines=["cat $LIB/Na_pv/POTCAR > POTCAR"],
        require_ld_library=True,
    )
    assert "--mem=16G" in script
    assert "mpirun -np" in script
    assert not error_codes(audit_job_script(script, "slurm", require_ld_library=True))


def test_torque_script_uses_machinefile():
    script = render_job_script(
        {"scheduler": "torque", "queue": "q1", "max_ppn": 64, "vasp_exe": "vasp_std", "vasp_setup": "source oneapi"},
        job_name="tj", ppn=32, mem_gb=None,
        potcar_remote_lines=[], require_ld_library=False,
    )
    assert "#PBS" in script and "-machinefile $PBS_NODEFILE" in script and "mpirun -np" in script
    assert not error_codes(audit_job_script(script, "torque"))


def test_numeric_grounding_rejects_invented_energy():
    verified = [-411.34760592, -410.77517624, 1.282, 3.9]
    good = "母体能量为 -411.348 eV，O 空位形成能为 1.28 eV，U 取 3.90 eV。"
    assert check_numeric_grounding(good, verified) == []

    bad = "O 空位形成能为 2.45 eV，带隙约 1.73 eV。"
    ungrounded = check_numeric_grounding(bad, verified)
    assert 2.45 in ungrounded and 1.73 in ungrounded


def test_last_electronic_iteration_governs_scf_and_moments_parsed():
    # 早期离子步收敛过，但最后一段 Iteration 未达 EDIFF：不能判 electronic_converged=True
    txt = (
        " Iteration    1(  1)  trialset 1\n"
        " aborting loop because EDIFF is reached\n"
        " Iteration    2(  1)  trialset 1\n"
        " DAV:   60    -100.12345678\n"
        " magnetization (x)\n"
        " # of ion       s       p       d       tot\n"
        " ------------------------------------------\n"
        "    1        0.000   0.000   0.000   0.000\n"
        "    2        0.000   0.000   4.200   4.200\n"
        "    3        0.000   0.000   0.000   0.000\n"
        " ---------------------------------------------------------\n"
    )
    d = parse_outcar(txt, species_order=["Na", "Mn", "O"])
    assert d["electronic_converged"] is False
    assert d["moments"] == [0.0, 4.2, 0.0]
    assert abs(d["tot_mag"] - 4.2) < 1e-9
