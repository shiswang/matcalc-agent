"""任务与重复测试批次的目录治理：只读清单、只读清理计划、可逆回收站与远端瘦身。

治理原则：
- 概览 `list_tasks` / `list_runs` 与计划 `plan_cleanup` **100% 只读**（不创建锁文件、不写索引）；
- 清理执行 `apply_cleanup` **当场重新校验**保护条件（不信过期计划）：
  永不清理 current、latest_verified、pinned、keep_last 内、未满最小年龄、或本地账本含未终结分支的运行；
- 远端动作前还要用 backend.poll_jobs 实时查调度器队列：只要还有活跃作业一律不动；
- 本地与远程「删除」默认都是 **mv 到回收站（trash）**，可人工恢复，绝不直接 `rm -rf` 目录；
- 回收站放在 outputs/<project>/agent_trash/（在 tasks/ 之外），清理后 tasks 目录立刻清爽且不丢证据。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional

try:
    from .layout import (
        legacy_run_dir,
        outputs_root,
        read_current_pointers,
        read_task_meta,
        task_dir,
        tasks_root,
        unregister_run_index,
    )
    from .ledger import RunLedger
except ImportError:  # pragma: no cover
    from matcalc.agent_core.layout import (
        legacy_run_dir,
        outputs_root,
        read_current_pointers,
        read_task_meta,
        task_dir,
        tasks_root,
        unregister_run_index,
    )
    from matcalc.agent_core.ledger import RunLedger

TERMINAL_BRANCH_STATUSES = {"verified", "reused", "failed_terminal"}
_HEAVY_NAMES = ("WAVECAR", "CHGCAR")


def _dir_size_mb(p: Path) -> float:
    total = 0
    if not p.exists():
        return 0.0
    try:
        for root, _dirs, files in os.walk(p):
            for fn in files:
                try:
                    total += (Path(root) / fn).stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return round(total / (1024 * 1024), 3)


def _iter_run_dirs_for_task(project: str, task_id: str) -> list[tuple[str, str | None, Path, str]]:
    """返回 [(run_id, task_id_or_None, dir, layout_str)]。"""
    out: list[tuple[str, str | None, Path, str]] = []
    tdir = task_dir(project, task_id)
    rdir = tdir / "runs"
    if rdir.is_dir():
        for d in sorted(rdir.iterdir()):
            if d.is_dir() and (d / "ledger.json").is_file():
                out.append((d.name, task_id, d, "v2"))
    return out


def _load_run_row(project: str, run_id: str, tid: Optional[str], rpath: Path,
                  layout: str, pointers: dict[str, Any]) -> Optional[dict[str, Any]]:
    try:
        with open(rpath / "ledger.json", encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    branches = st.get("branches") or {}
    b_list = list(branches.values())
    vcount = sum(1 for b in b_list if b.get("status") in ("verified", "reused"))
    has_active = any(b.get("status") not in TERMINAL_BRANCH_STATUSES for b in b_list)
    cur_run = pointers.get("current_run") if tid else None
    lver_run = pointers.get("latest_verified_run") if tid else None

    gvals: dict[str, Any] = {}
    sp = rpath / "summary.json"
    if sp.is_file():
        try:
            s = json.loads(sp.read_text(encoding="utf-8"))
            for k, g in (s.get("groups") or {}).items():
                gvals[k] = g.get("value_eV")
        except (OSError, ValueError):
            pass

    created = float(st.get("created_at") or (rpath.stat().st_mtime if rpath.exists() else 0))
    return {
        "project": project, "task_id": tid, "run_id": run_id,
        "label": st.get("run_label") or "",
        "status": st.get("status", "?"),
        "complete": bool(branches) and vcount == len(b_list),
        "has_active_branches": has_active,
        "branches_total": len(b_list), "branches_verified": vcount,
        "contract_hash": st.get("contract_hash"),
        "created_at": created,
        "size_mb": _dir_size_mb(rpath),
        "is_current": bool(cur_run and cur_run == run_id),
        "is_latest_verified": bool(lver_run and lver_run == run_id),
        "pinned": bool(st.get("pinned", False)),
        "pinned_by_run_json": False,
        "group_values_eV": gvals,
        "path": str(rpath.resolve()),
        "layout": layout,
    }


def _collect_project_runs(project: str, task_id: Optional[str] = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if task_id is not None:
        pointers = read_current_pointers(project, task_id)
        for rid, tid, rpath, layout in _iter_run_dirs_for_task(project, task_id):
            r = _load_run_row(project, rid, tid, rpath, layout, pointers)
            if r:
                rows.append(r)
    else:
        tr = tasks_root(project)
        if tr.is_dir():
            for td in sorted(tr.iterdir()):
                if td.is_dir():
                    tid = td.name
                    pointers = read_current_pointers(project, tid)
                    for rid, t, rpath, layout in _iter_run_dirs_for_task(project, tid):
                        r = _load_run_row(project, rid, t, rpath, layout, pointers)
                        if r:
                            rows.append(r)
        # 同时列出 v1 老目录（不遗漏、不搬动）
        ar = outputs_root() / project / "agent_runs"
        if ar.is_dir():
            for d in sorted(ar.iterdir()):
                if d.is_dir() and (d / "ledger.json").is_file():
                    r = _load_run_row(project, d.name, None, d, "v1", {})
                    if r:
                        rows.append(r)
    rows.sort(key=lambda r: (r.get("created_at") or 0.0, r["run_id"]))
    return rows


def list_tasks(project: str) -> dict[str, Any]:
    """只读列出某项目下全部任务家概况。"""
    out = []
    tr = tasks_root(project)
    if tr.is_dir():
        for td in sorted(tr.iterdir()):
            if not td.is_dir():
                continue
            tid = td.name
            meta = read_task_meta(project, tid)
            pointers = read_current_pointers(project, tid)
            runs = _collect_project_runs(project, tid)
            latest = max(runs, key=lambda r: (r.get("created_at") or 0, r["run_id"]))["run_id"] if runs else None
            out.append({
                "project": project, "task_id": tid, "title": meta.get("title", tid),
                "run_count": len(runs),
                "current_run": pointers.get("current_run") or latest,
                "latest_run": latest,
                "latest_verified_run": pointers.get("latest_verified_run"),
                "total_size_mb": round(sum(r["size_mb"] for r in runs), 3),
                "task_dir": str(td.resolve()),
            })
    return {"ok": True, "project": project, "tasks": out, "task_count": len(out)}


def list_runs(project: str, task_id: Optional[str] = None) -> dict[str, Any]:
    """只读列出某任务（或整个项目）全部测试批次，按时间顺序排列。"""
    rows = _collect_project_runs(project, task_id)
    slim = [
        {k: v for k, v in r.items() if k not in ("pinned_by_run_json",)}
        for r in rows
    ]
    return {"ok": True, "project": project, "task_id": task_id, "runs": slim, "count": len(slim)}


def plan_cleanup(project: str, task_id: Optional[str] = None, keep_last: int = 3,
                 min_age_hours: float = 12.0, mode: str = "trash") -> dict[str, Any]:
    """纯只读生成清理计划（不动任何文件），返回 candidates 与逐条写明原因的 kept 保护名单。"""
    if mode not in ("trash", "vacuum"):
        raise ValueError("mode 须为 trash 或 vacuum")
    now = time.time()
    all_runs = _collect_project_runs(project, task_id)

    # 按任务分组算 keep_last（按 (created_at, run_id) 倒序取前 keep_last 个；keep_last<=0 表示不按数量保留）
    keep_ids_by_group: dict[str, set[str]] = {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in all_runs:
        key = f"{r['task_id'] or '__legacy__'}"
        groups.setdefault(key, []).append(r)
    for key, rs in groups.items():
        newest = sorted(rs, key=lambda r: (r.get("created_at") or 0.0, r["run_id"]), reverse=True)
        n = max(0, int(keep_last))
        keep_ids_by_group[key] = {r["run_id"] for r in newest[:n]} if n > 0 else set()

    candidates: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    row_by_key: dict[tuple[Optional[str], str], dict[str, Any]] = {}
    for r in all_runs:
        row_by_key[(r["task_id"], r["run_id"])] = r
        gkey = f"{r['task_id'] or '__legacy__'}"
        reason = None
        if r["pinned"]:
            reason = "pinned 用户标记保护"
        elif r["is_current"]:
            reason = "current 任务当前指针指向的运行"
        elif r["is_latest_verified"]:
            reason = "latest_verified 最近一次全部核验通过的批次"
        elif r["run_id"] in keep_ids_by_group.get(gkey, set()):
            reason = f"keep_last 最近保留的 {max(0, int(keep_last))} 个批次之一"
        elif r["has_active_branches"]:
            reason = "active 存在未终结分支（本地账本显示仍计划/在跑/待回收）"
        else:
            age_h = (now - float(r.get("created_at") or now)) / 3600.0
            if age_h < float(min_age_hours):
                reason = f"too_new 创建未满 {min_age_hours} 小时（实际 {age_h:.1f}h）"
        if reason:
            kept.append({"run_id": r["run_id"], "task_id": r["task_id"], "reason": reason,
                         "size_mb": r["size_mb"], "status": r["status"]})
        else:
            candidates.append({
                "run_id": r["run_id"], "task_id": r["task_id"], "layout": r["layout"],
                "path": r["path"], "size_mb": r["size_mb"], "created_at": r["created_at"],
                "group_values_eV": r["group_values_eV"],
            })

    # 缓存引用保护：若任一保留批次通过 reused_from / outcar_path 引用了候选批次内的 OUTCAR，则自动保护该来源批次（支持传递保护）
    def _referenced_paths_of(run_path: str) -> list[Path]:
        refs: list[Path] = []
        lp = Path(run_path) / "ledger.json"
        if not lp.is_file():
            return refs
        try:
            st_l = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return refs
        for b in (st_l.get("branches") or {}).values():
            for ev_key in ("verified_evidence", "last_evidence"):
                ev = b.get(ev_key) or {}
                for pk in ("reused_from", "outcar_path"):
                    pv = ev.get(pk)
                    if pv:
                        try:
                            refs.append(Path(str(pv)).resolve())
                        except OSError:
                            pass
        return refs

    scanned_kept: set[tuple[Optional[str], str]] = set()
    while candidates:
        newly_promoted = False
        for krec in list(kept):
            kkey = (krec["task_id"], krec["run_id"])
            if kkey in scanned_kept:
                continue
            scanned_kept.add(kkey)
            krow = row_by_key.get(kkey)
            if not krow:
                continue
            refs = _referenced_paths_of(krow["path"])
            if not refs:
                continue
            still_cands: list[dict[str, Any]] = []
            for c in candidates:
                cpath = Path(c["path"]).resolve()
                if any(cpath == rp or cpath in rp.parents for rp in refs):
                    crow = row_by_key.get((c["task_id"], c["run_id"])) or c
                    kept.append({
                        "run_id": c["run_id"], "task_id": c["task_id"],
                        "reason": f"reused_from 被保留批次 {krec['run_id']} 的缓存复用所引用",
                        "size_mb": c["size_mb"], "status": crow.get("status", "?"),
                    })
                    newly_promoted = True
                else:
                    still_cands.append(c)
            candidates = still_cands
        if not newly_promoted:
            break

    return {
        "ok": True, "dry_run": True, "project": project, "task_id": task_id,
        "mode": mode, "keep_last": keep_last, "min_age_hours": min_age_hours,
        "created_at": now, "candidates": candidates, "kept": kept,
        "candidate_count": len(candidates),
        "total_reclaim_mb": round(sum(c["size_mb"] for c in candidates), 3),
        "note": "只读清理计划：未修改任何文件。执行请用 apply_cleanup 或 CLI cleanup --apply；默认移入回收站可恢复。",
    }


def _remote_run_roots_by_node(st: dict[str, Any]) -> dict[str, tuple[str, list[dict[str, Any]]]]:
    """按实际执跑节点分组提取 (remote_run_root, poll_items)，兼容单 run 跨多集群路由。"""
    default_node = str(st.get("node") or "master")
    by_node: dict[str, list[dict[str, Any]]] = {}
    roots: dict[str, str] = {}
    for bid, b in (st.get("branches") or {}).items():
        rd = b.get("remote_dir")
        if not rd:
            continue
        b_node = str(b.get("node") or default_node)
        by_node.setdefault(b_node, []).append({
            "branch_id": b.get("id", bid), "job_id": b.get("job_id"),
            "remote_dir": rd, "submitted_ts": b.get("submitted_ts"),
        })
        if b_node not in roots and "/work/" in str(rd):
            roots[b_node] = str(rd).rsplit("/work/", 1)[0]
    return {n: (roots[n], items) for n, items in by_node.items() if n in roots}


def apply_cleanup(project: str, plan: dict[str, Any], apply_local: bool = True,
                  apply_remote: bool = False, backend: Any = None,
                  mode: Optional[str] = None) -> dict[str, Any]:
    """执行清理计划：当场重算有效保护集合（交集），绝不清理计划外或已变为受保护的运行。"""
    mode = mode or plan.get("mode", "trash")
    keep_last = int(plan.get("keep_last", 3))
    min_age_h = float(plan.get("min_age_hours", 12.0))
    p_task = plan.get("task_id")

    fresh = plan_cleanup(project, p_task, keep_last=keep_last, min_age_hours=min_age_h, mode=mode)
    fresh_safe_ids = {c["run_id"] for c in fresh["candidates"]}
    req_ids = [c["run_id"] for c in (plan.get("candidates") or [])]

    result: dict[str, Any] = {
        "ok": True, "mode": mode, "project": project,
        "local_moved": [], "local_vacuumed": [], "local_skipped": [],
        "remote_trashed": [], "remote_vacuumed": [], "remote_skipped": [],
        "trash_paths": {},
    }
    now_ts = int(time.time())

    # 重新映射当前受保护的 run_id 集合（live 校验）
    live_runs = {r["run_id"]: r for r in _collect_project_runs(project, p_task)}

    for rid in req_ids:
        if rid not in fresh_safe_ids or rid not in live_runs:
            result["local_skipped"].append({"run_id": rid, "reason": "执行前重检已触发保护条件，跳过"})
            continue
        row = live_runs[rid]
        tid = row["task_id"]
        rdir = Path(row["path"])

        # 账本最后一次快速只读复核
        try:
            st = json.loads((rdir / "ledger.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result["local_skipped"].append({"run_id": rid, "reason": "ledger 不可读，保守跳过"})
            continue
        branches = st.get("branches") or {}
        if st.get("pinned") or any(b.get("status") not in TERMINAL_BRANCH_STATUSES for b in branches.values()):
            result["local_skipped"].append({"run_id": rid, "reason": "执行前复核发现 pinned 或未终结分支"})
            continue

        # 远端处理（若要求）：按分支实际执跑节点逐集群实时查队列，任一节点仍在跑则本地与远端一并保护不动
        remote_groups = _remote_run_roots_by_node(st)
        remote_done_ok = True
        if apply_remote and backend is not None and remote_groups:
            abort_this_run = False
            for n_name, (_rroot, items) in sorted(remote_groups.items()):
                try:
                    pres = backend.poll_jobs(n_name, items) if items else {}
                    poll_err = ""
                except Exception as e:  # noqa: BLE001
                    pres = None
                    poll_err = str(e)
                if pres is None:
                    result["remote_skipped"].append({"run_id": rid, "node": n_name, "reason": f"队列查询失败，保守不动远端与本地: {poll_err}"})
                    result["local_skipped"].append({"run_id": rid, "reason": f"节点 {n_name} 远端状态未能核实，本地一并保留"})
                    abort_this_run = True
                    break
                active_hits = [bid for bid, pr in pres.items() if (pr or {}).get("active")]
                if active_hits:
                    result["remote_skipped"].append({
                        "run_id": rid, "node": n_name,
                        "reason": f"节点 {n_name} 调度器显示仍有活跃作业（分支 {active_hits}），远端绝不清除",
                    })
                    result["local_skipped"].append({"run_id": rid, "reason": "远端作业仍在跑，本地账本一并保留以便追踪"})
                    abort_this_run = True
                    break
            if abort_this_run:
                continue
            all_nodes_ok = True
            for n_name, (remote_root, _items) in sorted(remote_groups.items()):
                try:
                    if mode == "vacuum" and hasattr(backend, "vacuum_remote_run"):
                        ok_r, msg_r = backend.vacuum_remote_run(n_name, remote_root)
                    elif hasattr(backend, "trash_remote_run"):
                        ok_r, msg_r = backend.trash_remote_run(n_name, remote_root)
                    else:
                        ok_r, msg_r = False, "backend 未实现远端清理接口"
                except Exception as e:  # noqa: BLE001
                    ok_r, msg_r = False, str(e)
                if not ok_r:
                    result["remote_skipped"].append({"run_id": rid, "node": n_name, "reason": f"远端清理失败，本地也保留: {msg_r}"})
                    all_nodes_ok = False
                    remote_done_ok = False
            if all_nodes_ok:
                if mode == "vacuum":
                    result["remote_vacuumed"].append(rid)
                else:
                    result["remote_trashed"].append(rid)

        if not remote_done_ok:
            continue

        # 本地处理
        if apply_local:
            if mode == "vacuum":
                for root, _dirs, files in os.walk(rdir / "work" if (rdir / "work").is_dir() else rdir):
                    for fn in files:
                        if fn in _HEAVY_NAMES:
                            try:
                                (Path(root) / fn).unlink()
                            except OSError:
                                pass
                result["local_vacuumed"].append(rid)
            else:
                tname = tid or "legacy_v1"
                trash_dir = outputs_root() / project / "agent_trash" / tname
                trash_dir.mkdir(parents=True, exist_ok=True)
                dest = trash_dir / f"{rid}__{now_ts}"
                seq = 0
                while dest.exists():
                    seq += 1
                    dest = trash_dir / f"{rid}__{now_ts}_{seq}"
                shutil.move(str(rdir), str(dest))
                unregister_run_index(project, rid)
                result["local_moved"].append(rid)
                result["trash_paths"][rid] = str(dest.resolve())
    return result
