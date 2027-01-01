"""Control Plane Management API 测试（规范 §5 / §12，ADR-002 / ADR-006）。"""

import http.client
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.control.admin_api import (  # noqa: E402
    AdminApiError,
    AdminApiServer,
    AdminConfig,
    ensure_admin_token,
    peer_is_allowed,
)
from watchdog.control.commands import CommandDispatcher  # noqa: E402

TOKEN = "a" * 64


def api_request(port, method, path, body=None, token=TOKEN, headers=None, timeout=10):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    h = dict(headers or {})
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = body if isinstance(body, (bytes, str)) else json.dumps(body).encode("utf-8")
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=raw, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def api_json(port, method, path, body=None, **kw):
    status, headers, data = api_request(port, method, path, body=body, **kw)
    try:
        obj = json.loads(data.decode("utf-8"))
    except ValueError:
        obj = {"_raw": data}
    return status, obj


class AdminApiTestBase(unittest.TestCase):
    max_pending = 32

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.dispatcher = CommandDispatcher(dir=os.path.join(self.tmp, "commands"), max_pending=self.max_pending)
        self.calls = []
        self.state = {"revision": 3, "config": {"idle_timeout_sec": 300}}
        self.audit_path = os.path.join(self.tmp, "audit.jsonl")
        hooks = {
            "status": self._status,
            "health": self._health,
            "leases": self._leases,
            "release_lease": self._release_lease,
            "put_config": self._put_config,
            "get_config": self._get_config,
            "reconcile": self._reconcile,
        }
        self.cfg = AdminConfig(listen_port=0, token=TOKEN, dispatcher=self.dispatcher, hooks=hooks,
                               audit_path=self.audit_path, instance_id="admin-test")
        self.srv = AdminApiServer(self.cfg)
        self.srv.start()
        self.port = self.srv.port

    def tearDown(self):
        self.srv.stop()
        self._tmp.cleanup()

    def _status(self):
        return {"schema_version": 2, "revision": self.state["revision"], "writer_instance_id": "admin-test",
                "updated_at": 123.0, "lifecycle": {"state": "READY"}}

    def _health(self):
        return {"overall": "OK", "layers": [{"name": "process", "state": "OK"}]}

    def _leases(self):
        return {"gpu": {"leases": []}, "inference": {"leases": []}, "revision": 7}

    def _release_lease(self, group, fencing_token):
        self.calls.append(("release_lease", group, fencing_token))
        if fencing_token != 5:
            raise AdminApiError("BAD_STATE", "fencing_token mismatch")
        return {"group": group, "released": True}

    def _put_config(self, payload, if_match):
        self.calls.append(("put_config", dict(payload), if_match))
        if if_match != self.state["revision"]:
            raise AdminApiError("REVISION_CONFLICT", f"expected {self.state['revision']}")
        self.state["revision"] += 1
        self.state["config"].update(payload)
        return {"revision": self.state["revision"], "config": dict(self.state["config"])}

    def _get_config(self):
        return {"revision": self.state["revision"], "config": dict(self.state["config"])}

    def _reconcile(self, payload):
        self.calls.append(("reconcile", dict(payload)))
        return {"reconciled": True}


