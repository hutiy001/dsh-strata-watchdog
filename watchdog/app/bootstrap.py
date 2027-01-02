"""bootstrap.py — 启动装配层（规范 §15 app/）。

职责边界（ADR-012 / A3-migration-map）：
- 进程级装配的唯一入口：解析配置快照、构建 ContextService / Guardrails /
  ExternalState 等组件并接线。
- 只做装配与生命周期调用，不做业务决策；业务语义归各层模块。
- 不依赖任何第 5 层以外的模块反向引用（G1.2 依赖方向）。

部署形态（ADR-013）：
- 安装器把 V2 包树落到 ``<SkillDir>/watchdog/``，本文件位于
  ``<SkillDir>/watchdog/app/bootstrap.py``，绝对包名 ``watchdog.app.bootstrap``
  可直接 import 的前提就是包树随安装器落位。
- 计划任务仍然运行 ``<SkillDir>/scripts/watchdog_service.py``；该脚本在
  ``__main__`` 段做 sys.path 注入后转发到 :func:`main`（见 A3-migration-map）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = ["package_root", "skill_dir", "bootstrap", "BootstrapResult", "main"]


def package_root() -> Path:
    """V2 包树根目录（``watchdog/`` 包根）。

    部署位形态::

        <SkillDir>/watchdog/app/bootstrap.py   ← 本文件
        <SkillDir>/watchdog/...                ← V2 包树（10 个子包）

    因此 ``Path(__file__).resolve().parent.parent`` 即 ``watchdog/`` 包根，
    其 parent 即 ``<SkillDir>``。
    """
    return Path(__file__).resolve().parent.parent


def skill_dir() -> Path:
    """部署位技能目录 = 包根的父目录（``<SkillDir>``）。"""
    return package_root().parent


class BootstrapResult:
    """装配结果：持有运行期组件引用与装配日志，供 application.py 使用。"""

    def __init__(self) -> None:
        self.components: Dict[str, Any] = {}
        self.warnings: List[str] = []
        self.degraded: List[str] = []
        self.config: Optional[Any] = None

    def note_warning(self, msg: str) -> None:
        self.warnings.append(str(msg))

    def note_degraded(self, component: str, reason: str) -> None:
        self.degraded.append("%s: %s" % (component, reason))

    def summary(self) -> Dict[str, Any]:
        return {
            "components": sorted(self.components.keys()),
            "warnings": list(self.warnings),
            "degraded": list(self.degraded),
            "config_digest": getattr(self.config, "digest", None),
        }


def _add_skill_dir_to_path() -> None:
    """把部署位 SkillDir 注入 sys.path，使 ``watchdog.xxx`` 绝对包名可用。

    - 包内绝对导入（``from watchdog.context import ...``）依赖包根的父目录
      在 sys.path 上；部署位即 ``<SkillDir>``。
    - 幂等：已在 path 上则跳过。
    """
    root = str(skill_dir())
    if root not in sys.path:
        sys.path.insert(0, root)


def _build_summarizer(cfg: Dict[str, Any],
                      note: Any) -> Any:
    """按 V1 口径构造 StrataSummarizer。

    - 摘要打**引擎内部端口** ``server.port``（V1 ``internal_port()``），不是
      代理端口 —— 否则代理→摘要→代理自我递归（见 adapters.strata.summarize 说明）。
    - 摘要模型取 ``models.<active>.model_id``（V1 ``active_key`` → 单模型场景
      即 ``models.default``）；查不到传空串，由请求体缺省模型兜底。
    """
    from watchdog.adapters.strata.summarize import StrataSummarizer

    server = cfg.get("server") if isinstance(cfg, dict) else None
    port = 11501
    if isinstance(server, dict):
        try:
            port = int(server.get("port") or port)
        except (TypeError, ValueError):
            port = 11501

    model_id = ""
    models = cfg.get("models") if isinstance(cfg, dict) else None
    if isinstance(models, dict):
        active = str(models.get("default") or "")
        item = models.get(active)
        if isinstance(item, dict) and item.get("model_id"):
            model_id = str(item["model_id"])

    return StrataSummarizer(port=port, model=model_id, note=note)


def bootstrap(config_path: Optional[str] = None, *,
              runtime_dir: Optional[str] = None,
              skill_dir_override: Optional[str] = None) -> BootstrapResult:
    """装配 V2 运行期组件（不含启动 HTTP 服务，那归 application.py）。

    步骤（规范 §14/§15）：
    1. 加载并校验配置 → 不可变 ConfigSnapshot（配置损坏抛 ConfigError，
       绝不静默采用危险默认值）。
    2. 构建 ContextService（wiring.build_context_service）。
    3. 绑定护栏 / 外置状态 facade（旧模块不可用时显式降级，不挡请求）。
    4. Lifecycle / GpuCoordinator / DataPlane / AdminApi 由 application.py
       在本结果之上继续装配。

    参数
    ----
    config_path:        配置文件路径；缺省 ``<SkillDir>/config.json``。
    runtime_dir:        运行根目录；缺省 ``<SkillDir>/runtime``。
    skill_dir_override: V1 契约的技能目录（护栏/外置状态按它解析旧模块）；
                        测试与多实例部署时显式指定。
    """
    result = BootstrapResult()
    _add_skill_dir_to_path()

    # -- 1. 配置 ------------------------------------------------------
    from watchdog.infrastructure.config import load_config

    sd = skill_dir_override or str(skill_dir())
    cfg_path = config_path or str(Path(sd) / "config.json")
    runtime = runtime_dir or str(Path(sd) / "runtime")
    snap = load_config(cfg_path)
    result.config = snap
    for w in snap.warnings:
        result.note_warning(w)
    cfg = snap.to_dict()  # 解冻为普通 dict（wiring 按 dict 口径读配置）

    # -- 2. 事件日志 + 容量保护链（§14 / ADR-010）----------------------
    # EventLog：有界轮转 JSONL（ADR-010：10 MiB×5），CAPACITY_* 事件与运维
    # 告警都走它；构造失败只降级（events=None），不许挡启动。
    from watchdog.infrastructure.event_log import EventLog

    events: Optional[EventLog] = None
    try:
        events_dir = os.path.join(runtime, "events")
        os.makedirs(events_dir, exist_ok=True)
        events = EventLog(os.path.join(events_dir, "events.jsonl"),
                          max_bytes=10 * 1024 * 1024, max_files=5,
                          max_total_bytes=50 * 1024 * 1024, retention_days=14)
    except Exception as exc:  # noqa: BLE001
        result.note_degraded("event_log", str(exc))
    result.components["event_log"] = events

    from watchdog.infrastructure.capacity import (
        DEFAULT_CHECK_INTERVAL_SEC, DEFAULT_DISK_RESERVE_MIB, CapacityMonitor,
    )

    try:
        disk_reserve_mib = int(cfg.get("disk_reserve_mib")
                               if cfg.get("disk_reserve_mib") is not None
                               else DEFAULT_DISK_RESERVE_MIB)
    except (TypeError, ValueError):
        disk_reserve_mib = DEFAULT_DISK_RESERVE_MIB
    protect = [os.path.join(runtime, "context", name)
               for name in ("wal", "archive", "manifests")]
    capacity = CapacityMonitor([runtime], reserve_mib=disk_reserve_mib,
                               event_log=events, note=result.note_warning,
                               protect_paths=protect)
    result.components["capacity"] = capacity
    # 启动即检查一次（ADR-010：启动与周期检查）；结果进装配日志。
    cap_report = capacity.check()
    result.note_warning("capacity check at startup: %s" % repr(
        {k: cap_report.get(k) for k in ("ok", "free_bytes", "required_bytes",
                                        "shortfall_bytes", "frozen", "event")}))

    # -- 3. Context Engine -------------------------------------------
    from watchdog.adapters.strata.summarize import make_summarize_fn
    from watchdog.app.wiring import build_context_service

    summarizer = _build_summarizer(cfg, note=result.note_warning)
    ctx_service = build_context_service(
        cfg, runtime_dir=runtime,
        summarize_fn=make_summarize_fn(summarizer),
        note=result.note_warning,
        instance_id=os.environ.get("DSH_INSTANCE_ID", ""),
        capacity_gate=capacity.allow_compaction,
        cache_write_allowed_fn=capacity.allow_summary_cache_writes,
    )
    result.components["summarizer"] = summarizer
    result.components["context"] = ctx_service

    # -- 4. 护栏 / 外置状态 facade（降级安全） ------------------------
    from watchdog.intelligence.external_state import ExternalStateService
    from watchdog.intelligence.guardrails import GuardrailsService

    guard = GuardrailsService(sd)
    if not guard.available():
        result.note_degraded("guardrails", guard.last_error() or "legacy module unavailable")
    result.components["guardrails"] = guard

    ext = ExternalStateService(sd)
    if not ext.available():
        result.note_degraded("external_state", ext.last_error() or "legacy module unavailable")
    result.components["external_state"] = ext

    return result


def main(argv: Optional[List[str]] = None) -> int:
    """入口转发点：scripts/watchdog_service.py 的 ``__main__`` 段调用本函数。

    保持与 V1 ``main()`` 相同的退出码语义：0 正常，1 配置缺失/致命错误。
    """
    try:
        result = bootstrap()
    except Exception as exc:  # noqa: BLE001 — 入口层必须给出确定退出码
        print("watchdog bootstrap failed: %s" % exc, file=sys.stderr)
        return 1
    print(result.summary())
    return 0
