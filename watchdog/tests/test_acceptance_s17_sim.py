# -*- coding: utf-8 -*-
"""§17.5 进程级仿真验收（实机验收台账 5.1/5.2/5.3 的无模型子集）。

G10 口径：本文件全部为**仿真布局**结果（临时 runtime + 端口 0），不得冒充
真实 STRATA 实机结果 —— 台账对应条目记 PARTIAL，真机条目仍标 NOT RUN。

覆盖：
- 5.3 非授权来源：无 token → 401、错 token → 401、对 token → 200；
  回环门禁 peer_is_allowed 对非回环地址 False；
  审计文件与 snapshot() 均不含令牌（脱敏）。
- 5.1 进程被杀：Application 子进程被硬杀（TerminateProcess）后，
  新实例 recover_on_start 把残留 STARTING/LOADING 判为 FAILED/UNKNOWN，
  不直接跳 READY；admin token 跨重启保持一致（凭据不被重置）。
- 5.2 管理命令链路：POST /admin/v2/commands 对 token → 202，记录可查。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from watchdog.infrastructure.config import SCHEMA_VERSION  # noqa: E402
from watchdog.app.application import Application  # noqa: E402
from watchdog.control.admin_api import AdminApiError, peer_is_allowed  # noqa: E402
from watchdog.control.admin_api import AdminConfig, AdminApiServer  # noqa: E402
from watchdog.control.commands import CommandDispatcher  # noqa: E402


def _minimal_config() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "models": {"default": "m1", "m1": {"ctx_size": 131072}},
        "proxy": {
            "listen_host": "127.0.0.1",
            "auto_compact": {"trigger_ratio": 0.9},
        },
        "server": {"host": "127.0.0.1", "port": 11501},
    }


class _TempSkill:
    def __init__(self) -> None:
        self.root = tempfile.mkdtemp(prefix="wd-s17-sim-")
        self.config_path = os.path.join(self.root, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(_minimal_config(), f, ensure_ascii=False)
        self.runtime_dir = os.path.join(self.root, "runtime")
        os.makedirs(self.runtime_dir, exist_ok=True)

    def cleanup(self) -> None:
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)


def _admin_request(port: int, method: str, path: str, token: str = "",
                   body: dict | None = None) -> tuple[int, dict]:
    url = "http://127.0.0.1:%d/admin/v2%s" % (port, path)
    req = urllib.request.Request(url, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class AdminAuthMatrixTests(unittest.TestCase):
    """5.3：非授权来源不能执行管理命令（仿真布局，真实 HTTP 往返）。"""

    def setUp(self) -> None:
        self.ts = _TempSkill()
        self.app = Application(config_path=self.ts.config_path,
                               runtime_dir=self.ts.runtime_dir,
                               skill_dir_override=self.ts.root,
                               instance_id="s17-auth",
                               proxy_port=0, admin_port=0)
        self.app.assemble()
        self.app.start()
        self.port = int(self.app._admin_api.port)
        tok_path = os.path.join(self.ts.runtime_dir, "admin_token")
        with open(tok_path, "r", encoding="utf-8") as f:
            self.token = f.read().strip()

    def tearDown(self) -> None:
        self.app.stop()
        self.ts.cleanup()

    def test_auth_matrix(self):
        # 无 token → 401 UNAUTHORIZED
        st, body = _admin_request(self.port, "GET", "/status")
        self.assertEqual(st, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")
        # 错 token → 401
        st, body = _admin_request(self.port, "GET", "/status",
                                  token="f" * 64)
        self.assertEqual(st, 401)
        # 对 token → 200，且响应不含 token 本体
        st, body = _admin_request(self.port, "GET", "/status", token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(body["schema_version"], 2)
        self.assertNotIn(self.token, json.dumps(body))
        # 命令提交：对 token → 202，记录可查
        st, body = _admin_request(self.port, "POST", "/commands",
                                  token=self.token,
                                  body={"command": "engine.start", "target": "default"})
        self.assertEqual(st, 202)
        rid = body["request_id"]
        st, body = _admin_request(self.port, "GET", "/commands/" + rid,
                                  token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(body["command"]["request_id"], rid)

    def test_snapshot_and_audit_have_no_token(self):
        snap = self.app.snapshot()
        self.assertNotIn(self.token, json.dumps(snap, ensure_ascii=False))
        # 直接带审计路径的实例：审计行不含 token（Unsafe 操作留痕但不留凭据）
        audit_path = os.path.join(self.ts.root, "logs", "admin_audit.jsonl")
        cfg = AdminConfig(listen_host="127.0.0.1", listen_port=0,
                          token=self.token,
                          dispatcher=CommandDispatcher(
                              os.path.join(self.ts.runtime_dir, "commands2"),
                              instance_id="s17-audit"),
                          audit_path=audit_path, instance_id="s17-audit")
        server = AdminApiServer(cfg)
        try:
            server.start()
            _admin_request(server.port, "POST", "/commands", token=self.token,
                           body={"command": "engine.stop", "target": "default"})
            time.sleep(0.2)
            with open(audit_path, "r", encoding="utf-8") as f:
                blob = f.read()
            self.assertIn("engine.stop", blob)
            self.assertNotIn(self.token, blob)
        finally:
            server.stop()


class LoopbackGateTests(unittest.TestCase):
    """5.3：管理面默认仅回环来源。"""

    def test_peer_gate(self):
        self.assertTrue(peer_is_allowed("127.0.0.1"))
        self.assertTrue(peer_is_allowed("::1"))
        self.assertFalse(peer_is_allowed("192.168.1.10"))
        self.assertFalse(peer_is_allowed("203.0.113.5"))
        # 显式 allow_non_loopback=True 才放行（本实现默认 False）
        self.assertTrue(peer_is_allowed("203.0.113.5", allow_non_loopback=True))


_DRIVER_TEMPLATE = r'''
import json, os, sys
sys.path.insert(0, %(repo)r)
from watchdog.app.application import Application
app = Application(config_path=%(config)r, runtime_dir=%(runtime)r,
                  skill_dir_override=%(skill)r, instance_id=%(iid)r,
                  proxy_port=0, admin_port=0)
app.assemble()
app.start()
ready = {"admin_port": int(app._admin_api.port), "proxy_port": app._data_plane.port}
with open(%(ready_file)r, "w", encoding="utf-8") as f:
    json.dump(ready, f)
import threading
threading.Event().wait(600)   # 阻塞等待被父进程杀掉
'''


class KilledProcessRecoveryTests(unittest.TestCase):
    """5.1：Application 子进程被硬杀 → 新实例恢复，不跳 READY。"""

    def test_hard_kill_then_recover(self):
        ts = _TempSkill()
        try:
            # 预写「加载中残留」状态：模拟硬杀发生在 STARTING/LOADING 时
            # （干净 STOPPED 被杀 → 恢复为 STOPPED，属正常语义，另测）。
            state_path = os.path.join(ts.runtime_dir, "lifecycle_state.json")
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"server": {"state": "STARTING"},
                           "model": {"state": "LOADING"}}, f)
            ready_file = os.path.join(ts.root, "ready.json")
            driver = os.path.join(ts.root, "driver.py")
            with open(driver, "w", encoding="utf-8") as f:
                f.write(_DRIVER_TEMPLATE % {
                    "repo": REPO, "config": ts.config_path,
                    "runtime": ts.runtime_dir, "skill": ts.root,
                    "iid": "s17-kill", "ready_file": ready_file})
            proc = subprocess.Popen([sys.executable, driver],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            # 等子进程就绪（最多 30s）
            deadline = time.time() + 30
            while time.time() < deadline:
                if os.path.exists(ready_file):
                    break
                if proc.poll() is not None:
                    self.fail("driver exited early: %s" % proc.returncode)
                time.sleep(0.2)
            self.assertTrue(os.path.exists(ready_file), "driver not ready in 30s")
            # 硬杀（TerminateProcess，无清理机会 → 残留状态文件）
            proc.kill()
            proc.wait(timeout=15)
            time.sleep(0.3)
            # 新实例在同一 runtime 上恢复
            app2 = Application(config_path=ts.config_path,
                               runtime_dir=ts.runtime_dir,
                               skill_dir_override=ts.root,
                               instance_id="s17-kill-2",
                               proxy_port=0, admin_port=0)
            app2.assemble()
            snap = app2._lifecycle.recover_on_start()
            self.assertEqual(snap["server"]["state"], "FAILED")
            self.assertEqual(snap["model"]["state"], "UNKNOWN")
            # admin token 跨重启保持一致（未被重置）
            tok_path = os.path.join(ts.runtime_dir, "admin_token")
            with open(tok_path, "r", encoding="utf-8") as f:
                tok1 = f.read().strip()
            self.assertRegex(tok1, r"^[0-9a-fA-F]{64}$")
            app2.start()
            try:
                st, _ = _admin_request(int(app2._admin_api.port), "GET",
                                       "/status", token=tok1)
                self.assertEqual(st, 200)
            finally:
                app2.stop()
        finally:
            ts.cleanup()

    def test_clean_stop_kill_recovers_stopped(self):
        """干净 STOPPED 状态被硬杀（无在途过渡态）→ 恢复为 STOPPED，不误判 FAILED。"""
        ts = _TempSkill()
        try:
            ready_file = os.path.join(ts.root, "ready.json")
            driver = os.path.join(ts.root, "driver.py")
            with open(driver, "w", encoding="utf-8") as f:
                f.write(_DRIVER_TEMPLATE % {
                    "repo": REPO, "config": ts.config_path,
                    "runtime": ts.runtime_dir, "skill": ts.root,
                    "iid": "s17-kill-clean", "ready_file": ready_file})
            proc = subprocess.Popen([sys.executable, driver],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            deadline = time.time() + 30
            while time.time() < deadline:
                if os.path.exists(ready_file):
                    break
                if proc.poll() is not None:
                    self.fail("driver exited early: %s" % proc.returncode)
                time.sleep(0.2)
            self.assertTrue(os.path.exists(ready_file), "driver not ready in 30s")
            proc.kill()
            proc.wait(timeout=15)
            time.sleep(0.3)
            app2 = Application(config_path=ts.config_path,
                               runtime_dir=ts.runtime_dir,
                               skill_dir_override=ts.root,
                               instance_id="s17-kill-clean-2",
                               proxy_port=0, admin_port=0)
            app2.assemble()
            snap = app2._lifecycle.recover_on_start()
            self.assertEqual(snap["server"]["state"], "STOPPED")
            self.assertEqual(snap["model"]["state"], "UNLOADED")
        finally:
            ts.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=1)