class TestAdminAuthAndRoutes(AdminApiTestBase):
    def test_missing_or_wrong_token_401(self):
        status, obj = api_json(self.port, "GET", "/admin/v2/status", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(obj["error"]["code"], "UNAUTHORIZED")
        status, obj = api_json(self.port, "GET", "/admin/v2/status", token="b" * 64)
        self.assertEqual(status, 401)
        # 非 Bearer 方案
        status, obj = api_json(self.port, "GET", "/admin/v2/status", token=None,
                               headers={"Authorization": f"Basic {TOKEN}"})
        self.assertEqual(status, 401)
        status, obj = api_json(self.port, "GET", "/admin/v2/status")
        self.assertEqual(status, 200)

    def test_peer_gate_helper(self):
        self.assertTrue(peer_is_allowed("127.0.0.1"))
        self.assertTrue(peer_is_allowed("::1"))
        self.assertFalse(peer_is_allowed("10.0.0.5"))
        self.assertTrue(peer_is_allowed("10.0.0.5", True))

    def test_status_envelope_and_snapshot(self):
        status, obj = api_json(self.port, "GET", "/admin/v2/status")
        self.assertEqual(status, 200)
        self.assertEqual(obj["schema_version"], 2)
        self.assertEqual(obj["revision"], 3)
        self.assertEqual(obj["writer_instance_id"], "admin-test")
        self.assertEqual(obj["snapshot"]["lifecycle"]["state"], "READY")
        self.assertEqual(obj["snapshot"]["schema_version"], 2)

    def test_health_and_leases(self):
        status, obj = api_json(self.port, "GET", "/admin/v2/health")
        self.assertEqual(status, 200)
        self.assertEqual(obj["health"]["overall"], "OK")
        status, obj = api_json(self.port, "GET", "/admin/v2/leases")
        self.assertEqual(status, 200)
        self.assertIn("gpu", obj["leases"])
        self.assertIn("inference", obj["leases"])
        self.assertEqual(obj["revision"], 7)

    def test_unknown_path_and_method(self):
        status, obj = api_json(self.port, "GET", "/admin/v2/nope")
        self.assertEqual(status, 404)
        self.assertEqual(obj["error"]["code"], "NOT_FOUND")
        status, obj = api_json(self.port, "GET", "/other/status")
        self.assertEqual(status, 404)
        status, obj = api_json(self.port, "POST", "/admin/v2/status", body={})
        self.assertEqual(status, 405)
        self.assertEqual(obj["error"]["code"], "METHOD_NOT_ALLOWED")

    def test_payload_too_large_413(self):
        big = b'{"x":"' + b"a" * (1024 * 1024 + 64) + b'"}'
        status, obj = api_json(self.port, "POST", "/admin/v2/commands", body=big)
        self.assertEqual(status, 413)
        self.assertEqual(obj["error"]["code"], "PAYLOAD_TOO_LARGE")
        status, obj = api_json(self.port, "GET", "/admin/v2/status")
        self.assertEqual(status, 200)  # 服务仍正常

    def test_malformed_json_400(self):
        status, obj = api_json(self.port, "POST", "/admin/v2/commands", body="{not json")
        self.assertEqual(status, 400)
        self.assertEqual(obj["error"]["code"], "BAD_REQUEST")

    def test_ensure_admin_token_generates_and_validates(self):
        p = os.path.join(self.tmp, "runtime", "admin.token")
        tok = ensure_admin_token(p)
        self.assertRegex(tok, r"^[0-9a-f]{64}$")
        self.assertEqual(ensure_admin_token(p), tok)
        with open(p, "w", encoding="utf-8") as f:
            f.write("short")
        with self.assertRaises(ValueError):
            ensure_admin_token(p)


class TestAdminCommands(AdminApiTestBase):
    def test_submit_query_idempotent_and_list(self):
        body = {"command": "model.load", "target": "default", "idempotency_key": "k1", "deadline_ms": 5000}
        status, obj = api_json(self.port, "POST", "/admin/v2/commands", body=body)
        self.assertEqual(status, 202)
        self.assertEqual(obj["schema_version"], 2)
        rid = obj["request_id"]
        self.assertEqual(obj["command"]["status"], "ACCEPTED")
        self.assertEqual(obj["command"]["domain"], "model:default")
        # 幂等：同 key 返回同一 request_id
        status, obj2 = api_json(self.port, "POST", "/admin/v2/commands", body=body)
        self.assertEqual(obj2["request_id"], rid)
        # 查询
        status, got = api_json(self.port, "GET", f"/admin/v2/commands/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(got["command"]["request_id"], rid)
        # 列表过滤
        status, lst = api_json(self.port, "GET", "/admin/v2/commands?domain=model:default&status=ACCEPTED")
        self.assertEqual(lst["count"], 1)
        status, lst = api_json(self.port, "GET", "/admin/v2/commands?status=COMPLETED")
        self.assertEqual(lst["count"], 0)
        status, obj = api_json(self.port, "GET", "/admin/v2/commands/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(obj["error"]["code"], "NOT_FOUND")

    def test_submit_validation_400(self):
        for bad in ({}, {"command": "", "target": "default"}, {"command": "model.load", "target": 5},
                    {"command": "model.load", "target": "default", "deadline_ms": -1},
                    {"command": "model.load", "target": "default", "deadline_ms": True},
                    {"command": "model.load", "target": "default", "idempotency_key": 5},
                    {"command": "model.load", "target": "default", "fencing_token": -1},
                    {"command": "model.load", "target": "default", "fencing_token": "1"}):
            status, obj = api_json(self.port, "POST", "/admin/v2/commands", body=bad)
            self.assertEqual(status, 400, f"body={bad} -> {status} {obj}")
            self.assertEqual(obj["error"]["code"], "BAD_REQUEST")

    def test_cancel_three_states(self):
        # 1) queued → cancelled_queued
        _, obj = api_json(self.port, "POST", "/admin/v2/commands", body={"command": "server.start", "target": "default"})
        rid = obj["request_id"]
        status, c = api_json(self.port, "POST", f"/admin/v2/commands/{rid}/cancel", body={})
        self.assertEqual(status, 200)
        self.assertEqual(c["cancel"], "cancelled_queued")
        self.assertEqual(c["status"], "CANCELLED")
        # 2) terminal → already_terminal（幂等）
        status, c = api_json(self.port, "POST", f"/admin/v2/commands/{rid}/cancel", body={})
        self.assertEqual(status, 200)
        self.assertEqual(c["cancel"], "already_terminal:CANCELLED")
        # 3) running → cancel_requested（仅置位，不落终态）
        _, obj = api_json(self.port, "POST", "/admin/v2/commands", body={"command": "model.load", "target": "m1"})
        rid2 = obj["request_id"]
        self.dispatcher.mark_running(rid2)
        status, c = api_json(self.port, "POST", f"/admin/v2/commands/{rid2}/cancel", body={})
        self.assertEqual(status, 200)
        self.assertEqual(c["cancel"], "cancel_requested")
        self.assertEqual(c["status"], "RUNNING")
        self.assertTrue(c["command"]["cancel_requested"])
        # 执行器确认停止后才落 CANCELLED
        self.dispatcher.confirm_cancel(rid2)
        _, got = api_json(self.port, "GET", f"/admin/v2/commands/{rid2}")
        self.assertEqual(got["command"]["status"], "CANCELLED")
        status, obj = api_json(self.port, "POST", "/admin/v2/commands/nope/cancel", body={})
        self.assertEqual(status, 404)

    def test_release_lease_requires_fencing_token(self):
        status, obj = api_json(self.port, "POST", "/admin/v2/leases/gpu-group-0/release", body={})
        self.assertEqual(status, 400)
        self.assertEqual(obj["error"]["code"], "BAD_REQUEST")
        status, obj = api_json(self.port, "POST", "/admin/v2/leases/gpu-group-0/release", body={"fencing_token": "x"})
        self.assertEqual(status, 400)
        status, obj = api_json(self.port, "POST", "/admin/v2/leases/gpu-group-0/release", body={"fencing_token": 4})
        self.assertEqual(status, 409)
        self.assertEqual(obj["error"]["code"], "BAD_STATE")
        status, obj = api_json(self.port, "POST", "/admin/v2/leases/gpu-group-0/release", body={"fencing_token": 5})
        self.assertEqual(status, 200)
        self.assertEqual(obj["result"]["released"], True)
        self.assertIn(("release_lease", "gpu-group-0", 5), self.calls)
        status, obj = api_json(self.port, "GET", "/admin/v2/leases/gpu-group-0/release")
        self.assertEqual(status, 405)

    def test_put_config_cas(self):
        status, obj = api_json(self.port, "PUT", "/admin/v2/config", body={"idle_timeout_sec": 60})
        self.assertEqual(status, 400)  # 缺 If-Match
        status, obj = api_json(self.port, "PUT", "/admin/v2/config", body={"idle_timeout_sec": 60},
                               headers={"If-Match": '"99"'})
        self.assertEqual(status, 409)
        self.assertEqual(obj["error"]["code"], "REVISION_CONFLICT")
        status, obj = api_json(self.port, "PUT", "/admin/v2/config", body={"idle_timeout_sec": 60},
                               headers={"If-Match": '"3"'})
        self.assertEqual(status, 200)
        self.assertEqual(obj["result"]["revision"], 4)
        self.assertEqual(self.state["config"]["idle_timeout_sec"], 60)
        status, obj = api_json(self.port, "GET", "/admin/v2/config")
        self.assertEqual(obj["config"]["revision"], 4)

    def test_reconcile_hook(self):
        status, obj = api_json(self.port, "POST", "/admin/v2/reconcile", body={"scope": "all"})
        self.assertEqual(status, 200)
        self.assertTrue(obj["result"]["reconciled"])
        self.assertIn(("reconcile", {"scope": "all"}), self.calls)

    def test_audit_written_without_token(self):
        _, obj = api_json(self.port, "POST", "/admin/v2/commands", body={"command": "model.load", "target": "default"})
        with open(self.audit_path, "r", encoding="utf-8") as f:
            text = f.read()
        lines = [json.loads(line) for line in text.splitlines() if line.strip()]
        self.assertTrue(any(l.get("route") == "POST /commands" and l.get("outcome") == "http_202" for l in lines))
        self.assertNotIn(TOKEN, text)
        # 认证失败也记审计
        api_json(self.port, "POST", "/admin/v2/commands", body={"command": "model.load"}, token="wrong")
        with open(self.audit_path, "r", encoding="utf-8") as f:
            text2 = f.read()
        self.assertIn("error:UNAUTHORIZED", text2)


class TestAdminBackpressure(AdminApiTestBase):
    max_pending = 1

    def test_queue_full_maps_to_429(self):
        status, obj = api_json(self.port, "POST", "/admin/v2/commands",
                               body={"command": "model.load", "target": "default"})
        self.assertEqual(status, 202)
        status, obj = api_json(self.port, "POST", "/admin/v2/commands",
                               body={"command": "model.load", "target": "default"})
        self.assertEqual(status, 429)
        self.assertEqual(obj["error"]["code"], "QUEUE_FULL")


if __name__ == "__main__":
    unittest.main()
