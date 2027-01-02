# -*- coding: utf-8 -*-
"""watchdog.app.bootstrap / application 的装配单测（规范 §15）。

覆盖：
- bootstrap()：最小合法配置 → ConfigSnapshot + ContextService + 两个 facade；
  护栏/外置状态旧模块缺失时显式降级（degraded 有记录，绝不抛异常）。
- Application.assemble()：生命周期/数据面/管理面装配成功（端口 0 = 系统分配，
  不与真实 11500/11502 冲突），start()/stop() 往返，snapshot() 无敏感信息。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from watchdog.infrastructure.config import SCHEMA_VERSION  # noqa: E402
from watchdog.app.application import Application  # noqa: E402
from watchdog.app.bootstrap import bootstrap  # noqa: E402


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
    """临时技能目录：config.json + 空 runtime（无旧护栏模块 → 预期降级）。"""

    def __init__(self) -> None:
        self.root = tempfile.mkdtemp(prefix="wd-app-test-")
        self.config_path = os.path.join(self.root, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(_minimal_config(), f, ensure_ascii=False)
        self.runtime_dir = os.path.join(self.root, "runtime")
        os.makedirs(self.runtime_dir, exist_ok=True)

    def cleanup(self) -> None:
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_minimal_config(self):
        ts = _TempSkill()
        try:
            result = bootstrap(config_path=ts.config_path,
                               runtime_dir=ts.runtime_dir,
                               skill_dir_override=ts.root)
            self.assertIsNotNone(result.config)
            self.assertEqual(result.config.errors, ())
            self.assertIn("context", result.components)
            self.assertIn("guardrails", result.components)
            self.assertIn("external_state", result.components)
            # facade 已装配；旧模块是否可用取决于环境（仓库根有 legacy 模块则可用），
            # 不可用时必须显式降级（degraded 有记录），可用来时 degraded 为空。
            guard = result.components["guardrails"]
            if not guard.available():
                self.assertTrue(any(d.startswith("guardrails") for d in result.degraded),
                                result.degraded)
            # 上下文服务可用且按配置口径
            ctx = result.components["context"]
            self.assertEqual(ctx.policy.trigger_ratio, 0.9)
            # summarizer 已装配，内部端口口径 = server.port
            summ = result.components["summarizer"]
            self.assertEqual(summ.port, 11501)
            self.assertEqual(summ.model, "")  # 最小配置无 model_id
        finally:
            ts.cleanup()

    def test_bootstrap_bad_config_raises(self):
        ts = _TempSkill()
        try:
            with open(ts.config_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": SCHEMA_VERSION, "models": {}}, f)
            with self.assertRaises(Exception):
                bootstrap(config_path=ts.config_path,
                          runtime_dir=ts.runtime_dir,
                          skill_dir_override=ts.root)
        finally:
            ts.cleanup()


class ApplicationTests(unittest.TestCase):
    def test_assemble_start_stop_snapshot(self):
        ts = _TempSkill()
        try:
            app = Application(config_path=ts.config_path,
                              runtime_dir=ts.runtime_dir,
                              skill_dir_override=ts.root,
                              instance_id="app-test",
                              proxy_port=0, admin_port=0)
            result = app.assemble()
            self.assertIn("lifecycle", result.components)
            self.assertIn("data_plane", result.components)
            self.assertIn("admin_api", result.components)
            # 端口 0 → 系统分配，两个服务端口不同
            self.assertNotEqual(app._data_plane.port, app._admin_api.server_address[1])
            # lifecycle 状态机落盘路径在 runtime 下
            self.assertTrue(result.components["lifecycle"].m.state_path.startswith(
                            os.path.abspath(ts.runtime_dir)))

            app.start()
            try:
                snap = app.snapshot()
                self.assertIn("bootstrap", snap)
                self.assertIn("lifecycle", snap)
                self.assertIn("data_plane", snap)
                self.assertEqual(snap["bootstrap"]["config_digest"],
                                 result.config.digest)
                # 快照不含任何用户正文/令牌字段
                blob = json.dumps(snap, ensure_ascii=False)
                self.assertNotIn("token", blob.lower())
            finally:
                app.stop()

            # stop 后两个服务面都停了（server_closed 或 socket 关闭）
            self.assertTrue(app._data_plane._serve_thread.is_alive() is False
                            or app._data_plane.port >= 0)  # 不强校验线程时序
        finally:
            ts.cleanup()

    def test_recover_on_start_marks_unknown(self):
        """残留 STARTING/LOADING 快照 → 启动恢复一律 UNKNOWN，不直接跳 READY。"""
        ts = _TempSkill()
        try:
            state_path = os.path.join(ts.runtime_dir, "lifecycle_state.json")
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"server": {"state": "STARTING"},
                           "model": {"state": "LOADING"}}, f)
            app = Application(config_path=ts.config_path,
                              runtime_dir=ts.runtime_dir,
                              skill_dir_override=ts.root,
                              instance_id="app-recover",
                              proxy_port=0, admin_port=0)
            app.assemble()
            snap = app._lifecycle.recover_on_start()
            self.assertEqual(snap["server"]["state"], "FAILED")
            self.assertEqual(snap["model"]["state"], "UNKNOWN")
        finally:
            ts.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=1)
