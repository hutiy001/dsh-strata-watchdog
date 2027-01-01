"""watchdog.control.commands — ADR-006 命令协议参考实现。

持久化命令记录（规范 §5.2 Schema）、每资源域顺序、幂等去重、
状态单调迁移、取消三态、超时语义（超时≠停止）、backpressure、
崩溃恢复标记 UNKNOWN_NEEDS_RECONCILIATION。

设计约束：仅标准库；每命令单文件 + 原子改名；无第三方依赖（ADR-012）。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry, unique_tmp_path

SCHEMA_VERSION = 2

STATUS_ACCEPTED = "ACCEPTED"
STATUS_RUNNING = "RUNNING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"
STATUS_UNKNOWN = "UNKNOWN_NEEDS_RECONCILIATION"

TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED})

# 状态单调迁移表（§5.3）。UNKNOWN 是恢复态：允许 reconciliation 落终态，
# 或经证据复核回到 RUNNING，或重新入列 ACCEPTED。
_ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    STATUS_ACCEPTED: frozenset({STATUS_RUNNING, STATUS_CANCELLED, STATUS_FAILED, STATUS_UNKNOWN}),
    STATUS_RUNNING: frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED, STATUS_UNKNOWN}),
    STATUS_UNKNOWN: frozenset({STATUS_ACCEPTED, STATUS_RUNNING, STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED}),
    STATUS_COMPLETED: frozenset(),
    STATUS_FAILED: frozenset(),
    STATUS_CANCELLED: frozenset(),
}


class CommandError(Exception):
    """协议违例（QUEUE_FULL / DOMAIN_BUSY / BAD_TRANSITION / NOT_FOUND / ...）。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


def domain_of(command: str, target: str) -> str:
    """资源域 = 命令动词域 + 目标（§5.3 同域串行）。"""
    return f"{command.split('.', 1)[0]}:{target}"


def _now() -> float:
    return time.time()


def _new_id() -> str:
    return str(uuid.uuid4())


