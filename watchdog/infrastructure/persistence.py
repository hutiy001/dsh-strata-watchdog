# -*- coding: utf-8 -*-
"""watchdog.infrastructure.persistence — 原子落盘 / 读取 / 容量保护（规范 §14）。

本模块是基础设施层的**落盘原语**，供配置、状态快照、事件日志、归档共同复用：
所有写路径都是「临时文件 → fsync → `os.replace` 原子切换」，读者永远看到
完整旧版本或完整新版本，不会看到半截文件。

原子切换由本模块的 `replace_with_retry()` 统一承担：Windows 上当**目标文件
正被另一个 replace 独占**时，落败方会拿到 `PermissionError: [WinError 5]
拒绝访问`。这是文件系统的既有行为，不是调用方的逻辑错误，因此由原语做
有限次退避重试；重试耗尽则**原样抛出**（不吞错、不假装写成功）。

临时文件名由 `unique_tmp_path()` 统一生成：带 pid + **进程级单调递增序号**，
保证同一进程内多个线程不会写同一个临时文件（否则会互相截断，写出半截内容）。

为什么不是线程 ident（2027-01-02 实测修正）：CPython 的
`threading.get_ident()` 返回的是**可复用**的线程 id —— 线程退出后该 id 会被
后续新线程重新分配。实测：连续创建 8 个线程时只有 2 个不同 ident
（`AssertionError: 2 != 8`），两个存活线程因此共用同一个临时文件名 → 互相
截断，正是本原语要防的那种故障。故改用「进程级单调递增计数器」
（`itertools.count` + 锁）：序号永不复用，
且必须是**全局**的 —— 每线程各一个计数器的话两个线程都从 1 开始，仍会撞名。

三个读接口刻意区分「严格」与「宽松」（§14 的两条读法）：

- `read_json(path)`            损坏 → 抛 `ValueError`（带路径）：调用方**必须**处理。
- `read_json_or(path, default)` 损坏 → 返回 default 并记 warning 到 logger：
  用于「读不到就退化成空」的只读路径。
- `read_json_safe(path)`       损坏 → 返回 `(value, error_str)`：需要区分
  「不存在」与「损坏」时用。

容量保护 `capacity_guard()` 的口径（§14「磁盘不足时优先保护状态与原文归档」）：
**只报告，不删除**。空间不足时返回一个明确的 `ok=False` 报告，列出受保护路径
与缺口字节数，由上层决定先清理哪里；本函数**不碰任何文件**。

只依赖 Python 3.12 标准库（ADR-012）。
"""

from __future__ import annotations

import errno
import hashlib
import itertools
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "capacity_guard",
    "ensure_dir",
    "file_digest",
    "free_bytes",
    "read_json",
    "read_json_or",
    "read_json_safe",
    "replace_with_retry",
    "unique_tmp_path",
]

_LOG = logging.getLogger("watchdog.infrastructure.persistence")

#: 读取 JSON 的字节数上限（防止误读超大文件拖垮进程）
_MAX_JSON_BYTES = 64 * 1024 * 1024

#: 原子替换遇到 Windows 独占冲突（PermissionError）时的默认重试次数
DEFAULT_REPLACE_ATTEMPTS = 12

#: 原子替换重试的退避基数（秒）；第 n 次重试等待 `backoff_sec * n`
DEFAULT_REPLACE_BACKOFF_SEC = 0.01


# --------------------------------------------------------------------- 写

def ensure_dir(path: str) -> str:
    """确保目录存在，返回绝对路径。"""
    target = os.path.abspath(os.fspath(path))
    os.makedirs(target, exist_ok=True)
    return target


_TMP_SEQ_GUARD = threading.Lock()
_TMP_SEQ = itertools.count(1)


def _next_tmp_seq() -> int:
    """返回进程级下一个临时名序号（单调递增，永不复用）。

    必须是**进程级**的：每线程各一个计数器的话，两个线程的计数器都从 1
    开始，仍会撞名（那正是本原语要防的故障）。

    为什么不用 ``threading.get_ident()``：CPython 会回收并重新分配已退出线程的
    ident，实测连续创建 8 个线程只有 2 个不同 ident → 存活线程共用临时名 →
    互相截断（2027-01-02 POSIX CI 腿实测证据，见模块 docstring）。
    """
    with _TMP_SEQ_GUARD:
        return next(_TMP_SEQ)


def unique_tmp_path(target: str, *, suffix: str = "") -> str:
    """生成同目录下**进程内唯一**的临时文件路径。

    Windows 上两个线程写同一个临时文件会互相截断（写出一半就被另一个线程
    覆盖），因此临时名必须带 pid + 唯一序号。命名沿用既有约定
    ``<目标>.tmp-<pid>-<序号>``（与 ``watchdog/resources/gpu_coordinator.py``
    的写法一致；那里的 ident 写法见该文件内注释说明）。

    注意：**不要**用 ``threading.get_ident()`` 做唯一性来源 —— 它可被复用
    （见模块 docstring 的实测说明）。这里用**进程级**单调递增计数器：
    计数器必须是全局的而不是每线程各一份，否则两个线程各自的计数器都从 1
    开始，仍会撞名。
    """
    return "%s.tmp-%d-%d%s" % (os.fspath(target), os.getpid(),
                                _next_tmp_seq(), suffix)


