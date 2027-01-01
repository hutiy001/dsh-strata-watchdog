# -*- coding: utf-8 -*-
"""watchdog.compatibility — **V1 兼容与投影层**（ADR-011 / 规范 §13）。

本包**只做 V1 兼容与投影，不含任何业务逻辑**。三条子模块各司其职：

- ``legacy_paths``  旧护栏目录 ``_local_guardrails`` 的路径解析、状态与哈希报告、
  白名单导入（**冻结面一个字节都不许改**，只读不写）；
- ``v1_state``      V2 新状态聚合 → V1 **17 键**心跳；V1 ``request.json``
  ↔ ADR-006 命令记录双向投影；
- ``v1_config``     V1 配置读 / V2 迁移 / **危险默认值**检测（§14）。

两条不可混淆的红线：

1. **兼容层不挡路**。护栏、外置状态、配置读取的异常一律**吞掉并原样放行**
   （V1 语义：护栏绝不能挡住正常请求）；降级事实用**报告**显式告知，
   绝不静默降级（旧部署位缺 ``_local_guardrails`` 会让 V1 四层能力静默失效）。
2. **冻结面只增不改名**。DSH 插件 4 工具名 / 参数 / 返回结构、
   ``runtime/{heartbeat,request}.json`` 协议、``config.json`` schema、
   ``_local_guardrails`` 导入路径、日志位置，迁移期间**不改名**。

**删除条件：验收 G4 双项目全绿后独立 PR 移除（ADR-011）。**

本文件只做包声明与符号导出，**不在导入期做 IO**。
"""

from __future__ import annotations

from .legacy_paths import (
    LEGACY_DIR_NAME,
    LEGACY_MODULE_NAMES,
    default_skill_dir,
    import_legacy_module,
    import_legacy_module_from_dir,
    last_resolution,
    legacy_dir_state,
    legacy_digest_report,
    repo_fallback_dir,
    resolve_legacy_dir,
    set_repo_fallback_dir,
    try_import_legacy_module,
    try_import_legacy_module_from_dir,
)
from .v1_config import (
    DANGEROUS_RULES,
    PUBLIC_LISTEN_HOSTS,
    V2_ADDITIONS,
    V2_SCHEMA_VERSION,
    is_dangerous_default_change,
    load_v1_config,
    migrate_to_v2,
    unknown_fields_of,
)
from .v1_state import (
    DEFAULT_BASE_URL,
    DEFAULT_INTERNAL_PORT,
    DEFAULT_PROXY_PORT,
    V1_HEARTBEAT_KEYS,
    V1_REQUEST_KEYS,
    project_command_to_v1_request,
    project_v1_request_to_command,
    to_v1_heartbeat,
    write_v1_heartbeat,
)

__all__ = [
    # legacy_paths
    "LEGACY_MODULE_NAMES",
    "LEGACY_DIR_NAME",
    "default_skill_dir",
    "resolve_legacy_dir",
    "last_resolution",
    "legacy_dir_state",
    "legacy_digest_report",
    "import_legacy_module",
    "import_legacy_module_from_dir",
    "try_import_legacy_module",
    "try_import_legacy_module_from_dir",
    "repo_fallback_dir",
    "set_repo_fallback_dir",
    # v1_state
    "V1_HEARTBEAT_KEYS",
    "V1_REQUEST_KEYS",
    "DEFAULT_INTERNAL_PORT",
    "DEFAULT_PROXY_PORT",
    "DEFAULT_BASE_URL",
    "to_v1_heartbeat",
    "write_v1_heartbeat",
    "project_command_to_v1_request",
    "project_v1_request_to_command",
    # v1_config
    "V2_SCHEMA_VERSION",
    "PUBLIC_LISTEN_HOSTS",
    "V2_ADDITIONS",
    "DANGEROUS_RULES",
    "load_v1_config",
    "migrate_to_v2",
    "is_dangerous_default_change",
    "unknown_fields_of",
]
