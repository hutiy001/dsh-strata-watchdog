"""watchdog.proxy.data_plane — Data Plane 推理代理（规范 §2.2 / §12，ADR-002 / ADR-007）。

职责：接收推理请求 → 每个请求登记 Inference Lease → 可选请求体钩子（护栏/压缩召回，阶段 F/G 注入）
→ 转发到上游推理服务 → SSE/体响应边收边转发（read1 小块，不缓存）→ finally 释放租约。

硬性边界（§12）：
  - 推理路径不做任何进程/配置管理操作，不调用 Management API；状态读取走进程内受控接口（租约管理器）。
  - 管理前缀 /admin* 在数据平面一律 404（路由隔离）。
  - /v1/models 等 GET/HEAD 请求按 probe 计量：不刷新用户租约、不阻卸载。
  - 请求体上限（默认 16 MiB）→ 413；连接/读取超时；日志不落请求正文/Authorization。
  - 客户端中途断开：立即关闭上游连接；无法确认上游已停止 → 租约进入保守保护（upstream state unknown）。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

from .inference_lease import (
    CLIENT_CONNECTED,
    CLIENT_DISCONNECTED,
    SOURCE_HEALTH,
    SOURCE_PROBE,
    SOURCE_USER,
    UPSTREAM_ACTIVE,
    UPSTREAM_CLOSED,
    UPSTREAM_IDLE,
    InferenceLease,
    InferenceLeaseManager,
)

_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "expect",
})
_STREAM_CHUNK = 16384
_ADMIN_PREFIX = "/admin"


class _PayloadTooLarge(Exception):
    pass


@dataclass
class RequestContext:
    """request_hook 可见的请求元信息（不含令牌明文）。"""
    method: str
    path: str
    query: str
    headers: Dict[str, str]
    source_class: str
    request_id: str
    received_at: float

    @property
    def target(self) -> str:
        return f"{self.path}?{self.query}" if self.query else self.path


@dataclass
class DataPlaneMetrics:
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    requests_total: int = 0
    requests_by_source: Dict[str, int] = field(default_factory=lambda: {SOURCE_USER: 0, SOURCE_PROBE: 0, SOURCE_HEALTH: 0})
    sse_requests: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    rejected_too_large: int = 0
    admin_rejected: int = 0
    upstream_unavailable: int = 0
    upstream_errors: int = 0
    client_disconnects: int = 0
    hook_errors: int = 0
    bad_chunked_requests: int = 0

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "requests_total": self.requests_total,
                "requests_by_source": dict(self.requests_by_source),
                "sse_requests": self.sse_requests,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "rejected_too_large": self.rejected_too_large,
                "admin_rejected": self.admin_rejected,
                "upstream_unavailable": self.upstream_unavailable,
                "upstream_errors": self.upstream_errors,
                "client_disconnects": self.client_disconnects,
                "hook_errors": self.hook_errors,
                "bad_chunked_requests": self.bad_chunked_requests,
            }


@dataclass
class DataPlaneConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 11500
    upstream_host: str = "127.0.0.1"
    upstream_port: int = 11515
    runtime_dir: str = "runtime"
    lease_manager: Optional[InferenceLeaseManager] = None
    max_request_bytes: int = 16 * 1024 * 1024
    connect_timeout_sec: float = 5.0
    upstream_timeout_sec: float = 3600.0
    default_model_key: str = ""
    default_model_instance: str = ""
    # request_hook(body: bytes, ctx: RequestContext) -> Optional[bytes]；None 表示不改写。
    # 钩子抛异常 → 500，不转发（安全失败）。
    request_hook: Optional[Callable[[bytes, RequestContext], Optional[bytes]]] = None
    # response_header_hook(ctx: RequestContext) -> Dict[str, str]
    # 请求体钩子在响应里回写的诊断头（如 X-Context-Compacted / X-Context-Recall）。
    # 钩子抛异常 → 忽略该钩子（响应照发，绝不让诊断头把推理搞挂）。
    response_header_hook: Optional[Callable[[RequestContext], Dict[str, str]]] = None
    # model_selector(ctx, body) -> (model_key, model_instance)
    model_selector: Optional[Callable[[RequestContext, bytes], Tuple[str, str]]] = None
    # 是否向受控上游发送 X-Watchdog-Request-Id（流取消用；ADR-006）。默认 False（不影响普通上游）。
    emit_request_id_header: bool = False
    # probe/health 的路径（GET/HEAD 永远算 probe；显式 header 优先）
    health_paths: Tuple[str, ...] = ("/health",)
    lease_policy_heartbeat_sec: float = 15.0

    def ensure_lease_manager(self) -> InferenceLeaseManager:
        if self.lease_manager is None:
            self.lease_manager = InferenceLeaseManager(
                lease_dir=os.path.join(self.runtime_dir, "leases"),
            )
        return self.lease_manager


def _default_model_key(config: DataPlaneConfig, body: bytes) -> str:
    if config.default_model_key:
        return config.default_model_key
    if body:
        try:
            obj = json.loads(body.decode("utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("model"), str):
                return obj["model"]
        except (ValueError, UnicodeDecodeError):
            pass
    return "default"


class DataPlaneServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 下 SO_REUSEADDR 允许其他进程抢占同一端口；改用独占绑定（防数据面被劫持）。
    allow_reuse_address = os.name != "nt"

    def __init__(self, config: DataPlaneConfig):
        config.ensure_lease_manager()
        self.dp_config = config
        self.dp_metrics = DataPlaneMetrics()
        self.dp_events: List[Dict[str, Any]] = []
        self.dp_events_lock = threading.Lock()
        self._stop_heartbeat = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._started = False
        super().__init__((config.listen_host, config.listen_port), _DataPlaneHandler)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    # ------------------------------------------------------------ lifecycle
    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_heartbeat.clear()
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop,
                                                  name="dp-lease-heartbeat", daemon=True)
        self._heartbeat_thread.start()
        t = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1},
                             name="dp-http", daemon=True)
        t.start()
        self._serve_thread = t

    def _heartbeat_loop(self) -> None:
        mgr = self.dp_config.lease_manager
        assert mgr is not None
        while not self._stop_heartbeat.wait(max(0.1, self.dp_config.lease_policy_heartbeat_sec)):
            try:
                mgr.flush()
            except Exception:
                pass

    def stop(self) -> None:
        # 关闭前把所有仍在进行的用户租约置为"上游状态未知"进入保守保护（等同于代理异常退出）。
        mgr = self.dp_config.lease_manager
        if mgr is not None:
            for lease in mgr.snapshot()["leases"]:
                if lease["source_class"] == SOURCE_USER and lease["state"] != "RELEASED":
                    mgr.mark_upstream_unknown(lease["lease_id"], client_state=CLIENT_DISCONNECTED,
                                              reason="data_plane_shutdown")
        self._stop_heartbeat.set()
        if self._started:
            self.shutdown()
            self.server_close()
            self._started = False

    def emit_event(self, event: str, **kv) -> None:
        with self.dp_events_lock:
            self.dp_events.append({"at": time.time(), "event": event, **kv})
            if len(self.dp_events) > 200:
                del self.dp_events[: len(self.dp_events) - 200]

    def snapshot(self) -> Dict[str, Any]:
        mgr = self.dp_config.lease_manager
        return {
            "listen": {"host": self.dp_config.listen_host, "port": self.port},
            "upstream": {"host": self.dp_config.upstream_host, "port": self.dp_config.upstream_port},
            "metrics": self.dp_metrics.snapshot(),
            "leases": mgr.snapshot(now=time.time()) if mgr is not None else None,
            "events": list(self.dp_events[-50:]),
        }

    def handle_error(self, request, client_address) -> None:  # noqa: D401 - 静默默认打印
        return


class _DataPlaneHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "strata-watchdog-dataplane"
    sys_version = ""
    timeout = 300  # 客户端请求读取超时（秒）

    # ------------------------------------------------------------ plumbing
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return  # 不登记请求日志（防令牌/提示词泄漏，§12）

    def _cfg(self) -> DataPlaneConfig:
        return self.server.dp_config  # type: ignore[attr-defined]

    def _metrics(self) -> DataPlaneMetrics:
        return self.server.dp_metrics  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    def _error(self, status: int, code: str, message: str = "", request_id: str = "") -> None:
        err: Dict[str, Any] = {"code": code, "message": message or code}
        if request_id:
            err["request_id"] = request_id
        self.close_connection = True
        self._send_json(status, {"error": err})

    def _read_body(self, limit: int) -> Optional[bytes]:
        """读请求体；超限抛 _PayloadTooLarge；chunked 非法抛 ValueError。"""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return self._read_chunked(limit)
        cl = self.headers.get("Content-Length")
        if cl is None:
            return b""
        try:
            n = int(cl)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if n < 0:
            raise ValueError("invalid Content-Length")
        if n > limit:
            raise _PayloadTooLarge()
        if n == 0:
            return b""
        data = self.rfile.read(n)
        if len(data) != n:
            raise ValueError("truncated request body")
        return data

    def _read_chunked(self, limit: int) -> bytes:
        data = bytearray()
        while True:
            line = self.rfile.readline(65536)
            if not line:
                raise ValueError("truncated chunked body")
            size_token = line.split(b";", 1)[0].strip()
            try:
                size = int(size_token, 16)
            except ValueError:
                raise ValueError("bad chunk size")
            if size == 0:
                # 丢弃 trailers 直到空行
                for _ in range(64):
                    t = self.rfile.readline(65536)
                    if t in (b"\r\n", b"\n", b""):
                        break
                break
            if len(data) + size > limit:
                raise _PayloadTooLarge()
            chunk = self.rfile.read(size)
            if len(chunk) != size:
                raise ValueError("truncated chunk")
            data += chunk
            self.rfile.read(2)  # 尾部 CRLF
        return bytes(data)

    # ------------------------------------------------------------ verbs
    def do_GET(self) -> None:  # noqa: N802
        self._serve()

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve()

    def do_POST(self) -> None:  # noqa: N802
        self._serve()

    def do_PUT(self) -> None:  # noqa: N802
        self._serve()

    def do_PATCH(self) -> None:  # noqa: N802
        self._serve()

    def do_DELETE(self) -> None:  # noqa: N802
        self._serve()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._serve()

    # ------------------------------------------------------------ core
    def _serve(self) -> None:
        cfg = self._cfg()
        metrics = self._metrics()
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        method = self.command
        now = time.time()

        with metrics.lock:
            metrics.requests_total += 1

        # 管理面路由隔离：数据平面永不提供 /admin*
        if path == _ADMIN_PREFIX or path.startswith(_ADMIN_PREFIX + "/"):
            with metrics.lock:
                metrics.admin_rejected += 1
            self.close_connection = True
            self._error(404, "NOT_FOUND", "no such endpoint")
            return

        source = self._classify_source(method, path)
        with metrics.lock:
            metrics.requests_by_source[source] = metrics.requests_by_source.get(source, 0) + 1

        req_id = uuid.uuid4().hex
        ctx = RequestContext(
            method=method, path=path, query=parsed.query,
            headers={k.lower(): v for k, v in self.headers.items()},
            source_class=source, request_id=req_id, received_at=now,
        )

        # ---- 请求体读取 + 限额
        try:
            body = self._read_body(cfg.max_request_bytes)
            if body is None:
                body = b""
        except _PayloadTooLarge:
            with metrics.lock:
                metrics.rejected_too_large += 1
            self.close_connection = True
            self._error(413, "PAYLOAD_TOO_LARGE", f"request body exceeds {cfg.max_request_bytes} bytes", req_id)
            return
        except ValueError as exc:
            with metrics.lock:
                metrics.bad_chunked_requests += 1
            self.close_connection = True
            self._error(400, "BAD_REQUEST", str(exc), req_id)
            return

        with metrics.lock:
            metrics.bytes_in += len(body)

        # ---- 请求体钩子（护栏 / 压缩召回 / system 合并等，阶段 F/G 注入；失败安全）
        if cfg.request_hook is not None:
            try:
                new_body = cfg.request_hook(body, ctx)
                if new_body is not None:
                    body = new_body
            except Exception as exc:  # noqa: BLE001
                with metrics.lock:
                    metrics.hook_errors += 1
                self.server.emit_event("hook_error", request_id=req_id, error=type(exc).__name__)  # type: ignore[attr-defined]
                self._error(500, "INTERNAL", "request hook failed", req_id)
                return

        # ---- 模型标识
        if cfg.model_selector is not None:
            try:
                model_key, model_instance = cfg.model_selector(ctx, body)
            except Exception:  # noqa: BLE001
                model_key, model_instance = _default_model_key(cfg, body), cfg.default_model_instance
        else:
            model_key = _default_model_key(cfg, body)
            model_instance = cfg.default_model_instance

        # ---- 租约登记（每个推理请求；probe/health 分开计量）
        mgr = cfg.lease_manager
        lease: Optional[InferenceLease] = None
        if mgr is not None:
            lease = mgr.register(
                request_id=req_id,
                model_key=model_key,
                model_instance=model_instance,
                source_class=source,
                client_state=CLIENT_CONNECTED,
                upstream_state=UPSTREAM_IDLE,
            )

        lease_resolved = False
        conn: Optional[http.client.HTTPConnection] = None

        def resolve_clean(reason: str) -> None:
            nonlocal lease_resolved
            if lease is not None and not lease_resolved:
                mgr.release(lease.lease_id, reason=reason)  # type: ignore[union-attr]
                lease_resolved = True

        def resolve_unknown(reason: str, client_state: str = CLIENT_DISCONNECTED) -> None:
            nonlocal lease_resolved
            if lease is not None and not lease_resolved:
                mgr.mark_upstream_unknown(lease.lease_id, client_state=client_state, reason=reason)  # type: ignore[union-attr]
                lease_resolved = True

        try:
            # ---- 转发上游
            fwd_headers: Dict[str, str] = {}
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in _HOP_HEADERS or kl in ("host", "content-length") or kl.startswith("x-watchdog-"):
                    continue
                fwd_headers[k] = v
            if lease is not None and cfg.emit_request_id_header:
                fwd_headers["X-Watchdog-Request-Id"] = lease.request_id
            if body or method in ("POST", "PUT", "PATCH"):
                fwd_headers["Content-Length"] = str(len(body))

            conn = http.client.HTTPConnection(cfg.upstream_host, cfg.upstream_port, timeout=cfg.connect_timeout_sec)
            try:
                conn.connect()
            except (OSError, socket.timeout, http.client.HTTPException):
                with metrics.lock:
                    metrics.upstream_unavailable += 1
                self.server.emit_event("upstream_unavailable", request_id=req_id)  # type: ignore[attr-defined]
                resolve_clean("upstream_unavailable")
                self._error(502, "UPSTREAM_UNAVAILABLE", "upstream inference service unavailable", req_id)
                return

            try:
                if conn.sock is not None:
                    conn.sock.settimeout(cfg.upstream_timeout_sec)
                conn.request(method, ctx.target, body=body if (body or method in ("POST", "PUT", "PATCH")) else None,
                             headers=fwd_headers)
            except (OSError, socket.timeout, http.client.HTTPException):
                # 连接已建立但请求未完整送出：上游未接受该请求
                with metrics.lock:
                    metrics.upstream_unavailable += 1
                resolve_clean("upstream_request_failed")
                self._error(502, "UPSTREAM_UNAVAILABLE", "failed to send request to upstream", req_id)
                return

            # 请求已送出：上游状态 = active（此后任何异常都按"无法确认停止"保守保护）
            if lease is not None:
                mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE, client_state=CLIENT_CONNECTED)  # type: ignore[union-attr]

            try:
                resp = conn.getresponse()
            except (OSError, socket.timeout, http.client.HTTPException) as exc:
                with metrics.lock:
                    metrics.upstream_errors += 1
                resolve_unknown("upstream_response_timeout" if isinstance(exc, socket.timeout) else "upstream_protocol_error")
                self._error(502, "UPSTREAM_ERROR", "upstream did not produce a valid response", req_id)
                return

            status = int(resp.status)
            ctype = (resp.getheader("Content-Type") or "").lower()
            is_sse = "text/event-stream" in ctype
            if is_sse:
                with metrics.lock:
                    metrics.sse_requests += 1

            up_te = (resp.getheader("Transfer-Encoding") or "").lower()
            up_cl = resp.getheader("Content-Length")
            bodyless = (method == "HEAD" or status in (204, 304) or 100 <= status < 200)

            use_chunked = False
            close_delimited = False
            if not bodyless:
                if up_cl is not None and "chunked" not in up_te:
                    pass  # 原样透传 Content-Length
                else:
                    if self.request_version == "HTTP/1.1":
                        use_chunked = True
                    else:
                        close_delimited = True
                        self.close_connection = True

            # ---- 响应头回写
            self.send_response(status, resp.reason)
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in _HOP_HEADERS or kl in ("content-length", "date", "server"):
                    continue
                self.send_header(k, v)
            if not bodyless:
                if hasattr(resp, "length") and resp.length is not None and up_cl is not None and "chunked" not in up_te:
                    self.send_header("Content-Length", str(resp.length))
                elif use_chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                elif close_delimited:
                    self.send_header("Connection", "close")
            elif up_cl is not None and status not in (204, 304):
                # HEAD：可带 Content-Length（表示 GET 体长）
                self.send_header("Content-Length", up_cl)
            if self.close_connection and not bodyless:
                self.send_header("Connection", "close")
            # ---- 诊断头回写（上下文压缩/召回等；钩子异常不得影响响应）
            if cfg.response_header_hook is not None:
                try:
                    for hk, hv in (cfg.response_header_hook(ctx) or {}).items():
                        if hk and hv is not None:
                            self.send_header(str(hk), str(hv))
                except Exception:  # noqa: BLE001
                    pass
            self.end_headers()

            # ---- 响应体边收边转发（不缓存）
            client_gone = False
            upstream_error = False
            upstream_eof = False   # 上游已完整走完响应（read1 返回 EOF 且无异常）
            bytes_out = 0
            if not bodyless:
                while True:
                    try:
                        chunk = resp.read1(_STREAM_CHUNK)
                    except (OSError, socket.timeout, http.client.HTTPException):
                        upstream_error = True
                        break
                    if not chunk:
                        upstream_eof = True
                        break
                    bytes_out += len(chunk)
                    if lease is not None:
                        mgr.touch(lease.lease_id)
                    try:
                        if use_chunked:
                            self.wfile.write(b"%X\r\n" % len(chunk))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                        else:
                            self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                        client_gone = True
                        break
                if use_chunked and not client_gone and not upstream_error:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                        client_gone = True
                try:
                    if not client_gone:
                        self.wfile.flush()
                except (OSError, ValueError):
                    client_gone = True

            with metrics.lock:
                metrics.bytes_out += bytes_out

            if client_gone:
                self.close_connection = True
                with metrics.lock:
                    metrics.client_disconnects += 1
                self.server.emit_event("client_disconnect", request_id=req_id, bytes_out=bytes_out)  # type: ignore[attr-defined]
                if upstream_eof and not upstream_error:
                    # 上游已完整发送整个响应（含终块），客户端只是随后断开：
                    # 按正常完成释放租约，不进"上游状态未知"保守保护（否则
                    # EOS 后客户端立即关闭的常见行为会触发 600s 宽限，误伤空闲卸载）。
                    resolve_clean("completed_client_closed_after_eos")
                else:
                    # 流中途断开：无法确认上游已停止 → 保守保护（宽限期）
                    resolve_unknown("client_disconnect_during_stream")
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
            elif upstream_error:
                self.close_connection = True
                with metrics.lock:
                    metrics.upstream_errors += 1
                self.server.emit_event("upstream_stream_error", request_id=req_id, status=status)  # type: ignore[attr-defined]
                resolve_unknown("upstream_stream_error")
            else:
                try:
                    resp.read()  # 消费完整（CL 精确时为空操作）；异常仅说明上游尾部异常
                except Exception:  # noqa: BLE001
                    if lease is not None and not lease_resolved:
                        resolve_unknown("upstream_trailer_error")
                if not lease_resolved:
                    resolve_clean("completed")
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            if lease is not None and not lease_resolved:
                # 意外异常：保守保护
                try:
                    mgr.mark_upstream_unknown(lease.lease_id, client_state=CLIENT_DISCONNECTED, reason="internal_error")  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    pass

    def _classify_source(self, method: str, path: str) -> str:
        """请求来源分类：显式 header X-Watchdog-Source 优先（probe/health），否则 GET/HEAD→probe，其余→user。"""
        hdr = (self.headers.get("X-Watchdog-Source") or "").strip().lower()
        if hdr in (SOURCE_PROBE, SOURCE_HEALTH):
            return hdr
        cfg = self._cfg()
        if path in cfg.health_paths:
            return SOURCE_HEALTH
        if method in ("GET", "HEAD"):
            return SOURCE_PROBE
        return SOURCE_USER
