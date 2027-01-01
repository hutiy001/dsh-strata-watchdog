# -*- coding: utf-8 -*-
"""watchdog.context.quality — 摘要质量门禁（规范 §10.3，ADR-008）。

「摘要质量采用**确定性检查为基础**，语义评价仅作补充」——本模块全部是确定性检查，
不调模型、不猜语义：

1. **六段结构**：`【任务目标】【未了请求】【硬约束】【已完成】【当前进度】【下一步】`
   标题必须原样出现且顺序一致（V1 P5 门禁口径）。
2. **会话结构合法**：role ∈ {system,user,assistant,tool}；system 只能出现在第 0 条
   （Qwen 系 chat template 会 `raise_exception('System message must be at the beginning.')`）。
3. **tool_calls / tool results 配对**：每个 tool_call 必须有对应 tool 结果。
4. **保护项仍在**：system prompt、最初任务目标、最近对话必须在压缩后的消息里还在。
5. **关键数值不丢**：原文里的数字在摘要中缺失 → 只记 warning（数值可能已被改写，
   语义判定需要模型，违反「确定性为基础」），不直接判失败。

门禁失败 ⇒ 事务 ABORTED，保留原会话（§10.2 末条）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .token import message_full_text, message_signature, message_text

#: 六段交接文档标题（顺序必须与 prompt 一致）
COMPACT_SECTIONS: Tuple[str, ...] = ("任务目标", "未了请求", "硬约束", "已完成", "当前进度", "下一步")

VALID_ROLES = frozenset({"system", "user", "assistant", "tool"})

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")

__all__ = [
    "COMPACT_SECTIONS",
    "VALID_ROLES",
    "QualityResult",
    "check_sections",
    "check_structure",
    "check_tool_pairing",
    "check_protection",
    "extract_key_numbers",
    "missing_key_numbers",
    "evaluate",
]


@dataclass
class QualityResult:
    """门禁结论。`ok=False` ⇒ 事务 ABORTED（保留原会话）。"""

    ok: bool = True
    failures: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    degraded: bool = False
    checked: List[str] = field(default_factory=list)

    def fail(self, reason: str) -> "QualityResult":
        self.ok = False
        self.failures.append(reason)
        return self

    def warn(self, reason: str) -> "QualityResult":
        self.warnings.append(reason)
        return self

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "failures": list(self.failures),
            "warnings": list(self.warnings),
            "degraded": self.degraded,
            "checked": list(self.checked),
        }


def check_sections(summary: str, sections: Sequence[str] = COMPACT_SECTIONS) -> QualityResult:
    """六段标题必须原样出现且顺序一致。"""
    result = QualityResult()
    result.checked.append("sections")
    text = summary or ""
    position = -1
    for title in sections:
        idx = text.find("【%s】" % title)
        if idx < 0:
            result.fail("缺少摘要段落标题：%s" % title)
            continue
        if idx <= position:
            result.fail("摘要段落顺序不对：%s" % title)
        position = idx
    return result


def check_structure(messages: Sequence[Dict[str, Any]]) -> QualityResult:
    """消息角色与结构合法性。"""
    result = QualityResult()
    result.checked.append("structure")
    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            result.fail("第 %d 条消息不是对象" % index)
            continue
        role = message.get("role")
        if role not in VALID_ROLES:
            result.fail("第 %d 条消息角色非法：%r" % (index, role))
        if role == "system" and index != 0:
            result.fail("第 %d 条出现 system 消息（模板只认第 0 条）" % index)
    return result


def check_tool_pairing(messages: Sequence[Dict[str, Any]]) -> QualityResult:
    """tool_calls 与 tool results 必须配对。"""
    result = QualityResult()
    result.checked.append("tool_pairing")
    pending: Dict[str, int] = {}
    answered: set = set()
    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            for call in (message.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                call_id = str(call.get("id") or "")
                if not call_id:
                    continue
                pending[call_id] = index
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id:
                answered.add(call_id)
    for call_id, index in pending.items():
        if call_id not in answered:
            result.fail("第 %d 条的 tool_call %s 没有对应结果" % (index, call_id))
    return result


def check_protection(messages: Sequence[Dict[str, Any]],
                     protected: Optional[Iterable[Dict[str, Any]]] = None) -> QualityResult:
    """保护项（system / 最初任务目标 / 最近对话）必须仍在压缩后的消息里。"""
    result = QualityResult()
    result.checked.append("protection")
    entries = list(protected or [])
    if not entries:
        return result
    haystack = "\n".join(message_full_text(m) for m in (messages or []) if isinstance(m, dict))
    for entry in entries:
        text = str((entry or {}).get("text") or "")
        if not text.strip():
            continue
        if text not in haystack:
            result.fail("保护项丢失：%s" % (entry or {}).get("kind", "unknown"))
    return result


def extract_key_numbers(text: str, limit: int = 200) -> List[str]:
    """抽取关键数值（去重、保序）。"""
    out: List[str] = []
    seen = set()
    for match in _NUMBER_RE.findall(text or ""):
        if match in seen:
            continue
        seen.add(match)
        out.append(match)
        if len(out) >= limit:
            break
    return out


def missing_key_numbers(summary: str, source_text: str) -> List[str]:
    """原文里出现、摘要里没有的数值（仅作 warning 依据）。"""
    summary_numbers = set(extract_key_numbers(summary or "", limit=100000))
    missing = []
    for number in extract_key_numbers(source_text or "", limit=100000):
        if number not in summary_numbers:
            missing.append(number)
    return missing


def evaluate(summary: str,
             messages: Sequence[Dict[str, Any]],
             source_messages: Optional[Sequence[Dict[str, Any]]] = None,
             protected: Optional[Iterable[Dict[str, Any]]] = None,
             *,
             method: str = "summarize",
             require_sections: bool = True,
             source_text: str = "") -> QualityResult:
    """总门禁。`method` 为确定性兜底（trim/fallback）时六段结构只作 warning。

    六段结构门禁只适用于「**单份交接文档**」摘要（滚动摘要路径，prompt =
    `COMPACT_PROMPT`）。历史块折叠路径（method 以 `blocks` 开头）产出的是
    **逐段交接摘要**，按设计不含六段标题（V1 `compact_blocks` 同口径），
    因此该路径下六段缺失只记 warning，不判失败——否则块模式永远 ABORTED。
    """
    result = QualityResult()
    result.checked.append("method:%s" % method)
    deterministic = method in ("trim", "fallback", "none", "")
    section_exempt = deterministic or str(method).startswith("blocks")

    if require_sections:
        section_result = check_sections(summary or "")
        if section_exempt:
            for reason in section_result.failures:
                result.warn(reason)
        else:
            for reason in section_result.failures:
                result.fail(reason)

    for checker in (check_structure, check_tool_pairing):
        sub = checker(messages or [])
        for reason in sub.failures:
            result.fail(reason)
        for reason in sub.warnings:
            result.warn(reason)

    protection = check_protection(messages or [], protected)
    for reason in protection.failures:
        result.fail(reason)

    if source_text:
        missing = missing_key_numbers(summary or "", source_text)
        if missing:
            result.warn("摘要未包含原文数值：%s" % ", ".join(missing[:8]))

    if deterministic:
        result.degraded = True
    return result
