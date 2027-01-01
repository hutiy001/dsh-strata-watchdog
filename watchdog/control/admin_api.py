"""watchdog.control.admin_api — Control Plane Management API（规范 §5 / §12，ADR-002 / ADR-006）。

- 监听 127.0.0.1:11502（独立线程/独立端口）；仅回环来源（非回环 403）。
- 认证：`Authorization: Bearer <token>`，令牌来自 `runtime/admin.token`（64 hex 随机），常量时间比较（401）。
- 请求体上限 1 MiB（413 PAYLOAD_TOO_LARGE）；统一前缀 `/admin/v2`；响应含 `schema_version: 2`。
- 命令提交/查询/取消/列表委托 CommandDispatcher（ADR-006）；状态/健康/租约/配置/核对通过注入回调读取进程内快照。
- Unsafe 写入操作全量审计（不记令牌/请求正文）。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry
from .commands import CommandDispatcher, CommandError

SCHEMA_VERSION = 2
API_PREFIX = "/admin/v2"

ERROR_HTTP_STATUS: Dict[str, int] = {
    "BAD_REQUEST": 400,
    "UNAUTHORIZED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "BAD_TRANSITION": 409,
    "BAD_STATE": 409,
    "DOMAIN_BUSY": 409,
    "REVISION_CONFLICT": 409,
    "NOT_SUPERSEDABLE": 409,
    "PAYLOAD_TOO_LARGE": 413,
    "QUEUE_FULL": 429,
    "INTERNAL": 500,
}

_LOOPBACK = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def peer_is_allowed(peer: str, allow_non_loopback: bool = False) -> bool:
    """管理面来源门禁：默认仅回环。"""
    return bool(allow_non_loopback) or peer in _LOOPBACK


class AdminApiError(Exception):
    def __init__(self, code: str, message: str = "", http_status: Optional[int] = None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code
        self.http_status = http_status if http_status is not None else ERROR_HTTP_STATUS.get(code, 500)


def ensure_admin_token(token_file: str) -> str:
    """读取或生成 `runtime/admin.token`（64 hex 随机）；已存在但格式非法则拒绝（fail closed）。

    并发首启：多个进程/线程同时发现文件不存在时都会各生成一份 token。
    这里用**独占创建**把「谁生成」唯一化：抢到的人写盘，没抢到的人读盘拿
    既成事实 —— 避免「A 返回的 token 与磁盘上的不是同一份」这种认证直接
    失效的竞态。

    原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标文件
    正被另一个 replace 独占时，落败方会拿到 `PermissionError: [WinError 5]`，
    由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
    """
    if os.path.exists(token_file):
        with open(token_file, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", tok):
            raise ValueError(f"admin token file {token_file} is malformed (expect 64 hex chars)")
        return tok
    os.makedirs(os.path.dirname(os.path.abspath(token_file)), exist_ok=True)
    tok = secrets.token_hex(32)
    tmp = token_file + f".tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok)
        f.flush()
        os.fsync(f.fileno())
    try:
        # 独占创建：只有第一个抢到的人写盘，其余人读盘拿既成事实。
        os.link(tmp, token_file)
    except FileExistsError:
        os.unlink(tmp)
        with open(token_file, "r", encoding="utf-8") as f:
            existing = f.read().strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", existing):
            raise ValueError(
                f"admin token file {token_file} is malformed (expect 64 hex chars)")
        return existing
    except OSError:
        # 独占创建不可用（部分文件系统 / 权限）→ 退回「临时文件 + 原子替换」。
        replace_with_retry(tmp, token_file)
        return tok
    else:
        os.unlink(tmp)
        return tok


@dataclass
class AdminConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 11502
    token: Optional[str] = None
    token_file: Optional[str] = None
    max_body_bytes: int = 1024 * 1024
    allow_non_loopback: bool = False
    dispatcher: Optional[CommandDispatcher] = None
    # 回调：status/health/leases/release_lease(group, fencing_token)/put_config(payload, if_match)/reconcile(payload)
    hooks: Dict[str, Callable[..., Any]] = field(default_factory=dict)
    audit_path: Optional[str] = None
    instance_id: str = ""
    clock: Callable[[], float] = time.time

    def resolve_token(self) -> str:
        if self.token is not None:
            return self.token
        if self.token_file is not None:
            tok = ensure_admin_token(self.token_file)
            self.token = tok
            return tok
        raise ValueError("AdminConfig requires token or token_file")


class AdminApiServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 下 SO_REUSEADDR 允许其他进程抢占同一端口（管理面被劫持）；改用独占绑定。
    allow_reuse_address = os.name != "nt"

    def __init__(self, config: AdminConfig):
        config.resolve_token()
        if not config.instance_id:
            config.instance_id = f"admin-{uuid.uuid4().hex[:8]}"
        self.admin_config = config
        self._audit_lock = threading.Lock()
        super().__init__((config.listen_host, config.listen_port), _AdminHandler)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def start(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="admin-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        try:
            self.shutdown()
            self.server_close()
        except Exception:  # noqa: BLE001
            pass

    def audit(self, entry: Dict[str, Any]) -> None:
        cfg = self.admin_config
        if not cfg.audit_path:
            return
        try:
            line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            with self._audit_lock:
                os.makedirs(os.path.dirname(os.path.abspath(cfg.audit_path)), exist_ok=True)
                with open(cfg.audit_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                    f.flush()
        except OSError:
            pass

    def handle_error(self, request, client_address) -> None:
        return


class _AdminHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "strata-watchdog-control"
    sys_version = ""
    timeout = 60

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    # ------------------------------------------------------------ helpers
    def _cfg(self) -> AdminConfig:
        return self.server.admin_config  # type: ignore[attr-defined]

    def _peer(self) -> str:
        try:
            return str(self.client_address[0])
        except Exception:  # noqa: BLE001
            return "?"

    def _send(self, status: int, payload: Dict[str, Any], request_id: str = "") -> None:
        out: Dict[str, Any] = {"schema_version": SCHEMA_VERSION}
        out.update(payload)
        body = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _error(self, code: str, message: str = "", status: Optional[int] = None,
               request_id: str = "", extra: Optional[Dict[str, Any]] = None) -> None:
        st = status if status is not None else ERROR_HTTP_STATUS.get(code, 500)
        err: Dict[str, Any] = {"error": {"code": code, "message": message or code, "request_id": request_id}}
        if extra:
            err.update(extra)
        # 错误路径可能未读取请求体：关闭连接避免 keep-alive 错位
        self.close_connection = True
        self._send(st, err, request_id)

    def _read_body(self) -> bytes:
        cfg = self._cfg()
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            data = bytearray()
            while True:
                line = self.rfile.readline(8192)
                if not line:
                    raise AdminApiError("BAD_REQUEST", "truncated chunked body")
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    raise AdminApiError("BAD_REQUEST", "bad chunk size")
                if size == 0:
                    for _ in range(32):
                        t = self.rfile.readline(8192)
                        if t in (b"\r\n", b"\n", b""):
                            break
                    break
                if len(data) + size > cfg.max_body_bytes:
                    raise AdminApiError("PAYLOAD_TOO_LARGE", f"request body exceeds {cfg.max_body_bytes} bytes")
                chunk = self.rfile.read(size)
                if len(chunk) != size:
                    raise AdminApiError("BAD_REQUEST", "truncated chunk")
                data += chunk
                self.rfile.read(2)
            return bytes(data)
        cl = self.headers.get("Content-Length")
        if cl is None:
            return b""
        try:
            n = int(cl)
        except ValueError:
            raise AdminApiError("BAD_REQUEST", "invalid Content-Length")
        if n < 0:
            raise AdminApiError("BAD_REQUEST", "invalid Content-Length")
        if n > cfg.max_body_bytes:
            raise AdminApiError("PAYLOAD_TOO_LARGE", f"request body exceeds {cfg.max_body_bytes} bytes")
        if n == 0:
            return b""
        data = self.rfile.read(n)
        if len(data) != n:
            raise AdminApiError("BAD_REQUEST", "truncated request body")
        return data

    def _json_body(self, required: bool = True) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw.strip():
            if required:
                return {}
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise AdminApiError("BAD_REQUEST", "body is not valid JSON")
        if not isinstance(obj, dict):
            raise AdminApiError("BAD_REQUEST", "body must be a JSON object")
        return obj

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

    # ------------------------------------------------------------ core
    def _serve(self) -> None:
        cfg = self._cfg()
        method = self.command
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        query = urllib.parse.parse_qs(parsed.query)
        request_id = uuid.uuid4().hex
        peer = self._peer()
        audit_entry: Dict[str, Any] = {
            "at": cfg.clock(), "actor": "admin-api", "peer": peer, "method": method,
            "path": path, "request_id": request_id, "instance_id": cfg.instance_id,
        }
        try:
            # 1) 来源仅回环
            if not peer_is_allowed(peer, cfg.allow_non_loopback):
                raise AdminApiError("FORBIDDEN", "management API accepts loopback sources only")

            # 2) 认证：Bearer + 常量时间比较
            auth = self.headers.get("Authorization") or ""
            expected = cfg.token or ""
            provided = ""
            if auth[:7].lower() == "bearer ":
                provided = auth[7:].strip()
            if not provided or not expected or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
                raise AdminApiError("UNAUTHORIZED", "missing or invalid bearer token")

            if not (path == API_PREFIX or path.startswith(API_PREFIX + "/")):
                raise AdminApiError("NOT_FOUND", "unknown path")
            sub = path[len(API_PREFIX):] or "/"
            audit_entry["route"] = f"{method} {sub}"

            status, payload = self._dispatch(method, sub, query, cfg, audit_entry)
            # 先落审计再回包：调用方看到结果时审计记录必已持久化（Unsafe 操作留痕）。
            self.server.audit({**audit_entry, "outcome": f"http_{status}"})  # type: ignore[attr-defined]
            self._send(status, payload, request_id)
        except AdminApiError as exc:
            self.server.audit({**audit_entry, "outcome": f"error:{exc.code}"})  # type: ignore[attr-defined]
            self._error(exc.code, exc.message, exc.http_status, request_id)
        except Exception:  # noqa: BLE001 — 不外泄内部细节
            self.server.audit({**audit_entry, "outcome": "error:INTERNAL"})  # type: ignore[attr-defined]
            self._error("INTERNAL", "internal error", 500, request_id)

    def _dispatch(self, method: str, sub: str, query: Dict[str, List[str]],
                  cfg: AdminConfig, audit_entry: Dict[str, Any]) -> tuple:
        dispatcher = cfg.dispatcher
        hooks = cfg.hooks
        now = cfg.clock()

        # ---------------- /status
        if sub == "/status":
            if method != "GET" and method != "HEAD":
                raise AdminApiError("METHOD_NOT_ALLOWED", "status is read-only")
            fn = hooks.get("status")
            if fn is None:
                raise AdminApiError("NOT_FOUND", "status snapshot not configured")
            snap = fn()
            if not isinstance(snap, dict):
                raise AdminApiError("INTERNAL", "status provider returned non-object")
            out = {
                "schema_version": snap.get("schema_version", SCHEMA_VERSION),
                "revision": snap.get("revision", 0),
                "writer_instance_id": snap.get("writer_instance_id", cfg.instance_id),
                "updated_at": snap.get("updated_at", now),
                "snapshot": snap,
            }
            return 200, out

        # ---------------- /health
        if sub == "/health":
            if method != "GET" and method != "HEAD":
                raise AdminApiError("METHOD_NOT_ALLOWED", "health is read-only")
            fn = hooks.get("health")
            data = fn() if fn is not None else {"overall": "UNKNOWN", "layers": []}
            out = {
                "revision": data.get("revision", 0) if isinstance(data, dict) else 0,
                "writer_instance_id": cfg.instance_id,
                "updated_at": now,
                "health": data,
            }
            return 200, out

        # ---------------- /leases
        if sub == "/leases":
            if method != "GET" and method != "HEAD":
                raise AdminApiError("METHOD_NOT_ALLOWED", "leases is read-only")
            fn = hooks.get("leases")
            data = fn() if fn is not None else {}
            out = {
                "revision": data.get("revision", 0) if isinstance(data, dict) else 0,
                "writer_instance_id": cfg.instance_id,
                "updated_at": now,
                "leases": data,
            }
            return 200, out

        m = re.fullmatch(r"/leases/([^/]+)/release", sub)
        if m:
            if method != "POST":
                raise AdminApiError("METHOD_NOT_ALLOWED", "release requires POST")
            group = urllib.parse.unquote(m.group(1))
            body = self._json_body(required=False)
            fencing = body.get("fencing_token")
            if isinstance(fencing, bool) or not isinstance(fencing, int):
                raise AdminApiError("BAD_REQUEST", "fencing_token (integer) is required")
            fn = hooks.get("release_lease")
            if fn is None:
                raise AdminApiError("NOT_FOUND", "release handler not configured")
            audit_entry["group"] = group
            audit_entry["fencing_token"] = fencing
            result = fn(group, fencing)
            return 200, {"result": result if result is not None else {"released": True}}

        # ---------------- /config
        if sub == "/config":
            if method == "PUT":
                body = self._json_body()
                if_match_raw = self.headers.get("If-Match")
                if if_match_raw is None:
                    raise AdminApiError("BAD_REQUEST", "If-Match revision header is required")
                try:
                    if_match = int(if_match_raw.strip().strip('"').removeprefix("W/").strip('"'))
                except ValueError:
                    raise AdminApiError("BAD_REQUEST", "If-Match must be an integer revision")
                fn = hooks.get("put_config")
                if fn is None:
                    raise AdminApiError("NOT_FOUND", "config handler not configured")
                audit_entry["if_match"] = if_match
                audit_entry["keys"] = sorted(body.keys())
                result = fn(body, if_match)
                return 200, {"result": result}
            if method == "GET" or method == "HEAD":
                fn = hooks.get("get_config")
                if fn is None:
                    raise AdminApiError("NOT_FOUND", "config handler not configured")
                data = fn()
                return 200, {"revision": data.get("revision", 0) if isinstance(data, dict) else 0,
                             "writer_instance_id": cfg.instance_id, "updated_at": now, "config": data}
            raise AdminApiError("METHOD_NOT_ALLOWED", "config supports GET/PUT")

        # ---------------- /reconcile
        if sub == "/reconcile":
            if method != "POST":
                raise AdminApiError("METHOD_NOT_ALLOWED", "reconcile requires POST")
            body = self._json_body(required=False)
            fn = hooks.get("reconcile")
            if fn is None:
                raise AdminApiError("NOT_FOUND", "reconcile handler not configured")
            result = fn(body)
            return 200, {"result": result}

        # ---------------- /commands ...
        if dispatcher is None:
            raise AdminApiError("NOT_FOUND", "command dispatcher not configured")

        if sub == "/commands" or sub == "/commands/":
            if method == "POST":
                body = self._json_body()
                command = body.get("command")
                target = body.get("target", "default")
                if not isinstance(command, str) or not command.strip():
                    raise AdminApiError("BAD_REQUEST", "command is required")
                if not isinstance(target, str) or not target.strip():
                    raise AdminApiError("BAD_REQUEST", "target must be a non-empty string")
                idem = body.get("idempotency_key")
                if idem is not None and not isinstance(idem, str):
                    raise AdminApiError("BAD_REQUEST", "idempotency_key must be a string")
                deadline_ms = body.get("deadline_ms")
                deadline_sec = None
                if deadline_ms is not None:
                    if isinstance(deadline_ms, bool) or not isinstance(deadline_ms, (int, float)) or deadline_ms <= 0:
                        raise AdminApiError("BAD_REQUEST", "deadline_ms must be a positive number")
                    deadline_sec = float(deadline_ms) / 1000.0
                fencing = body.get("fencing_token", 0)
                if isinstance(fencing, bool) or not isinstance(fencing, int) or fencing < 0:
                    raise AdminApiError("BAD_REQUEST", "fencing_token must be a non-negative integer")
                audit_entry["command"] = command
                audit_entry["target"] = target
                try:
                    rec = dispatcher.submit(command=command.strip(), target=target.strip(),
                                            idempotency_key=idem, deadline_sec=deadline_sec,
                                            fencing_token=fencing)
                except CommandError as exc:
                    raise AdminApiError(exc.code, exc.message)
                audit_entry["command_request_id"] = rec["request_id"]
                audit_entry["status"] = rec["status"]
                return 202, {"request_id": rec["request_id"], "command": rec}
            if method == "GET" or method == "HEAD":
                domain = (query.get("domain") or [None])[0]
                status_filter = (query.get("status") or [None])[0]
                recs = dispatcher.all_records()
                if domain:
                    recs = [r for r in recs if r.get("domain") == domain]
                if status_filter:
                    recs = [r for r in recs if r.get("status") == status_filter]
                return 200, {"commands": recs, "count": len(recs)}
            raise AdminApiError("METHOD_NOT_ALLOWED", "commands supports GET/POST")

        m = re.fullmatch(r"/commands/([^/]+)/cancel", sub)
        if m:
            if method != "POST":
                raise AdminApiError("METHOD_NOT_ALLOWED", "cancel requires POST")
            rid = urllib.parse.unquote(m.group(1))
            try:
                outcome = dispatcher.cancel(rid)
                rec = dispatcher.get(rid)
            except CommandError as exc:
                raise AdminApiError(exc.code, exc.message)
            audit_entry["command_request_id"] = rid
            audit_entry["cancel"] = outcome
            return 200, {"request_id": rid, "cancel": outcome,
                         "status": rec["status"] if rec else None, "command": rec}

        m = re.fullmatch(r"/commands/([^/]+)", sub)
        if m:
            if method != "GET" and method != "HEAD":
                raise AdminApiError("METHOD_NOT_ALLOWED", "command query is read-only")
            rid = urllib.parse.unquote(m.group(1))
            rec = dispatcher.get(rid)
            if rec is None:
                raise AdminApiError("NOT_FOUND", f"command {rid} not found")
            return 200, {"request_id": rid, "command": rec}

        raise AdminApiError("NOT_FOUND", "unknown path")
