# -*- coding: utf-8 -*-
"""watchdog.context — V2 上下文引擎子包（WAL + 不可变归档 + 原子 Manifest，ADR-008）。

子模块一览（均为 Python 3.12 标准库实现）：

- ``archive``    不可变归档对象 + SHA256 校验（``ArchiveStore`` / ``ArchiveObject`` / ``ArchiveError``）
- ``manifest``   不可变会话 Manifest + 原子指针切换（``ManifestStore`` / ``Manifest``）
- ``wal``        写前日志（``WriteAheadLog`` / ``WALRecord``）
- ``blocks``     历史块折叠（``BlockFolder``）
- ``summarizer`` 滚动摘要（``Summarizer``）
- ``recall``     原文召回（``RecallService``）
- ``quality``    压缩质量门禁
- ``policy``     压缩策略（``CompactPolicy``）
- ``token``      token 估算
- ``engine``     八步事务编排（``ContextEngine``）

本文件只做包声明，**不在导入期拉起子模块**：``engine`` 有 IO / 线程副作用，
只使用 ``archive`` 的调用方（例如 V1 旧上下文只读导入脚本）不应被牵连。
需要哪个模块就 ``from watchdog.context.<模块> import ...`` 显式导入。
"""

__all__ = [
    "archive",
    "blocks",
    "engine",
    "manifest",
    "policy",
    "quality",
    "recall",
    "summarizer",
    "token",
    "wal",
]
