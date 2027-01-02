# -*- coding: utf-8 -*-
"""watchdog.intelligence.external_state — 外置任务状态服务（转发 V1 冻结实现）。

**转发而非复制**：V1 的 ``watchdog/_local_guardrails/external_state.py`` 是冻结面
（一个字节都不许改）。本模块通过 ``watchdog.compatibility.legacy_paths`` 定位并
import 它，**原样委托** ``run_external_state(body, path, cfg, state_dir, log=None,
think_off=None)``。

**两条不可混淆的红线**（§13 边界）：

1. **外置状态绝不能挡住正常请求**。旧模块缺失 / 抛异常 → **原样放行**
   （返回入参 body 本身），降级事实写进 ``info``（``{"kind": "error", ...}``）。
2. **边界**：外置状态只管**长期任务状态 / 任务契约 / 历史状态 / 循环检测**；
   **会话版本真相归 Context Engine**（§13：两者边界明确，不重复维护会话版本）。
   本模块因此**不提供任何会话版本接口**。
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional, Tuple

from ..compatibility import legacy_paths
from ._loader import LegacyBinding, load_legacy

__all__ = ["ExternalStateService"]


class ExternalStateService:
    """外置状态服务：V2 面 API，内部转发 V1 ``run_external_state``。

    用法::

        svc = ExternalStateService(skill_dir, state_dir=tmpdir)
        body, info = svc.run(body, "/v1/chat/completions", cfg)
    """

    def __init__(self, skill_dir: Optional[str] = None, *,
                 state_dir: Optional[str] = None,
                 legacy_dir: Optional[str] = None):
        """构造服务。

        - ``skill_dir``：V1 契约的技能目录；
        - ``state_dir``：外置状态目录（契约 / 进度 / 摘要的落盘位置）；
        - ``legacy_dir``：**显式指定旧护栏目录**（优先于 ``skill_dir`` 推导）。
        """
        self.skill_dir = skill_dir
        self.legacy_dir = legacy_dir
        self._state_dir = state_dir
        self._binding: Optional[LegacyBinding] = None
        self._last_error: Optional[str] = None
        self._calls = 0
        self._degraded_calls = 0

    # ----------------------------------------------------------------- 内部

    def _binding_now(self) -> LegacyBinding:
        if self.legacy_dir:
            module, error = legacy_paths.try_import_legacy_module_from_dir(
                "external_state", self.legacy_dir)
            return LegacyBinding("external_state", module, error)
        return load_legacy("external_state", self.skill_dir)

    def binding(self) -> LegacyBinding:
        """旧 ``external_state`` 模块绑定（缺失时 ``module=None`` + ``error``）。"""
        if self._binding is None:
            self._binding = self._binding_now()
            if self._binding.error:
                self._last_error = self._binding.error
        return self._binding

    def state_dir(self) -> str:
        """外置状态目录（未显式指定时回落到 V1 口径 ``SKILL_DIR/_STATE``）。"""
        if self._state_dir:
            return str(self._state_dir)
        if self.skill_dir:
            return os.path.join(str(self.skill_dir), "_STATE")
        return os.path.join(legacy_paths.default_skill_dir(), "_STATE")

    # ----------------------------------------------------------------- 公开

    def available(self) -> bool:
        """旧外置状态模块是否可用（可 import 且有 ``run_external_state``）。"""
        binding = self.binding()
        return binding.ok and callable(binding.get("run_external_state"))

    def run(self, body: Any, path: str, config: Dict[str, Any], *,
            log=None, think_off=None,
            state_dir: Optional[str] = None) -> Tuple[Any, Optional[Dict[str, Any]]]:
        """执行外置状态 → ``(body, info)``。

        - 正常：``info`` 是 V1 的 info dict（``None`` 表示本轮无改动）；
        - 旧模块不可用 / 抛异常：**原样返回入参 body**，``info`` 为
          ``{"kind": "error", "error": <原因>, "degraded": True}``。

        **异常绝不外泄**（外置状态绝不能挡住正常请求）。
        """
        self._calls += 1
        binding = self.binding()
        if not binding.ok or not callable(binding.get("run_external_state")):
            self._degraded_calls += 1
            reason = binding.error or "旧外置状态模块不可用"
            self._last_error = reason
            if callable(log):
                try:
                    log("外置状态降级（%s），原样放行" % reason)
                except Exception:                                  # noqa: BLE001
                    pass
            return body, {"kind": "error", "error": reason, "degraded": True}

        target_dir = state_dir or self.state_dir()
        try:
            new_body, info = binding.get("run_external_state")(
                body, path, config, target_dir, log=log, think_off=think_off)
            return new_body, info
        except Exception as exc:                                  # noqa: BLE001
            self._degraded_calls += 1
            reason = "%s: %s" % (type(exc).__name__, exc)
            self._last_error = reason
            if callable(log):
                try:
                    log("外置状态异常，原样放行：%s" % reason)
                except Exception:                                  # noqa: BLE001
                    pass
            return body, {"kind": "error", "error": reason, "degraded": True}

    def load_state(self) -> Dict[str, Any]:
        """读取外置状态 → ``{"contract","progress","summary","raw_progress"}``。

        旧模块不可用 → 返回四个空值（**不抛**），原因记入 ``last_error()``。
        """
        binding = self.binding()
        func = binding.get("load_state")
        if func is None or not callable(func):
            self._last_error = binding.error or "旧模块 external_state 缺少 load_state 入口"
            return {"contract": "", "progress": "", "summary": "", "raw_progress": {}}
        try:
            state = func(self.state_dir())
            if isinstance(state, dict):
                out = dict(state)
                out.setdefault("contract", "")
                out.setdefault("progress", "")
                out.setdefault("summary", "")
                out.setdefault("raw_progress", {})
                return out
            return {"contract": "", "progress": "", "summary": "", "raw_progress": {}}
        except Exception as exc:                                  # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            return {"contract": "", "progress": "", "summary": "", "raw_progress": {}}

    def state(self) -> Dict[str, Any]:
        """能力与降级状态报告（显式降级口）。"""
        directory = self.legacy_dir or legacy_paths.resolve_legacy_dir(self.skill_dir)
        legacy = legacy_paths.legacy_dir_state(self.skill_dir, directory=directory)
        return {
            "available": self.available(),
            "degraded": bool(legacy.get("degraded")) or not self.binding().ok,
            "source": legacy.get("source"),
            "path": legacy.get("path"),
            "deployed_path": legacy.get("deployed_path"),
            "missing_modules": list(legacy.get("missing_modules") or []),
            "mismatched_modules": list(legacy.get("mismatched_modules") or []),
            "state_dir": self.state_dir(),
            "last_error": self._last_error,
            "calls": self._calls,
            "degraded_calls": self._degraded_calls,
        }

    def last_error(self) -> Optional[str]:
        """最近一次降级原因（None = 从未降级）。"""
        return self._last_error
