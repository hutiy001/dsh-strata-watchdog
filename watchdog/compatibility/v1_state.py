# -*- coding: utf-8 -*-
"""watchdog.compatibility.v1_state — V2 状态聚合 → V1 17 键心跳 / V1 request.json ↔ ADR-006 命令投影。

**删除条件：验收 G4 双项目全绿后独立 PR 移除（ADR-011）。**

冻结面（ADR-011 决策 1）：`runtime/heartbeat.json`（**恰好 17 个键**）与
`runtime/request.json`（``{"action": "start"|"stopped", "model_key": str|None,
"last_use": float}``）的协议在迁移期间**只增不改名**。本模块负责：

1. **V2 状态聚合 → V1 17 键心跳**：V2 的新状态来源是生命周期快照
   （``LifecycleMachine.snapshot()``）+ 健康聚合（``aggregate_health``）+ GPU 租约
   （``Lease.to_dict()``）+ 推理租约（``InferenceLease.to_dict()``），
   这些**新字段一律不得泄漏进 V1 心跳**——键集合必须**恰好**等于
   ``V1_HEARTBEAT_KEYS``（多一个少一个都算错，旧插件会读到不认识的键）。
2. **双向投影**：V1 ``request.json`` ↔ ADR-006 命令记录（``watchdog/control/commands.py``
   的记录结构，字段名逐一对齐，**不臆造字段**）。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..infrastructure.persistence import replace_with_retry

__all__ = [
    "V1_HEARTBEAT_KEYS",
    "V1_REQUEST_KEYS",
    "DEFAULT_INTERNAL_PORT",
    "DEFAULT_PROXY_PORT",
    "DEFAULT_BASE_URL",
    "to_v1_heartbeat",
    "write_v1_heartbeat",
    "project_command_to_v1_request",
    "project_v1_request_to_command",
]

#: V1 心跳的 **17 个键**（顺序即 V1 `watchdog_service.py` 的写出顺序）。
#: 多一个少一个都是破坏冻结面 —— 旧插件按固定键读。
V1_HEARTBEAT_KEYS = (
    "watchdog_pid",
    "watchdog_alive",
    "heartbeat_at",
    "running",
    "healthy",
    "server_pid",
    "model_id",
    "model_key",
    "internal_port",
    "proxy_port",
    "base_url",
    "uptime_sec",
    "idle_sec",
    "idle_remaining_sec",
    "idle_timeout_sec",
    "auto_unload_on_idle",
    "log_path",
)

#: V1 `runtime/request.json` 的键集合（冻结面）。
V1_REQUEST_KEYS = ("action", "model_key", "last_use")

DEFAULT_INTERNAL_PORT = 11501
DEFAULT_PROXY_PORT = 11500
DEFAULT_BASE_URL = "http://127.0.0.1:11500/v1"

#: ADR-006 命令动词 → V1 request.json 的 action。
#: 「启动/加载/切换」→ start；「停止/卸载」→ stopped；其余命令没有 V1 等价物。
_START_COMMANDS = ("model.load", "model.switch", "server.start", "server.restart")
_STOP_COMMANDS = ("model.unload", "server.stop")


# --------------------------------------------------------------------- 小工具

def _first(agg: Dict[str, Any], *paths: Tuple[str, ...]) -> Any:
    """按候选路径依次取值（第一个非 None 的命中）。"""
    for path in paths:
        node: Any = agg
        ok = True
        for key in path:
            if isinstance(node, dict) and key in node:
                node = node[key]
            else:
                ok = False
                break
        if ok and node is not None:
            return node
    return None


def _as_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None:
            return default
        return round(float(value), 1)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------- 心跳

def to_v1_heartbeat(
    aggregate: Dict[str, Any],
    *,
    internal_port: int = DEFAULT_INTERNAL_PORT,
    proxy_port: int = DEFAULT_PROXY_PORT,
    base_url: str = DEFAULT_BASE_URL,
    clock=time.time,
) -> Dict[str, Any]:
    """V2 新状态聚合 → V1 17 键心跳。

    ``aggregate`` 是 V2 的**新状态聚合**（生命周期快照 + 健康聚合 + 租约 +
    协调器 + 进程信息，键位随 V2 演进）。本函数**只挑 V1 需要的语义**，
    未知聚合键**绝不泄漏**进结果——返回的键集合**恰好**等于
    ``V1_HEARTBEAT_KEYS``（运行时断言）。

    取值口径（与 V1 `watchdog_service.py:2120-2138` 对齐）：

    ===================  ====================================================
    V1 键                来源
    ===================  ====================================================
    watchdog_pid         aggregate.watchdog_pid / process.watchdog_pid
    watchdog_alive       aggregate.watchdog_alive（默认 True：本进程自己写心跳）
    heartbeat_at         clock()
    running              aggregate.running ← 生命周期模型态（RESIDENT 等）
    healthy              aggregate.healthy ← 健康聚合 overall == HEALTHY
    server_pid           aggregate.server_pid / lifecycle.server.pid
    model_id             aggregate.model_id / lifecycle.model.model_instance
    model_key            aggregate.model_key / lifecycle.model_key
    internal_port        入参（部署参数，调用方权威）
    proxy_port           入参（部署参数，调用方权威）
    base_url             入参（与 proxy_port 不一致时按 proxy_port 推导）
    uptime_sec           aggregate.uptime_sec ← now - started_at
    idle_sec             aggregate.idle_sec
    idle_remaining_sec   aggregate.idle_remaining_sec ← timeout - idle
    idle_timeout_sec     aggregate.idle_timeout_sec
    auto_unload_on_idle  aggregate.auto_unload_on_idle（V1 默认 True）
    log_path             aggregate.log_path / lifecycle.server.log_path
    ===================  ====================================================
    """
    agg: Dict[str, Any] = aggregate if isinstance(aggregate, dict) else {}
    now = clock()

    pid = _as_int(_first(agg, ("watchdog_pid",), ("process", "watchdog_pid")))
    alive = agg.get("watchdog_alive")
    model_state = str(_first(agg, ("lifecycle", "model", "state"),
                             ("model", "state")) or "")
    server_state = str(_first(agg, ("lifecycle", "server", "state"),
                              ("server", "state")) or "")
    overall = str(_first(agg, ("health", "overall"), ("overall",)) or "")

    running_raw = agg.get("running")
    if running_raw is None:
        running = model_state in ("RESIDENT", "INFERENCE_READY") or \
            server_state == "SERVER_READY"
    else:
        running = bool(running_raw)

    healthy_raw = agg.get("healthy")
    if healthy_raw is None:
        healthy = (overall == "HEALTHY") if overall else bool(running and alive is not False)
    else:
        healthy = bool(healthy_raw)

    auto_unload = _first(agg, ("auto_unload_on_idle",),
                         ("lifecycle", "auto_unload_on_idle"))
    if auto_unload is None:
        auto_unload = True                      # V1 口径：默认开着空闲卸载
    auto_unload = bool(auto_unload)

    timeout = _as_float(_first(agg, ("idle_timeout_sec",),
                               ("lifecycle", "idle_timeout_sec")), None)
    idle = _as_float(_first(agg, ("idle_sec",), ("idle", "idle_sec")), 0.0) or 0.0
    remaining = _as_float(_first(agg, ("idle_remaining_sec",),
                                 ("idle", "idle_remaining_sec")), None)
    if remaining is None:
        remaining = (round(max(0.0, timeout - idle), 1)
                     if (auto_unload and timeout is not None) else None)

    started_at = _as_float(_first(agg, ("started_at",), ("lifecycle", "started_at")), None)
    uptime = _as_float(_first(agg, ("uptime_sec",)), None)
    if uptime is None:
        uptime = round(max(0.0, now - started_at), 1) if started_at else 0.0

    # base_url 与 proxy_port 必须自洽：调用方改了端口却没改 base_url 时按端口推导。
    if base_url == DEFAULT_BASE_URL and proxy_port != DEFAULT_PROXY_PORT:
        base_url = "http://127.0.0.1:%s/v1" % proxy_port

    heartbeat = {
        "watchdog_pid": pid if pid is not None else os.getpid(),
        "watchdog_alive": True if alive is None else bool(alive),
        "heartbeat_at": now,
        "running": running,
        "healthy": healthy,
        "server_pid": _as_int(_first(agg, ("server_pid",),
                                     ("process", "server_pid"),
                                     ("lifecycle", "server", "pid"))),
        "model_id": _first(agg, ("model_id",),
                           ("lifecycle", "model", "model_instance")),
        "model_key": _first(agg, ("model_key",),
                            ("lifecycle", "model_key"),
                            ("model_key",)),
        "internal_port": internal_port,
        "proxy_port": proxy_port,
        "base_url": base_url,
        "uptime_sec": uptime,
        "idle_sec": idle,
        "idle_remaining_sec": remaining,
        "idle_timeout_sec": timeout,
        "auto_unload_on_idle": auto_unload,
        "log_path": _first(agg, ("log_path",),
                           ("lifecycle", "server", "log_path")),
    }

    # 冻结面自证：键集合**恰好**等于 V1 的 17 键，多一个少一个都算破坏。
    if tuple(heartbeat.keys()) != V1_HEARTBEAT_KEYS:
        raise AssertionError("V1 心跳键集合与冻结面不一致：%r" % (tuple(heartbeat.keys()),))
    return heartbeat


def write_v1_heartbeat(path: str, aggregate: Dict[str, Any], **kwargs) -> Dict[str, Any]:
    """原子写 V1 心跳（临时文件 + ``os.replace``），返回写入的 dict。

    写盘口径与 V1 ``dump_json`` 一致（UTF-8、``ensure_ascii=False``、缩进 2）。

    临时文件名带 pid + 线程 ident（进程内唯一，避免两线程互相截断），原子
    切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标文件正被
    另一个 replace 独占时，落败方会拿到 `PermissionError: [WinError 5]`，由原语
    做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
    """
    heartbeat = to_v1_heartbeat(aggregate, **kwargs)
    target = os.path.abspath(path)
    folder = os.path.dirname(target)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (target, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(heartbeat, handle, ensure_ascii=False, indent=2)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    replace_with_retry(tmp, target)
    return heartbeat


# --------------------------------------------------------------------- 投影

def _record_target_model(record: Dict[str, Any]) -> Optional[str]:
    """命令记录里的目标模型 key（``target`` 是别名时退回 payload）。"""
    payload = record.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    target = str(record.get("target") or "").strip()
    if target and target != "default":
        return target
    for key in ("model_key", "model", "model_id"):
        value = payload.get(key)
        if value:
            return str(value)
    if target == "default":
        return None
    return None


def project_command_to_v1_request(record: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """ADR-006 命令记录 → V1 `request.json`（二元组 ``(payload, notes)``）。

    - ``model.load`` / ``model.switch`` / ``server.start`` / ``server.restart``
      → ``{"action": "start", "model_key": <目标模型>, "last_use": <时间戳>}``；
    - ``model.unload`` / ``server.stop``
      → ``{"action": "stopped", "model_key": None, "last_use": <时间戳>}``；
    - 其它命令（状态查询 / 配置 / 租约 / 恢复）**没有 V1 等价物** → 返回
      ``({}, {"skipped": True, "reason": "..."})``，不静默丢。

    ``last_use`` 取命令记录的 ``created_at``；若记录里带了 ``payload.last_use``
    （本模块回投影时写入的保真字段），优先用它，保证往返一致。
    """
    rec = record if isinstance(record, dict) else {}
    command = str(rec.get("command") or "").strip()
    payload_in = rec.get("payload")
    payload_in = payload_in if isinstance(payload_in, dict) else {}

    if command in _START_COMMANDS:
        model_key = _record_target_model(rec)
        last_use = payload_in.get("last_use")
        if last_use is None:
            last_use = rec.get("created_at")
        request = {
            "action": "start",
            "model_key": model_key,
            "last_use": _as_float(last_use, 0.0) or 0.0,
        }
        return request, {"skipped": False, "command": command, "action": "start"}

    if command in _STOP_COMMANDS:
        last_use = payload_in.get("last_use")
        if last_use is None:
            last_use = rec.get("created_at")
        request = {
            "action": "stopped",
            "model_key": None,
            "last_use": _as_float(last_use, 0.0) or 0.0,
        }
        return request, {"skipped": False, "command": command, "action": "stopped"}

    notes = {
        "skipped": True,
        "reason": "命令 %r 没有 V1 request.json 等价物" % (command or "<空>"),
        "command": command,
    }
    return {}, notes


def project_v1_request_to_command(
    request: Dict[str, Any],
    *,
    request_id: Optional[str] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """V1 `request.json` → ADR-006 命令记录。

    字段名与 `watchdog/control/commands.py` 的 ``submit()`` 落盘记录**逐一对齐**
    （``schema_version`` / ``request_id`` / ``operation_id`` / ``idempotency_key``
    / ``sequence`` / ``command`` / ``target`` / ``domain`` / ``status`` /
    ``created_at`` / ``deadline_at`` / ``fencing_token`` / ``result`` / ``error``
    / ``writer_instance_id`` / ``revision`` / ``updated_at`` /
    ``cancel_requested`` / ``history``），**不臆造字段**。
    """
    req = request if isinstance(request, dict) else {}
    action = str(req.get("action") or "").strip()
    model_key = req.get("model_key")
    model_key = str(model_key) if model_key else None
    last_use = _as_float(req.get("last_use"), None)

    if action == "start":
        command = "model.load"
        target = model_key or "default"
        payload: Dict[str, Any] = {"model_key": model_key}
    elif action == "stopped":
        command = "model.unload"
        target = "default"
        payload = {"model_key": None}
    else:
        command = ""
        target = "default"
        payload = {"model_key": model_key}
    if last_use is not None:
        payload["last_use"] = last_use

    # domain 用参考实现的规则（命令动词域 + 目标），避免两处各写一套。
    try:
        from watchdog.control.commands import domain_of
    except Exception:                                   # pragma: no cover - 兜底
        domain = ("%s:%s" % (command.split(".", 1)[0], target)) if command else ":%s" % target
    else:
        domain = domain_of(command, target) if command else ":%s" % target

    created = now if now is not None else (last_use if last_use is not None else time.time())
    rid = request_id or ("v1req-%s" % uuid_hex())
    return {
        "schema_version": 2,
        "request_id": rid,
        "operation_id": rid,
        "idempotency_key": None,
        "sequence": 0,
        "command": command,
        "target": target,
        "domain": domain,
        "status": "ACCEPTED",
        "created_at": created,
        "deadline_at": None,
        "fencing_token": 0,
        "result": None,
        "error": None,
        "writer_instance_id": "v1-compat",
        "revision": 1,
        "updated_at": created,
        "cancel_requested": False,
        "history": [{"status": "ACCEPTED", "at": created, "by": "v1-compat"}],
    }


def uuid_hex() -> str:
    """轻量 uuid4（不引第三方依赖；与参考实现 ``_new_id`` 同口径）。"""
    import uuid
    return str(uuid.uuid4())
