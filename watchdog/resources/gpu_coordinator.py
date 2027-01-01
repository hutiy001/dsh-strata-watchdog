"""watchdog.resources.gpu_coordinator — 机器级 GPU Resource Coordinator（规范 §6，ADR-003）。

文件态租约权威：runtime/gpu/lease-{group}.json + fence.ctr 单调计数器；
Named Mutex（ctypes，Local\\ 命名空间）仅保护毫秒级临界区。
语义要点：
  - 租约字段照抄规范 §6.2（含 process_identity）
  - fencing_token 持久单调递增、永不复用；旧 token 一律拒绝
  - 租约过期 ≠ GPU 已释放：旧进程身份双核验（PID+创建时间）仍存活 → QUARANTINE
  - 崩溃/重启后本地缓存作废，必须重新申请
  - 协调器不可用 → 禁止新模型启动/切换（无故障放行旁路）
  - 准入控制：free >= required_peak + peak_reserve，显存未知/峰值未声明 → 保守拒绝
  - 跨 Windows 账户/会话拓扑实测前标为不支持（Local\\ mutex 仅同会话）
"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from ..lifecycle.process import IS_WINDOWS, normalize_path, process_identity, _pid_alive

SCHEMA_VERSION = 2

LEASE_ACTIVE = "ACTIVE"
LEASE_QUARANTINE = "QUARANTINE"
LEASE_RELEASED = "RELEASED"
LEASE_EXPIRED = "EXPIRED"

WAIT_OBJECT_0 = 0x0
WAIT_ABANDONED = 0x80
WAIT_TIMEOUT = 0x102

if IS_WINDOWS:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # 64 位下必须显式声明指针宽度，避免默认 c_int 截断 HANDLE
    _k32.CreateMutexW.restype = ctypes.c_void_p
    _k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _k32.WaitForSingleObject.restype = ctypes.c_uint
    _k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _k32.ReleaseMutex.restype = ctypes.c_int
    _k32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.restype = ctypes.c_int
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
else:  # pragma: no cover
    _k32 = None


class _NamedMutex:
    """Local\\ 命名互斥体，仅保护毫秒级临界区。非 Windows 回退进程内锁。"""

    def __init__(self, name: str):
        self.name = name
        self._handle = None
        self._local = threading.Lock()

    def __enter__(self):
        if IS_WINDOWS:
            self._handle = _k32.CreateMutexW(None, False, self.name)
            if not self._handle:
                raise OSError(f"CreateMutexW failed: {ctypes.get_last_error()}")
            rc = _k32.WaitForSingleObject(self._handle, 5000)
            if rc not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                _k32.CloseHandle(self._handle)
                self._handle = None
                raise TimeoutError(f"mutex busy: {self.name}")
        else:
            if not self._local.acquire(timeout=5):
                raise TimeoutError(f"mutex busy: {self.name}")
        return self

    def __exit__(self, *exc):
        if IS_WINDOWS:
            if self._handle:
                _k32.ReleaseMutex(self._handle)
                _k32.CloseHandle(self._handle)
                self._handle = None
        else:
            self._local.release()


def _atomic_write(path: str, data: Any, *, replace_attempts: int = 12,
                  replace_backoff_sec: float = 0.01) -> None:
    """原子写：临时文件 + os.replace。

    Windows 语义坑（实测，见 docs/TESTING.zh.md 的并发用例）：
    两个线程/进程并发对**同一目标路径**执行 os.replace 时，落败方会抛
    PermissionError [WinError 5]（目标正被另一个 replace 独占）。单线程 3000 次
    零失败，双线程 300 轮命中 146 次 —— 这是 Windows 文件系统的既有行为，
    不是本模块的逻辑错误，但必须由写原语吸收，否则会从构造期冒泡成
    "两个协调器都没拿到租约" 的假象。
    这里做有限次退避重试；仍失败则原样抛出（不吞错）。
    """
    tmp = path + f".tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    last: OSError | None = None
    for attempt in range(max(1, int(replace_attempts))):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # WinError 5：目标被并发 replace 独占
            last = exc
            if attempt + 1 >= max(1, int(replace_attempts)):
                break
            time.sleep(replace_backoff_sec * (attempt + 1))
    if last is not None:
        raise last


def _atomic_write_text(path: str, text: str, *, replace_attempts: int = 12,
                       replace_backoff_sec: float = 0.01) -> None:
    """纯文本原子写（fence.ctr 用），与 _atomic_write 同样的 WinError 5 退避重试。"""
    tmp = path + f".tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    last: OSError | None = None
    for attempt in range(max(1, int(replace_attempts))):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 >= max(1, int(replace_attempts)):
                break
            time.sleep(replace_backoff_sec * (attempt + 1))
    if last is not None:
        raise last

def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def identity_is_alive(process_identity_dict: Optional[Dict[str, Any]]) -> bool:
    """按 pid + creation_time 双核验旧进程是否仍存活（租约过期≠已释放）。"""
    if not process_identity_dict:
        return False
    pid = int(process_identity_dict.get("pid", 0) or 0)
    ct = int(process_identity_dict.get("creation_time", 0) or 0)
    if pid <= 0 or ct <= 0:
        return False
    cur = process_identity(pid)
    if cur is None:
        return False
    return cur.creation_time == ct


@dataclass
class Lease:
    resource_group: str
    owner_id: str
    model_key: str
    lease_generation: int
    fencing_token: int
    acquired_at: float
    heartbeat_at: float
    expires_at: float
    process_identity: Dict[str, Any]
    state: str = LEASE_ACTIVE
    schema_version: int = SCHEMA_VERSION
    writer_instance_id: str = ""
    updated_at: float = 0.0
    revision: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "resource_group": self.resource_group,
            "owner_id": self.owner_id,
            "model_key": self.model_key,
            "lease_generation": self.lease_generation,
            "fencing_token": self.fencing_token,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
            "process_identity": dict(self.process_identity),
            "state": self.state,
            "writer_instance_id": self.writer_instance_id,
            "updated_at": self.updated_at,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Lease":
        return cls(
            resource_group=str(d["resource_group"]),
            owner_id=str(d["owner_id"]),
            model_key=str(d["model_key"]),
            lease_generation=int(d.get("lease_generation", 0)),
            fencing_token=int(d.get("fencing_token", 0)),
            acquired_at=float(d.get("acquired_at", 0)),
            heartbeat_at=float(d.get("heartbeat_at", 0)),
            expires_at=float(d.get("expires_at", 0)),
            process_identity=dict(d.get("process_identity", {})),
            state=str(d.get("state", LEASE_ACTIVE)),
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
            writer_instance_id=str(d.get("writer_instance_id", "")),
            updated_at=float(d.get("updated_at", 0)),
            revision=int(d.get("revision", 0)),
        )

    def is_active_at(self, now: float) -> bool:
        return self.state == LEASE_ACTIVE and now < self.expires_at

    def is_expired_at(self, now: float) -> bool:
        return self.state == LEASE_ACTIVE and now >= self.expires_at


class GpuCoordinatorError(Exception):
    def __init__(self, code: str, message: str = "", detail: Optional[Dict[str, Any]] = None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code
        self.detail = detail or {}


class GpuResourceCoordinator:
    def __init__(
        self,
        group: str = "gpu-group-0",
        state_dir: Optional[str] = None,
        owner_id: Optional[str] = None,
        instance_id: Optional[str] = None,
        clock: Callable[[], float] = time.time,
        vram_free_sampler: Optional[Callable[[], Optional[int]]] = None,
        peak_reserve_mib: int = 1024,
        lease_ttl_sec: float = 60.0,
        available_probe: Optional[Callable[[], bool]] = None,
    ):
        self.group = group
        self.state_dir = state_dir or os.path.join("runtime", "gpu")
        self.owner_id = owner_id or f"watchdog-{uuid.uuid4().hex[:8]}"
        self.instance_id = instance_id or self.owner_id
        self._clock = clock
        self._vram_free = vram_free_sampler
        self.peak_reserve_mib = int(peak_reserve_mib)
        self.lease_ttl_sec = float(lease_ttl_sec)
        self._available_probe = available_probe or (lambda: True)
        self._mutex = _NamedMutex(f"Local\\DSH-StrataWatchdog-GPU-{group}")
        os.makedirs(self.state_dir, exist_ok=True)
        # 重启/崩溃恢复：本地无任何有效租约缓存（不缓存 == 不能凭缓存继续操作）
        self._local_token_cache = None
        self.cross_session_topology = "NOT_SUPPORTED_UNTESTED"  # ADR-003：跨账户/会话实测前不支持
        for name, default in (("lease", None), ("queue", {"waiters": []}), ("audit", {"events": []})):
            p = self._path(name)
            if not os.path.exists(p):
                _atomic_write(p, default)

    # ------------------------------------------------------------ paths
    def _path(self, kind: str) -> str:
        fn = {
            "lease": f"lease-{self.group}.json",
            "queue": f"queue-{self.group}.json",
            "audit": f"audit-{self.group}.jsonl.json",
        }[kind]
        return os.path.join(self.state_dir, fn)

    def _fence_path(self) -> str:
        return os.path.join(self.state_dir, "fence.ctr")

    # ------------------------------------------------------------ health
    def healthy(self) -> bool:
        """协调器可用性：状态目录可写 + 探针为真。不可用 → 禁止新启动/切换（§6.3）。"""
        try:
            if not os.path.isdir(self.state_dir):
                return False
            probe_file = os.path.join(self.state_dir, f".probe-{os.getpid()}")
            with open(probe_file, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe_file)
        except OSError:
            return False
        try:
            return bool(self._available_probe())
        except Exception:
            return False

    # ------------------------------------------------------------ fence
    def _read_fence(self) -> int:
        try:
            with open(self._fence_path(), "r", encoding="utf-8") as f:
                return int(f.read().strip() or "0")
        except (OSError, ValueError):
            return 0

    def _bump_fence(self) -> int:
        nxt = self._read_fence() + 1
        _atomic_write_text(self._fence_path(), str(nxt))
        return nxt

    # ------------------------------------------------------------ lease view
    def _load_lease(self) -> Optional[Lease]:
        d = _read_json(self._path("lease"))
        return Lease.from_dict(d) if isinstance(d, dict) else None

    def _save_lease(self, lease: Lease) -> None:
        _atomic_write(self._path("lease"), lease.to_dict())

    def _audit(self, event: str, **kv) -> None:
        d = _read_json(self._path("audit")) or {"events": []}
        d["events"].append({"at": self._clock(), "event": event, "by": self.instance_id, **kv})
        # 只保留最近 500 条审计
        d["events"] = d["events"][-500:]
        _atomic_write(self._path("audit"), d)

    def status(self) -> Dict[str, Any]:
        lease = self._load_lease()
        now = self._clock()
        q = _read_json(self._path("queue")) or {"waiters": []}
        return {
            "schema_version": SCHEMA_VERSION,
            "group": self.group,
            "coordinator_available": self.healthy(),
            "cross_session_topology": self.cross_session_topology,
            "fence_counter": self._read_fence(),
            "lease": lease.to_dict() if lease else None,
            "lease_active": bool(lease and lease.is_active_at(now)),
            "lease_expired": bool(lease and lease.is_expired_at(now)),
            "waiters": list(q.get("waiters", [])),
            "writer_instance_id": self.instance_id,
            "updated_at": now,
        }

    # ------------------------------------------------------------ queue
    def _enqueue(self, model_key: str, priority: int, required_peak_mib: Optional[int]) -> int:
        q = _read_json(self._path("queue")) or {"waiters": []}
        waiters: List[Dict[str, Any]] = list(q.get("waiters", []))
        for w in waiters:
            if w.get("owner_id") == self.owner_id:
                w.update({"model_key": model_key, "priority": priority,
                          "required_peak_mib": required_peak_mib})
                break
        else:
            waiters.append({"owner_id": self.owner_id, "model_key": model_key,
                            "priority": int(priority), "requested_at": self._clock(),
                            "required_peak_mib": required_peak_mib})
        _atomic_write(self._path("queue"), {"waiters": waiters})
        return self._queue_position(waiters)

    def _queue_position(self, waiters: List[Dict[str, Any]]) -> int:
        ordered = sorted(waiters, key=lambda w: (-int(w.get("priority", 0)), float(w.get("requested_at", 0))))
        for i, w in enumerate(ordered):
            if w.get("owner_id") == self.owner_id:
                return i
        return -1

    def _dequeue(self) -> None:
        q = _read_json(self._path("queue")) or {"waiters": []}
        waiters = [w for w in q.get("waiters", []) if w.get("owner_id") != self.owner_id]
        _atomic_write(self._path("queue"), {"waiters": waiters})

    def next_candidate(self) -> Optional[Dict[str, Any]]:
        q = _read_json(self._path("queue")) or {"waiters": []}
        waiters = q.get("waiters", [])
        if not waiters:
            return None
        return sorted(waiters, key=lambda w: (-int(w.get("priority", 0)), float(w.get("requested_at", 0))))[0]

    def queued(self) -> List[Dict[str, Any]]:
        q = _read_json(self._path("queue")) or {"waiters": []}
        return sorted(q.get("waiters", []),
                      key=lambda w: (-int(w.get("priority", 0)), float(w.get("requested_at", 0))))

    # ------------------------------------------------------------ acquire
    def acquire(
        self,
        model_key: str,
        process_identity_dict: Dict[str, Any],
        required_peak_mib: Optional[int] = None,
        priority: int = 0,
        lease_ttl_sec: Optional[float] = None,
        vram_free_mib_override: Optional[int] = None,
    ) -> Dict[str, Any]:
        """申请租约。返回 {"granted": True, "lease": {...}} 或 {"granted": False, "reason": ...}。"""
        with self._mutex:
            if not self.healthy():
                # 协调器不可用 → 禁止新模型启动/切换；已运行推理可继续（不发放新租约）
                self._audit("acquire_denied", reason="COORDINATOR_UNAVAILABLE", model_key=model_key)
                return {"granted": False, "reason": "COORDINATOR_UNAVAILABLE"}

            now = self._clock()
            lease = self._load_lease()
            if lease is not None:
                if lease.is_active_at(now):
                    if (lease.owner_id == self.owner_id and lease.model_key == model_key
                            and lease.writer_instance_id == self.instance_id):
                        # 同一持有者同一实例重复申请（幂等续约）；实例不同视为重启，须走重新申请
                        lease.heartbeat_at = now
                        lease.expires_at = now + (lease_ttl_sec or self.lease_ttl_sec)
                        lease.revision += 1
                        lease.updated_at = now
                        lease.writer_instance_id = self.instance_id
                        self._save_lease(lease)
                        return {"granted": True, "lease": lease.to_dict(), "renewed": True}
                    pos = self._enqueue(model_key, priority, required_peak_mib)
                    self._audit("acquire_denied", reason="BUSY", model_key=model_key,
                                holder=lease.owner_id, fencing_token=lease.fencing_token)
                    return {"granted": False, "reason": "BUSY",
                            "holder": {"owner_id": lease.owner_id, "model_key": lease.model_key,
                                       "fencing_token": lease.fencing_token, "expires_at": lease.expires_at},
                            "queue_position": pos}
                if lease.is_expired_at(now):
                    # 租约过期 ≠ GPU 已释放：核实旧进程是否退出
                    if identity_is_alive(lease.process_identity):
                        lease.state = LEASE_QUARANTINE
                        lease.revision += 1
                        lease.updated_at = now
                        lease.writer_instance_id = self.instance_id
                        self._save_lease(lease)
                        self._audit("quarantine", reason="EXPIRED_LEASE_PROCESS_ALIVE",
                                    old_owner=lease.owner_id, old_token=lease.fencing_token)
                        return {"granted": False, "reason": "QUARANTINE",
                                "detail": "旧租约已过期但原进程仍存活，禁止新持有者启动"}
                    # 旧进程确已退出 → 过期的租约可以被新申请覆盖（但需通过准入）
                    self._audit("expired_reaped", old_owner=lease.owner_id, old_token=lease.fencing_token)

            # 准入控制（保守策略）
            if required_peak_mib is None or int(required_peak_mib) <= 0:
                self._audit("acquire_denied", reason="PEAK_UNDECLARED", model_key=model_key)
                return {"granted": False, "reason": "PEAK_UNDECLARED"}
            free = vram_free_mib_override
            if free is None and self._vram_free is not None:
                try:
                    free = self._vram_free()
                except Exception:
                    free = None
            if free is None:
                self._audit("acquire_denied", reason="VRAM_UNKNOWN", model_key=model_key)
                return {"granted": False, "reason": "VRAM_UNKNOWN"}
            needed = int(required_peak_mib) + self.peak_reserve_mib
            if int(free) < needed:
                self._audit("acquire_denied", reason="INSUFFICIENT_VRAM", model_key=model_key,
                            free_mib=int(free), needed_mib=needed)
                return {"granted": False, "reason": "INSUFFICIENT_VRAM",
                        "detail": {"free_mib": int(free), "needed_mib": needed}}

            token = self._bump_fence()
            gen = (lease.lease_generation if lease else 0) + 1
            new_lease = Lease(
                resource_group=self.group,
                owner_id=self.owner_id,
                model_key=model_key,
                lease_generation=gen,
                fencing_token=token,
                acquired_at=now,
                heartbeat_at=now,
                expires_at=now + (lease_ttl_sec or self.lease_ttl_sec),
                process_identity=dict(process_identity_dict),
                state=LEASE_ACTIVE,
                writer_instance_id=self.instance_id,
                updated_at=now,
                revision=(lease.revision if lease else 0) + 1,
            )
            self._save_lease(new_lease)
            self._dequeue()
            self._audit("granted", owner=self.owner_id, model_key=model_key,
                        fencing_token=token, lease_generation=gen)
            return {"granted": True, "lease": new_lease.to_dict()}

    # ------------------------------------------------------------ renew/release
    def renew(self, fencing_token: int, owner_id: Optional[str] = None) -> Dict[str, Any]:
        with self._mutex:
            lease = self._load_lease()
            if lease is None or lease.fencing_token != int(fencing_token):
                raise GpuCoordinatorError("STALE_TOKEN", "fencing_token 不匹配当前租约")
            if owner_id is not None and lease.owner_id != owner_id:
                raise GpuCoordinatorError("STALE_TOKEN", "owner 不匹配")
            now = self._clock()
            if lease.state != LEASE_ACTIVE or now >= lease.expires_at:
                raise GpuCoordinatorError("LEASE_NOT_ACTIVE", f"state={lease.state}")
            lease.heartbeat_at = now
            lease.expires_at = now + self.lease_ttl_sec
            lease.revision += 1
            lease.updated_at = now
            lease.writer_instance_id = self.instance_id
            self._save_lease(lease)
            return {"renewed": True, "lease": lease.to_dict()}

    def release(self, fencing_token: int, owner_id: Optional[str] = None,
                verify_process_exited: bool = True) -> Dict[str, Any]:
        with self._mutex:
            lease = self._load_lease()
            if lease is None or lease.fencing_token != int(fencing_token):
                raise GpuCoordinatorError("STALE_TOKEN", "fencing_token 不匹配当前租约")
            if owner_id is not None and lease.owner_id != owner_id:
                raise GpuCoordinatorError("STALE_TOKEN", "owner 不匹配")
            if lease.state != LEASE_ACTIVE:
                raise GpuCoordinatorError("LEASE_NOT_ACTIVE", f"state={lease.state}")
            if verify_process_exited and identity_is_alive(lease.process_identity):
                self._audit("release_pending", reason="PROCESS_STILL_ALIVE", token=lease.fencing_token)
                return {"released": False, "reason": "PROCESS_STILL_ALIVE"}
            lease.state = LEASE_RELEASED
            lease.revision += 1
            lease.updated_at = self._clock()
            lease.writer_instance_id = self.instance_id
            self._save_lease(lease)
            self._audit("released", owner=lease.owner_id, token=lease.fencing_token)
            return {"released": True, "lease": lease.to_dict()}

    def verify_token(self, fencing_token: int) -> bool:
        """生命周期动作执行前校验：当前有效租约 token 是否与持有者一致。"""
        lease = self._load_lease()
        if lease is None:
            return False
        now = self._clock()
        return lease.fencing_token == int(fencing_token) and lease.is_active_at(now)

    def require_valid_token(self, fencing_token: int) -> None:
        if not self.verify_token(fencing_token):
            raise GpuCoordinatorError("STALE_TOKEN", f"token={fencing_token} 已失效")

    def reap_expired(self) -> Dict[str, Any]:
        """过期扫描：仅标记，不擅自释放（释放需身份核验）。"""
        with self._mutex:
            lease = self._load_lease()
            if lease is None or not lease.is_expired_at(self._clock()):
                return {"reaped": False}
            alive = identity_is_alive(lease.process_identity)
            if alive:
                lease.state = LEASE_QUARANTINE
                lease.revision += 1
                lease.updated_at = self._clock()
                lease.writer_instance_id = self.instance_id
                self._save_lease(lease)
            return {"reaped": True, "process_alive": alive, "state": lease.state}


def make_process_identity_dict(identity: Any) -> Dict[str, Any]:
    """把 ProcessIdentity 转成规范 §6.2 字段命名（executable_path）。"""
    if isinstance(identity, dict):
        return {
            "pid": int(identity.get("pid", 0)),
            "creation_time": int(identity.get("creation_time", 0)),
            "executable_path": normalize_path(str(identity.get("executable_path") or identity.get("exe_path") or "")),
            "cmdline_digest": str(identity.get("cmdline_digest", "")),
        }
    return {
        "pid": int(identity.pid),
        "creation_time": int(identity.creation_time),
        "executable_path": normalize_path(identity.exe_path),
        "cmdline_digest": identity.cmdline_digest,
    }
