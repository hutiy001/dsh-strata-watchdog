"""application.py — 进程级装配与运行入口（规范 §15 app/）。

建立在 :mod:`watchdog.app.bootstrap` 之上：bootstrap 负责「配置 → 组件」，
application 负责「组件 → 三个服务面」的接线与运行：

- **数据面** ``proxy.data_plane.DataPlaneServer``：代理端口（默认 11500），
  请求钩子接 Context Hook（规范化 + 自动压缩），响应诊断头回写。
- **管理面** ``control.admin_api.AdminApiServer``：管理端口（默认 11502），
  Token 鉴权 + 命令队列 dispatcher。
- **生命周期** ``lifecycle``：Server/Model 双状态机 + 探针
  （server_probe = 内部端口 TCP 探活，model_status_probe = STRATA 驻留取证）。

端口口径与 V1 一致（``watchdog_service.py``）：
内部引擎端口 ``server.port``（11501），代理 ``proxy.listen_port``（11500），
管理面 V2 新增 11502（不与 V1 冲突）。
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from .bootstrap import BootstrapResult, bootstrap as _bootstrap

__all__ = ["Application", "main"]


def _tcp_probe(host: str, port: int, timeout: float = 1.5) -> Dict[str, Any]:
    """引擎内部端口 TCP 探活 → LifecycleService 的 server_probe 口径。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return {"ok": True, "host": host, "port": int(port)}
    except OSError as exc:
        return {"ok": False, "host": host, "port": int(port), "error": str(exc)}


