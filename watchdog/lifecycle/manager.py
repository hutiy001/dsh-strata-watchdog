"""watchdog.lifecycle.manager — Lifecycle Service（规范 §7，ADR-004）。

把双 FSM 编排成可被控制平面命令调用的服务：
  start_server / load_model / ensure_inference_ready / unload_model / stop_server。
所有"就绪/驻留/推理可用"判断都必须来自证据（探针返回），禁止仅凭流程走完就宣布成功。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

from .fsm import (
    Evidence,
    LifecycleMachine,
    ModelState,
    ServerState,
    TransitionError,
    aggregate_health,
    evaluate_probe_evidence,
    evaluate_resident_evidence,
)


class LifecycleError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


class LifecycleService:
    def __init__(
        self,
        machine: LifecycleMachine,
        server_probe: Callable[[], Dict[str, Any]],
        model_status_probe: Callable[[], Dict[str, Any]],
        lease_valid: Callable[[str], bool] = lambda key: True,
        has_active_inference_lease: Callable[[], bool] = lambda: False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        self.m = machine
        self._server_probe = server_probe
        self._model_status_probe = model_status_probe
        self._lease_valid = lease_valid
        self._has_active_lease = has_active_inference_lease
        self._sleep = sleep
        self._clock = clock

    # ------------------------------------------------------------ recovery
    def recover_on_start(self) -> Dict[str, Any]:
        """启动恢复：未完成的过渡态一律 UNKNOWN，凭探针重新核对，禁止直接跳 READY。"""
        ms = self.m.model.state
        if ms in (ModelState.LOAD_REQUESTED.value, ModelState.WAITING_FOR_RESOURCE.value,
                  ModelState.LOADING.value, ModelState.RESIDENT.value,
                  ModelState.INFERENCE_READY.value, ModelState.UNLOADING.value):
            self.m.mark_model_unknown("supervisor_restart_reconcile_required")
        st = self.m.server.state
        if st in (ServerState.STARTING.value, ServerState.STOPPING.value, ServerState.RECOVERING.value):
            self.m.server_fire("fail")
        return self.m.snapshot()

    def reconcile_model(self, expected_model: str) -> str:
        """按 STRATA 现场证据落定 UNKNOWN/FAILED 模型状态。"""
        if self.m.model.state not in (ModelState.UNKNOWN.value, ModelState.FAILED.value):
            raise LifecycleError("BAD_STATE", f"reconcile_model 需 UNKNOWN/FAILED，现为 {self.m.model.state}")
        status = self._model_status_probe()
        ev = evaluate_resident_evidence(status, expected_model)
        if ev.ok:
            # 证据成立 → 认为驻留（从 UNKNOWN 回到 RESIDENT 路径）
            self.m.model.state = ModelState.RESIDENT.value  # 现场核对结果，revision 增
            self.m.model.revision += 1
            self.m.model.updated_at = self._clock()
            self.m.model.error = None
            self.m.model.history.append({"event": "reconcile_resident", "state": ModelState.RESIDENT.value,
                                         "at": self._clock(), "by": self.m.instance_id,
                                         "revision": self.m.model.revision})
            self.m._write()
            return ModelState.RESIDENT.value
        if status.get("resident") is False:
            self.m.model.state = ModelState.UNLOADED.value
            self.m.model.revision += 1
            self.m.model.updated_at = self._clock()
            self.m.model.error = None
            self.m.model.history.append({"event": "reconcile_unloaded", "state": ModelState.UNLOADED.value,
                                         "at": self._clock(), "by": self.m.instance_id,
                                         "revision": self.m.model.revision})
            self.m._write()
            return ModelState.UNLOADED.value
        # 字段缺失/身份不符 → 保持 UNKNOWN/DEGRADED
        self.m.model.error = ev.failure
        self.m._write()
        return self.m.model.state

    # ------------------------------------------------------------ server
    def start_server(self, timeout_sec: float = 30.0) -> str:
        self.m.server_fire("start")
        deadline = self._clock() + timeout_sec
        while True:
            probe = self._server_probe() or {}
            if probe.get("ok") is True:
                self.m.server_fire("ready")
                return self.m.server.state
            if self._clock() >= deadline:
                self.m.server_fire("fail")
                raise LifecycleError("SERVER_START_TIMEOUT", f"timeout={timeout_sec}")
            self._sleep(0.05)

    def stop_server(self) -> str:
        if self.m.server.state == ServerState.STOPPED.value:
            return self.m.server.state
        self.m.server_fire("stop")
        self.m.server_fire("stopped")
        return self.m.server.state

    # ------------------------------------------------------------ model
    def load_model(self, model_key: str, timeout_sec: float = 30.0) -> str:
        if not model_key:
            raise LifecycleError("BAD_TARGET", "model key 为空")
        if self.m.server.state != ServerState.SERVER_READY.value:
            raise LifecycleError("SERVER_NOT_READY", f"server={self.m.server.state}")
        self.m.model_key = model_key
        self.m.model_fire("request_load")
        if not self._lease_valid(model_key):
            # 协调器不可用/租约被拒：保持 WAITING_FOR_RESOURCE（保守策略，不放行）
            self.m.model_fire("wait_resource")
            self.m.model_fire("fail")
            raise LifecycleError("LEASE_NOT_AVAILABLE", f"model={model_key}")
        self.m.model_fire("wait_resource")
        self.m.model_fire("load")
        deadline = self._clock() + timeout_sec
        while True:
            status = self._model_status_probe()
            ev = evaluate_resident_evidence(status, model_key)
            if ev.ok:
                self.m.model_fire("resident", evidence=ev)
                return self.m.model.state
            failure = ev.failure or ""
            # 字段缺失/身份不符不是"再等等"——立即标 UNKNOWN 并失败
            if failure in ("status_missing", "resident_field_missing", "model_identity_missing", "model_identity_mismatch"):
                self.m.mark_model_unknown(failure)
                raise LifecycleError("RESIDENT_EVIDENCE_FAILED", failure)
            if self._clock() >= deadline:
                self.m.model_fire("fail")
                raise LifecycleError("LOAD_TIMEOUT", f"timeout={timeout_sec}")
            self._sleep(0.05)

    def ensure_inference_ready(self, probe: Callable[[], Dict[str, Any]]) -> str:
        if self.m.model.state != ModelState.RESIDENT.value:
            raise LifecycleError("NOT_RESIDENT", f"model={self.m.model.state}")
        ev = evaluate_probe_evidence(probe())
        if not ev.ok:
            # 探针失败：不得报 READY；回退到 RESIDENT（保留驻留事实）
            raise LifecycleError("PROBE_FAILED", ev.failure or "probe_failed")
        self.m.model_fire("inference_ready", evidence=ev)
        return self.m.model.state

    def unload_model(self, timeout_sec: float = 30.0) -> str:
        if self._has_active_lease():
            raise LifecycleError("BUSY", "存在有效推理租约，禁止卸载/切换")
        if self.m.model.state == ModelState.UNLOADED.value:
            return self.m.model.state
        self.m.model_fire("unload")
        deadline = self._clock() + timeout_sec
        while True:
            status = self._model_status_probe()
            if isinstance(status, dict) and status.get("resident") is False:
                self.m.model_fire("unloaded")
                return self.m.model.state
            if self._clock() >= deadline:
                self.m.model_fire("fail")
                raise LifecycleError("UNLOAD_TIMEOUT", f"timeout={timeout_sec}")
            self._sleep(0.05)

    # ------------------------------------------------------------ health
    def health(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = self._clock() if now is None else now
        srv = self._server_probe() or {}
        mstat = self._model_status_probe() or {}
        components = {
            "server": {
                "status": "HEALTHY" if srv.get("ok") is True else ("UNAVAILABLE" if srv else "UNKNOWN"),
                "updated_at": now,
                "raw": srv,
            },
            "model": {
                "status": self._model_health_status(mstat),
                "updated_at": now,
                "raw": mstat,
            },
        }
        agg = aggregate_health(components, now=now)
        # 聚合不覆盖底层
        agg["underlying"] = {"server_state": self.m.server.state, "model_state": self.m.model.state}
        return agg

    def _model_health_status(self, mstat: Dict[str, Any]) -> str:
        if self.m.model.state in (ModelState.UNLOADED.value,):
            return "HEALTHY"
        key = self.m.model_key or ""
        if self.m.model.state in (ModelState.RESIDENT.value, ModelState.INFERENCE_READY.value):
            ev = evaluate_resident_evidence(mstat, key)
            return "HEALTHY" if ev.ok else "DEGRADED"
        if self.m.model.state in (ModelState.FAILED.value, ModelState.UNKNOWN.value):
            return "DEGRADED"
        return "HEALTHY"
