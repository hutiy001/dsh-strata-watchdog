"""Inference Lease 单元测试（ADR-007，规范 §9）。"""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.proxy.inference_lease import (  # noqa: E402
    CLIENT_CONNECTED,
    CLIENT_DISCONNECTED,
    CLIENT_UNKNOWN,
    SOURCE_HEALTH,
    SOURCE_PROBE,
    SOURCE_USER,
    STATE_ACTIVE,
    STATE_RELEASED,
    STATE_STALE,
    UPSTREAM_ACTIVE,
    UPSTREAM_CLOSED,
    UPSTREAM_CONFIRMED_STOPPED,
    UPSTREAM_IDLE,
    UPSTREAM_UNKNOWN,
    InferenceLeaseError,
    InferenceLeaseManager,
    LeasePolicy,
)


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += d
        return self.t


def make_manager(tmpdir, clock, instance_id="proxy-1", **policy_kw):
    pol = LeasePolicy(**policy_kw) if policy_kw else LeasePolicy(
        max_request_sec=3600.0, chunk_idle_timeout=300.0, recovery_grace_sec=600.0, heartbeat_flush_sec=15.0)
    return InferenceLeaseManager(lease_dir=os.path.join(tmpdir, "leases"), instance_id=instance_id,
                                 clock=clock, policy=pol)


class TestLeaseBasics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.clock = FakeClock(1000.0)
        self.mgr = make_manager(self.tmp, self.clock)

    def tearDown(self):
        self._tmp.cleanup()

    def lease_file(self, lease_id):
        return os.path.join(self.mgr.lease_dir, f"{lease_id}.json")

    def test_register_persists_and_snapshot_fields(self):
        lease = self.mgr.register(request_id="r1", model_key="m1", model_instance="inst-1", source_class=SOURCE_USER)
        self.assertEqual(lease.state, STATE_ACTIVE)
        self.assertEqual(lease.client_state, CLIENT_CONNECTED)
        self.assertEqual(lease.upstream_state, UPSTREAM_IDLE)
        self.assertTrue(os.path.exists(self.lease_file(lease.lease_id)))
        snap = self.mgr.snapshot()
        for k in ("schema_version", "writer_instance_id", "revision", "updated_at", "leases", "active_count"):
            self.assertIn(k, snap)
        self.assertEqual(snap["schema_version"], 2)
        self.assertEqual(snap["writer_instance_id"], "proxy-1")
        self.assertEqual(snap["active_count"], 1)
        self.assertEqual(snap["leases"][0]["request_id"], "r1")
        for f in ("request_id", "started_at", "last_activity", "client_state", "upstream_state", "model_instance"):
            self.assertIn(f, snap["leases"][0])

    def test_release_removes_file_and_is_idempotent(self):
        lease = self.mgr.register(request_id="r1", model_instance="inst-1")
        self.assertTrue(self.mgr.release(lease.lease_id, reason="completed"))
        self.assertFalse(os.path.exists(self.lease_file(lease.lease_id)))
        self.assertFalse(self.mgr.release(lease.lease_id, reason="completed"))
        d = self.mgr.get(lease.lease_id)
        self.assertEqual(d["state"], STATE_RELEASED)
        self.assertEqual(d["release_reason"], "completed")
        self.assertEqual(d["upstream_state"], UPSTREAM_CLOSED)
        self.assertEqual(self.mgr.snapshot()["active_count"], 0)
        self.assertFalse(self.mgr.has_active_user_lease())

    def test_release_unknown_lease_returns_false(self):
        self.assertFalse(self.mgr.release("nope"))

    def test_bad_source_class_rejected(self):
        with self.assertRaises(InferenceLeaseError) as cm:
            self.mgr.register(request_id="r", source_class="weird")
        self.assertEqual(cm.exception.code, "BAD_SOURCE_CLASS")

    def test_active_user_lease_blocks_unload_gate(self):
        lease = self.mgr.register(request_id="r1", model_instance="inst-1")
        gate = self.mgr.unload_gate()
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["reason"], "BUSY")
        self.assertEqual(gate["leases"][0]["request_id"], "r1")
        self.mgr.release(lease.lease_id)
        self.assertTrue(self.mgr.unload_gate()["allowed"])
        self.assertEqual(self.mgr.unload_gate()["reason"], "OK")

    def test_probe_and_health_do_not_block_and_are_counted_separately(self):
        user = self.mgr.register(request_id="u1", model_instance="inst-1")
        probe = self.mgr.register(request_id="p1", model_instance="inst-1", source_class=SOURCE_PROBE)
        health = self.mgr.register(request_id="h1", model_instance="inst-1", source_class=SOURCE_HEALTH)
        # 探测/健康不刷新用户租约的 last_activity
        self.assertEqual(self.mgr.get(user.lease_id)["last_activity"], user.started_at)
        self.mgr.set_upstream_state(probe.lease_id, UPSTREAM_ACTIVE)
        self.mgr.set_upstream_state(health.lease_id, UPSTREAM_ACTIVE)
        gate = self.mgr.unload_gate()
        self.assertEqual([l["lease_id"] for l in gate["leases"]], [user.lease_id])
        self.mgr.release(user.lease_id)
        gate = self.mgr.unload_gate()
        self.assertTrue(gate["allowed"])  # 探测/健康租约仍在进行也不阻断卸载
        snap = self.mgr.snapshot()
        self.assertEqual(snap["active_count"], 2)
        self.assertEqual(snap["blocking_count"], 0)

    def test_probe_only_never_blocks(self):
        self.mgr.register(request_id="p", source_class=SOURCE_PROBE)
        self.assertTrue(self.mgr.unload_gate()["allowed"])


