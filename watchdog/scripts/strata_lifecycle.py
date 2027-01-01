#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STRATA 本地模型生命周期管家（AI 端 / 供 llama 守夜人互斥调用）。

与 llama 侧 llama_lifecycle.py 同一套协议：自己不握有进程，只往 runtime/request.json
写意图，由常驻守夜人 watchdog_service.py 执行。守夜人的 watchdog_loop 读到
action=stopped 就会 taskkill server.py 并等 strata.exe 真退出、把 Q6_K 专家层和
显存还回去（见 watchdog_service.py 的 shutdown()）。

命令：
  stop     请求卸载模型、关闭 strata.exe、释放专家层与显存
  status   查看状态（含空闲倒计时）
  ping     续命：空闲倒计时归零
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SKILL_DIR = Path(__file__).resolve().parents[1]
CONFIG_PATH = SKILL_DIR / "config.json"
REQUEST_PATH = SKILL_DIR / "runtime" / "request.json"
HEARTBEAT_PATH = SKILL_DIR / "runtime" / "heartbeat.json"

# 守夜人每 service_loop_sec(3s) 写一次心跳；40s 没更新就算它没在守夜。
WATCHDOG_STALE_SEC = 40
# STRATA 卸载要等 strata.exe 释放 Q6_K 专家层锁定内存 + CUDA 上下文，实测几秒到几十秒，
# 加上 shutdown() 里 wait_engines_gone(engine_exit_timeout_sec=90)，给足 150s。
STOP_TIMEOUT_SEC = 150

# 进程级唯一序号（临时文件名用）。为什么不用 `threading.get_ident()`：
# CPython 会回收并重新分配已退出线程的 ident —— 实测连续创建 8 个线程只有
# 2 个不同 ident，两个存活线程因此共用同一个临时文件名 → 互相截断。
# 计数器必须是**进程级**的：每线程各一个的话两个线程都从 1 开始，仍会撞名。
_TMP_SEQ_GUARD = threading.Lock()
_TMP_SEQ = itertools.count(1)


def _next_tmp_seq() -> int:
    """返回进程级下一个临时名序号（单调递增，永不复用）。"""
    with _TMP_SEQ_GUARD:
        return next(_TMP_SEQ)


