# -*- coding: utf-8 -*-
"""watchdog.intelligence._loader — 智能层加载 V1 冻结实现的**唯一入口**。

**架构口径（ADR-011 决策 2 + §13）**：V1 的四层能力实现
（``guardrails.py`` / ``external_state.py`` / ``compact_blocks.py`` /
``compact_archive.py``）是**冻结面**，**一个字节都不许改**。V2 智能层
（``watchdog/intelligence/``）**只做转发**：通过
``watchdog.compatibility.legacy_paths`` 定位并导入旧实现，然后调用它的函数。

**不复制逻辑**是这里唯一的实现纪律：

- 旧模块能 import → 直接用它的公开函数与私有函数（``_repeat_state`` /
  ``_flood_state`` / ``_first_task`` / ``_sticky_*`` 等）；
- 旧模块**不能** import（缺件 / 目录不存在 / 语法错误）→ 返回 ``None`` +
  原因字符串，**由调用方显式报告降级**，**绝不让异常冒泡挡住正常请求**
  （V1 语义：护栏绝不能挡住正常请求）。

本模块不做 IO 之外的任何事，也不缓存模块对象（每次调用按需 import，
``sys.modules`` 命中时零成本）。
"""

from __future__ import annotations

from types import ModuleType
from typing import Any, Dict, Optional, Tuple

from ..compatibility import legacy_paths

__all__ = [
    "load_legacy",
    "legacy_call",
    "legacy_attr",
    "LegacyBinding",
]


class LegacyBinding:
    """一次旧模块绑定的结果：``module`` 可为 None（降级），``error`` 说明原因。"""

    __slots__ = ("module", "error", "name")

    def __init__(self, name: str, module: Optional[ModuleType], error: Optional[str]):
        self.name = name
        self.module = module
        self.error = error

    @property
    def ok(self) -> bool:
        return self.module is not None

    def get(self, attr: str) -> Optional[Any]:
        """取旧模块上的属性（可能不存在 → None）。"""
        if self.module is None:
            return None
        return getattr(self.module, attr, None)

    def call(self, attr: str, *args, **kwargs):
        """调用旧模块上的函数；缺失 / 抛异常 → ``(None, 原因)`` 二元组。

        返回 ``(结果, error)``；``error`` 非 None 表示**降级**（结果不可信）。
        """
        func = self.get(attr)
        if func is None or not callable(func):
            return None, "旧模块 %s 没有可用入口 %s" % (self.name, attr)
        try:
            return func(*args, **kwargs), None
        except Exception as exc:                                   # noqa: BLE001
            return None, "%s: %s" % (type(exc).__name__, exc)

    def __repr__(self) -> str:                                     # pragma: no cover
        return "LegacyBinding(name=%r, ok=%s, error=%r)" % (self.name, self.ok, self.error)


def load_legacy(name: str, skill_dir: Optional[str] = None) -> LegacyBinding:
    """加载旧模块并包成 ``LegacyBinding``（失败不抛，返回降级信息）。"""
    module, error = legacy_paths.try_import_legacy_module(name, skill_dir)
    return LegacyBinding(name, module, error)


def legacy_call(name: str, attr: str, *args, skill_dir: Optional[str] = None,
                **kwargs) -> Tuple[Any, Optional[str]]:
    """一步到位：加载旧模块并调用其入口 → ``(结果, error)``。"""
    binding = load_legacy(name, skill_dir)
    if not binding.ok:
        return None, binding.error
    return binding.call(attr, *args, **kwargs)


def legacy_attr(name: str, attr: str, skill_dir: Optional[str] = None,
                default: Any = None) -> Any:
    """取旧模块上的常量 / 函数（缺失 → ``default``）。"""
    binding = load_legacy(name, skill_dir)
    value = binding.get(attr)
    return default if value is None else value


def binding_state(binding: LegacyBinding, skill_dir: Optional[str] = None
                  ) -> Dict[str, Any]:
    """把绑定状态折成可报告的 dict（供 ``state()`` / 日志使用）。"""
    return {
        "module": binding.name,
        "available": binding.ok,
        "error": binding.error,
        "legacy": legacy_paths.legacy_dir_state(skill_dir),
    }
