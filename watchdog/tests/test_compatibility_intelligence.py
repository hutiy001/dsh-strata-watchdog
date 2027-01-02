# -*- coding: utf-8 -*-
"""阶段 G 出口测试：V1 兼容层（compatibility/）+ 智能层（intelligence/）。

运行：python -m unittest discover -s watchdog/tests -p "test_compatibility_intelligence.py" -v

被测对象：

- ``watchdog.compatibility.v1_state``     V2 聚合 → V1 17 键心跳；V1 request ↔ 命令投影
- ``watchdog.compatibility.legacy_paths`` 旧护栏目录解析 / 状态 / 降级报告
- ``watchdog.compatibility.v1_config``    V1 配置读 / V2 迁移 / 危险默认值检测
- ``watchdog.intelligence.guardrails``    护栏服务（转发 V1，异常吞掉原样放行）
- ``watchdog.intelligence.external_state`` 外置状态服务（转发 V1）
- ``watchdog.intelligence.reasoning``     关思考幂等 + 粘性轮次
- ``watchdog.intelligence.goals``         目标锚定幂等 + 目标偏离信号

**测试不依赖线上部署**：旧模块从仓库内副本（``watchdog/_local_guardrails/``）加载；
「旧模块缺失」场景用**空目录**伪造（``legacy_dir`` 指向空 tmpdir）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.compatibility import legacy_paths            # noqa: E402
from watchdog.compatibility.v1_config import (             # noqa: E402
    is_dangerous_default_change,
    load_v1_config,
    migrate_to_v2,
)
from watchdog.compatibility.v1_state import (              # noqa: E402
    V1_HEARTBEAT_KEYS,
    project_command_to_v1_request,
    project_v1_request_to_command,
    to_v1_heartbeat,
    write_v1_heartbeat,
)
from watchdog.intelligence import goals                     # noqa: E402
from watchdog.intelligence.external_state import ExternalStateService  # noqa: E402
from watchdog.intelligence.guardrails import GuardrailsService        # noqa: E402
from watchdog.intelligence.reasoning import ReasoningAdapter          # noqa: E402

#: 仓库内旧护栏副本（测试的「旧实现」来源）。
REPO_LEGACY_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "_local_guardrails"))

#: V1 护栏配置（口径取自 ``watchdog/config.example.json``）。
GUARDRAILS_CFG = {
    "proxy": {
        "guardrails": {
            "enabled": True,
            "detect_repeat": True,
            "detect_reasoning_flood": True,
            "reinject_goal": True,
            "think_off_on_hit": True,
            "sticky_think_off_turns": 3,
            "inject_rules": True,
            "min_prior_assistant": 1,
        }
    }
}

#: V1 外置状态配置。
EXTERNAL_STATE_CFG = {
    "proxy": {
        "external_state": {
            "enabled": True,
            "inject_contract": True,
            "inject_progress": True,
            "inject_summary": True,
            "record_turns": True,
            "auto_maintain": True,
            "auto_contract_min_chars": 30,
            "auto_summary_items": 6,
            "split_head_state": True,
            "loop_break": {
                "enabled": True,
                "similarity": 0.85,
                "min_chars": 80,
                "adjacent": True,
                "reinject_contract": True,
                "think_off_on_break": True,
            },
        }
    }
}

TASK_TEXT = ("请帮我把本季度的销售数据整理成一份图表报告，"
             "并分析各区域的增长趋势，给出结论性的建议。")


# --------------------------------------------------------------------- v1_state

class V1HeartbeatTest(unittest.TestCase):
    """V1 17 键心跳：键集合必须**恰好**等于冻结面。"""

    def test_key_count_is_exactly_17(self):
        self.assertEqual(len(V1_HEARTBEAT_KEYS), 17)
        self.assertEqual(len(set(V1_HEARTBEAT_KEYS)), 17)

    def test_produced_keys_exactly_equal_frozen_set(self):
        agg = {
            "watchdog_pid": 4242,
            "watchdog_alive": True,
            "running": True,
            "healthy": True,
            "server_pid": 99,
            "model_id": "qwen-local",
            "model_key": "strata-daily",
            "uptime_sec": 120.5,
            "idle_sec": 3.0,
            "idle_timeout_sec": 300,
            "auto_unload_on_idle": True,
            "log_path": "C:/logs/watchdog.log",
            "internal_port": 11501,
            "proxy_port": 11500,
            "base_url": "http://127.0.0.1:11500/v1",
            # ---- V2 新增字段（绝不允许泄漏进 V1 心跳）----
            "lease": {"lease_id": "x"},
            "fencing_token": 7,
            "schema_version": 2,
            "coordination": {"group": "gpu"},
        }
        hb = to_v1_heartbeat(agg, clock=lambda: 1000.0)
        self.assertEqual(tuple(hb.keys()), V1_HEARTBEAT_KEYS)
        self.assertEqual(len(hb), 17)
        for leak in ("lease", "fencing_token", "schema_version", "coordination"):
            self.assertNotIn(leak, hb)

    def test_missing_keys_get_v1_defaults(self):
        hb = to_v1_heartbeat({}, clock=lambda: 1000.0)
        self.assertEqual(tuple(hb.keys()), V1_HEARTBEAT_KEYS)
        self.assertTrue(hb["watchdog_alive"])
        self.assertEqual(hb["internal_port"], 11501)
        self.assertEqual(hb["proxy_port"], 11500)
        self.assertEqual(hb["base_url"], "http://127.0.0.1:11500/v1")
        self.assertIsNotNone(hb["watchdog_pid"])

    def test_nested_aggregate_shape_is_understood(self):
        """V2 聚合的真实形状（生命周期快照 + 租约）也能映射。"""
        agg = {
            "lifecycle": {
                "server": {"state": "SERVER_READY", "pid": 77},
                "model": {"state": "RESIDENT", "model_instance": "qwen-local"},
                "model_key": "strata-daily",
                "started_at": 900.0,
                "auto_unload_on_idle": True,
            },
            "health": {"overall": "HEALTHY"},
            "idle": {"idle_sec": 5.0, "idle_remaining_sec": 295.0},
        }
        hb = to_v1_heartbeat(agg, clock=lambda: 1000.0)
        self.assertEqual(tuple(hb.keys()), V1_HEARTBEAT_KEYS)
        self.assertTrue(hb["running"])
        self.assertTrue(hb["healthy"])
        self.assertEqual(hb["server_pid"], 77)
        self.assertEqual(hb["model_id"], "qwen-local")
        self.assertEqual(hb["model_key"], "strata-daily")
        self.assertEqual(hb["uptime_sec"], 100.0)

    def test_write_v1_heartbeat_is_atomic_and_round_trips(self):
        tmp = tempfile.mkdtemp(prefix="wd-hb-")
        try:
            path = os.path.join(tmp, "runtime", "heartbeat.json")
            written = write_v1_heartbeat(path, {"running": True, "healthy": True},
                                        clock=lambda: 1234.0)
            self.assertTrue(os.path.isfile(path))
            with open(path, "r", encoding="utf-8") as handle:
                on_disk = json.load(handle)
            self.assertEqual(tuple(on_disk.keys()), V1_HEARTBEAT_KEYS)
            self.assertEqual(on_disk["heartbeat_at"], 1234.0)
            self.assertEqual(on_disk["running"], written["running"])
            # 临时文件不留残留
            self.assertFalse(os.path.exists(path + ".tmp"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class V1RequestProjectionTest(unittest.TestCase):
    """V1 request.json ↔ ADR-006 命令记录双向投影。"""

    def test_start_round_trip(self):
        req = {"action": "start", "model_key": "strata-daily", "last_use": 1700.5}
        record = project_v1_request_to_command(req, request_id="req-1", now=1700.5)
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(record["command"], "model.load")
        self.assertEqual(record["target"], "strata-daily")
        self.assertEqual(record["domain"], "model:strata-daily")
        self.assertEqual(record["status"], "ACCEPTED")
        self.assertEqual(record["created_at"], 1700.5)
        # 记录字段必须与 commands.py 的记录结构对齐（不臆造字段）
        for field in ("request_id", "operation_id", "idempotency_key", "sequence",
                      "deadline_at", "fencing_token", "result", "error",
                      "writer_instance_id", "revision", "updated_at",
                      "cancel_requested", "history"):
            self.assertIn(field, record)

        back, notes = project_command_to_v1_request(record)
        self.assertFalse(notes["skipped"])
        self.assertEqual(back["action"], "start")
        self.assertEqual(back["model_key"], "strata-daily")
        self.assertEqual(back["last_use"], 1700.5)

    def test_stopped_round_trip(self):
        req = {"action": "stopped", "model_key": None, "last_use": 0.0}
        record = project_v1_request_to_command(req, request_id="req-2", now=0.0)
        self.assertEqual(record["command"], "model.unload")
        back, notes = project_command_to_v1_request(record)
        self.assertFalse(notes["skipped"])
        self.assertEqual(back["action"], "stopped")
        self.assertIsNone(back["model_key"])
        self.assertEqual(back["last_use"], 0.0)

    def test_unmappable_command_is_skipped_with_reason(self):
        record = {"command": "config.reload", "target": "default", "created_at": 5.0}
        payload, notes = project_command_to_v1_request(record)
        self.assertEqual(payload, {})
        self.assertTrue(notes["skipped"])
        self.assertIn("config.reload", notes["reason"])

    def test_request_keys_are_frozen(self):
        record = project_v1_request_to_command(
            {"action": "start", "model_key": "m", "last_use": 1.0})
        payload, _notes = project_command_to_v1_request(record)
        self.assertEqual(tuple(payload.keys()), ("action", "model_key", "last_use"))


# --------------------------------------------------------------------- legacy_paths

class LegacyPathsTest(unittest.TestCase):
    """旧护栏目录解析：部署位 / 仓库回退 / 缺失。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-legacy-")
        self._saved_fallback = legacy_paths.repo_fallback_dir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_skill_dir(self, with_legacy: bool) -> str:
        """造一个「技能目录」，其同级是否有 ``_local_guardrails`` 由参数决定。"""
        skill = os.path.join(self.tmp, "skills", "strata-local-autopilot")
        os.makedirs(skill, exist_ok=True)
        if with_legacy:
            legacy = os.path.join(self.tmp, "skills", "_local_guardrails")
            os.makedirs(legacy, exist_ok=True)
            for name in legacy_paths.LEGACY_MODULE_NAMES:
                shutil.copyfile(os.path.join(REPO_LEGACY_DIR, name + ".py"),
                                os.path.join(legacy, name + ".py"))
        return skill

    def test_resolve_prefers_deployed_layout(self):
        skill = self._make_skill_dir(with_legacy=True)
        resolved = legacy_paths.resolve_legacy_dir(skill)
        self.assertEqual(resolved,
                         os.path.join(self.tmp, "skills", "_local_guardrails"))
        self.assertEqual(legacy_paths.last_resolution()["source"], "deployed")
        self.assertFalse(legacy_paths.last_resolution()["used_fallback"])

    def test_resolve_falls_back_to_repo_copy(self):
        skill = self._make_skill_dir(with_legacy=False)
        resolved = legacy_paths.resolve_legacy_dir(skill)
        self.assertTrue(os.path.isdir(resolved))
        self.assertEqual(legacy_paths.last_resolution()["source"], "repo_fallback")
        self.assertTrue(legacy_paths.last_resolution()["used_fallback"])

    def test_state_reports_missing_and_degraded(self):
        skill = self._make_skill_dir(with_legacy=False)
        legacy_paths.set_repo_fallback_dir(os.path.join(self.tmp, "nowhere"))
        try:
            resolved = legacy_paths.resolve_legacy_dir(skill)
            self.assertFalse(os.path.isdir(resolved))
            state = legacy_paths.legacy_dir_state(skill)
            self.assertEqual(state["source"], "missing")
            self.assertFalse(state["exists"])
            self.assertTrue(state["degraded"])
            self.assertEqual(len(state["missing_modules"]),
                             len(legacy_paths.LEGACY_MODULE_NAMES))
            for name in legacy_paths.LEGACY_MODULE_NAMES:
                self.assertFalse(state["modules"][name]["exists"])
        finally:
            legacy_paths.set_repo_fallback_dir(None)

    def test_state_of_healthy_deployed_dir_is_not_degraded(self):
        skill = self._make_skill_dir(with_legacy=True)
        state = legacy_paths.legacy_dir_state(skill)
        self.assertEqual(state["source"], "deployed")
        self.assertTrue(state["exists"])
        self.assertEqual(state["missing_modules"], [])
        self.assertEqual(state["mismatched_modules"], [])
        self.assertFalse(state["degraded"])
        for name in legacy_paths.LEGACY_MODULE_NAMES:
            self.assertTrue(state["modules"][name]["exists"])
            self.assertEqual(len(state["modules"][name]["sha256"]), 64)

    def test_digest_report_matches_repo_baseline(self):
        skill = self._make_skill_dir(with_legacy=True)
        report = legacy_paths.legacy_digest_report(skill)
        self.assertTrue(report["ok"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["mismatched"], [])

    def test_import_rejects_non_whitelisted_names(self):
        with self.assertRaises(ValueError):
            legacy_paths.import_legacy_module("os", None)
        with self.assertRaises(ValueError):
            legacy_paths.import_legacy_module_from_dir("../evil", REPO_LEGACY_DIR)

    def test_try_import_reports_error_without_raising(self):
        module, error = legacy_paths.try_import_legacy_module_from_dir(
            "guardrails", os.path.join(self.tmp, "empty"))
        self.assertIsNone(module)
        self.assertIsNotNone(error)


# --------------------------------------------------------------------- v1_config

class V1ConfigTest(unittest.TestCase):
    """V1 配置读 / 迁移 / 危险默认值检测。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-cfg-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, obj, name="config.json", bom=False) -> str:
        path = os.path.join(self.tmp, name)
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_load_reports_unknown_fields_and_missing_optional(self):
        raw = {
            "models": {"default": "m", "m": {"alias": "a", "model_id": "x"}},
            "proxy": {
                "listen_host": "127.0.0.1",
                "listen_port": 11500,
                "auto_compact": {"enabled": True, "brand_new_key": 1},
                "guardrails": {"enabled": True},
            },
            "top_level_extra": {"a": 1},
        }
        path = self._write(raw, bom=True)
        loaded, report = load_v1_config(path)
        self.assertEqual(loaded, raw)
        self.assertTrue(report["schema_version_added"])
        self.assertIn("top_level_extra", report["unknown_fields"])
        self.assertIn("proxy.auto_compact.brand_new_key", report["unknown_fields"])
        self.assertIn("proxy.auto_compact.trigger_ratio", report["missing_optional"])
        self.assertTrue(report["warnings"])

    def test_migrate_keeps_unknown_fields_and_does_not_mutate_input(self):
        raw = {
            "models": {"default": "m", "m": {"alias": "a"}},
            "proxy": {"listen_host": "127.0.0.1",
                      "auto_compact": {"enabled": True, "brand_new_key": 1}},
            "top_level_extra": {"a": 1},
        }
        snapshot = json.loads(json.dumps(raw))
        migrated, report = migrate_to_v2(raw)
        # 入参不得被就地修改
        self.assertEqual(raw, snapshot)
        # 未知字段全部保留（顶层 + 二级）
        self.assertEqual(migrated["top_level_extra"], {"a": 1})
        self.assertEqual(migrated["proxy"]["auto_compact"]["brand_new_key"], 1)
        self.assertIn("top_level_extra", report["unknown_fields"])
        self.assertIn("proxy.auto_compact.brand_new_key", report["unknown_fields"])
        # 补 schema_version 与 V2 新键
        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(migrated["proxy"]["auto_compact"]["trigger_ratio"], 0.9)
        self.assertEqual(migrated["proxy"]["auto_compact"]["fsync_mode"], "strict")
        self.assertTrue(report["schema_version_added"])
        self.assertTrue(report["changed_keys"])

    def test_migrate_does_not_overwrite_existing_values(self):
        raw = {"models": {"default": "m"}, "schema_version": 2,
               "proxy": {"auto_compact": {"trigger_ratio": 0.5}}}
        migrated, _report = migrate_to_v2(raw)
        self.assertEqual(migrated["proxy"]["auto_compact"]["trigger_ratio"], 0.5)

    def test_dangerous_listen_host_expansion_is_detected(self):
        old = {"proxy": {"listen_host": "127.0.0.1"}}
        new = {"proxy": {"listen_host": "0.0.0.0"}}
        warnings = is_dangerous_default_change(old, new)
        self.assertTrue(warnings)
        self.assertTrue(any("proxy.listen_host" in w for w in warnings))
        # 反向（公网 → 回环）不是「扩大暴露」
        self.assertEqual(is_dangerous_default_change(new, old), [])

    def test_dangerous_auto_compact_and_auto_unload_are_detected(self):
        old = {"proxy": {"auto_compact": {"enabled": True, "summary_gate_enabled": True}},
               "lifecycle": {"auto_unload_on_idle": True}}
        new = {"proxy": {"auto_compact": {"enabled": False, "summary_gate_enabled": False}},
               "lifecycle": {"auto_unload_on_idle": False}}
        warnings = is_dangerous_default_change(old, new)
        joined = "\n".join(warnings)
        self.assertIn("proxy.auto_compact.enabled", joined)
        self.assertIn("proxy.auto_compact.summary_gate_enabled", joined)
        self.assertIn("lifecycle.auto_unload_on_idle", joined)

    def test_no_dangerous_change_when_equal(self):
        cfg = {"proxy": {"listen_host": "0.0.0.0", "auto_compact": {"enabled": False}},
               "lifecycle": {"auto_unload_on_idle": False}}
        self.assertEqual(is_dangerous_default_change(cfg, dict(cfg)), [])


# --------------------------------------------------------------------- intelligence

class GuardrailsServiceTest(unittest.TestCase):
    """护栏服务：转发 V1；旧模块缺失时不抛异常且原样返回 body。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-guard-")
        self.empty_dir = os.path.join(self.tmp, "empty")
        os.makedirs(self.empty_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _body(self):
        return {
            "model": "strata-daily",
            "messages": [
                {"role": "user", "content": TASK_TEXT},
                {"role": "assistant", "content": "好的，我先读取数据文件。"},
            ],
        }

    def test_missing_legacy_module_does_not_raise_and_passes_body_through(self):
        svc = GuardrailsService(None, legacy_dir=self.empty_dir)
        body = self._body()
        out, info = svc.run(body, "/v1/chat/completions", GUARDRAILS_CFG)
        self.assertIs(out, body)                       # 原样放行（同一对象）
        self.assertIsNotNone(info)
        self.assertEqual(info["kind"], "error")
        self.assertTrue(info["degraded"])
        self.assertFalse(svc.available())
        self.assertTrue(svc.state()["degraded"])

    def test_available_service_matches_v1_behaviour(self):
        svc = GuardrailsService(None, legacy_dir=REPO_LEGACY_DIR)
        self.assertTrue(svc.available())
        body = self._body()
        out, info = svc.run(body, "/v1/chat/completions", GUARDRAILS_CFG)
        self.assertIsNotNone(info)
        self.assertEqual(info["kind"], "rules")
        self.assertTrue(info["injected"])
        # V1 的规则标记必须出现在 messages 里
        joined = "\n".join(str(m.get("content")) for m in out["messages"])
        self.assertIn(svc.markers()["RULES_MARK"], joined)
        self.assertTrue(svc.markers()["RULES_MARK"])

    def test_disabled_guardrails_config_is_pass_through(self):
        svc = GuardrailsService(None, legacy_dir=REPO_LEGACY_DIR)
        body = self._body()
        cfg = {"proxy": {"guardrails": {"enabled": False}}}
        out, info = svc.run(body, "/v1/chat/completions", cfg)
        self.assertIsNone(info)
        self.assertEqual(out, body)

    def test_state_reports_missing_modules_explicitly(self):
        svc = GuardrailsService(None, legacy_dir=self.empty_dir)
        svc.run(self._body(), "/v1/chat/completions", GUARDRAILS_CFG)
        state = svc.state()
        self.assertTrue(state["degraded"])
        self.assertTrue(state["missing_modules"])
        self.assertEqual(state["degraded_calls"], 1)


class ExternalStateServiceTest(unittest.TestCase):
    """外置状态服务：转发 V1；缺件不抛；可用时跑通一条 body。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-es-")
        self.empty_dir = os.path.join(self.tmp, "empty")
        os.makedirs(self.empty_dir, exist_ok=True)
        self.state_dir = os.path.join(self.tmp, "_STATE")
        os.makedirs(self.state_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _body(self):
        return {
            "model": "strata-daily",
            "messages": [
                {"role": "user", "content": TASK_TEXT},
                {"role": "assistant", "content": "好的，我先读取数据文件并统计各区域指标。"},
            ],
        }

    def test_missing_legacy_module_does_not_raise(self):
        svc = ExternalStateService(None, state_dir=self.state_dir,
                                   legacy_dir=self.empty_dir)
        body = self._body()
        out, info = svc.run(body, "/v1/chat/completions", EXTERNAL_STATE_CFG)
        self.assertIs(out, body)
        self.assertEqual(info["kind"], "error")
        self.assertTrue(info["degraded"])
        self.assertFalse(svc.available())
        self.assertTrue(svc.state()["degraded"])

    def test_available_service_runs_and_injects_state(self):
        svc = ExternalStateService(None, state_dir=self.state_dir,
                                   legacy_dir=REPO_LEGACY_DIR)
        self.assertTrue(svc.available())
        out, info = svc.run(self._body(), "/v1/chat/completions",
                            EXTERNAL_STATE_CFG)
        self.assertIsNotNone(info)
        self.assertTrue(info["injected"])
        joined = "\n".join(str(m.get("content")) for m in out["messages"])
        self.assertIn("【外部任务契约", joined)
        # 状态文件已落盘，且能被自己读回
        self.assertTrue(os.path.isfile(os.path.join(self.state_dir, "CONTRACT.md")))
        state = svc.load_state()
        self.assertIn(TASK_TEXT[:10], state["contract"])

    def test_state_dir_reports_configured_directory(self):
        svc = ExternalStateService(None, state_dir=self.state_dir,
                                   legacy_dir=self.empty_dir)
        self.assertEqual(svc.state_dir(), self.state_dir)


class ReasoningAdapterTest(unittest.TestCase):
    """关思考幂等 + 粘性轮次转发。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-reason-")
        self.empty_dir = os.path.join(self.tmp, "empty")
        os.makedirs(self.empty_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_think_off_is_idempotent(self):
        adapter = ReasoningAdapter(None, legacy_dir=REPO_LEGACY_DIR)
        body = {"model": "m", "messages": []}
        self.assertTrue(adapter.think_off(body))
        self.assertIs(body["chat_template_kwargs"]["enable_thinking"], False)
        self.assertFalse(adapter.think_off(body))          # 第二次不变更
        self.assertIs(body["chat_template_kwargs"]["enable_thinking"], False)

    def test_think_off_preserves_other_kwargs(self):
        adapter = ReasoningAdapter(None, legacy_dir=REPO_LEGACY_DIR)
        body = {"chat_template_kwargs": {"enable_thinking": True, "other": 7}}
        self.assertTrue(adapter.think_off(body))
        self.assertEqual(body["chat_template_kwargs"]["other"], 7)
        self.assertIs(body["chat_template_kwargs"]["enable_thinking"], False)

    def test_sticky_turns_round_trip_through_v1_counter(self):
        adapter = ReasoningAdapter(None, legacy_dir=REPO_LEGACY_DIR)
        model = "sticky-test-model"
        adapter.clear(model)
        self.assertEqual(adapter.sticky_turns(model), 0)
        adapter.note_hit(model, 3)
        self.assertEqual(adapter.sticky_turns(model), 3)   # 取出并递减
        self.assertEqual(adapter.sticky_turns(model), 2)
        adapter.clear(model)
        self.assertEqual(adapter.sticky_turns(model), 0)

    def test_missing_legacy_module_degrades_without_raising(self):
        adapter = ReasoningAdapter(None, legacy_dir=self.empty_dir)
        self.assertFalse(adapter.available())
        self.assertEqual(adapter.sticky_turns("m"), 0)
        adapter.note_hit("m", 3)                            # 不抛
        adapter.clear("m")                                   # 不抛
        self.assertIsNotNone(adapter.last_error())


class GoalsTest(unittest.TestCase):
    """目标锚定幂等 + 目标偏离信号（确定性、不调模型）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-goals-")
        self.empty_dir = os.path.join(self.tmp, "empty")
        os.makedirs(self.empty_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_task_uses_v1_semantics(self):
        msgs = [{"role": "user", "content": TASK_TEXT},
                {"role": "assistant", "content": "好的。"}]
        self.assertEqual(goals.first_task(msgs), TASK_TEXT)

    def test_reinject_goal_is_idempotent(self):
        msgs = [{"role": "user", "content": TASK_TEXT},
                {"role": "assistant", "content": "好的。"}]
        self.assertTrue(goals.reinject_goal(msgs, TASK_TEXT))
        count_after_first = len(msgs)
        self.assertIn(goals.goal_mark(), str(msgs[0].get("content")))
        self.assertFalse(goals.reinject_goal(msgs, TASK_TEXT))   # 幂等
        self.assertEqual(len(msgs), count_after_first)

    def test_reinject_goal_appends_to_existing_system_message(self):
        msgs = [{"role": "system", "content": "你是助手。"},
                {"role": "user", "content": TASK_TEXT}]
        self.assertTrue(goals.reinject_goal(msgs, TASK_TEXT))
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("你是助手。", msgs[0]["content"])
        self.assertIn(goals.goal_mark(), msgs[0]["content"])
        self.assertEqual(len(msgs), 2)

    def test_reinject_goal_with_empty_task_is_noop(self):
        msgs = [{"role": "user", "content": TASK_TEXT}]
        self.assertFalse(goals.reinject_goal(msgs, ""))
        self.assertEqual(len(msgs), 1)

    def test_detect_goal_drift_is_deterministic_and_signal_only(self):
        drifted = [{"role": "user", "content": TASK_TEXT},
                   {"role": "assistant", "content": "好的。"}]
        signal = goals.detect_goal_drift(drifted)
        self.assertTrue(signal["drift"])
        self.assertEqual(signal["reason"], "low_coverage_short_answer")
        # 只返回信号，不注入：消息条数不变
        self.assertEqual(len(drifted), 2)
        # 同样的输入 → 同样的输出（确定性）
        self.assertEqual(goals.detect_goal_drift(drifted), signal)

    def test_detect_goal_drift_not_triggered_when_covered(self):
        covered = [{"role": "user", "content": TASK_TEXT},
                   {"role": "assistant",
                    "content": "我已经把本季度的销售数据整理成图表报告，"
                               "并分析了各区域增长趋势，结论建议如下。"}]
        signal = goals.detect_goal_drift(covered)
        self.assertFalse(signal["drift"])
        self.assertEqual(signal["reason"], "covered")


if __name__ == "__main__":
    unittest.main()
