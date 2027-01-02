# -*- coding: utf-8 -*-
"""watchdog.infrastructure — DSH STRATA 守夜人 V2.1 的**基础设施层**（规范 §15）。

本包是 §15 目标目录结构里的基础设施层，只做五件事：
**配置 / 持久化 / 事件日志 / 诊断 / 可观测**，**不含任何业务决策**
（压缩策略、生命周期状态机、代理转发等都不在这里）。

子模块一览（均为 Python 3.12 标准库实现，无第三方依赖 — ADR-012）：

- ``config``        配置解析 / 校验 / 不可变快照 / 原子落盘（§14 第 1~2 条）
- ``persistence``   原子写、JSON 读取三态（严格 / 宽松 / 安全）、容量保护（§14 第 3~4 条）
- ``event_log``     分级 / 轮转 / 总量上限 / 保留天数的事件日志（§14 第 5 条）
- ``diagnostics``   组件 / operation_id / revision / 原因 / request_id 诊断上下文（§14 末条）
- ``observability`` 进程内指标登记（计数 / 观测 / 分位数）

**两条不可混淆的红线**（§14）：

1. **状态快照 ≠ 事件日志**。状态快照只用于**读取**（当前状态视图），
   事件日志 / WAL 用于**审计与恢复**（事件流），二者不可互相替代 ——
   本包因此不给事件日志提供任何「取当前状态」的接口。
2. **配置损坏不采用危险默认值**。解析失败 / 校验失败 / 未来版本一律抛错，
   绝不返回兜底默认配置；`proxy.listen_host` 对外暴露只报 warning，
   **不静默改写成 127.0.0.1**（不擅自改变网络暴露面）。

本文件只做包声明与符号导出，**不在导入期做 IO**：各子模块都在导入期
无副作用（不建目录、不读文件），需要时由调用方显式构造对象。
"""

from __future__ import annotations

from .config import (
    SCHEMA_VERSION,
    ConfigError,
    ConfigSnapshot,
    canonical_digest,
    collect_unknown_fields,
    load_config,
    migrate_v1_config,
    save_config_atomic,
    save_config_atomic_report,
    validate_config,
)
from .capacity import (
    DEFAULT_CHECK_INTERVAL_SEC,
    DEFAULT_DISK_RESERVE_MIB,
    CapacityMonitor,
)
from .diagnostics import (
    Diagnostics,
    merge_diagnostics,
    redact_text,
)
from .event_log import (
    LEVELS,
    EventLog,
    level_rank,
    redact_fields,
)
from .observability import MetricsRegistry
from .persistence import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    capacity_guard,
    ensure_dir,
    file_digest,
    free_bytes,
    read_json,
    read_json_or,
    read_json_safe,
    replace_with_retry,
    unique_tmp_path,
)

__all__ = [
    # 子模块
    "config",
    "capacity",
    "diagnostics",
    "event_log",
    "observability",
    "persistence",
    # config
    "SCHEMA_VERSION",
    "ConfigError",
    "ConfigSnapshot",
    "canonical_digest",
    "collect_unknown_fields",
    "load_config",
    "migrate_v1_config",
    "save_config_atomic",
    "save_config_atomic_report",
    "validate_config",
    # capacity
    "DEFAULT_CHECK_INTERVAL_SEC",
    "DEFAULT_DISK_RESERVE_MIB",
    "CapacityMonitor",
    # persistence
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "capacity_guard",
    "ensure_dir",
    "file_digest",
    "free_bytes",
    "read_json",
    "read_json_or",
    "read_json_safe",
    "replace_with_retry",
    "unique_tmp_path",
    # event_log
    "LEVELS",
    "EventLog",
    "level_rank",
    "redact_fields",
    # diagnostics
    "Diagnostics",
    "merge_diagnostics",
    "redact_text",
    # observability
    "MetricsRegistry",
]
