# -*- coding: utf-8 -*-
"""watchdog.adapters.strata — STRATA 平台适配层（规范 §15 `adapters/strata/`）。

**平台差异只允许出现在这一层**：Context Engine / Data Plane 只依赖注入的回调，
不知道 STRATA 的端口、模型别名表、chat template 口径。

当前提供：

- ``summarize.py``  ``make_summarize_fn(...)``：把「一段文本 → 一段摘要」
  的模型调用接到 STRATA 的 ``/v1/chat/completions``（与 V1 `summarize_with` 同口径：
  ``chat_template_kwargs.enable_thinking=False``、超时后砍半重试、失败返回空串由
  上层走确定性骨架兜底）。
- ``status.py``  模型表解析 + 驻留取证 + 模型目录合成：
  ``model_table`` / ``model_names`` / ``pick_model`` / ``effective_server`` /
  ``engine_model_identity`` / ``resolve_model_identity`` / ``merged_models`` /
  ``codex_models_catalog`` 与 ``StatusService``（只打引擎内部口 11501 的
  ``/v1/status`` + ``/v1/models``；**自己合成 ``resident``**，因为上游 status
  没有该字段；证据缺失时给 ``None`` 交状态机判 UNKNOWN，不猜 READY）。
"""

__all__ = ["status", "summarize"]
