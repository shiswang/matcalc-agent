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

    dc = sub.add_parser("doctor", help="只读集群体检：检查 SSH/base64 通道、时钟偏差、VASP、赝势库与调度器")
    dc.add_argument("--node", required=True, help="clusters.json 中的节点别名，如 bkzhang / master")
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
