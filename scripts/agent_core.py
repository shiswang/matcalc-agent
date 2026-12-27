#!/usr/bin/env python
"""AgentCore CLI 启动器（薄封装：仅配 sys.path 与 UTF-8，逻辑在 server/matcalc/agent_core/）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SERVER = str(_REPO / "server")
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

from matcalc.agent_core.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
