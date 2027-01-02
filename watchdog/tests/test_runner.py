# -*- coding: utf-8 -*-
"""EngineRunner 单测：V1 对齐语义（模型表/命令行/加载决策/代理门/服务环）。

不真实起引擎进程：monkeypatch 实例原语（server_up/ready_ok/launch/…），
验证 §5.3 与 V1 watchdog_service.py 的行为口径。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from watchdog.lifecycle.runner import EngineRunner, EngineRunnerError, _load_json  # noqa: E402


class LoadJsonBomTests(unittest.TestCase):
    """§17.3.2 实机教训：PS 5.1 `Set-Content -Encoding utf8` 写 request.json 带 BOM，
    纯 utf-8 解析失败 → action 静默回落 "stopped"，AI 端 action=start 被无视。
    _load_json 必须用 utf-8-sig（对无 BOM 文件行为不变）。"""

    def test_load_json_tolerates_utf8_bom(self):
        root = tempfile.mkdtemp(prefix="wd-json-bom-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        p = os.path.join(root, "request.json")
        with open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps({"action": "start", "last_use": 7}).encode("utf-8"))
        self.assertEqual(_load_json(Path(p), {}), {"action": "start", "last_use": 7})
        with open(p, "w", encoding="utf-8") as f:  # 无 BOM 不受影响
            json.dump({"action": "stopped"}, f)
        self.assertEqual(_load_json(Path(p), {}), {"action": "stopped"})

    def test_load_json_missing_and_garbage_return_default(self):
        self.assertEqual(_load_json(os.path.join(tempfile.gettempdir(), "no-such-file.json"), []), [])
        root = tempfile.mkdtemp(prefix="wd-json-bom-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        p = os.path.join(root, "garbage.json")
        with open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf not-json {")
        self.assertEqual(_load_json(p, {}), {})


def _config() -> dict:
    return {
        "models": {
            "default": "qwen",
            "default_note": "说明文字",
            "broken": {"ctx_size": 1},  # 无 model_id → 不入表
            "qwen": {
                "model_id": "Qwen3.6-FF36",
                "alias": "qwen36,ff36",
                "ctx_size": 131072,
                "port": 12345,       # 白名单之外 → 不覆盖
                "python": "C:/evil/python.exe",
            },
            "b": {"model_id": "Model-B"},
        },
        "server": {"host": "127.0.0.1", "port": 11501, "python": "py.exe",
                   "entry": "watchdog/scripts/strata_lifecycle.py", "config": "cfg.json"},
        "proxy": {"listen_port": 11500},
        "lifecycle": {"idle_timeout_sec": 300, "auto_unload_on_idle": True},
    }


class _RunnerHarness(unittest.TestCase):
    def _mk(self, config=None):
        self.root = tempfile.mkdtemp(prefix="wd-runner-test-")
        self.cfg_path = os.path.join(self.root, "config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(config or _config(), f, ensure_ascii=False)
        os.makedirs(os.path.join(self.root, "runtime"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
        self.clock = {"t": 1000.0}
        r = EngineRunner(self.cfg_path, skill_dir=self.root,
                         note=lambda m: None,
                         clock=lambda: self.clock["t"],
                         sleep=lambda s: None)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        return r

    def _resident(self, r, key="qwen", pid=4242):
        r._srv = {"pid": pid, "model_key": key, "started_at": self.clock["t"],
                  "log_path": "", "identity": None}


class ModelTableTests(_RunnerHarness):
    def test_model_table_skips_meta_and_invalid(self):
        r = self._mk()
        self.assertEqual(sorted(r.model_table()), ["b", "qwen"])

    def test_pick_model_alias_and_prefix(self):
        r = self._mk()
        self.assertEqual(r.pick_model(b'{"model": "qwen36"}'), "qwen")
        self.assertEqual(r.pick_model(b'{"model": "strata-ff36"}'), "qwen")
        self.assertEqual(r.pick_model(b'{"model": "unknown-x"}'), "qwen")  # 回退 default
        self.assertEqual(r.pick_model(None, "Model-B"), "b")

    def test_pick_model_no_table_raises(self):
        r = self._mk({"models": {}, "server": {"port": 11501}})
        with self.assertRaises(EngineRunnerError):
            r.pick_model(b'{"model": "x"}')

    def test_effective_server_whitelist_only(self):
        r = self._mk()
        srv = r.effective_server("qwen")
        self.assertEqual(srv["ctx_size"], 131072)          # 白名单内 → 覆盖
        self.assertEqual(srv["port"], 11501)               # 白名单外 → 保持基线
        self.assertEqual(srv["python"], "py.exe")          # 同上


class LeaseGuardTests(_RunnerHarness):
    """§E：推理租约保护——idle-timeout 卸载必须被 blocking 租约拦下，
    管理面手动 stop 不受限；§17.4.3 实机验收发现 shutdown() 无租约检查后补齐。"""

    def _mk_with_leases(self, blocking):
        r = self._mk()
        r._lease_probe = lambda: {"blocking_count": blocking}
        return r

    def test_blocking_leases_counts(self):
        r = self._mk_with_leases(2)
        self.assertEqual(r.blocking_leases(), 2)
        r2 = self._mk()  # 未注入 lease_probe → 0
        self.assertEqual(r2.blocking_leases(), 0)

    def test_idle_timeout_blocked_by_lease(self):
        r = self._mk_with_leases(1)
        self._resident(r)
        out = r.shutdown("idle-timeout")
        self.assertTrue(out.get("blocked_by_lease"))
        self.assertIsNone(out.get("kill"))
        self.assertEqual(r._srv.get("pid"), 4242)  # 进程未被杀

    def test_manual_stop_ignores_lease(self):
        r = self._mk_with_leases(3)
        self._resident(r)
        called = []
        r.kill_tree = lambda pid: called.append(pid) or "taskkill-ok"
        r.wait_engines_gone = lambda w: True
        r.port_busy = lambda p: False
        out = r.shutdown("request-stopped")  # 管理面手动停：租约不拦
        self.assertFalse(out.get("blocked_by_lease", False))
        self.assertEqual(called, [4242])


class LoadDecisionTests(_RunnerHarness):
    def test_load_idempotent_when_resident(self):
        r = self._mk()
        self._resident(r, "qwen")
        r.server_up = lambda: True
        called = []
        r.ready_ok = lambda *a, **k: True
        r.launch = lambda *a, **k: called.append("launch")
        out = r.load("qwen")
        self.assertTrue(out["already"])
        self.assertEqual(called, [])

    def test_load_switches_model_via_shutdown(self):
        r = self._mk()
        self._resident(r, "qwen")
        r.server_up = lambda: True
        r.ready_ok = lambda *a, **k: True
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        r.launch = lambda key=None: (r._srv.__setitem__(
            "model_key", key) or {"pid": 1})
        r.load("b")
        self.assertEqual(reasons, ["model-switch"])
        self.assertEqual(r._srv.get("model_key"), "b")

    def test_load_port_occupied_raises(self):
        r = self._mk()
        r.server_up = lambda: False
        r.port_busy = lambda p, timeout=0.8: True
        r.reap_orphans = lambda force=False: 0
        with self.assertRaises(EngineRunnerError) as ctx:
            r.load("qwen")
        self.assertEqual(ctx.exception.code, "PORT_OCCUPIED")


class ProxyGateTests(_RunnerHarness):
    def test_non_inference_target_passes(self):
        r = self._mk()
        r.load = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not load"))
        r.proxy_gate("/v1/models", None)
        r.proxy_gate("/health", None)

    def test_resident_gate_only_refreshes_last_use(self):
        r = self._mk()
        self._resident(r, "qwen")
        r.server_up = lambda: True
        r.ready_ok = lambda *a, **k: True
        r.load = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not load"))
        r.proxy_gate("/v1/chat/completions", b'{"model": "qwen"}')
        req = json.load(open(os.path.join(self.root, "runtime", "request.json"),
                             encoding="utf-8"))
        self.assertEqual(req["last_use"], self.clock["t"])

    def test_cold_gate_loads_picked_model(self):
        r = self._mk()
        r.server_up = lambda: False
        picked = []
        r.load = lambda key=None, **k: picked.append(key) or {}
        r.proxy_gate("/v1/chat/completions", b'{"model": "strata-Model-B"}')
        self.assertEqual(picked, ["b"])


class ServiceLoopTests(_RunnerHarness):
    def _loop_state(self, r, *, running, ready, req=None):
        r.server_up = lambda: running
        r.ready_ok = lambda *a, **k: ready
        r.cpu_seconds = lambda pid: None
        r.engine_pids = lambda name=None: []
        r._srv = {"pid": 99 if running else None,
                  "model_key": "qwen" if running else None,
                  "started_at": self.clock["t"], "log_path": "", "identity": None}
        if req is not None:
            with open(r.request_path, "w", encoding="utf-8") as f:
                json.dump(req, f)

    def test_request_stopped_shuts_down_and_writes_heartbeat(self):
        r = self._mk()
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        self._loop_state(r, running=True, ready=True, req={"action": "stopped"})
        r.run_service_loop(threading.Event(), once=True)
        self.assertEqual(reasons, ["request-stopped"])
        hb = json.load(open(r.heartbeat_path, encoding="utf-8"))
        self.assertEqual(hb["watchdog_version"], "v2")
        self.assertFalse(hb["running"])
        self.assertEqual(hb["internal_port"], 11501)
        self.assertEqual(hb["proxy_port"], 11500)

    def test_idle_timeout_unloads(self):
        r = self._mk()
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        self._loop_state(r, running=True, ready=False,
                         req={"action": "start", "last_use": 900.0})
        # shutdown 后视为已停（须在 _loop_state 之后覆盖，否则被其重设）
        r.server_up = lambda: not reasons
        # activity 每轮进循环按当前时钟初始化（V1 口径：空闲跨轮累积），
        # 用可推进时钟的 stop_event 连续跑多轮，直到空闲累计 > 300s
        class _ClockStop(threading.Event):
            def __init__(self, clock, rounds):
                super().__init__()
                self._clock = clock
                self._rounds = rounds

            def wait(self, timeout=None):
                self._rounds -= 1
                if self._rounds <= 0:
                    self.set()
                    return True
                self._clock["t"] += 100
                return False

        r.run_service_loop(_ClockStop(self.clock, 6))
        self.assertEqual(reasons, ["idle-timeout"])
        hb = json.load(open(r.heartbeat_path, encoding="utf-8"))
        self.assertFalse(hb["running"])

    def test_engine_crash_reloads_after_threshold(self):
        """§17.5.1 缺口修复：serve 存活但引擎死了 → 曾就绪 + ready_ok 连续
        engine_crash_reload_sec 不可达 → engine-crash-reload 安全停。"""
        r = self._mk({"lifecycle": {"engine_crash_reload_sec": 60}})
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        # 真实 shutdown 会把 request 写成 stopped，随后这里恢复 start；
        # load 必须打桩，防止重载轮真的拉起 py.exe（见 test_action_start_loads_default）
        r.load = lambda key=None, **k: (_ for _ in ()).throw(
            EngineRunnerError("X", "stop here"))
        self._loop_state(r, running=True, ready=False,
                         req={"action": "start", "last_use": 0})
        r.server_up = lambda: not reasons  # shutdown 后视为已停
        # 第 1 轮就绪（t=1000），之后引擎崩溃 ready=False。
        # 注意：心跳每轮会额外调用一次 ready_ok，桩必须是无状态的
        # （按当前时钟判断），不能用有限序列（StopIteration 会被
        # 守夜循环的 except Exception 吞掉，看起来像"没触发"）。
        r.ready_ok = lambda *a, **k: self.clock["t"] < 1050

        class _ClockStop(threading.Event):
            def __init__(self, clock, rounds):
                super().__init__()
                self._clock = clock
                self._rounds = rounds

            def wait(self, timeout=None):
                self._rounds -= 1
                if self._rounds <= 0:
                    self.set()
                    return True
                self._clock["t"] += 100
                return False

        r.run_service_loop(_ClockStop(self.clock, 5))
        self.assertEqual(reasons, ["engine-crash-reload"])
        hb = json.load(open(r.heartbeat_path, encoding="utf-8"))
        self.assertFalse(hb["running"])

    def test_never_ready_does_not_crash_reload(self):
        """首次加载期 ready_ok 一直 False（没就绪过）→ 不触发崩溃重载。"""
        r = self._mk()
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        self._loop_state(r, running=True, ready=False,
                         req={"action": "start", "last_use": 0})
        r.server_up = lambda: True

        class _ClockStop(threading.Event):
            def __init__(self, clock, rounds):
                super().__init__()
                self._clock = clock
                self._rounds = rounds

            def wait(self, timeout=None):
                self._rounds -= 1
                if self._rounds <= 0:
                    self.set()
                    return True
                self._clock["t"] += 30
                return False

        r.run_service_loop(_ClockStop(self.clock, 4))  # t 只到 1090 < 300 空闲期
        self.assertEqual(reasons, [])

    def test_engine_crash_reload_disabled(self):
        """engine_crash_reload_sec <= 0 → 关闭崩溃重载（维持原 idle 兜底）。"""
        r = self._mk({"lifecycle": {"engine_crash_reload_sec": 0}})
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        self._loop_state(r, running=True, ready=False,
                         req={"action": "start", "last_use": 0})
        r.server_up = lambda: not reasons

        class _ClockStop(threading.Event):
            def __init__(self, clock, rounds):
                super().__init__()
                self._clock = clock
                self._rounds = rounds

            def wait(self, timeout=None):
                self._rounds -= 1
                if self._rounds <= 0:
                    self.set()
                    return True
                self._clock["t"] += 30
                return False

        r.run_service_loop(_ClockStop(self.clock, 4))
        self.assertEqual(reasons, [])

    def test_recent_activity_keeps_running(self):
        r = self._mk()
        reasons = []
        r.shutdown = lambda reason: reasons.append(reason) or {}
        self._loop_state(r, running=True, ready=True,
                         req={"action": "start", "last_use": 1000.0 - 5})
        self.clock["t"] = 1000.0 + 301
        r.run_service_loop(threading.Event(), once=True)
        self.assertEqual(reasons, [])  # last_use 很新 → 不卸载

    def test_action_start_loads_default(self):
        r = self._mk()
        loaded = []
        r.server_up = lambda: False
        r.load = lambda key=None, **k: loaded.append(key) or (_ for _ in ()).throw(
            EngineRunnerError("X", "stop here"))
        with open(r.request_path, "w", encoding="utf-8") as f:
            json.dump({"action": "start"}, f)  # 无 req 文件时 action 默认 stopped
        r.run_service_loop(threading.Event(), once=True)
        self.assertEqual(loaded, ["qwen"])  # default key
        # 加载失败不退出循环（异常被吞，heartbeat 仍落盘）
        self.assertTrue(os.path.exists(r.heartbeat_path))


class HotReloadTests(_RunnerHarness):
    def test_cfg_mtime_reload(self):
        r = self._mk()
        self.assertEqual(r.internal_port(), 11501)
        time.sleep(0.02)
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            cfg = _config()
            cfg["server"]["port"] = 11511
            json.dump(cfg, f)
        self.assertEqual(r.internal_port(), 11511)  # mtime 变 → 热重载

    def test_skill_dir_derived_from_config_path(self):
        # 实机验收抓出的 bug：skill_dir=None 且给了显式 config 路径时，
        # 不得落进 resolve_legacy_dir() 兜底（会把 runtime 写到 _local_guardrails）
        root = tempfile.mkdtemp()
        from pathlib import Path as _P
        cfg = {"models": {"default": "qwen", "qwen": {"model_id": "m"}},
               "server": {"port": 11501}, "proxy": {"listen_port": 11500}}
        cfg_path = os.path.join(root, "config.json")
        json.dump(cfg, open(cfg_path, "w", encoding="utf-8"))
        r = EngineRunner(cfg_path, note=lambda m: None,
                         clock=lambda: 1000.0, sleep=lambda s: None)
        self.assertEqual(r._skill_dir, _P(root).resolve())
        self.assertEqual(r.heartbeat_path, _P(root) / "runtime" / "heartbeat.json")


if __name__ == "__main__":
    unittest.main(verbosity=1)
