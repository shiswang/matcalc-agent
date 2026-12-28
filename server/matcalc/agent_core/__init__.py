"""MatCalcAgent AgentCore — 契约-证据双闭环自主计算内核。

不在 server/main.py 注册 MCP 工具（保持 63 工具契约锁）；通过 Python 导入或
`python scripts/agent_core.py` 使用。设计文档见 docs/agent_core_design.md。
"""
from .bundle import export_reproducibility_bundle
from .contract import (
    MP_POTCAR_MAP,
    MP_R2SCAN_POTCAR_MAP,
    MP_STAGE_RECIPROCAL_DENSITY,
    MP_U_VALUES,
    ProtocolContract,
)
from .convergence import run_convergence_suite
from .dashboard import collect_dashboard_data, render_dashboard_html, write_dashboard_html
from .diffusion import analyze_aimd_diffusion, fit_arrhenius_campaign
from .engine import Engine, SpecValidationError, validate_spec_dict
from .mlip import mlip_info, relax_structures, screen_candidates
from .recipes import compile_recipe

__all__ = [
    "ProtocolContract", "MP_POTCAR_MAP", "MP_R2SCAN_POTCAR_MAP",
    "MP_STAGE_RECIPROCAL_DENSITY", "MP_U_VALUES",
    "Engine", "SpecValidationError", "validate_spec_dict",
    "mlip_info", "relax_structures", "screen_candidates", "compile_recipe",
    "collect_dashboard_data", "render_dashboard_html", "write_dashboard_html",
    "analyze_aimd_diffusion", "fit_arrhenius_campaign",
    "run_convergence_suite", "export_reproducibility_bundle",
]
