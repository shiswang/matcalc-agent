"""项目内内容寻址结果缓存（位于 outputs/<project>/agent_core_cache.json）。

只缓存已通过协议与收敛审计的结果；命中时必须复核 OUTCAR 文件存在且 sha256 不变。
只作执行加速索引，绝不是科研真相（真相仍是磁盘上的 OUTCAR 与账本回执）。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Optional

try:
    from .ledger import _atomic_write_json, file_lock, outputs_root
except ImportError:  # pragma: no cover
    from matcalc.agent_core.ledger import _atomic_write_json, file_lock, outputs_root

import json
import time
import uuid
import contextlib


@contextlib.contextmanager
def _locked(path: Path, timeout: float = 10.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    with file_lock(path.with_name(path.name + ".lock"), token, timeout=timeout):
        yield


def cache_key(contract_hash: str, stage: str, want_static: bool, poscar_sha256: str,
              simulated: bool = False) -> str:
    ns = "sim" if simulated else "real"
    raw = f"{ns}|{contract_hash}|{stage}|{int(bool(want_static))}|{poscar_sha256}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class CacheIndex:
    def __init__(self, project: str):
        self.project = project
        self.path = outputs_root() / project / "agent_core_cache.json"

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": 1, "entries": {}}
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d.get("entries"), dict):
                return {"version": 1, "entries": {}}
            return d
        except (OSError, ValueError):
            return {"version": 1, "entries": {}}

    def get(self, key: str) -> Optional[dict[str, Any]]:
        with _locked(self.path):
            return self._load_unlocked()["entries"].get(key)

    def put(self, key: str, record: dict[str, Any]) -> None:
        with _locked(self.path):
            d = self._load_unlocked()
            d["entries"].setdefault(key, {**record, "cached_at": time.time()})
            _atomic_write_json(self.path, d)
