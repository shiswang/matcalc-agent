"""AgentCore 命令行接口（stdout 严格只输出一行 JSON，便于宿主/脚本解析；人类提示走 stderr）。

所有写入产物只落 outputs/<project>/（或环境变量 MATCALC_OUTPUTS_DIR 指定沙箱）；
validate-spec / status / plan 严格只读（validate-spec 连账本文件都不建）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

try:
    from .backends import SimulatedBackend, SshBackend
    from .engine import Engine, SpecValidationError, validate_spec_dict
    from .housekeep import apply_cleanup, list_runs, list_tasks, plan_cleanup
    from .ledger import RunLedger
except ImportError:  # pragma: no cover
    from matcalc.agent_core.backends import SimulatedBackend, SshBackend
    from matcalc.agent_core.engine import Engine, SpecValidationError, validate_spec_dict
    from matcalc.agent_core.housekeep import apply_cleanup, list_runs, list_tasks, plan_cleanup
    from matcalc.agent_core.ledger import RunLedger


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _load_spec(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _engine(simulate: bool = False) -> Engine:
    return Engine(backend=SimulatedBackend() if simulate else SshBackend())


def _demo(out_dir: Optional[str] = None) -> dict[str, Any]:
    """离线端到端演示：SCF 失败自动阶梯重试 → 弛豫收敛自动派生静态 → 严格按静态能量结算形成能。"""
    from pymatgen.core import Lattice, Structure

    try:
        from ..structures import _to_vasp5_poscar
    except ImportError:  # pragma: no cover
        from matcalc.structures import _to_vasp5_poscar

    def make_poscar(a: float) -> str:
        st = Structure(Lattice.cubic(a), ["Na", "Mn", "O"], [[0, 0, 0], [0.5, 0.5, 0.5], [0.5, 0.5, 0]])
        return _to_vasp5_poscar(st)

    def make_o2_poscar() -> str:
        st = Structure(Lattice.cubic(15.0), ["O", "O"], [[0.5, 0.5, 0.46], [0.5, 0.5, 0.54]])
        return _to_vasp5_poscar(st)

    target_root = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="matcalc_agent_core_demo_"))
    target_root.mkdir(parents=True, exist_ok=True)
    old_env = os.environ.get("MATCALC_OUTPUTS_DIR")
    os.environ["MATCALC_OUTPUTS_DIR"] = str(target_root)
    try:
        backend = SimulatedBackend(
            behaviors={"site_vac": ["scf_fail", "ok"]},
            energy_table={
                "parent": -412.10,
                "parent__static": -412.500,
                "site_vac": -409.20,
                "site_vac__static": -409.820,
                "O2_ref": -9.860,
            },
        )
        eng = Engine(backend=backend)
        spec = {
            "project": "_demo_agent_core", "run_id": "demo_vac_mp_u",
            "node": "simnode", "ppn": 16, "mem_gb": 16, "auto_submit": True,
            "contract": {
                "name": "mp_gga_plus_u", "scheme": "GGA", "align_mp": True,
                "encut": 520, "ismear": -5, "sigma": 0.05, "ivdw": 11,
                "u_map": {"Mn": 3.9}, "u_source": "mp_official",
                "kpoints_grid": [5, 5, 1], "ispin": 2, "magmom": {"Mn": 4.5},
            },
            "branches": [
                {"id": "parent", "group": "O_vac", "stage": "relax", "want_static": True,
                 "coeff": -1.0, "poscar_text": make_poscar(5.0)},
                {"id": "site_vac", "group": "O_vac", "stage": "relax", "want_static": True,
                 "coeff": 1.0, "poscar_text": make_poscar(5.05)},
                {"id": "O2_ref", "group": "O_vac", "stage": "static", "want_static": False,
                 "coeff": 0.5, "is_reference": True, "reference_mode": "molecule", "poscar_text": make_o2_poscar()},
            ],
        }
        eng.init_run(spec)
        wake = eng.run_loop("_demo_agent_core", "demo_vac_mp_u", poll_interval=0)
        st = RunLedger("_demo_agent_core", "demo_vac_mp_u").load()
        return {
            "demo": True, "notice": "仿真闭环演示（非真实 DFT 数据）",
            "reason": wake["reason"], "simulated": True,
            "contract_hash": wake and st["contract_hash"],
            "group_O_vac": wake["summary_groups"].get("O_vac"),
            "site_vac_attempts": st["branches"]["site_vac"]["attempt"],
            "site_vac_scf_retries": st["branches"]["site_vac"]["scf_retries"],
            "static_children": [k for k, b in st["branches"].items() if b.get("parent_id")],
            "total_sbatch_simulated": backend.actual_sbatch_count,
            "report_path": str((RunLedger("_demo_agent_core", "demo_vac_mp_u").dir / "report.md").resolve()),
            "run_dir": wake["run_dir"],
        }
    finally:
        if old_env is None:
            os.environ.pop("MATCALC_OUTPUTS_DIR", None)
        else:
            os.environ["MATCALC_OUTPUTS_DIR"] = old_env


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent_core", description="MatCalcAgent AgentCore 契约闭环执行器")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate-spec", help="只读离线校验 spec 与 MP 准则，不落盘")
    v.add_argument("--spec", required=True)

    it = sub.add_parser("init", help="校验并初始化运行账本（幂等）")
    it.add_argument("--spec", required=True)
    it.add_argument("--simulate", action="store_true")

    st = sub.add_parser("status", help="只读状态（不联网、不写盘）")
    st.add_argument("--project", required=True)
    st.add_argument("--task", default=None, help="可选任务家 ID（同项目多任务均有 r001 时用于消歧）")
    st.add_argument("--run", required=True)

    pl = sub.add_parser("plan", help="只读计划预览（不联网、不写盘）")
    pl.add_argument("--project", required=True)
    pl.add_argument("--task", default=None)
    pl.add_argument("--run", required=True)

    tk = sub.add_parser("tick", help="推进一轮确定性四拍（直到全部到达在跑/待人工/完成边界）")
    tk.add_argument("--project", required=True)
    tk.add_argument("--task", default=None)
    tk.add_argument("--run", required=True)
    tk.add_argument("--simulate", action="store_true")

    rn = sub.add_parser("run", help="闸门唤醒循环：自动跑到完成或需要人工拍板的闸门然后退出")
    rn.add_argument("--project")
    rn.add_argument("--task", default=None)
    rn.add_argument("--run")
    rn.add_argument("--spec", help="若给 spec 则先幂等 init 再 run")
    rn.add_argument("--poll-interval", type=float, default=60.0)
    rn.add_argument("--max-wall-seconds", type=float, default=86400.0)
    rn.add_argument("--simulate", action="store_true")

    ap = sub.add_parser("approve", help="人工批准/驳回某个闸门（绑定契约哈希）")
    ap.add_argument("--project", required=True)
    ap.add_argument("--task", default=None)
    ap.add_argument("--run", required=True)
    ap.add_argument("--gate", required=True)
    ap.add_argument("--choice", required=True)
    ap.add_argument("--by", default="user")

    ab = sub.add_parser("abort", help="终止指定分支（在跑作业同时下发调度器取消）")
    ab.add_argument("--project", required=True)
    ab.add_argument("--task", default=None)
    ab.add_argument("--run", required=True)
    ab.add_argument("--branch", action="append", dest="branches", default=None,
                    help="可多次传入；缺省终止全部未完成分支")

    sy = sub.add_parser("synthesize", help="生成 summary/comparison.csv/report.md/manifest.json")
    sy.add_argument("--project", required=True)
    sy.add_argument("--task", default=None)
    sy.add_argument("--run", required=True)
    sy.add_argument("--write-note", action="store_true", help="同时生成 Vault candidate 片段（非仿真才生效）")

    dm = sub.add_parser("demo", help="运行完全离线的端到端仿真闭环演示")
    dm.add_argument("--out-dir", default=None)

    dc = sub.add_parser("doctor", help="只读集群体检：检查单节点或全部集群 (--all) 的 SSH/base64 通道、时钟、VASP、赝势库与调度器")
    dc.add_argument("--node", default=None, help="clusters.json 中的节点别名，如 bkzhang / hzw")
    dc.add_argument("--all", action="store_true", dest="all_nodes", help="一键体检 clusters.json 中配置的全部集群节点")
    dc.add_argument("--use-vasp6", action="store_true", help="按节点 vasp6_exe/vasp6_setup 路径体检")

    apkt = sub.add_parser("anomaly-packet", help="只读导出异常/挂起分支的有界 JSON 证据包（供 LLM 归因插座消费）")
    apkt.add_argument("--project", required=True)
    apkt.add_argument("--task", default=None)
    apkt.add_argument("--run", required=True)
    apkt.add_argument("--branch", action="append", dest="branches", default=None)
    apkt.add_argument("--max-chars", type=int, default=4000)

    cg = sub.add_parser("check-grounding", help="只读数值接地校验：检查待汇报文案中的每个数字是否落在已核验结果内")
    cg.add_argument("--project", required=True)
    cg.add_argument("--task", default=None)
    cg.add_argument("--run", required=True)
    cg.add_argument("--text", default=None)
    cg.add_argument("--text-file", default=None)

    ts = sub.add_parser("tasks", help="只读列出项目下全部任务家概况")
    ts.add_argument("--project", required=True)

    rs = sub.add_parser("runs", help="只读列出某任务（或项目）的全部测试批次")
    rs.add_argument("--project", required=True)
    rs.add_argument("--task", default=None)

    cl = sub.add_parser("cleanup", help="重复测试清理：默认只读 dry-run 计划；加 --apply 才移入回收站")
    cl.add_argument("--project", required=True)
    cl.add_argument("--task", default=None)
    cl.add_argument("--keep-last", type=int, default=3)
    cl.add_argument("--min-age-hours", type=float, default=12.0)
    cl.add_argument("--mode", choices=["trash", "vacuum"], default="trash")
    cl.add_argument("--apply", action="store_true", help="真正执行（不加则只读不改任何文件）")
    cl.add_argument("--remote", action="store_true", help="同时清理远端（会先查调度器确认无活跃作业，mv 到 _trash）")

    mi = sub.add_parser("mlip-info", help="只读检查本机 MLIP 隔离环境（mattersim / mace / emt）是否可用")
    mi.add_argument("--engine", default="mattersim", choices=["mattersim", "mace", "emt"])
    mi.add_argument("--python", dest="python_exe", default=None)

    mp = sub.add_parser("mlip-preopt", help="离线 MLIP 预优化或批量 Top-K 粗筛（保留 Selective dynamics）")
    mp.add_argument("--poscar", action="append", dest="poscars", default=None, help="可多次传入 POSCAR 路径")
    mp.add_argument("--in-dir", default=None, help="包含多个 *.vasp/POSCAR 的目录")
    mp.add_argument("--out-dir", default=None, help="输出预优化结构与 screening.json 的目录")
    mp.add_argument("--engine", default="mattersim", choices=["mattersim", "mace", "emt"])
    mp.add_argument("--model", default=None)
    mp.add_argument("--device", default="auto")
    mp.add_argument("--fmax", type=float, default=0.03)
    mp.add_argument("--steps", type=int, default=300)
    mp.add_argument("--relax-cell", action="store_true")
    mp.add_argument("--top-k", type=int, default=None)
    mp.add_argument("--energy-window", type=float, default=None)
    mp.add_argument("--python", dest="python_exe", default=None)

    rc = sub.add_parser("recipe", help="科研配方编译器：高阶意图一键编译为过审 VASP spec.json（可选 MLIP 粗筛）")
    rc.add_argument("--kind", required=True, choices=["defect_formation", "adsorption_sites", "dos_band", "aimd_arrhenius", "convergence_test", "neb_barrier"])
    rc.add_argument("--project", required=True)
    rc.add_argument("--poscar", required=True, help="母体或 slab 的 POSCAR 文件路径")
    rc.add_argument("--out", required=True, help="输出 spec.json（或 convergence_test 规格包）路径")
    rc.add_argument("--task", default=None)
    rc.add_argument("--run", default=None)
    rc.add_argument("--node", default="hzw")
    rc.add_argument("--ppn", type=int, default=16)
    rc.add_argument("--auto-submit", action="store_true")
    rc.add_argument("--species", default="O", help="defect_formation: 目标空位/替位元素")
    rc.add_argument("--substitute-with", default=None, help="defect_formation: 替位掺杂元素")
    rc.add_argument("--supercell", default=None, help="超胞倍率如 2,2,2")
    rc.add_argument("--max-sites", type=int, default=None)
    rc.add_argument("--ref-poscar", default=None, help="defect_formation: 自定义参考态 POSCAR")
    rc.add_argument("--adsorbate", default="H2O", help="adsorption_sites: 吸附质化学式如 H2O/O/OH/CO/Li/Na")
    rc.add_argument("--adsorbate-poscar", default=None, help="adsorption_sites: 自定义吸附质 POSCAR")
    rc.add_argument("--height", type=float, default=2.0, help="adsorption_sites: 初始吸附高度 Å")
    rc.add_argument("--dos-kgrid", default=None, help="dos_band: 密 k 网格如 6,6,6")
    rc.add_argument("--nedos", type=int, default=2000)
    rc.add_argument("--skip-relax", action="store_true")
    rc.add_argument("--temps", default=None, help="aimd_arrhenius: 温度列表如 600,800,1000,1200")
    rc.add_argument("--steps", type=int, default=2000, help="aimd_arrhenius: 目标步数")
    rc.add_argument("--potim", type=float, default=None, help="aimd_arrhenius: 时间步长 fs")
    rc.add_argument("--ensemble", default="nvt", choices=["nvt", "npt"])
    rc.add_argument("--mobile-species", default=None, help="aimd_arrhenius: 目标扩散离子如 Li/Na/H（缺省自动识别）")
    rc.add_argument("--melt-temp", type=float, default=None, help="aimd_arrhenius: 可选前序高温熔融温度 K（开启 melt->quench->equil DAG）")
    rc.add_argument("--melt-steps", type=int, default=1000)
    rc.add_argument("--quench-steps", type=int, default=1000)
    rc.add_argument("--equil-steps", type=int, default=500)
    rc.add_argument("--encuts", default=None, help="convergence_test: ENCUT 列表如 400,450,500,520,550")
    rc.add_argument("--kgrids", default=None, help="convergence_test: k 网格列表如 2x2x2,3x3x3,4x4x4")
    rc.add_argument("--final-poscar", default=None, help="neb_barrier: 终点 POSCAR 路径")
    rc.add_argument("--neb-images", type=int, default=5, help="neb_barrier: 中间像数")
    rc.add_argument("--neb-method", default="linear", choices=["linear", "idpp"])
    rc.add_argument("--mlip-engine", default=None, choices=["mattersim", "mace", "emt"], help="编译期可选 MLIP 预优化与 Top-K 粗筛")
    rc.add_argument("--mlip-top-k", type=int, default=None)
    rc.add_argument("--mlip-fmax", type=float, default=0.03)
    rc.add_argument("--mlip-steps", type=int, default=200)
    rc.add_argument("--mlip-python", default=None)
    rc.add_argument("--branch-mlip-preopt", action="store_true", help="给生成的弛豫分支启用提交前 mlip_preopt")

    db = sub.add_parser("dashboard", help="只读生成自包含离线 HTML 任务看板（不修改任何账本）")
    db.add_argument("--project", default=None, help="可选，只生成指定项目；缺省汇总全部项目")
    db.add_argument("--out", default=None, help="可选输出 HTML 路径，默认 outputs/[<project>/]dashboard.html")
    db.add_argument("--no-embed-images", action="store_true", help="不内联 PNG 图表（更小体积）")

    ad = sub.add_parser("analyze-diffusion", help="对一段或多段 XDATCAR 执行离子 MSD、扩散系数 D 与 Nernst-Einstein 电导率 σ 后处理")
    ad.add_argument("--xdatcar", action="append", dest="xdatcars", required=True, help="按时间序传入一个或多个 XDATCAR 路径")
    ad.add_argument("--species", required=True, help="目标迁移物种，如 Li / Na / H")
    ad.add_argument("--temp", type=float, default=300.0, help="温度 K")
    ad.add_argument("--potim", type=float, default=1.0, help="AIMD 时间步长 fs")
    ad.add_argument("--dim", type=int, default=3, choices=[1, 2, 3])
    ad.add_argument("--fit-window", default="0.2,0.8", help="线性拟合区间比例 start,end")
    ad.add_argument("--carrier-charge", type=float, default=None, help="载流子形式电荷（缺省按物种自动查表）")
    ad.add_argument("--out-dir", default=None, help="可选输出 CSV/JSON/PNG 目录（缺省仅输出 JSON 到 stdout）")

    rcv = sub.add_parser("run-convergence", help="执行 convergence_test 规格包全部点并按 meV/atom 阈值判定推荐 ENCUT/k 网格")
    rcv.add_argument("--bundle", required=True, help="recipe --kind convergence_test 生成的规格包 JSON")
    rcv.add_argument("--tol-mev-per-atom", type=float, default=1.0)
    rcv.add_argument("--poll-interval", type=float, default=60.0)
    rcv.add_argument("--max-wall-seconds", type=float, default=86400.0)
    rcv.add_argument("--out-dir", default=None)
    rcv.add_argument("--simulate", action="store_true")

    eb = sub.add_parser("export-bundle", help="只读导出可复现归档包与数值接地的中英双语 Methods（不含原始 POTCAR）")
    eb.add_argument("--project", required=True)
    eb.add_argument("--task", default=None)
    eb.add_argument("--run", required=True)
    eb.add_argument("--out-dir", default=None)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    args = build_parser().parse_args(argv)

    try:
        if args.cmd == "validate-spec":
            spec = _load_spec(args.spec)
            try:
                v = validate_spec_dict(spec)
                ch = v["contract_hash"]
                errs = v["errors"]
                warns = v["warnings"]
            except (SpecValidationError, ValueError) as e:
                ch = None
                errs = e.errors if isinstance(e, SpecValidationError) else [{"code": "SPEC_INVALID", "message": str(e)}]
                warns = []
            _emit({"ok": not errs, "contract_hash": ch, "errors": errs, "warnings": warns})
            return 0 if not errs else 2

        if args.cmd == "init":
            eng = _engine(args.simulate)
            st = eng.init_run(_load_spec(args.spec))
            _emit({"ok": True, "project": st["project"], "task_id": st.get("task_id"), "run_id": st["run_id"],
                   "revision": st["revision"], "contract_hash": st["contract_hash"], "status": st["status"]})
            return 0

        if args.cmd == "status":
            _emit(_engine(False).status(args.project, args.run, task_id=args.task))
            return 0

        if args.cmd == "plan":
            _emit(_engine(False).plan(args.project, args.run, task_id=args.task))
            return 0

        if args.cmd == "tick":
            r = _engine(args.simulate).tick(args.project, args.run, task_id=args.task)
            _emit({"ok": r["ok"], "transitions": r["transitions"], "status": r["status"]})
            return 0

        if args.cmd == "run":
            eng = _engine(args.simulate)
            if args.spec:
                st = eng.init_run(_load_spec(args.spec))
                proj, rid, tid = st["project"], st["run_id"], st.get("task_id")
            else:
                proj, rid, tid = args.project, args.run, args.task
            if not proj or not rid:
                _emit({"ok": False, "error": "run 需要 --spec 或 (--project 与 --run)"})
                return 2
            wake = eng.run_loop(
                proj, rid, poll_interval=args.poll_interval,
                max_wall_seconds=args.max_wall_seconds, task_id=tid,
            )
            ok_reasons = ("done", "done_with_failures", "human_gate")
            _emit({"ok": wake["reason"] in ok_reasons, **wake})
            return 0 if wake["reason"] in ok_reasons else (4 if wake["reason"] == "error" else 3)

        if args.cmd == "abort":
            r = _engine(False).abort_branches(args.project, args.run, args.branches, task_id=args.task)
            _emit(r)
            return 0 if r.get("ok") else 2

        if args.cmd == "approve":
            r = _engine(False).approve(args.project, args.run, args.gate, args.choice, by=args.by, task_id=args.task)
            _emit(r)
            return 0 if r.get("ok") else 2

        if args.cmd == "synthesize":
            s = _engine(False).synthesize(args.project, args.run, write=True, write_note=args.write_note, task_id=args.task)
            _emit({"ok": True, "complete": s["complete"], "groups": {
                k: {"value_eV": g["value_eV"], "complete": g["complete"], "ranking_confidence": g["ranking_confidence"]}
                for k, g in s["groups"].items()
            }})
            return 0

        if args.cmd == "demo":
            _emit(_demo(args.out_dir))
            return 0

        if args.cmd == "doctor":
            if args.all_nodes:
                res = SshBackend().doctor_all(use_vasp6=bool(args.use_vasp6))
                _emit(res)
                return 0 if res.get("ok") else 2
            if not args.node:
                _emit({"ok": False, "error": "doctor 需要指定 --node <节点名> 或 --all"})
                return 2
            res = SshBackend().doctor(args.node, use_vasp6=bool(args.use_vasp6))
            _emit(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "anomaly-packet":
            pkts = _engine(False).anomaly_packets(
                args.project, args.run, branch_ids=args.branches, max_chars=int(args.max_chars), task_id=args.task,
            )
            _emit({"ok": True, "project": args.project, "task_id": args.task, "run_id": args.run, "packets": pkts, "count": len(pkts)})
            return 0

        if args.cmd == "check-grounding":
            try:
                from .sockets import collect_verified_numbers
                from .verify import check_numeric_grounding
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.sockets import collect_verified_numbers
                from matcalc.agent_core.verify import check_numeric_grounding
            if args.text is not None:
                prose = str(args.text)
            elif args.text_file:
                prose = Path(args.text_file).read_text(encoding="utf-8")
            else:
                _emit({"ok": False, "error": "check-grounding 需要 --text 或 --text-file"})
                return 2
            summary = _engine(False).synthesize(args.project, args.run, write=False, task_id=args.task)
            verified = collect_verified_numbers(summary)
            ungrounded = check_numeric_grounding(prose, verified)
            ok = len(ungrounded) == 0
            _emit({
                "ok": ok, "grounded": ok, "project": args.project, "task_id": args.task, "run_id": args.run,
                "ungrounded_numbers": ungrounded, "verified_count": len(verified),
            })
            return 0 if ok else 2

        if args.cmd == "tasks":
            _emit(list_tasks(args.project))
            return 0

        if args.cmd == "runs":
            _emit(list_runs(args.project, args.task))
            return 0

        if args.cmd == "cleanup":
            plan = plan_cleanup(args.project, args.task, keep_last=args.keep_last,
                                min_age_hours=args.min_age_hours, mode=args.mode)
            if not args.apply:
                _emit(plan)
                return 0
            backend = SshBackend() if args.remote else None
            res = apply_cleanup(args.project, plan, apply_local=True,
                                apply_remote=args.remote, backend=backend, mode=args.mode)
            _emit(res)
            return 0

        if args.cmd == "mlip-info":
            try:
                from .mlip import mlip_info
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.mlip import mlip_info
            info = mlip_info(engine=args.engine, python_exe=args.python_exe)
            _emit(info)
            return 0 if info.get("ok") else 2

        if args.cmd == "mlip-preopt":
            try:
                from .mlip import screen_candidates
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.mlip import screen_candidates
            items: list[dict[str, Any]] = []
            for p_str in (args.poscars or []):
                p = Path(p_str)
                items.append({"id": p.stem if p.stem != "POSCAR" else p.parent.name,
                              "poscar_text": p.read_text(encoding="utf-8", errors="replace"), "src_path": str(p)})
            if args.in_dir:
                in_d = Path(args.in_dir)
                for p in sorted(in_d.glob("*.vasp")) + sorted(in_d.glob("POSCAR*")):
                    if p.is_file():
                        items.append({"id": p.stem, "poscar_text": p.read_text(encoding="utf-8", errors="replace"), "src_path": str(p)})
            if not items:
                _emit({"ok": False, "error": "mlip-preopt 需要至少一个 --poscar 或含结构文件的 --in-dir"})
                return 2
            res = screen_candidates(
                items, engine=args.engine, model=args.model, device=args.device,
                fmax=args.fmax, steps=args.steps, relax_cell=args.relax_cell,
                top_k=args.top_k, energy_window_eV=args.energy_window,
                python_exe=args.python_exe,
            )
            written: list[str] = []
            if args.out_dir:
                od = Path(args.out_dir)
                od.mkdir(parents=True, exist_ok=True)
                for row in res["selected"]:
                    fp = od / f"{row['id']}.vasp"
                    fp.write_text(row["poscar_text"], encoding="utf-8", newline="\n")
                    written.append(str(fp))
                meta_out = {
                    k: (
                        [{rk: rv for rk, rv in x.items() if rk != "poscar_text"} for x in v]
                        if k in ("selected", "dropped", "ranked") else v
                    )
                    for k, v in res.items()
                }
                (od / "screening.json").write_text(json.dumps(meta_out, ensure_ascii=False, indent=2), encoding="utf-8")
            compact = {
                "ok": res["ok"], "engine": res["engine"], "python_exe": res.get("python_exe"),
                "notice": res["notice"],
                "total_candidates": res["total_candidates"], "selected_count": res["selected_count"],
                "dropped_count": res["dropped_count"], "e_min_eV": res["e_min_eV"],
                "selected": [{k: v for k, v in x.items() if k != "poscar_text"} for x in res["selected"]],
                "dropped": [{"id": x["id"], "drop_reason": x.get("drop_reason")} for x in res["dropped"]],
                "written": written, "elapsed_s": res["elapsed_s"], "error": res.get("error"),
            }
            _emit(compact)
            return 0 if res["ok"] else 2

        if args.cmd == "recipe":
            try:
                from .recipes import compile_recipe
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.recipes import compile_recipe
            sc = [int(x) for x in args.supercell.split(",")] if args.supercell else None
            kw: dict[str, Any] = {
                "project": args.project, "node": args.node, "ppn": args.ppn,
                "task_id": args.task, "auto_submit": args.auto_submit,
            }
            if args.kind == "defect_formation":
                kw.update({
                    "poscar_path": args.poscar, "species": args.species,
                    "substitute_with": args.substitute_with, "supercell": sc,
                    "max_sites": args.max_sites, "ref_poscar_path": args.ref_poscar,
                    "run_id": args.run, "mlip_engine": args.mlip_engine,
                    "mlip_top_k": args.mlip_top_k, "mlip_fmax": args.mlip_fmax,
                    "mlip_steps": args.mlip_steps, "mlip_python": args.mlip_python,
                    "branch_mlip_preopt": args.branch_mlip_preopt,
                })
            elif args.kind == "adsorption_sites":
                kw.update({
                    "slab_poscar_path": args.poscar, "adsorbate": args.adsorbate,
                    "adsorbate_poscar_path": args.adsorbate_poscar, "height_A": args.height,
                    "max_sites": args.max_sites or 8, "run_id": args.run,
                    "mlip_engine": args.mlip_engine, "mlip_top_k": args.mlip_top_k,
                    "mlip_fmax": args.mlip_fmax, "mlip_steps": args.mlip_steps,
                    "mlip_python": args.mlip_python,
                })
            elif args.kind == "dos_band":
                dk = [int(x) for x in args.dos_kgrid.split(",")] if args.dos_kgrid else None
                kw.update({
                    "poscar_path": args.poscar, "dos_kpoints_grid": dk,
                    "nedos": args.nedos, "skip_relax": args.skip_relax,
                    "run_id": args.run, "mlip_preopt": args.branch_mlip_preopt,
                })
            elif args.kind == "aimd_arrhenius":
                ts = [float(x) for x in args.temps.split(",")] if args.temps else None
                kw.update({
                    "poscar_path": args.poscar, "temps": ts, "steps": args.steps,
                    "potim": args.potim, "ensemble": args.ensemble,
                    "supercell": sc, "mobile_species": args.mobile_species,
                    "melt_temp_K": args.melt_temp, "melt_steps": args.melt_steps,
                    "quench_steps": args.quench_steps, "equil_steps": args.equil_steps,
                    "run_id": args.run,
                })
            elif args.kind == "convergence_test":
                encs = [int(x) for x in args.encuts.split(",")] if args.encuts else None
                kgs = [[int(n) for n in g.lower().split("x")] for g in args.kgrids.split(",")] if args.kgrids else None
                kw.update({"poscar_path": args.poscar, "encuts": encs, "kgrids": kgs})
            elif args.kind == "neb_barrier":
                if not args.final_poscar:
                    _emit({"ok": False, "error": "neb_barrier 配方需要 --final-poscar"})
                    return 2
                kw.update({
                    "poscar_path": args.poscar, "final_poscar_path": args.final_poscar,
                    "images": args.neb_images, "method": args.neb_method, "run_id": args.run,
                })
            compiled = compile_recipe(args.kind, **kw)
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if args.kind == "convergence_test":
                out_p.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                _emit({
                    "ok": compiled["ok"], "recipe": "convergence_test", "out": str(out_p.resolve()),
                    "count": compiled["count"],
                    "points": [{"tag": x["tag"], "contract_hash": x["contract_hash"], "ok": x["ok"]} for x in compiled["specs"]],
                })
            else:
                out_p.write_text(json.dumps(compiled["spec"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                val = compiled["validation"]
                _emit({
                    "ok": compiled["ok"], "recipe": args.kind, "out": str(out_p.resolve()),
                    "contract_hash": val["contract_hash"],
                    "branch_count": len(compiled["spec"]["branches"]),
                    "equation_count": len(compiled["spec"].get("equations") or {}),
                    "errors": val["errors"], "warnings": val["warnings"],
                    "mlip_selected": (compiled.get("mlip_screen") or {}).get("selected_count"),
                })
            return 0 if compiled["ok"] else 2

        if args.cmd == "dashboard":
            try:
                from .dashboard import write_dashboard_html
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.dashboard import write_dashboard_html
            res = write_dashboard_html(
                project=args.project, out_path=args.out, embed_images=(not args.no_embed_images),
            )
            _emit(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "analyze-diffusion":
            try:
                from .diffusion import analyze_aimd_diffusion
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.diffusion import analyze_aimd_diffusion
            fw_parts = [float(x) for x in str(args.fit_window).split(",")]
            res = analyze_aimd_diffusion(
                args.xdatcars,
                species=args.species,
                timestep_fs=float(args.potim),
                temp_K=float(args.temp),
                dim=int(args.dim),
                fit_window=(fw_parts[0], fw_parts[1]),
                carrier_charge=args.carrier_charge,
                out_dir=args.out_dir,
            )
            _emit({"ok": True, **res})
            return 0

        if args.cmd == "run-convergence":
            try:
                from .convergence import run_convergence_suite
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.convergence import run_convergence_suite
            res = run_convergence_suite(
                args.bundle, simulate=bool(args.simulate),
                tol_mev_per_atom=float(args.tol_mev_per_atom),
                poll_interval=float(args.poll_interval),
                max_wall_seconds=float(args.max_wall_seconds),
                out_dir=args.out_dir,
            )
            compact = {k: v for k, v in res.items() if k not in ("encut_convergence", "kpoints_convergence")}
            for key in ("encut_convergence", "kpoints_convergence"):
                ev_obj = res.get(key)
                compact[key] = None if not ev_obj else {
                    k2: ev_obj.get(k2) for k2 in ("count", "converged", "recommended_tag", "recommended", "reference_tag")
                }
            _emit(compact)
            return 0 if res.get("status") in ("done", "paused_gate") else 3

        if args.cmd == "export-bundle":
            try:
                from .bundle import export_reproducibility_bundle
            except ImportError:  # pragma: no cover
                from matcalc.agent_core.bundle import export_reproducibility_bundle
            res = export_reproducibility_bundle(args.project, args.run, task_id=args.task, out_dir=args.out_dir)
            _emit(res)
            return 0 if res.get("ok") else 2

        _emit({"ok": False, "error": f"未知命令 {args.cmd}"})
        return 2
    except SpecValidationError as e:
        _emit({"ok": False, "error": str(e), "errors": e.errors})
        return 2
    except Exception as e:  # noqa: BLE001 —— CLI 边界统一 JSON 报错，栈打到 stderr 供调试
        traceback_str = ""
        try:
            import traceback
            traceback_str = traceback.format_exc()
            sys.stderr.write(traceback_str)
        except Exception:  # noqa: BLE001
            pass
        _emit({"ok": False, "error": f"{type(e).__name__}: {e}", "traceback": traceback_str[-1500:]})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
