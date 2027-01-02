# -*- coding: utf-8 -*-
"""watchdog.context.wal — 压缩事务的预写日志（规范 §10.1/§10.2，ADR-008）。

WAL 是**事件日志**，不是状态快照（§14：状态快照用于读取，事件日志/WAL 用于审计与恢复，
二者不可互相替代）。每个会话一份 append-only JSONL：`runtime/context/wal/{session_id}.jsonl`。

记录格式（每行一条）：
    {"transaction_id", "session_id", "state", "source_revision", "target_revision",
     "ts", "writer_instance_id", "detail"}

状态机（§10.2 强制要求的状态集）：
    PREPARING → ARCHIVED → SUMMARY_READY → COMMITTED
    异常分支：ABORTED / RECOVERY_REQUIRED

COMMITTED / ABORTED 为终态；其余状态留在 WAL 里即为「未完成事务」，启动恢复按
§10.2 判定（确定性提交或回滚，不得盲目重摘要）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

STATE_PREPARING = "PREPARING"
STATE_ARCHIVED = "ARCHIVED"
STATE_SUMMARY_READY = "SUMMARY_READY"
STATE_COMMITTED = "COMMITTED"
STATE_ABORTED = "ABORTED"
STATE_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"

#: 终态：出现即表示该事务已收尾，无需恢复处理
TERMINAL_STATES = frozenset({STATE_COMMITTED, STATE_ABORTED})

#: 合法状态全集（用于自检，避免拼写错误静默写进 WAL）
ALL_STATES = frozenset({
    STATE_PREPARING, STATE_ARCHIVED, STATE_SUMMARY_READY,
    STATE_COMMITTED, STATE_ABORTED, STATE_RECOVERY_REQUIRED,
})

__all__ = [
    "STATE_PREPARING", "STATE_ARCHIVED", "STATE_SUMMARY_READY", "STATE_COMMITTED",
    "STATE_ABORTED", "STATE_RECOVERY_REQUIRED", "TERMINAL_STATES", "ALL_STATES",
    "WALRecord", "WriteAheadLog",
]


@dataclass
class WALRecord:
    transaction_id: str
    session_id: str
    state: str
    source_revision: int = 0
    target_revision: int = 0
    ts: float = 0.0
    writer_instance_id: str = ""
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "transaction_id": self.transaction_id,
            "session_id": self.session_id,
            "state": self.state,
            "source_revision": int(self.source_revision),
            "target_revision": int(self.target_revision),
            "ts": float(self.ts),
            "writer_instance_id": self.writer_instance_id,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "WALRecord":
        return cls(
            transaction_id=str(raw.get("transaction_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            state=str(raw.get("state") or ""),
            source_revision=int(raw.get("source_revision") or 0),
            target_revision=int(raw.get("target_revision") or 0),
            ts=float(raw.get("ts") or 0.0),
            writer_instance_id=str(raw.get("writer_instance_id") or ""),
            detail=raw.get("detail") if isinstance(raw.get("detail"), dict) else {},
        )


class WriteAheadLog:
    """文件态 WAL：每会话一份 append-only JSONL，写入即 fsync（strict 模式）。"""

    def __init__(self, directory: str,
                 *,
                 fsync_mode: str = "strict",
                 clock: Callable[[], float] = time.time,
                 instance_id: str = ""):
        self.dir = directory
        self.fsync_mode = fsync_mode if fsync_mode in ("strict", "fast") else "strict"
        self._clock = clock
        self.instance_id = instance_id
        self._lock = threading.Lock()
        os.makedirs(self.dir, exist_ok=True)

    # ------------------------------------------------------------------ io

    def path_for(self, session_id: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(session_id or "default"))
        return os.path.join(self.dir, "%s.jsonl" % (safe or "default"))

    def append(self, record: WALRecord) -> WALRecord:
        """追加一条 WAL 记录。strict 模式下 fsync 后才返回。"""
        if record.state not in ALL_STATES:
            raise ValueError("非法 WAL 状态：%r" % record.state)
        if not record.ts:
            record.ts = self._clock()
        if not record.writer_instance_id:
            record.writer_instance_id = self.instance_id
        line = json.dumps(record.to_dict(), ensure_ascii=False) + "\n"
        path = self.path_for(record.session_id)
        with self._lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                if self.fsync_mode == "strict":
                    os.fsync(handle.fileno())
        return record

    def read(self, session_id: str) -> List[WALRecord]:
        """读出会话的全部 WAL 记录（顺序即写入顺序）。"""
        path = self.path_for(session_id)
        records: List[WALRecord] = []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(WALRecord.from_dict(json.loads(line)))
                    except (ValueError, TypeError):
                        continue        # 崩溃时可能留下半行；跳过，不猜测
        except OSError:
            return []
        return records

    def sessions(self) -> List[str]:
        out: List[str] = []
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return out
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            records = self.read(name[:-len(".jsonl")])
            if records:
                out.append(records[0].session_id)
        return out

    def transactions(self, session_id: Optional[str] = None) -> Dict[str, List[WALRecord]]:
        """按 transaction_id 聚合全部记录。"""
        grouped: Dict[str, List[WALRecord]] = {}
        sessions = [session_id] if session_id else self.sessions()
        for sid in sessions:
            for record in self.read(sid):
                grouped.setdefault(record.transaction_id, []).append(record)
        return grouped

    def pending(self, session_id: Optional[str] = None) -> Dict[str, WALRecord]:
        """未完成事务：最后一条状态不是终态。"""
        pending: Dict[str, WALRecord] = {}
        for txid, records in self.transactions(session_id).items():
            if not records:
                continue
            last = records[-1]
            if last.state not in TERMINAL_STATES:
                pending[txid] = last
        return pending

    def last_state(self, transaction_id: str,
                   records: Optional[List[WALRecord]] = None) -> Optional[str]:
        """某事务的最后状态。"""
        if records is None:
            for txid, items in self.transactions().items():
                if txid == transaction_id and items:
                    return items[-1].state
            return None
        return records[-1].state if records else None
