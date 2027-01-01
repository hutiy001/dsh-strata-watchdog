# -*- coding: utf-8 -*-
"""watchdog.intelligence.goals — 目标锚定 / 目标偏离检测（转发 V1 冻结实现）。

**转发而非复制**：

- ``first_task(msgs, cap)`` 转发 V1 ``_first_task``（取第一条 user 文本，截断
  ``cap`` 字）—— 任务锚点的口径必须与 V1 一致，否则两套护栏会锚到不同的任务；
- ``reinject_goal(msgs, task_text)`` 用 V1 的 ``GOAL_MARK`` 标记 + 与 V1 相同的
  **幂等判据**（最近 4 条消息里已存在同一提醒 ⇒ 不重复插入）。

**目标偏离检测（``detect_goal_drift``）是本模块唯一的新逻辑**，且刻意做成
**确定性**的：只用「首条用户任务」与「最近回答」的字面特征做判断，
**不调用模型**（守夜人链路里不允许再起一次推理去判断有没有跑偏）。它**只返回
信号，不注入** —— 注入与否由护栏服务按配置决定。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ._loader import LegacyBinding, load_legacy

__all__ = [
    "first_task",
    "reinject_goal",
    "detect_goal_drift",
    "goal_mark",
    "last_error",
    "GOAL_REMINDER_SUFFIX",
]

#: V1 目标提醒的后缀（逐字沿用，保证与 V1 护栏注入的提醒一致）。
GOAL_REMINDER_SUFFIX = "\n每轮都要推进它，别绕开。\n"

_LAST_ERROR: Optional[str] = None


def _binding(skill_dir: Optional[str] = None) -> LegacyBinding:
    """旧 ``guardrails`` 绑定（不缓存，见 ``repeat._binding`` 的同口径说明）。"""
    global _LAST_ERROR
    binding = load_legacy("guardrails", skill_dir)
    if binding.error:
        _LAST_ERROR = binding.error
    return binding


def last_error() -> Optional[str]:
    """最近一次降级原因（None = 从未降级）。"""
    return _LAST_ERROR


def goal_mark(skill_dir: Optional[str] = None) -> str:
    """V1 的目标标记常量 ``GOAL_MARK``（旧模块缺失 → 空串）。"""
    binding = _binding(skill_dir)
    value = binding.get("GOAL_MARK")
    return str(value) if value else "【回到最初的任务】"


# --------------------------------------------------------------------- 任务锚点

def first_task(msgs: List[Dict[str, Any]], cap: int = 1600,
               skill_dir: Optional[str] = None) -> str:
    """取本轮最初的任务文本（转发 V1 ``_first_task``）。

    旧模块不可用 → 返回空串（原因记入 ``last_error()``），**不自己重写一套
    「第一条 user 消息」的取法**（V1 还做了归一化，复制即漂移）。
    """
    global _LAST_ERROR
    binding = _binding(skill_dir)
    func = binding.get("_first_task")
    if func is None or not callable(func):
        _LAST_ERROR = binding.error or "旧模块 guardrails 缺少 _first_task 入口"
        return ""
    try:
        return str(func(msgs, cap) or "")
    except Exception as exc:                                   # noqa: BLE001
        _LAST_ERROR = "%s: %s" % (type(exc).__name__, exc)
        return ""


def _message_text(msg: Any) -> str:
    """取消息正文（兼容 content 为 str 或 list 的两种形态）。"""
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def reinject_goal(msgs: List[Dict[str, Any]], task_text: str,
                  skill_dir: Optional[str] = None) -> bool:
    """把目标提醒重新注入对话 → 返回**是否真的插入了**（幂等）。

    幂等判据与 V1 一致：**最近 4 条消息**里已有同一条提醒 ⇒ 不重复插入。
    插入位置与 V1 ``_append_or_insert`` 一致：首条是 system 且 content 非 list
    → 追加到该 system 消息末尾；否则在消息数组头部插入一条 system 消息。

    ``task_text`` 为空 ⇒ 不注入（返回 False）。
    """
    if not isinstance(msgs, list) or not task_text:
        return False

    mark = goal_mark(skill_dir)
    reminder = "%s：本轮任务——%s%s" % (mark, task_text, GOAL_REMINDER_SUFFIX)

    tail = "\n".join(_message_text(m) for m in msgs[-4:])
    if mark and mark in tail:
        return False                          # 已锚定 ⇒ 幂等，不重复插入

    text = "\n\n" + reminder.strip() + "\n"
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" \
            and not isinstance(msgs[0].get("content"), list):
        head = dict(msgs[0])
        head["content"] = _message_text(msgs[0]) + text
        msgs[0] = head
    else:
        msgs.insert(0, {"role": "system", "content": text.strip()})
    return True


# --------------------------------------------------------------------- 偏离检测

_STOPWORDS = frozenset({
    "的", "了", "和", "是", "在", "我", "有", "就", "不", "人", "都", "一",
    "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "自己", "这", "那", "请", "帮", "我们", "他们", "它", "但是", "所以", "因为",
    "the", "a", "an", "of", "to", "and", "is", "are", "in", "on", "for", "it",
})


def _keywords(text: str, limit: int = 12) -> List[str]:
    """抽出「关键词」（确定性：中文按 2-gram + 英文按词）。"""
    norm = " ".join((text or "").split())
    if not norm:
        return []
    words: List[str] = []
    for token in re.findall(r"[A-Za-z][A-Za-z0-9_-]+", norm):
        low = token.lower()
        if low in _STOPWORDS or len(low) < 3:
            continue
        words.append(low)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", norm):
        for i in range(len(chunk) - 1):
            gram = chunk[i:i + 2]
            if gram not in _STOPWORDS:
                words.append(gram)
    seen: List[str] = []
    for word in words:
        if word not in seen:
            seen.append(word)
        if len(seen) >= limit:
            break
    return seen


def detect_goal_drift(msgs: List[Dict[str, Any]],
                      skill_dir: Optional[str] = None) -> Dict[str, Any]:
    """确定性的**目标偏离**判断 → 只返回信号，**不注入**、**不调模型**。

    判据（全部确定性，无随机、无模型调用）：

    1. 取 V1 ``_first_task`` 的任务文本与关键词；
    2. 取**最近一条 assistant 回答**（无则取最后一条任意消息）；
    3. 关键词**覆盖率** = 出现在最近回答里的任务关键词占比；
    4. 覆盖率低且最近回答长度**远短于**任务长度 ⇒ 判定 ``drift=True``。

    返回::

        {"drift": bool, "coverage": float, "task": str, "task_keywords": [...],
         "answer": str, "answer_chars": int, "task_chars": int,
         "reason": str, "degraded": bool, "error": str|None}
    """
    result: Dict[str, Any] = {
        "drift": False,
        "coverage": 1.0,
        "task": "",
        "task_keywords": [],
        "answer": "",
        "answer_chars": 0,
        "task_chars": 0,
        "reason": "no_task",
        "degraded": False,
        "error": None,
    }
    if not isinstance(msgs, list) or not msgs:
        result["reason"] = "empty_messages"
        return result

    task = first_task(msgs, skill_dir=skill_dir)
    if not task:
        result["reason"] = "no_task"
        result["degraded"] = bool(last_error())
        result["error"] = last_error()
        return result

    answer = ""
    for msg in reversed(msgs):
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            answer = _message_text(msg)
            break
    if not answer:
        for msg in reversed(msgs):
            text = _message_text(msg)
            if text:
                answer = text
                break

    keywords = _keywords(task)
    result["task"] = task
    result["task_chars"] = len(task)
    result["answer"] = answer[:400]
    result["answer_chars"] = len(answer)
    result["task_keywords"] = keywords

    if not keywords:
        result["reason"] = "no_keywords"
        return result

    answer_low = answer.lower()
    hit = sum(1 for word in keywords if word in answer_low)
    coverage = hit / float(len(keywords))
    result["coverage"] = round(coverage, 3)

    if coverage >= 0.4:
        result["reason"] = "covered"
        return result
    if len(answer) < max(40, len(task) // 4):
        result["drift"] = True
        result["reason"] = "low_coverage_short_answer"
        return result

    result["reason"] = "low_coverage"
    return result
