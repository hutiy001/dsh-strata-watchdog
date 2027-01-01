#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""POSIX 模拟运行器（**测试辅助，不进 CI**）。

用途：在没有 WSL / docker 的 Windows 机器上，模拟「CPython 运行在 POSIX」
来验证 `watchdog/scripts/watchdog_service.py` 在 POSIX 上的可导入性与行为。

模拟方式（关键：只换 `sys.modules["os"]` 里 `name` 的取值，不动真 os）：
  1. **先**预热标准库（pathlib / tempfile / shutil / socket / subprocess /
     urllib.* / http.server）—— 这些模块在 import 期就按 `os.name` 绑定了
     平台分支，事后改 `os.name` 会让它们炸（实测 `PosixPath` / `_raw_paths`）。
  2. 把 `sys.modules["os"]` 换成一份 `name="posix"` 的代理模块（其余属性全部
     转发给真 os），`ctypes.WinDLL` 删除（POSIX 上 CPython 根本不定义它）。
  3. 用 runpy 以 `__main__` 跑目标脚本。

用法：
    python watchdog/tests/posix_sim_harness.py watchdog/scripts/selftest_strata_blocks.py
"""
from __future__ import annotations

import importlib.util
import runpy
import sys
import types

# 1) 预热标准库（import 期会按 os.name 分支的东西）
import http.server  # noqa: F401
import pathlib  # noqa: F401
import shutil  # noqa: F401
import socket  # noqa: F401
import subprocess  # noqa: F401
import tempfile  # noqa: F401
import urllib.error  # noqa: F401
import urllib.parse  # noqa: F401
import urllib.request  # noqa: F401

import ctypes  # noqa: E402
import os as _real_os  # noqa: E402


def install_posix_os() -> None:
    """把 sys.modules["os"] 换成 name="posix" 的代理，并摘掉 ctypes.WinDLL。"""
    proxy = types.ModuleType("os")
    proxy.__dict__.update(_real_os.__dict__)
    proxy.name = "posix"
    sys.modules["os"] = proxy
    if hasattr(ctypes, "WinDLL"):
        del ctypes.WinDLL


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法: posix_sim_harness.py <script> [args...]", file=sys.stderr)
        return 2
    install_posix_os()
    target = argv[1]
    spec = importlib.util.spec_from_file_location("__posix_sim_main__", target)
    if spec is None or spec.loader is None:
        print("无法加载 %s" % target, file=sys.stderr)
        return 2
    module = importlib.util.module_from_spec(spec)
    sys.modules["__posix_sim_main__"] = module
    try:
        spec.loader.exec_module(module)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
