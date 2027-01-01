"""平面隔离测试：管理面阻塞不影响数据面实时转发（ADR-002 要求 test_admin_stall_not_blocking_relay）。"""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.control.admin_api import AdminApiServer, AdminConfig  # noqa: E402
from watchdog.proxy.data_plane import DataPlaneConfig, DataPlaneServer  # noqa: E402
from watchdog.proxy.inference_lease import InferenceLeaseManager  # noqa: E402

TOKEN = "c" * 64


class _MiniUpstream(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.sse_delay = 0.02
        self.sse_chunks = 10
        super().__init__(("127.0.0.1", 0), _MiniHandler)

    @property
    def port(self):
        return int(self.server_address[1])

    def start(self):
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def handle_error(self, request, client_address):
        return

    def stop(self):
        try:
            self.shutdown()
            self.server_close()
        except Exception:  # noqa: BLE001
            pass


class _MiniHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):  # noqa: N802
        self._handle()

    def do_POST(self):  # noqa: N802
        self._handle()

    def _handle(self):
        srv: _MiniUpstream = self.server  # type: ignore[assignment]
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.startswith("/v1/sse"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(srv.sse_chunks):
                time.sleep(srv.sse_delay)
                data = f"data: {i}\n\n".encode()
                try:
                    self.wfile.write(b"%X\r\n" % len(data) + data + b"\r\n")
                    self.wfile.flush()
                except OSError:
                    return
            try:
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
            return
        payload = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            pass


def _req(port, method, path, body=None, headers=None, timeout=10):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


class TestPlaneIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.upstream = _MiniUpstream()
        self.upstream.start()
        self.stall_gate = threading.Event()
        self.stalled = threading.Event()
        self.block_admin = False
        self.calls = []

        def stalled_status():
            self.calls.append("status_enter")
            if self.block_admin:
                self.stalled.set()
                self.stall_gate.wait(5.0)  # 模拟管理面慢操作（回收/配置汇总等）
            return {"schema_version": 2, "revision": 1, "writer_instance_id": "admin-iso", "updated_at": time.time(),
                    "lifecycle": {"state": "READY"}}

        self.mgr = InferenceLeaseManager(lease_dir=os.path.join(self.tmp, "leases"), instance_id="proxy-iso")
        self.cfg = DataPlaneConfig(listen_port=0, upstream_port=self.upstream.port, runtime_dir=self.tmp,
                                   lease_manager=self.mgr)
        self.dp = DataPlaneServer(self.cfg)
        self.dp.start()
        self.admin = AdminApiServer(AdminConfig(listen_port=0, token=TOKEN, hooks={"status": stalled_status},
                                                instance_id="admin-iso"))
        self.admin.start()

    def tearDown(self):
        self.stall_gate.set()
        self.admin.stop()
        self.dp.stop()
        self.upstream.stop()
        self._tmp.cleanup()

    def test_admin_stall_not_blocking_relay(self):
        self.block_admin = True
        admin_result = {}

        def call_admin():
            t0 = time.time()
            status, data = _req(self.admin.port, "GET", "/admin/v2/status",
                                headers={"Authorization": f"Bearer {TOKEN}"}, timeout=10)
            admin_result.update(status=status, elapsed=time.time() - t0, body=json.loads(data.decode()))

        th = threading.Thread(target=call_admin)
        th.start()
        self.assertTrue(self.stalled.wait(3.0), "管理面应已进入阻塞")
        self.assertFalse(self.stall_gate.is_set())

        # 管理面被阻塞期间，数据面推理转发照常且快速完成
        t0 = time.time()
        status, data = _req(self.dp.port, "POST", "/v1/echo", body=b'{"model":"m1"}',
                            headers={"Content-Type": "application/json"}, timeout=5)
        elapsed = time.time() - t0
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data.decode()), {"ok": True})
        self.assertLess(elapsed, 1.0, f"数据面转发被管理面阻塞拖慢：{elapsed:.2f}s")

        # 管理面仍在处理中（请求线程未被终止）
        self.assertTrue(th.is_alive())
        self.assertEqual(admin_result, {})
        self.stall_gate.set()
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertEqual(admin_result["status"], 200)
        self.assertEqual(admin_result["body"]["snapshot"]["lifecycle"]["state"], "READY")

    def test_admin_status_fast_during_long_sse_stream(self):
        result = {}

        def stream():
            conn = http.client.HTTPConnection("127.0.0.1", self.dp.port, timeout=10)
            try:
                conn.request("POST", "/v1/sse", body=b'{"model":"m1","stream":true}',
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                while resp.read1(4096):
                    pass
                result["status"] = resp.status
            finally:
                conn.close()

        t = threading.Thread(target=stream)
        t.start()
        time.sleep(0.05)  # 让 SSE 流进入转发中
        t0 = time.time()
        status, data = _req(self.admin.port, "GET", "/admin/v2/status",
                            headers={"Authorization": f"Bearer {TOKEN}"}, timeout=5)
        elapsed = time.time() - t0
        self.assertEqual(status, 200)
        self.assertLess(elapsed, 1.0)
        # 查询期间流式推理有租约保护
        self.assertFalse(self.mgr.unload_gate()["allowed"])
        t.join(10)
        self.assertEqual(result["status"], 200)
        self.assertTrue(self.mgr.unload_gate()["allowed"])


if __name__ == "__main__":
    unittest.main()
