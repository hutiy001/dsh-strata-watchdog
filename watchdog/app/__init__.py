# -*- coding: utf-8 -*-
"""watchdog.app — 启动装配层（规范 §15 `app/`：bootstrap / application / dependency wiring）。

这里是**唯一**允许把「具体实现」拼装起来的地方：配置文件、引擎、策略、
适配器、数据面在此汇合。上层模块（control / lifecycle / proxy）只接受
构造好的对象，不自己 `import` 具体实现。

当前提供：

- ``wiring.build_context_service(...)``：按配置构造 Context Engine + 数据面钩子，
  返回一个持有引擎、钩子与运行目录的小对象，供 DataPlaneConfig 注入。
- ``bootstrap.bootstrap(...)``：配置快照 + ContextService + 护栏/外置状态 facade
  的最小装配，返回 BootstrapResult。
- ``application.Application`` / ``application.main()``：进程级装配与运行入口
  （数据面 11500 / 管理面 11502 / 生命周期状态机）。
"""

__all__ = ["wiring", "bootstrap", "application"]
