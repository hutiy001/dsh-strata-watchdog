"""Data Plane 代理测试（规范 §2.2 / §12，ADR-002 / ADR-007）。"""

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.proxy.data_plane import DataPlaneConfig, DataPlaneServer  # noqa: E402
from watchdog.proxy.inference_lease import InferenceLeaseManager  # noqa: E402


def wait_until(cond, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = cond()
        if v:
            return v
        time.sleep(interval)
    return cond()


class FakeUpstream(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.records = []
        self.records_lock = threading.Lock()
        self.sse_chunks = 5
        self.sse_delay = 0.0
        self.sse_trailer_delay = 0.0
        self.slow_delay = 0.3
        self.client_gone_events = 0
        super().__init__(("127.0.0.1", 0), _FakeUpstreamHandler)

    @property
    def port(self):
        return int(self.server_address[1])

    def start(self):
        self._t = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._t.start()

    def stop(self):
        try:
            self.shutdown()
            self.server_close()
        except Exception:  # noqa: BLE001
            pass

    def last_record(self):
        with self.records_lock:
            return self.records[-1] if self.records else None

    def handle_error(self, request, client_address):
        return

    def count_records(self):
        with self.records_lock:
            return len(self.records)


class _FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):  # noqa: N802
        self._handle()

    def do_POST(self):  # noqa: N802
        self._handle()

    def _handle(self):
        srv: FakeUpstream = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        rec = {
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        }
        with srv.records_lock:
            srv.records.append(rec)
        path = urllib.parse.urlsplit(self.path).path

        if path == "/v1/models":
            self._json(200, {"data": [{"id": "m1"}]})
            return
        if path == "/v1/echo":
            try:
                parsed = json.loads(body.decode("utf-8")) if body else None
            except ValueError:
                parsed = None
            self._json(200, {"echo": parsed})
            return
        if path == "/v1/slow":
            time.sleep(srv.slow_delay)
            self._json(200, {"ok": True, "path": self.path})
            return
        if path == "/health":
            if srv.slow_delay:
                time.sleep(srv.slow_delay)
            self._json(200, {"status": "ok"})
            return
        if path == "/v1/sse":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            completed = True
            for i in range(srv.sse_chunks):
                if srv.sse_delay:
                    time.sleep(srv.sse_delay)
                data = f"data: chunk{i}\n\n".encode("utf-8")
                try:
                    self.wfile.write(b"%X\r\n" % len(data) + data + b"\r\n")
                    self.wfile.flush()
                except OSError:
                    completed = False
                    srv.client_gone_events += 1
                    break
            if completed:
                if srv.sse_trailer_delay:
                    time.sleep(srv.sse_trailer_delay)
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    srv.client_gone_events += 1
            return
        self._json(404, {"error": "not found"})

    def _json(self, status, obj):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            pass


def http_request(port, method, path, body=None, headers=None, timeout=10):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        data = resp.read()
        out_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, out_headers, data
    finally:
        conn.close()


class DataPlaneTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.events = []
        self.mgr = InferenceLeaseManager(lease_dir=os.path.join(self.tmp, "leases"), instance_id="proxy-test",
                                         on_event=lambda ev, kv: self.events.append((ev, kv)))
        self.cfg = DataPlaneConfig(listen_port=0, upstream_port=self.upstream.port, runtime_dir=self.tmp,
                                   lease_manager=self.mgr, upstream_timeout_sec=10.0)
        self.dp = DataPlaneServer(self.cfg)
        self.dp.start()
        self.port = self.dp.port

    def tearDown(self):
        self.dp.stop()
        self.upstream.stop()
        self._tmp.cleanup()


class TestDataPlaneBasics(DataPlaneTestBase):
    def test_post_forwarded_body_and_lease_released(self):
        body = json.dumps({"model": "m1", "messages": [{"role": "user", "content": "hi"}]}).encode()
        status, headers, data = http_request(self.port, "POST", "/v1/echo", body=body,
                                             headers={"Content-Type": "application/json", "Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200)
        out = json.loads(data.decode())
        self.assertEqual(out["echo"]["model"], "m1")
        rec = self.upstream.last_record()
        self.assertEqual(rec["method"], "POST")
        self.assertEqual(rec["path"], "/v1/echo")
        self.assertEqual(rec["body"], body)
        self.assertEqual(rec["headers"].get("authorization"), "Bearer sk-test")
        # 租约登记并 finally 释放
        self.assertIn("registered", [e for e, _ in self.events])
        # 客户端先读到完整响应，服务端线程随后才在 finally 释放租约：等待其落地
        self.assertTrue(wait_until(lambda: "released" in [e for e, _ in self.events]),
                        f"lease not released, events={self.events}")
        self.assertTrue(wait_until(lambda: self.mgr.snapshot()["active_count"] == 0))
        snap = self.mgr.snapshot()
        self.assertEqual(snap["active_count"], 0)
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        self.assertEqual(os.listdir(self.mgr.lease_dir), [])

    def test_hook_transform_body_and_hook_error_safety(self):
        def hook(b, ctx):
            obj = json.loads(b.decode())
            obj["injected"] = True
            return json.dumps(obj).encode()

        self.cfg.request_hook = hook
        body = json.dumps({"model": "m1"}).encode()
        status, _, data = http_request(self.port, "POST", "/v1/echo", body=body)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data.decode())["echo"]["injected"])

        def bad_hook(b, ctx):
            raise RuntimeError("boom")

        self.cfg.request_hook = bad_hook
        n_before = self.upstream.count_records()
        status, _, data = http_request(self.port, "POST", "/v1/echo", body=body)
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data.decode())["error"]["code"], "INTERNAL")
        self.assertEqual(self.upstream.count_records(), n_before)
        self.assertEqual(self.dp.snapshot()["metrics"]["hook_errors"], 1)
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)

    def test_hop_by_hop_and_watchdog_headers_not_forwarded(self):
        body = json.dumps({"model": "m1"}).encode()
        status, _, _ = http_request(self.port, "POST", "/v1/echo", body=body, headers={
            "Proxy-Authorization": "Basic c2VjcmV0", "X-Watchdog-Source": "user", "X-Custom": "1"})
        self.assertEqual(status, 200)
        h = self.upstream.last_record()["headers"]
        self.assertNotIn("proxy-authorization", h)
        self.assertNotIn("x-watchdog-source", h)
        self.assertNotIn("x-watchdog-request-id", h)  # 默认不发送
        self.assertEqual(h.get("x-custom"), "1")
        self.assertTrue(h.get("host", "").startswith("127.0.0.1"))

    def test_emit_request_id_header_when_enabled(self):
        self.cfg.emit_request_id_header = True
        body = json.dumps({"model": "m1"}).encode()
        http_request(self.port, "POST", "/v1/echo", body=body,
                     headers={"X-Watchdog-Request-Id": "evil", "X-Watchdog-Source": "probe"})
        h = self.upstream.last_record()["headers"]
        rid = h.get("x-watchdog-request-id")
        self.assertIsNotNone(rid)
        self.assertEqual(len(rid), 32)
        self.assertNotEqual(rid, "evil")  # 客户端伪造的 X-Watchdog-* 被丢弃后重新生成
        self.assertNotIn("x-watchdog-source", h)

    def test_admin_prefix_not_exposed_on_data_plane(self):
        status, _, data = http_request(self.port, "GET", "/admin/v2/status")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data.decode())["error"]["code"], "NOT_FOUND")
        status, _, data = http_request(self.port, "POST", "/admin/v2/commands", body=b'{"command":"model.load"}',
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(status, 404)
        self.assertGreaterEqual(self.dp.snapshot()["metrics"]["admin_rejected"], 2)
        self.assertEqual(self.upstream.count_records(), 0)
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)

    def test_body_too_large_413(self):
        self.cfg.max_request_bytes = 1024
        status, _, data = http_request(self.port, "POST", "/v1/echo", body=b"x" * 4096,
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(data.decode())["error"]["code"], "PAYLOAD_TOO_LARGE")
        self.assertEqual(self.upstream.count_records(), 0)
        self.assertEqual(self.dp.snapshot()["metrics"]["rejected_too_large"], 1)
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)

    def test_chunked_request_body_reassembled_to_content_length(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/v1/echo")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.putheader("Content-Type", "application/json")
            conn.endheaders()
            conn.send(b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")
            resp = conn.getresponse()
            data = resp.read()
        finally:
            conn.close()
        self.assertEqual(resp.status, 200)
        rec = self.upstream.last_record()
        self.assertEqual(rec["body"], b"hello world")
        self.assertEqual(rec["headers"].get("content-length"), "11")
        self.assertNotIn("transfer-encoding", rec["headers"])
        self.assertTrue(wait_until(lambda: self.mgr.snapshot()["active_count"] == 0))

    def test_upstream_unavailable_returns_502_and_releases(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
        s.close()
        cfg = DataPlaneConfig(listen_port=0, upstream_port=dead_port, runtime_dir=self.tmp, lease_manager=self.mgr,
                              connect_timeout_sec=1.0)
        dp2 = DataPlaneServer(cfg)
        dp2.start()
        try:
            status, _, data = http_request(dp2.port, "POST", "/v1/echo", body=b'{"model":"m1"}')
        finally:
            dp2.stop()
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data.decode())["error"]["code"], "UPSTREAM_UNAVAILABLE")
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)
        self.assertGreaterEqual(self.mgr.snapshot()["stats"]["released"], 1)

    def test_invalid_content_length_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/v1/echo")
            conn.putheader("Content-Length", "abc")
            conn.endheaders()
            resp = conn.getresponse()
            data = resp.read()
        finally:
            conn.close()
        self.assertEqual(resp.status, 400)
        self.assertEqual(json.loads(data.decode())["error"]["code"], "BAD_REQUEST")


