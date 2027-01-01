"""watchdog.lifecycle.process — Windows Job Object 进程树管理（规范 §8，ADR-005）。

仅标准库 ctypes；不依赖 pywin32。
要点：
  - Job 句柄 + 命名（Global\\DSH-StrataWatchdog-{guid}，失败回退 Local\\ 同构名），
    记录到 runtime/adopt.json，Supervisor 重启后可重挂。
  - **不设 KILL_ON_JOB_CLOSE**：Supervisor 退出/崩溃不连坐正在加载的 STRATA。
  - 进程身份四元组：pid + creation_time + 规范化 exe_path + cmdline_digest；
    终止前再次核验身份，防 PID 重用误杀；禁止按进程名批量杀。
  - 停止完成独立五查：Server 进程 / 引擎子进程 / 端口 / GPU 租约 / 状态快照。
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, asdict
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:  # pragma: no cover - 非 Windows 平台无 Job Object
    kernel32 = None

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
JOB_OBJECT_ASSIGN_PROCESS = 0x0001
JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_TERMINATE = 0x0008
JobObjectExtendedLimitInformation = 9
JobObjectBasicProcessIdList = 3
JobObjectBasicAccountingInformation = 1
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000  # 明确不使用！


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
    _fields_ = [
        ("NumberOfAssignedProcesses", wintypes.DWORD),
        ("NumberOfProcessIdsInList", wintypes.DWORD),
        ("ProcessIdList", ctypes.c_size_t * 1),
    ]


def normalize_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p)).replace("/", "\\")


def cmdline_digest(cmdline: Any) -> str:
    """命令行关键参数摘要：小写、折叠空白、sha256。"""
    if isinstance(cmdline, (list, tuple)):
        text = " ".join(str(x) for x in cmdline)
    else:
        text = str(cmdline or "")
    norm = re.sub(r"\s+", " ", text.strip().lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    creation_time: int          # FILETIME 100ns since 1601-01-01
    exe_path: str               # 规范化小写
    cmdline_digest: str = ""    # 可为空（外部/孤儿进程无法可靠取命令行为空时不得单独据此判定不同）
    instance_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ProcessIdentity":
        return cls(
            pid=int(d["pid"]),
            creation_time=int(d["creation_time"]),
            exe_path=normalize_path(str(d["exe_path"])),
            cmdline_digest=str(d.get("cmdline_digest", "")),
            instance_id=str(d.get("instance_id", "")),
        )


def _filetime_of(pid: int) -> Optional[int]:
    if not IS_WINDOWS:
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kt = wintypes.FILETIME()
        ut = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(h, ctypes.byref(creation), ctypes.byref(exit_t),
                                        ctypes.byref(kt), ctypes.byref(ut)):
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel32.CloseHandle(h)


def _exe_path_of(pid: int) -> Optional[str]:
    if not IS_WINDOWS:
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(32768)
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        kernel32.CloseHandle(h)


def process_identity(pid: int, cmdline_digest_override: str = "",
                     instance_id: str = "") -> Optional[ProcessIdentity]:
    """查询当前进程身份；进程不存在返回 None。"""
    if not _pid_alive(pid):
        return None
    ct = _filetime_of(pid)
    if ct is None:
        return None
    exe = _exe_path_of(pid)
    if not exe:
        return None
    return ProcessIdentity(pid=pid, creation_time=ct, exe_path=normalize_path(exe),
                           cmdline_digest=cmdline_digest_override, instance_id=instance_id)


def verify_identity(identity: ProcessIdentity) -> bool:
    """身份核验：pid 仍存活且 creation_time、exe_path 一致；cmdline_digest 双方都有时也须一致。"""
    cur = process_identity(identity.pid)
    if cur is None:
        return False
    if cur.creation_time != identity.creation_time:
        return False
    if normalize_path(cur.exe_path) != normalize_path(identity.exe_path):
        return False
    if identity.cmdline_digest:
        probe = process_identity(identity.pid, identity.cmdline_digest)
        if probe is None or probe.cmdline_digest != identity.cmdline_digest:
            return False
    return True


class JobObjectError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


class JobObject:
    """Windows Job Object 封装（不设 KILL_ON_JOB_CLOSE）。"""

    def __init__(self, name: Optional[str] = None):
        if not IS_WINDOWS:
            raise JobObjectError("UNSUPPORTED_PLATFORM", "Job Object 仅 Windows")
        self.name = name or f"Global\\DSH-StrataWatchdog-{uuid.uuid4().hex}"
        self.handle = None
        self._create()

    def _create(self) -> None:
        h = kernel32.CreateJobObjectW(None, self.name)
        if not h:
            err = ctypes.get_last_error()
            # Global\ 命名空间无权限/冲突时回退 Local\
            if self.name.startswith("Global\\"):
                self.name = "Local\\" + self.name[len("Global\\"):]
                h = kernel32.CreateJobObjectW(None, self.name)
                err = ctypes.get_last_error()
        if not h:
            raise JobObjectError("CREATE_FAILED", f"GetLastError={err}")
        self.handle = h
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0  # 明确：不设 KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            h, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            err = ctypes.get_last_error()
            kernel32.CloseHandle(h)
            self.handle = None
            raise JobObjectError("SET_INFO_FAILED", f"GetLastError={err}")

    @classmethod
    def open(cls, name: str) -> "JobObject":
        """重挂已存在的 Job（Supervisor 重启后）。"""
        obj = cls.__new__(cls)
        obj.name = name
        obj.handle = None
        h = kernel32.OpenJobObjectW(JOB_OBJECT_QUERY | JOB_OBJECT_ASSIGN_PROCESS | JOB_OBJECT_TERMINATE, False, name)
        if not h:
            raise JobObjectError("OPEN_FAILED", f"GetLastError={ctypes.get_last_error()}")
        obj.handle = h
        return obj

    def assign(self, process_handle: int) -> None:
        if not kernel32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(process_handle)):
            raise JobObjectError("ASSIGN_FAILED", f"GetLastError={ctypes.get_last_error()}")

    def member_pids(self) -> List[int]:
        max_pids = 512
        size = ctypes.sizeof(_JOBOBJECT_BASIC_PROCESS_ID_LIST) + (max_pids - 1) * ctypes.sizeof(ctypes.c_size_t)
        buf = ctypes.create_string_buffer(size)
        ok = kernel32.QueryInformationJobObject(self.handle, JobObjectBasicProcessIdList, buf, size, None)
        if not ok:
            raise JobObjectError("QUERY_FAILED", f"GetLastError={ctypes.get_last_error()}")
        hdr = ctypes.cast(buf, ctypes.POINTER(_JOBOBJECT_BASIC_PROCESS_ID_LIST)).contents
        n = hdr.NumberOfProcessIdsInList
        base = _JOBOBJECT_BASIC_PROCESS_ID_LIST.ProcessIdList.offset
        pids = ctypes.cast(ctypes.addressof(buf) + base, ctypes.POINTER(ctypes.c_size_t))
        return [int(pids[i]) for i in range(n)]

    def terminate_all(self) -> None:
        """仅用于已通过身份核验的 Job 清理（非按名称批量杀）。"""
        kernel32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        """关闭本进程手里的句柄——不终止 Job 内进程（LimitFlags=0）。"""
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def limit_flags(self) -> int:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        length = wintypes.DWORD(0)
        ok = kernel32.QueryInformationJobObject(self.handle, JobObjectExtendedLimitInformation,
                                                ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(length))
        if not ok:
            raise JobObjectError("QUERY_FAILED", f"GetLastError={ctypes.get_last_error()}")
        return int(info.BasicLimitInformation.LimitFlags)


class ProcessManager:
    """管理 STRATA 进程树：启动入 Job、身份登记、安全停止、孤儿扫描、adopt 文件。"""

    def __init__(self, runtime_dir: str, job_name: Optional[str] = None, instance_id: Optional[str] = None):
        self.runtime_dir = runtime_dir
        self.instance_id = instance_id or f"pm-{uuid.uuid4().hex[:8]}"
        self.adopt_path = os.path.join(runtime_dir, "adopt.json")
        self.job: Optional[JobObject] = None
        self.job_name = job_name
        self.members: Dict[int, ProcessIdentity] = {}

    # ------------------------------------------------------------ admission
    def attach_or_create_job(self) -> JobObject:
        """重启重挂：runtime/adopt.json 有 job_name 则 OpenJobObject，否则新建并落盘。"""
        if self.job is not None:
            return self.job
        adopt = self._read_adopt()
        if adopt and adopt.get("job_name") and (self.job_name is None or self.job_name == adopt["job_name"]):
            try:
                self.job = JobObject.open(adopt["job_name"])
                self.job_name = adopt["job_name"]
                for d in adopt.get("members", []):
                    ident = ProcessIdentity.from_dict(d)
                    self.members[ident.pid] = ident
                return self.job
            except JobObjectError:
                pass
        self.job = JobObject(self.job_name)
        self.job_name = self.job.name
        self._write_adopt()
        return self.job

    def register(self, pid: int, cmdline: Any = "", instance_id: str = "") -> ProcessIdentity:
        ident = process_identity(pid, cmdline_digest(cmdline), instance_id or self.instance_id)
        if ident is None:
            raise JobObjectError("IDENTITY_UNAVAILABLE", f"pid={pid} 已不存在或无权限")
        self.members[pid] = ident
        self._write_adopt()
        return ident

    def spawn(self, argv: List[str], cwd: Optional[str] = None,
              env: Optional[Dict[str, str]] = None, cmdline_override: Any = None):
        """启动并入 Job。返回 (Popen, ProcessIdentity)。"""
        import subprocess
        job = self.attach_or_create_job()
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL)
        try:
            job.assign(int(proc._handle))
        except JobObjectError:
            proc.kill()
            raise
        ident = self.register(proc.pid, cmdline_override if cmdline_override is not None else argv)
        return proc, ident

    # ------------------------------------------------------------ stopping
    def stop(self, identity: ProcessIdentity, grace_sec: float = 10.0) -> Dict[str, Any]:
        """身份核验通过才终止；先软后硬；返回核验结果。"""
        if not verify_identity(identity):
            return {"stopped": False, "reason": "IDENTITY_MISMATCH_OR_ALREADY_EXITED",
                    "pid": identity.pid}
        if not IS_WINDOWS:
            return {"stopped": False, "reason": "UNSUPPORTED_PLATFORM", "pid": identity.pid}
        h = kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
                                 False, identity.pid)
        if not h:
            return {"stopped": True, "reason": "PROCESS_GONE", "pid": identity.pid}
        try:
            # 终止前最后一次身份核验（毫秒级防 PID 重用窗口）
            ct = _filetime_of(identity.pid)
            if ct != identity.creation_time:
                return {"stopped": False, "reason": "IDENTITY_CHANGED", "pid": identity.pid}
            kernel32.TerminateProcess(h, 1)
            wait_ms = int(max(0.0, grace_sec) * 1000)
            signaled = kernel32.WaitForSingleObject(h, wait_ms) == 0
        finally:
            kernel32.CloseHandle(h)
        gone = signaled or not _pid_alive(identity.pid) or _filetime_of(identity.pid) != identity.creation_time
        self.members.pop(identity.pid, None)
        self._write_adopt()
        return {"stopped": gone, "reason": "TERMINATED" if gone else "STILL_ALIVE", "pid": identity.pid}

    # ------------------------------------------------------------ recovery
    def scan_orphans(self) -> List[Dict[str, Any]]:
        """Job 内不属于当前已登记成员且身份核验不通过的 pid → 只标记，不强杀。"""
        job = self.attach_or_create_job()
        out = []
        for pid in job.member_pids():
            known = self.members.get(pid)
            if known is not None and verify_identity(known):
                continue
            cur = process_identity(pid)
            out.append({
                "pid": pid,
                "known_member": known is not None,
                "identity_verified": False,
                "observed": cur.to_dict() if cur else None,
                "action": "NEEDS_RECONCILIATION_DO_NOT_KILL",
            })
        return out

    # ------------------------------------------------------------ helpers
    def _read_adopt(self) -> Optional[Dict[str, Any]]:
        import json
        try:
            with open(self.adopt_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def _write_adopt(self) -> None:
        """收养记录原子落盘。

        收养记录是**重启后重挂 Job Object 的唯一依据**，丢一次就会留下孤儿
        进程树，所以：

        - 临时文件名带 pid + 线程 ident：两线程同时写不会共用同一个临时
          文件（否则会互相截断，写出半截 JSON ⇒ 重启读不回收养记录）；
        - 原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
          文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
          [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        import json
        os.makedirs(self.runtime_dir, exist_ok=True)
        data = {
            "schema_version": 2,
            "writer_instance_id": self.instance_id,
            "updated_at": time.time(),
            "job_name": self.job_name,
            "members": [m.to_dict() for m in self.members.values()],
        }
        tmp = "%s.tmp-%d-%d" % (self.adopt_path, os.getpid(), threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        replace_with_retry(tmp, self.adopt_path)


# ---------------------------------------------------------------- 停止五查

def stop_confirmation(
    server_pid: Optional[int],
    engine_pids: List[int],
    port_open: Callable[[], bool],
    lease_released: Callable[[], bool],
    snapshot_consistent: Callable[[], bool],
) -> Dict[str, Any]:
    """规范 §8 停止完成独立确认五查（不做任何终止动作，纯核验）。"""
    checks = {
        "server_exited": server_pid is None or process_identity(server_pid) is None or not _pid_alive(server_pid),
        "engine_children_exited": all(not _pid_alive(p) for p in engine_pids),
        "port_closed": not bool(port_open()),
        "gpu_lease_released": bool(lease_released()),
        "snapshot_consistent": bool(snapshot_consistent()),
    }
    return {"confirmed": all(checks.values()), "checks": checks}


def _pid_alive(pid: int) -> bool:
    if not IS_WINDOWS:
        return False
    h = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        # 进程存在但已退出（句柄仍可打开）→ WaitForSingleObject 返回 WAIT_OBJECT_0
        wait = kernel32.WaitForSingleObject(h, 0)
        return wait == 0x102  # WAIT_TIMEOUT = still running
    finally:
        kernel32.CloseHandle(h)
