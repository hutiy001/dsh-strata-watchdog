# -*- coding: utf-8 -*-
"""watchdog.intelligence.reasoning — 思考参数适配 + 粘性关思考（转发 V1 冻结实现）。

**转发而非复制**：

- ``think_off`` 的**写入口径**与 V1 ``watchdog_service.py`` 的 ``_think_off`` 闭包
  完全一致：``body["chat_template_kwargs"]["enable_thinking"] = False``；
  **已经关着就不改**（返回 False = 本次没有发生修改）→ 天然幂等。
- 粘性关思考的**计数器**住在 V1 ``guardrails.py`` 的模块级 ``_STICKY`` 字典里
  （``_sticky_set`` / ``_sticky_take`` / ``_sticky_clear``）。本类**转发**这三个
  私有入口 —— 不另建一份计数器，否则 llama 与 STRATA 两个守夜人（以及 V1 与
  V2 的同一进程内）会各算各的，粘性轮数立刻对不上。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from ._loader import LegacyBinding, load_legacy

__all__ = ["ReasoningAdapter"]


class ReasoningAdapter:
    """思考参数适配器（V2 面 API）。

    - ``think_off(body)``：把请求体的思考开关关掉 → 返回**是否发生修改**
      （已关则 False，**幂等**）；
    - ``sticky_turns(model)``：剩余粘性关思考轮数（转发 ``_sticky_take`` 的语义：
      取出并递减）；
    - ``note_hit(model, turns)``：命中护栏后续期粘性（转发 ``_sticky_set``）；
    - ``clear(model)``：清掉粘性（转发 ``_sticky_clear``）。
    """

    def __init__(self, skill_dir: Optional[str] = None, *,
                 legacy_dir: Optional[str] = None):
        self.skill_dir = skill_dir
        self.legacy_dir = legacy_dir
        self._binding: Optional[LegacyBinding] = None
        self._last_error: Optional[str] = None

    # ----------------------------------------------------------------- 内部

    def _binding_now(self) -> LegacyBinding:
        if self.legacy_dir:
            from ..compatibility import legacy_paths
            module, error = legacy_paths.try_import_legacy_module_from_dir(
                "guardrails", self.legacy_dir)
            return LegacyBinding("guardrails", module, error)
        return load_legacy("guardrails", self.skill_dir)

    def binding(self) -> LegacyBinding:
        """旧 ``guardrails`` 绑定（缺失时 ``module=None`` + ``error``）。"""
        if self._binding is None:
            self._binding = self._binding_now()
            if self._binding.error:
                self._last_error = self._binding.error
        return self._binding

    # ----------------------------------------------------------------- 公开

    def think_off(self, body: Dict[str, Any]) -> bool:
        """把 ``body`` 的思考开关关掉 → 返回**是否发生修改**。

        口径与 V1 ``_think_off`` 闭包逐字一致::

            kw = dict(body.get("chat_template_kwargs") or {})
            if kw.get("enable_thinking") is not False:
                kw["enable_thinking"] = False
                body["chat_template_kwargs"] = kw
                return True
            return False

        → **幂等**：第二次调用返回 False（已关则不动）。
        """
        if not isinstance(body, dict):
            return False
        kwargs = body.get("chat_template_kwargs")
        kwargs = dict(kwargs) if isinstance(kwargs, dict) else {}
        if kwargs.get("enable_thinking") is False:
            return False
        kwargs["enable_thinking"] = False
        body["chat_template_kwargs"] = kwargs
        return True

    def sticky_turns(self, model: str) -> int:
        """剩余粘性关思考轮数（转发 V1 ``_sticky_take``：取出并递减）。

        旧模块不可用 → 返回 0（**不粘性**），原因记入 ``last_error()``。
        """
        binding = self.binding()
        func = binding.get("_sticky_take")
        if func is None or not callable(func):
            self._last_error = binding.error or "旧模块 guardrails 缺少 _sticky_take 入口"
            return 0
        try:
            return int(func(str(model)) or 0)
        except Exception as exc:                               # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            return 0

    def note_hit(self, model: str, turns: int) -> int:
        """命中护栏后续期粘性关思考（转发 V1 ``_sticky_set``）→ 续期后的轮数。

        ``turns <= 0`` 时**不续期**（与 V1 ``_sticky_set`` 语义一致）。
        """
        binding = self.binding()
        func = binding.get("_sticky_set")
        if func is None or not callable(func):
            self._last_error = binding.error or "旧模块 guardrails 缺少 _sticky_set 入口"
            return 0
        try:
            func(str(model), int(turns))
        except Exception as exc:                               # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            return 0
        # 续期后读回剩余轮数（不再递减）
        peek = binding.get("_STICKY")
        if isinstance(peek, dict):
            try:
                return int(peek.get(str(model), 0) or 0)
            except Exception:                                  # noqa: BLE001
                return 0
        return int(turns)

    def clear(self, model: str) -> None:
        """清掉该模型的粘性关思考（转发 V1 ``_sticky_clear``）。"""
        binding = self.binding()
        func = binding.get("_sticky_clear")
        if func is None or not callable(func):
            self._last_error = binding.error or "旧模块 guardrails 缺少 _sticky_clear 入口"
            return
        try:
            func(str(model))
        except Exception as exc:                               # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)

    def last_error(self) -> Optional[str]:
        """最近一次降级原因（None = 从未降级）。"""
        return self._last_error

    def available(self) -> bool:
        """旧粘性入口是否可用。"""
        binding = self.binding()
        return (binding.ok and callable(binding.get("_sticky_take"))
                and callable(binding.get("_sticky_set"))
                and callable(binding.get("_sticky_clear")))
