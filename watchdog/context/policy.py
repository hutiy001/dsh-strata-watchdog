# -*- coding: utf-8 -*-
"""watchdog.context.policy — 压缩策略（规范 §10，ADR-008）。

策略来自 `config.json` 的 `proxy.auto_compact`（V1 兼容键全部保留，只增不改不删）。
本模块只做**解析 + 预算计算**，不含任何 IO：策略快照是不可变数据类，
便于在事务里作为不可变输入使用（§14「原子切换不可变配置快照」）。

关键口径（与 V1 `maybe_compact` 一致）：
  - 触发线按「这个模型自己的 ctx」算：`budget = max(1024, ctx - reserve)`，
    `line = budget * trigger_ratio`；
  - `reserve = max(reserve_for_reply, 请求里的 max_tokens)`；
  - `trigger_ratio` 默认 0.90 —— 实测降到 0.25 时压缩本身耗时 540.5 s
    （两次 180 s 摘要超时退化成硬截断），主请求最终 900 s 失败。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, Optional

AUTO_COMPACT_PATH = ("proxy", "auto_compact")

FSYNC_STRICT = "strict"
FSYNC_FAST = "fast"

__all__ = [
    "AUTO_COMPACT_PATH",
    "FSYNC_STRICT",
    "FSYNC_FAST",
    "HugeMessagePolicy",
    "CompactPolicy",
    "extract_auto_compact",
]


def extract_auto_compact(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从整份 config 里取出 `proxy.auto_compact`（缺失返回空 dict，不造默认值）。"""
    if not isinstance(config, dict):
        return {}
    node: Any = config
    for key in AUTO_COMPACT_PATH:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


@dataclass(frozen=True)
class HugeMessagePolicy:
    """阶段二：历史压完仍超线时的「巨型单条」处理。"""

    enabled: bool = True
    min_tokens: int = 8000
    budget_sec: float = 300.0
    chunk_tokens: int = 6000
    max_chunks: int = 30
    chunk_summary_tokens: int = 384
    touch_system_only_if_needed: bool = True

    @classmethod
    def from_config(cls, raw: Optional[Dict[str, Any]]) -> "HugeMessagePolicy":
        raw = raw if isinstance(raw, dict) else {}
        base = cls()
        return cls(
            enabled=bool(raw.get("enabled", base.enabled)),
            min_tokens=int(raw.get("min_tokens", base.min_tokens)),
            budget_sec=float(raw.get("budget_sec", base.budget_sec)),
            chunk_tokens=int(raw.get("chunk_tokens", base.chunk_tokens)),
            max_chunks=int(raw.get("max_chunks", base.max_chunks)),
            chunk_summary_tokens=int(raw.get("chunk_summary_tokens", base.chunk_summary_tokens)),
            touch_system_only_if_needed=bool(
                raw.get("touch_system_only_if_needed", base.touch_system_only_if_needed)),
        )


@dataclass(frozen=True)
class CompactPolicy:
    """压缩策略快照（不可变）。"""

    enabled: bool = False
    trigger_ratio: float = 0.90
    reserve_for_reply: int = 2048
    keep_recent_messages: int = 4
    max_rounds: int = 3
    summary_max_tokens: int = 1024
    summary_timeout_sec: float = 180.0
    summary_input_max_tokens: int = 60000
    cache_summaries: bool = True
    blocks_enabled: bool = True
    recall_enabled: bool = True
    # 质量门禁严格模式：True = 门禁失败即 ABORTED（保留原会话，§10.2 末条）；
    # False = 降级为确定性兜底摘要后继续提交。
    strict_quality: bool = True
    # 压缩事务自身的持久化强度（ADR-008：默认 strict）。
    fsync_mode: str = FSYNC_STRICT
    huge_message: HugeMessagePolicy = field(default_factory=HugeMessagePolicy)

    @classmethod
    def from_config(cls, config: Optional[Dict[str, Any]]) -> "CompactPolicy":
        raw = extract_auto_compact(config)
        base = cls()
        if not raw:
            return base
        ratio = raw.get("trigger_ratio", base.trigger_ratio)
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            ratio = base.trigger_ratio
        if not (0.1 <= ratio <= 0.99):
            # 越界的 trigger_ratio 不得静默采用（配置损坏不得放大风险）。
            ratio = base.trigger_ratio
        fsync_mode = str(raw.get("fsync_mode") or base.fsync_mode)
        if fsync_mode not in (FSYNC_STRICT, FSYNC_FAST):
            fsync_mode = base.fsync_mode
        return cls(
            enabled=bool(raw.get("enabled", base.enabled)),
            trigger_ratio=ratio,
            reserve_for_reply=int(raw.get("reserve_for_reply", base.reserve_for_reply)),
            keep_recent_messages=max(0, int(raw.get("keep_recent_messages", base.keep_recent_messages))),
            max_rounds=max(1, int(raw.get("max_rounds", base.max_rounds))),
            summary_max_tokens=int(raw.get("summary_max_tokens", base.summary_max_tokens)),
            summary_timeout_sec=float(raw.get("summary_timeout_sec", base.summary_timeout_sec)),
            summary_input_max_tokens=int(raw.get("summary_input_max_tokens", base.summary_input_max_tokens)),
            cache_summaries=bool(raw.get("cache_summaries", base.cache_summaries)),
            blocks_enabled=bool(raw.get("blocks_enabled", base.blocks_enabled)),
            recall_enabled=bool(raw.get("recall_enabled", base.recall_enabled)),
            strict_quality=bool(raw.get("strict_quality", base.strict_quality)),
            fsync_mode=fsync_mode,
            huge_message=HugeMessagePolicy.from_config(raw.get("huge_message")),
        )

    # ------------------------------------------------------------------ 预算

    def budget(self, ctx_size: int, max_tokens: int = 0) -> int:
        reserve = max(int(self.reserve_for_reply), int(max_tokens or 0))
        return max(1024, int(ctx_size) - reserve)

    def trigger_line(self, ctx_size: int, max_tokens: int = 0) -> int:
        return int(self.budget(ctx_size, max_tokens) * self.trigger_ratio)

    def with_overrides(self, **kwargs: Any) -> "CompactPolicy":
        """派生一个策略快照（不可变替换）。"""
        return replace(self, **kwargs)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "trigger_ratio": self.trigger_ratio,
            "reserve_for_reply": self.reserve_for_reply,
            "keep_recent_messages": self.keep_recent_messages,
            "max_rounds": self.max_rounds,
            "summary_max_tokens": self.summary_max_tokens,
            "summary_timeout_sec": self.summary_timeout_sec,
            "summary_input_max_tokens": self.summary_input_max_tokens,
            "cache_summaries": self.cache_summaries,
            "blocks_enabled": self.blocks_enabled,
            "recall_enabled": self.recall_enabled,
            "strict_quality": self.strict_quality,
            "fsync_mode": self.fsync_mode,
            "huge_message": {
                "enabled": self.huge_message.enabled,
                "min_tokens": self.huge_message.min_tokens,
                "budget_sec": self.huge_message.budget_sec,
                "chunk_tokens": self.huge_message.chunk_tokens,
                "max_chunks": self.huge_message.max_chunks,
                "chunk_summary_tokens": self.huge_message.chunk_summary_tokens,
                "touch_system_only_if_needed": self.huge_message.touch_system_only_if_needed,
            },
        }