class CommandDispatcher:
    """文件态命令队列。dir 目录即持久化队列本体；实例可安全并发重建。"""

    def __init__(
        self,
        dir: str,
        instance_id: Optional[str] = None,
        clock: Callable[[], float] = _now,
        max_pending: int = 32,
        idempotency_window_sec: float = 60.0,
    ):
        self.dir = dir
        self.instance_id = instance_id or f"disp-{_new_id()[:8]}"
        self._clock = clock
        self.max_pending = max_pending
        self.idempotency_window_sec = idempotency_window_sec
        os.makedirs(self.dir, exist_ok=True)
        # 幂等索引热路径缓存：key -> (created_at, request_id)
        self._idem: Dict[str, tuple] = {}

    # ------------------------------------------------------------------ io

    def _path(self, seq: int, request_id: str) -> str:
        return os.path.join(self.dir, f"{seq:08d}-{request_id}.json")

    def _path_of(self, record: Dict[str, Any]) -> str:
        return self._path(record["sequence"], record["request_id"])

    def _atomic_write(self, path: str, record: Dict[str, Any]) -> None:
        """命令记录原子落盘。

        临时文件名带 pid + 进程级唯一序号：同一进程内两个线程写同一条命令
        记录时不会共用同一个临时文件（否则会互相截断，写出半截 JSON）。

        唯一性由基础设施层原语 `unique_tmp_path()` 提供 —— **不要**在这里
        自己拼 `threading.get_ident()`：那个 id 可被系统回收并重新分配
        （实测 8 个线程只有 2 个不同 ident → 撞名）。

        原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
        文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
        [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        tmp = unique_tmp_path(path)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        try:
            replace_with_retry(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _iter_files(self) -> List[str]:
        self._cleanup_stale_tmp()
        return sorted(
            os.path.join(self.dir, n)
            for n in os.listdir(self.dir)
            if n.endswith(".json") and ".tmp" not in n
        )

    def _cleanup_stale_tmp(self, older_than_sec: float = 600.0) -> None:
        """清理本模块遗留的 `.tmp-*` 残骸。

        临时文件带 pid + 线程 ident（见 `_atomic_write`），进程被强杀 / 断电
        时会留下残骸；它们既不是命令记录，又会干扰目录扫描。持锁/持队列
        语义之外**只删 10 分钟前的**——本进程正在写的临时文件一定是新的。
        """
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        now = time.time()
        for name in names:
            if ".tmp" not in name:
                continue
            full = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(full) < older_than_sec:
                    continue
                os.unlink(full)
            except OSError:
                pass

    def _load(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def all_records(self) -> List[Dict[str, Any]]:
        recs = [r for r in (self._load(p) for p in self._iter_files()) if r]
        recs.sort(key=lambda r: (r.get("sequence", 0), r.get("created_at", 0)))
        return recs

    def _next_seq(self) -> int:
        seq = 0
        for name in os.listdir(self.dir):
            if name.endswith(".json"):
                try:
                    seq = max(seq, int(name.split("-", 1)[0]))
                except ValueError:
                    continue
        return seq + 1

    # -------------------------------------------------------------- submit

    def submit(
        self,
        command: str,
        target: str,
        idempotency_key: Optional[str] = None,
        deadline_sec: Optional[float] = None,
        fencing_token: int = 0,
    ) -> Dict[str, Any]:
        now = self._clock()

        if idempotency_key:
            existing = self._find_idempotent(idempotency_key, now)
            if existing is not None:
                return existing

        pending = sum(1 for r in self.all_records() if r["status"] == STATUS_ACCEPTED)
        if pending >= self.max_pending:
            raise CommandError("QUEUE_FULL", f"pending={pending} max={self.max_pending}")

        record = {
            "schema_version": SCHEMA_VERSION,
            "request_id": _new_id(),
            "operation_id": _new_id(),
            "idempotency_key": idempotency_key,
            "sequence": self._next_seq(),
            "command": command,
            "target": target,
            "domain": domain_of(command, target),
            "status": STATUS_ACCEPTED,
            "created_at": now,
            "deadline_at": (now + deadline_sec) if deadline_sec else None,
            "fencing_token": fencing_token,
            "result": None,
            "error": None,
            "writer_instance_id": self.instance_id,
            "revision": 1,
            "updated_at": now,
            "cancel_requested": False,
            "history": [{"status": STATUS_ACCEPTED, "at": now, "by": self.instance_id}],
        }
        self._atomic_write(self._path_of(record), record)
        if idempotency_key:
            self._idem[idempotency_key] = (now, record["request_id"])
        return record

    def _find_idempotent(self, key: str, now: float) -> Optional[Dict[str, Any]]:
        hit = self._idem.get(key)
        if hit and now - hit[0] <= self.idempotency_window_sec:
            rec = self.get(hit[1])
            if rec is not None:
                return rec
        # 冷路径：磁盘扫描（进程重建后缓存丢失仍能去重）
        for rec in self.all_records():
            if rec.get("idempotency_key") == key:
                if now - rec.get("created_at", 0) <= self.idempotency_window_sec:
                    self._idem[key] = (rec["created_at"], rec["request_id"])
                    return rec
        return None

    # ---------------------------------------------------------------- get

    def get(self, request_id: str) -> Optional[Dict[str, Any]]:
        suffix = f"-{request_id}.json"
        for name in os.listdir(self.dir):
            if name.endswith(suffix):
                return self._load(os.path.join(self.dir, name))
        return None

    # ------------------------------------------------- ordering / executor

    def next_ready(self, domain: str) -> Optional[Dict[str, Any]]:
        """同域串行：存在 RUNNING 则阻塞队列；否则给出 sequence 最小的 ACCEPTED。"""
        recs = [r for r in self.all_records() if r.get("domain") == domain]
        if any(r["status"] == STATUS_RUNNING for r in recs):
            return None
        accepted = [r for r in recs if r["status"] == STATUS_ACCEPTED]
        return min(accepted, key=lambda r: r["sequence"]) if accepted else None

    def mark_running(self, request_id: str, operation_id: Optional[str] = None) -> Dict[str, Any]:
        rec = self._require(request_id)
        domain = rec["domain"]
        for other in self.all_records():
            if other["domain"] == domain and other["status"] == STATUS_RUNNING and other["request_id"] != request_id:
                raise CommandError("DOMAIN_BUSY", f"{domain} 已有 RUNNING {other['request_id']}")
        return self._transition(rec, STATUS_RUNNING, extra={"operation_id": operation_id or rec["operation_id"]})

    def complete(self, request_id: str, result: Any = None) -> Dict[str, Any]:
        return self._transition(self._require(request_id), STATUS_COMPLETED, extra={"result": result})

    def fail(self, request_id: str, error: Any) -> Dict[str, Any]:
        return self._transition(self._require(request_id), STATUS_FAILED, extra={"error": error})

    # ------------------------------------------------------------- cancel

    def cancel(self, request_id: str) -> str:
        """取消三态（§5.3）：queued 直接取消 / running 仅请求中止 / terminal 幂等返回。

        返回 'cancelled_queued' | 'cancel_requested' | 'already_terminal:<status>'
        """
        rec = self._require(request_id)
        if rec["status"] == STATUS_ACCEPTED:
            self._transition(rec, STATUS_CANCELLED, extra={"error": "cancelled_queued"})
            return "cancelled_queued"
        if rec["status"] == STATUS_RUNNING:
            rec = dict(rec, cancel_requested=True)
            rec["revision"] += 1
            rec["updated_at"] = self._clock()
            self._atomic_write(self._path_of(rec), rec)
            return "cancel_requested"
        return f"already_terminal:{rec['status']}"

    def is_cancel_requested(self, request_id: str) -> bool:
        rec = self._require(request_id)
        return bool(rec.get("cancel_requested")) and rec["status"] == STATUS_RUNNING

    def confirm_cancel(self, request_id: str) -> Dict[str, Any]:
        """执行器确认底层已停止后调用——RUNNING → CANCELLED（'已确认停止'）。"""
        rec = self._require(request_id)
        if rec["status"] != STATUS_RUNNING:
            raise CommandError("BAD_STATE", f"confirm_cancel 需 RUNNING，现为 {rec['status']}")
        return self._transition(rec, STATUS_CANCELLED, extra={"error": "cancel_confirmed"})

    # ------------------------------------------------------------ merge

    def supersede(self, request_id: str, by_request_id: str) -> Dict[str, Any]:
        """合并尚未开始的可覆盖命令（§5.3）：保留审计记录。"""
        rec = self._require(request_id)
        if rec["status"] != STATUS_ACCEPTED:
            raise CommandError("NOT_SUPERSEDABLE", f"status={rec['status']}")
        return self._transition(
            rec, STATUS_CANCELLED, extra={"superseded_by": by_request_id, "error": "superseded"}
        )

    # --------------------------------------------------------- recovery

    def recover(self) -> List[Dict[str, Any]]:
        """崩溃重启：所有 RUNNING → UNKNOWN_NEEDS_RECONCILIATION（§5.3）。"""
        moved = []
        for rec in self.all_records():
            if rec["status"] == STATUS_RUNNING:
                moved.append(self._transition(rec, STATUS_UNKNOWN, extra={"error": "recovered_needs_reconciliation"}))
        return moved

    def reconcile(
        self, request_id: str, to_status: str, result: Any = None, error: Any = None
    ) -> Dict[str, Any]:
        """恢复器按现场证据落定：UNKNOWN → 终态 / 复核回 RUNNING / 重新入列。"""
        rec = self._require(request_id)
        if rec["status"] != STATUS_UNKNOWN:
            raise CommandError("BAD_STATE", f"reconcile 需 UNKNOWN，现为 {rec['status']}")
        if to_status not in _ALLOWED_TRANSITIONS[STATUS_UNKNOWN]:
            raise CommandError("BAD_TRANSITION", f"UNKNOWN -> {to_status}")
        return self._transition(rec, to_status, extra={"result": result, "error": error})

    # --------------------------------------------------------- deadline

    def is_caller_timed_out(self, request_id: str) -> bool:
        """超时只表示调用方等待超时，不表示操作停止（§5.3）。状态不受影响。"""
        rec = self._require(request_id)
        return rec.get("deadline_at") is not None and self._clock() > rec["deadline_at"]

    # ---------------------------------------------------------- internal

    def _require(self, request_id: str) -> Dict[str, Any]:
        rec = self.get(request_id)
        if rec is None:
            raise CommandError("NOT_FOUND", request_id)
        return rec

    def _transition(
        self, rec: Dict[str, Any], to_status: str, extra: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        cur = rec["status"]
        if to_status not in _ALLOWED_TRANSITIONS[cur]:
            raise CommandError("BAD_TRANSITION", f"{cur} -> {to_status}")
        rec = dict(rec)
        if extra:
            for k, v in extra.items():
                if v is not None or k == "error":
                    rec[k] = v
        rec["status"] = to_status
        rec["revision"] = rec.get("revision", 1) + 1
        rec["updated_at"] = self._clock()
        rec["writer_instance_id"] = self.instance_id
        rec["history"] = list(rec.get("history", [])) + [
            {"status": to_status, "at": rec["updated_at"], "by": self.instance_id}
        ]
        self._atomic_write(self._path_of(rec), rec)
        return rec
