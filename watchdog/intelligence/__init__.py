# -*- coding: utf-8 -*-
"""watchdog.intelligence — **推理期智能层**（规范 §13 / §15 目标结构）。

本包是 §15 目标结构里的智能层，五个子模块对应五类**推理期干预**：

- ``guardrails``     护栏服务（重复调用 / 重复回答 / 思考淹没 / 目标偏离 / 幂等规则注入）
- ``repeat``         重复与思考淹没的**检测**（转发 V1 私有入口）
- ``reasoning``      思考参数适配 + 粘性关思考
- ``goals``          目标锚定 / 目标偏离的确定性信号
- ``external_state`` 外置任务状态（契约 / 进度 / 摘要 / 循环检测）

**边界（§13，不可混淆）**：

1. **Guardrails / External State 只做推理期干预**，在请求转发前决定「要不要
   改一改这次请求」；
2. **本层不拥有压缩事务，也不拥有会话版本真相** —— **Context Engine**
   （``watchdog/context/``）拥有会话版本与压缩事务；两者**不重复维护**
   会话版本（§13：与 Context Engine 明确边界，避免重复维护会话版本）。

**转发而非复制（ADR-011 决策 2）**：V1 的四层能力实现（``guardrails.py`` /
``external_state.py`` / ``compact_blocks.py`` / ``compact_archive.py``）是
**冻结面**，**一个字节都不许改**；本包**通过
``watchdog.compatibility.legacy_paths`` 转发**到它们，**不复制逻辑**。
旧实现不可用时**降级不挡路**（原样放行）并**显式报告**降级事实。

本文件只做包声明与符号导出，**不在导入期做 IO**。
"""

from __future__ import annotations

from .external_state import ExternalStateService
from .goals import detect_goal_drift, first_task, goal_mark, reinject_goal
from .guardrails import GuardrailsService
from .reasoning import ReasoningAdapter
from .repeat import detect_reasoning_flood, detect_repeat

__all__ = [
    "GuardrailsService",
    "ExternalStateService",
    "ReasoningAdapter",
    "detect_repeat",
    "detect_reasoning_flood",
    "first_task",
    "reinject_goal",
    "detect_goal_drift",
    "goal_mark",
]
