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

        # -- 数据面 ---------------------------------------------------
        from watchdog.proxy.data_plane import DataPlaneConfig, DataPlaneServer

        dp_cfg = DataPlaneConfig(
            listen_host=str((proxy or {}).get("listen_host") or "127.0.0.1"),
            listen_port=(self._proxy_port_override if self._proxy_port_override is not None
                         else proxy_port),
            upstream_host=up_host,
            upstream_port=up_port,
            runtime_dir=str(runtime),
            request_hook=ctx.hook.handle,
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

    def stop(self) -> None:
        """停数据面/管理面（引擎进程归 lifecycle 命令路径管，这里不动）。"""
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
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
    return 0
