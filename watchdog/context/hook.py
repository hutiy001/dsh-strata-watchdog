# -*- coding: utf-8 -*-
"""watchdog.context.hook — 把 Context Engine 接到数据面（规范 §10、§12，ADR-008）。

数据面（`watchdog.proxy.data_plane`）只提供一个通用钩子位：

    request_hook(body: bytes, ctx: RequestContext) -> Optional[bytes]

本模块提供一个**可直接接上**的实现 `ContextHook`：

1. 先过 `ContextEngine.compact()`：前置规范化（多条 system 合并）+ 八步事务压缩；
2. 再过 `ContextEngine.apply_recall()`：哨兵召回（原文一次性注入，压缩之后）；
3. 把本次处理的结论（压缩方法/令牌变化/召回块号）存进 request_id → info 表，
   供数据面在响应里回 `X-Context-Compacted` / `X-Context-Recall` 头
   （口径与 V1 `watchdog_service.py` 一致：调用方不用翻日志就能看出这次被压过）。

**失败语义**：本钩子内部吞掉所有异常并返回 `None`（原样转发）。
理由与 V1 一致——压缩是「锦上添花」，失败不得让用户的推理请求变成 500。
数据面自己的钩子异常处理（500 + 不转发）留给**其它**钩子（护栏等）用。

**会话标识（session_id）**
-------------------------
V1 没有会话概念（归档账本是全局一条链），V2 的 WAL / Manifest / 归档 / 召回
都以**会话**为单位（§10.2 第 7 条：会话级锁 + revision CAS），所以必须能从
请求里稳定地取出会话标识。取值优先级：

1. ``x-session-affinity`` —— DSH 的 pi-ai 在回环请求上打的**宿主会话 id**
   （见 `dsh-connect-workbuddy/lib/index.js` 的 `readSessionConversationId`：
   "pi-ai stamps the host session id on the loopback request as `x-session-affinity`"）；
2. ``x-session-id`` / ``session-id`` / ``x-client-request-id``；
3. 请求体里的 ``prompt_cache_key`` / ``user``（OpenAI 兼容字段）；
4. 都没有 ⇒ ``default``（所有这类请求共用一个会话，锁粒度变粗但语义安全）。

原始标识**不直接落盘**：先做域分隔摘要（sha256），再拼一个可读前缀，
避免会话 id 里的路径分隔符/敏感字符进文件路径，也避免原始 id 出现在 WAL/归档里。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .engine import ContextEngine

__all__ = [
    "DEFAULT_CHAT_PATHS",
    "SESSION_HEADERS",
    "ContextHook",
    "resolve_session_id",
]

#: 会走上下文处理的推理路径（V1 `watchdog_service.CHAT_PATHS` 口径 + codex 的 /v1/responses）。
DEFAULT_CHAT_PATHS: Tuple[str, ...] = (
    "/v1/chat/completions",
    "/v1/messages",
    "/chat/completions",
    "/v1/completions",
    "/completions",
    "/completion",
    "/v1/responses",
)

#: 会话标识候选头（按优先级）。
SESSION_HEADERS: Tuple[str, ...] = (
    "x-session-affinity",
    "x-session-id",
    "session-id",
    "x-client-request-id",
)

#: 请求体里的会话标识候选字段（按优先级）。
SESSION_BODY_KEYS: Tuple[str, ...] = (
    "prompt_cache_key",
    "user",
)

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
#: 摘要域分隔前缀：避免与其它用途的 sha1 撞车。
_DOMAIN = b"strata-watchdog/context/session/v2\x00"


def _digest(value: str) -> str:
    return hashlib.sha256(_DOMAIN + value.encode("utf-8")).hexdigest()[:24]


def _safe_prefix(value: str, limit: int = 32) -> str:
    """可读前缀（去路径分隔符与敏感符号）；空则返回空串。"""
    cleaned = _SAFE_RE.sub("_", str(value or "")).strip("._-")
    return cleaned[:limit]


def resolve_session_id(headers: Dict[str, str],
                       body: Optional[Dict[str, Any]] = None) -> str:
    """从请求头/请求体里解析会话标识，返回**可安全落盘**的会话键。

    返回值形如 ``<可读前缀>-<24位摘要>``（无可读前缀时就是 ``s-<摘要>``），
    保证：①不含路径分隔符；②不泄露原始 id；③同一 id 恒定（可重启复现）。
    """
    raw = ""
    source = ""
    lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
    for key in SESSION_HEADERS:
        value = lowered.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            source = key
            break
    if not raw and isinstance(body, dict):
        for key in SESSION_BODY_KEYS:
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                raw = value.strip()
                source = "body.%s" % key
                break
    if not raw:
        return "s-default"
    prefix = _safe_prefix(raw)
    return "%s-%s" % (prefix, _digest(raw)) if prefix else "s-%s" % _digest(raw)


class ContextHook:
    """数据面请求钩子：规范化 + 压缩 + 召回。

    参数
    ----
    engine:        已构造好的 ``ContextEngine``（依赖注入，便于离线单测）。
    chat_paths:    走上下文处理的路径白名单；None = 用 ``DEFAULT_CHAT_PATHS``。
    enabled:       总开关；False 时钩子直接放行（但仍会记录一行「未启用」）。
    note:          日志回调 ``note(str)``；None = 不记。
    max_body_bytes: 超过这个字节数的请求体不处理（省 CPU/内存，超大请求另走巨型消息策略）。
    """

    def __init__(self,
                 engine: ContextEngine,
                 *,
                 chat_paths: Optional[Sequence[str]] = None,
                 enabled: bool = True,
                 note: Optional[Callable[[str], None]] = None,
                 max_body_bytes: int = 8 * 1024 * 1024) -> None:
        self.engine = engine
        self.paths = tuple(chat_paths) if chat_paths else DEFAULT_CHAT_PATHS
        self.enabled = bool(enabled)
        self.max_body_bytes = int(max_body_bytes)
        self._note = note
        self._lock = threading.Lock()
        self._infos: Dict[str, Dict[str, Any]] = {}
        self._info_max = 512
        self.stats = {"seen": 0, "compacted": 0, "aborted": 0, "recalled": 0,
                      "skipped": 0, "errors": 0, "not_chat_path": 0, "normalized": 0}

    # ------------------------------------------------------------ 日志

    def _log(self, message: str) -> None:
        if self._note is None:
            return
        try:
            self._note(message)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 信息表

    def info_for(self, request_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._infos.get(request_id) or {})

    def _store(self, request_id: str, info: Dict[str, Any]) -> None:
        with self._lock:
            self._infos[request_id] = info
            if len(self._infos) > self._info_max:
                # 丢最旧的一批（dict 保序）
                for key in list(self._infos)[: len(self._infos) - self._info_max]:
                    self._infos.pop(key, None)

    def clear_info(self, request_id: str) -> None:
        with self._lock:
            self._infos.pop(request_id, None)

    # ------------------------------------------------------------ 主钩子

    def __call__(self, body: bytes, ctx: Any) -> Optional[bytes]:
        """``request_hook`` 入口。返回 None = 原样转发。"""
        try:
            return self.handle(body, ctx)
        except Exception as exc:  # noqa: BLE001 —— 压缩失败不得让推理变成 500
            self.stats["errors"] += 1
            self._log("[context] 钩子异常，原样转发：%s %s" % (type(exc).__name__, exc))
            return None

    def handle(self, body: bytes, ctx: Any) -> Optional[bytes]:
        self.stats["seen"] += 1
        path = str(getattr(ctx, "path", "") or "")
        if path not in self.paths:
            self.stats["not_chat_path"] += 1
            return None
        if not body:
            self.stats["skipped"] += 1
            return None
        if len(body) > self.max_body_bytes:
            self.stats["skipped"] += 1
            self._log("[context] 请求体过大（%d 字节），跳过上下文处理" % len(body))
            return None

        if not self.enabled:
            # 压缩被关闭：**只做前置规范化**，不做压缩。
            # 关压缩 ≠ 放过非法模板 —— 多条 system 不合并的话，Qwen 系 chat template
            # 直接 `raise_exception('System message must be at the beginning.')`，
            # 整请求 500，比「多压一次」严重得多（V1 口径，engine 里同款约束）。
            self.stats["skipped"] += 1
            try:
                normalized = self.engine.normalize(body)
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self._log("[context] 规范化异常，原样转发：%s %s"
                          % (type(exc).__name__, exc))
                return None
            if normalized:
                self.stats["normalized"] = int(self.stats.get("normalized") or 0) + 1
            return normalized

        headers = dict(getattr(ctx, "headers", {}) or {})
        request_id = str(getattr(ctx, "request_id", "") or "")

        try:
            parsed = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.stats["skipped"] += 1
            return None
        if not isinstance(parsed, dict):
            self.stats["skipped"] += 1
            return None
        messages = parsed.get("messages")
        if not isinstance(messages, list) or not messages:
            # /v1/responses 之类用 input 而不是 messages；不猜、不动。
            self.stats["skipped"] += 1
            return None

        session_id = resolve_session_id(headers, parsed)
        model = str(parsed.get("model") or "default")
        try:
            max_tokens = int(parsed.get("max_tokens") or parsed.get("max_output_tokens") or 0)
        except (TypeError, ValueError):
            max_tokens = 0

        current = body
        info: Dict[str, Any] = {"session": session_id}

        # ── ① 压缩（含前置规范化）
        try:
            outcome = self.engine.compact(current, session_id=session_id, model=model,
                                          max_tokens=max_tokens)
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            self._log("[context] 压缩异常，原样转发：%s %s" % (type(exc).__name__, exc))
            return None

        if outcome.body:
            current = outcome.body
        cinfo = dict(outcome.info or {})
        info["compact"] = cinfo
        if outcome.changed:
            self.stats["compacted"] += 1
        elif cinfo.get("aborted"):
            self.stats["aborted"] += 1
        else:
            self.stats["skipped"] += 1

        # ── ② 召回（放在压缩之后：原文是一次性尾部 user，不进块链签名）
        try:
            parsed2 = json.loads(current.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed2 = parsed
        if isinstance(parsed2, dict):
            try:
                recalled = self.engine.apply_recall(parsed2, session_id)
            except Exception as exc:  # noqa: BLE001
                recalled = None
                self._log("[context] 召回异常（不影响正常请求）：%s %s"
                          % (type(exc).__name__, exc))
            if recalled:
                current = json.dumps(recalled["body"], ensure_ascii=False).encode("utf-8")
                info["recall"] = dict(recalled.get("info") or {})
                self.stats["recalled"] += 1
                self._log("[context] 召回注入 %s"
                          % ",".join(recalled.get("info", {}).get("injected") or []))

        if request_id:
            self._store(request_id, info)
        if current is body:
            return None
        return current

    # ------------------------------------------------------------ 响应头

    def response_headers(self, ctx: Any) -> Dict[str, str]:
        """数据面在回响应时调用：产出 ``X-Context-*`` 头（口径与 V1 一致）。

        读出的 info 随即从表里移除（同一 request_id 不会被回两次）。
        """
        request_id = str(getattr(ctx, "request_id", "") or "")
        with self._lock:
            info = dict(self._infos.pop(request_id, None) or {})
        headers: Dict[str, str] = {}
        cinfo = info.get("compact") or {}
        if cinfo.get("method") and cinfo.get("dropped") is not None and not cinfo.get("skipped"):
            headers["X-Context-Compacted"] = "%s dropped=%s %s->%s tokens in %ss" % (
                cinfo.get("method"), cinfo.get("dropped"), cinfo.get("trigger_tokens"),
                cinfo.get("after_tokens"), cinfo.get("elapsed_sec"))
        rinfo = info.get("recall") or {}
        injected = rinfo.get("injected") or []
        if injected:
            headers["X-Context-Recall"] = "injected=%s" % ",".join(injected)
        return headers


def now_ms() -> int:
    """毫秒时间戳（诊断用）。"""
    return int(time.time() * 1000)
