"""ADR-006 阶段 B 出口测试：顺序、幂等、重启恢复、取消、backpressure。

运行：python -m unittest watchdog.tests.test_commands -v
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.control.commands import (  # noqa: E402
    CommandDispatcher,
    CommandError,
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_RUNNING,
    STATUS_UNKNOWN,
    domain_of,
)


class _FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class CommandProtocolTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wd-cmd-")
        self.clock = _FakeClock()
        self.dp = CommandDispatcher(self.dir, instance_id="i1", clock=self.clock)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---------------------------------------------------------------- 顺序

    def test_same_domain_serial_ordering(self):
        a = self.dp.submit("model.start", "strata")
        b = self.dp.submit("model.stop", "strata")
        c = self.dp.submit("model.start", "strata")
        # 严格按提交顺序出队
        self.assertEqual(self.dp.next_ready("model:strata")["request_id"], a["request_id"])
        self.dp.mark_running(a["request_id"])
        # RUNNING 占用域 -> 后续全阻塞（不允许后发抢占）
        self.assertIsNone(self.dp.next_ready("model:strata"))
        self.assertRaises(CommandError, self.dp.mark_running, b["request_id"])
        self.dp.complete(a["request_id"], {"ok": True})
        self.assertEqual(self.dp.next_ready("model:strata")["request_id"], b["request_id"])
        self.dp.mark_running(b["request_id"])
        self.dp.complete(b["request_id"])
        self.assertEqual(self.dp.next_ready("model:strata")["request_id"], c["request_id"])

    def test_different_domains_independent(self):
        x = self.dp.submit("model.start", "strata")
        y = self.dp.submit("engine.stop", "llama")
        self.dp.mark_running(x["request_id"])
        self.assertEqual(self.dp.next_ready("engine:llama")["request_id"], y["request_id"])

    # ---------------------------------------------------------------- 幂等

    def test_idempotent_submit_single_record(self):
        r1 = self.dp.submit("engine.start", "strata", idempotency_key="k1")
        r2 = self.dp.submit("engine.start", "strata", idempotency_key="k1")
        self.assertEqual(r1["request_id"], r2["request_id"])
        self.assertEqual(len(self.dp.all_records()), 1)
        # 新实例（模拟进程重建、缓存丢失）仍能去重：磁盘扫描
        dp2 = CommandDispatcher(self.dir, instance_id="i2", clock=self.clock)
        r3 = dp2.submit("engine.start", "strata", idempotency_key="k1")
        self.assertEqual(r1["request_id"], r3["request_id"])
        self.assertEqual(len(dp2.all_records()), 1)

    def test_idempotency_window_expiry(self):
        r1 = self.dp.submit("engine.start", "strata", idempotency_key="k1")
        self.clock.advance(61)  # 超过 60s 窗口
        r2 = self.dp.submit("engine.start", "strata", idempotency_key="k1")
        self.assertNotEqual(r1["request_id"], r2["request_id"])

    # -------------------------------------------------------- 状态单调性

    def test_no_backward_transition(self):
        r = self.dp.submit("model.start", "strata")
        self.dp.mark_running(r["request_id"])
        self.dp.complete(r["request_id"], {"res": 1})
        # 已完成 -> 倒退迁移禁止（BAD_TRANSITION）
        for action in (
            lambda: self.dp.mark_running(r["request_id"]),
            lambda: self.dp.fail(r["request_id"], "x"),
        ):
            with self.assertRaises(CommandError) as cm:
                action()
            self.assertEqual(cm.exception.code, "BAD_TRANSITION")
        # 终态上取消属于取消三态的幂等返回，不抛错、不改状态
        self.assertEqual(self.dp.cancel(r["request_id"]), f"already_terminal:{STATUS_COMPLETED}")
        got = self.dp.get(r["request_id"])
        self.assertEqual(got["status"], STATUS_COMPLETED)
        self.assertEqual(got["result"], {"res": 1})

    def test_terminal_record_immutable_on_disk(self):
        r = self.dp.submit("model.start", "strata")
        self.dp.mark_running(r["request_id"])
        self.dp.complete(r["request_id"])
        reloaded = CommandDispatcher(self.dir, instance_id="i9").get(r["request_id"])
        self.assertEqual(reloaded["status"], STATUS_COMPLETED)
        self.assertEqual(len(reloaded["history"]), 3)  # ACCEPTED/RUNNING/COMPLETED 审计链

    # ------------------------------------------------------------ 重启恢复

    def test_recover_marks_unknown_then_reconcile(self):
        r = self.dp.submit("model.start", "strata")
        self.dp.mark_running(r["request_id"])
        dp2 = CommandDispatcher(self.dir, instance_id="i2")  # 模拟重启后的新实例
        moved = dp2.recover()
        self.assertEqual([m["request_id"] for m in moved], [r["request_id"]])
        self.assertEqual(dp2.get(r["request_id"])["status"], STATUS_UNKNOWN)
        # 不盲目重发：recover 后 next_ready 不再给出该命令
        self.assertIsNone(dp2.next_ready("model:strata"))
        # 恢复器按证据落定
        dp2.reconcile(r["request_id"], STATUS_COMPLETED, result={"evidence": "model loaded"})
        self.assertEqual(dp2.get(r["request_id"])["status"], STATUS_COMPLETED)

    # ---------------------------------------------------------------- 取消

    def test_cancel_queued(self):
        r = self.dp.submit("model.start", "strata")
        self.assertEqual(self.dp.cancel(r["request_id"]), "cancelled_queued")
        self.assertEqual(self.dp.get(r["request_id"])["status"], STATUS_CANCELLED)
        self.assertIsNone(self.dp.next_ready("model:strata"))

    def test_cancel_running_requires_executor_confirm(self):
        r = self.dp.submit("model.start", "strata")
        self.dp.mark_running(r["request_id"])
        self.assertEqual(self.dp.cancel(r["request_id"]), "cancel_requested")
        # 未确认前仍是 RUNNING —— 取消请求不等于已确认停止
        self.assertEqual(self.dp.get(r["request_id"])["status"], STATUS_RUNNING)
        self.assertTrue(self.dp.is_cancel_requested(r["request_id"]))
        self.dp.confirm_cancel(r["request_id"])
        self.assertEqual(self.dp.get(r["request_id"])["status"], STATUS_CANCELLED)

    def test_cancel_terminal_idempotent(self):
        r = self.dp.submit("model.start", "strata")
        self.dp.mark_running(r["request_id"])
        self.dp.complete(r["request_id"])
        self.assertEqual(self.dp.cancel(r["request_id"]), f"already_terminal:{STATUS_COMPLETED}")

    # ---------------------------------------------------------------- 超时

    def test_deadline_is_caller_timeout_not_stop(self):
        r = self.dp.submit("model.start", "strata", deadline_sec=5)
        self.dp.mark_running(r["request_id"])
        self.clock.advance(10)
        self.assertTrue(self.dp.is_caller_timed_out(r["request_id"]))
        # 操作状态不受调用方超时影响
        self.assertEqual(self.dp.get(r["request_id"])["status"], STATUS_RUNNING)
        self.dp.complete(r["request_id"], {"late": True})
        self.assertEqual(self.dp.get(r["request_id"])["status"], STATUS_COMPLETED)

    # ------------------------------------------------------------ backpressure

    def test_queue_full(self):
        dp = CommandDispatcher(self.dir, instance_id="i1", clock=self.clock, max_pending=2)
        dp.submit("model.start", "a")
        dp.submit("model.start", "b")
        with self.assertRaises(CommandError) as cm:
            dp.submit("model.start", "c")
        self.assertEqual(cm.exception.code, "QUEUE_FULL")

    # ---------------------------------------------------------------- 合并

    def test_supersede_keeps_audit(self):
        old = self.dp.submit("model.start", "strata")
        new = self.dp.submit("model.start", "strata")
        self.dp.supersede(old["request_id"], new["request_id"])
        rec = self.dp.get(old["request_id"])
        self.assertEqual(rec["status"], STATUS_CANCELLED)
        self.assertEqual(rec["superseded_by"], new["request_id"])  # 合并前意图保留审计
        self.assertEqual(len(self.dp.all_records()), 2)

    # ---------------------------------------------------------------- 持久化

    def test_sequence_unique_and_files(self):
        ids = [self.dp.submit("model.start", f"t{i}")["sequence"] for i in range(5)]
        self.assertEqual(len(set(ids)), 5)
        files = [n for n in os.listdir(self.dir) if n.endswith(".json")]
        self.assertEqual(len(files), 5)
        self.assertEqual(domain_of("inference.unload", "gpu-0"), "inference:gpu-0")

    def test_fencing_token_persisted(self):
        r = self.dp.submit("model.start", "strata", fencing_token=42)
        self.assertEqual(self.dp.get(r["request_id"])["fencing_token"], 42)


if __name__ == "__main__":
    unittest.main(verbosity=2)
