# -*- coding: utf-8 -*-
"""watchdog.context.recall — 原文召回（规范 §10.3 第 5 条，ADR-008）。

保留 V1 的「模型哨兵召回」语义（V1 `compact_archive.apply_recall`）：

- 模型在回答里写哨兵 `【RECALL block=B03】`；
- 代理在**下一轮请求**把该块原文以一次性 user 消息注入到 messages **末尾**
  （用完即弃，不进稳定前缀 ⇒ 前缀缓存不受影响；ledger 去重，防客户端重发旧
  assistant 导致重复注入）。

V2 差异：原文不再只存在于单一 JSONL 账本，而是分散在**多个不可变归档对象**
（每次压缩事务一个）。因此召回要先按块号找到对应归档对象，再取其消息。

召回 ledger 仍是一份 JSON（`runtime/context/recall/ledger.json`），记录
`{session_id}:{block}` 已注入过，避免重复注入。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..infrastructure.persistence import replace_with_retry
from .archive import ArchiveStore, image_placeholder, is_image_part

RECALL_RE = re.compile(r"【\s*RECALL\s*[:：]?\s*block\s*=\s*B?(\d{1,3})\s*】", re.IGNORECASE)

__all__ = [
    "RECALL_RE",
    "RecallResult",
    "RecallService",
]


@dataclass
class RecallResult:
    """召回结果。"""

    injected: List[str] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"injected": list(self.injected), "detail": dict(self.detail)}


def _last_assistant_texts(messages: Sequence[Dict[str, Any]], lookback: int = 8) -> str:
    """取尾部若干条 assistant 的正文 + tool_calls 参数（哨兵可能写在里面）。"""
    texts: List[str] = []
    for message in list(messages)[-lookback:]:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        texts.append(str(content or ""))
        for call in (message.get("tool_calls") or []):
            fn = (call or {}).get("function") or {}
            texts.append(str(fn.get("arguments") or ""))
    return "\n".join(texts)


def _message_text(message: Any) -> str:
    """归档消息的可读文本（图片用占位，不吐 base64）。"""
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = message
    if isinstance(content, list):
        parts = []
        for part in content:
            if is_image_part(part):
                parts.append(image_placeholder(part))
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        return " ".join(p for p in parts if p)
    return str(content or "")


def _block_number(value: Any) -> Optional[int]:
    try:
        return int(str(value).lstrip("B"))
    except Exception:  # noqa: BLE001
        return None


class RecallService:
    """哨兵召回服务：扫描请求 → 找到归档原文 → 注入一次性 user 消息。"""

    def __init__(self,
                 archive_store: ArchiveStore,
                 ledger_path: str,
                 *,
                 clock: Callable[[], float] = time.time,
                 instance_id: str = ""):
        self.archive_store = archive_store
        self.ledger_path = ledger_path
        self._clock = clock
        self.instance_id = instance_id
        self._lock = threading.Lock()

    # ------------------------------------------------------------ ledger

    def _ledger_load(self) -> Dict[str, Any]:
        try:
            with open(self.ledger_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _ledger_save(self, data: Dict[str, Any]) -> None:
        """召回账本原子落盘。

        原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
        文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
        [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        directory = os.path.dirname(os.path.abspath(self.ledger_path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retry(tmp, self.ledger_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------ 查找

    def find_block(self, session_id: str, block: str) -> List[Dict[str, Any]]:
        """按块号找归档原文行（跨多个归档对象）。"""
        want = _block_number(block)
        if want is None:
            return []
        rows: List[Dict[str, Any]] = []
        for archive_id in self.archive_store.list_objects(session_id):
            try:
                archive = self.archive_store.read(session_id, archive_id)
            except Exception:  # noqa: BLE001
                continue
            if _block_number(archive.block) != want:
                continue
            for index, message in enumerate(archive.messages):
                rows.append({
                    "archive_id": archive.archive_id,
                    "block": archive.block,
                    "seq": index,
                    "role": message.get("role") if isinstance(message, dict) else "",
                    "text": _message_text(message),
                    "images": list(archive.images),
                })
        return rows

    # ------------------------------------------------------------ 主流程

    def scan(self, body: Dict[str, Any], session_id: str) -> RecallResult:
        """扫描请求里的哨兵并返回要注入的消息（不修改 body）。"""
        result = RecallResult()
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return result
        hits = RECALL_RE.findall(_last_assistant_texts(messages))
        if not hits:
            return result
        ledger = self._ledger_load()
        for block in hits:
            rows = self.find_block(session_id, block)
            if not rows:
                result.detail.setdefault("missing", []).append("B%s" % block)
                continue
            chain = "%s:%s" % (session_id, "B%02d" % (_block_number(block) or 0))
            if chain in ledger:
                continue
            lines = ["[按你请求找回的历史原文 · B%s · 共 %d 条 · 读完即弃]"
                     % (block, len(rows))]
            for row in rows:
                lines.append("（第 %d 条 · %s）%s" % (row["seq"] + 1, row["role"] or "?", row["text"]))
            for rel in rows[0].get("images") or []:
                lines.append("  [原图已落盘：%s]" % rel)
            result.messages.append({"role": "user", "content": "\n".join(lines)})
            ledger[chain] = {"ts": self._clock(), "n": len(rows)}
            result.injected.append("B%s" % block)
        if result.injected:
            with self._lock:
                self._ledger_save(ledger)
        return result

    def apply(self, body: Dict[str, Any], session_id: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """就地注入召回消息。返回 (新 body, info|None)。"""
        result = self.scan(body, session_id)
        if not result.messages:
            return body, (result.to_dict() if result.detail else None)
        messages = list(body.get("messages") or [])
        messages.extend(result.messages)
        new_body = dict(body)
        new_body["messages"] = messages
        info = result.to_dict()
        info["injected_messages"] = len(result.messages)
        return new_body, info
