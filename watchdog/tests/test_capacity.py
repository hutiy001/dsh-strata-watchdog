# -*- coding: utf-8 -*-
"""容量保护链测试（§14 / ADR-010 第 5 条 / §17.5.4 单测层）。

覆盖要点：
  - CapacityMonitor：低于水位进入冻结态 + CAPACITY_CRITICAL 事件只打一次；
    冻结态周期检查**不再重复告警**（停非关键日志）；空间恢复 →
    CAPACITY_RECOVERED + 解冻；
  - 压缩冻结闸门：engine.compact 返回 skipped=capacity_frozen，
    不开 WAL 事务，规范化照常（关压缩 ≠ 放过非法模板）；
  - 摘要缓存停写闸门：_cache_store 不落盘（内存缓存保留，读不受影响）；
  - 装配透传：build_context_service 把两个闸门传进 engine。
"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.infrastructure import EventLog  # noqa: E402
from watchdog.infrastructure.capacity import CapacityMonitor  # noqa: E402
from watchdog.context.engine import ContextEngine  # noqa: E402
from watchdog.context.policy import CompactPolicy  # noqa: E402
from watchdog.context.summarizer import Summarizer  # noqa: E402
from watchdog.app.wiring import build_context_service  # noqa: E402


def _body(messages):
    return json.dumps({"model": "m1", "messages": messages,
                       "stream": False}, ensure_ascii=False).encode("utf-8")


def _big_messages(n=12, fill=800):
    msgs = [{"role": "system", "content": "你是测试助手。"}]
    msgs.append({"role": "user", "content": "总体任务：容量保护测试。"})
    filler = "容量保护填充段。" * (fill // 6)
    for i in range(n - 2):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": "%s（%d）%s" % (role, i + 1, filler)})
    return msgs


class CapacityMonitorTest(unittest.TestCase):
    """冻结/恢复状态机 + 事件告警 + 停非关键日志。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cap-mon-")
        self.events_path = os.path.join(self.tmp, "events.jsonl")
        self.events = EventLog(self.events_path, retention_days=0)
        self.notes = []

    def monitor(self, reserve_mib):
        return CapacityMonitor([self.tmp], reserve_mib=reserve_mib,
                               event_log=self.events,
                               note=self.notes.append,
                               protect_paths=[os.path.join(self.tmp, "wal")])

    def _events_of(self, name):
        out = []
        with open(self.events_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("event") == name:
                    out.append(obj)
        return out

    def test_freeze_emits_single_critical_and_stops_chatter(self):
        # reserve 调到必然不足的量级（可用空间 + 2 GiB）
        free = free_bytes(self.tmp) if hasattr(sys.modules[__name__], "free_bytes") else None
        from watchdog.infrastructure import free_bytes as _fb
        mon = self.monitor(reserve_mib=(_fb(self.tmp) // (1 << 20)) + 2048)
        r1 = mon.check()
        self.assertFalse(r1["ok"])
        self.assertTrue(mon.frozen)
        self.assertFalse(mon.allow_compaction())
        self.assertFalse(mon.allow_summary_cache_writes())
        self.assertEqual(len(self._events_of("CAPACITY_CRITICAL")), 1)
        # 冻结态下重复检查：状态不变、事件**不再增加**（停非关键日志）
        for _ in range(3):
            r = mon.check()
            self.assertTrue(r["frozen"])
            self.assertIsNone(r["event"])
        self.assertEqual(len(self._events_of("CAPACITY_CRITICAL")), 1)
        self.assertIn("shortfall_bytes", json.dumps(self._events_of("CAPACITY_CRITICAL")[0]))
        self.assertTrue(any("CAPACITY_CRITICAL" in n or "冻结" in n for n in self.notes))

    def test_recover_emits_recovered_and_unfreezes(self):
        from watchdog.infrastructure import free_bytes as _fb
        huge = (_fb(self.tmp) // (1 << 20)) + 2048
        mon = self.monitor(reserve_mib=huge)
        mon.check()
        self.assertTrue(mon.frozen)
        # 恢复：水位降回 1 MiB（必然充足）
        mon.reserve_mib = 1
        r = mon.check()
        self.assertTrue(r["ok"])
        self.assertFalse(mon.frozen)
        self.assertEqual(r["event"], "CAPACITY_RECOVERED")
        self.assertEqual(len(self._events_of("CAPACITY_RECOVERED")), 1)
        self.assertTrue(mon.allow_compaction())

    def test_protect_paths_reported_never_deleted(self):
        mon = self.monitor(reserve_mib=(_fb_free(self.tmp) // (1 << 20)) + 2048)
        r = mon.check()
        self.assertIn(os.path.join(self.tmp, "wal"), r["protected"])
        # 保护清单里的路径仍在（capacity_guard 只报告不删除）
        self.assertTrue(os.path.isdir(self.tmp))


def _fb_free(path):
    from watchdog.infrastructure import free_bytes
    return free_bytes(path)


class EngineFrozenGateTest(unittest.TestCase):
    """压缩冻结闸门：skipped=capacity_frozen，不开事务，规范化照常。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cap-eng-")

    def _engine(self, gate):
        policy = CompactPolicy(enabled=True)
        return ContextEngine(self.tmp, policy=policy,
                             summarize_fn=lambda _t: "【任务目标】x。\n【未了请求】无。\n【硬约束】y。\n【已完成】z。\n【当前进度】w。\n【下一步】v。",
                             capacity_gate=gate)

    def test_frozen_gate_skips_transaction_and_normalizes(self):
        eng = self._engine(lambda: False)
        # 多条 system → 规范化必须照常执行（关压缩 ≠ 放过非法模板）
        messages = [{"role": "system", "content": "A"}, {"role": "system", "content": "B"}]
        messages += _big_messages()
        raw = _body(messages)
        outcome = eng.compact(raw, session_id="cap-frozen-1", model="m1", ctx_size=4000)
        self.assertFalse(outcome.committed)
        self.assertFalse(outcome.changed)
        self.assertEqual(outcome.info.get("skipped"), "capacity_frozen")
        self.assertTrue(outcome.info.get("normalized"))
        self.assertGreaterEqual(int(eng.stats.get("capacity_frozen") or 0), 1)
        # 冻结路径**不开 WAL 事务**：wal 目录无本会话记录
        wal_dir = os.path.join(self.tmp, "wal")
        self.assertEqual(list_wal_sessions(wal_dir), [])
        # body = 规范化副本（raw 在合并后被重序列化）：全部 system 合成一条
        # （merge_leading_systems 语义，test_engine 已覆盖）；冻结不改其余消息。
        body = json.loads(outcome.body.decode("utf-8"))
        sys_count = sum(1 for m in messages
                        if isinstance(m, dict) and m.get("role") == "system")
        self.assertEqual(len(body["messages"]), len(messages) - sys_count + 1)
        self.assertEqual(sum(1 for m in body["messages"] if m.get("role") == "system"), 1)

    def test_gate_exception_treated_as_allowed(self):
        eng = self._engine(lambda: (_ for _ in ()).throw(RuntimeError("gate boom")))
        messages = _big_messages()
        raw = _body(messages)
        outcome = eng.compact(raw, session_id="cap-gate-err", model="m1", ctx_size=4000)
        # 闸门故障按「允许」处理：正常走压缩路径（可能因规模小直接 skip，
        # 但绝不能出现 capacity_frozen）
        self.assertNotEqual(outcome.info.get("skipped"), "capacity_frozen")

    def test_open_gate_compacts_normally(self):
        eng = self._engine(lambda: True)
        messages = _big_messages()
        raw = _body(messages)
        outcome = eng.compact(raw, session_id="cap-open", model="m1", ctx_size=4000)
        self.assertNotEqual(outcome.info.get("skipped"), "capacity_frozen")
        self.assertEqual(int(eng.stats.get("capacity_frozen") or 0), 0)


def list_wal_sessions(wal_dir):
    if not os.path.isdir(wal_dir):
        return []
    return [n for n in os.listdir(wal_dir) if n.endswith(".jsonl")]


class SummarizerCacheGateTest(unittest.TestCase):
    """摘要缓存停写：不落盘，内存缓存保留，读取不受影响。"""

    def test_frozen_cache_not_written_to_disk(self):
        tmp = tempfile.mkdtemp(prefix="cap-cache-")
        cache_path = os.path.join(tmp, "summaries.jsonl")
        s = Summarizer(model="m1", summarize_fn=lambda _t: "摘要文本",
                       cache_path=cache_path,
                       cache_write_allowed_fn=lambda: False)
        res = s.summarize("很长很长的输入文本" * 50, use_cache=True)
        self.assertEqual(res.text, "摘要文本")
        self.assertFalse(os.path.exists(cache_path))
        self.assertGreaterEqual(int(s.stats.get("cache_write_frozen") or 0), 1)
        # 内存缓存仍可命中（method=cache）
        res2 = s.summarize("很长很长的输入文本" * 50, use_cache=True)
        self.assertEqual(res2.method, "cache")

    def test_gate_exception_allows_write(self):
        tmp = tempfile.mkdtemp(prefix="cap-cache2-")
        cache_path = os.path.join(tmp, "summaries.jsonl")
        s = Summarizer(model="m1", summarize_fn=lambda _t: "摘要文本",
                       cache_path=cache_path,
                       cache_write_allowed_fn=lambda: (_ for _ in ()).throw(RuntimeError("x")))
        s.summarize("输入" * 100, use_cache=True)
        self.assertTrue(os.path.exists(cache_path))


class WiringPassThroughTest(unittest.TestCase):
    """build_context_service 把两个闸门传进 engine。"""

    def test_gates_reach_engine(self):
        tmp = tempfile.mkdtemp(prefix="cap-wire-")
        svc = build_context_service({}, runtime_dir=tmp, enabled=True,
                                    capacity_gate=lambda: False,
                                    cache_write_allowed_fn=lambda: False)
        # 闸门已挂到 engine（非 None），且直接生效：闸门 False → compact 冻结
        self.assertIsNotNone(svc.engine._capacity_gate)
        self.assertIsNotNone(svc.engine._cache_write_allowed_fn)
        raw = _body(_big_messages())
        outcome = svc.engine.compact(raw, session_id="cap-wire-1", model="m1",
                                     ctx_size=4000)
        self.assertEqual(outcome.info.get("skipped"), "capacity_frozen")


if __name__ == "__main__":
    unittest.main()
