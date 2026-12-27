"""RunLedger：持久化事务账本（自动兼容 v2 任务家目录与 v1 agent_runs 目录）。

安全性质：
- 内核级 OS 文件锁（Windows msvcrt.locking / POSIX fcntl.flock）：进程被杀内核立即回收，
  永不 unlink 锁文件；独立 advance.lock 推进互斥（approve 短锁不被阻塞）；
- edit() 锁内读-改-写 + expected_revision CAS + 原子 os.replace + 块内异常回滚；
- 目录布局：v2 为 outputs/<project>/tasks/<task_id>/runs/<run_id>/ledger.json，
  分支在 <run>/work/<branch_id>/；v1 旧账本仍在 agent_runs/<run_id>/ 原位读取。
"""
from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from .layout import (
        _atomic_write_json,
        is_v2_run_dir,
        outputs_root,
        resolve_run_dir,
        safe_component,
    )
    safe_component = safe_component  # 供外部 from .ledger import safe_component 兼容
except ImportError:  # pragma: no cover
    from matcalc.agent_core.layout import (
        _atomic_write_json,
        is_v2_run_dir,
        outputs_root,
        resolve_run_dir,
        safe_component,
    )

_safe_component = safe_component


class RevisionConflictError(RuntimeError):
    def __init__(self, expected: int, observed: int):
        super().__init__(f"revision CAS 失败：期望 {expected}，实际 {observed}")
        self.expected = expected
        self.observed = observed


@contextlib.contextmanager
def file_lock(lock_path: Path, token: str = "", timeout: float = 15.0, stale_after: float = 180.0):
    """OS 级排他锁（内核在进程退出/被杀时自动释放；不删除锁文件本身）。"""
    _ = token, stale_after
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        if os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"0")
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"获取文件锁超时: {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                os.close(fd)
        else:
            os.close(fd)


class RunLedger:
    def __init__(self, project: str, run_id: str, task_id: Optional[str] = None):
        self.project = safe_component(project, "project")
        self.run_id = safe_component(run_id, "run_id")
        self._task_id = safe_component(task_id, "task_id") if task_id else None

    @property
    def dir(self) -> Path:
        return resolve_run_dir(self.project, self.run_id, task_id=self._task_id)

    @property
    def layout_version(self) -> int:
        return 2 if is_v2_run_dir(self.dir) else 1

    @property
    def task_id(self) -> Optional[str]:
        if self._task_id:
            return self._task_id
        if self.layout_version == 2:
            return self.dir.parent.parent.name
        return None

    @property
    def path(self) -> Path:
        return self.dir / "ledger.json"

    @property
    def lock_path(self) -> Path:
        return self.dir / "ledger.json.lock"

    def branch_dir(self, branch_id: str) -> Path:
        bid = _safe_component(branch_id, "branch_id")
        if self.layout_version == 2:
            return self.dir / "work" / bid
        return self.dir / bid

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> dict[str, Any]:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    @contextlib.contextmanager
    def locked(self, timeout: float = 15.0, stale_after: float = 180.0):
        with file_lock(self.lock_path, uuid.uuid4().hex, timeout=timeout, stale_after=stale_after):
            yield

    @contextlib.contextmanager
    def advance_lock(self, timeout: float = 0.0):
        with file_lock(self.dir / "advance.lock", timeout=timeout):
            yield

    @contextlib.contextmanager
    def edit(self, expected_revision: Optional[int] = None, timeout: float = 15.0):
        with self.locked(timeout=timeout):
            st = self.load()
            obs = int(st.get("revision", 0))
            if expected_revision is not None and int(expected_revision) != obs:
                raise RevisionConflictError(int(expected_revision), obs)
            yield st
            st["revision"] = obs + 1
            st["updated_at"] = time.time()
            _atomic_write_json(self.path, st)

    def create(self, initial: dict[str, Any]) -> dict[str, Any]:
        with self.locked():
            if self.path.is_file():
                return self.load()
            st = json.loads(json.dumps(initial, ensure_ascii=False))
            st["revision"] = 1
            st["created_at"] = st.get("created_at") or time.time()
            st["updated_at"] = time.time()
            _atomic_write_json(self.path, st)
            return st
