"""AgentCore 目录布局 v2：本地与远程镜像、任务家（task）与测试批次（run）组织。

设计要点（直接针对「同一任务重复测试把目录弄乱」）：
- 一个科研问题一个稳定「任务家」：outputs/<project>/tasks/<task_id>/
- 该任务的每次测试/重测是顺序编号的批次：runs/r001, r002, ...（也可显式指定 run_id 如 v_base）；
- 指针文件 CURRENT.json / task.json 记录 current_run 与 latest_verified_run：
  不用 Windows 需要管理员权限的符号链接，任何机器都能一眼看到最新一次和最近通过的一次；
- run 根目录只放账本/元数据/报告 + 唯一工作子目录 work/（分支在 work/<branch>/a<N> 下）；
- 本地与远程相对路径**完全镜像**：
    本地：<outputs>/<project>/tasks/<task_id>/runs/<run_id>/work/<branch>/a<N>
    远程：<remote_base>/<project>/tasks/<task_id>/runs/<run_id>/work/<branch>/a<N>
- v1 旧布局（outputs/<project>/agent_runs/<run_id>）**只读兼容不搬动**，新老并存零破坏。

本模块是最底层模块：不顶层 import ledger/engine（避免循环依赖）。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from .. import common as _common
except ImportError:  # pragma: no cover
    from matcalc import common as _common

_SAFE_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,95}$")
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}

DEFAULT_REMOTE_SUBROOT = "matcalc_agent"


def _safe_component(name: str, label: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{label} 不能为空")
    s = name.strip()
    if not _SAFE_RE.match(s) or s.endswith(".") or s.upper() in _WIN_RESERVED:
        raise ValueError(f"{label} 仅允许 ASCII 字母数字/下划线/连字符/点（字母数字或_-开头，非保留名）: {name!r}")
    return s


safe_component = _safe_component


def outputs_root() -> Path:
    return Path(os.environ.get("MATCALC_OUTPUTS_DIR") or _common.OUTPUTS_DIR)


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def _task_lock(project: str, task_id: str, timeout: float = 15.0):
    from .ledger import file_lock  # 惰性导入避免模块加载环
    lock_p = task_dir(project, task_id) / "task.lock"
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_p, timeout=timeout):
        yield


# ─────────────────── 本地目录 ───────────────────

def tasks_root(project: str) -> Path:
    return outputs_root() / safe_component(project, "project") / "tasks"


def task_dir(project: str, task_id: str) -> Path:
    return tasks_root(project) / safe_component(task_id, "task_id")


def v2_run_dir(project: str, task_id: str, run_id: str) -> Path:
    return task_dir(project, task_id) / "runs" / safe_component(run_id, "run_id")


def legacy_run_dir(project: str, run_id: str) -> Path:
    return outputs_root() / safe_component(project, "project") / "agent_runs" / safe_component(run_id, "run_id")


def local_branch_rel(project: str, task_id: str, run_id: str, branch_id: str,
                     attempt: Optional[int] = None) -> str:
    """相对于本地 <outputs>/<project>/（或远程对应 project 根）的镜像相对路径。"""
    _ = project  # project 已是外层根目录名，不在相对路径内重复
    rel = f"tasks/{safe_component(task_id, 'task_id')}/runs/{safe_component(run_id, 'run_id')}/work/{safe_component(branch_id, 'branch_id')}"
    if attempt is not None:
        rel += f"/a{int(attempt)}"
    return rel


def _index_path(project: str) -> Path:
    return outputs_root() / safe_component(project, "project") / ".agent_runs_index.json"


def register_run_index(project: str, task_id: str, run_id: str) -> None:
    """写入 run → 目录的加速索引（仅缓存非真相；原子替换，读取方必验证 ledger.json 存在）。"""
    rel = f"tasks/{task_id}/runs/{run_id}"
    try:
        p = _index_path(project)
        data = {"version": 1, "runs": {}}
        if p.is_file():
            try:
                with open(p, encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict) and isinstance(old.get("runs"), dict):
                    data = old
            except (OSError, ValueError):
                pass
        data["runs"][run_id] = {"task_id": task_id, "rel": rel, "updated_at": time.time()}
        _atomic_write_json(p, data)
    except Exception:  # noqa: BLE001 —— 索引失败不影响运行，resolve_run_dir 有目录扫描兜底
        pass


def unregister_run_index(project: str, run_id: str) -> None:
    try:
        p = _index_path(project)
        if not p.is_file():
            return
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("runs"), dict) and run_id in data["runs"]:
            data["runs"].pop(run_id, None)
            _atomic_write_json(p, data)
    except Exception:  # noqa: BLE001
        pass


def is_v2_run_dir(p: Path) -> bool:
    return p.parent.name == "runs" and p.parent.parent.parent.name == "tasks"


def resolve_run_dir(project: str, run_id: str, task_id: Optional[str] = None) -> Path:
    """纯只读解析 run 目录（绝不写文件）。优先 task_id 直给 → 索引（验真）→ v1 路径 → 有界扫描。"""
    project = safe_component(project, "project")
    run_id = safe_component(run_id, "run_id")
    if task_id:
        return v2_run_dir(project, task_id, run_id)

    base = outputs_root() / project
    # 1. 加速索引（必须 ledger.json 真实存在才采信）
    ip = _index_path(project)
    if ip.is_file():
        try:
            with open(ip, encoding="utf-8") as f:
                ent = (json.load(f).get("runs") or {}).get(run_id)
            if ent and ent.get("rel"):
                rel = str(ent["rel"])
                # 防索引被篡改指向项目外：必须是 tasks/<task>/runs/<run_id> 或 agent_runs/<run_id>
                parts = rel.replace("\\", "/").split("/")
                if (len(parts) == 4 and parts[0] == "tasks" and parts[2] == "runs" and parts[3] == run_id) or (
                    len(parts) == 2 and parts[0] == "agent_runs" and parts[1] == run_id
                ):
                    cand = base / rel
                    if (cand / "ledger.json").is_file():
                        return cand
        except (OSError, ValueError):
            pass

    # 2. v1 老布局原位读取
    legacy = legacy_run_dir(project, run_id)
    if (legacy / "ledger.json").is_file():
        return legacy

    # 3. 有界扫描 tasks/*/runs/<run_id>/ledger.json
    tr = tasks_root(project)
    if tr.is_dir():
        try:
            for td in sorted(tr.iterdir()):
                if not td.is_dir():
                    continue
                cand = td / "runs" / run_id
                if (cand / "ledger.json").is_file():
                    return cand
        except OSError:
            pass

    # 4. 未落盘的裸 RunLedger（无 task_id 直接 create 的老用法）默认落 v1 路径以保持兼容
    return legacy


# ─────────────────── 远程目录（与本地镜像） ───────────────────

def remote_base_root(node_cfg: dict[str, Any]) -> str:
    if node_cfg.get("agent_remote_root"):
        return str(node_cfg["agent_remote_root"]).rstrip("/")
    workroot = str(node_cfg.get("workroot") or "~/matcalc").rstrip("/")
    return f"{workroot}/{DEFAULT_REMOTE_SUBROOT}"


def remote_run_dir(base_root: str, project: str, task_id: str, run_id: Optional[str] = None) -> str:
    base = str(base_root).rstrip("/")
    p = safe_component(project, "project")
    t = safe_component(task_id, "task_id")
    root = f"{base}/{p}/tasks/{t}"
    if run_id is None:
        return root
    return f"{root}/runs/{safe_component(run_id, 'run_id')}"


def remote_branch_dir(base_root: str, project: str, task_id: str, run_id: str,
                      branch_id: str, attempt: Optional[int] = None) -> str:
    rdir = remote_run_dir(base_root, project, task_id, run_id)
    s = f"{rdir}/work/{safe_component(branch_id, 'branch_id')}"
    if attempt is not None:
        s += f"/a{int(attempt)}"
    return s


# ─────────────────── 任务元数据与 CURRENT 指针 ───────────────────

def read_task_meta(project: str, task_id: str) -> dict[str, Any]:
    p = task_dir(project, task_id) / "task.json"
    if p.is_file():
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {}


def read_current_pointers(project: str, task_id: str) -> dict[str, Any]:
    p = task_dir(project, task_id) / "CURRENT.json"
    if p.is_file():
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {}


def allocate_run(project: str, task_id: str, run_id: Optional[str] = None,
                 label: Optional[str] = None, title: Optional[str] = None) -> tuple[str, int, str]:
    """在任务锁内原子分配 run_id（未指定则顺序 r001/r002...），更新 task.json 与 CURRENT.json。

    返回 (run_id, seq_or_0, task_id)。
    """
    project = safe_component(project, "project")
    task_id = safe_component(task_id, "task_id")
    now = time.time()
    with _task_lock(project, task_id):
        tdir = task_dir(project, task_id)
        meta = read_task_meta(project, task_id)
        if not meta:
            meta = {
                "task_id": task_id, "project": project, "title": title or task_id,
                "created_at": now, "next_run_seq": 1, "runs": [],
            }
        if title:
            meta["title"] = title
        runs_meta = meta.setdefault("runs", [])
        next_seq = max(1, int(meta.get("next_run_seq", 1)))

        if run_id:
            rid = safe_component(run_id, "run_id")
            m = re.fullmatch(r"r(\d+)", rid)
            if m:
                next_seq = max(next_seq, int(m.group(1)) + 1)
            if not any(r.get("run_id") == rid for r in runs_meta):
                runs_meta.append({"run_id": rid, "label": label or "", "created_at": now})
                seq_out = int(m.group(1)) if m else 0
            else:
                seq_out = 0
        else:
            while True:
                rid = f"r{next_seq:03d}"
                seq_out = next_seq
                cand_exists = (tdir / "runs" / rid / "ledger.json").is_file()
                known = any(r.get("run_id") == rid for r in runs_meta)
                if not cand_exists and not known:
                    break
                next_seq += 1
            next_seq += 1
            runs_meta.append({"run_id": rid, "label": label or "", "created_at": now})

        meta["next_run_seq"] = next_seq
        meta["updated_at"] = now
        _atomic_write_json(tdir / "task.json", meta)

        cur = read_current_pointers(project, task_id)
        cur_out = {
            "current_run": rid,
            "latest_verified_run": cur.get("latest_verified_run"),
            "updated_at": now,
        }
        _atomic_write_json(tdir / "CURRENT.json", cur_out)

    register_run_index(project, task_id, rid)
    return rid, seq_out, task_id


def update_current_pointers(project: str, task_id: str,
                            current_run: Optional[str] = None,
                            latest_verified_run: Optional[str] = None) -> None:
    with _task_lock(project, task_id):
        tdir = task_dir(project, task_id)
        cur = read_current_pointers(project, task_id)
        if current_run is not None:
            cur["current_run"] = current_run
        if latest_verified_run is not None:
            cur["latest_verified_run"] = latest_verified_run
        cur["updated_at"] = time.time()
        _atomic_write_json(tdir / "CURRENT.json", cur)
