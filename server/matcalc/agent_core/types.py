"""共享轻量类型：结构化核验结论 Finding（避免模块间循环依赖）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Finding:
    """一条确定性核验结论。

    severity: "error"（阻断，必须处理）/ "warn"（警告，影响置信度但不必然阻断）/ "info"（提示）。
    code: 机器可读稳定错误码，供策略机做精确分支（绝不靠解析中文 message）。
    """
    severity: str
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_finding(severity: str, code: str, message: str, **detail: Any) -> Finding:
    return Finding(severity=severity, code=code, message=message, detail=detail)


def error_codes(findings: list[Finding]) -> list[str]:
    return [f.code for f in findings if f.severity == "error"]


def warning_codes(findings: list[Finding]) -> list[str]:
    return [f.code for f in findings if f.severity == "warn"]


def has_errors(findings: list[Finding]) -> bool:
    return any(f.severity == "error" for f in findings)
