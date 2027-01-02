# -*- coding: utf-8 -*-
"""阶段 H 出口测试：STRATA 状态适配层（adapters/strata/status.py）。

运行：python -m unittest discover -s watchdog/tests -p "test_strata_status.py" -v

被测对象与对应门禁：

- **模型表解析**（V1 逐字保留）：``model_table`` / ``model_names`` / ``pick_model`` /
  ``effective_server`` —— 口径对 V1 ``watchdog_service.py:429-504``。
- **目录合成**（V1 逐字保留）：``merged_models`` / ``codex_models_catalog`` ——
  插件 ``probeReady`` 依赖 ``status.resident``，Codex 依赖 ``{"models": [...]}``。
- **身份反查**：上游 ``model_name`` ↔ 部署配置里的模型 key（本机实测两层命名不同：
  ``qwen4-gsq-rco-iq3xs-cvec`` ↔ ``qwen4-gsq-rco-uncensored-iq3xs``）。
- **驻留探针**：``StatusService.probe()`` 的输出必须能被生命周期状态机
  ``evaluate_resident_evidence`` 直接消费 —— 证据缺失时报 UNKNOWN，
  **不许猜 READY**（规范 §7.2 / §16 G7）。

测试**不依赖线上部署**：HTTP 取证走注入的 ``fetcher``；引擎 JSON 走临时目录里
现造的假文件。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.adapters.strata.status import (  # noqa: E402
    StatusService,
    codex_models_catalog,
    effective_server,
    engine_model_identity,
    merged_models,
    model_names,
    model_table,
    pick_model,
    resolve_model_identity,
)
from watchdog.lifecycle.fsm import evaluate_resident_evidence  # noqa: E402

#: 部署配置片段（口径取自线上 config.json 的 models/server 段）。
CONFIG = {
    "models": {
        "default": "alpha",
        "alpha": {
            "model_id": "alpha",
            "alias": "alpha,AlphaAlias,strata-alpha",
            "ctx_size": 131072,
            "config": "ENGINE_JSON_ALPHA",
            "entry": "E:/engine/serve/server.py",
            "cwd": "E:/engine",
            "tokenizer_dir": "E:/models/tok",
            "prompt_overhead_tokens": 64,
            "vision_max_tokens": 300,
        },
        "beta": {
            "model_id": "beta",
            "alias": "beta,BetaAlias",
            "ctx_size": 32768,
            "config": "ENGINE_JSON_BETA",
        },
    },
    "server": {
        "host": "127.0.0.1",
        "port": 11501,
        "python": "E:/engine/python/python.exe",
    },
}


def _write_engine_json(directory: str, name: str, payload: dict) -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    return path


def _config_with_engine_jsons(directory: str) -> dict:
    """把 ``CONFIG`` 里的占位路径换成临时目录里真实存在的引擎 JSON。"""
    cfg = json.loads(json.dumps(CONFIG))
    cfg["models"]["alpha"]["config"] = _write_engine_json(
        directory, "alpha.json", {"model_name": "alpha-upstream", "aliases": ["alpha-engine-alias"]})
    cfg["models"]["beta"]["config"] = _write_engine_json(
        directory, "beta.json", {"model_name": "beta-upstream"})
    return cfg


class _Fetcher:
    """按路径返回预设 payload 的假取证器。"""

    def __init__(self, status=None, models=None,
                 status_error=None, models_error=None):
        self.status = status
        self.models = models
        self.status_error = status_error
        self.models_error = models_error
        self.calls = []

    def __call__(self, host, port, path, timeout, api_key=""):
        self.calls.append((host, port, path, timeout, api_key))
        if path == "/v1/status":
            if self.status_error:
                return None, self.status_error
            return self.status, None
        if path == "/v1/models":
            if self.models_error:
                return None, self.models_error
            return self.models, None
        return None, "http_404"


class ModelTableTests(unittest.TestCase):
    """模型表解析：V1 逐字口径。"""

    def test_model_table_skips_default_and_items_without_model_id(self):
        cfg = {
            "models": {
                "default": "alpha",
                "default_note": "说明",
                "alpha": {"model_id": "alpha"},
                "beta": {"model_id": ""},
                "gamma": "不是对象",
            }
        }
        table = model_table(cfg)
        self.assertEqual(list(table.keys()), ["alpha"])

    def test_model_table_empty_when_models_missing(self):
        self.assertEqual(model_table({}), {})
        self.assertEqual(model_table(None), {})
        self.assertEqual(model_table({"models": "不是对象"}), {})

    def test_model_names_dedup_and_alias_split(self):
        item = {"model_id": "alpha", "alias": "AlphaAlias, alpha ,"}
        self.assertEqual(model_names("alpha", item), ["alpha", "AlphaAlias"])

    def test_pick_model_matches_key_model_id_and_alias(self):
        for body in (b'{"model": "alpha"}',
                     b'{"model": "AlphaAlias"}',
                     b'{"model": "strata-alpha"}',
                     b'{"model": "strata-AlphaAlias"}'):
            self.assertEqual(pick_model(CONFIG, body), "alpha", body)

    def test_pick_model_falls_back_to_default_and_reports_once(self):
        notes = []
        seen = set()
        self.assertEqual(pick_model(CONFIG, b'{"model": "nope"}', note=notes.append,
                                     fallback_seen=seen), "alpha")
        # 同一个名字只提示一次
        pick_model(CONFIG, b'{"model": "nope"}', note=notes.append, fallback_seen=seen)
        self.assertEqual(len(notes), 1)
        self.assertIn("nope", notes[0])

    def test_pick_model_handles_broken_body(self):
        self.assertEqual(pick_model(CONFIG, b"not json"), "alpha")
        self.assertEqual(pick_model(CONFIG, b""), "alpha")

    def test_effective_server_overlays_model_fields(self):
        srv = effective_server(CONFIG, "alpha")
        self.assertEqual(srv["port"], 11501)              # server 段基线保留
        self.assertEqual(srv["entry"], "E:/engine/serve/server.py")
        self.assertEqual(srv["ctx_size"], 131072)
        self.assertEqual(srv["tokenizer_dir"], "E:/models/tok")
        # 未在 models 段出现的字段不该凭空出现
        self.assertEqual(srv["config"], "ENGINE_JSON_ALPHA")
        self.assertNotIn("extra_args", srv)
        # beta 没有 entry/cwd ⇒ 不覆盖基线（基线里本来也没有 ⇒ 键不存在）
        beta_srv = effective_server(CONFIG, "beta")
        self.assertNotIn("entry", beta_srv)
        self.assertEqual(beta_srv["port"], 11501)
        self.assertEqual(beta_srv["ctx_size"], 32768)

    def test_effective_server_falls_back_to_active_key(self):
        srv = effective_server(CONFIG, None, active_key="beta")
        self.assertEqual(srv["ctx_size"], 32768)


class MergedModelsTests(unittest.TestCase):
    """``/v1/models`` 合成：V1 逐字口径（插件依赖）。"""

    def test_adds_configured_models_with_resident_flag(self):
        out = merged_models(CONFIG, {"data": []}, active_key="alpha")
        ids = [item["id"] for item in out["data"]]
        self.assertIn("alpha", ids)
        self.assertIn("AlphaAlias", ids)
        self.assertIn("beta", ids)
        self.assertEqual(out["object"], "list")
        alpha = next(i for i in out["data"] if i["id"] == "alpha")
        self.assertEqual(alpha["status"], {"value": "loaded", "resident": True})
        self.assertEqual(alpha["meta"], {"n_ctx": 131072})
        beta = next(i for i in out["data"] if i["id"] == "beta")
        self.assertEqual(beta["status"]["resident"], False)
        alias = next(i for i in out["data"] if i["id"] == "AlphaAlias")
        self.assertEqual(alias["alias_of"], "alpha")

    def test_upstream_entries_get_status_with_resident(self):
        upstream = {"data": [{"id": "beta-upstream", "aliases": ["beta-alias"]}]}
        out = merged_models(CONFIG, upstream, active_key="beta")
        first = out["data"][0]
        self.assertEqual(first["status"]["value"], "loaded")
        self.assertFalse(first["status"]["resident"])

    def test_upstream_entry_resident_only_when_id_matches_active_names(self):
        """V1 逐字口径：上游条目的 resident = 它的 id/aliases 与当前驻留模型的名字有交集。

        实机要点：上游报的 id 是**引擎 model_name**（如 ``qwen4-gsq-rco-iq3xs-cvec``），
        与部署侧的 key/model_id/alias 不同层 → 交集为空 ⇒ 该条 resident=False；
        真正带 resident=True 的是下面按配置补出来的部署侧名字条目。
        """
        upstream = {"data": [{"id": "alpha-upstream"}]}
        out = merged_models(CONFIG, upstream, active_key="alpha")
        self.assertFalse(out["data"][0]["status"]["resident"])
        # 部署侧补出来的条目才带 resident=True（插件 probeReady 找的就是它）
        alpha = next(i for i in out["data"] if i["id"] == "alpha")
        self.assertTrue(alpha["status"]["resident"])

    def test_upstream_entry_with_alias_of_active_is_resident(self):
        upstream = {"data": [{"id": "other-id", "aliases": ["AlphaAlias"]}]}
        out = merged_models(CONFIG, upstream, active_key="alpha")
        self.assertTrue(out["data"][0]["status"]["resident"])

    def test_existing_status_is_preserved(self):
        upstream = {"data": [{"id": "x", "status": {"value": "unloaded"}}]}
        out = merged_models(CONFIG, upstream, active_key="alpha")
        self.assertEqual(out["data"][0]["status"], {"value": "unloaded"})

    def test_codex_catalog_shape_is_native_models_list(self):
        catalog = codex_models_catalog(CONFIG)
        self.assertEqual(list(catalog.keys()), ["models"])
        self.assertNotIn("data", catalog)
        first = catalog["models"][0]
        # 默认模型排最前
        self.assertEqual(first["slug"], "alpha")
        self.assertEqual(first["context_window"], 131072)
        self.assertEqual(first["max_context_window"], 131072)
        self.assertEqual(first["default_reasoning_level"], "low")
        self.assertIn("base_instructions", first)
        # 别名不进目录（避免选择器一堆重复项）
        slugs = [m["slug"] for m in catalog["models"]]
        self.assertEqual(slugs, ["alpha", "beta"])


class IdentityTests(unittest.TestCase):
    """身份反查：上游 model_name ↔ 部署配置 key。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = _config_with_engine_jsons(self.tmp.name)

    def test_engine_model_identity_reads_model_name_and_aliases(self):
        identity = engine_model_identity(self.cfg, "alpha")
        self.assertEqual(identity["model_name"], "alpha-upstream")
        self.assertEqual(identity["aliases"], ["alpha-engine-alias"])
        self.assertIsNone(identity["error"])

    def test_engine_model_identity_missing_file_is_graceful(self):
        cfg = json.loads(json.dumps(self.cfg))
        cfg["models"]["alpha"]["config"] = os.path.join(self.tmp.name, "缺失.json")
        identity = engine_model_identity(cfg, "alpha")
        self.assertEqual(identity["model_name"], "")
        self.assertIsNotNone(identity["error"])

    def test_resolve_upstream_model_name_to_config_key(self):
        self.assertEqual(resolve_model_identity(self.cfg, "alpha-upstream"), "alpha")
        self.assertEqual(resolve_model_identity(self.cfg, "alpha-engine-alias"), "alpha")
        self.assertEqual(resolve_model_identity(self.cfg, "beta-upstream"), "beta")

    def test_resolve_deployment_side_names(self):
        self.assertEqual(resolve_model_identity(self.cfg, "alpha"), "alpha")
        self.assertEqual(resolve_model_identity(self.cfg, "AlphaAlias"), "alpha")
        self.assertEqual(resolve_model_identity(self.cfg, "beta"), "beta")

    def test_resolve_unknown_name_returns_none(self):
        self.assertIsNone(resolve_model_identity(self.cfg, "who-knows"))
        self.assertIsNone(resolve_model_identity(self.cfg, ""))


