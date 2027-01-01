"""watchdog.proxy.inference_lease — Inference Lease Manager（规范 §9，ADR-007）。

权威数据：runtime/leases/{lease_id}.json（单文件单租约，临时文件 + fsync + os.replace）。
要点：
  - 每个推理请求进入 Proxy 即登记，关联 request_id / model_instance / started_at /
    last_activity / client_state / upstream_state；完成/失败/断开在 finally 释放。
  - SSE 期间保持有效：连接在线且 ACTIVE 的请求只要未超过绝对上限 started_at + max_request_sec
    就持续阻断卸载——chunk 空窗（思考停顿）不判空闲；绝对上限到点即 STALE（不可无限延长）。
  - chunk_idle_timeout 只用于"非连接在线"态（客户端断开但上游未知/刚断开）的残余保护：
    在 last_activity + chunk_idle 之前仍保护，之后由恢复宽限期 recovery_protected_until 接管。
  - 存在任一有效"用户"推理租约时阻止空闲卸载/切换；probe/health 单独计量，不阻卸载。
  - 崩溃恢复：从磁盘载入所有未释放租约进入保守宽限期（recovery_grace_sec），
    无法确认上游已停止前不得卸载；reconcile(upstream_active=False) 才释放。
  - 泄漏清理：超过双上限的租约标 STALE 并进入核查（宽限期后不再阻塞）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry, unique_tmp_path

SCHEMA_VERSION = 2

SOURCE_USER = "user"
SOURCE_PROBE = "probe"
SOURCE_HEALTH = "health"
VALID_SOURCES = (SOURCE_USER, SOURCE_PROBE, SOURCE_HEALTH)

STATE_ACTIVE = "ACTIVE"
STATE_STALE = "STALE"
STATE_RELEASED = "RELEASED"

CLIENT_CONNECTED = "connected"
CLIENT_DISCONNECTED = "disconnected"
CLIENT_UNKNOWN = "unknown"

UPSTREAM_IDLE = "idle"          # 尚未连上/尚未发出
UPSTREAM_ACTIVE = "active"      # 上游已接受请求，响应中
UPSTREAM_UNKNOWN = "unknown"    # 无法确认上游是否仍在执行
UPSTREAM_CLOSED = "closed"      # 确认已结束/已关闭
UPSTREAM_CONFIRMED_STOPPED = "confirmed_stopped"


@dataclass
class LeasePolicy:
    max_request_sec: float = 3600.0
    chunk_idle_timeout: float = 300.0
    recovery_grace_sec: float = 600.0
    heartbeat_flush_sec: float = 15.0


@dataclass
class InferenceLease:
    lease_id: str
    request_id: str
    model_key: str
    model_instance: str
    source_class: str
    started_at: float
    last_activity: float
    client_state: str = CLIENT_CONNECTED
    upstream_state: str = UPSTREAM_IDLE
    state: str = STATE_ACTIVE
    max_request_sec: float = 3600.0
    chunk_idle_timeout: float = 300.0
    recovery_protected_until: float = 0.0
    confirmed_stopped: bool = False
    released_at: float = 0.0
    release_reason: str = ""
    writer_instance_id: str = ""
    schema_version: int = SCHEMA_VERSION
    revision: int = 1
    updated_at: float = 0.0

    def protection_deadline(self) -> float:
        """绝对上限：started_at + max_request_sec（超长请求不可永久存在）。"""
        return self.started_at + self.max_request_sec

    def idle_deadline(self) -> float:
        """残余保护期限：last_activity + chunk_idle_timeout（仅用于非连接在线态）。"""
        return self.last_activity + self.chunk_idle_timeout

    def blocks_unload(self, now: float) -> bool:
        if self.source_class != SOURCE_USER:
            return False
        if self.state == STATE_RELEASED or self.confirmed_stopped:
            return False
        if (self.client_state == CLIENT_CONNECTED and self.state == STATE_ACTIVE
                and now < self.protection_deadline()):
            return True
        if now < self.recovery_protected_until:
            return True
        if (self.state == STATE_ACTIVE and now < self.protection_deadline()
                and now < self.idle_deadline()):
            return True
        return False

    def is_stale(self, now: float) -> bool:
        if self.state != STATE_ACTIVE:
            return False
        if now >= self.protection_deadline():
            return True
        if (self.client_state != CLIENT_CONNECTED and now >= self.idle_deadline()
                and now >= self.recovery_protected_until):
            return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "request_id": self.request_id,
            "model_key": self.model_key,
            "model_instance": self.model_instance,
            "source_class": self.source_class,
            "started_at": self.started_at,
            "last_activity": self.last_activity,
            "client_state": self.client_state,
            "upstream_state": self.upstream_state,
            "state": self.state,
            "max_request_sec": self.max_request_sec,
            "chunk_idle_timeout": self.chunk_idle_timeout,
            "recovery_protected_until": self.recovery_protected_until,
            "confirmed_stopped": self.confirmed_stopped,
            "released_at": self.released_at,
            "release_reason": self.release_reason,
            "writer_instance_id": self.writer_instance_id,
            "revision": self.revision,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "InferenceLease":
        return cls(
            lease_id=str(d["lease_id"]),
            request_id=str(d.get("request_id", "")),
            model_key=str(d.get("model_key", "")),
            model_instance=str(d.get("model_instance", "")),
            source_class=str(d.get("source_class", SOURCE_USER)),
            started_at=float(d.get("started_at", 0)),
            last_activity=float(d.get("last_activity", 0)),
            client_state=str(d.get("client_state", CLIENT_CONNECTED)),
            upstream_state=str(d.get("upstream_state", UPSTREAM_IDLE)),
            state=str(d.get("state", STATE_ACTIVE)),
            max_request_sec=float(d.get("max_request_sec", 3600.0)),
            chunk_idle_timeout=float(d.get("chunk_idle_timeout", 300.0)),
            recovery_protected_until=float(d.get("recovery_protected_until", 0.0)),
            confirmed_stopped=bool(d.get("confirmed_stopped", False)),
            released_at=float(d.get("released_at", 0.0)),
            release_reason=str(d.get("release_reason", "")),
            writer_instance_id=str(d.get("writer_instance_id", "")),
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
            revision=int(d.get("revision", 1)),
            updated_at=float(d.get("updated_at", 0.0)),
        )


class InferenceLeaseError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


class InferenceLeaseManager:
    """唯一写入者：Inference Lease Manager（ADR-001 / ADR-007）。线程安全。"""

    def __init__(
        self,
        lease_dir: str = "runtime/leases",
        instance_id: Optional[str] = None,
        clock: Callable[[], float] = time.time,
        policy: Optional[LeasePolicy] = None,
        on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self.lease_dir = lease_dir
        self.instance_id = instance_id or f"proxy-{uuid.uuid4().hex[:8]}"
        self._clock = clock
        self.policy = policy or LeasePolicy()
        self._on_event = on_event
        self._lock = threading.RLock()
        self._leases: Dict[str, InferenceLease] = {}
        self._stats = {"released": 0, "stale": 0, "recovered": 0, "unknown_upstream": 0}
        self._last_flush = 0.0
        os.makedirs(self.lease_dir, exist_ok=True)

    # ------------------------------------------------------------ helpers
    def _path(self, lease_id: str) -> str:
        return os.path.join(self.lease_dir, f"{lease_id}.json")

    def _write(self, lease: InferenceLease) -> None:
        """租约文件原子落盘。

        临时文件名带 pid + 进程级唯一序号（由基础设施层 `unique_tmp_path()`
        提供，保证进程内唯一），原子切换走基础设施层共享原语
        `replace_with_retry()`：Windows 上目标文件正被另一个 replace 独占时，
        落败方会拿到 `PermissionError: [WinError 5]`，由原语做有限次退避重试
        （重试耗尽仍原样抛出，不吞错）。
        """
        path = self._path(lease.lease_id)
        if lease.state == STATE_RELEASED:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            return
        tmp = unique_tmp_path(path)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lease.to_dict(), f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        replace_with_retry(tmp, path)

    def _emit(self, event: str, lease: InferenceLease, **kv) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event, {"at": self._clock(), "lease_id": lease.lease_id,
                                   "request_id": lease.request_id, "source_class": lease.source_class, **kv})
        except Exception:
            pass

    def _get(self, lease_id: str) -> InferenceLease:
        lease = self._leases.get(lease_id)
        if lease is None:
            raise InferenceLeaseError("LEASE_NOT_FOUND", lease_id)
        return lease

    # ------------------------------------------------------------ lifecycle
    def register(
        self,
        request_id: str,
        model_key: str = "",
        model_instance: str = "",
        source_class: str = SOURCE_USER,
        client_state: str = CLIENT_CONNECTED,
        upstream_state: str = UPSTREAM_IDLE,
    ) -> InferenceLease:
        if source_class not in VALID_SOURCES:
            raise InferenceLeaseError("BAD_SOURCE_CLASS", str(source_class))
        now = self._clock()
        with self._lock:
            lease = InferenceLease(
                lease_id=uuid.uuid4().hex,
                request_id=request_id or uuid.uuid4().hex,
                model_key=model_key,
                model_instance=model_instance,
                source_class=source_class,
                started_at=now,
                last_activity=now,
                client_state=client_state,
                upstream_state=upstream_state,
                max_request_sec=self.policy.max_request_sec,
                chunk_idle_timeout=self.policy.chunk_idle_timeout,
                writer_instance_id=self.instance_id,
                updated_at=now,
            )
            self._leases[lease.lease_id] = lease
            self._write(lease)
        self._emit("registered", lease)
        return lease

    def touch(self, lease_id: str) -> InferenceLease:
        """chunk 热路径：仅更新内存 last_activity（不做磁盘 IO）。"""
        with self._lock:
            lease = self._get(lease_id)
            now = self._clock()
            lease.last_activity = now
            lease.updated_at = now
            return lease

    def set_upstream_state(self, lease_id: str, upstream_state: str,
                           client_state: Optional[str] = None) -> InferenceLease:
        with self._lock:
            lease = self._get(lease_id)
            lease.upstream_state = upstream_state
            if client_state is not None:
                lease.client_state = client_state
            lease.revision += 1
            lease.updated_at = self._clock()
            if lease.state != STATE_RELEASED:
                self._write(lease)
            return lease

    def mark_upstream_unknown(self, lease_id: str, client_state: Optional[str] = None,
                              reason: str = "upstream_unconfirmed") -> InferenceLease:
        """客户端断开/崩溃且无法确认上游已停止：保持保护至宽限期，不释放。"""
        with self._lock:
            lease = self._get(lease_id)
            now = self._clock()
            lease.client_state = client_state or CLIENT_DISCONNECTED
            lease.upstream_state = UPSTREAM_UNKNOWN
            lease.recovery_protected_until = max(lease.recovery_protected_until,
                                                 now + self.policy.recovery_grace_sec)
            lease.revision += 1
            lease.updated_at = now
            self._stats["unknown_upstream"] += 1
            self._write(lease)
        self._emit("upstream_unknown", lease, reason=reason)
        return lease

    def flush(self) -> int:
        """心跳落盘：周期调用（heartbeat_flush_sec），不在 chunk 热路径。"""
        now = self._clock()
        n = 0
        with self._lock:
            if now - self._last_flush < self.policy.heartbeat_flush_sec:
                return 0
            self._last_flush = now
            for lease in self._leases.values():
                if lease.state != STATE_RELEASED:
                    lease.writer_instance_id = self.instance_id
                    self._write(lease)
                    n += 1
        return n

    def release(self, lease_id: str, reason: str = "completed") -> bool:
        now = self._clock()
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return False
            if lease.state == STATE_RELEASED:
                return False
            lease.state = STATE_RELEASED
            lease.released_at = now
            lease.release_reason = reason
            lease.client_state = CLIENT_DISCONNECTED if lease.client_state == CLIENT_CONNECTED else lease.client_state
            if lease.upstream_state not in (UPSTREAM_UNKNOWN,):
                lease.upstream_state = UPSTREAM_CLOSED
            lease.updated_at = now
            lease.revision += 1
            self._write(lease)
            self._stats["released"] += 1
        self._emit("released", lease, reason=reason)
        return True

    # ------------------------------------------------------------ recovery
    def recover_from_disk(self) -> List[InferenceLease]:
        """进程重启：载入磁盘上未释放的租约，全部进入保守宽限期（上游状态未知）。"""
        now = self._clock()
        recovered: List[InferenceLease] = []
        with self._lock:
            try:
                names = [n for n in os.listdir(self.lease_dir)
                         if n.endswith(".json") and not n.endswith(".tmp")]
            except FileNotFoundError:
                names = []
            for name in names:
                p = os.path.join(self.lease_dir, name)
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    lease = InferenceLease.from_dict(d)
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    continue
                if lease.state == STATE_RELEASED or lease.confirmed_stopped:
                    continue
                if lease.source_class != SOURCE_USER:
                    # 非用户租约不跨进程保护，清理掉
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                    continue
                lease.writer_instance_id = self.instance_id
                lease.upstream_state = UPSTREAM_UNKNOWN
                lease.client_state = CLIENT_UNKNOWN
                lease.recovery_protected_until = max(lease.recovery_protected_until,
                                                     now + self.policy.recovery_grace_sec)
                if now >= lease.protection_deadline():
                    lease.state = STATE_STALE
                    self._stats["stale"] += 1
                lease.revision += 1
                lease.updated_at = now
                self._leases[lease.lease_id] = lease
                self._write(lease)
                recovered.append(lease)
                self._stats["recovered"] += 1
        for lease in recovered:
            self._emit("recovered", lease, protected_until=lease.recovery_protected_until)
        return recovered

    def reconcile(self, lease_id: str, upstream_active: Optional[bool]) -> InferenceLease:
        """恢复核查：False=确认上游已停止→释放；True=仍在执行→保持保护；None=仍未知→维持宽限。"""
        with self._lock:
            lease = self._get(lease_id)
            now = self._clock()
            if upstream_active is False:
                lease.confirmed_stopped = True
                lease.upstream_state = UPSTREAM_CONFIRMED_STOPPED
                lease.state = STATE_RELEASED
                lease.released_at = now
                lease.release_reason = "reconciled_stopped"
                lease.revision += 1
                lease.updated_at = now
                self._write(lease)
                self._stats["released"] += 1
                self._emit("reconciled", lease, upstream_active=False)
                return lease
            if upstream_active is True:
                lease.upstream_state = UPSTREAM_ACTIVE
                lease.recovery_protected_until = now + self.policy.recovery_grace_sec
            lease.revision += 1
            lease.updated_at = now
            self._write(lease)
            self._emit("reconciled", lease, upstream_active=upstream_active)
            return lease

    def sweep(self, now: Optional[float] = None) -> List[str]:
        """泄漏清理：超过绝对上限，或非连接在线态且 idle+宽限均已过的租约标 STALE（仍保护至宽限结束）。"""
        now = self._clock() if now is None else now
        stale: List[str] = []
        with self._lock:
            for lease in self._leases.values():
                if lease.source_class != SOURCE_USER or lease.confirmed_stopped:
                    continue
                if lease.is_stale(now):
                    lease.state = STATE_STALE
                    lease.recovery_protected_until = max(lease.recovery_protected_until,
                                                         now + self.policy.recovery_grace_sec)
                    lease.revision += 1
                    lease.updated_at = now
                    self._stats["stale"] += 1
                    self._write(lease)
                    stale.append(lease.lease_id)
        for lid in stale:
            self._emit("stale", self._leases[lid], reason="exceeded_max_duration")
        return stale

    # ------------------------------------------------------------ queries
    def blocking_leases(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = self._clock() if now is None else now
        with self._lock:
            return [l.to_dict() for l in self._leases.values() if l.blocks_unload(now)]

    def has_active_user_lease(self, now: Optional[float] = None) -> bool:
        now = self._clock() if now is None else now
        with self._lock:
            return any(l.blocks_unload(now) for l in self._leases.values())

    def unload_gate(self, now: Optional[float] = None) -> Dict[str, Any]:
        """卸载/切换门禁：返回 {"allowed": bool, "reason": "BUSY"|"OK", "leases": [...]}。"""
        blocking = self.blocking_leases(now)
        if blocking:
            return {"allowed": False, "reason": "BUSY",
                    "leases": [{"lease_id": b["lease_id"], "request_id": b["request_id"],
                                "model_instance": b["model_instance"],
                                "client_state": b["client_state"],
                                "upstream_state": b["upstream_state"],
                                "started_at": b["started_at"],
                                "recovery_protected_until": b["recovery_protected_until"]}
                               for b in blocking]}
        return {"allowed": True, "reason": "OK", "leases": []}

    def get(self, lease_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            lease = self._leases.get(lease_id)
            return lease.to_dict() if lease else None

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = self._clock() if now is None else now
        with self._lock:
            leases = [l.to_dict() for l in self._leases.values()]
            blocking = [l.lease_id for l in self._leases.values() if l.blocks_unload(now)]
            revision = sum(l.revision for l in self._leases.values())
            return {
                "schema_version": SCHEMA_VERSION,
                "writer_instance_id": self.instance_id,
                "revision": revision,
                "updated_at": now,
                "lease_dir": self.lease_dir,
                "policy": {
                    "max_request_sec": self.policy.max_request_sec,
                    "chunk_idle_timeout": self.policy.chunk_idle_timeout,
                    "recovery_grace_sec": self.policy.recovery_grace_sec,
                },
                "leases": leases,
                "active_count": sum(1 for l in leases if l["state"] != STATE_RELEASED),
                "blocking_count": len(blocking),
                "blocking_lease_ids": blocking,
                "stats": dict(self._stats),
            }
