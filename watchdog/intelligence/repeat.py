# -*- coding: utf-8 -*-
"""watchdog.intelligence.repeat — 重复调用 / 思考淹没 检测（转发 V1 冻结实现）。

**转发而非复制**：检测算法住在 V1 的 ``guardrails.py``（冻结面）里，私有入口
``_repeat_state(msgs, detect_after, min_chars, similarity)`` 与
``_flood_state(msgs, min_chars, ratio)``。本模块**只转发**，不自己写第二套
相似度算法 —— 复制即漂移，两套算法给出的判定迟早不一致。

V1 私有函数不可用时（模块缺失 / 被改版删掉入口）→ **降级返回 None** 并把
原因记录在 ``last_error()``，**不静默给出一个假的「未命中」结论**。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ._loader import LegacyBinding, load_legacy

__all__ = [
    "detect_repeat",
    "detect_reasoning_flood",
    "repeat_state",
    "flood_state",
    "last_error",
    "available",
    "DEFAULT_DETECT_AFTER",
    "DEFAULT_MIN_CHARS",
    "DEFAULT_SIMILARITY",
    "DEFAULT_FLOOD_MIN_CHARS",
    "DEFAULT_FLOOD_RATIO",
]

#: V1 口径的默认参数（与 ``guardrails.py`` 里的配置默认值一致）。
DEFAULT_DETECT_AFTER = 2
DEFAULT_MIN_CHARS = 80
DEFAULT_SIMILARITY = 0.90
DEFAULT_FLOOD_MIN_CHARS = 400
DEFAULT_FLOOD_RATIO = 3.0

_LAST_ERROR: Optional[str] = None


def _binding(skill_dir: Optional[str] = None) -> LegacyBinding:
    """旧 ``guardrails`` 绑定。

    **不做模块级缓存**：旧模块本身已在 ``sys.modules`` 里（``samefile`` 命中即复用），
    再缓存一层只会让「换了 skill_dir 仍拿旧绑定」这种陈旧状态更难查。
    """
    global _LAST_ERROR
    binding = load_legacy("guardrails", skill_dir)
    if binding.error:
        _LAST_ERROR = binding.error
    return binding


def last_error() -> Optional[str]:
    """最近一次降级原因（None = 从未降级）。"""
    return _LAST_ERROR


def available(skill_dir: Optional[str] = None) -> bool:
    """旧检测入口是否可用（``_repeat_state`` 与 ``_flood_state`` 都在）。"""
    binding = _binding(skill_dir)
    return (binding.ok
            and callable(binding.get("_repeat_state"))
            and callable(binding.get("_flood_state")))


def repeat_state(msgs: List[Dict[str, Any]], detect_after: int = DEFAULT_DETECT_AFTER,
                 min_chars: int = DEFAULT_MIN_CHARS,
                 similarity: float = DEFAULT_SIMILARITY,
                 skill_dir: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """V1 ``_repeat_state`` 的转发 → ``(kind, repeat)`` 或 None。

    ``kind`` ∈ {``same-tool``, ``same-text``}（V1 原样返回，不改写）。
    """
    global _LAST_ERROR
    binding = _binding(skill_dir)
    func = binding.get("_repeat_state")
    if func is None or not callable(func):
        _LAST_ERROR = binding.error or "旧模块 guardrails 缺少 _repeat_state 入口"
        return None
    try:
        return func(msgs, detect_after, min_chars, similarity)
    except Exception as exc:                                   # noqa: BLE001
        _LAST_ERROR = "%s: %s" % (type(exc).__name__, exc)
        return None


def flood_state(msgs: List[Dict[str, Any]], min_chars: int = DEFAULT_FLOOD_MIN_CHARS,
                ratio: float = DEFAULT_FLOOD_RATIO,
                skill_dir: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """V1 ``_flood_state`` 的转发 → ``("reasoning-flood", hits)`` 或 None。"""
    global _LAST_ERROR
    binding = _binding(skill_dir)
    func = binding.get("_flood_state")
    if func is None or not callable(func):
        _LAST_ERROR = binding.error or "旧模块 guardrails 缺少 _flood_state 入口"
        return None
    try:
        return func(msgs, min_chars, ratio)
    except Exception as exc:                                   # noqa: BLE001
        _LAST_ERROR = "%s: %s" % (type(exc).__name__, exc)
        return None


def detect_repeat(msgs: List[Dict[str, Any]], *,
                  detect_after: int = DEFAULT_DETECT_AFTER,
                  min_chars: int = DEFAULT_MIN_CHARS,
                  similarity: float = DEFAULT_SIMILARITY,
                  skill_dir: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """检测**重复工具调用 / 重复回答** → ``(kind, repeat)`` 或 None。

    V1 私有入口不可用时**降级返回 None 并记录原因**（``last_error()``），
    **不自己重写一套算法**。
    """
    return repeat_state(msgs, detect_after, min_chars, similarity, skill_dir)


def detect_reasoning_flood(msgs: List[Dict[str, Any]], *,
                            min_chars: int = DEFAULT_FLOOD_MIN_CHARS,
                            ratio: float = DEFAULT_FLOOD_RATIO,
                            skill_dir: Optional[str] = None
                            ) -> Optional[Tuple[str, int]]:
    """检测**思考淹没输出（Reasoning Flood）** → ``("reasoning-flood", hits)`` 或 None。

    V1 私有入口不可用时**降级返回 None 并记录原因**（``last_error()``）。
    """
    return flood_state(msgs, min_chars, ratio, skill_dir)
