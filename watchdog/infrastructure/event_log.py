# -*- coding: utf-8 -*-
"""watchdog.infrastructure.event_log — 分级 / 轮转 / 限量 / 保留天数的事件日志（规范 §14）。

**事件日志 ≠ 状态快照**（§14 明文要求，二者不可互相替代）：

- **状态快照**只用于**读取**：它是「当前状态的物化视图」，被整体覆盖写，
  读它就知道现在是什么状态；它不记录「怎么变成这样的」。
- **事件日志 / WAL** 用于**审计与恢复**：它是 append-only 的**事件流**，
  记录每一次状态转换的原因与操作者，用于事后追责与崩溃后重建；
  它**不能**被当作「当前状态」直接读（事件流里可能有已作废的旧状态）。

因此本模块**不提供**任何「取当前状态」的接口 —— 取状态请走状态快照
（`watchdog/context/manifest.py` 那一侧），本模块只负责**写事件**与**统计**。

四项可配置策略（§14「日志分级、轮转、最大总量和保留天数可配置」）：

- `level`：低于阈值的级别不落盘（默认 `info`，即 `debug` 不落盘）。
- `max_bytes`：单文件大小上限，超出即轮转。
- `max_total_bytes`：全部日志（当前文件 + 轮转文件）的总量上限，超出删**最旧**的轮转文件。
- `retention_days`：轮转文件的最长保留天数，超期删除。

磁盘不足时的优先级（§14「优先保护状态与原文归档」）：日志轮转文件是**最先**
可以被回收的数据 —— 本模块只删自己的轮转文件，**不碰状态快照与原文归档**
（那些路径由调用方通过 `capacity_guard(protect_paths=...))` 显式保护）。

只依赖 Python 3.12 标准库（ADR-012）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

__all__ = [
    "LEVELS",
    "EventLog",
    "level_rank",
    "redact_fields",
]

_LOG = logging.getLogger("watchdog.infrastructure.event_log")

#: 级别与阈值顺序（数字越大越严重）
LEVELS: Dict[str, int] = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "error": 40,
    "critical": 50,
}

#: 字段名里出现这些片段即视为敏感字段，值替换为 "***"
_SENSITIVE_HINTS = ("token", "secret", "password", "api_key", "apikey",
                    "authorization", "passwd", "credential")

_MASK = "***"

_ROTATED_RE = re.compile(r"^(?P<base>.+)\.(?P<ts>\d+)\.(?P<seq>\d+)$")


def level_rank(level: str) -> int:
    """级别序号；未知级别按 `info` 处理（不静默抬高日志量）。"""
    return LEVELS.get(str(level or "info").lower(), LEVELS["info"])


def _is_sensitive(name: str) -> bool:
    lowered = str(name or "").lower()
    return any(hint in lowered for hint in _SENSITIVE_HINTS)


def _redact_value(value: Any) -> Any:
    """递归脱敏：嵌套 dict / list 里的敏感键同样打码。"""
    if isinstance(value, dict):
        return {k: (_MASK if _is_sensitive(k) else _redact_value(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in value]
    return value


def redact_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """按字段名脱敏（`token/secret/password/api_key/authorization` → `"***"`）。"""
    if not isinstance(fields, dict):
        return {}
    return {k: (_MASK if _is_sensitive(k) else _redact_value(v)) for k, v in fields.items()}


class EventLog:
    """JSONL 事件日志：分级 + 轮转 + 总量上限 + 保留天数。"""

    def __init__(self, path: str, *, level: str = "info",
                 max_bytes: int = 5 * 1024 * 1024,
                 max_total_bytes: int = 100 * 1024 * 1024,
                 retention_days: int = 14,
                 max_files: int = 0,
                 clock: Callable[[], float] = time.time,
                 logger: Optional[logging.Logger] = None):
        self.path = os.path.abspath(os.fspath(path))
        self.level = str(level or "info").lower()
        self.max_bytes = max(0, int(max_bytes))
        self.max_total_bytes = max(0, int(max_total_bytes))
        self.retention_days = max(0, int(retention_days))
        #: 轮转文件份数上限；0 表示不限份数（只受 `max_total_bytes` 约束）
        self.max_files = max(0, int(max_files))
        self._clock = clock
        self._logger = logger or _LOG
        self._lock = threading.Lock()
        self._counts: Optional[Dict[str, int]] = None      # 惰性统计
        self._events = 0
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._cleanup_expired()

    # ------------------------------------------------------------ 内部

    def _rotated_files(self) -> List[str]:
        """轮转文件列表（按时间从旧到新）。"""
        directory = os.path.dirname(self.path) or "."
        base = os.path.basename(self.path)
        out: List[Tuple[int, int, str]] = []
        try:
            names = os.listdir(directory)
        except OSError:
            return []
        for name in names:
            match = _ROTATED_RE.match(name)
            if not match or match.group("base") != base:
                continue
            try:
                stamp = int(match.group("ts"))
                seq = int(match.group("seq"))
            except ValueError:
                continue
            out.append((stamp, seq, os.path.join(directory, name)))
        out.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in out]

    def _size(self, path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    def _total_bytes(self) -> int:
        return self._size(self.path) + sum(self._size(p) for p in self._rotated_files())

    def _next_rotated_path(self) -> str:
        """生成不重名的轮转文件名：`<base>.<timestamp>.<seq>`。"""
        stamp = int(self._clock())
        seq = 1
        while True:
            candidate = "%s.%d.%d" % (self.path, stamp, seq)
            if not os.path.exists(candidate):
                return candidate
            seq += 1

    def _rotate(self) -> None:
        """当前文件轮转为 `<base>.<ts>.<seq>`。"""
        if not os.path.exists(self.path):
            return
        if self._size(self.path) <= 0:
            return
        target = self._next_rotated_path()
        try:
            os.replace(self.path, target)
        except OSError as exc:
            self._logger.warning("事件日志轮转失败（保持原文件）：%s", exc)
            return
        # 计数不清零：轮转只是换文件名，已写入的事件仍计入统计（事件流语义）。

    def _cleanup_expired(self) -> List[str]:
        """删除超过 `retention_days` 的轮转文件（当前文件永不删）。"""
        if self.retention_days <= 0:
            return []
        cutoff = self._clock() - self.retention_days * 86400.0
        removed: List[str] = []
        for path in self._rotated_files():
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed.append(path)
            except OSError:
                continue
        if removed:
            self._logger.info("事件日志按保留天数清理轮转文件 %d 个", len(removed))
        return removed

    def _enforce_total(self) -> None:
        """总量超限时删除**最旧**的轮转文件（当前文件与状态/归档不动）。"""
        if self.max_total_bytes <= 0:
            return
        rotated = self._rotated_files()
        if self.max_files > 0 and len(rotated) > self.max_files:
            for path in rotated[:len(rotated) - self.max_files]:
                try:
                    os.remove(path)
                except OSError:
                    pass
            rotated = self._rotated_files()
        total = self._total_bytes()
        while total > self.max_total_bytes and rotated:
            victim = rotated.pop(0)
            try:
                os.remove(victim)
                total -= self._size(victim)
            except OSError:
                pass
        if self.max_files > 0:
            rotated = self._rotated_files()
            for path in rotated[:max(0, len(rotated) - self.max_files)]:
                try:
                    os.remove(path)
                except OSError:
                    pass

    # ------------------------------------------------------------ 写

    def log(self, event: str, *, level: Optional[str] = None, **fields: Any) -> bool:
        """写一条事件；级别低于阈值直接跳过（`debug` 在 `info` 阈值下不落盘）。

        返回是否真的落盘（便于测试断言）。
        """
        lvl = str(level or "info").lower()
        if level_rank(lvl) < level_rank(self.level):
            return False

        ts = float(self._clock())
        record: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "epoch": ts,
            "event": str(event),
            "level": lvl,
        }
        record.update(redact_fields(fields))
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        payload = line.encode("utf-8")

        with self._lock:
            self._ensure_counts()
            self._cleanup_expired()
            if self.max_bytes > 0:
                current = self._size(self.path)
                if current > 0 and current + len(payload) > self.max_bytes:
                    self._rotate()
            with open(self.path, "ab") as handle:
                handle.write(payload)
                handle.flush()
            self._enforce_total()
            self._counts[lvl] = self._counts.get(lvl, 0) + 1
            self._events += 1
        return True

    # ------------------------------------------------------------ 读 / 统计

    def _scan_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    lvl = str(obj.get("level") or "info").lower()
                    counts[lvl] = counts.get(lvl, 0) + 1
        except OSError:
            pass
        return counts

    def _ensure_counts(self) -> Dict[str, int]:
        """惰性建立计数基线（扫当前文件一次），之后按写入增量维护。

        轮转不清零：已写入的事件在写入时已计数，轮转只是换文件名，
        计数应当连续（这是「事件流」语义，不是「当前文件」语义）。
        """
        if self._counts is None:
            self._counts = self._scan_counts()
        return self._counts

    def stats(self) -> Dict[str, Any]:
        """统计：当前文件字节 / 轮转份数 / 总字节 / 按级别的事件计数。"""
        with self._lock:
            self._ensure_counts()
            counts = dict(self._counts)
            rotated = self._rotated_files()
            current_bytes = self._size(self.path)
            rotated_bytes = sum(self._size(p) for p in rotated)
            return {
                "path": self.path,
                "level": self.level,
                "current_bytes": current_bytes,
                "rotated_files": len(rotated),
                "rotated_bytes": rotated_bytes,
                "total_bytes": current_bytes + rotated_bytes,
                "max_bytes": self.max_bytes,
                "max_total_bytes": self.max_total_bytes,
                "retention_days": self.retention_days,
                "counts": counts,
                "events": sum(counts.values()),
                "written": self._events,
            }

    def read_events(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """读回当前文件里的事件（审计用；损坏行跳过）。"""
        out: List[Dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            return []
        if limit is not None and limit >= 0:
            return out[-limit:] if limit else []
        return out

    def iter_events(self) -> Iterator[Dict[str, Any]]:
        """逐条迭代当前文件的事件。"""
        yield from self.read_events()