class ProbeTests(unittest.TestCase):
    """驻留探针：证据口径 + 与状态机的对接。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = _config_with_engine_jsons(self.tmp.name)
        self.status_ok = {"service": "strata", "model": "alpha-upstream", "loaded": True}
        self.models_ok = {"object": "list", "data": [
            {"id": "alpha-upstream", "object": "model",
             "status": {"value": "loaded"}, "max_model_len": 131072}]}

    def _service(self, fetcher, **kwargs):
        return StatusService(config=self.cfg, fetcher=fetcher, **kwargs)

    def test_probe_resident_true_when_loaded_and_identity_matches(self):
        fetcher = _Fetcher(status=self.status_ok, models=self.models_ok)
        probe = self._service(fetcher).probe("alpha")
        self.assertIs(probe["resident"], True)
        self.assertEqual(probe["model_id"], "alpha")
        self.assertEqual(probe["model_key"], "alpha")
        self.assertEqual(probe["upstream_model"], "alpha-upstream")

    def test_probe_output_is_accepted_by_state_machine(self):
        fetcher = _Fetcher(status=self.status_ok, models=self.models_ok)
        probe = self._service(fetcher).probe("alpha")
        ev = evaluate_resident_evidence(probe, "alpha")
        self.assertTrue(ev.ok, ev.failure)

    def test_probe_resident_false_when_engine_unreachable(self):
        fetcher = _Fetcher(status_error="unreachable")
        probe = self._service(fetcher).probe("alpha")
        self.assertIs(probe["resident"], False)
        self.assertEqual(probe["reason"], "engine_unreachable")

    def test_probe_resident_false_when_engine_reports_not_loaded(self):
        status = dict(self.status_ok, loaded=False)
        probe = self._service(_Fetcher(status=status, models={"data": []})).probe("alpha")
        self.assertIs(probe["resident"], False)
        self.assertEqual(probe["reason"], "engine_not_loaded")

    def test_probe_resident_false_when_model_unloaded(self):
        models = {"data": [{"id": "alpha-upstream", "status": {"value": "unloaded"}}]}
        probe = self._service(_Fetcher(status=self.status_ok, models=models)).probe("alpha")
        self.assertIs(probe["resident"], False)
        self.assertEqual(probe["reason"], "model_unloaded")

    def test_probe_resident_none_when_status_unreadable(self):
        probe = self._service(_Fetcher(status_error="http_401")).probe("alpha")
        self.assertIsNone(probe["resident"])
        self.assertEqual(probe["reason"], "status_http_401")

    def test_probe_resident_none_when_status_field_missing(self):
        probe = self._service(_Fetcher(status={"service": "strata"})).probe("alpha")
        self.assertIsNone(probe["resident"])
        self.assertEqual(probe["reason"], "status_field_missing")

    def test_probe_resident_none_when_identity_mismatch(self):
        status = dict(self.status_ok, model="beta-upstream")
        probe = self._service(_Fetcher(status=status, models=self.models_ok)).probe("alpha")
        self.assertIsNone(probe["resident"])
        self.assertEqual(probe["reason"], "model_identity_mismatch")

    def test_probe_resident_none_when_identity_unknown(self):
        status = dict(self.status_ok, model="mystery-model")
        probe = self._service(_Fetcher(status=status, models=self.models_ok)).probe("alpha")
        self.assertIsNone(probe["resident"])
        self.assertEqual(probe["reason"], "model_identity_missing")

    def test_probe_never_raises_when_fetcher_explodes(self):
        def boom(*_args, **_kwargs):
            raise RuntimeError("网络炸了")
        probe = self._service(boom).probe("alpha")
        # 取证器炸了 ≠ 引擎不可达：证据缺失 ⇒ resident 不给布尔值 ⇒ 状态机判 UNKNOWN
        self.assertIsNone(probe["resident"])
        self.assertEqual(probe["reason"], "status_probe_error")

    def test_probe_does_not_use_health_endpoint(self):
        """探针只打 /v1/status 与 /v1/models：/health 在引擎没起来时也会回 200。"""
        fetcher = _Fetcher(status=self.status_ok, models=self.models_ok)
        self._service(fetcher).probe("alpha")
        paths = [call[2] for call in fetcher.calls]
        self.assertEqual(paths, ["/v1/status", "/v1/models"])

    def test_probe_targets_internal_port_only(self):
        fetcher = _Fetcher(status=self.status_ok, models=self.models_ok)
        self._service(fetcher, internal_port=11501).probe("alpha")
        for call in fetcher.calls:
            self.assertEqual(call[1], 11501)

    def test_ready_ok_uses_models_endpoint(self):
        self.assertTrue(self._service(_Fetcher(status=self.status_ok, models=self.models_ok)).ready_ok())
        self.assertFalse(self._service(_Fetcher(status=self.status_ok, models={"data": []})).ready_ok())
        self.assertFalse(self._service(_Fetcher(status_error="unreachable")).ready_ok())

    def test_proxy_models_payload_uses_active_key_for_resident(self):
        service = self._service(_Fetcher(status=self.status_ok, models={"data": []}),
                                active_key_provider=lambda: "alpha")
        payload = service.proxy_models_payload()
        alpha = next(i for i in payload["data"] if i["id"] == "alpha")
        self.assertTrue(alpha["status"]["resident"])
        beta = next(i for i in payload["data"] if i["id"] == "beta")
        self.assertFalse(beta["status"]["resident"])

    def test_active_key_reads_v1_runtime_request_json(self):
        request_path = os.path.join(self.tmp.name, "request.json")
        with open(request_path, "w", encoding="utf-8") as handle:
            json.dump({"action": "start", "model_key": "beta", "last_use": 1}, handle)
        service = self._service(_Fetcher(status=self.status_ok, models=self.models_ok),
                                runtime_request_path=request_path)
        self.assertEqual(service.active_key(), "beta")

    def test_snapshot_has_no_secrets(self):
        service = self._service(_Fetcher(status=self.status_ok, models=self.models_ok),
                                api_key="sk-secret")
        snap = service.snapshot()
        self.assertNotIn("sk-secret", json.dumps(snap))
        self.assertEqual(snap["internal_port"], 11501)


if __name__ == "__main__":
    unittest.main()