def load_json(path: Path, default):
    """读 JSON。与守夜人 watchdog_service.load_json 保持同一口径（第十五轮对齐）：
    - `utf-8-sig` 容忍 PowerShell `Out-File -Encoding utf8` 写出的 BOM；
    - 顶层必须是 dict，写坏成 list/str 时回退 default，别让 cfg.get(...) 抛 AttributeError。
    """
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def dump_json(path: Path, data: dict) -> None:
    """原子写 JSON（临时文件 → 原子替换）。

    为什么这里有本地退避封装而不用 V2 的
    `watchdog.infrastructure.persistence.replace_with_retry`：
    本文件是 **V1 部署载荷**（部署时按「技能目录/scripts/*.py」散文件拷贝，
    现场没有 `watchdog` 包可 import，跨包 import 会直接 ImportError）。
    V2 侧的唯一真源仍在 `watchdog/infrastructure/persistence.py`。

    两处要点：

    1. 临时文件名带 pid + 进程级唯一序号。原来是 `path.with_suffix(".tmp")`（固定名），
       而 `runtime/request.json` **由两个进程写**（守夜人 watchdog_service.py 与
       本管家脚本）—— 两进程共用同一个 `request.tmp` 会互相截断，写出半截 JSON。
    2. Windows 上目标文件正被另一个 replace 独占时，落败方会抛
       `PermissionError: [WinError 5]`。这是文件系统的既有行为，不是逻辑错误，
       故做有限次退避重试；重试耗尽仍原样抛出（不吞错）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.tmp-%d-%d" % (path.stem, os.getpid(), _next_tmp_seq()))
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    _replace_with_retry(tmp, path)


def _replace_with_retry(src: Path, dst: Path, attempts: int = 12, backoff_sec: float = 0.01) -> None:
    """原子替换，Windows 独占冲突时有限次退避重试（不吞错）。

    与 V2 共享原语 `watchdog.infrastructure.persistence.replace_with_retry` 同语义：
    只对 `PermissionError`（Windows WinError 5，目标文件正被另一个 replace 独占）
    退避重试，backoff 递增；重试耗尽**原样抛出**（不吞错、不降级）。
    """
    last: PermissionError | None = None
    total = max(1, int(attempts))
    for attempt in range(total):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 >= total:
                break
            time.sleep(max(0.0, float(backoff_sec)) * (attempt + 1))
    if last is not None:
        raise last


def load_config() -> dict:
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        raise SystemExit(f"ERROR: 配置文件不可读：{CONFIG_PATH}")
    return cfg


def write_request(**kv) -> dict:
    req = load_json(REQUEST_PATH, {}) or {}
    req.update(kv)
    dump_json(REQUEST_PATH, req)
    return req


def watchdog_live() -> bool:
    hb = load_json(HEARTBEAT_PATH, {}) or {}
    return bool(hb.get("watchdog_alive")) and (
        time.time() - float(hb.get("heartbeat_at", 0)) < WATCHDOG_STALE_SEC
    )


def status_payload(cfg: dict) -> dict:
    hb = load_json(HEARTBEAT_PATH, {}) or {}
    req = load_json(REQUEST_PATH, {}) or {}
    running = bool(hb.get("running"))
    return {
        "watchdog_live": watchdog_live(),
        "running": running,
        "healthy": bool(hb.get("healthy")),
        "model_id": hb.get("model_id"),
        "server_pid": hb.get("server_pid"),
        "internal_port": hb.get("internal_port"),
        "proxy_port": hb.get("proxy_port"),
        "base_url": hb.get("base_url"),
        "idle_sec": hb.get("idle_sec"),
        "idle_remaining_sec": hb.get("idle_remaining_sec"),
        "auto_unload_on_idle": bool(cfg["lifecycle"].get("auto_unload_on_idle", True)),
        "desired_action": req.get("action"),
        "log_path": hb.get("log_path"),
    }


def cmd_stop(args) -> int:
    cfg = load_config()
    # model_id 一并清空：留着旧值会让 status 在停机后还报「意图 vs 实况」不一致。
    write_request(action="stopped", last_use=0, model_id=None)
    hb = load_json(HEARTBEAT_PATH, {}) or {}
    if not hb.get("running"):
        print("[已经是空的] STRATA 当前没有运行中的模型")
        return 0
    if not watchdog_live():
        # 没有守夜人就没有人来执行这个 stop —— 不能假装成功，否则调用方
        # （llama 守夜人）会以为显存已归还，接着去拉起自己的模型撞 OOM。
        print("ERROR: STRATA 守夜人未在运行（心跳过期），request.json 已写 stop 但无人执行。"
              "请先确保计划任务 strata-watchdog 在跑。")
        return 8
    print("[请求] 卸载 STRATA 模型中...")
    deadline = time.time() + STOP_TIMEOUT_SEC
    while time.time() < deadline:
        time.sleep(1.0)
        hb = load_json(HEARTBEAT_PATH, {}) or {}
        if not hb.get("running"):
            print("[完成] STRATA 已卸载，strata.exe 已关闭，显存已归还")
            print(json.dumps(status_payload(cfg), ensure_ascii=False, indent=2))
            return 0
    print(f"[警告] {STOP_TIMEOUT_SEC}s 内未见卸载完成，看一眼 runtime/heartbeat.json")
    return 6


def cmd_status(args) -> int:
    cfg = load_config()
    payload = status_payload(cfg)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("running") else 9


def cmd_ping(args) -> int:
    cfg = load_config()
    hb = load_json(HEARTBEAT_PATH, {}) or {}
    if not hb.get("running"):
        print("ERROR: STRATA 当前未加载，先让它加载")
        return 9
    write_request(last_use=time.time())
    if not cfg["lifecycle"].get("auto_unload_on_idle", True):
        print("[续命] 已关闭空闲自动卸载，无需续命（仍已写 last_use）")
    else:
        print(f"[续命] 空闲倒计时归零，还有 {int(cfg['lifecycle']['idle_timeout_sec'])}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="STRATA 本地模型生命周期管家（AI 端）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stop", help="卸载模型并关闭 strata.exe").set_defaults(func=cmd_stop)
    sub.add_parser("status", help="查看状态与空闲倒计时").set_defaults(func=cmd_status)
    sub.add_parser("ping", help="续命：空闲倒计时归零").set_defaults(func=cmd_ping)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
