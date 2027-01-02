# -*- coding: utf-8 -*-
"""GPU 机器级租约接线单测（ADR-003 / §17.3.6–3.7 前置）。

不真实起引擎进程：monkeypatch subprocess.Popen / ProcessManager / kill_tree，
验证 EngineRunner 与 GpuResourceCoordinator 的接线语义：
  - acquire 被拒 → 新拉起进程立即回收 + GPU_LEASE_DENIED
  - acquire 放行 → fencing token 入 runner 状态（heartbeat 可见）
  - 服务环 renew：TTL/3 节流；STALE_TOKEN/LEASE_NOT_ACTIVE 弃 token 不杀引擎；IO 异常保留 token
  - shutdown 释放租约
  - vram_peak_mib 覆盖链（model → server 基线）
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import watchdog.lifecycle.runner as runner_mod  # noqa: E402
from watchdog.lifecycle.runner import EngineRunner, EngineRunnerError  # noqa: E402
from watchdog.resources.gpu_coordinator import GpuCoordinatorError  # noqa: E402


def _config() -> dict:
    return {
        "models": {
            "default": "qwen",
            "qwen": {
                "model_id": "Qwen3.6-FF36",
                "ctx_size": 131072,
                "vram_peak_mib": 9300,
            },
        },
        "server": {"host": "127.0.0.1", "port": 11501, "python": "py.exe",
                   "entry": "watchdog/scripts/strata_lifecycle.py", "config": "cfg.json",
                   "vram_peak_mib": 9999},
        "proxy": {"listen_port": 11500},
        "lifecycle": {"idle_timeout_sec": 300, "auto_unload_on_idle": True},
    }


class FakeProc:
    pid = 31337
    _handle = 987

    def __init__(self):
        self.killed = False

    def kill(self):
        self.killed = True


class FakeGpu:
    """duck-typed GpuResourceCoordinator：记录调用、按队列回放结果。"""

    lease_ttl_sec = 60.0

    def __init__(self, acquire_results=None):
        self.acquire_results = list(acquire_results if acquire_results is not None else [_GRANTED])
        self.calls = []

    def acquire(self, model_key, process_identity_dict, required_peak_mib=None, **kw):
        self.calls.append(("acquire", model_key, dict(process_identity_dict or {}),
                           required_peak_mib))
        r = self.acquire_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def renew(self, fencing_token, **kw):
        self.calls.append(("renew", int(fencing_token)))

    def release(self, fencing_token, **kw):
        self.calls.append(("release", int(fencing_token)))


_GRANTED = {"granted": True,
            "lease": {"fencing_token": 6, "model_key": "qwen", "state": "ACTIVE"}}


class GpuWiringHarness(unittest.TestCase):
    def _mk(self, config=None):
        self.root = tempfile.mkdtemp(prefix="wd-gpu-wiring-")
        self.cfg_path = os.path.join(self.root, "config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(config or _config(), f, ensure_ascii=False)
        os.makedirs(os.path.join(self.root, "runtime"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
        self.clock = {"t": 1000.0}
        self.gpu = FakeGpu()
        r = EngineRunner(self.cfg_path, skill_dir=self.root,
                         gpu_coordinator=self.gpu,
                         note=lambda m: self.notes.append(str(m)) or None,
                         clock=lambda: self.clock["t"],
                         sleep=lambda s: None)
        self.notes = []
        r._pm.attach_or_create_job = lambda: type("J", (), {"assign": lambda s, h: None})()
        r._pm.register = lambda pid, cmdline: type(
            "I", (), {"to_dict": lambda s: {"pid": pid, "creation_time": 1}})()
        self.killed = []
        r.kill_tree = lambda pid: self.killed.append(pid) or "killed"
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        return r

    def _launch(self, r):
        proc = FakeProc()
        with mock.patch.object(runner_mod.subprocess, "Popen", lambda *a, **k: proc):
            out = r.launch("qwen")
        return proc, out


class LaunchAcquireTests(GpuWiringHarness):
    def test_granted_stores_token_and_passes_peak(self):
        r = self._mk()
        proc, out = self._launch(r)
        self.assertFalse(proc.killed)
        self.assertEqual(r._gpu_token, 6)
        self.assertEqual(out.get("pid"), 31337)
        self.assertEqual(self.gpu.calls[0][0], "acquire")
        self.assertEqual(self.gpu.calls[0][1], "qwen")
        # model 级 vram_peak_mib=9300 覆盖 server 基线 9999
        self.assertEqual(self.gpu.calls[0][3], 9300)
        ident = self.gpu.calls[0][2]
        self.assertEqual(ident.get("pid"), 31337)

    def test_denied_kills_fresh_process_and_raises(self):
        r = self._mk()
        self.gpu.acquire_results = [{"granted": False, "reason": "BUSY", "queue_position": 0}]
        with self.assertRaises(EngineRunnerError) as ctx:
            with mock.patch.object(runner_mod.subprocess, "Popen", lambda *a, **k: FakeProc()):
                r.launch("qwen")
        self.assertEqual(ctx.exception.code if hasattr(ctx.exception, "code") else
                         str(ctx.exception), "GPU_LEASE_DENIED")
        self.assertEqual(self.killed, [31337])
        self.assertIsNone(r._gpu_token)
        self.assertEqual(r._srv.get("pid"), None)

    def test_coordinator_exception_maps_to_unavailable(self):
        r = self._mk()
        self.gpu.acquire_results = [OSError("state dir gone")]
        with self.assertRaises(EngineRunnerError):
            with mock.patch.object(runner_mod.subprocess, "Popen", lambda *a, **k: FakeProc()):
                r.launch("qwen")
        self.assertEqual(self.killed, [31337])
        self.assertTrue(any("COORDINATOR_UNAVAILABLE" in n for n in self.notes))

    def test_peak_undeclared_passes_none(self):
        cfg = _config()
        cfg["server"].pop("vram_peak_mib")
        cfg["models"]["qwen"].pop("vram_peak_mib")
        r = self._mk(cfg)
        self.gpu.acquire_results = [{"granted": False, "reason": "PEAK_UNDECLARED"}]
        with self.assertRaises(EngineRunnerError):
            with mock.patch.object(runner_mod.subprocess, "Popen", lambda *a, **k: FakeProc()):
                r.launch("qwen")
        self.assertIsNone(self.gpu.calls[0][3])

    def test_no_coordinator_no_calls(self):
        r = self._mk()
        r._gpu = None          # 协调器禁用（构造时未注入 gpu_coordinator 的等价路径）
        proc = FakeProc()
        with mock.patch.object(runner_mod.subprocess, "Popen", lambda *a, **k: proc):
            r.launch("qwen")
        self.assertEqual(self.gpu.calls, [])
        self.assertIsNone(r._gpu_token)


class RenewTests(GpuWiringHarness):
    def _resident_with_token(self, r, token=6):
        r._srv = {"pid": 31337, "model_key": "qwen", "started_at": 1000.0,
                  "log_path": "", "identity": {"pid": 31337}}
        r._gpu_token = token

    def test_renew_throttled_by_ttl_third(self):
        r = self._mk()
        self._resident_with_token(r)
        r._gpu_renew()
        self.assertEqual(self.gpu.calls, [("renew", 6)])
        self.gpu.calls.clear()
        self.clock["t"] = 1010.0   # < ttl/3=20 → 节流
        r._gpu_renew()
        self.assertEqual(self.gpu.calls, [])
        self.clock["t"] = 1035.0
        r._gpu_renew()
        self.assertEqual(self.gpu.calls, [("renew", 6)])

    def test_stale_token_dropped_engine_kept(self):
        r = self._mk()
        self._resident_with_token(r)

        def boom(tok):
            self.gpu.calls.append(("renew", tok))
            raise GpuCoordinatorError("STALE_TOKEN", "不匹配")

        r._gpu.renew = boom
        r._gpu_renew()
        self.assertIsNone(r._gpu_token)
        self.assertEqual(r._srv.get("pid"), 31337)   # 已运行推理不中止

    def test_io_error_keeps_token_for_retry(self):
        r = self._mk()
        self._resident_with_token(r)

        def boom(tok):
            self.gpu.calls.append(("renew", tok))
            raise OSError("disk error")

        r._gpu.renew = boom
        r._gpu_renew()
        self.assertEqual(r._gpu_token, 6)

    def test_no_token_noop(self):
        r = self._mk()
        r._gpu_renew()
        self.assertEqual(self.gpu.calls, [])


class ShutdownReleaseTests(GpuWiringHarness):
    def _patch_shutdown_paths(self, r):
        r._lease_probe = None
        r._pm.stop = lambda ident, grace_sec=10.0: {"stopped": True, "reason": "unit"}
        r.engine_pids = lambda: []
        r.wait_engines_gone = lambda wait: True
        r.port_busy = lambda port: False
        r.internal_port = lambda: 11501

    def test_shutdown_releases_token(self):
        r = self._mk()
        r._srv = {"pid": 31337, "model_key": "qwen", "started_at": 1000.0,
                  "log_path": "", "identity": {"pid": 31337}}
        r._gpu_token = 6
        self._patch_shutdown_paths(r)
        out = r.shutdown("manual")
        self.assertEqual(self.gpu.calls[-1], ("release", 6))
        self.assertIsNone(r._gpu_token)
        self.assertEqual(out.get("engines_gone"), True)

    def test_shutdown_without_token_skips_release(self):
        r = self._mk()
        r._srv = {"pid": None, "model_key": None, "started_at": 0.0,
                  "log_path": "", "identity": None}
        self._patch_shutdown_paths(r)
        r.shutdown("manual")
        self.assertEqual(self.gpu.calls, [])


if __name__ == "__main__":
    unittest.main()