def replace_with_retry(src: str, dst: str, *, attempts: int = DEFAULT_REPLACE_ATTEMPTS,
                       backoff_sec: float = DEFAULT_REPLACE_BACKOFF_SEC) -> None:
    """原子替换（`os.replace`），并吸收 Windows 的独占冲突。

    实测（Windows）：单线程 3000 次零失败；双线程 300 轮命中 146 次
    `PermissionError: [WinError 5] 拒绝访问` —— 目标文件正被另一个 replace
    独占时落败方必然拿到这个错。这是文件系统的既有行为，不是调用方的逻辑
    错误，所以由本原语做**有限次退避重试**（默认 12 次，线性退避）。

    语义约定：

    - 只重试 `PermissionError`；其它 `OSError`（磁盘满、只读、句柄错误等）
      立即上抛，不做无谓等待；
    - 重试耗尽后**原样抛出最后一次异常**（不吞错、不降级）；
    - 成功即返回，调用方无需检查返回值。
    """
    total = max(1, int(attempts))
    delay = max(0.0, float(backoff_sec))
    last: Optional[PermissionError] = None
    for attempt in range(total):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 >= total:
                break
            time.sleep(delay * (attempt + 1))
    if last is not None:
        raise last


def atomic_write_bytes(path: str, data: bytes, *, fsync: bool = True) -> None:
    """原子写字节：临时文件 → fsync → `os.replace`。

    失败时删临时文件并抛原异常，**原文件保持原样**（不会留下半截内容）。
    """
    target = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        replace_with_retry(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path: str, text: str, encoding: str = "utf-8",
                      *, fsync: bool = True) -> None:
    """原子写文本（默认 UTF-8）。"""
    atomic_write_bytes(path, text.encode(encoding), fsync=fsync)


def atomic_write_json(path: str, obj: Any, *, fsync: bool = True) -> None:
    """原子写 JSON（`ensure_ascii=False, indent=2`，保持中文可读）。"""
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                      fsync=fsync)


# --------------------------------------------------------------------- 读

def read_json_safe(path: str) -> Tuple[Any, Optional[str]]:
    """读 JSON，返回 `(值, 错误说明)`；出错时值为 `None`。

    不抛异常 —— 调用方拿 `error` 自行决定「退化」还是「上抛」。
    """
    target = os.fspath(path)
    try:
        size = os.path.getsize(target)
    except OSError as exc:
        return None, "read_failed: %s" % exc
    if size > _MAX_JSON_BYTES:
        return None, "too_large: %d bytes" % size
    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        return None, "read_failed: %s" % exc
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return None, "not_utf8: %s" % exc
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, "json_decode: %s" % exc


def read_json(path: str) -> Any:
    """读 JSON；文件缺失 / 损坏 → 抛 `ValueError`（错误信息含路径）。"""
    value, error = read_json_safe(path)
    if error is not None:
        raise ValueError("读取 JSON 失败：%s（%s）" % (os.fspath(path), error))
    return value


def read_json_or(path: str, default: Any = None) -> Any:
    """读 JSON；文件缺失 / 损坏 → 返回 `default` 并记一条 warning 日志。

    损坏**不抛异常**也不静默：warning 日志里带路径与原因，便于事后追查。
    """
    value, error = read_json_safe(path)
    if error is not None:
        _LOG.warning("读取 JSON 失败，退化为默认值：%s（%s）", os.fspath(path), error)
        return default
    return value


# --------------------------------------------------------------------- 容量

def file_digest(path: str, algorithm: str = "sha256") -> str:
    """文件内容摘要（十六进制）。文件缺失 → 空串。"""
    try:
        digest = hashlib.new(algorithm)
    except ValueError as exc:
        raise ValueError("未知摘要算法：%s（%s）" % (algorithm, exc)) from exc
    try:
        with open(os.fspath(path), "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def free_bytes(path: str) -> int:
    """目标所在卷的可用字节数（`shutil.disk_usage`）；路径不存在时按最近存在的祖先取。"""
    target = os.path.abspath(os.fspath(path))
    probe = target if os.path.exists(target) else os.path.dirname(target)
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def capacity_guard(path: str, required_bytes: int,
                   *, protect_paths: Sequence[str] = ()) -> Dict[str, Any]:
    """容量闸门：空间不足时**优先保护状态与原文归档**（§14）。

    返回 `{"ok", "free_bytes", "required_bytes", "protected", "shortfall_bytes"}`：

    - `ok`：`free_bytes >= required_bytes`；
    - `protected`：受保护的路径清单（状态快照 / 原文归档 / WAL 等）；
    - `shortfall_bytes`：缺口（0 表示充足）。

    **本函数只报告，不删除任何文件** —— 清理决策属于上层（必须先检查
    Manifest 引用与备份校验，§14「清理前检查 Manifest 引用」）。
    """
    required = max(0, int(required_bytes))
    free = free_bytes(path)
    protected = [os.fspath(p) for p in (protect_paths or ())]
    shortfall = required - free
    ok = shortfall <= 0
    report = {
        "ok": ok,
        "free_bytes": free,
        "required_bytes": required,
        "protected": protected,
        "shortfall_bytes": max(0, shortfall),
    }
    if not ok:
        _LOG.warning("容量不足：可用 %d 字节 < 需要 %d 字节，缺口 %d 字节；"
                     "保护清单（不删除）：%s",
                     free, required, shortfall, ", ".join(protected) or "（空）")
    return report
