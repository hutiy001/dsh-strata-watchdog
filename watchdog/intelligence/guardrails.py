# -*- coding: utf-8 -*-
"""watchdog.intelligence.guardrails — 护栏服务（V2 面 API，转发 V1 冻结实现）。

**转发而非复制**：本模块**不重写**护栏算法。V1 的
``watchdog/_local_guardrails/guardrails.py`` 是冻结面（一个字节都不许改），
本模块通过 ``watchdog.compatibility.legacy_paths`` 定位并 import 它，然后
**原样委托** ``run_guardrails(body, path, cfg, log=None, think_off=None)``。

**两条不可混淆的红线**：

1. **护栏绝不能挡住正常请求**（V1 语义）。旧模块缺失 / 抛异常 → **原样放行**
   （返回入参 body 本身），并把降级事实写进 ``info``（``{"kind": "error", ...}``）。
2. **降级必须显式**。旧护栏目录缺件时 ``state()`` 报 ``degraded=True``，
   而不是安静地什么都不做（旧部署位缺 ``_local_guardrails`` 会让 V1 四层能力
   静默失效 —— 这正是本模块要显式报告的东西）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..compatibility import legacy_paths
from ._loader import LegacyBinding, load_legacy

__all__ = ["GuardrailsService"]


class GuardrailsService:
    """护栏服务：V2 面 API，内部转发 V1 ``run_guardrails``。

    用法::

        svc = GuardrailsService(skill_dir)
        body, info = svc.run(body, "/v1/chat/completions", cfg)
        if info and info.get("kind") == "error":
            ...  # 降级事实已显式报告
    """

    def __init__(self, skill_dir: Optional[str] = None, *,
                 legacy_dir: Optional[str] = None):
        """构造服务。

        - ``skill_dir``：V1 契约的技能目录（``SKILL_DIR.parent`` 即旧护栏目录位置）；
        - ``legacy_dir``：**显式指定旧护栏目录**（优先于 ``skill_dir`` 推导），
          便于测试与多实例部署。
        """
        self.skill_dir = skill_dir
        self.legacy_dir = legacy_dir
        self._binding: Optional[LegacyBinding] = None
        self._last_error: Optional[str] = None
        self._calls = 0
        self._degraded_calls = 0

    # ----------------------------------------------------------------- 内部

    def _resolve_dir(self) -> str:
        if self.legacy_dir:
            return self.legacy_dir
        return legacy_paths.resolve_legacy_dir(self.skill_dir)

    def _binding_now(self) -> LegacyBinding:
        """取得旧模块绑定（指定了 ``legacy_dir`` 时按目录加载，否则按 V1 契约解析）。"""
        if self.legacy_dir:
            module, error = legacy_paths.try_import_legacy_module_from_dir(
                "guardrails", self.legacy_dir)
            return LegacyBinding("guardrails", module, error)
        return load_legacy("guardrails", self.skill_dir)

    def binding(self) -> LegacyBinding:
        """旧 ``guardrails`` 模块绑定（缺失时 ``module=None`` + ``error``）。"""
        if self._binding is None:
            self._binding = self._binding_now()
            if self._binding.error:
                self._last_error = self._binding.error
        return self._binding

    # ----------------------------------------------------------------- 公开

    def available(self) -> bool:
        """旧护栏模块是否可用（可 import 且有 ``run_guardrails``）。"""
        binding = self.binding()
        return binding.ok and callable(binding.get("run_guardrails"))

    def run(self, body: Any, path: str, config: Dict[str, Any], *,
            log=None, think_off=None) -> Tuple[Any, Optional[Dict[str, Any]]]:
        """执行护栏 → ``(body, info)``。

        - 正常：``info`` 是 V1 的 info dict（``None`` 表示本轮无改动）；
        - 旧模块不可用 / 抛异常：**原样返回入参 body**，``info`` 为
          ``{"kind": "error", "error": <原因>, "degraded": True}``。

        **异常绝不外泄**（护栏绝不能挡住正常请求）。
        """
        self._calls += 1
        binding = self.binding()
        if not binding.ok or not callable(binding.get("run_guardrails")):
            self._degraded_calls += 1
            reason = binding.error or "旧护栏模块不可用"
            self._last_error = reason
            if callable(log):
                try:
                    log("护栏降级（%s），原样放行" % reason)
                except Exception:                                  # noqa: BLE001
                    pass
            return body, {"kind": "error", "error": reason, "degraded": True}

        try:
            new_body, info = binding.get("run_guardrails")(
                body, path, config, log=log, think_off=think_off)
            return new_body, info
        except Exception as exc:                                  # noqa: BLE001
            self._degraded_calls += 1
            reason = "%s: %s" % (type(exc).__name__, exc)
            self._last_error = reason
            if callable(log):
                try:
                    log("护栏异常，原样放行：%s" % reason)
                except Exception:                                  # noqa: BLE001
                    pass
            return body, {"kind": "error", "error": reason, "degraded": True}

    def state(self) -> Dict[str, Any]:
        """能力与降级状态（来自 ``legacy_dir_state``）。

        结构::

            {"available": bool, "degraded": bool, "source": ...,
             "path": ..., "missing_modules": [...], "mismatched_modules": [...],
             "modules": {...}, "last_error": str|None,
             "calls": int, "degraded_calls": int}
        """
        binding = self.binding()
        legacy = legacy_paths.legacy_dir_state(self.skill_dir,
                                               directory=self._resolve_dir())
        return {
            "available": self.available(),
            "degraded": bool(legacy.get("degraded")) or not binding.ok,
            "source": legacy.get("source"),
            "path": legacy.get("path"),
            "deployed_path": legacy.get("deployed_path"),
            "missing_modules": list(legacy.get("missing_modules") or []),
            "mismatched_modules": list(legacy.get("mismatched_modules") or []),
            "modules": legacy.get("modules"),
            "last_error": self._last_error,
            "calls": self._calls,
            "degraded_calls": self._degraded_calls,
        }

    def markers(self) -> Dict[str, str]:
        """V1 的标记常量（``RULES_MARK`` / ``GATE_MARK`` / ``GOAL_MARK``）。

        供调用方拼装与 V1 一致的文案；旧模块缺失时返回空串。
        """
        binding = self.binding()
        out: Dict[str, str] = {}
        for key in ("RULES_MARK", "GATE_MARK", "GOAL_MARK"):
            value = binding.get(key)
            out[key] = str(value) if value else ""
        return out

    def chat_paths(self) -> Tuple[str, ...]:
        """V1 的 chat 路径白名单（``CHAT_PATHS``）。"""
        binding = self.binding()
        value = binding.get("CHAT_PATHS")
        return tuple(value) if value else ()

    def last_error(self) -> Optional[str]:
        """最近一次降级原因（None = 从未降级）。"""
        return self._last_error
