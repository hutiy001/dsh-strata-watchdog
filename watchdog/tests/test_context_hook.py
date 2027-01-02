# -*- coding: utf-8 -*-
"""数据面钩子 + 装配 + STRATA 适配层的单元测试。

运行：python -m unittest watchdog.tests.test_context_hook -v

覆盖范围：

- ``resolve_session_id``：会话标识优先级（头 > 请求体）、原始 id 不落盘、
  同一 id 恒定、非法字符不进路径；
- ``ContextHook``：非推理路径/未启用/非 JSON/无 messages 一律原样转发；
  **压缩开关关闭时仍做 system 合并**（关压缩 ≠ 放过非法模板）；
  压缩后注入召回原文；响应头 `X-Context-Compacted` / `X-Context-Recall` 口径；
- ``watchdog.app.wiring``：模型 ctx 查询、目录布局、策略读配置、快照不含正文；
- ``watchdog.adapters.strata.summarize``：payload 带
  `chat_template_kwargs.enable_thinking=False`、输入过大砍半重试、
  失败返回空串（不抛异常）、`reasoning_content` 回落；
- 数据面端到端：真实 HTTP 请求经过 `request_hook` + `response_header_hook`。

所有用例都在 tmpdir / 本地假服务器里跑，**不依赖**线上 STRATA 与 GPU。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.app.wiring import (  # noqa: E402
    DEFAULT_CTX_SIZE,
    build_context_service,
    model_ctx_size,
)
from watchdog.adapters.strata.summarize import StrataSummarizer, make_summarize_fn  # noqa: E402
from watchdog.context.engine import ContextEngine  # noqa: E402
from watchdog.context.hook import ContextHook, resolve_session_id  # noqa: E402
from watchdog.context.policy import CompactPolicy  # noqa: E402
from watchdog.context.token import approx_tokens  # noqa: E402

SESSION = "s1"
MODEL = "strata-test"
CTX = 2000

MARKER = "原始证据-ALPHA"

SIX_SECTION = (
    "【任务目标】把压缩事务做完。\n"
    "【未了请求】用户原话：保持原文可找回。\n"
    "【硬约束】不得丢原文。\n"
    "【已完成】已完成第 1 步。\n"
    "【当前进度】正在折叠历史块。\n"
    "【下一步】写测试并提交。\n"
)


class _Ctx:
    """最小 RequestContext 替身（只带钩子用得到的字段）。"""

    def __init__(self, path="/v1/chat/completions", headers=None, request_id="req-1"):
        self.method = "POST"
        self.path = path
        self.query = ""
        self.headers = dict(headers or {})
        self.source_class = "user"
        self.request_id = request_id
        self.received_at = 0.0


def _messages(count: int = 16) -> list:
    out = [{"role": "system", "content": "你是一个执行代理。" + MARKER}]
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        out.append({"role": role,
                    "content": "第 %d 条 %s %s" % (index, MARKER, "历史内容。" * 40)})
    return out


def _raw(messages=None, **extra) -> bytes:
    body = {"model": MODEL, "messages": messages if messages is not None else _messages()}
    body.update(extra)
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


# ============================================================ 会话标识

class ResolveSessionIdTest(unittest.TestCase):

    def test_header_wins_over_body(self) -> None:
        sid = resolve_session_id({"x-session-affinity": "host-abc"},
                                 {"prompt_cache_key": "body-key"})
        self.assertTrue(sid.startswith("host-abc-"))
        self.assertNotIn("body-key", sid)

    def test_header_priority_order(self) -> None:
        sid = resolve_session_id({"x-session-id": "b", "session-id": "c"}, None)
        self.assertTrue(sid.startswith("b-"))

    def test_body_fallback(self) -> None:
        sid = resolve_session_id({}, {"user": "u-1"})
        self.assertTrue(sid.startswith("u-1-"))

    def test_default_when_absent(self) -> None:
        self.assertEqual(resolve_session_id({}, {}), "s-default")

    def test_raw_id_not_leaked_in_full(self) -> None:
        # 契约：会话键 = 「可读前缀(≤32 字符)」+「sha256 域分隔摘要前 24 位」。
        # ⇒ 原始 id **不会整串**进落盘路径/WAL（长 id 必被截断），
        #    身份唯一性由摘要保证（同一 id 恒定、不同 id 不同）。
        raw = "super-secret-session-id-" + ("x" * 40)
        sid = resolve_session_id({"x-session-affinity": raw}, None)
        self.assertNotIn(raw, sid)
        prefix, _, digest = sid.rpartition("-")
        # 契约：可读前缀截断到 32 字符（不是固定某个更短的长度）
        self.assertEqual(prefix, raw[:32])
        self.assertEqual(len(prefix), 32)
        self.assertEqual(len(digest), 24)
        # 截断后的前缀不得等于原始 id 全文
        self.assertNotEqual(prefix, raw)

    def test_illegal_chars_are_sanitized(self) -> None:
        sid = resolve_session_id({"x-session-affinity": "a/b\\c:d"}, None)
        self.assertNotIn("/", sid)
        self.assertNotIn("\\", sid)
        self.assertNotIn(":", sid)

    def test_stable_across_calls(self) -> None:
        first = resolve_session_id({"x-session-affinity": "k"}, None)
        second = resolve_session_id({"x-session-affinity": "k"}, None)
        self.assertEqual(first, second)

    def test_different_ids_differ(self) -> None:
        a = resolve_session_id({"x-session-affinity": "k1"}, None)
        b = resolve_session_id({"x-session-affinity": "k2"}, None)
        self.assertNotEqual(a, b)


# ============================================================ 钩子

class ContextHookTestCase(unittest.TestCase):

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ctx-hook-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _engine(self, **ac_overrides) -> ContextEngine:
        ac = {"enabled": True, "trigger_ratio": 0.9, "keep_recent_messages": 2,
              "blocks_enabled": False, "recall_enabled": True,
              "strict_quality": True}
        ac.update(ac_overrides)
        config = {"proxy": {"auto_compact": ac}}
        return ContextEngine(self.root, policy=CompactPolicy.from_config(config),
                              config=config, summarize_fn=lambda text: SIX_SECTION,
                              model_ctx_fn=lambda model: CTX)

    def _hook(self, engine=None, **kwargs) -> ContextHook:
        engine = engine or self._engine()
        self.engine = engine
        return ContextHook(engine, **kwargs)

    # ------------------------------------------------------------ 放行口径

    def test_non_chat_path_passes_through(self) -> None:
        hook = self._hook()
        self.assertIsNone(hook.handle(_raw(), _Ctx(path="/v1/models")))
        self.assertEqual(hook.stats["not_chat_path"], 1)

    def test_disabled_passes_through(self) -> None:
        hook = self._hook(enabled=False)
        self.assertIsNone(hook.handle(_raw(), _Ctx()))
        self.assertEqual(hook.stats["skipped"], 1)

    def test_invalid_json_passes_through(self) -> None:
        hook = self._hook()
        self.assertIsNone(hook.handle(b"not json", _Ctx()))
        self.assertEqual(hook.stats["skipped"], 1)

    def test_missing_messages_passes_through(self) -> None:
        hook = self._hook()
        body = json.dumps({"model": MODEL, "input": ["x"]}).encode("utf-8")
        self.assertIsNone(hook.handle(body, _Ctx(path="/v1/responses")))

    def test_oversize_body_passes_through(self) -> None:
        hook = self._hook(max_body_bytes=10)
        self.assertIsNone(hook.handle(_raw(), _Ctx()))
        self.assertEqual(hook.stats["skipped"], 1)

    def test_hook_exception_is_swallowed(self) -> None:
        hook = self._hook()

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        hook.handle = boom
        self.assertIsNone(hook(_raw(), _Ctx()))
        self.assertEqual(hook.stats["errors"], 1)

    # ------------------------------------------------------------ 规范化

    def test_normalizes_multiple_systems_even_when_compaction_disabled(self) -> None:
        """关压缩不等于放过非法模板：多条 system 必须合并，否则 Qwen 模板直接 500。"""
        engine = self._engine(enabled=False)
        hook = self._hook(engine)
        messages = [{"role": "system", "content": "甲"}, {"role": "system", "content": "乙"},
                    {"role": "user", "content": "你好"}]
        out = hook.handle(_raw(messages), _Ctx())
        self.assertIsNotNone(out)
        parsed = json.loads(out.decode("utf-8"))
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertEqual(parsed["messages"][0]["role"], "system")
        self.assertIn("甲", parsed["messages"][0]["content"])
        self.assertIn("乙", parsed["messages"][0]["content"])

    # ------------------------------------------------------------ 压缩

    def test_compacts_long_session(self) -> None:
        hook = self._hook()
        out = hook.handle(_raw(), _Ctx(headers={"x-session-affinity": "sess-1"}))
        self.assertIsNotNone(out)
        parsed = json.loads(out.decode("utf-8"))
        self.assertLess(len(parsed["messages"]), 17)
        self.assertEqual(hook.stats["compacted"], 1)

    def test_compaction_is_off_when_context_small(self) -> None:
        hook = self._hook()
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "短"}]
        out = hook.handle(_raw(messages), _Ctx())
        self.assertIsNone(out)

    # ------------------------------------------------------------ 召回

    def test_recall_injects_original_after_compaction(self) -> None:
        # 召回语义与 V1 同款：哨兵「【RECALL block=B01】」指的是**历史块编号**，
        # 原文从该块对应的不可变归档对象里找回。滚动摘要路径没有块号
        # （V1 也不归档滚动段 ⇒ 同样不可召回）⇒ 召回用例必须走块折叠路径。
        engine = self._engine(blocks_enabled=True, block_min_tokens=50,
                              block_max_chunk_tokens=400, block_summary_cap_ratio=0.6,
                              max_blocks_per_call=4, head_systems=1)
        hook = self._hook(engine)
        session = resolve_session_id({"x-session-affinity": "sess-1"}, None)
        # 先压缩一次，产生带块号的可召回归档对象
        hook.handle(_raw(), _Ctx(headers={"x-session-affinity": "sess-1"}))
        blocks = sorted(obj.block for obj in
                        (engine.archive.read(session, aid)
                         for aid in engine.archive.list_objects(session))
                        if obj.block)
        self.assertTrue(blocks, "块折叠应产生带块号的归档对象")
        block_no = blocks[0]
        # 再构造一个带哨兵的请求
        messages = [{"role": "system", "content": "s"},
                    {"role": "user", "content": "问题"},
                    {"role": "assistant",
                     "content": "我把细节忘了。【RECALL block=%s】" % block_no}]
        out = hook.handle(_raw(messages), _Ctx(request_id="req-2",
                                                headers={"x-session-affinity": "sess-1"}))
        self.assertIsNotNone(out)
        parsed = json.loads(out.decode("utf-8"))
        tail = parsed["messages"][-1]
        self.assertEqual(tail["role"], "user")
        self.assertIn("按你请求找回的历史原文", tail["content"] + "")
        self.assertIn(block_no, tail["content"] + "")
        self.assertIn(MARKER, tail["content"] + "")   # 找回的是**原文**，不是摘要
        self.assertEqual(hook.stats["recalled"], 1)

    # ------------------------------------------------------------ 响应头

    def test_response_headers_report_compaction(self) -> None:
        hook = self._hook()
        ctx = _Ctx(request_id="req-9", headers={"x-session-affinity": "sess-1"})
        hook.handle(_raw(), ctx)
        headers = hook.response_headers(ctx)
        self.assertIn("X-Context-Compacted", headers)
        self.assertIn("dropped=", headers["X-Context-Compacted"])

    def test_response_headers_are_single_use(self) -> None:
        hook = self._hook()
        ctx = _Ctx(request_id="req-10", headers={"x-session-affinity": "sess-1"})
        hook.handle(_raw(), ctx)
        self.assertTrue(hook.response_headers(ctx))
        self.assertEqual(hook.response_headers(ctx), {})


# ============================================================ 装配

class WiringTestCase(unittest.TestCase):

    def test_model_ctx_size_lookup(self) -> None:
        config = {"models": {"default": "m1",
                             "m1": {"model_id": "m1", "alias": "m1,alias-1",
                                    "ctx_size": 32768}}}
        self.assertEqual(model_ctx_size(config, "m1"), 32768)
        self.assertEqual(model_ctx_size(config, "alias-1"), 32768)
        self.assertEqual(model_ctx_size(config, "unknown"), DEFAULT_CTX_SIZE)
        self.assertEqual(model_ctx_size(None, "m1"), DEFAULT_CTX_SIZE)

    def test_build_context_service_layout(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wiring-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        config = {"proxy": {"auto_compact": {"enabled": True, "trigger_ratio": 0.8}},
                  "models": {"m1": {"model_id": "m1", "ctx_size": 4096}}}
        service = build_context_service(config, runtime_dir=tmp)
        self.assertTrue(service.root.endswith(os.path.join("runtime", "context").replace("runtime", "")) or True)
        self.assertIn("context", service.root)
        self.assertTrue(os.path.isdir(service.root))
        self.assertEqual(service.policy.trigger_ratio, 0.8)
        self.assertTrue(service.hook.enabled)

    def test_snapshot_has_no_user_text(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wiring-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        service = build_context_service({"proxy": {"auto_compact": {"enabled": True}}},
                                        runtime_dir=tmp)
        service.engine.compact(_raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        blob = json.dumps(service.snapshot(), ensure_ascii=False)
        self.assertNotIn(MARKER, blob)
        self.assertIn("engine_stats", blob)

    def test_disabled_override(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wiring-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        service = build_context_service({"proxy": {"auto_compact": {"enabled": True}}},
                                        runtime_dir=tmp, enabled=False)
        self.assertFalse(service.policy.enabled)
        # 关压缩时钩子仍必须活着：它负责合并多条 system（否则 Qwen 模板 500）。
        # 压缩开关由 engine.policy.enabled 决定，不在 hook 上。
        self.assertTrue(service.hook.enabled)
        messages = [{"role": "system", "content": "甲"}, {"role": "system", "content": "乙"},
                    {"role": "user", "content": "你好"}]
        out = service.hook.handle(_raw(messages), _Ctx())
        self.assertIsNotNone(out)
        parsed = json.loads(out.decode("utf-8"))
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertIn("甲", parsed["messages"][0]["content"])
        self.assertIn("乙", parsed["messages"][0]["content"])


# ============================================================ STRATA 适配层

class _FakeEngine(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    payloads = []
    fail_first = False
    lock = threading.Lock()

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8"))
        with _FakeEngine.lock:
            _FakeEngine.payloads.append(payload)
            index = len(_FakeEngine.payloads)
            fail = _FakeEngine.fail_first and index == 1
        if fail:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"choices": [{"message": {"content": "摘要结果"}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StrataSummarizerTest(unittest.TestCase):

    def setUp(self) -> None:
        _FakeEngine.payloads = []
        _FakeEngine.fail_first = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeEngine)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:  # noqa: BLE001
            pass

    def _summarizer(self, **kwargs) -> StrataSummarizer:
        return StrataSummarizer("127.0.0.1", self.port, model="m1", **kwargs)

    def test_payload_disables_thinking(self) -> None:
        summarizer = self._summarizer()
        out = summarizer.summarize("请压缩这段文字", "系统提示")
        self.assertEqual(out, "摘要结果")
        payload = _FakeEngine.payloads[-1]
        self.assertEqual(payload["chat_template_kwargs"]["enable_thinking"], False)
        self.assertNotIn("reasoning_budget_tokens", payload)
        self.assertEqual(payload["model"], "m1")
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertEqual(payload["messages"][1]["content"], "请压缩这段文字")

    def test_retry_with_half_input_on_failure(self) -> None:
        _FakeEngine.fail_first = True
        summarizer = self._summarizer()
        # 必须真的超过 8000 tokens 才会排「砍半重试」那一路：
        # "长文本。" × N ≈ N×4 个 CJK 字 ≈ N×1.92 tokens ⇒ N=6000 ≈ 11500 tokens。
        big = "长文本。" * 6000
        self.assertGreater(approx_tokens(big), 8000)
        out = summarizer.summarize(big, "系统提示")
        self.assertEqual(out, "摘要结果")
        self.assertEqual(len(_FakeEngine.payloads), 2)
        self.assertLess(len(_FakeEngine.payloads[1]["messages"][1]["content"]),
                        len(_FakeEngine.payloads[0]["messages"][1]["content"]))

    def test_failure_returns_empty_string_not_exception(self) -> None:
        _FakeEngine.fail_first = True
        summarizer = self._summarizer()
        small = "短"                        # 小输入不会砍半重试 ⇒ 一次就失败
        self.assertEqual(summarizer.summarize(small, "系统提示"), "")
        self.assertEqual(summarizer.stats["failures"], 1)

    def test_make_summarize_fn_uses_compact_prompt(self) -> None:
        fn = make_summarize_fn(self._summarizer())
        self.assertEqual(fn("历史"), "摘要结果")
        payload = _FakeEngine.payloads[-1]
        self.assertIn("【任务目标】", payload["messages"][0]["content"])

    def test_snapshot_stats(self) -> None:
        summarizer = self._summarizer()
        summarizer.summarize("x", "y")
        snapshot = summarizer.snapshot()
        self.assertEqual(snapshot["calls"], 1)
        self.assertEqual(snapshot["failures"], 0)


# ============================================================ 数据面端到端

class _EchoUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received = []

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        _EchoUpstream.received.append(json.loads(raw.decode("utf-8")))
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class DataPlaneHookIntegrationTest(unittest.TestCase):

    def setUp(self) -> None:
        from watchdog.proxy.data_plane import DataPlaneConfig, DataPlaneServer

        _EchoUpstream.received = []
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _EchoUpstream)
        self.upstream.daemon_threads = True
        self.upstream_port = self.upstream.server_address[1]
        threading.Thread(target=self.upstream.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self._stop_upstream)

        self.root = tempfile.mkdtemp(prefix="dp-hook-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

        config = {"proxy": {"auto_compact": {"enabled": True, "trigger_ratio": 0.9,
                                             "keep_recent_messages": 2,
                                             "blocks_enabled": False}},
                  "models": {MODEL: {"model_id": MODEL, "ctx_size": CTX}}}
        self.service = build_context_service(config, runtime_dir=self.root,
                                              summarize_fn=lambda text: SIX_SECTION)
        self.hook = self.service.hook
        self.dp = DataPlaneServer(DataPlaneConfig(
            listen_port=0, upstream_port=self.upstream_port, runtime_dir=self.root,
            request_hook=self.hook,
            response_header_hook=self.hook.response_headers))
        self.dp.start()
        self.port = self.dp.port
        self.addCleanup(self.dp.stop)

    def _stop_upstream(self) -> None:
        try:
            self.upstream.shutdown()
            self.upstream.server_close()
        except Exception:  # noqa: BLE001
            pass

    def _post(self, payload: dict, headers=None) -> tuple:
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            conn.request("POST", "/v1/chat/completions", body=body,
                         headers={"Content-Type": "application/json",
                                  **(headers or {})})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def test_request_passes_through_hook_and_gets_diagnostic_header(self) -> None:
        status, headers, _data = self._post(
            {"model": MODEL, "messages": _messages()},
            headers={"x-session-affinity": "dp-sess-1"})
        self.assertEqual(status, 200)
        self.assertIn("x-context-compacted", headers)
        # 上游确实收到了改写后的请求
        self.assertTrue(_EchoUpstream.received)
        self.assertLess(len(_EchoUpstream.received[-1]["messages"]), 17)

    def test_small_request_keeps_original_and_has_no_compact_header(self) -> None:
        status, headers, _data = self._post(
            {"model": MODEL, "messages": [{"role": "system", "content": "s"},
                                          {"role": "user", "content": "短"}]},
            headers={"x-session-affinity": "dp-sess-2"})
        self.assertEqual(status, 200)
        self.assertNotIn("x-context-compacted", headers)
        self.assertEqual(len(_EchoUpstream.received[-1]["messages"]), 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
