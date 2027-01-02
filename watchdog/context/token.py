# -*- coding: utf-8 -*-
"""watchdog.context.token — Token 计量与消息视图（规范 §10.3，ADR-008）。

V1 计量逻辑**原样内化**（来源 `watchdog/scripts/watchdog_service.py:904-1073`，
V1 权威基线 = 线上 A，逐字节一致）：

- `message_full_text` 计入 `tool_calls.arguments`；
- `approx_messages_tokens` 计入 `tools` schema；
- 图片按 `vision_max_tokens` 单独记账，不把 base64 当正文。

这三处是 llama 侧 2025-12-01 修过的漏账：漏掉 `arguments` 会让触发线形同虚设
（实测漏 96%，引擎直接报 `exceeds the available context size`）。

本模块**不 import 任何 watchdog 模块**：纯函数 + 可注入分词器，便于离线单测，
也避免与 V1 `watchdog_service.py` 形成循环依赖（ADR-011 兼容要求）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

IMAGE_PLACEHOLDER = "[图片]"

__all__ = [
    "IMAGE_PLACEHOLDER",
    "is_image_part",
    "message_text",
    "count_images",
    "image_token_cost",
    "approx_tokens",
    "tool_call_text",
    "message_full_text",
    "tools_schema_text",
    "approx_messages_tokens",
    "message_signature",
    "clip_by_tokens",
    "normalize_arguments",
    "exact_tokens",
]


def is_image_part(part: Any) -> bool:
    """是否图片 part（V1 `_is_image_part`）。"""
    return isinstance(part, dict) and (part.get("type") == "image_url" or "image_url" in part)


def message_text(message: Dict[str, Any]) -> str:
    """消息正文。content 可能是 part 列表（文本 + 图片）。

    图片只留占位符，绝不把 `data:image/png;base64,<十几万字符>` 当正文——
    否则 token 估算爆炸，压缩被误触发，摘要请求里还会塞进整段 base64 拖到超时。
    """
    content = message.get("content")
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if is_image_part(part):
                parts.append(IMAGE_PLACEHOLDER)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        content = " ".join(p for p in parts if p)
    return str(content or "")


def count_images(message: Dict[str, Any]) -> int:
    content = message.get("content")
    if not isinstance(content, list):
        return 0
    return sum(1 for part in content if is_image_part(part))


def image_token_cost(config: Optional[Dict[str, Any]] = None) -> int:
    """一张图最多占多少上下文（= install json 里 vision.max_tokens）。"""
    cfg = config or {}
    try:
        return max(1, int(cfg.get("vision_max_tokens") or cfg.get("image_max_tokens") or 300))
    except Exception:  # noqa: BLE001
        return 300


def approx_tokens(text: str) -> int:
    """粗估 token 数（CJK 按 0.48，其他按 0.28）。只用于决定「值不值得精确称一遍」。"""
    if not text:
        return 0
    cjk = other = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk += 1
        else:
            other += 1
    return int(cjk * 0.48 + other * 0.28) + 1


def normalize_arguments(value: Any) -> str:
    """把工具参数归一成可比字符串（dict / JSON 字符串 / 其它收敛到同一形态）。"""
    if isinstance(value, str):
        try:
            return json.dumps(json.loads(value), sort_keys=True, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return " ".join(value.split())
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(value)


def tool_call_text(message: Dict[str, Any]) -> str:
    """把 assistant 的 tool_calls 还原成文本（`arguments` 必须进账）。"""
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return ""
    parts: List[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = str(fn.get("name") or "")
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = normalize_arguments(args)
        parts.append("%s%s" % (name, args))
    return " ".join(parts)


def message_full_text(message: Dict[str, Any]) -> str:
    """这条消息实际会占多少上下文的完整正文（含工具调用参数）。"""
    content = message_text(message)
    extra = tool_call_text(message)
    if not extra:
        return content
    return (content + "\n" + extra) if content else extra


def tools_schema_text(body: Optional[Dict[str, Any]]) -> str:
    """请求里的 tools 定义也要进账——它每次请求都重发一遍。"""
    tools = body.get("tools") if isinstance(body, dict) else None
    if not tools:
        return ""
    try:
        return json.dumps(tools, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(tools)


def approx_messages_tokens(messages: Sequence[Dict[str, Any]],
                           body: Optional[Dict[str, Any]] = None,
                           config: Optional[Dict[str, Any]] = None) -> int:
    """粗估整个请求的 token 占用（V1 `approx_msgs_tokens`）。"""
    total = sum(approx_tokens(message_full_text(m)) + 6 for m in messages) + 8
    total += approx_tokens(tools_schema_text(body or {}))
    pics = sum(count_images(m) for m in messages) * image_token_cost(config)
    return total + pics


def message_signature(message: Dict[str, Any]) -> str:
    """单条消息的稳定签名（角色 + 正文 + 工具调用参数）；供 token 账本与递进摘要用。"""
    digest = hashlib.sha1()
    digest.update(str(message.get("role") or "").encode("utf-8"))
    digest.update(b"\x00")
    digest.update(message_text(message).encode("utf-8"))
    digest.update(b"\x00")
    digest.update(json.dumps(message.get("tool_calls") or [], ensure_ascii=False,
                             sort_keys=True, default=str).encode("utf-8"))
    return digest.hexdigest()


def clip_by_tokens(text: str, max_tokens: int) -> str:
    """按粗估 token 截断（V1 `clip_by_tokens`，保留同一条省略标记）。"""
    if approx_tokens(text) <= max_tokens:
        return text
    ratio = max_tokens / max(1, approx_tokens(text))
    cut = max(200, int(len(text) * ratio * 0.95))
    return text[:cut] + "\n……（内容过长，此处省略）"


def exact_tokens(messages: Sequence[Dict[str, Any]],
                 body: Optional[Dict[str, Any]] = None,
                 *,
                 tokenizer: Optional[Callable[[str], List[int]]] = None,
                 config: Optional[Dict[str, Any]] = None,
                 prompt_overhead_tokens: int = 64) -> Optional[int]:
    """用可注入分词器精确称重。返回 None 表示分词器不可用，调用方回退粗估。

    称的是 `message_full_text`（含 tool_calls.arguments），并把 tools schema 算进去
    ——与 V1 `exact_tokens` 语义一致（V1 P6：按 sig 缓存，本模块不做缓存，
    缓存留在引擎层）。
    """
    if tokenizer is None:
        return None
    cfg = config or {}
    total = 0
    pics = image_token_cost(cfg)
    try:
        for message in messages:
            text = message_full_text(message)
            if text:
                total += len(tokenizer(text)) + 12     # 每条消息还有角色标记的开销
            total += count_images(message) * pics
        schema = tools_schema_text(body or {})
        if schema:
            total += len(tokenizer(schema))
        total += int(prompt_overhead_tokens)
        return total
    except Exception:  # noqa: BLE001
        return None


def summarize_tools(messages: Iterable[Dict[str, Any]]) -> str:
    """把一批消息转成可读文本（喂摘要器用）。"""
    lines: List[str] = []
    for message in messages:
        role = message.get("role") or "?"
        text = message_full_text(message).strip()
        if not text:
            continue
        lines.append("%s: %s" % (role, text))
    return "\n".join(lines)
