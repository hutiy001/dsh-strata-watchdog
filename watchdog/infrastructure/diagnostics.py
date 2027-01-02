# -*- coding: utf-8 -*-
"""watchdog.infrastructure.diagnostics — 跨模块追踪用诊断上下文（规范 §14 末条）。

§14 要求：「诊断信息包含组件、operation_id、revision、状态转换原因和关联
request_id，便于跨模块追踪。」本模块把这五个字段固化成一个**诊断字典**，
任何模块都可以往里塞自己的业务字段，合并后仍能看出「谁在什么 revision、
因为什么原因、替哪个 request 做的」。

设计要点：

- **不可变快照风格**：诊断字典是普通 dict（便于直接并入日志行），
  但字段集合由 `operation()` 统一生成，调用方不会漏字段。
- **脱敏在两个层面**：`operation()` 对传入的额外字段值做脱敏；
  `redact()` 单独提供，供日志/异常文本使用。
- **`child()`** 派生子组件诊断器（组件名不同、其余口径一致），
  用于「谁调用了谁」的链路追踪。

脱敏覆盖：`sk-…` 形式的 API Key、`Bearer <token>` 形式的鉴权头、
以及长十六进制串（≥32 位，常见于哈希/摘要 —— 保留前 8 位便于关联，
其余打码）。

只依赖 Python 3.12 标准库（ADR-012）。
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = [
    "Diagnostics",
    "merge_diagnostics",
    "redact_text",
]

#: `sk-` 开头的密钥（OpenAI/Anthropic 风格）
_SK_RE = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")

#: `Bearer xxx` / `Authorization: xxx` 形式
_BEARER_RE = re.compile(r"(?i)\b(bearer|authorization|basic)\s+([A-Za-z0-9._\-+/=]{6,})")

#: 长十六进制串（哈希/摘要/密钥）
_HEX_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32,}(?![0-9A-Fa-f])")

_MASK = "***"


def redact_text(text: str) -> str:
    """脱敏任意文本：`sk-…`、`Bearer xxx`、长十六进制串。"""
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else str(text)

    def _sk(match: "re.Match[str]") -> str:
        return "%s%s" % (match.group(0)[:3], _MASK)

    def _bearer(match: "re.Match[str]") -> str:
        return "%s %s" % (match.group(1), _MASK)

    def _hex(match: "re.Match[str]") -> str:
        body = match.group(0)
        return "%s%s" % (body[:8], _MASK)

    out = _SK_RE.sub(_sk, text)
    out = _BEARER_RE.sub(_bearer, out)
    out = _HEX_RE.sub(_hex, out)
    return out


class Diagnostics:
    """诊断上下文生成器（组件维度的轻量工厂）。"""

    def __init__(self, component: str, *, clock: Callable[[], float] = time.time):
        self.component = str(component or "unknown")
        self._clock = clock

    # ------------------------------------------------------------ id

    def new_operation_id(self) -> str:
        """新的 operation_id（uuid4 hex）。"""
        return uuid.uuid4().hex

    def child(self, component: str) -> "Diagnostics":
        """派生一个组件名不同的子诊断器（口径一致，链路可追）。"""
        return Diagnostics(str(component or "unknown"), clock=self._clock)

    # ------------------------------------------------------------ 脱敏

    def redact(self, text: str) -> str:
        """脱敏文本（见模块 docstring）。"""
        return redact_text(text)

    # ------------------------------------------------------------ 诊断字典

    def operation(self, operation_id: str, *, revision: Optional[int] = None,
                  request_id: Optional[str] = None, reason: Optional[str] = None,
                  **extra: Any) -> Dict[str, Any]:
        """构造一条诊断字典（可直接并入日志行）。

        固定字段：`component` / `operation_id` / `revision` / `reason` /
        `request_id` / `ts`；其余 `**extra` 作为业务字段附加（值自动脱敏）。
        """
        diag: Dict[str, Any] = {
            "component": self.component,
            "operation_id": str(operation_id or ""),
            "revision": revision,
            "reason": self.redact(reason) if isinstance(reason, str) else reason,
            "request_id": str(request_id) if request_id is not None else None,
            "ts": float(self._clock()),
        }
        for key, value in extra.items():
            diag[key] = self._redact_value(value)
        return diag

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {k: self._redact_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact_value(v) for v in value]
        return value

    # ------------------------------------------------------------ 合并

    def merge(self, *dicts: Dict[str, Any]) -> Dict[str, Any]:
        """合并多个诊断字典（见模块级 `merge_diagnostics`）。"""
        return merge_diagnostics(*dicts)


def merge_diagnostics(*dicts: Dict[str, Any]) -> Dict[str, Any]:
    """合并多个诊断字典。

    后出现的字典**覆盖**同名字段；被覆盖的字段记入结果里的 `conflicts`
    列表（`{"key", "previous", "value"}`），便于审计「同一字段为何有两说」。
    合并结果不含 `conflicts` 键时自动补一个空列表。
    """
    merged: Dict[str, Any] = {}
    conflicts: List[Dict[str, Any]] = []

    for item in dicts:
        if not item:
            continue
        if not isinstance(item, dict):
            raise TypeError("诊断字典必须是 dict（实际 %s）" % type(item).__name__)
        for key, value in item.items():
            if key == "conflicts":
                existing = conflicts
                extra = value if isinstance(value, list) else [value]
                for item_conflict in extra:
                    if isinstance(item_conflict, dict):
                        existing.append(dict(item_conflict))
                continue
            if key in merged and merged[key] != value:
                conflicts.append({"key": key, "previous": merged[key], "value": value})
            merged[key] = value

    merged["conflicts"] = conflicts
    return merged
