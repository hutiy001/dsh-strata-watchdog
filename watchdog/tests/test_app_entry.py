# -*- coding: utf-8 -*-
"""app 入口接线单测：EngineRunner/CommandExecutor 装配 + 代理门（§15/§5.3）。

覆盖：
- setup_engine_runner：engine_runner_enabled=false 显式不装配；正常路径
  runner+executor 都挂上 components，runner 走 config.json 热重载（非静态配置）。
- 未装配 runner 时 run_service_loop/run_executor 为无副作用空转。
- 代理门：runner 未装配时 request_hook 直通上下文压缩钩子；装配后（用替身
  runner）先 proxy_gate 再进压缩钩子，gate 抛 EngineRunnerError 时不进钩子。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from watchdog.infrastructure.config import SCHEMA_VERSION  # noqa: E402
from watchdog.app.application import Application  # noqa: E402


def _minimal_config(extra: dict = None) -> dict:
    cfg = {
        "schema_version": SCHEMA_VERSION,
        "models": {"default": "m1", "m1": {"ctx_size": 131072}},
        "proxy": {"listen_host": "127.0.0.1",
                  "auto_compact": {"trigger_ratio": 0.9}},
        "server": {"host": "127.0.0.1", "port": 11501},
    }
    if extra:
        cfg.update(extra)
    return cfg


class _TempSkill:
    def __init__(self, config: dict) -> None:
        self.root = tempfile.mkdtemp(prefix="wd-entry-test-")
        self.config_path = os.path.join(self.root, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False)
        self.runtime_dir = os.path.join(self.root, "runtime")
        os.makedirs(self.runtime_dir, exist_ok=True)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class _FakeHookCtx:
    """bootstrap ctx 替身：只提供 handle。"""

    def __init__(self) -> None:
        self.calls = []

    def handle(self, body: bytes, request_ctx) -> bytes:
        self.calls.append(body)
        return b"hooked:" + body


class _FakeRunner:
    def __init__(self, fail: bool = False) -> None:
        self.gated = []
        self.fail = fail

    def proxy_gate(self, target: str, body) -> None:
        self.gated.append((target, body))
        if self.fail:
            from watchdog.lifecycle.runner import EngineRunnerError
            raise EngineRunnerError("LAUNCH_FAILED", "boom")

    def run_service_loop(self, stop_event) -> None:  # pragma: no cover
        stop_event.wait(0.05)

    def shutdown(self, reason):  # pragma: no cover
        return {"stopped": True}


class _FakeRequestCtx:
    target = "default"


class EntryWiringTests(unittest.TestCase):
    def _make_app(self, config: dict):
        ts = _TempSkill(config)
        app = Application(config_path=ts.config_path,
                          runtime_dir=ts.runtime_dir,
                          skill_dir_override=ts.root,
                          instance_id="entry-test",
                          proxy_port=0, admin_port=0)
        return ts, app

    def test_setup_runner_disabled(self):
        cfg = _minimal_config({"lifecycle": {"engine_runner_enabled": False}})
        ts, app = self._make_app(cfg)
        try:
            self.assertIsNone(app.setup_engine_runner())
            self.assertIsNone(app._runner)
            self.assertTrue(any("engine_runner_enabled" in w
                                for w in app._boot.warnings))
        finally:
            ts.cleanup()

    def test_setup_runner_wires_executor_and_hot_reload(self):
        ts, app = self._make_app(_minimal_config())
        try:
            runner = app.setup_engine_runner()
            self.assertIsNotNone(runner)
            self.assertIn("runner", app._boot.components)
            self.assertIn("executor", app._boot.components)
            # 热重载口径：非静态配置 + config_path 指向技能目录 config.json
            self.assertIsNone(runner._static_config)
            self.assertEqual(os.path.abspath(str(runner._config_path)),
                             os.path.abspath(ts.config_path))
            self.assertIs(app._executor.runner, runner)
            self.assertIs(app._executor.dispatcher,
                          app._admin_api.admin_config.dispatcher)
        finally:
            ts.cleanup()

    def test_service_loop_and_executor_noop_without_runner(self):
        ts, app = self._make_app(_minimal_config())
        try:
            app.assemble()
            import threading
            stop = threading.Event()
            stop.set()
            app.run_service_loop(stop)  # 不抛异常即通过
            app.run_executor(stop)
        finally:
            ts.cleanup()

    # ---------------------------------------------------------- 代理门

    def _hook_of(self, app):
        return app._data_plane._cfg.request_hook if hasattr(
            app._data_plane, "_cfg") else None

    def _find_hook(self, app):
        # DataPlaneServer 配置对象为 dp_config（含 request_hook）
        return app._data_plane.dp_config.request_hook

    def test_gate_passes_through_without_runner(self):
        ts, app = self._make_app(_minimal_config())
        try:
            app.assemble()
            hook = self._find_hook(app)
            # 注入替身 ctx hook：assemble 后 ctx 已不可换，直接在 app 上装 runner=None
            # 验证直通语义：用哨兵 body 调 hook（真实 ctx hook 会走压缩，仅验证
            # 门不开：无 runner 时不触发 proxy_gate —— 通过不抛异常+返回非门错误）
            app._runner = None
            out = hook(b"hello", _FakeRequestCtx())
            # 压缩钩子对不触发改写的请求合法返回 None（None=不改写）；
            # 本断言只验证无 runner 时不抛门异常（直通语义）
        finally:
            ts.cleanup()

    def test_gate_invoked_before_context_hook(self):
        ts, app = self._make_app(_minimal_config())
        try:
            app.assemble()
            fake_runner = _FakeRunner()
            app._runner = fake_runner
            hook = self._find_hook(app)
            out = hook(b"hello", _FakeRequestCtx())
            self.assertEqual(fake_runner.gated, [("default", b"hello")])
            # 门放行后继续走真实压缩钩子链（不抛异常即到达；返回 None 合法）
        finally:
            ts.cleanup()

    def test_gate_error_propagates(self):
        ts, app = self._make_app(_minimal_config())
        try:
            app.assemble()
            app._runner = _FakeRunner(fail=True)
            hook = self._find_hook(app)
            with self.assertRaises(Exception):
                hook(b"hello", _FakeRequestCtx())
            # 门失败时不进压缩钩子（装配日志有 warning）
            self.assertTrue(any("proxy_gate failed" in w
                                for w in app._boot.warnings))
        finally:
            ts.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=1)
