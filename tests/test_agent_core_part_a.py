"""AgentCore Part A1/A2 TDD 回归测试：分子参考态、多组共享方程、base64 SSH 通道、use_vasp6 与 doctor 体检。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pymatgen.core import Lattice, Structure

from server.matcalc.agent_core.backends import SimulatedBackend
from server.matcalc.agent_core.contract import ProtocolContract
from server.matcalc.agent_core.engine import Engine, SpecValidationError, validate_spec_dict
from server.matcalc.agent_core.ledger import RunLedger
from server.matcalc.agent_core.verify import parse_incar
from server.matcalc.structures import _to_vasp5_poscar


def _bulk_poscar(a: float = 5.0, elems=("Na", "Mn", "O")) -> str:
    coords = [[0.0, 0.0, 0.0], [0.5, 0.5, 0.5], [0.5, 0.5, 0.0]][: len(elems)]
    return _to_vasp5_poscar(Structure(Lattice.cubic(a), list(elems), coords))


def _molecule_poscar(el: str, bond_a: float = 1.21, box: float = 15.0) -> str:
    d = bond_a / box
    st = Structure(Lattice.cubic(box), [el, el], [[0.5, 0.5, 0.5 - d / 2], [0.5, 0.5, 0.5 + d / 2]])
    return _to_vasp5_poscar(st)


def _mp_mn_contract(**kw):
    base = {
        "name": "mp_gga_u", "scheme": "GGA", "align_mp": True,
        "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
        "u_map": {"Mn": 3.9}, "u_source": "mp_official",
        "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 4.5},
    }
    base.update(kw)
    return base


# ═══════════════════════ A1：分子参考态与跨分支物种校验 ═══════════════════════

def test_molecule_reference_o2_n2_passes_validation_and_runs_with_molecule_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    spec = {
        "project": "proj_molref", "task_id": "t_mol", "node": "simnode", "auto_submit": True,
        "contract": _mp_mn_contract(),
        "branches": [
            {"id": "parent", "group": "vac", "stage": "static", "want_static": False,
             "coeff": -1.0, "poscar_text": _bulk_poscar(5.0)},
            {"id": "O2", "group": "vac", "stage": "static", "want_static": False,
             "coeff": 0.5, "is_reference": True, "reference_mode": "molecule",
             "poscar_text": _molecule_poscar("O", 1.21)},
            {"id": "N2", "group": "vac", "stage": "static", "want_static": False,
             "coeff": -0.5, "is_reference": True, "reference_mode": "molecule",
             "poscar_text": _molecule_poscar("N", 1.10)},
        ],
    }
    v = validate_spec_dict(spec)
    assert v["errors"] == [], v["errors"]

    # 仍然捕获任何分支都不存在的孤儿 U 元素（例如 u_map 写错 Co）
    bad_orphan = dict(spec, contract=_mp_mn_contract(u_map={"Mn": 3.9, "Co": 3.32}))
    v_bad = validate_spec_dict(bad_orphan)
    assert "U_ELEMENT_NOT_IN_STRUCTURE" in [e["code"] for e in v_bad["errors"]]

    # 非参考态体相分支不允许私自指定 reference_mode / ref_ismear（保护物理可比性）
    bad_nonref = dict(spec, branches=[
        {"id": "parent", "stage": "static", "reference_mode": "molecule", "poscar_text": _bulk_poscar(5.0)},
    ])
    with pytest.raises((ValueError, SpecValidationError)):
        validate_spec_dict(bad_nonref)

    b = SimulatedBackend(energy_table={"parent": -400.0, "O2": -9.86, "N2": -16.64})
    eng = Engine(backend=b)
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_molref", st["run_id"], poll_interval=0)
    assert wake["reason"] == "done", wake

    led = RunLedger("proj_molref", st["run_id"], task_id="t_mol")
    # 检查落盘输入：O2 / N2 应为 ISMEAR=0, SIGMA=0.01, Gamma 1x1x1, 无 LDAU；parent 为 ISMEAR=-5, 5x5x1, LDAU=.TRUE.
    for ref_id in ("O2", "N2"):
        in_dir = led.branch_dir(ref_id) / "a1" / "input"
        inc = parse_incar((in_dir / "INCAR").read_text(encoding="utf-8"))
        kpt = (in_dir / "KPOINTS").read_text(encoding="utf-8")
        assert inc["ISMEAR"] == "0"
        assert float(inc["SIGMA"]) == pytest.approx(0.01)
        assert "LDAU" not in inc
        assert "1 1 1" in kpt
        assert int(float(inc["ENCUT"])) == 520  # 仍与主契约锁定 ENCUT/IVDW
        assert int(float(inc["IVDW"])) == 11

    p_dir = led.branch_dir("parent") / "a1" / "input"
    p_inc = parse_incar((p_dir / "INCAR").read_text(encoding="utf-8"))
    p_kpt = (p_dir / "KPOINTS").read_text(encoding="utf-8")
    assert p_inc["ISMEAR"] == "-5"
    assert p_inc["LDAU"] == ".TRUE."
    assert "5 5 1" in p_kpt

    # 验证 ProtocolContract.for_branch 指纹独立
    c_main = ProtocolContract.from_dict(spec["contract"])
    c_mol = c_main.for_branch({"is_reference": True, "reference_mode": "molecule"})
    assert c_mol.physics_fingerprint() != c_main.physics_fingerprint()
    assert c_main.for_branch({"is_reference": False}).physics_fingerprint() == c_main.physics_fingerprint()


def test_equations_shared_parent_and_references_with_stoichiometry_peer_ranking(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    spec = {
        "project": "proj_eq", "task_id": "defect_024_like", "node": "simnode", "auto_submit": True,
        "contract": _mp_mn_contract(),
        "branches": [
            {"id": "parent", "stage": "relax", "want_static": True, "poscar_text": _bulk_poscar(5.0)},
            {"id": "O2", "stage": "static", "want_static": False, "is_reference": True,
             "reference_mode": "molecule", "poscar_text": _molecule_poscar("O", 1.21)},
            {"id": "N2", "stage": "static", "want_static": False, "is_reference": True,
             "reference_mode": "molecule", "poscar_text": _molecule_poscar("N", 1.10)},
            {"id": "site_A_Ovac", "stage": "relax", "want_static": True, "poscar_text": _bulk_poscar(5.02)},
            {"id": "site_B_Ovac", "stage": "relax", "want_static": True, "poscar_text": _bulk_poscar(5.04)},
            {"id": "site_A_NO", "stage": "relax", "want_static": True, "poscar_text": _bulk_poscar(5.06)},
            {"id": "site_B_NO", "stage": "relax", "want_static": True, "poscar_text": _bulk_poscar(5.08)},
        ],
        "equations": {
            "Ef_A_Ovac": {"site_A_Ovac": 1.0, "parent": -1.0, "O2": 0.5},
            "Ef_B_Ovac": {"site_B_Ovac": 1.0, "parent": -1.0, "O2": 0.5},
            "Ef_A_NO": {"site_A_NO": 1.0, "parent": -1.0, "O2": 0.5, "N2": -0.5},
            "Ef_B_NO": {"site_B_NO": 1.0, "parent": -1.0, "O2": 0.5, "N2": -0.5},
        },
    }
    assert validate_spec_dict(spec)["errors"] == []

    # 未知分支名在 equations 中立刻报错
    bad_eq = dict(spec, equations={"Ef_bad": {"nonexistent_branch": 1.0, "parent": -1.0}})
    with pytest.raises((ValueError, SpecValidationError)):
        validate_spec_dict(bad_eq)

    # 弛豫能量故意设错 10 eV，确认方程严格取静态子分支能量！
    # Ovac 两站点差 0.05 eV (<0.1 eV → low confidence); NO 两站点差 0.50 eV (>=0.1 eV → high confidence)
    energies = {
        "parent": -390.0, "parent__static": -400.0,
        "O2": -10.0, "N2": -16.0,
        "site_A_Ovac": -380.0, "site_A_Ovac__static": -393.50,  # Ef = -393.50 - (-400) + 0.5*(-10) = 1.50
        "site_B_Ovac": -380.0, "site_B_Ovac__static": -393.45,  # Ef = 1.55 (gap = 0.05 < 0.1!)
        "site_A_NO": -380.0, "site_A_NO__static": -400.00,      # Ef = -400 - (-400) - 5 + 8 = 3.00
        "site_B_NO": -380.0, "site_B_NO__static": -399.50,      # Ef = 3.50 (gap = 0.50 >= 0.1!)
    }
    b = SimulatedBackend(energy_table=energies)
    eng = Engine(backend=b)
    st = eng.init_run(spec)
    wake = eng.run_loop("proj_eq", st["run_id"], poll_interval=0)
    assert wake["reason"] == "done", wake

    # parent / O2 / N2 只各算一次：parent(2) + O2(1) + N2(1) + 4 defects*(relax+static=8) = 12
    assert b.actual_sbatch_count == 12

    summary = eng.synthesize("proj_eq", st["run_id"], write=True)
    eqs = summary["equations"]
    assert eqs["Ef_A_Ovac"]["value_eV"] == pytest.approx(1.50)
    assert eqs["Ef_B_Ovac"]["value_eV"] == pytest.approx(1.55)
    assert eqs["Ef_A_NO"]["value_eV"] == pytest.approx(3.00)
    assert eqs["Ef_B_NO"]["value_eV"] == pytest.approx(3.50)

    # 同化学计量族内 peer 比较：Ovac 间距 0.05 < 0.1 → low；NO 间距 0.50 >= 0.1 → high
    assert eqs["Ef_A_Ovac"]["min_peer_gap_eV"] == pytest.approx(0.05)
    assert eqs["Ef_A_Ovac"]["ranking_confidence"] == "low"
    assert eqs["Ef_A_NO"]["min_peer_gap_eV"] == pytest.approx(0.50)
    assert eqs["Ef_A_NO"]["ranking_confidence"] == "high"
    # wake_event summary_groups 同步包含方程汇总
    assert wake["summary_groups"]["Ef_A_Ovac"]["value_eV"] == pytest.approx(1.50)


def test_demo_uses_real_o2_molecule_reference(tmp_path):
    from server.matcalc.agent_core.cli import _demo

    out = _demo(str(tmp_path))
    assert out["reason"] == "done"
    rdir = Path(out["run_dir"])
    led = json.loads((rdir / "ledger.json").read_text(encoding="utf-8"))
    assert led["branches"]["O2_ref"]["species_order"] == ["O"]
    inc = parse_incar((rdir / "work" / "O2_ref" / "a1" / "input" / "INCAR").read_text(encoding="utf-8"))
    assert inc["ISMEAR"] == "0"
    assert "LDAU" not in inc


# ═══════════════════════ A2：base64 SSH 通道、use_vasp6 透传与 doctor 体检 ═══════════════════════

def test_ssh_run_remote_uses_base64_and_keeps_dash_n_for_bash_scripts(monkeypatch):
    import base64
    import re
    import subprocess
    from server.matcalc.agent_core.backends import SshBackend

    ssh = SshBackend()
    calls = []

    class FakeProc:
        returncode = 0
        stdout = b"OK\n"
        stderr = b""

    def fake_subproc_run(cmd, **kw):
        calls.append((cmd, kw))
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_subproc_run)
    cfg = {"host": "u@127.0.0.1", "port": 22, "ssh_key": ""}

    # 常规脚本：走 base64 + 保留 -n（杜绝 Windows OpenSSH stdin 0 字节 bug）
    script = "echo 'hello world'\r\necho \"$HOME\"\n"
    r = ssh._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=script)
    assert r["exit"] == 0
    cmd, kw = calls[-1]
    assert "-n" in cmd
    assert "-T" not in cmd
    assert "input" not in kw
    remote_cmd = cmd[-1]
    assert "base64 -d | bash -s" in remote_cmd
    m = re.search(r"printf '%s' '([A-Za-z0-9+/=]+)'", remote_cmd)
    assert m, remote_cmd
    decoded = base64.b64decode(m.group(1)).decode("utf-8")
    assert decoded == "echo 'hello world'\necho \"$HOME\"\n"

    # 超大脚本回退到 -T + stdin
    big = "echo x\n" * 1500
    ssh._run_remote(cfg, r"tr -d '\r' | bash -s", stdin_script=big)
    cmd2, kw2 = calls[-1]
    assert "-T" in cmd2 and "-n" not in cmd2
    assert kw2.get("input") == big.encode("utf-8")


def test_use_vasp6_propagated_to_job_script_and_spec_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    node_cfg = {
        "scheduler": "torque", "queue": "amd256c", "max_ppn": 128,
        "vasp_exe": "vasp_544", "vasp_setup": "module load vasp5",
        "vasp6_exe": "/opt/vasp6/bin/vasp_std",
        "vasp6_mpirun": "/opt/vasp6/bin/mpirun",
        "vasp6_setup": "module load intel_vasp6",
        "workroot": "/home/u", "notes": [],
    }
    b = SimulatedBackend(node_cfg=node_cfg, energy_table={"s1": -50.0})
    eng = Engine(backend=b)
    spec = {
        "project": "proj_v6", "task_id": "t_v6", "run_id": "r_v6",
        "node": "master", "ppn": 32, "auto_submit": True, "use_vasp6": True,
        "contract": _mp_mn_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _bulk_poscar(5.0)}],
    }
    st = eng.init_run(spec)
    assert st["use_vasp6"] is True
    w = eng.run_loop("proj_v6", "r_v6", poll_interval=0)
    assert w["reason"] == "done"

    led = RunLedger("proj_v6", "r_v6", task_id="t_v6")
    pbs = (led.branch_dir("s1") / "a1" / "input" / "job.pbs").read_text(encoding="utf-8")
    assert "/opt/vasp6/bin/vasp_std" in pbs
    assert "/opt/vasp6/bin/mpirun -np $NP -machinefile $PBS_NODEFILE" in pbs
    assert "MKL_ENABLE_INSTRUCTIONS=AVX2" in pbs
    assert "module load intel_vasp6" in pbs

    # 同 run_id 切换 use_vasp6=False 必须触发 spec_hash 不一致拒绝覆盖
    with pytest.raises(ValueError, match="spec_hash"):
        eng.init_run(dict(spec, use_vasp6=False))


def test_doctor_slurm_torque_quarantine_and_cli(monkeypatch, capsys):
    import time
    from server.matcalc.agent_core.backends import SshBackend
    from server.matcalc.agent_core import cli as ac_cli

    ssh = SshBackend()
    captured = {}

    monkeypatch.setattr(ssh, "node_cfg", lambda n: {
        "host": "u@slurm.example", "port": 22, "scheduler": "slurm",
        "queue": "workq", "account": "acc1", "max_ppn": 48,
        "vasp_setup": "module load intel", "vasp_exe": "/opt/vasp6/vasp_std",
        "local_potcar_lib": "/data/potpaw_PBE", "workroot": "~/matcalc",
        "notes": ["SIGSEGV libstdc++ LD_LIBRARY_PATH"],
    })
    remote_epoch = int(time.time()) - 245  # 模拟 bkzhang 慢 4 分钟

    def fake_run(cfg, rc, timeout=None, stdin_script=None):
        captured["script"] = stdin_script or ""
        return {
            "exit": 0,
            "stdout": (
                "DOCTOR_OK=1\n"
                "HOSTNAME=login01\n"
                "USER=u\n"
                f"EPOCH={remote_epoch}\n"
                "VASP_OK=1\n"
                "MPIRUN_OK=1\n"
                "WORKROOT_EXIST=1\n"
                "DF_AVAIL=512G\n"
                "POTCAR_LIB_EXIST=1\n"
                "POTCAR_COUNT=346\n"
                "POTCAR_SAMPLE_O=1\n"
                "POTCAR_SAMPLE_NA_PV=1\n"
                "SQUEUE_OK=1\n"
                "SACCT_OK=1\n"
                "SINFO_SUMMARY=workq up idle 10/40/0/50\n"
            ),
            "stderr": "",
        }

    monkeypatch.setattr(ssh, "_run_remote", fake_run)
    res = ssh.doctor("bkzhang")
    assert res["ok"] is True, res
    assert res["scheduler"] == "slurm"
    assert res["potcar_mode"] == "remote_cat"
    assert res["checks"]["potcar_count"] == 346
    assert res["checks"]["squeue_ok"] is True and res["checks"]["sacct_ok"] is True
    assert abs(res["clock_skew_seconds"] + 245) < 15
    assert any("时钟" in w or "clock" in w.lower() for w in res["warnings"])
    assert "squeue" in captured["script"] and "sacct" in captured["script"]

    # 缺 VASP 可执行文件或远端赝势库时 ok=False 且报错清晰
    monkeypatch.setattr(ssh, "_run_remote", lambda cfg, rc, timeout=None, stdin_script=None: {
        "exit": 0,
        "stdout": "DOCTOR_OK=1\nVASP_OK=0\nMPIRUN_OK=1\nWORKROOT_EXIST=1\nPOTCAR_LIB_EXIST=0\nPOTCAR_COUNT=0\nSQUEUE_OK=1\nSACCT_OK=1\n",
        "stderr": "",
    })
    bad_res = ssh.doctor("bkzhang")
    assert bad_res["ok"] is False
    assert any("vasp" in e.lower() for e in bad_res["errors"])
    assert any("potcar" in e.lower() for e in bad_res["errors"])

    # 隔离节点（hzw）明确标出 quarantined=True
    monkeypatch.setattr(ssh, "node_cfg", lambda n: {
        "host": "u@hzw.example", "port": 22, "scheduler": "torque",
        "queue": "hzw", "max_ppn": 96, "vasp_exe": "/opt/vasp_std",
        "workroot": "~/matcalc", "notes": [],
    })
    monkeypatch.setattr(ssh, "_run_remote", lambda cfg, rc, timeout=None, stdin_script=None: {
        "exit": 0,
        "stdout": "DOCTOR_OK=1\nVASP_OK=1\nMPIRUN_OK=1\nWORKROOT_EXIST=1\nQSTAT_OK=1\nMEM_AVAIL_GB=120\n",
        "stderr": "",
    })
    hzw_res = ssh.doctor("hzw")
    assert hzw_res["quarantined"] is True
    assert any("隔离" in w or "quarantine" in w.lower() for w in hzw_res["warnings"])

    # CLI doctor 入口（未知节点返回 exit=2 且 JSON ok=False）
    rc = ac_cli.main(["doctor", "--node", "__nonexistent_node__"])
    assert rc == 2
    out_line = capsys.readouterr().out.strip().splitlines()[-1]
    j = json.loads(out_line)
    assert j["ok"] is False


def test_hzw_explicit_unquarantine_torque_extra_env_and_doctor_set_plus_u(tmp_path, monkeypatch):
    """实机适配回归：hzw 显式 vasp_quarantined=False 解除隔离、Torque 支持 LD_LIBRARY_PATH/extra_env、doctor 加载 oneAPI 前 set +u。"""
    from server.matcalc.agent_core.backends import SshBackend
    from server.matcalc.agent_core.inputs import render_job_script

    # 1. doctor 脚本在 source setup 前后必须用 set +u / set -u 包裹（防 Intel oneAPI setvars.sh 触发 unbound variable）
    ssh = SshBackend()
    cap = {}
    monkeypatch.setattr(ssh, "node_cfg", lambda n: {
        "host": "u@hzw.example", "port": 22, "scheduler": "torque", "queue": "hzw", "max_ppn": 96,
        "vasp_setup": "source /data/intel/oneapi/setvars.sh > /dev/null 2>&1",
        "vasp_exe": "/opt/vasp.5.4.4/bin/vasp_std", "workroot": "~/matcalc",
        "potcar_mode": "remote_cat", "local_potcar_lib": "/data/potpaw",
        "vasp_quarantined": False, "notes": [],
    })

    def fake_run(cfg, rc, timeout=None, stdin_script=None):
        cap["script"] = stdin_script or ""
        return {
            "exit": 0,
            "stdout": "DOCTOR_OK=1\nVASP_OK=1\nMPIRUN_OK=1\nWORKROOT_EXIST=1\nPOTCAR_LIB_EXIST=1\nPOTCAR_COUNT=314\nQSTAT_OK=1\nMEM_AVAIL_GB=174\n",
            "stderr": "",
        }

    monkeypatch.setattr(ssh, "_run_remote", fake_run)
    dres = ssh.doctor("hzw")
    assert dres["ok"] is True and dres["quarantined"] is False
    sc = cap["script"]
    assert "set +u\n{\n  source /data/intel/oneapi/setvars.sh" in sc
    assert "} >/dev/null 2>&1 || true\nset -u" in sc

    # 2. Torque 作业脚本支持 ld_library_prepend 与 extra_env（如 I_MPI_FABRICS=shm）
    pbs = render_job_script(
        {
            "scheduler": "torque", "queue": "hzw", "max_ppn": 96,
            "vasp_setup": "source /data/intel/oneapi/setvars.sh > /dev/null 2>&1",
            "vasp_exe": "/opt/vasp.5.4.4/bin/vasp_std",
            "ld_library_prepend": "/home/hzw/.conda/envs/casm/lib",
            "extra_env": {"I_MPI_FABRICS": "shm"},
        },
        job_name="mc1234", ppn=8,
    )
    assert "export LD_LIBRARY_PATH=/home/hzw/.conda/envs/casm/lib:$LD_LIBRARY_PATH" in pbs
    assert "export I_MPI_FABRICS=shm" in pbs
    assert "mpirun -np $NP -machinefile $PBS_NODEFILE /opt/vasp.5.4.4/bin/vasp_std" in pbs

    # 3. 显式 vasp_quarantined=False 的 hzw 在 Engine 中不弹 node_quarantine 闸门；缺省仍隔离
    monkeypatch.setenv("MATCALC_OUTPUTS_DIR", str(tmp_path))
    b_unq = SimulatedBackend(node_cfg={
        "scheduler": "torque", "queue": "hzw", "max_ppn": 96,
        "vasp_exe": "/opt/vasp.5.4.4/bin/vasp_std", "workroot": "/sim",
        "vasp_quarantined": False, "notes": [],
    }, energy_table={"s1": -50.0})
    eng = Engine(backend=b_unq)
    st = eng.init_run({
        "project": "proj_hzw_unq", "task_id": "t_unq", "node": "hzw", "auto_submit": True,
        "contract": _mp_mn_contract(),
        "branches": [{"id": "s1", "stage": "static", "poscar_text": _bulk_poscar(5.0)}],
    })
    w = eng.run_loop("proj_hzw_unq", st["run_id"], poll_interval=0)
    assert w["reason"] == "done", w

