"""阶段 D 测试：GPU Resource Coordinator（规范 §6）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.resources.gpu_coordinator import (  # noqa: E402
    GpuCoordinatorError,
    GpuResourceCoordinator,
    identity_is_alive,
    make_process_identity_dict,
    SCHEMA_VERSION,
)
from watchdog.lifecycle.process import process_identity  # noqa: E402


def _live_identity() -> dict:
    ident = process_identity(os.getpid())
    assert ident is not None
    return make_process_identity_dict(ident)


def _dead_identity() -> dict:
    return {"pid": 4_000_001, "creation_time": 1, "executable_path": "C:/nonexistent.exe",
            "cmdline_digest": ""}


class _Clock:
    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


def _coord(tmp: str, name: str, clock, free_sampler=None, probe=None, reserve: int = 1024) -> GpuResourceCoordinator:
    return GpuResourceCoordinator(
        group="gpu-group-0",
        state_dir=tmp,
        owner_id=f"owner-{name}",
        instance_id=f"watchdog-{name}",
        clock=clock,
        vram_free_sampler=free_sampler if free_sampler is not None else (lambda: 8192),
        peak_reserve_mib=reserve,
        lease_ttl_sec=60.0,
        available_probe=probe,
    )


class GpuCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = self._td.name
        self.clock = _Clock()

    def tearDown(self):
        self._td.cleanup()

    # ---- 1. 授予 + fencing token 单调
    def test_grant_and_monotonic_fence(self):
        a = _coord(self.tmp, "A", self.clock)
        r1 = a.acquire("qwen-model", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r1["granted"])
        lease = r1["lease"]
        self.assertEqual(lease["fencing_token"], 1)
        self.assertEqual(lease["lease_generation"], 1)
        self.assertEqual(lease["schema_version"], SCHEMA_VERSION)
        self.assertEqual(lease["resource_group"], "gpu-group-0")
        for k in ("owner_id", "model_key", "acquired_at", "heartbeat_at", "expires_at", "process_identity", "state"):
            self.assertIn(k, lease)
        self.assertEqual(a.status()["lease"]["state"], "ACTIVE")
        self.assertTrue(a.status()["lease_active"])

        rel = a.release(lease["fencing_token"], verify_process_exited=True)
        self.assertTrue(rel["released"])
        self.assertEqual(rel["lease"]["state"], "RELEASED")

        b = _coord(self.tmp, "B", self.clock)
        r2 = b.acquire("qwen-model", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r2["granted"])
        self.assertEqual(r2["lease"]["fencing_token"], 2)
        self.assertEqual(r2["lease"]["lease_generation"], 2)
        self.assertEqual(b.status()["fence_counter"], 2)

    # ---- 2. BUSY + 队列优先级与按序授予
    def test_busy_and_queue_priority(self):
        a = _coord(self.tmp, "A", self.clock)
        ra = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(ra["granted"])
        token_a = ra["lease"]["fencing_token"]

        b = _coord(self.tmp, "B", self.clock)
        self.clock.advance(1)
        rb = b.acquire("m2", _dead_identity(), required_peak_mib=2048, priority=1)
        self.assertFalse(rb["granted"])
        self.assertEqual(rb["reason"], "BUSY")
        self.assertEqual(rb["queue_position"], 0)
        self.assertEqual(rb["holder"]["owner_id"], "owner-A")
        self.assertEqual(rb["holder"]["fencing_token"], token_a)

        c = _coord(self.tmp, "C", self.clock)
        self.clock.advance(1)
        rc = c.acquire("m3", _dead_identity(), required_peak_mib=2048, priority=5)
        self.assertEqual(rc["reason"], "BUSY")
        self.assertEqual(rc["queue_position"], 0)  # 高优先级插到前面
        self.assertEqual(a.next_candidate()["owner_id"], "owner-C")
        self.assertEqual([w["owner_id"] for w in a.queued()], ["owner-C", "owner-B"])

        a.release(token_a, verify_process_exited=True)
        rc2 = c.acquire("m3", _dead_identity(), required_peak_mib=2048, priority=5)
        self.assertTrue(rc2["granted"])
        token_c = rc2["lease"]["fencing_token"]
        self.assertEqual(token_c, token_a + 1)
        # C 已出队；下一个候选是 B
        self.assertEqual(a.next_candidate()["owner_id"], "owner-B")
        c.release(token_c, verify_process_exited=True)
        rb2 = b.acquire("m2", _dead_identity(), required_peak_mib=2048, priority=1)
        self.assertTrue(rb2["granted"])
        self.assertEqual(rb2["lease"]["fencing_token"], token_c + 1)
        self.assertIsNone(a.next_candidate())

    # ---- 3. fencing token 过期/被取代后旧持有者全部被拒
    def test_stale_token_rejected_after_revocation(self):
        a = _coord(self.tmp, "A", self.clock)
        ra = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        tok1 = ra["lease"]["fencing_token"]
        # 正常 renew
        ren = a.renew(tok1)
        self.assertTrue(ren["renewed"])
        self.assertTrue(a.verify_token(tok1))
        a.require_valid_token(tok1)  # 不抛

        a.release(tok1, verify_process_exited=True)
        # RELEASED 状态下 token 仍在记录里但已不再有效 → LEASE_NOT_ACTIVE
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.renew(tok1)
        self.assertEqual(ctx.exception.code, "LEASE_NOT_ACTIVE")
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.release(tok1)
        self.assertEqual(ctx.exception.code, "LEASE_NOT_ACTIVE")
        self.assertFalse(a.verify_token(tok1))
        with self.assertRaises(GpuCoordinatorError):
            a.require_valid_token(tok1)

        # 新持有者 B 拿到 token2；A 用旧 token1 被拒，B 可续约
        b = _coord(self.tmp, "B", self.clock)
        rb = b.acquire("m2", _dead_identity(), required_peak_mib=2048)
        tok2 = rb["lease"]["fencing_token"]
        self.assertEqual(tok2, tok1 + 1)
        self.assertFalse(a.verify_token(tok1))
        self.assertTrue(b.verify_token(tok2))
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.release(tok1)
        self.assertEqual(ctx.exception.code, "STALE_TOKEN")
        # owner 不匹配也拒绝
        with self.assertRaises(GpuCoordinatorError):
            a.renew(tok2, owner_id="owner-A")
        # 过期后 renew 被拒 LEASE_NOT_ACTIVE（token 仍匹配但租约不再有效）
        self.clock.advance(61)
        with self.assertRaises(GpuCoordinatorError) as ctx:
            b.renew(tok2)
        self.assertEqual(ctx.exception.code, "LEASE_NOT_ACTIVE")
        # B 的租约过期（旧进程假死）后，新持有者 C 可重新申请拿到 token3
        c = _coord(self.tmp, "C", self.clock)
        r = c.acquire("m3", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r["granted"])
        tok3 = r["lease"]["fencing_token"]
        self.assertEqual(tok3, tok2 + 1)
        # 旧持有者对已被取代的 token 一切操作均被拒
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.renew(tok1)
        self.assertEqual(ctx.exception.code, "STALE_TOKEN")
        with self.assertRaises(GpuCoordinatorError) as ctx:
            b.release(tok2)
        self.assertEqual(ctx.exception.code, "STALE_TOKEN")
        self.assertFalse(b.verify_token(tok2))
        self.assertTrue(c.verify_token(tok3))

    # ---- 4. 租约过期 ≠ GPU 已释放：旧进程仍存活 → QUARANTINE
    def test_expired_lease_live_process_quarantines(self):
        live = _live_identity()
        a = _coord(self.tmp, "A", self.clock)
        ra = a.acquire("m1", live, required_peak_mib=2048)
        self.assertTrue(ra["granted"])
        self.clock.advance(120)  # 超过 60s TTL

        b = _coord(self.tmp, "B", self.clock)
        rb = b.acquire("m2", _dead_identity(), required_peak_mib=2048)
        self.assertFalse(rb["granted"])
        self.assertEqual(rb["reason"], "QUARANTINE")
        st = b.status()
        self.assertEqual(st["lease"]["state"], "QUARANTINE")
        self.assertFalse(st["lease_active"])
        self.assertFalse(st["lease_expired"])  # 已转入隔离态，不再按"到期"处理
        # 已转入隔离态的租约，旧持有者也不能擅自 release（须经 reconcile）
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.release(ra["lease"]["fencing_token"], verify_process_exited=True)
        self.assertEqual(ctx.exception.code, "LEASE_NOT_ACTIVE")

    # ---- 5. 过期且旧进程确已退出 → 允许新申请
    def test_expired_lease_dead_process_allows_regrant(self):
        a = _coord(self.tmp, "A", self.clock)
        ra = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        tok1 = ra["lease"]["fencing_token"]
        self.clock.advance(61)
        self.assertFalse(identity_is_alive(ra["lease"]["process_identity"]))

        b = _coord(self.tmp, "B", self.clock)
        rb = b.acquire("m2", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(rb["granted"])
        self.assertEqual(rb["lease"]["fencing_token"], tok1 + 1)
        self.assertEqual(rb["lease"]["state"], "ACTIVE")
        # 过期后再用旧 token 续约被拒
        with self.assertRaises(GpuCoordinatorError) as ctx:
            a.renew(tok1)
        self.assertEqual(ctx.exception.code, "STALE_TOKEN")

    def test_identity_double_check(self):
        live = _live_identity()
        self.assertTrue(identity_is_alive(live))
        wrong_ct = dict(live)
        wrong_ct["creation_time"] = int(live["creation_time"]) + 12345
        self.assertFalse(identity_is_alive(wrong_ct))
        self.assertFalse(identity_is_alive(_dead_identity()))
        self.assertFalse(identity_is_alive({}))
        self.assertFalse(identity_is_alive(None))

    def test_reap_marks_quarantine_for_live_expired(self):
        live = _live_identity()
        a = _coord(self.tmp, "A", self.clock)
        a.acquire("m1", live, required_peak_mib=2048)
        self.clock.advance(61)
        r = a.reap_expired()
        self.assertTrue(r["reaped"])
        self.assertTrue(r["process_alive"])
        self.assertEqual(r["state"], "QUARANTINE")
        # 已隔离后再 reap 不再动作（state != ACTIVE 不算 expired）
        self.assertFalse(a.reap_expired()["reaped"])

    # ---- 6. 准入控制（保守策略）
    def test_admission_denials_and_conservative_unknown(self):
        free = {"value": None}
        a = _coord(self.tmp, "A", self.clock, free_sampler=lambda: free["value"], reserve=1024)
        # 峰值未声明 → 拒绝
        r = a.acquire("m1", _dead_identity(), required_peak_mib=None)
        self.assertEqual((r["granted"], r["reason"]), (False, "PEAK_UNDECLARED"))
        r = a.acquire("m1", _dead_identity(), required_peak_mib=0)
        self.assertEqual((r["granted"], r["reason"]), (False, "PEAK_UNDECLARED"))
        # 遥测缺失 → 拒绝（无故障放行旁路）
        r = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertEqual((r["granted"], r["reason"]), (False, "VRAM_UNKNOWN"))
        self.assertEqual(a.status()["fence_counter"], 0)  # 未授予不消耗 token
        # 显存不足（需 2048 + 预留 1024 = 3072）
        free["value"] = 3071
        r = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertEqual((r["granted"], r["reason"]), (False, "INSUFFICIENT_VRAM"))
        self.assertEqual(r["detail"], {"free_mib": 3071, "needed_mib": 3072})
        # 恰好足够 → 授予
        free["value"] = 3072
        r = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r["granted"])
        self.assertEqual(a.status()["fence_counter"], 1)
        # override 显存参数生效
        b = _coord(self.tmp, "B", self.clock)
        b.release(1, "owner-A", verify_process_exited=True)
        r2 = b.acquire("m2", _dead_identity(), required_peak_mib=2048, vram_free_mib_override=10000)
        self.assertTrue(r2["granted"])

    # ---- 7. 协调器不可用 → 禁止新启动/切换，已有租约维持
    def test_unavailable_coordinator_denies_new_grants(self):
        ok = {"value": True}
        a = _coord(self.tmp, "A", self.clock, probe=lambda: ok["value"])
        ra = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(ra["granted"])
        ok["value"] = False
        self.assertFalse(a.healthy())
        r = a.acquire("m1", _dead_identity(), required_peak_mib=2048)  # 同持有者也不放行新租约
        self.assertEqual((r["granted"], r["reason"]), (False, "COORDINATOR_UNAVAILABLE"))
        b = _coord(self.tmp, "B", self.clock, probe=lambda: ok["value"])
        rb = b.acquire("m2", _dead_identity(), required_peak_mib=2048)
        self.assertEqual((rb["granted"], rb["reason"]), (False, "COORDINATOR_UNAVAILABLE"))
        st = b.status()
        self.assertFalse(st["coordinator_available"])
        self.assertTrue(st["lease_active"])  # 已运行推理可继续
        self.assertEqual(st["lease"]["fencing_token"], 1)
        # 恢复后可用
        ok["value"] = True
        self.assertTrue(b.healthy())

    # ---- 8. 重启/崩溃恢复：新实例无本地缓存，必须重新申请，fence 持久
    def test_restart_requires_reacquire_and_fence_persists(self):
        a = _coord(self.tmp, "A", self.clock)
        tok1 = a.acquire("m1", _dead_identity(), required_peak_mib=2048)["lease"]["fencing_token"]
        # 重启：同一 owner_id（同一配置）但新 instance_id（新进程）→ 不得凭旧缓存续约
        a_restarted = GpuResourceCoordinator(
            group="gpu-group-0", state_dir=self.tmp, owner_id="owner-A",
            instance_id="watchdog-A-restarted", clock=self.clock,
            vram_free_sampler=lambda: 8192, lease_ttl_sec=60.0)
        self.assertIsNone(a_restarted._local_token_cache)
        r = a_restarted.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertFalse(r["granted"])
        self.assertEqual(r["reason"], "BUSY")
        # 旧持有者释放后，新实例重新申请拿到递增的 token
        a.release(tok1, verify_process_exited=True)
        r2 = a_restarted.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r2["granted"])
        self.assertEqual(r2["lease"]["fencing_token"], tok1 + 1)
        # 磁盘上的 fence.ctr 持久存在
        with open(os.path.join(self.tmp, "fence.ctr"), "r", encoding="utf-8") as f:
            self.assertEqual(int(f.read().strip()), 2)

    # ---- 9. 幂等：同实例同模型重复申请 = 续约
    def test_idempotent_acquire_same_instance(self):
        a = _coord(self.tmp, "A", self.clock)
        r1 = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        tok = r1["lease"]["fencing_token"]
        self.clock.advance(5)
        r2 = a.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r2["granted"])
        self.assertTrue(r2.get("renewed"))
        self.assertEqual(r2["lease"]["fencing_token"], tok)
        self.assertEqual(r2["lease"]["expires_at"], 1005.0 + 60.0)
        self.assertEqual(a.status()["fence_counter"], 1)
        # 同 owner 换模型 → 不是幂等续约，判 BUSY
        r3 = a.acquire("m2", _dead_identity(), required_peak_mib=2048)
        self.assertFalse(r3["granted"])
        self.assertEqual(r3["reason"], "BUSY")

    # ---- 10. 多线程并发申请：恰好一个成功
    def test_multithreaded_acquire_single_winner(self):
        results = {}
        barrier = threading.Barrier(2)

        def worker(name: str):
            c = _coord(self.tmp, name, self.clock)
            barrier.wait(timeout=10)
            results[name] = c.acquire("m1", _dead_identity(), required_peak_mib=2048)

        t1 = threading.Thread(target=worker, args=("T1",))
        t2 = threading.Thread(target=worker, args=("T2",))
        t1.start(); t2.start(); t1.join(20); t2.join(20)
        granted = [n for n, r in results.items() if r["granted"]]
        self.assertEqual(len(granted), 1, results)
        busy = [n for n, r in results.items() if not r["granted"]]
        self.assertEqual(results[busy[0]]["reason"], "BUSY")
        st = GpuResourceCoordinator(group="gpu-group-0", state_dir=self.tmp, owner_id="x",
                                    instance_id="x", clock=self.clock).status()
        self.assertEqual(st["fence_counter"], 1)
        # 赢家释放后，输家可重新申请
        winner = _coord(self.tmp, granted[0], self.clock)
        loser = _coord(self.tmp, busy[0], self.clock)
        tok = results[granted[0]]["lease"]["fencing_token"]
        winner.release(tok, verify_process_exited=True)
        r = loser.acquire("m1", _dead_identity(), required_peak_mib=2048)
        self.assertTrue(r["granted"])
        self.assertEqual(r["lease"]["fencing_token"], 2)

    # ---- 11. status 契约与跨账户拓扑标记
    def test_status_schema_and_topology(self):
        a = _coord(self.tmp, "A", self.clock)
        st = a.status()
        self.assertEqual(st["schema_version"], SCHEMA_VERSION)
        self.assertEqual(st["group"], "gpu-group-0")
        self.assertEqual(st["cross_session_topology"], "NOT_SUPPORTED_UNTESTED")
        self.assertTrue(st["coordinator_available"])
        self.assertIsNone(st["lease"])
        self.assertFalse(st["lease_active"])
        for k in ("fence_counter", "waiters", "writer_instance_id", "updated_at"):
            self.assertIn(k, st)

    # ---- 12. Windows 并发 replace 语义回归（真实缺陷回归锁）
    # Windows 上两个线程并发对同一目标路径 os.replace 时，落败方抛
    # PermissionError [WinError 5]（目标正被独占）。曾导致构造期种子写入
    # 抛出 → 线程异常被吞 → 两个协调器都没拿到租约 → 断言 0 != 1。
    # 修复：_atomic_write / _atomic_write_text 对 PermissionError 做有限次退避重试。
    def test_atomic_write_survives_concurrent_replace(self):
        from watchdog.resources import gpu_coordinator as gc

        path = os.path.join(self.tmp, "concurrent.json")
        errors = []
        barrier = threading.Barrier(4)

        def writer(i: int):
            try:
                barrier.wait(timeout=10)
                for _ in range(40):
                    gc._atomic_write(path, {"writer": i})
            except BaseException as exc:  # noqa: BLE001
                errors.append((i, type(exc).__name__, str(exc)[:160]))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [], f"并发原子写不应抛错: {errors}")
        with open(path, "r", encoding="utf-8") as f:
            self.assertIn("writer", json.load(f))

    def test_atomic_write_text_survives_concurrent_replace(self):
        from watchdog.resources import gpu_coordinator as gc

        path = os.path.join(self.tmp, "fence.ctr")
        errors = []
        barrier = threading.Barrier(4)

        def writer(i: int):
            try:
                barrier.wait(timeout=10)
                for _ in range(40):
                    gc._atomic_write_text(path, str(i))
            except BaseException as exc:  # noqa: BLE001
                errors.append((i, type(exc).__name__, str(exc)[:160]))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [], f"并发原子写不应抛错: {errors}")
        with open(path, "r", encoding="utf-8") as f:
            self.assertIn(f.read().strip(), {"0", "1", "2", "3"})

    def test_concurrent_coordinator_construction_grants_exactly_one(self):
        """构造期种子写入同样走原子写：并发构造不得让两个协调器都拿不到租约。"""
        results = {}
        errors = []
        barrier = threading.Barrier(2)

        def worker(name: str):
            try:
                c = _coord(self.tmp, name, self.clock)
                barrier.wait(timeout=10)
                results[name] = c.acquire("m1", _dead_identity(), required_peak_mib=2048)
            except BaseException as exc:  # noqa: BLE001
                errors.append((name, type(exc).__name__, str(exc)[:160]))

        t1 = threading.Thread(target=worker, args=("T1",))
        t2 = threading.Thread(target=worker, args=("T2",))
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        self.assertEqual(errors, [], f"并发构造不应抛错: {errors}")
        granted = [n for n, r in results.items() if r.get("granted")]
        self.assertEqual(len(granted), 1, f"应恰好一个成功: {results}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