class TestLeaseTiming(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.clock = FakeClock(1000.0)

    def tearDown(self):
        self._tmp.cleanup()

    def test_chunk_gap_larger_than_idle_not_misjudged_while_connected(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE)
        # SSE 思考停顿 800s（> chunk_idle 300s），客户端仍连接、未超 max_request 3600s
        self.clock.advance(800.0)
        self.assertEqual(mgr.sweep(), [])
        self.assertTrue(mgr.unload_gate()["allowed"] is False)
        self.assertEqual(mgr.get(lease.lease_id)["state"], STATE_ACTIVE)

    def test_touch_is_memory_only_and_flush_persists(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        self.clock.advance(20.0)
        mgr.touch(lease.lease_id)
        with open(os.path.join(mgr.lease_dir, f"{lease.lease_id}.json"), "r", encoding="utf-8") as f:
            import json
            on_disk = json.load(f)
        self.assertEqual(on_disk["last_activity"], 1000.0)  # touch 不落盘
        self.assertGreaterEqual(mgr.flush(), 1)  # 心跳落盘
        with open(os.path.join(mgr.lease_dir, f"{lease.lease_id}.json"), "r", encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["last_activity"], 1020.0)

    def test_touch_extends_residual_idle_protection(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        self.clock.advance(200.0)
        mgr.touch(lease.lease_id)  # last_activity = 1200 → idle deadline 1500
        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE, client_state=CLIENT_DISCONNECTED)
        self.clock.advance(250.0)  # t=1450 < 1500
        self.assertTrue(mgr.has_active_user_lease())
        self.assertEqual(mgr.sweep(), [])
        self.clock.advance(60.0)  # t=1510 > 1500，宽限 0
        self.assertEqual(mgr.sweep(), [lease.lease_id])
        self.assertEqual(mgr.get(lease.lease_id)["state"], STATE_STALE)
        # STALE 后仍有恢复宽限保护
        self.assertFalse(mgr.unload_gate()["allowed"])
        self.clock.advance(601.0)
        self.assertTrue(mgr.unload_gate()["allowed"])

    def test_max_request_cap_cannot_be_extended_by_touches(self):
        mgr = make_manager(self.tmp, self.clock, max_request_sec=100.0, chunk_idle_timeout=300.0, recovery_grace_sec=600.0)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE)
        for _ in range(3):
            self.clock.advance(50.0)
            mgr.touch(lease.lease_id)
        # t=1150 >= started(1000)+100 → 到绝对上限即 STALE，touch 不能续命
        self.assertEqual(mgr.sweep(), [lease.lease_id])
        self.assertEqual(mgr.get(lease.lease_id)["state"], STATE_STALE)
        self.assertFalse(mgr.unload_gate()["allowed"])  # 宽限内仍保护
        self.clock.advance(599.0)
        self.assertFalse(mgr.unload_gate()["allowed"])
        self.clock.advance(2.0)
        self.assertTrue(mgr.unload_gate()["allowed"])

    def test_mark_upstream_unknown_protects_until_grace_then_releases(self):
        mgr = make_manager(self.tmp, self.clock, max_request_sec=100000.0)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE)
        mgr.mark_upstream_unknown(lease.lease_id, reason="client_disconnect_during_stream")
        d = mgr.get(lease.lease_id)
        self.assertEqual(d["client_state"], CLIENT_DISCONNECTED)
        self.assertEqual(d["upstream_state"], UPSTREAM_UNKNOWN)
        self.assertAlmostEqual(d["recovery_protected_until"], 1600.0)
        self.assertFalse(mgr.unload_gate()["allowed"])
        self.clock.advance(599.0)
        self.assertFalse(mgr.unload_gate()["allowed"])
        self.clock.advance(2.0)
        # 宽限期结束：idle 保护也已过（idle deadline = 1000+300=1300）
        self.assertTrue(mgr.unload_gate()["allowed"])
        self.assertEqual(mgr.snapshot()["stats"]["unknown_upstream"], 1)

    def test_reconcile_confirmed_stopped_releases(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.mark_upstream_unknown(lease.lease_id)
        self.assertFalse(mgr.unload_gate()["allowed"])
        out = mgr.reconcile(lease.lease_id, False)
        self.assertEqual(out.state, STATE_RELEASED)
        self.assertTrue(out.confirmed_stopped)
        self.assertEqual(out.upstream_state, UPSTREAM_CONFIRMED_STOPPED)
        self.assertEqual(out.release_reason, "reconciled_stopped")
        self.assertFalse(os.path.exists(os.path.join(mgr.lease_dir, f"{lease.lease_id}.json")))
        self.assertTrue(mgr.unload_gate()["allowed"])

    def test_reconcile_still_active_extends_protection(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.mark_upstream_unknown(lease.lease_id)
        self.clock.advance(500.0)  # t=1500，原宽限到 1600
        out = mgr.reconcile(lease.lease_id, True)
        self.assertEqual(out.upstream_state, UPSTREAM_ACTIVE)
        self.assertAlmostEqual(out.recovery_protected_until, 2100.0)
        self.clock.advance(599.0)
        self.assertFalse(mgr.unload_gate()["allowed"])
        self.clock.advance(2.0)
        self.assertTrue(mgr.unload_gate()["allowed"])

    def test_reconcile_none_keeps_unknown(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        mgr.mark_upstream_unknown(lease.lease_id)
        out = mgr.reconcile(lease.lease_id, None)
        self.assertEqual(out.upstream_state, UPSTREAM_UNKNOWN)
        self.assertEqual(out.state, STATE_ACTIVE)
        self.assertFalse(mgr.unload_gate()["allowed"])

    def test_revision_monotonic_and_snapshot_revision_sums(self):
        mgr = make_manager(self.tmp, self.clock)
        lease = mgr.register(request_id="r", model_instance="inst-1")
        r1 = mgr.snapshot()["revision"]
        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE)
        r2 = mgr.snapshot()["revision"]
        mgr.touch(lease.lease_id)  # touch 不改 revision
        self.assertEqual(mgr.snapshot()["revision"], r2)
        mgr.mark_upstream_unknown(lease.lease_id)
        r3 = mgr.snapshot()["revision"]
        self.assertGreater(r3, r2)
        self.assertGreater(r2, r1)


class TestLeaseRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_recover_from_disk_enters_conservative_grace(self):
        clock = FakeClock(1000.0)
        mgr1 = make_manager(self.tmp, clock, instance_id="proxy-1")
        lease = mgr1.register(request_id="r", model_instance="inst-1")
        probe = mgr1.register(request_id="p", model_instance="inst-1", source_class=SOURCE_PROBE)
        # 进程崩溃/重启：新实例载入未释放的用户租约
        clock.advance(50.0)
        mgr2 = make_manager(self.tmp, clock, instance_id="proxy-2")
        recovered = mgr2.recover_from_disk()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].lease_id, lease.lease_id)
        d = mgr2.get(lease.lease_id)
        self.assertEqual(d["client_state"], CLIENT_UNKNOWN)
        self.assertEqual(d["upstream_state"], UPSTREAM_UNKNOWN)
        self.assertEqual(d["writer_instance_id"], "proxy-2")
        self.assertAlmostEqual(d["recovery_protected_until"], 1650.0)
        # 非用户租约不跨进程保护，文件被清理
        self.assertFalse(os.path.exists(os.path.join(mgr2.lease_dir, f"{probe.lease_id}.json")))
        gate = mgr2.unload_gate()
        self.assertFalse(gate["allowed"])  # 无法确认上游停止前不得卸载
        self.assertEqual(mgr2.snapshot()["stats"]["recovered"], 1)
        clock.advance(601.0)
        self.assertTrue(mgr2.unload_gate()["allowed"])  # 宽限期结束
        # 可进一步核对：确认上游已停止 → 释放
        mgr2.reconcile(lease.lease_id, False)
        self.assertEqual(mgr2.snapshot()["active_count"], 0)

    def test_recover_skips_released(self):
        clock = FakeClock(1000.0)
        mgr1 = make_manager(self.tmp, clock, instance_id="proxy-1")
        lease = mgr1.register(request_id="r", model_instance="inst-1")
        mgr1.release(lease.lease_id)
        mgr2 = make_manager(self.tmp, clock, instance_id="proxy-2")
        self.assertEqual(mgr2.recover_from_disk(), [])

    def test_recover_marks_old_lease_stale_but_protects_grace(self):
        clock = FakeClock(1000.0)
        mgr1 = make_manager(self.tmp, clock, instance_id="proxy-1", max_request_sec=100.0, recovery_grace_sec=600.0)
        lease = mgr1.register(request_id="r", model_instance="inst-1")
        clock.advance(500.0)  # 远超绝对上限 1100
        mgr2 = make_manager(self.tmp, clock, instance_id="proxy-2", max_request_sec=100.0, recovery_grace_sec=600.0)
        recovered = mgr2.recover_from_disk()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(mgr2.get(lease.lease_id)["state"], STATE_STALE)
        self.assertFalse(mgr2.unload_gate()["allowed"])  # 仍需宽限保护
        clock.advance(601.0)
        self.assertTrue(mgr2.unload_gate()["allowed"])

    def test_recover_ignores_corrupt_files(self):
        os.makedirs(os.path.join(self.tmp, "leases"))
        with open(os.path.join(self.tmp, "leases", "bad.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        mgr = make_manager(self.tmp, FakeClock(1000.0))
        self.assertEqual(mgr.recover_from_disk(), [])


class TestLeaseConcurrency(unittest.TestCase):
    def test_concurrent_register_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = InferenceLeaseManager(lease_dir=os.path.join(tmp, "leases"), instance_id="proxy-c",
                                        policy=LeasePolicy(recovery_grace_sec=1.0))
            errors = []

            def worker(i):
                try:
                    for j in range(10):
                        lease = mgr.register(request_id=f"r-{i}-{j}", model_instance="inst-1")
                        mgr.touch(lease.lease_id)
                        mgr.set_upstream_state(lease.lease_id, UPSTREAM_ACTIVE)
                        mgr.release(lease.lease_id)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
                self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(mgr.snapshot()["active_count"], 0)
            self.assertEqual(os.listdir(mgr.lease_dir), [])

    def test_has_active_user_lease_distinguishes_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = make_manager(tmp, FakeClock(1000.0))
            mgr.register(request_id="p", source_class=SOURCE_PROBE)
            self.assertFalse(mgr.has_active_user_lease())
            mgr.register(request_id="u", source_class=SOURCE_USER)
            self.assertTrue(mgr.has_active_user_lease())


if __name__ == "__main__":
    unittest.main()
