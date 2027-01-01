"""阶段 C 出口测试：双 FSM、证据门禁、健康聚合、Job Object 进程管理。

运行：python -m unittest watchdog.tests.test_lifecycle -v
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.lifecycle.fsm import (  # noqa: E402
    LifecycleMachine,
    ModelState,
    ServerState,
    TransitionError,
    aggregate_health,
    evaluate_probe_evidence,
    evaluate_resident_evidence,
    contracts,
)
from watchdog.lifecycle.manager import LifecycleError, LifecycleService  # noqa: E402
from watchdog.lifecycle.process import (  # noqa: E402
    IS_WINDOWS,
    JobObject,
    ProcessIdentity,
    ProcessManager,
    cmdline_digest,
    process_identity,
    stop_confirmation,
    verify_identity,
)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def _svc(status, server_ok=True, lease=lambda k: True, active=lambda: False, clock=None, server_ok_ref=None):
    clock = clock or _Clock()
    m = LifecycleMachine(instance_id="lc1", clock=clock)
    svc = LifecycleService(
        m,
        server_probe=lambda: {"ok": (server_ok_ref() if server_ok_ref else server_ok)},
        model_status_probe=lambda: status(),
        lease_valid=lease,
        has_active_inference_lease=active,
        sleep=clock.advance,
        clock=clock,
    )
    return m, svc, clock


class DualFSMTest(unittest.TestCase):
    def test_server_fsm_happy(self):
        m, svc, _ = _svc(lambda: {"resident": False})
        self.assertEqual(m.server.state, ServerState.STOPPED.value)
        self.assertEqual(svc.start_server(), ServerState.SERVER_READY.value)
        # Server READY ≠ 模型驻留
        self.assertFalse(m.model_is_resident())
        snap = m.snapshot()
        for k in ("schema_version", "revision", "writer_instance_id", "updated_at"):
            pass
        self.assertEqual(m.server.schema_version, 2)
        self.assertGreater(m.server.revision, 0)
        self.assertEqual(m.server.writer_instance_id, "lc1")
        self.assertGreater(m.server.updated_at, 0)
        self.assertEqual(svc.stop_server(), ServerState.STOPPED.value)

    def test_server_start_failure(self):
        m, svc, clock = _svc(lambda: {}, server_ok=False)
        with self.assertRaises(LifecycleError) as cm:
            svc.start_server(timeout_sec=1.0)
        self.assertEqual(cm.exception.code, "SERVER_START_TIMEOUT")
        self.assertEqual(m.server.state, ServerState.FAILED.value)
        # FAILED 可从 recover → RECOVERING → STARTING
        m.server_fire("recover")
        self.assertEqual(m.server.state, ServerState.RECOVERING.value)
        m.server_fire("start")
        self.assertEqual(m.server.state, ServerState.STARTING.value)

    def test_server_fsm_stop(self):
        m, svc, _ = _svc(lambda: {"resident": False})
        svc.start_server()
        svc.stop_server()
        self.assertEqual(m.server.state, ServerState.STOPPED.value)
        self.assertEqual([h["state"] for h in m.server.history],
                         ["STARTING", "SERVER_READY", "STOPPING", "STOPPED"])

    def test_model_fsm_happy(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "m1"})
        svc.start_server()
        self.assertEqual(svc.load_model("m1"), ModelState.RESIDENT.value)
        self.assertIsNotNone(m.model.model_instance)
        self.assertIsNotNone(m.model.load_timestamp)
        # RESIDENT ≠ INFERENCE_READY
        self.assertEqual(m.model.state, ModelState.RESIDENT.value)
        self.assertEqual(svc.ensure_inference_ready(lambda: {"ok": True, "tokens": 1}),
                         ModelState.INFERENCE_READY.value)

    def test_resident_requires_identity_evidence(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "wrong-model"})
        svc.start_server()
        with self.assertRaises(LifecycleError) as cm:
            svc.load_model("m1", timeout_sec=1.0)
        self.assertEqual(cm.exception.code, "RESIDENT_EVIDENCE_FAILED")
        self.assertEqual(m.model.state, ModelState.UNKNOWN.value)  # 不得报 READY
        self.assertIsNone(m.model.model_instance)

    def test_resident_field_missing_is_unknown(self):
        m, svc, _ = _svc(lambda: {})
        svc.start_server()
        with self.assertRaises(LifecycleError):
            svc.load_model("m1", timeout_sec=1.0)
        self.assertEqual(m.model.state, ModelState.UNKNOWN.value)
        ev = evaluate_resident_evidence({}, "m1")
        self.assertFalse(ev.ok)
        self.assertEqual(ev.failure, "resident_field_missing")

    def test_resident_is_not_inference_ready(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "m1"})
        svc.start_server()
        svc.load_model("m1")
        with self.assertRaises(LifecycleError) as cm:
            svc.ensure_inference_ready(lambda: {"ok": False, "tokens": 0})
        self.assertEqual(cm.exception.code, "PROBE_FAILED")
        # 探针失败不得报 READY；驻留事实保留
        self.assertEqual(m.model.state, ModelState.RESIDENT.value)
        self.assertFalse(evaluate_probe_evidence({"ok": True, "tokens": 0}).ok)

    def test_unload_does_not_stop_server(self):
        state = {"status": {"resident": True, "model_id": "m1"}}
        m, svc, _ = _svc(lambda: state["status"])
        svc.start_server()
        svc.load_model("m1")
        # 有效推理租约存在 → BUSY
        m2, svc2, _ = _svc(lambda: state["status"], active=lambda: True)
        svc2.start_server()
        svc2.load_model("m1")
        with self.assertRaises(LifecycleError) as cm:
            svc2.unload_model()
        self.assertEqual(cm.exception.code, "BUSY")
        self.assertEqual(m2.model.state, ModelState.RESIDENT.value)
        # 正常卸载：模型 UNLOADED，Server 仍 SERVER_READY
        state["status"] = {"resident": False, "model_id": "m1"}
        self.assertEqual(svc.unload_model(), ModelState.UNLOADED.value)
        self.assertEqual(m.server.state, ServerState.SERVER_READY.value)

    def test_lease_not_available_fails_without_ready(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "m1"}, lease=lambda k: False)
        svc.start_server()
        with self.assertRaises(LifecycleError) as cm:
            svc.load_model("m1")
        self.assertEqual(cm.exception.code, "LEASE_NOT_AVAILABLE")
        self.assertEqual(m.model.state, ModelState.FAILED.value)

    def test_invalid_transition_rejected(self):
        m = LifecycleMachine(instance_id="lc1")
        with self.assertRaises(TransitionError) as cm:
            m.model_fire("ready")
        self.assertEqual(cm.exception.code, "BAD_TRANSITION")
        with self.assertRaises(TransitionError):
            m.model_fire("resident", evidence=None)  # UNLOADED 无 resident 转换
        m.server_fire("start")
        with self.assertRaises(TransitionError):
            m.server_fire("stopped")  # STARTING 不能直接 STOPPED

    def test_evidence_required(self):
        m = LifecycleMachine(instance_id="lc1")
        m.server_fire("start")
        m.server_fire("ready")
        m.model_fire("request_load")
        m.model_fire("wait_resource")
        m.model_fire("load")
        with self.assertRaises(TransitionError) as cm:
            m.model_fire("resident", evidence=None)
        self.assertEqual(cm.exception.code, "EVIDENCE_REQUIRED")
        self.assertEqual(m.model.state, ModelState.LOADING.value)

    def test_recover_on_start_marks_unknown(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "m1"})
        svc.start_server()
        svc.load_model("m1")
        # 模拟 Supervisor 重启：新 machine 加载同一 state_path
        d = tempfile.mkdtemp(prefix="wd-lc-")
        try:
            path = os.path.join(d, "lifecycle.json")
            m1 = LifecycleMachine(instance_id="a", state_path=path)
            m1.server_fire("start"); m1.server_fire("ready")
            m1.model_fire("request_load"); m1.model_fire("wait_resource"); m1.model_fire("load")
            from watchdog.lifecycle.fsm import Evidence
            m1.model_fire("resident", evidence=Evidence(True, {"resident": True}))
            self.assertEqual(m1.model.state, ModelState.RESIDENT.value)
            # 重启：加载后 recover_on_start 不得直接保持 RESIDENT/READY
            m2 = LifecycleMachine(instance_id="b", state_path=path)
            svc2 = LifecycleService(m2, lambda: {"ok": True}, lambda: {"resident": True, "model_id": "m1"},
                                    sleep=lambda dt: None)
            svc2.recover_on_start()
            self.assertEqual(m2.model.state, ModelState.UNKNOWN.value)
            self.assertEqual(svc2.reconcile_model("m1"), ModelState.RESIDENT.value)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_aggregate_health(self):
        now = 5000.0
        ok = {"status": "HEALTHY", "updated_at": now}
        agg = aggregate_health({"a": ok, "b": dict(ok)}, now=now)
        self.assertEqual(agg["overall"], "HEALTHY")
        self.assertEqual(agg["components"]["a"]["status"], "HEALTHY")
        # 过期快照不得显示为健康
        stale = aggregate_health({"a": {"status": "HEALTHY", "updated_at": now - 100}}, stale_after_sec=30, now=now)
        self.assertEqual(stale["overall"], "DEGRADED")
        self.assertIn("a:STALE", stale["reasons"])
        # 聚合不覆盖底层原始状态
        degraded = {"status": "DEGRADED", "updated_at": now, "raw": {"resident": True}}
        agg2 = aggregate_health({"a": ok, "m": degraded}, now=now)
        self.assertEqual(agg2["overall"], "DEGRADED")
        self.assertEqual(agg2["components"]["m"]["raw"], {"resident": True})
        un = aggregate_health({"a": ok, "m": {"status": "UNAVAILABLE", "updated_at": now}}, now=now)
        self.assertEqual(un["overall"], "UNAVAILABLE")
        # 空组件集不报健康
        self.assertEqual(aggregate_health({}, now=now)["overall"], "DEGRADED")

    def test_service_health_underlying_preserved(self):
        m, svc, _ = _svc(lambda: {"resident": True, "model_id": "m1"})
        svc.start_server()
        svc.load_model("m1")
        h = svc.health()
        self.assertEqual(h["overall"], "HEALTHY")
        self.assertEqual(h["underlying"]["model_state"], ModelState.RESIDENT.value)
        self.assertEqual(h["components"]["model"]["raw"]["model_id"], "m1")

    def test_contracts_seven_tuple_complete(self):
        cs = contracts()
        self.assertTrue(cs["server"])
        self.assertTrue(cs["model"])
        for side in ("server", "model"):
            for c in cs[side]:
                for field in ("initiator", "preconditions", "action", "success_evidence",
                              "failure_policy", "reconcile", "tests"):
                    self.assertTrue(c.get(field), f"{side}:{c['event']} 缺 {field}")
                self.assertIn("timeout_sec", c)


@unittest.skipUnless(IS_WINDOWS, "Windows Job Object 测试")
class ProcessManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd-pm-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spawn_sleeper(self, pm: ProcessManager):
        py = sys.executable
        proc, ident = pm.spawn([py, "-c", "import time; time.sleep(60)"], cwd=self.tmp)
        return proc, ident

    def test_job_limit_flags_no_kill_on_close(self):
        with JobObject() as job:
            flags = job.limit_flags()
            self.assertEqual(flags & 0x2000, 0, "不得设置 KILL_ON_JOB_CLOSE")

    def test_identity_verify_and_safe_stop(self):
        pm = ProcessManager(self.tmp, instance_id="pm1")
        proc, ident = self._spawn_sleeper(pm)
        try:
            self.assertTrue(verify_identity(ident))
            # 伪造 creation_time（模拟 PID 重用）→ 身份核验失败，且 stop 不得终止进程
            forged = ProcessIdentity(pid=ident.pid, creation_time=ident.creation_time + 12345,
                                     exe_path=ident.exe_path, cmdline_digest=ident.cmdline_digest)
            self.assertFalse(verify_identity(forged))
            res = pm.stop(forged)
            self.assertFalse(res["stopped"])
            self.assertEqual(res["reason"], "IDENTITY_MISMATCH_OR_ALREADY_EXITED")
            self.assertIsNone(proc.poll())  # 进程仍活着
            # 正确身份 → 终止
            out = pm.stop(ident, grace_sec=5)
            self.assertTrue(out["stopped"])
            proc.wait(timeout=5)
            self.assertIsNone(process_identity(ident.pid))
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_spawn_in_job_and_adopt_reattach(self):
        pm = ProcessManager(self.tmp, instance_id="pm1")
        job = pm.attach_or_create_job()
        proc, ident = self._spawn_sleeper(pm)
        try:
            self.assertIn(ident.pid, job.member_pids())
            adopt_name = pm.job_name
            # 模拟 Supervisor 重启：从 adopt.json 重挂既有 Job（不杀进程）
            import json
            with open(os.path.join(self.tmp, "adopt.json"), encoding="utf-8") as fh:
                adopt = json.load(fh)
            self.assertEqual(adopt["job_name"], adopt_name)
            pm2 = ProcessManager(self.tmp, instance_id="pm2")
            pm2.job_name = adopt["job_name"]
            job2 = pm2.attach_or_create_job()
            self.assertIn(proc.pid, job2.member_pids())
            self.assertIn(proc.pid, pm2.members)
            self.assertIsNone(proc.poll())  # 重挂后进程仍存活
            self.assertTrue(verify_identity(pm2.members[proc.pid]))
            pm2.job.close()
        finally:
            pm.stop(ident)
            if proc.poll() is None:
                proc.kill()

    def test_orphan_scan_does_not_kill(self):
        pm = ProcessManager(self.tmp, instance_id="pm1")
        proc, ident = self._spawn_sleeper(pm)
        try:
            # 清掉内存成员登记 → 模拟崩溃后扫描看到"不确定归属"的孤儿
            pm.members.clear()
            orphans = pm.scan_orphans()
            mine = [o for o in orphans if o["pid"] == proc.pid]
            self.assertEqual(len(mine), 1)
            self.assertEqual(mine[0]["action"], "NEEDS_RECONCILIATION_DO_NOT_KILL")
            self.assertIsNone(proc.poll())  # 不确定身份时不得强杀
            pm.members[ident.pid] = ident
            self.assertEqual(pm.scan_orphans(), [])
        finally:
            pm.stop(ident)
            if proc.poll() is None:
                proc.kill()

    def test_stop_confirmation_five_checks(self):
        res = stop_confirmation(
            server_pid=None, engine_pids=[],
            port_open=lambda: False, lease_released=lambda: True, snapshot_consistent=lambda: True)
        self.assertTrue(res["confirmed"])
        self.assertEqual(set(res["checks"]), {"server_exited", "engine_children_exited",
                                              "port_closed", "gpu_lease_released", "snapshot_consistent"})
        res2 = stop_confirmation(
            server_pid=None, engine_pids=[],
            port_open=lambda: True, lease_released=lambda: False, snapshot_consistent=lambda: True)
        self.assertFalse(res2["confirmed"])
        self.assertFalse(res2["checks"]["port_closed"])
        self.assertFalse(res2["checks"]["gpu_lease_released"])

    def test_cmdline_digest_normalized(self):
        self.assertEqual(cmdline_digest(["Python.EXE", "a.py", "x"]), cmdline_digest("python.exe   a.py x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
