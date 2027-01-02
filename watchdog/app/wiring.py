# -*- coding: utf-8 -*-
"""watchdog.app.wiring — 依赖装配（规范 §15 `app/dependency wiring`）。

把「配置 → 策略 → Context Engine → 数据面钩子」这条链一次拼好，
其它模块不自己 import 具体实现。

配置口径与 V1 一致：

- 压缩策略读 ``proxy.auto_compact``（`CompactPolicy.from_config`）；
- 模型 ctx 读 ``models.<key>.ctx_size``（V1 `config.json` 的口径），缺失回落 131072；
- 运行目录（V2 的 WAL / 归档 / Manifest / 召回账本都在它下面）::

      <runtime_dir>/context/
          wal/          写前日志
          archive/      不可变归档对象
          manifests/    会话清单 + current 指针
          blocks/       历史块缓存
          cache/        摘要缓存
          recall/       召回账本

目录名与 V1 ``compact_archive.jsonl`` 不同是**有意的**：V2 改成多对象不可变归档
（ADR-008），V1 的单文件账本由 `watchdog/scripts/import_legacy_context.py`
只读导入，不做双写。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from ..context.engine import ContextEngine
from ..context.hook import ContextHook
from ..context.policy import CompactPolicy

__all__ = ["ContextService", "build_context_service", "model_ctx_size"]

#: 模型 ctx 缺失时的兜底（V1 `config.json` 的 STRATA 模型都是 131072）。
DEFAULT_CTX_SIZE = 131072


def model_ctx_size(config: Optional[Dict[str, Any]], model: str) -> int:
    """从配置里查某个模型的 ctx 长度。

    查找口径（与 V1 `model_table()` 一致）：先按 `models` 表里的 key / `model_id` /
    `alias` 三个名字匹配，命中取 ``ctx_size``；查不到回落 131072。
    """
    if not isinstance(config, dict):
        return DEFAULT_CTX_SIZE
    models = config.get("models")
    if not isinstance(models, dict):
        return DEFAULT_CTX_SIZE
    wanted = str(model or "")
    for key, item in models.items():
        if not isinstance(item, dict):
            continue
        names = {str(key)}
        if item.get("model_id"):
            names.add(str(item["model_id"]))
        alias = item.get("alias")
        if isinstance(alias, str):
            names.update(part.strip() for part in alias.split(",") if part.strip())
        if wanted and wanted in names:
            try:
                return int(item.get("ctx_size") or DEFAULT_CTX_SIZE)
            except (TypeError, ValueError):
                return DEFAULT_CTX_SIZE
    return DEFAULT_CTX_SIZE


@dataclass
class ContextService:
    """装配好的上下文服务：引擎 + 数据面钩子。"""

    engine: ContextEngine
    hook: ContextHook
    root: str
    policy: CompactPolicy
    started_at: float = field(default_factory=time.time)

    # ------------------------------------------------------------ 快照

    def snapshot(self) -> Dict[str, Any]:
        """诊断快照（不含任何用户正文/令牌）。"""
        return {
            "root": self.root,
            "policy": self.policy.to_dict(),
            "engine_stats": dict(self.engine.stats),
            "hook_stats": dict(self.hook.stats),
            "uptime_sec": round(time.time() - self.started_at, 1),
        }

    def recover(self) -> Dict[str, Any]:
        """启动恢复：扫描未完成事务，按 WAL + Manifest 确定性提交/回滚（§10.2 第 6 条）。"""
        return self.engine.recover()


def build_context_service(config: Optional[Dict[str, Any]] = None,
                          runtime_dir: str = "runtime",
                          *,
                          summarize_fn: Optional[Callable[[str], str]] = None,
                          tokenizer: Optional[Callable[[str], Any]] = None,
                          note: Optional[Callable[[str], None]] = None,
                          instance_id: str = "",
                          enabled: Optional[bool] = None,
                          capacity_gate: Optional[Callable[[], bool]] = None,
                          cache_write_allowed_fn: Optional[Callable[[], bool]] = None) -> ContextService:
    """按配置装配 Context Engine 与数据面钩子。

    参数
    ----
    config:        整份配置（``proxy.auto_compact`` / ``models`` 都从这里读）。
    runtime_dir:   运行根目录；上下文数据落在 ``<runtime_dir>/context``。
    summarize_fn:  摘要模型调用回调（由 `watchdog.adapters.strata.summarize` 注入）。
    tokenizer:     精确 token 计数回调（可选；不给就按估算走）。
    enabled:       覆盖 ``proxy.auto_compact.enabled``；None = 跟随配置。
    """
    config = config if isinstance(config, dict) else {}
    policy = CompactPolicy.from_config(config)
    if enabled is not None:
        policy = policy.with_overrides(enabled=bool(enabled))

    root = os.path.abspath(os.path.join(runtime_dir, "context"))
    engine = ContextEngine(
        root,
        policy=policy,
        config=config,
        summarize_fn=summarize_fn,
        tokenizer=tokenizer,
        model_ctx_fn=lambda model: model_ctx_size(config, model),
        instance_id=instance_id,
        capacity_gate=capacity_gate,
        cache_write_allowed_fn=cache_write_allowed_fn,
    )
    # 注意：hook 的 enabled 只控制**是否压缩**，不控制**是否规范化**。
    # 关压缩时钩子仍会合并多条 system（否则 Qwen 模板 500），
    # 所以这里恒为 True；压缩开关由 engine.policy.enabled 决定（engine 侧
    # 先规范化、再按 policy.enabled 决定压不压）。
    hook = ContextHook(engine, enabled=True, note=note)
    return ContextService(engine=engine, hook=hook, root=root, policy=policy)
