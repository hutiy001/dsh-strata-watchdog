# -*- coding: utf-8 -*-
"""watchdog.adapters — 平台适配层（规范 §15 `adapters/`）。

STRATA 与 llama 的差异**只允许出现在这一层**：Context Engine、Data Plane、
Control Plane 都只依赖注入的回调/协议，不认识具体引擎的可执行文件、端口、
chat template 差异。

共享模块（``watchdog/context``、``watchdog/intelligence``、``watchdog/proxy``）
变更后必须同时跑 STRATA 与 llama 两套回归（规范 §13 末条）。
"""

__all__ = ["strata"]
