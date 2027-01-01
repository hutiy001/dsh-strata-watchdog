"""watchdog.lifecycle.fsm — 双生命周期状态机参考实现（规范 §7，ADR-004）。

两套独立状态集：
  Server Lifecycle: STOPPED → STARTING → SERVER_READY → STOPPING → STOPPED
                    异常 FAILED → RECOVERING → STARTING | STOPPED
  Model Lifecycle : UNLOADED → LOAD_REQUESTED → WAITING_FOR_RESOURCE → LOADING
                    → RESIDENT → INFERENCE_READY → UNLOADING → UNLOADED
                    异常 FAILED / UNKNOWN（禁止猜测 READY）

每条转换都带七元契约（触发事件与发起者 / 前置条件与资源要求 / 动作与超时 /
成功证据与 revision / 失败与补偿 / 崩溃恢复 / 测试）。
硬约束：Server READY ≠ 模型驻留；RESIDENT ≠ 推理可用；卸载模型不要求关 Server。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..infrastructure.persistence import replace_with_retry

SCHEMA_VERSION = 2


class ServerState(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    SERVER_READY = "SERVER_READY"
    STOPPING = "STOPPING"
    FAILED = "FAILED"
    RECOVERING = "RECOVERING"


class ModelState(str, Enum):
    UNLOADED = "UNLOADED"
    LOAD_REQUESTED = "LOAD_REQUESTED"
    WAITING_FOR_RESOURCE = "WAITING_FOR_RESOURCE"
    LOADING = "LOADING"
    RESIDENT = "RESIDENT"
    INFERENCE_READY = "INFERENCE_READY"
    UNLOADING = "UNLOADING"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class TransitionError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


@dataclass(frozen=True)
class Contract:
    """规范 §7.3 七元转换契约（声明式，供文档/测试/审计统一引用）。"""

    event: str
    src: frozenset
    dst: str
    initiator: str
    preconditions: Tuple[str, ...]          # 1/2
    action: str                              # 3
    timeout_sec: float                       # 3
    success_evidence: str                    # 4
    failure_policy: str                      # 5
    reconcile: str                           # 6
    tests: Tuple[str, ...]                   # 7


@dataclass(frozen=True)
class Evidence:
    """成功证据。未通过时调用方不得声明目标状态。"""

    ok: bool
    detail: Dict[str, Any] = field(default_factory=dict)
    failure: Optional[str] = None


# ---------------------------------------------------------------- server 契约

SERVER_TRANSITIONS: Dict[Tuple[ServerState, str], Contract] = {}


def _s(event, src, dst, initiator, pre, action, timeout, evidence, fail, rec, tests):
    c = Contract(event, frozenset(src), dst, initiator, tuple(pre), action, timeout, evidence, fail, rec, tuple(tests))
    for s in src:
        SERVER_TRANSITIONS[(s, event)] = c
    return c


_s("start", [ServerState.STOPPED, ServerState.FAILED, ServerState.RECOVERING], ServerState.STARTING,
   "控制平面 server.start",
   ["未存在已核验身份的 STRATA 进程", "GPU 协调器可用或本机无共享域占用"],
   "spawn 服务进程并纳入 Job Object；等待健康端口", 180.0,
   "进程身份核验通过 + /v1/models 或 status 端点 200",
   "超时/端口占用 → FAILED；不自动重试超过 3 次",
   "重启后按 process_identity 核对存活进程：确属本实例则认领，否则保持 FAILED/STOPPED",
   ["test_server_fsm_happy", "test_server_start_failure"])
_s("ready", [ServerState.STARTING], ServerState.SERVER_READY,
   "Server Lifecycle（健康探针）",
   ["进程仍存活且身份一致"],
   "记录 server_ready_at 与 revision", 5.0,
   "健康端点 200 且 schema 可解析",
   "端口不应答 → 保持 STARTING 至超时后 FAILED",
   "启动中崩溃 → 探针失败 → FAILED，转 RECOVERING",
   ["test_server_fsm_happy"])
_s("stop", [ServerState.SERVER_READY, ServerState.STARTING, ServerState.FAILED, ServerState.RECOVERING], ServerState.STOPPING,
   "控制平面 server.stop / 空闲卸载", ["已有有效推理租约时必须等待或拒绝"],
   "先软停模型，再停止引擎与 Server 进程树", 120.0,
   "停止五查全部通过（进程/引擎子进程/端口/GPU 租约/快照）",
   "单查未过 → 升级为受控强停，仍失败 → FAILED 并保留现场",
   "停止中崩溃 → 下次启动扫描孤儿并归属，身份不符不强杀",
   ["test_server_fsm_stop"])
_s("stopped", [ServerState.STOPPING], ServerState.STOPPED,
   "Process Manager 停止确认", ["进程已退出、端口已释放"],
   "写 stopped_at", 10.0, "进程树不存在且端口不可连",
   "残留孤儿 → 报 WARN 并保留租约", "孤儿进程扫描并标记",
   ["test_server_fsm_stop"])
_s("fail", [ServerState.STARTING, ServerState.SERVER_READY, ServerState.STOPPING, ServerState.RECOVERING], ServerState.FAILED,
   "任何组件健康探针", ["失败证据非空（探针失败/超时/进程退出）"], "记录 error", 0.0, "error 非空",
   "保留现场", "FAILED 作为恢复起点", ["test_server_start_failure"])
_s("recover", [ServerState.FAILED], ServerState.RECOVERING,
   "恢复器 recovery.reconcile", ["已定位失败原因"],
   "清理残留/重发租约申请", 30.0, "租约获取或明确无占用",
   "重复失败 → 保持 FAILED 等待人工", "核对租约与进程后回 STARTING/STOPPED",
   ["test_server_start_failure"])


# ---------------------------------------------------------------- model 契约

MODEL_TRANSITIONS: Dict[Tuple[ModelState, str], Contract] = {}


def _m(event, src, dst, initiator, pre, action, timeout, evidence, fail, rec, tests):
    c = Contract(event, frozenset(src), dst, initiator, tuple(pre), action, timeout, evidence, fail, rec, tuple(tests))
    for s in src:
        MODEL_TRANSITIONS[(s, event)] = c
    return c


_m("request_load", [ModelState.UNLOADED, ModelState.FAILED, ModelState.UNKNOWN], ModelState.LOAD_REQUESTED,
   "控制平面 model.load 命令", ["target 可解析为模型 key"],
   "校验幂等键、生成 operation_id", 5.0, "命令已入队且状态落盘",
   "未知模型 → FAILED", "重新读模型目录做一致性校验",
   ["test_model_fsm_happy"])
_m("wait_resource", [ModelState.LOAD_REQUESTED], ModelState.WAITING_FOR_RESOURCE,
   "Lifecycle Service", ["GPU 协调器可用（协调器故障时禁止放行）"],
   "向 GPU Resource Coordinator 申请租约", 600.0,
   "租约有效且 fencing_token 匹配", "租约申请失败 → FAILED 或保留 WAITING 等释放",
   "重启后重新申请租约，不得凭本地缓存继续", ["test_model_fsm_happy"])
_m("load", [ModelState.WAITING_FOR_RESOURCE], ModelState.LOADING,
   "Lifecycle Service", ["Server 为 SERVER_READY", "持有有效 GPU 租约"],
   "调用 STRATA 加载目标模型", 600.0, "加载请求已受理",
   "上游报错 → FAILED", "LOADING 中崩溃 → UNKNOWN，核对 status 后落定",
   ["test_model_fsm_happy"])
_m("resident", [ModelState.LOADING], ModelState.RESIDENT,
   "Model Lifecycle（驻留探针）",
   ["Server 可用", "目标 model identity 匹配", "资源租约有效"],
   "记录 model instance、load_timestamp、revision", 2.0,
   "STRATA status.resident == true 且 model identity 匹配",
   "字段缺失或身份不匹配 → UNKNOWN/DEGRADED，不得报告 READY",
   "重启后先探针核对驻留，禁止直接置 RESIDENT",
   ["test_resident_requires_identity_evidence", "test_resident_field_missing_is_unknown"])
_m("inference_ready", [ModelState.RESIDENT], ModelState.INFERENCE_READY,
   "Model Lifecycle（受控 1-token 探针）", ["驻留证据仍有效"],
   "发一次受控最小推理探针并记录证据", 30.0,
   "探针返回 200 且产生 >=1 token", "探针失败 → 回落 RESIDENT/DEGRADED，不得报 READY",
   "重启后重新探针", ["test_resident_is_not_inference_ready"])
_m("unload", [ModelState.UNLOADED, ModelState.RESIDENT, ModelState.INFERENCE_READY, ModelState.FAILED, ModelState.UNKNOWN], ModelState.UNLOADING,
   "控制平面 model.unload / 空闲卸载",
   ["无有效推理租约（有效租约存在返回 BUSY）", "fencing_token 有效"],
   "调用 STRATA 卸载模型资源（不关 Server）", 120.0,
   "status.resident == false 或 service 端口已释放",
   "卸载失败 → 保持 UNLOADING 重试，超时 → FAILED",
   "UNLOADING 中崩溃 → UNKNOWN，核对引擎进程与租约",
   ["test_unload_does_not_stop_server"])
_m("unloaded", [ModelState.UNLOADING], ModelState.UNLOADED,
   "Model Lifecycle", ["驻留证据为假"],
   "释放 model instance 与推理租约残留", 5.0, "status.resident == false",
   "残留 → 保持 UNLOADING", "核对 status 与进程", ["test_unload_does_not_stop_server"])
_m("fail", [ModelState.LOAD_REQUESTED, ModelState.WAITING_FOR_RESOURCE, ModelState.LOADING,
            ModelState.RESIDENT, ModelState.INFERENCE_READY, ModelState.UNLOADING, ModelState.UNKNOWN], ModelState.FAILED,
   "任何组件健康探针", ["失败证据非空（探针失败/超时/租约被拒）"], "记录失败原因", 0.0, "失败原因非空",
   "保留现场", "FAILED 允许重新 request_load 或 unload", ["test_resident_field_missing_is_unknown"])
_m("unknown", [ModelState.LOAD_REQUESTED, ModelState.WAITING_FOR_RESOURCE, ModelState.LOADING,
               ModelState.RESIDENT, ModelState.INFERENCE_READY, ModelState.UNLOADING], ModelState.UNKNOWN,
   "崩溃恢复 / 证据缺失", ["恢复/证据缺失事件已发生且原因可记录"], "记录 UNKNOWN 与待核对原因", 0.0, "状态落盘",
   "禁止自动推断 READY", "核对 status.resident 与模型身份后转 RESIDENT/UNLOADED/FAILED",
   ["test_resident_field_missing_is_unknown"])


# ---------------------------------------------------------------- 证据评估

def evaluate_resident_evidence(status: Optional[Dict[str, Any]], expected_model: str) -> Evidence:
    """STRATA status.resident 是驻留判定核心来源（§7.2）。

    - 字段缺失/类型错 → 不可判 RESIDENT
    - 模型身份不匹配 → 不可判 RESIDENT（身份匹配以 status.model_id 或 status.model_key 为准）
    """
    if not isinstance(status, dict):
        return Evidence(False, {}, "status_missing")
    if "resident" not in status or not isinstance(status["resident"], bool):
        return Evidence(False, {}, "resident_field_missing")
    if status["resident"] is not True:
        return Evidence(False, {"resident": status["resident"]}, "not_resident")
    ident = status.get("model_id") or status.get("model_key")
    if not ident:
        return Evidence(False, {"resident": True}, "model_identity_missing")
    if str(ident) != str(expected_model):
        return Evidence(False, {"resident": True, "expected": expected_model, "actual": str(ident)}, "model_identity_mismatch")
    return Evidence(True, {"resident": True, "model": str(ident)})


def evaluate_probe_evidence(probe: Optional[Dict[str, Any]]) -> Evidence:
    """INFERENCE_READY 需要受控 1-token 探针成功证据。"""
    if not isinstance(probe, dict):
        return Evidence(False, {}, "probe_missing")
    if probe.get("ok") is True and int(probe.get("tokens", 0)) >= 1:
        return Evidence(True, {"tokens": int(probe.get("tokens", 0))})
    return Evidence(False, dict(probe), "probe_failed")


# ---------------------------------------------------------------- 状态持有

@dataclass
class LifecycleRecord:
    schema_version: int = SCHEMA_VERSION
    state: str = ""
    revision: int = 0
    writer_instance_id: str = ""
    updated_at: float = 0.0
    model_instance: Optional[str] = None
    load_timestamp: Optional[float] = None
    error: Optional[str] = None
    history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "state": self.state,
            "revision": self.revision,
            "writer_instance_id": self.writer_instance_id,
            "updated_at": self.updated_at,
            "model_instance": self.model_instance,
            "load_timestamp": self.load_timestamp,
            "error": self.error,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LifecycleRecord":
        return cls(
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
            state=str(d.get("state", "")),
            revision=int(d.get("revision", 0)),
            writer_instance_id=str(d.get("writer_instance_id", "")),
            updated_at=float(d.get("updated_at", 0.0)),
            model_instance=d.get("model_instance"),
            load_timestamp=d.get("load_timestamp"),
            error=d.get("error"),
            history=list(d.get("history", [])),
        )


class LifecycleMachine:
    """一对 Server/Model 状态机 + JSON 快照持久化（含四元字段）。"""

    SERVER_TABLE = SERVER_TRANSITIONS
    MODEL_TABLE = MODEL_TRANSITIONS

    def __init__(self, instance_id: Optional[str] = None, state_path: Optional[str] = None,
                 clock=time.time):
        self.instance_id = instance_id or f"lc-{uuid.uuid4().hex[:8]}"
        self.state_path = state_path
        self._clock = clock
        self.server = LifecycleRecord(state=ServerState.STOPPED.value)
        self.model = LifecycleRecord(state=ModelState.UNLOADED.value)
        self.model_key: Optional[str] = None
        if state_path and os.path.exists(state_path):
            self._load()

    # ---------------------------------------------------------- persistence
    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data.get("server"), dict):
            self.server = LifecycleRecord.from_dict(data["server"])
        if isinstance(data.get("model"), dict):
            self.model = LifecycleRecord.from_dict(data["model"])
        self.model_key = data.get("model_key")

    def _write(self) -> None:
        """状态快照原子落盘。

        状态机侧**不能因偶发 WinError 5 丢状态**，所以：

        - 临时文件名带 pid + 线程 ident：两线程同时写快照不会共用同一个
          临时文件（否则会互相截断，写出半截 JSON ⇒ 重启读不回状态）；
        - 原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
          文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
          [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        if not self.state_path:
            return
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = "%s.tmp-%d-%d" % (self.state_path, os.getpid(), threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"schema_version": SCHEMA_VERSION, "server": self.server.to_dict(),
                       "model": self.model.to_dict(), "model_key": self.model_key},
                      f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        replace_with_retry(tmp, self.state_path)

    # ---------------------------------------------------------- transitions
    def _fire(self, which: str, event: str, evidence: Optional[Evidence] = None) -> LifecycleRecord:
        table = self.SERVER_TABLE if which == "server" else self.MODEL_TABLE
        rec = self.server if which == "server" else self.model
        state_enum = ServerState if which == "server" else ModelState
        try:
            cur = state_enum(rec.state)
        except ValueError:
            raise TransitionError("BAD_STATE", f"unknown state {rec.state}")
        contract = table.get((cur, event))
        if contract is None:
            raise TransitionError("BAD_TRANSITION", f"{which} {cur.value} --{event}--> ?")
        # 需要证据的转换（RESIDENT / INFERENCE_READY）：证据不过则不得落目标态
        requires_evidence = contract.event in ("resident", "inference_ready")
        if requires_evidence:
            if evidence is None:
                raise TransitionError("EVIDENCE_REQUIRED", f"{contract.event} 需要成功证据")
            if not evidence.ok:
                raise TransitionError("EVIDENCE_FAILED", evidence.failure or "evidence_not_ok")
        now = self._clock()
        rec.state = contract.dst if isinstance(contract.dst, str) else contract.dst.value
        rec.revision += 1
        rec.writer_instance_id = self.instance_id
        rec.updated_at = now
        rec.error = None
        rec.history.append({"event": event, "state": rec.state, "at": now,
                            "by": self.instance_id, "revision": rec.revision})
        if which == "model" and contract.dst == ModelState.RESIDENT.value:
            rec.model_instance = uuid.uuid4().hex
            rec.load_timestamp = now
        self._write()
        return rec

    def server_fire(self, event: str) -> LifecycleRecord:
        return self._fire("server", event)

    def model_fire(self, event: str, evidence: Optional[Evidence] = None) -> LifecycleRecord:
        return self._fire("model", event, evidence=evidence)

    def mark_model_unknown(self, reason: str) -> LifecycleRecord:
        """证据缺失/身份不符时落 UNKNOWN，不能报 READY。"""
        if self.model.state == ModelState.UNLOADED.value:
            self.model.error = reason
            self._write()
            return self.model
        if (ModelState(self.model.state), "unknown") in self.MODEL_TABLE:
            rec = self._fire("model", "unknown")
            rec.error = reason
            self._write()
            return rec
        self.model.error = reason
        self._write()
        return self.model

    # ---------------------------------------------------------- derived views
    def server_is_ready(self) -> bool:
        return self.server.state == ServerState.SERVER_READY.value

    def model_is_resident(self) -> bool:
        return self.model.state in (ModelState.RESIDENT.value, ModelState.INFERENCE_READY.value)

    def snapshot(self) -> Dict[str, Any]:
        """只读聚合快照，含四元字段，不覆盖底层状态。"""
        return {
            "schema_version": SCHEMA_VERSION,
            "writer_instance_id": self.instance_id,
            "updated_at": self._clock(),
            "server": self.server.to_dict(),
            "model": self.model.to_dict(),
            "model_key": self.model_key,
        }


# ---------------------------------------------------------------- 健康聚合

def aggregate_health(
    components: Dict[str, Dict[str, Any]],
    stale_after_sec: float = 30.0,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """规范 §7.5：输出 HEALTHY / DEGRADED / UNAVAILABLE，不得覆盖底层原始状态。

    components: {name: {"status": "HEALTHY"|"DEGRADED"|"UNAVAILABLE"|"UNKNOWN", "updated_at": ts, ...}}
    聚合规则：
      - 任一组 UNAVAILABLE → UNAVAILABLE
      - 任一组 DEGRADED/UNKNOWN/缺失/快照过期 → DEGRADED
      - 全部 HEALTHY 且新鲜 → HEALTHY
    """
    now = time.time() if now is None else now
    overall = "HEALTHY"
    reasons: List[str] = []
    preserved: Dict[str, Any] = {}
    for name, comp in components.items():
        preserved[name] = dict(comp) if isinstance(comp, dict) else {"status": comp}
        st = (comp or {}).get("status", "UNKNOWN") if isinstance(comp, dict) else "UNKNOWN"
        ts = (comp or {}).get("updated_at") if isinstance(comp, dict) else None
        stale = ts is not None and (now - float(ts)) > stale_after_sec
        if st == "UNAVAILABLE":
            overall = "UNAVAILABLE"
            reasons.append(f"{name}:UNAVAILABLE")
        elif st != "HEALTHY":
            if overall != "UNAVAILABLE":
                overall = "DEGRADED"
            reasons.append(f"{name}:{st}")
        elif stale:
            if overall != "UNAVAILABLE":
                overall = "DEGRADED"
            reasons.append(f"{name}:STALE")
    if not components:
        overall = "DEGRADED"
        reasons.append("no_components")
    return {"overall": overall, "reasons": reasons, "components": preserved,
            "schema_version": SCHEMA_VERSION, "updated_at": now}


# ---------------------------------------------------------------- 声明导出

def contracts() -> Dict[str, List[Dict[str, Any]]]:
    """供 docs/lifecycle-matrix.md 与测试遍历的契约清单。"""
    def dump(tbl: Iterable[Contract]) -> List[Dict[str, Any]]:
        seen = set()
        out = []
        for c in tbl:
            key = (c.event, c.dst)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "event": c.event,
                "from": sorted(s.value if hasattr(s, "value") else str(s) for s in c.src),
                "to": c.dst.value if hasattr(c.dst, "value") else str(c.dst),
                "initiator": c.initiator,
                "preconditions": list(c.preconditions),
                "action": c.action,
                "timeout_sec": c.timeout_sec,
                "success_evidence": c.success_evidence,
                "failure_policy": c.failure_policy,
                "reconcile": c.reconcile,
                "tests": list(c.tests),
            })
        return out
    return {"server": dump(SERVER_TRANSITIONS.values()), "model": dump(MODEL_TRANSITIONS.values())}


if __name__ == "__main__":
    print(json.dumps(contracts(), ensure_ascii=False, indent=2))
