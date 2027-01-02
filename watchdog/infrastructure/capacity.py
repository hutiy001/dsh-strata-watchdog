# -*- coding: utf-8 -*-
"""capacity.py — 容量保护链（§14 / ADR-010 第 5 条）。

磁盘空间不足时的降级顺序（ADR-010 明文，优先级永远是**保状态与原文归档**）：

1. **停非关键日志**：进入冻结态后不再重复打印周期检查告警（CAPACITY_CRITICAL
   事件只在**进入**冻结态时打一条；恢复时打 CAPACITY_RECOVERED 一条）；
2. **停摘要缓存写入**：`allow_summary_cache_writes()` 变 False，
   :meth:`Summarizer._cache_store` 停止落盘（内存缓存保留，读不受影响）；
3. **冻结新压缩事务**：`allow_compaction()` 变 False，`ContextEngine.compact()`
   在规范化之后、开事务之前返回 ``skipped=capacity_frozen`` ——
   **原会话照常推理**（§14：压缩冻结不等于拒绝请求）；
4. **告警**：事件日志打 ``CAPACITY_CRITICAL``（level=error），携带缺口报告。

状态文件/原文归档/WAL 永不删除 —— :func:`capacity_guard` 只报告缺口，
清理决策属于上层且必须先检查 Manifest 引用与备份校验（§14）。

本模块只做检查与状态切换，不做周期调度；周期检查由 application.py 的
服务环线程按 ``capacity_check_sec``（默认 60s）调用 :meth:`check`。
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, Optional, Sequence

from .event_log import EventLog
from .persistence import capacity_guard

__all__ = ["CapacityMonitor"]

#: 默认磁盘保留水位（MiB，ADR-010：disk_reserve_mib 1024）
DEFAULT_DISK_RESERVE_MIB = 1024
#: 周期检查默认间隔（秒）
DEFAULT_CHECK_INTERVAL_SEC = 60.0


class CapacityMonitor:
    """磁盘容量闸门：周期检查 + 冻结状态 + 事件告警（§14 / ADR-010）。

    参数
    ----
    paths:       被检查的目录清单（取第一个存在者所在卷的可用空间）。
    reserve_mib: 磁盘保留水位 MiB；可用空间低于它即进入冻结态。
    event_log:   :class:`EventLog`（可选；None 时只 note 不落事件）。
    note:        日志回调 ``note(str)``（可选）。
    protect_paths: 报告里显式列出的受保护路径（状态/归档/WAL，永不删除）。
    """

    def __init__(self,
                 paths: Sequence[str],
                 *,
                 reserve_mib: int = DEFAULT_DISK_RESERVE_MIB,
                 event_log: Optional[EventLog] = None,
                 note: Optional[Callable[[str], None]] = None,
                 protect_paths: Sequence[str] = (),
                 clock: Callable[[], float] = time.time) -> None:
        self._paths = [os.path.abspath(os.fspath(p)) for p in (paths or ())]
        self.reserve_mib = max(0, int(reserve_mib))
        self._event_log = event_log
        self._note = note
        self._protect = [os.path.abspath(os.fspath(p)) for p in (protect_paths or ())]
        self._clock = clock
        self._lock = threading.Lock()
        self._frozen = False
        self.stats: Dict[str, Any] = {
            "checks": 0, "critical_events": 0, "recovered_events": 0,
            "frozen_now": False, "last_free_bytes": None,
            "last_check_ts": None,
        }

    # ------------------------------------------------------------ 状态

    @property
    def frozen(self) -> bool:
        """当前是否处于冻结态（磁盘低于保留水位）。"""
        with self._lock:
            return bool(self._frozen)

    def allow_compaction(self) -> bool:
        """压缩闸门：False = 冻结新压缩事务（原会话照常推理，§14）。"""
        return not self.frozen

    def allow_summary_cache_writes(self) -> bool:
        """摘要缓存落盘闸门：False = 停止缓存写入（内存缓存保留）。"""
        return not self.frozen

    # ------------------------------------------------------------ 检查

    def check(self) -> Dict[str, Any]:
        """执行一次容量检查并按需切换状态、发事件。

        返回 ``capacity_guard`` 的报告加 ``frozen`` 与 ``event`` 字段；
        任何单点失败都不抛异常（检查本身不许影响推理主链路）。
        """
        with self._lock:
            self.stats["checks"] = int(self.stats.get("checks") or 0) + 1
        path = self._pick_path()
        if path is None:
            # 没有任何可检查路径：保守视为未知，不动现有状态。
            with self._lock:
                self.stats["last_check_ts"] = self._clock()
            return {"ok": True, "free_bytes": None, "required_bytes": self.reserve_mib * (1 << 20),
                    "protected": list(self._protect), "shortfall_bytes": 0,
                    "frozen": self.frozen, "event": None, "path": None}
        report = capacity_guard(path, self.reserve_mib * (1 << 20),
                                protect_paths=self._protect)
        was_frozen = self.frozen
        now_frozen = not bool(report.get("ok"))
        event: Optional[str] = None
        if now_frozen and not was_frozen:
            event = "CAPACITY_CRITICAL"
        elif (not now_frozen) and was_frozen:
            event = "CAPACITY_RECOVERED"
        with self._lock:
            self._frozen = now_frozen
            self.stats["frozen_now"] = now_frozen
            self.stats["last_free_bytes"] = report.get("free_bytes")
            self.stats["last_check_ts"] = self._clock()
        if event == "CAPACITY_CRITICAL":
            with self._lock:
                self.stats["critical_events"] = int(self.stats.get("critical_events") or 0) + 1
            self._emit("CAPACITY_CRITICAL", "error", report)
            self._log("容量保护进入冻结态：%s" % _brief(report))
        elif event == "CAPACITY_RECOVERED":
            with self._lock:
                self.stats["recovered_events"] = int(self.stats.get("recovered_events") or 0) + 1
            self._emit("CAPACITY_RECOVERED", "info", report)
            self._log("容量保护解除冻结：%s" % _brief(report))
        elif now_frozen:
            # 冻结态中的周期检查：**停非关键日志**（ADR-010 降级序第 1 条），
            # 不再重复打印告警；状态变化见 snapshot()/stats。
            pass
        out = dict(report)
        out["frozen"] = now_frozen
        out["event"] = event
        out["path"] = path
        return out

    def snapshot(self) -> Dict[str, Any]:
        """诊断快照（无用户正文）。"""
        with self._lock:
            return {
                "paths": list(self._paths),
                "reserve_mib": self.reserve_mib,
                "frozen": bool(self._frozen),
                "protect_paths": list(self._protect),
                "stats": dict(self.stats),
            }

    # ------------------------------------------------------------ 内部

    def _pick_path(self) -> Optional[str]:
        """取第一个存在的检查路径；都不存在返回 None。"""
        for path in self._paths:
            if os.path.exists(path):
                return path
        return None

    def _emit(self, event: str, level: str, report: Dict[str, Any]) -> None:
        if self._event_log is None:
            return
        try:
            self._event_log.log(event, level=level,
                                free_bytes=report.get("free_bytes"),
                                required_bytes=report.get("required_bytes"),
                                shortfall_bytes=report.get("shortfall_bytes"),
                                protected=report.get("protected"),
                                path=report.get("path"))
        except Exception:  # noqa: BLE001 — 告警失败不许影响状态切换
            pass

    def _log(self, message: str) -> None:
        if self._note is None:
            return
        try:
            self._note(message)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ 工具

def _brief(report: Dict[str, Any]) -> str:
    free = report.get("free_bytes")
    need = report.get("required_bytes")
    gap = report.get("shortfall_bytes")
    return "free=%s required=%s shortfall=%s" % (free, need, gap)