class TestDataPlaneLeases(DataPlaneTestBase):
    def test_probe_does_not_block_while_user_request_does(self):
        self.upstream.slow_delay = 0.5

        # 1) 探测 GET /v1/slow → probe 来源不阻断卸载
        result = {}

        def do_get():
            result["get"] = http_request(self.port, "GET", "/v1/slow")

        t = threading.Thread(target=do_get)
        t.start()
        lease = wait_until(lambda: next((l for l in self.mgr.snapshot()["leases"]
                                         if l["state"] == "ACTIVE"), None))
        self.assertIsNotNone(lease)
        self.assertEqual(lease["source_class"], "probe")
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        t.join(5)
        self.assertEqual(result["get"][0], 200)
        self.assertTrue(self.mgr.unload_gate()["allowed"])

        # 2) 用户 POST /v1/slow → user 来源阻断卸载
        result2 = {}

        def do_post():
            result2["post"] = http_request(self.port, "POST", "/v1/slow", body=b'{"model":"m1"}')

        t2 = threading.Thread(target=do_post)
        t2.start()
        lease2 = wait_until(lambda: next((l for l in self.mgr.snapshot()["leases"]
                                          if l["state"] == "ACTIVE" and l["source_class"] == "user"), None))
        self.assertIsNotNone(lease2)
        # 上游状态只在请求成功发出之后才从 idle 升级为 active（生产语义不变）：
        # 租约登记成功 ≠ 上游已在执行，这里等待状态升级后再断言。
        lease2 = wait_until(lambda: next((l for l in self.mgr.snapshot()["leases"]
                                         if l["request_id"] == lease2["request_id"]
                                         and l["upstream_state"] == "active"), None))
        self.assertIsNotNone(lease2)
        gate = self.mgr.unload_gate()
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["reason"], "BUSY")
        self.assertEqual(gate["leases"][0]["request_id"], lease2["request_id"])
        self.assertEqual(lease2["client_state"], "connected")
        self.assertEqual(lease2["upstream_state"], "active")
        t2.join(5)
        self.assertEqual(result2["post"][0], 200)
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)

    def test_health_path_classified_as_health(self):
        self.upstream.slow_delay = 0.3
        result = {}

        def do_get():
            result["r"] = http_request(self.port, "GET", "/health")

        t = threading.Thread(target=do_get)
        t.start()
        lease = wait_until(lambda: next((l for l in self.mgr.snapshot()["leases"]
                                         if l["state"] == "ACTIVE"), None))
        self.assertIsNotNone(lease)
        self.assertEqual(lease["source_class"], "health")
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        t.join(5)
        self.assertEqual(result["r"][0], 200)

    def test_sse_streams_incrementally_touches_lease_and_releases(self):
        self.upstream.sse_chunks = 6
        self.upstream.sse_delay = 0.1
        snapshots = []
        done = threading.Event()
        result = {}

        def client():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request("POST", "/v1/sse", body=b'{"model":"m1","stream":true}',
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                chunks = []
                while True:
                    c = resp.read1(4096)
                    if not c:
                        break
                    chunks.append((time.time(), c))
                result["status"] = resp.status
                result["chunks"] = chunks
            finally:
                conn.close()
                done.set()

        t = threading.Thread(target=client)
        t.start()
        poll_end = time.time() + 2.0
        while not done.is_set() and time.time() < poll_end:
            active = [l for l in self.mgr.snapshot()["leases"] if l["source_class"] == "user"]
            if active:
                snapshots.append((active[0]["last_activity"], active[0]["state"]))
                self.assertFalse(self.mgr.unload_gate()["allowed"])
            time.sleep(0.03)
        t.join(10)
        self.assertTrue(done.is_set())
        self.assertEqual(result["status"], 200)
        text = b"".join(c for _, c in result["chunks"]).decode()
        for i in range(6):
            self.assertIn(f"data: chunk{i}", text)
        # 实时转发：首块到达明显早于末块（非整包缓存）
        times = [ts for ts, _ in result["chunks"]]
        self.assertGreaterEqual(len(times), 4)
        self.assertGreater(times[-1] - times[0], 0.25)
        # chunk 热路径更新 last_activity（至少出现 2 个不同时间）
        self.assertGreaterEqual(len(set(ts for ts, _ in snapshots)), 2)
        # 完成后释放
        self.assertTrue(wait_until(lambda: self.mgr.snapshot()["active_count"] == 0, timeout=3.0))
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        self.assertEqual(self.dp.snapshot()["metrics"]["sse_requests"], 1)

    def test_client_disconnect_mid_stream_protects_lease_until_reconciled(self):
        self.upstream.sse_chunks = 500
        self.upstream.sse_delay = 0.02
        body = b'{"model":"m1","stream":true}'
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        req = (
            "POST /v1/sse HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body
        s.sendall(req)
        first = s.recv(1024)
        self.assertIn(b"200", first)
        # 粗鲁断开
        s.close()

        protected = wait_until(
            lambda: next((l for l in self.mgr.snapshot()["leases"]
                          if l["source_class"] == "user" and l["upstream_state"] == "unknown"), None),
            timeout=8.0)
        self.assertIsNotNone(protected, "客户端断开后租约应进入 upstream unknown 保护")
        self.assertEqual(protected["client_state"], "disconnected")
        self.assertEqual(protected["state"], "ACTIVE")
        gate = self.mgr.unload_gate()
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["leases"][0]["request_id"], protected["request_id"])
        # 上游连接被关闭（生成停止）
        self.assertTrue(wait_until(lambda: self.upstream.client_gone_events >= 1, timeout=5.0))
        self.assertGreaterEqual(self.dp.snapshot()["metrics"]["client_disconnects"], 1)
        names = [e for e, _ in self.events]
        self.assertIn("upstream_unknown", names)
        # 未核对前不得卸载
        self.assertFalse(self.mgr.unload_gate()["allowed"])
        # 核对确认上游已停止 → 释放
        self.mgr.reconcile(protected["lease_id"], False)
        self.assertTrue(wait_until(lambda: self.mgr.unload_gate()["allowed"], timeout=2.0))
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)

    def test_client_disconnect_after_upstream_eof_releases_lease(self):
        # 上游已完整发送全部数据块（EOS），仅终块延迟；客户端读完数据即关闭。
        # 终块写回时客户端已断开 → 应按"已完成"释放租约，而非进入
        # upstream unknown 保守保护（否则 EOS 后客户端立即关闭的常见行为
        # 会触发 600s 宽限，误伤空闲卸载）。
        self.upstream.sse_chunks = 3
        self.upstream.sse_delay = 0.05
        self.upstream.sse_trailer_delay = 0.8
        body = b'{"model":"m1","stream":true}'
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        req = (
            "POST /v1/sse HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body
        s.sendall(req)
        buf = b""
        deadline = time.time() + 5
        while time.time() < deadline and buf.count(b"data: chunk") < 3:
            piece = s.recv(4096)
            if not piece:
                break
            buf += piece
        self.assertGreaterEqual(buf.count(b"data: chunk"), 3)
        s.close()
        released = wait_until(
            lambda: next((l for l in self.mgr.snapshot()["leases"]
                          if l["source_class"] == "user" and l["state"] == "RELEASED"), None),
            timeout=5.0)
        self.assertIsNotNone(released, "EOS 后客户端断开应按完成释放租约")
        self.assertIn(released["release_reason"],
                      ("completed", "completed_client_closed_after_eos"))
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        self.assertGreaterEqual(self.dp.snapshot()["metrics"]["client_disconnects"], 1)

    def test_concurrent_requests_distinct_leases(self):
        self.upstream.slow_delay = 0.4
        results = []
        lock = threading.Lock()

        def worker(i):
            st, _, _ = http_request(self.port, "POST", f"/v1/slow?i={i}", body=json.dumps({"model": f"m-{i}"}).encode())
            with lock:
                results.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        peak = 0
        poll_end = time.time() + 2.0
        while time.time() < poll_end and any(t.is_alive() for t in threads):
            peak = max(peak, self.mgr.snapshot()["blocking_count"])
            time.sleep(0.02)
        for t in threads:
            t.join(10)
        self.assertEqual(results, [200, 200, 200, 200])
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)
        self.assertTrue(self.mgr.unload_gate()["allowed"])


if __name__ == "__main__":
    unittest.main()