class Application:
    """V2 进程：装配 bootstrap 组件并运行数据面 / 管理面 / 生命周期。"""

    def __init__(self,
                 config_path: Optional[str] = None,
                 runtime_dir: Optional[str] = None,
                 *,
                 skill_dir_override: Optional[str] = None,
                 instance_id: Optional[str] = None,
                 bootstrap_result: Optional[BootstrapResult] = None,
                 proxy_port: Optional[int] = None,
                 admin_port: Optional[int] = None) -> None:
        """端口覆盖：``None`` = 跟随配置；``0`` = 系统分配（测试用）。"""
        self._config_path = config_path
        self._runtime_dir = runtime_dir
        self._skill_dir_override = skill_dir_override
        self._instance_id = instance_id
        self._boot: Optional[BootstrapResult] = bootstrap_result
        self._proxy_port_override = proxy_port
        self._admin_port_override = admin_port
        self._data_plane: Any = None
        self._admin_api: Any = None
        self._lifecycle: Any = None
        self._status: Any = None
        self._runner: Any = None
        self._executor: Any = None
        self._capacity_stop: Any = None

    # ------------------------------------------------------------ 装配

    def assemble(self) -> BootstrapResult:
        """跑 bootstrap + 生命周期/数据面/管理面装配（不 start）。"""
        if self._boot is None:
            self._boot = _bootstrap(self._config_path,
                                    runtime_dir=self._runtime_dir,
                                    skill_dir_override=self._skill_dir_override)
        cfg = self._boot.config.to_dict() if self._boot.config else {}
        ctx = self._boot.components["context"]
        runtime = os.path.dirname(ctx.root)  # ctx.root = <runtime_dir>/context

        # -- 生命周期 -------------------------------------------------
        from watchdog.adapters.strata.status import StatusService
        from watchdog.lifecycle.fsm import LifecycleMachine
        from watchdog.lifecycle.manager import LifecycleService

        server = cfg.get("server") if isinstance(cfg, dict) else None
        up_host = str((server or {}).get("host") or "127.0.0.1")
        _sp = (server or {}).get("port")
        up_port = int(_sp) if _sp is not None else 11501
        proxy = cfg.get("proxy") if isinstance(cfg, dict) else None
        _lp = (proxy or {}).get("listen_port")
        # 注意不能用 `or` 兜底：listen_port=0（系统分配，测试用）会被 falsy 改写
        proxy_port = int(_lp) if _lp is not None else 11500

        state_path = os.path.join(str(runtime), "lifecycle_state.json")
        machine = LifecycleMachine(instance_id=self._instance_id, state_path=state_path)
        self._status = StatusService(
            config_provider=lambda: (self._boot.config.to_dict()
                                     if self._boot and self._boot.config else {}),
            internal_port=up_port, proxy_port=proxy_port,
            runtime_request_path=os.path.join(str(runtime), "request.json"),
            note=self._boot.note_warning,
        )
        self._lifecycle = LifecycleService(
            machine,
            server_probe=lambda: _tcp_probe(up_host, up_port),
            model_status_probe=self._status.probe,
        )
        self._boot.components["lifecycle"] = self._lifecycle

        # -- 代理门（首请求触发加载，V1 代理线程 ensure_loaded 语义）------------
        # request_hook 链：引擎加载门 → 上下文压缩钩子。门在 self._runner 装配后
        # 才生效（闭包动态读），数据面单独运行（如验收仿真）不受影响。
        _base_hook = ctx.hook.handle

        def _gated_request_hook(body: bytes, request_ctx: Any) -> Optional[bytes]:
            if self._runner is not None:
                from watchdog.lifecycle.runner import EngineRunnerError

                try:
                    self._runner.proxy_gate(getattr(request_ctx, "target", "") or "", body)
                except EngineRunnerError as exc:
                    # 加载失败：按 hook 失败走数据面错误路径，错误码透传进装配日志
                    self._boot.note_warning(
                        "proxy_gate failed: %s: %s" % (exc.code, exc.message))
                    raise
            return _base_hook(body, request_ctx)

        # -- 数据面 ---------------------------------------------------
        from watchdog.proxy.data_plane import DataPlaneConfig, DataPlaneServer

        dp_cfg = DataPlaneConfig(
            listen_host=str((proxy or {}).get("listen_host") or "127.0.0.1"),
            listen_port=(self._proxy_port_override if self._proxy_port_override is not None
                         else proxy_port),
            upstream_host=up_host,
            upstream_port=up_port,
            runtime_dir=str(runtime),
            request_hook=_gated_request_hook,
            response_header_hook=ctx.hook.response_headers,
        )
        self._data_plane = DataPlaneServer(dp_cfg)
        self._boot.components["data_plane"] = self._data_plane

        # -- 管理面 ---------------------------------------------------
        from watchdog.control.admin_api import AdminConfig, AdminApiServer
        from watchdog.control.commands import CommandDispatcher

        commands_dir = os.path.join(str(runtime), "commands")

        # hooks 在此刻全部就绪：lifecycle/status 在上方装配，数据面已建实例。
        # /status ← StatusService.snapshot() + 数据面快照；/health ← LifecycleService.health()；
        # /leases ← 数据面租约管理器快照（release_lease 需要 fencing 权威层，随引擎命令路径接线）。
        def _status_snapshot() -> Dict[str, Any]:
            out = dict(self._status.snapshot())
            if self._data_plane is not None:
                try:
                    out["data_plane"] = self._data_plane.snapshot()
                except Exception:  # noqa: BLE001 — 诊断聚合不因单源失败而整体失败
                    pass
            return out

        def _leases_snapshot() -> Dict[str, Any]:
            if self._data_plane is None:
                return {"leases": [], "active_count": 0, "revision": 0}
            try:
                snap = self._data_plane.snapshot().get("leases")
            except Exception:  # noqa: BLE001
                snap = None
            return snap if isinstance(snap, dict) else {"leases": [], "active_count": 0, "revision": 0}

        admin = AdminConfig(
            listen_host="127.0.0.1",
            listen_port=(self._admin_port_override if self._admin_port_override is not None
                         else 11502),
            token_file=os.path.join(str(runtime), "admin_token"),
            dispatcher=CommandDispatcher(commands_dir, instance_id=self._instance_id),
            hooks={
                "status": _status_snapshot,
                "health": self._lifecycle.health,
                "leases": _leases_snapshot,
            },
            instance_id=self._instance_id or "",
        )
        self._admin_api = AdminApiServer(admin)
        self._boot.components["admin_api"] = self._admin_api
        return self._boot

    # ------------------------------------------------------------ 引擎执行器

    def setup_engine_runner(self) -> Any:
        """装配 EngineRunner + CommandExecutor（仅 main() 真实进程路径调用）。

        服务环/命令执行器线程由 main() 启动；测试与仿真验收直接用 app.start()
        时不装配 runner，数据面代理门自动失效（闭包动态判 self._runner）。
        """
        if self._boot is None:
            self.assemble()
        from watchdog.control.executor import CommandExecutor
        from watchdog.lifecycle.runner import EngineRunner

        cfg = self._boot.config.to_dict() if self._boot.config else {}
        lc = (cfg.get("lifecycle") or {}) if isinstance(cfg, dict) else {}
        if lc.get("engine_runner_enabled", True) is False:
            self._boot.note_warning("engine_runner_enabled=false，不装配引擎执行器")
            return None

        server = cfg.get("server") if isinstance(cfg, dict) else None
        up_host = str((server or {}).get("host") or "127.0.0.1")
        _sp = (server or {}).get("port")
        up_port = int(_sp) if _sp is not None else 11501
        # 不传静态 config → runner 按 mtime 热重载 config.json（V1 :397 口径）
        # skill_dir：override 优先；否则用部署位技能目录（包根父目录）——
        # 绝不能落进 runner 的 resolve_legacy_dir() 兜底（那是 _local_guardrails，
        # 会把 heartbeat/request.json 写错位置，DSH 侧工具将读不到，实机验收抓出）。
        from watchdog.app.bootstrap import skill_dir as _boot_skill_dir
        runner_skill_dir = self._skill_dir_override or str(_boot_skill_dir())

        def _lease_snapshot_for_runner() -> Dict[str, Any]:
            """runner 的租约探测：数据面租约管理器 blocking 计数（§E 推理租约保护）。"""
            dp = self._data_plane
            if dp is None:
                return {"blocking_count": 0}
            try:
                mgr = dp.dp_config.lease_manager
                return mgr.snapshot() if mgr is not None else {"blocking_count": 0}
            except Exception:  # noqa: BLE001 — 探测失败按无租约处理
                return {"blocking_count": 0}

        # GPU 机器级租约协调器（ADR-003 / §6）：初始化失败直接抛（§6.3 无故障放行旁路）。
        from watchdog.resources.gpu_coordinator import GpuResourceCoordinator

        def _nvidia_free_mib() -> Optional[int]:
            import subprocess as _sp

            try:
                out = _sp.run(
                    ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=10,
                    creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
                lines = [ln.strip() for ln in (out.stdout or "").strip().splitlines() if ln.strip()]
                if not lines:
                    return None
                return int(lines[0].split(",")[0].strip())
            except Exception:  # noqa: BLE001 — 显存未知 → 协调器保守拒绝（VRAM_UNKNOWN）
                return None

        gpu_coord = GpuResourceCoordinator(
            group=str(lc.get("gpu_group", "gpu-group-0")),
            state_dir=str(Path(runner_skill_dir) / "runtime" / "gpu"),
            owner_id="strata-watchdog-v2",
            instance_id="inst-%s" % (self._instance_id or uuid.uuid4().hex[:8]),
            peak_reserve_mib=int(lc.get("gpu_peak_reserve_mib", 256)),
            lease_ttl_sec=float(lc.get("gpu_lease_ttl_sec", 60)),
            vram_free_sampler=_nvidia_free_mib,
        )

        self._runner = EngineRunner(
            self._config_path,
            skill_dir=runner_skill_dir,
            lifecycle=self._lifecycle,
            server_probe=lambda: _tcp_probe(up_host, up_port),
            model_status_probe=self._status.probe,
            lease_probe=_lease_snapshot_for_runner,
            gpu_coordinator=gpu_coord,
            note=self._boot.note_warning,
            instance_id=self._instance_id,
        )

        self._boot.components["runner"] = self._runner
        admin_cfg = self._admin_api.admin_config
        if admin_cfg is not None and getattr(admin_cfg, "dispatcher", None) is not None:
            self._executor = CommandExecutor(admin_cfg.dispatcher, self._runner,
                                             note=self._boot.note_warning)
            self._boot.components["executor"] = self._executor
        return self._runner

    def run_service_loop(self, stop_event: Any) -> None:
        """服务环线程体（runner 已装配时）。"""
        if self._runner is not None:
            self._runner.run_service_loop(stop_event)

    def run_executor(self, stop_event: Any) -> None:
        """命令执行器线程体（executor 已装配时）。"""
        if self._executor is not None:
            self._executor.run(stop_event)

    # ------------------------------------------------------------ 运行

    def start(self) -> None:
        """启动恢复 + 起两个 HTTP 服务面。"""
        if self._boot is None:
            self.assemble()
        assert self._lifecycle is not None
        recovery = self._lifecycle.recover_on_start()
        self._boot.note_warning("lifecycle recover: %s" % json.dumps(
            {"server": recovery.get("server", {}).get("state"),
             "model": recovery.get("model", {}).get("state")}, ensure_ascii=False))
        self._data_plane.start()
        import threading
        threading.Thread(target=self._admin_api.serve_forever,
                         kwargs={"poll_interval": 0.2}, daemon=True,
                         name="admin-http").start()
        self._start_capacity_loop()

    def _start_capacity_loop(self) -> None:
        """§14 周期容量检查线程（间隔 capacity_check_sec，默认 60s）。"""
        import threading

        capacity = (self._boot.components or {}).get("capacity")
        if capacity is None:
            return
        cfg = self._boot.config.to_dict() if self._boot.config else {}
        try:
            interval = float(cfg.get("capacity_check_sec") or 60.0)
        except (TypeError, ValueError):
            interval = 60.0
        if interval <= 0:
            return
        self._capacity_stop = threading.Event()

        def _loop() -> None:
            stop = self._capacity_stop
            while stop is not None and not stop.wait(interval):
                try:
                    capacity.check()
                except Exception:  # noqa: BLE001 — 周期检查不许影响主链路
                    pass

        threading.Thread(target=_loop, daemon=True,
                         name="capacity-check").start()

    def stop(self) -> None:
        """停数据面/管理面（引擎进程归 lifecycle 命令路径管，这里不动）。"""
        stop = getattr(self, "_capacity_stop", None)
        if stop is not None:
            stop.set()
        if self._data_plane is not None:
            try:
                self._data_plane.shutdown()
            except Exception:  # noqa: BLE001
                pass
        if self._admin_api is not None:
            try:
                self._admin_api.shutdown()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 诊断

    def snapshot(self) -> Dict[str, Any]:
        """全量诊断快照（无用户正文/令牌）。"""
        out: Dict[str, Any] = {}
        if self._boot is not None:
            out["bootstrap"] = self._boot.summary()
        if self._lifecycle is not None:
            try:
                out["lifecycle"] = self._lifecycle.m.snapshot()
            except Exception:  # noqa: BLE001
                pass
        if self._data_plane is not None:
            out["data_plane"] = {"port": self._data_plane.port}
        if self._status is not None:
            out["status_stats"] = dict(self._status.stats)
        return out


def main(argv: Optional[List[str]] = None) -> int:
    """进程入口：装配 → 起服务 → 阻塞运行；SIGINT/TERM 走 stop()。

    退出码语义与 bootstrap.main 一致：0 正常，1 致命错误。
    """
    app = Application()
    try:
        app.assemble()
    except Exception as exc:  # noqa: BLE001 — 入口层必须给出确定退出码
        print("watchdog application assemble failed: %s" % exc, flush=True)
        return 1
    app.start()
    # 引擎执行器装配 + 命令队列崩溃恢复（遗留 RUNNING → UNKNOWN，§5.3）
    runner = app.setup_engine_runner()
    if runner is not None and app._executor is not None:
        recovered = app._executor.dispatcher.recover()
        if recovered:
            app._boot.note_warning(
                "dispatcher recover: %d -> UNKNOWN_NEEDS_RECONCILIATION" % len(recovered))
    print("watchdog application running: %s" % json.dumps(app.snapshot(),
                                                          ensure_ascii=False),
          flush=True)
    import signal
    import threading

    stop_event = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: stop_event.set())
        except (ValueError, OSError):
            pass
    try:
        threads = []
        if runner is not None:
            threads.append(threading.Thread(target=app.run_service_loop, args=(stop_event,),
                                            name="service-loop", daemon=True))
        if app._executor is not None:
            threads.append(threading.Thread(target=app.run_executor, args=(stop_event,),
                                            name="command-executor", daemon=True))
        for t in threads:
            t.start()
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
    return 0
