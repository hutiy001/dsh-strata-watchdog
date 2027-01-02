#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STRATA 本地模型守夜人 —— 常驻进程，由 Windows 计划任务托管。

为什么必须是计划任务：AI 工具会话里拉起的进程，会在那次会话回合结束时被系统回收。
「切到本模型就自动加载、5 分钟不用就自动卸载」是跨时间的事，只能由 AI 进程树之外的
宿主来干。计划任务是目前唯一被实测可靠的出口（2026-10-31）。

三层结构：
  本守夜人（计划任务宿主，常驻）  ->  代理监听 11500，按需热加载，盯着空闲到点卸载
    └─ serve/server.py（STRATA 服务端，有事才在）  ->  内部端口 11501
         └─ strata.exe（真正的引擎，读 Q6_K 专家层，--expert-cache auto）

对外地址恒为 http://127.0.0.1:11500/v1 （模型列表里填的就是它）。

注意：托管对象是 STRATA，不是 llama.cpp。命令行、就绪判据、进程名全都不同。
"""

from __future__ import annotations

import ctypes
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SKILL_DIR = Path(__file__).resolve().parents[1]
CONFIG_PATH = SKILL_DIR / "config.json"
REQUEST_PATH = SKILL_DIR / "runtime" / "request.json"
HEARTBEAT_PATH = SKILL_DIR / "runtime" / "heartbeat.json"
LOGS_DIR = SKILL_DIR / "logs"
SERVICE_LOG = LOGS_DIR / "service.log"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
(SKILL_DIR / "runtime").mkdir(parents=True, exist_ok=True)

# 本机有 http_proxy，127.0.0.1 的请求必须显式绕开，否则拿到代理的 502
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CFG = {}
CFG_MTIME = 0.0
# current_cfg 热重载哨兵：与任何合法 JSON 值都不相等，区分「读失败」与「读到空 dict」。
_CFG_RELOAD_FAILED = object()
SRV = {"pid": None, "model_id": None, "model_key": None,
       "started_at": 0.0, "log_path": ""}
LOCK = threading.Lock()
LAST_RELAY = {"at": 0.0}
_FALLBACK_SEEN = set()

COMPACT_LOG = LOGS_DIR / "compaction.jsonl"
BLOCKS_PATH = LOGS_DIR / "blocks_cache.json"   # 不可变历史块链（compact_blocks 用）
# 2026-12-01 与 llama 对齐：摘要去重缓存 / 递进摘要前缀缓存
SUMMARY_CACHE = LOGS_DIR / "summary_cache.jsonl"
DIGEST_PATH = LOGS_DIR / "digest_cache.json"
_SUMMARY_MEM: dict = {}
_SUMMARY_MEM_MAX = 256
# 2026-11-27 P1+P4：折叠原文的归档账本 / 图片落盘目录 / 召回哨兵 ledger
ARCHIVE_PATH = LOGS_DIR / "compact_archive.jsonl"
IMAGES_DIR = LOGS_DIR / "images"
RECALL_LEDGER_PATH = LOGS_DIR / "recall_ledger.json"

CHAT_PATHS = ("/v1/chat/completions", "/v1/messages", "/chat/completions",
              "/v1/completions", "/completions", "/completion")

# 2026-11-27 P2：与 llama 同步——旧四段流水账改为六段交接文档（含【未了请求】逐字搬运）。
# COMPACT_SECTIONS 供 P5 结构门禁校验，顺序须与 prompt 一致。
COMPACT_SECTIONS = ("任务目标", "未了请求", "硬约束", "已完成", "当前进度", "下一步")
COMPACT_PROMPT = (
    "你是上下文压缩器。下面是一段较早的对话记录，它即将因为上下文长度限制被移出。"
    "写一份让另一个 agent 能**照着直接继续干活**的交接文档，不是流水账。"
    "必须严格按下面六段输出，每段标题原样照抄，没有内容就写“无”：\n"
    "【任务目标】用户最初要求做什么，一两句说清最终交付物；\n"
    "【未了请求】用户提出但**尚未完成、未被取代**的要求，每条一行、逐字照抄用户原话"
    "（能带轮次号就带上），中途改过的需求也写这里。此段绝对不能概括或遗漏；\n"
    "【硬约束】用户明确要求或禁止的事项，逐条列；\n"
    "【已完成】已做完并确认有效的事，带路径、命令、参数、验证结果；\n"
    "【当前进度】最后在做什么、做到哪步、最后操作结果；\n"
    "【下一步】紧接着该做什么，具体到动作。\n"
    "逐字保留优先级（高→低）：①用户目标/硬约束/未了请求原文 > ②决策及理由 > "
    "③完整路径带行号、函数签名、报错原文与栈 > ④关键数值/版本/参数 > ⑤结论 > ⑥教训。"
    "代号、人名、编号、版本、数值、路径、命令一律原样保留，已发现的错误与解法"
    "（含失败过的做法）必须留下，不写客套，直接输出这六段。"
)

HUGE_CHUNK_PROMPT = (
    "你是上下文压缩器。下面是长文的一个片段，它会把将来还可能用到的细节交给你。"
    "请压缩成一段紧凑的中文摘要：保留事实、结论、命名、路径、数字与待办，"
    "丢弃重复与啰嗦，不要编造，直接输出摘要正文。"
)

HUGE_REDUCE_PROMPT = (
    "你是上下文压缩器。下面是同一份长文按片段产出的多份摘要，请把它们合并成一份连贯的总摘要。"
    "去掉重复，保留全部关键事实、结论、命名、路径、数字与待办，不要编造，直接输出。"
)

# `ctypes.WinDLL` **只在 os.name == "nt" 时**才被 CPython 定义
# （CPython Lib/ctypes/__init__.py:409-411）。模块级直接 `ctypes.WinDLL("kernel32")`
# 会让**任何** POSIX 上的 import 立刻 `AttributeError: module 'ctypes' has no
# attribute 'WinDLL'` —— 这既挡住了 POSIX CI 腿的单元测试，也让两个 strata
# selftest 在 POSIX 上根本跑不起来（只能被判成「平台限制」而跳过）。
#
# 处置：kernel32 在 POSIX 上置为 None，涉及进程句柄的函数（proc_alive /
# cpu_seconds / kill_tree 的兜底分支）在非 Windows 上**明确返回不可用**，
# 而不是抛 AttributeError。Windows 行为一字不变（仍是模块级真加载）。
IS_WINDOWS = os.name == "nt"
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001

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

# 守夜人由计划任务托管，**没有控制台**。这种情况下只要拉起一个控制台程序
# （taskkill / 对面的管家脚本），Windows 就会给它新分配一个控制台窗口。
# 所有子进程一律加 CREATE_NO_WINDOW（与 llama-local-autopilot 同一条规则）。
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


# ---------------------------------------------------------------- 基础


def note(msg: str) -> None:
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with SERVICE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def load_json(path: Path, default):
    """读 JSON 配置文件（llama/strata 两侧同步，2026-11-28 第十三轮复审）。

    - `utf-8-sig`：PowerShell `Out-File -Encoding utf8` 默认写 BOM，用 `utf-8`
      读会让 json.load 抛 Unexpected UTF-8 BOM → 回退默认值 → 配置被静默关掉。
    - 顶层必须是 dict：写坏成 list/str 时旧代码照样采纳，后续 .get 抛
      AttributeError 崩整条请求链；这里拒收非 dict 回退 default。
    """
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def _replace_with_retry(src: Path, dst: Path, attempts: int = 12, backoff_sec: float = 0.01) -> None:
    """原子替换，Windows 独占冲突时有限次退避重试（不吞错）。

    为什么这里有本地副本而不用 V2 的
    `watchdog.infrastructure.persistence.replace_with_retry`：
    本文件是 **V1 部署载荷**（部署时按「技能目录/scripts/*.py」散文件拷贝，
    现场没有 `watchdog` 包可 import），跨包 import 会直接 ImportError。
    所以这里放一份极小的同语义实现 —— V2 侧的唯一真源仍在
    `watchdog/infrastructure/persistence.py`。

    语义与 V2 共享原语一致：

    - 只对 `PermissionError`（Windows WinError 5，目标文件正被另一个 replace
      独占）退避重试，backoff 递增；
    - 重试耗尽**原样抛出**（不吞错、不降级成静默丢失）。
    """
    last: PermissionError | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 >= max(1, int(attempts)):
                break
            time.sleep(max(0.0, float(backoff_sec)) * (attempt + 1))
    if last is not None:
        raise last


def dump_json(path: Path, data: dict) -> None:
    """原子写 JSON（临时文件 → 原子替换）。

    为什么这里不复用 V2 的 `watchdog.infrastructure.persistence.replace_with_retry`：
    本文件是 **V1 部署载荷** —— 部署时按「技能目录/scripts/*.py」**散文件**拷贝，
    现场没有 `watchdog` 包可 import（见 scripts/upgrade.ps1 的部署清单），
    因此只能就地放一个极小的退避封装。

    两处要点：

    1. 临时文件名带 pid + 进程级唯一序号。原来是 `path.with_suffix(".tmp")`（固定名），
       而 `runtime/request.json` **由两个进程写**（守夜人 watchdog_service.py 与
       对面管家 strata_lifecycle.py）—— 两进程共用同一个 `request.tmp` 会互相
       截断，写出半截 JSON。
    2. Windows 上目标文件正被另一个 replace 独占时，落败方会抛
       `PermissionError: [WinError 5]`。这是文件系统的既有行为，不是逻辑错误，
       故做有限次退避重试；重试耗尽仍原样抛出（不吞错）。
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("%s.tmp-%d-%d" % (path.stem, os.getpid(), _next_tmp_seq()))
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        _replace_with_retry(tmp, path)
    except Exception as exc:
        note(f"写 {path.name} 失败：{exc}")


def proc_alive(pid) -> bool:
    if not pid:
        return False
    if kernel32 is None:          # 非 Windows：无 kernel32 ⇒ 无句柄可查
        return False
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    kernel32.CloseHandle(h)
    return True


def cpu_seconds(pid):
    """进程累计 CPU 秒数（用户态+内核态）。增长 = 有活儿在干。"""
    if not pid:
        return None
    if kernel32 is None:          # 非 Windows：拿不到 FILETIME ⇒ 未知
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        fc, fe, fk, fu = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetProcessTimes(h, ctypes.byref(fc), ctypes.byref(fe),
                                        ctypes.byref(fk), ctypes.byref(fu)):
            return None

        def _i(ft: FILETIME) -> int:
            return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

        return (_i(fk) + _i(fu)) / 1e7
    finally:
        kernel32.CloseHandle(h)


def port_busy(port: int, timeout: float = 0.8) -> bool:
    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def kill_tree(pid) -> str:
    if not proc_alive(pid):
        return "already-gone"
    try:
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode == 0:
            return "taskkill-ok"
    except Exception as exc:  # noqa: BLE001
        note(f"taskkill 失败：{exc}")
    if kernel32 is None:      # 非 Windows：无 kernel32 ⇒ 无 TerminateProcess
        return "kill-failed"
    h = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if h:
        ok = bool(kernel32.TerminateProcess(h, 0))
        kernel32.CloseHandle(h)
        return f"terminate={ok}"
    return "kill-failed"


def engine_pids(name: str | None = None) -> list:
    """当前还在的 STRATA 引擎进程。卸载后必须等它们真正消失。

    2026-11-25 修 bug：原实现拿 parts[1] 去比进程名、却把 parts[0] 转 int，
    而 tasklist CSV 首列是进程名、第二列才是 PID —— 结果这个函数从来返回空列表，
    切模型时「补刀旧引擎」形同虚设（实测两个引擎会同时在显存里撞车）。
    多模型时代两个引擎名不同（strata.exe / strata-inkling.exe），故支持按名字过滤；
    不传则枚举登记引擎并集，确保卸载时不留残余（2026-12-05 起 inkling 已删，只剩 strata.exe）。
    """
    if name:
        names = [name]
    else:
        names = []
        for item in model_table().values():
            img = str(item.get("engine_image") or "")
            if img:
                names.append(img)
        base = str((current_cfg().get("lifecycle", {}) or {}).get("engine_image") or "strata.exe")
        names.append(base)
    names = [n for n in dict.fromkeys(names) if n]
    out = []
    for nm in names:
        try:
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {nm}", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20,
                               creationflags=CREATE_NO_WINDOW)
            for line in (r.stdout or "").splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2 and parts[0].lower() == nm.lower():
                    try:
                        out.append(int(parts[1]))
                    except (TypeError, ValueError):
                        pass
        except Exception as exc:  # noqa: BLE001
            note(f"枚举 {nm} 失败：{exc}")
    return sorted(set(out))


def wait_engines_gone(timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not engine_pids():
            return True
        time.sleep(1.0)
    return not engine_pids()


def port_owner(port: int) -> list:
    """谁在监听这个端口。Windows 下解析 netstat -ano。"""
    pids = []
    try:
        r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20,
                           creationflags=CREATE_NO_WINDOW)
        for line in (r.stdout or "").splitlines():
            if "LISTENING" not in line.upper():
                continue
            cols = line.split()
            if len(cols) < 5:
                continue
            if cols[1].rsplit(":", 1)[-1] == str(port) and cols[-1].isdigit():
                pids.append(int(cols[-1]))
    except Exception as exc:  # noqa: BLE001
        note(f"解析 netstat 失败：{exc}")
    return sorted(set(pids))


_LAST_REAP = {"at": 0.0}


def reap_orphans(force: bool = False) -> int:
    """清掉上一任守夜人留下的孤儿服务端 / 引擎，返回清掉的个数。

    为什么必须有：Stop-ScheduledTask 只杀守夜人自己（pythonw），它拉起来的
    serve/server.py 会活下来继续占着内部端口。新守夜人于是每轮都报「内部端口被
    非托管进程占用，跳过启动」，对外表现为所有推理请求 504 —— 而日志里看不出到底
    是谁占的（实测踩过：旧 server.py pid 21592 + 还在显存的 strata.exe）。
    """
    now = time.time()
    if not force and now - _LAST_REAP["at"] < 60:
        return 0
    _LAST_REAP["at"] = now
    me = os.getpid()
    killed = 0
    for pid in port_owner(internal_port()):
        if pid == me:
            continue
        note(f"清理上一任遗留的服务端 pid={pid}（占着内部端口 {internal_port()}）")
        kill_tree(pid)
        killed += 1
    leftover = engine_pids()
    if leftover:
        note(f"清理遗留引擎 {leftover}")
        for pid in leftover:
            kill_tree(pid)
            killed += 1
        wait_engines_gone(float(CFG.get("lifecycle", {}).get("engine_exit_timeout_sec", 90)))
    return killed


# ---------------------------------------------------------------- 配置


def current_cfg() -> dict:
    """按 mtime 热重载 config.json —— 改了 idle 时间之类不用重启守夜人。"""
    global CFG, CFG_MTIME
    try:
        mt = CONFIG_PATH.stat().st_mtime
    except OSError:
        return CFG
    if mt != CFG_MTIME:
        # 哨兵区分「读失败」与「真读到 {}」：读失败保持旧 CFG/旧 mtime，下轮重试，
        # 也不记「已热重载」。
        loaded = load_json(CONFIG_PATH, _CFG_RELOAD_FAILED)
        if loaded is not _CFG_RELOAD_FAILED:
            CFG = loaded
            CFG_MTIME = mt
            note("检测到 config.json 变动，已热重载")
    return CFG


def internal_port() -> int:
    return int(current_cfg()["server"]["port"])


def proxy_port() -> int:
    return int(current_cfg().get("proxy", {}).get("listen_port", 11500))


# ---------------------------------------------------------------- 多模型路由
# 2026-11-25~12-05 曾两个模型（Qwen3.8-Flash / Inkling）共用代理端口 11500；
# 2026-12-05 起只剩 qwen4-q6k：WorkBuddy models.json 里 id/alias 都指向这里，靠请求体 model 字段匹配。
# 逻辑移植自 llama-local-autopilot 的 pick_model / ensure_loaded / merged_models。


def model_table() -> dict:
    """config.json 的 models 段里登记过的模型：key → 模型项。跳过说明性键。"""
    table = {}
    for key, item in (current_cfg().get("models") or {}).items():
        if key in ("default", "default_note") or not isinstance(item, dict):
            continue
        if not item.get("model_id"):
            continue
        table[str(key)] = item
    return table


def model_names(key: str, item: dict) -> list:
    """一个模型对外可被认出的所有名字：key / model_id / alias。"""
    names = [key, str(item.get("model_id") or "")]
    names += [a.strip() for a in str(item.get("alias", "")).split(",") if a.strip()]
    return [n for n in dict.fromkeys(names) if n]


def pick_model(body: bytes) -> str:
    """按请求体里的 model 字段挑该加载哪个模型；对不上就用 default。"""
    name = None
    try:
        if body:
            name = json.loads(body.decode("utf-8")).get("model")
    except Exception:
        name = None
    models = current_cfg().get("models", {})
    table = model_table()
    raw = str(name or "")
    # 客户端习惯给本地模型加 `strata-` 前缀当显示名（models.json 里的 id 就是），
    # 这个前缀不是模型名的一部分，剥掉再做一轮匹配更稳（alias 里也列了带前缀的写法）。
    cands = [raw]
    if raw.lower().startswith("strata-"):
        cands.append(raw[len("strata-"):])
    for cand in cands:
        if not cand:
            continue
        for key, item in table.items():
            if cand in model_names(key, item):
                return key
    fallback = models.get("default")
    if fallback not in table:
        fallback = next(iter(table), None)
    # 回退合法但不静默：同一个名字只记一次，免刷屏。
    if raw not in _FALLBACK_SEEN:
        _FALLBACK_SEEN.add(raw)
        note(f"请求里的 model={raw!r} 不匹配任何模型 key/model_id/alias，回退 default={fallback}；"
             "若这不是你想要的模型，把 ~/.workbuddy/models.json 里的 id 改成精确 key")
    return fallback


def active_key() -> str | None:
    key = SRV.get("model_key")
    return key if key in model_table() else None


def effective_server(key: str | None = None) -> dict:
    """按目标模型用 models[key] 覆盖 server 段，返回合并后的副本。

    server 段保留单模型时代的完整字段作基线（python/host/port/extra_args 等），
    models[key] 里出现的字段逐项覆盖。这样 build_cmd / tokenizer / model_ctx /
    image_token_cost / exact_tokens 只要改成读 effective_server() 就能按模型切换。
    """
    srv = dict(current_cfg().get("server") or {})
    if key is None:
        key = active_key()
    table = model_table()
    if key and key in table:
        item = table[key]
        for f in ("entry", "cwd", "config", "model_id", "env", "ctx_size",
                  "tokenizer_dir", "prompt_overhead_tokens", "vision_max_tokens",
                  "extra_args", "engine_image"):
            if f in item and item[f] is not None:
                srv[f] = item[f]
    return srv


def merged_models(upstream: dict) -> dict:
    """把 models 段登记过的所有 id 都列进 /v1/models，一律报 loaded。

    DSH 切会话模型前会先 GET /v1/models 探活，发现目标 id 不在列表里就直接弹回。
    这里按配置把 qwen4-q6k 与全部 alias 报出去（不叫醒模型，真实装载交给第一句推理请求），
    当前驻留的那个带 resident=true。
    """
    data = [it for it in (upstream.get("data") or []) if isinstance(it, dict)]
    have = {str(it.get("id")) for it in data}
    active = active_key()
    active_names = set(model_names(active, model_table()[active])) if active and active in model_table() else set()
    for it in data:
        if it.get("status"):
            continue
        names = {str(it.get("id"))} | {str(a) for a in (it.get("aliases") or [])}
        it["status"] = {"value": "loaded", "resident": bool(names & active_names)}
    for key, item in model_table().items():
        for name in model_names(key, item):
            if name in have:
                continue
            entry = {
                "id": name,
                "object": "model",
                "status": {"value": "loaded", "resident": key == active},
            }
            ctx = int(item.get("ctx_size") or 0)
            if ctx:
                entry["meta"] = {"n_ctx": ctx}
            if name != key:
                entry["alias_of"] = key
            data.append(entry)
    out = dict(upstream)
    out["object"] = "list"
    out["data"] = data
    return out


def codex_models_catalog() -> dict:
    """给 Codex（桌面端 / CLI）的模型目录，Codex 原生 ModelInfo 结构。

    Codex 的模型管理器只解析 {"models":[ModelInfo...]}；OpenAI 风格的
    {"object":"list","data":[...]} 会让它报 failed to decode models response。
    这里只列每个 STRATA 模型的主 id（不列别名，避免选择器里一堆重复项），
    请求仍由代理 pick_model 把 id/别名映射到同一个模型。
    """
    table = model_table()
    default_key = str((current_cfg().get("models") or {}).get("default") or "")
    ordered = sorted(table.items(), key=lambda kv: (kv[0] != default_key,))
    out = []
    for idx, (key, item) in enumerate(ordered, start=1):
        ctx = int(item.get("ctx_size") or 131072)
        names = model_names(key, item)
        pretty = next((str(n) for n in names
                       if str(n) != key and any(ch.isalpha() for ch in str(n))), key)
        out.append({
            "slug": key,
            "display_name": f"{pretty} (STRATA)",
            "description": "STRATA 本地模型（Qwen4，通过本机 OpenAI Responses 兼容代理）",
            "default_reasoning_level": "low",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "快速响应"},
                {"effort": "medium", "description": "平衡速度与深度"},
                {"effort": "high", "description": "更深入的推理"},
            ],
            "shell_type": "unified_exec",
            "visibility": "list",
            "supported_in_api": True,
            "priority": idx,
            "support_verbosity": False,
            "default_verbosity": None,
            "availability_nux": None,
            "upgrade": None,
            "apply_patch_tool_type": None,
            "default_reasoning_summary": "none",
            "web_search_tool_type": "text",
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "supports_image_detail_original": False,
            "context_window": ctx,
            "max_context_window": ctx,
            "experimental_supported_tools": [],
            "input_modalities": ["text"],
            "supports_search_tool": False,
            "use_responses_lite": False,
            # Codex 要求每个目录项带基础系统提示（新字段 model_messages.instructions_template
            # 或旧字段 base_instructions 二选一；只给旧字段也会被它提升到新字段）。
            "base_instructions": (
                "You are Codex, a coding agent running locally on the user's machine. "
                "Work with the user in their workspace. Use the tools provided to inspect "
                "files, edit code, and run commands when needed. Answer in the user's "
                "language. Be concise and accurate; never claim an action you did not perform."
            ),
        })
    return {"models": out}


def ready_ok(port: int, timeout: float = 2.0) -> bool:
    """就绪判据：/v1/models 里模型状态为 loaded。

    不能用 /health —— STRATA 的 /health 在引擎没起来时也回 200，
    只是 body 里写着 {"error": "local model not loaded"}，拿状态码判生死会误判。
    """
    try:
        with _NO_PROXY.open(f"http://127.0.0.1:{port}/v1/models", timeout=timeout) as resp:
            if resp.getcode() != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
        for item in data.get("data", []):
            if str((item.get("status") or {}).get("value", "")).lower() == "loaded":
                return True
        return False
    except Exception:
        return False


# ------------------------------------------- 互斥：起自己之前，先把 llama 关掉
#
# 与 llama-local-autopilot 的 peer_autostop 对称。一张 10 GB 卡放不下两个本地模型：
# llama 侧 Qwen4 系列单个就吃 ~27-36 GiB 级权重，STRATA 专家层进不来显存，后果是
# "no VRAM is left for the expert cache"，或者专家层退回 CPU 跑到个位数 tok/s。
# 客户端切模型时**不发任何通知**，第一句推理请求是唯一信号，所以互斥只能由守夜人自己做。
PEER = {"last_fail": 0.0}


def peer_cfg() -> dict:
    return (current_cfg().get("peer_autostop") or {})


def _peer_python() -> str:
    """用 python.exe 跑对面的管家脚本 —— pythonw 会把它的输出吞掉，出事时看不到原因。"""
    exe = sys.executable or ""
    if os.name == "nt" and Path(exe).name.lower().startswith("pythonw"):
        cand = Path(exe).with_name("python.exe")
        if cand.exists():
            return str(cand)
    return exe


def peer_model_alive() -> bool:
    """对面 llama 模型是不是还在（加载中也算）。

    先读对面守夜人的心跳（便宜且权威）；心跳说没跑，再探对面的**内部端口** ——
    只有模型真被拉起来时内部端口才监听。代理端口 8080 是一直开着的，
    拿它判会永远判成「在跑」。
    """
    c = peer_cfg()
    d = c.get("peer_dir")
    if not d:
        return False
    hb = load_json(Path(d) / "runtime" / "heartbeat.json", {}) or {}
    if hb.get("running") or hb.get("server_pid"):
        return True
    port = c.get("peer_internal_port")
    return bool(port) and port_busy(int(port), timeout=0.3)


def maybe_evict_peer(reason: str) -> None:
    """对面在跑就把它卸掉（调它自己的管家脚本，不重复实现它的卸载逻辑）。"""
    c = peer_cfg()
    if not c.get("enabled", True) or not c.get("peer_dir"):
        return
    if not peer_model_alive():
        return
    if time.time() - PEER["last_fail"] < 60:
        return                              # 刚失败过，别每次加载都再 spawn 一次
    name = c.get("peer_name", "对面的本地模型")
    script = Path(c["peer_dir"]) / c.get("peer_script", "scripts/llama_lifecycle.py")
    if not script.exists():
        note(f"[互斥] 找不到 {script}，跳过关闭 {name}")
        return
    t0 = time.time()
    try:
        r = subprocess.run(
            [_peer_python(), str(script), "stop"],
            capture_output=True, text=True, errors="replace",
            timeout=float(c.get("timeout_sec", 150)),
            creationflags=CREATE_NO_WINDOW,
        )
        cost = time.time() - t0
        if r.returncode == 0 and not peer_model_alive():
            note(f"[互斥] {reason} → 已关闭 {name}（{cost:.1f}s）")
        else:
            PEER["last_fail"] = time.time()
            note(f"[互斥] {reason} → 关 {name} 没干净（rc={r.returncode}，{cost:.1f}s）"
                 f"{(r.stderr or '').strip()[:200]}")
    except Exception as exc:  # noqa: BLE001
        PEER["last_fail"] = time.time()
        note(f"[互斥] 关 {name} 失败：{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 启停


def build_cmd(key: str | None = None) -> tuple:
    srv = effective_server(key)
    log_path = LOGS_DIR / ("server-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
    cmd = [
        srv["python"], srv["entry"],
        "--engine", srv.get("engine", "strata"),
        "--config", srv["config"],
        "--host", srv.get("host", "127.0.0.1"),
        "--port", str(srv["port"]),
    ]
    if srv.get("extra_args"):
        import shlex
        cmd += shlex.split(srv["extra_args"], posix=False)
    return cmd, log_path


def fix_engine_paths(key: str | None = None) -> None:
    """引擎升级后，install json 里的 exe 绝对路径会指向被换掉的版本目录。

    桌面端 tools/strata_mcp.py 只认绝对路径（Path(exe).exists()），所以这里不能改成
    `component:strata-engine` 引用形式 —— 那样桌面端会判成"文件缺失"。折中：每次拉起
    服务端之前（以及守夜人刚醒时）把失效的那条对齐到最新组件目录，只改 exe 键，
    args 一个字不碰。异常一律吞掉，绝不能因为路径自检起不来模型。

    2026-11-21 改：原先 import engine_path 调 fix_all()，但这个模块在本机任何位置都
    不存在（.workbuddy/.dsh skills 与 F:\\Strata-engine 全查过），于是每次启动都只记
    一句「引擎路径自检跳过：ModuleNotFoundError」，自检形同虚设。现在内联实现，不再依赖
    外部模块。逻辑只做两件事：
      1) install json 的 exe 不存在 -> 去 entrypoint 同名文件里找替代并回写；
      2) 全都找不到 -> 记一条告警，按原样启动（宁可让服务端自己报错，也不要静默改配置）。
    """
    cfg_path = Path(str(effective_server(key).get("config") or ""))
    if not cfg_path.exists():
        return
    try:
        data = load_json(cfg_path, None)
        if not isinstance(data, dict):
            return
        exe = str(data.get("exe") or "")
        if not exe:
            return
        exe_p = Path(exe)
        if exe_p.exists():
            return                                   # 当前路径有效，什么都不做

        # 失效了：在 cwd/engine 下按 entrypoint 名字找，或者找 cwd 下任意同名 exe
        cwd = Path(str(data.get("cwd") or cfg_path.parent))
        name = exe_p.name
        cands = [cwd / "engine" / name, cwd / name]
        try:
            comp = json_load_quiet(cwd / "engine" / "engine-component.json")
            if isinstance(comp, dict) and comp.get("entrypoint"):
                cands.insert(0, cwd / "engine" / str(comp["entrypoint"]))
        except Exception:  # noqa: BLE001
            pass
        for cand in dict.fromkeys(cands):
            if Path(cand).exists():
                data["exe"] = str(cand)
                dump_json(cfg_path, data)
                note(f"引擎路径已跟随升级：{exe} -> {cand}")
                return
        note(f"引擎路径失效且找不到替代，先按原样启动：{exe}")
    except Exception as e:  # noqa: BLE001
        note(f"引擎路径自检跳过：{type(e).__name__}: {e}")


def json_load_quiet(path: Path):
    """读 JSON，失败返回 None。给 fix_engine_paths 内部用，不抛异常。"""
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def launch(key: str | None = None) -> None:
    global SRV
    if key is None:
        key = active_key() or (current_cfg().get("models", {}) or {}).get("default")
    srv = effective_server(key)
    # 互斥在最前面：llama 占着显存时启动 STRATA 必然撞
    # "no VRAM is left for the expert cache"，先把它请走再花 100 s 冷启动。
    maybe_evict_peer("加载 STRATA 前")
    fix_engine_paths(key)
    cmd, log_path = build_cmd(key)
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (srv.get("env") or {}).items()})
    try:
        fh = log_path.open("w", encoding="utf-8", errors="replace")
    except Exception:
        fh = subprocess.DEVNULL
    proc = subprocess.Popen(
        cmd,
        cwd=srv.get("cwd") or str(SKILL_DIR),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=fh,
        stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW,
    )
    SRV = {
        "pid": proc.pid,
        "model_id": srv.get("model_id"),
        "model_key": key,
        "started_at": time.time(),
        "log_path": str(log_path),
    }
    req = load_json(REQUEST_PATH, {}) or {}
    req.update({"action": "start", "model_key": key, "last_use": time.time()})
    dump_json(REQUEST_PATH, req)
    LAST_RELAY["at"] = time.time()
    note(f"启动 STRATA model={key} engine={srv.get('engine_image')} pid={proc.pid} "
         f"port={internal_port()} 日志={log_path.name}")


def shutdown(reason: str) -> dict:
    global SRV
    pid = SRV.get("pid")
    port = internal_port()
    exit_wait = float(CFG.get("lifecycle", {}).get("engine_exit_timeout_sec", 90))
    out = {"reason": reason, "kill": None, "port_freed": None, "engines_gone": None}

    if pid and proc_alive(pid):
        out["kill"] = kill_tree(pid)
    else:
        out["kill"] = "not-running"

    # 引擎是服务端的子进程，taskkill /T 应当一并端掉；但它释放 Q6_K 专家层锁定的内存和
    # CUDA 上下文要时间。必须等它真的没了再放行，否则下一次启动会撞上
    # "no VRAM is left for the expert cache"。
    leftover = engine_pids()
    if leftover:
        note(f"残留引擎进程 {leftover}，补刀")
        for ep in leftover:
            kill_tree(ep)
    out["engines_gone"] = wait_engines_gone(exit_wait)

    deadline = time.time() + 20
    freed = False
    while time.time() < deadline:
        if not port_busy(port):
            freed = True
            break
        time.sleep(0.5)
    out["port_freed"] = freed

    SRV = {"pid": None, "model_id": None, "model_key": None,
           "started_at": 0.0, "log_path": ""}
    _invalidate_model_caches()
    req = load_json(REQUEST_PATH, {}) or {}
    req.update({"action": "stopped", "last_use": 0, "model_key": None})
    dump_json(REQUEST_PATH, req)
    note(f"卸载模型（{reason}）：{json.dumps(out, ensure_ascii=False)}")
    return out


def server_up() -> bool:
    return bool(SRV.get("pid") and proc_alive(SRV["pid"]))


def ensure_loaded(body: bytes, timeout: float) -> bool:
    """按需热加载：按请求的 model 选模型；没起就起，起了就复用，换了就切。"""
    want = pick_model(body)
    # 互斥放在拿锁之前：卸 llama 可能要几十秒（等 llama-server 放掉 9 GiB），
    # 别把守夜循环卡在 LOCK 上。
    maybe_evict_peer("收到 STRATA 推理请求")
    with LOCK:
        if server_up() and ready_ok(internal_port()):
            if SRV.get("model_key") != want:
                note(f"目标模型变了 {SRV.get('model_key')} -> {want}，先卸载再加载")
                shutdown("model-switch")
            else:
                req = load_json(REQUEST_PATH, {}) or {}
                req.update({"action": "start", "model_key": want, "last_use": time.time()})
                dump_json(REQUEST_PATH, req)
                return True
        if not server_up():
            if port_busy(internal_port()):
                reap_orphans()                      # 占着的多半是上一任留下的孤儿
            if port_busy(internal_port()):
                note(f"内部端口 {internal_port()} 被非托管进程占用，放弃启动")
                return False
            # 上一次的引擎还在退（它在释放 Q6_K 锁定内存和 CUDA 上下文，实测要几秒到
            # 几十秒）。这时候拉新的必然撞上 "no VRAM is left for the expert cache"。
            # 先等它走干净。
            leftover = engine_pids()
            if leftover:
                note(f"上一任引擎 {leftover} 仍在退出，等它走干净再加载")
                if not wait_engines_gone(float(CFG.get("lifecycle", {}).get("engine_exit_timeout_sec", 90))):
                    note("等待引擎退出超时，仍尝试启动（多半会失败并写进日志）")
                    for ep in engine_pids():
                        kill_tree(ep)
                    wait_engines_gone(30)
            launch(want)

    t0 = time.time()
    while time.time() - t0 < timeout:
        if server_up() and ready_ok(internal_port()):
            note(f"按需热加载就绪 model={want}，用时 {time.time() - t0:.1f}s")
            return True
        if not server_up():
            with LOCK:
                if not SRV.get("pid") and not port_busy(internal_port()):
                    launch(want)
        time.sleep(0.5)
    note(f"热加载超时（{timeout:.0f}s）")
    return False


# ---------------------------------------------------------------- 上下文自动压缩
#
# 与 llama-local-autopilot 同一套规则（触发线由 config trigger_ratio 定，现 0.90），但两处必须不同：
#   1) 计数方式：STRATA 服务端没有 /tokenize（实测 404），改成代理层自己加载
#      pack 里的分词器称重（scripts/strata_tokenizer.py，与引擎同源）。
#   2) 关思考：STRATA 与 llama 一样认 chat_template_kwargs.enable_thinking=false。
#      ⚠️ reasoning_budget_tokens=0 语义相反（引擎 return value if value>0 else None →
#      0=不设预算=照常思考），实测摘要正文会被 reasoning 吃空。2026-11-29 已修正。

_TOK = {"obj": None, "tried": False, "dir": None}
_CTX = {"n": 0, "at": 0.0, "key": None}


def _invalidate_model_caches() -> None:
    """切换模型后清掉按模型缓存的分词器/上下文上限，避免沿用上一个模型的值。"""
    _TOK.update(obj=None, tried=False, dir=None)
    _CTX.update(n=0, at=0.0, key=None)


def tokenizer():
    """加载 STRATA 自带的分词器（懒加载，按 tokenizer_dir 缓存）。失败返回 None，调用方回退粗估。"""
    tdir = Path(str(effective_server().get("tokenizer_dir") or ""))
    if _TOK["tried"] and _TOK["dir"] == str(tdir):
        return _TOK["obj"]
    _TOK.update(tried=True, dir=str(tdir), obj=None)
    try:
        if not (tdir / "vocab.json").exists():
            note(f"分词器缺失（{tdir / 'vocab.json'}），token 计数回退粗估")
            return None
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import strata_tokenizer as ST
        vocab = json.loads((tdir / "vocab.json").read_text(encoding="utf-8"))
        tokens = [None] * len(vocab)
        for t, i in vocab.items():
            tokens[i] = t
        merges = (tdir / "merges.txt").read_text(encoding="utf-8").split("\n")
        types = json.loads((tdir / "token_type.json").read_text(encoding="utf-8"))
        try:
            tcfg = json.loads((tdir / "tokenizer.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tcfg = {}
        _TOK["obj"] = ST.Tokenizer(tokens, merges, types,
                                   tcfg.get("pre") or "qwen35",
                                   tcfg.get("special_ids") or None)
        note(f"分词器已加载：{tdir}")
    except Exception as exc:  # noqa: BLE001
        note(f"分词器加载失败，token 计数回退粗估：{type(exc).__name__} {exc}")
        _TOK["obj"] = None
    return _TOK["obj"]


def model_ctx() -> int:
    """这个模型的上下文上限。优先问引擎要真值（/props 的 n_ctx），回退配置。"""
    now = time.time()
    key = active_key()
    if _CTX["n"] and _CTX["key"] == key and now - _CTX["at"] < 120:
        return int(_CTX["n"])
    n = 0
    try:
        with _NO_PROXY.open(f"http://127.0.0.1:{internal_port()}/props", timeout=5) as r:
            n = int(((json.loads(r.read()).get("default_generation_settings")) or {}).get("n_ctx") or 0)
    except Exception as exc:  # noqa: BLE001
        note(f"读 /props 的 n_ctx 失败：{type(exc).__name__} {exc}")
    if not n:
        ctx_cfg = int(effective_server().get("ctx_size") or 0)
        n = ctx_cfg or 131072
        cfg_ctx = ctx_cfg
        if cfg_ctx and cfg_ctx != n:
            note(f"上下文上限不一致：引擎 {n} vs 配置 {cfg_ctx}")
    _CTX.update(n=n, at=now, key=key)
    return n


IMAGE_PLACEHOLDER = "[图片]"


def _is_image_part(p) -> bool:
    return isinstance(p, dict) and (p.get("type") == "image_url" or "image_url" in p)


def msg_content(msg: dict) -> str:
    """取消息正文。content 可能是 part 列表（文本 + 图片）。

    图片只留占位符，绝不把 `data:image/png;base64,<十几万字符>` 当正文：
    那会让 token 估算爆炸（一张 100 KB 的图估成两万多 token），压缩被误触发，
    更糟的是摘要请求里会塞进整段 base64，直接把请求拖到超时。
    图片真正占的上下文由 exact_tokens 按 vision.max_tokens(300) 单独记。
    """
    c = msg.get("content")
    if isinstance(c, list):
        parts = []
        for p in c:
            if _is_image_part(p):
                parts.append(IMAGE_PLACEHOLDER)
            elif isinstance(p, dict):
                parts.append(str(p.get("text") or ""))
        c = " ".join(x for x in parts if x)
    return str(c or "")


def count_images(msg: dict) -> int:
    c = msg.get("content")
    if not isinstance(c, list):
        return 0
    return sum(1 for p in c if _is_image_part(p))


def image_token_cost() -> int:
    """一张图在这个模型上最多占多少上下文（= install json 里 vision.max_tokens）。"""
    return int(effective_server().get("vision_max_tokens", 300))


def approx_tokens(text: str) -> int:
    """粗估 token 数，只用来决定「值不值得精确称一遍」。"""
    if not text:
        return 0
    cjk = other = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk += 1
        else:
            other += 1
    return int(cjk * 0.48 + other * 0.28) + 1


def tool_call_text(msg: dict) -> str:
    """把 assistant 的 tool_calls 还原成文本。

    2026-12-01 与 llama 对齐：以前只数 msg.content，**工具调用的 arguments 完全没进账**。
    llama 侧实测一个写 900 行文件的请求：arguments 18745 token、tools schema 6832 token，
    代理只数到 1055，漏 96% —— 触发线形同虚设，引擎直接报
    `request (83195 tokens) exceeds the available context size (81920 tokens)`。
    strata 的 ctx 更大(131072)，但同一处漏账照样让压缩触发得过晚。
    """
    calls = msg.get("tool_calls")
    if not isinstance(calls, list):
        return ""
    parts = []
    for c in calls:
        if not isinstance(c, dict):
            continue
        fn = c.get("function") or {}
        name = str(fn.get("name") or "")
        args = fn.get("arguments")
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                args = str(args or "")
        parts.append("%s%s" % (name, args))
    return " ".join(parts)


def msg_full_text(msg: dict) -> str:
    """这条消息实际会占多少上下文的完整正文（含工具调用参数）。"""
    content = msg_content(msg)
    extra = tool_call_text(msg)
    if not extra:
        return content
    return (content + "\n" + extra) if content else extra


def tools_schema_text(body) -> str:
    """请求里的 tools 定义也要进账 —— 它每次请求都重发一遍。"""
    tools = body.get("tools") if isinstance(body, dict) else None
    if not tools:
        return ""
    try:
        return json.dumps(tools, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(tools)


def approx_msgs_tokens(msgs: list, body=None) -> int:
    total = sum(approx_tokens(msg_full_text(m)) + 6 for m in msgs) + 8
    total += approx_tokens(tools_schema_text(body or {}))
    pics = sum(count_images(m) for m in msgs) * image_token_cost()
    return total + pics


# P6：sig→token 账本。同一条消息签名不变 ⇒ token 数不变，只对新消息调用分词器。
_EXACT_TOKEN_LEDGER: dict = {}
_EXACT_TOKEN_LEDGER_MAX = 8192


def msg_sig(m: dict) -> str:
    """单条消息的稳定签名（角色 + 全文 + 工具调用参数）；供 token 账本用。"""
    h = hashlib.sha1()
    h.update(str(m.get("role") or "").encode("utf-8"))
    h.update(b"\x00")
    h.update(msg_content(m).encode("utf-8"))
    h.update(b"\x00")
    h.update(json.dumps(m.get("tool_calls") or [], ensure_ascii=False,
                        sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()


def exact_tokens(msgs: list, body=None) -> int | None:
    """用本地分词器精确称重（P6：按 sig 缓存）。返回 None 表示分词器不可用。

    2026-12-01 与 llama 对齐：称的是 msg_full_text（含 tool_calls.arguments），
    并把 tools schema 也算进去。
    """
    tok = tokenizer()
    if tok is None:
        return None
    total = 0
    pics = image_token_cost()
    try:
        def _tok_count(text: str, cache_key: str) -> int:
            hit = _EXACT_TOKEN_LEDGER.get(cache_key) if cache_key else None
            if hit is None:
                hit = len(tok.encode(text)) + 12   # 每条消息还有角色标记的开销
                if cache_key and len(_EXACT_TOKEN_LEDGER) < _EXACT_TOKEN_LEDGER_MAX:
                    _EXACT_TOKEN_LEDGER[cache_key] = hit
            return hit

        for m in msgs:
            text = msg_full_text(m)
            if text:
                try:
                    key = "s:" + msg_sig(m)
                except Exception:  # noqa: BLE001
                    key = ""
                total += _tok_count(text, key)
            total += count_images(m) * pics             # 图片按 vision.max_tokens 记账
        schema = tools_schema_text(body or {})
        if schema:
            total += _tok_count(schema, "sc:" + hashlib.sha1(
                schema.encode("utf-8")).hexdigest())
        total += int(effective_server().get("prompt_overhead_tokens", 64))
        return total
    except Exception as exc:  # noqa: BLE001
        note(f"精确 token 统计失败，回退粗估：{type(exc).__name__} {exc}")
        return None


def clip_by_tokens(text: str, max_tokens: int) -> str:
    if approx_tokens(text) <= max_tokens:
        return text
    ratio = max_tokens / max(1, approx_tokens(text))
    cut = max(200, int(len(text) * ratio * 0.95))
    return text[:cut] + "\n……（内容过长，此处省略）"


def _summary_key(text: str, system_prompt: str, max_tokens: int) -> str:
    h = hashlib.sha1()
    h.update(system_prompt.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(int(max_tokens)).encode("ascii"))
    h.update(b"\x00")
    h.update(text.encode("utf-8"))
    return h.hexdigest()


def _summary_cache_get(key: str):
    got = _SUMMARY_MEM.get(key)
    if got:
        return got
    try:
        if not SUMMARY_CACHE.exists():
            return None
        with SUMMARY_CACHE.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if rec.get("key") == key and rec.get("summary"):
                    out = str(rec["summary"])
                    if len(_SUMMARY_MEM) < _SUMMARY_MEM_MAX:
                        _SUMMARY_MEM[key] = out
                    return out
    except Exception:  # noqa: BLE001
        return None
    return None


def _summary_cache_put(key: str, summary: str, tokens_saved: int) -> None:
    if len(_SUMMARY_MEM) < _SUMMARY_MEM_MAX:
        _SUMMARY_MEM[key] = summary
    try:
        with SUMMARY_CACHE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": key, "summary": summary,
                                 "tokens": tokens_saved,
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                                ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------ 递进摘要（与 llama 对齐）
# 光有「同一份输入只摘一次」还不够：客户端每轮把整段历史重发，压缩的输入每轮**都在
# 变长**，输入的哈希每轮都不一样，缓存一次都命不中。所以记下「已经压过哪一段前缀」
# 和它的摘要，下一轮只要新前缀以它开头，就只把多出来的尾巴交给模型，再把两段摘要接起来。
_DIGEST = {"prefixes": {}}   # sig 指纹 -> {"n": 条数, "digest": 文本, "ts": ...}
_DIGEST_LOADED = {"done": False}
_DIGEST_MAX = 64
_DIGEST_SEQ = {"v": 0}       # 单调递增，用于「超限时留下最新的」


def _digest_prefix_key(sigs: list, model: str = "") -> str:
    """一串消息签名的整体指纹：前缀相同 → 指纹相同。模型名也进指纹。"""
    h = hashlib.sha1()
    h.update((model or "").encode("utf-8"))
    h.update(b"\x00")
    for s in sigs:
        h.update(s.encode("ascii"))
        h.update(b",")
    return h.hexdigest()


def _digest_load() -> None:
    if _DIGEST_LOADED["done"]:
        return
    _DIGEST_LOADED["done"] = True
    try:
        if DIGEST_PATH.exists():
            data = json.loads(DIGEST_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("prefixes"), dict):
                _DIGEST["prefixes"] = data["prefixes"]
    except Exception:  # noqa: BLE001
        _DIGEST["prefixes"] = {}


def _digest_save() -> None:
    try:
        pre = _DIGEST["prefixes"]
        if len(pre) > _DIGEST_MAX:
            # ts 只到秒，同一秒里连压好几段时全是同一个时间戳，只按 ts 排序等于随机
            # 淘汰 —— 再带一个单调递增的 seq 兜底，保证留下的是最新的。
            items = sorted(pre.items(),
                           key=lambda kv: (kv[1].get("ts") or "", int(kv[1].get("seq") or 0)),
                           reverse=True)
            pre = dict(items[:_DIGEST_MAX])
            _DIGEST["prefixes"] = pre
        # 摘要缓存也是**共享状态文件**：另一个进程（对面的 llama/strata 管家）
        # 可能正在读它。直接 write_text 会让读者看到半截 JSON ⇒ 缓存整体作废。
        # 这里走与 dump_json 同一套「临时文件 + 原子替换 + 独占冲突退避重试」。
        tmp = DIGEST_PATH.with_name("%s.tmp-%d-%d" % (DIGEST_PATH.stem,
                                                       os.getpid(),
                                                       _next_tmp_seq()))
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps({"prefixes": pre}, ensure_ascii=False))
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(tmp, DIGEST_PATH)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001
        pass


def digest_lookup(sigs: list, model: str = "") -> tuple:
    """找「已经压过的最长前缀」。返回 (摘要, 已覆盖条数)。"""
    _digest_load()
    pre = _DIGEST["prefixes"]
    for k in range(len(sigs), 0, -1):
        rec = pre.get(_digest_prefix_key(sigs[:k], model))
        if rec:
            text = str(rec.get("digest") or "")
            if text:
                return text, k
    return None, 0


def digest_store(sigs: list, digest: str, model: str = "") -> None:
    if not sigs or not digest:
        return
    _digest_load()
    key = _digest_prefix_key(sigs, model)
    _DIGEST_SEQ["v"] = int(_DIGEST_SEQ.get("v") or 0) + 1
    _DIGEST["prefixes"][key] = {
        "n": len(sigs), "digest": digest, "model": model,
        "seq": _DIGEST_SEQ["v"],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    _digest_save()


def summarize_with(text: str, model: str, system_prompt: str,
                   max_tokens: int, timeout: float) -> tuple:
    """通用摘要：拿一段文本换一段更短的。失败返回 (None, "trim")。

    2026-12-01 与 llama 对齐加固：①摘要输入过大时冷盘首轮 prefill 只有热盘的三分之一
    左右，57K token 的摘要会撞上 180s 超时然后一路降级成硬截断，所以超时后**把输入砍
    一半再试一次**（两段超时预算之和不超过 timeout）；②同一份输入只摘一次（缓存）。
    """
    attempts = [(text, timeout)]
    if approx_tokens(text) > 8000:
        attempts.append((clip_by_tokens(text, max(2000, approx_tokens(text) // 2)),
                         max(30.0, timeout * 0.5)))
    last = ""
    # 缓存只对「原样输入」那一次尝试生效；缩短输入是应急降级，命中率天然很低。
    ac_ = (current_cfg().get("proxy") or {}).get("auto_compact") or {}
    use_cache = bool(ac_.get("cache_summaries", True))
    key = _summary_key(text, system_prompt, max_tokens)
    if use_cache:
        hit = _summary_cache_get(key)
        if hit:
            note(f"摘要命中缓存（省一次约 {approx_tokens(text)} tokens 的自调，"
                 f"GPU 不用再被压缩抢走一次）")
            return hit, "cache"
    for idx, (chunk, tmo) in enumerate(attempts, 1):
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": chunk},
            ],
            "max_tokens": int(max_tokens),
            "temperature": 0.1,
            # 关思考必须用 chat_template_kwargs.enable_thinking=false。
            # reasoning_budget_tokens=0 语义相反：引擎 return value if value>0 else None，
            # 即 0=不设预算=照常思考，正文会被 reasoning 吃空（实测确认）。
            "chat_template_kwargs": {"enable_thinking": False},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{internal_port()}/v1/chat/completions",
            data=body, headers={"Content-Type": "application/json"})
        try:
            with _NO_PROXY.open(req, timeout=tmo) as resp:
                data = json.loads(resp.read())
            out = (((data.get("choices") or [{}])[0].get("message")) or {}).get("content") or ""
            out = out.strip()
            if not out:                 # 兜底：万一把正文写进 reasoning 里了
                out = ((((data.get("choices") or [{}])[0].get("message")) or {})
                       .get("reasoning_content") or "").strip()
            if idx > 1:
                note(f"摘要缩短输入后成功（第 {idx} 次，输入约 "
                     f"{approx_tokens(chunk)} tokens）")
            if out and use_cache and idx == 1:
                try:
                    _summary_cache_put(key, out, approx_tokens(text))
                except Exception:  # noqa: BLE001
                    pass
            return (out or None), "summarize"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__} {exc}"
            if idx < len(attempts):
                note(f"摘要第 {idx} 次失败（{last}），缩短输入重试")
    note(f"摘要失败，退化为硬截断：{last}")
    return None, "trim"


def summarize_transcript(transcript: str, model: str, ac: dict) -> tuple:
    return summarize_with(transcript, model, COMPACT_PROMPT,
                          int(ac.get("summary_max_tokens", 1024)),
                          float(ac.get("summary_timeout_sec", 180)))


def split_for_summary(text: str, chunk_tokens: int) -> list:
    """把长文切成不超过 chunk_tokens 的若干段。优先按行聚合，超长行才硬切。"""
    lines = text.splitlines() or [text]
    units = []
    for ln in lines:
        if approx_tokens(ln) <= chunk_tokens:
            units.append(ln)
            continue
        span = max(400, int(chunk_tokens * 1.8))
        for i in range(0, len(ln), span):
            units.append(ln[i:i + span])

    chunks, cur, cur_tok = [], [], 0
    for unit in units:
        tok = approx_tokens(unit)
        if cur and cur_tok + tok > chunk_tokens:
            chunks.append("\n".join(cur))
            cur, cur_tok = [], 0
        cur.append(unit)
        cur_tok += tok + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks or [text]


def summarize_huge(text: str, model: str, ac: dict, deadline: float) -> tuple:
    """map-reduce 摘要：分段各压一份，再合并。返回 (摘要, 方式, 段数)。"""
    hm = ac.get("huge_message") or {}
    chunk_tokens = int(hm.get("chunk_tokens", 6000))
    max_chunks = int(hm.get("max_chunks", 30))
    per_tokens = int(hm.get("chunk_summary_tokens", 384))
    timeout = float(ac.get("summary_timeout_sec", 180))

    chunks = split_for_summary(text, chunk_tokens)[:max_chunks]
    partials = []
    for idx, chunk in enumerate(chunks, 1):
        if time.time() > deadline:
            note(f"巨型消息摘要超时预算耗尽，已处理 {len(partials)}/{len(chunks)} 段")
            break
        part, _ = summarize_with("（长文第 %d/%d 段）\n%s" % (idx, len(chunks), chunk),
                                 model, HUGE_CHUNK_PROMPT, per_tokens, timeout)
        if part:
            partials.append(part)
    if not partials:
        return None, "trim", 0

    merged = "\n\n".join("[片段 %d/%d 摘要]\n%s" % (i, len(partials), p)
                         for i, p in enumerate(partials, 1))
    final_cap = int(ac.get("summary_max_tokens", 1024))
    if len(partials) > 1 and approx_tokens(merged) > final_cap * 1.5:
        reduced, _ = summarize_with(merged, model, HUGE_REDUCE_PROMPT, final_cap, timeout)
        if reduced:
            merged = reduced
    return merged, "mapreduce", len(partials)


def _norm_args(val) -> str:
    """把工具参数归一成可比字符串：dict / JSON 字符串 / 其它都收敛到同一种形态。"""
    if isinstance(val, str):
        try:
            return json.dumps(json.loads(val), sort_keys=True, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return " ".join(val.split())
    try:
        return json.dumps(val, sort_keys=True, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(val)


def goal_anchor(msgs: list, max_tokens: int = 2000):
    """取出「用户最初的任务」那条消息，压缩时永远原样留着。

    2026-12-01 与 llama 对齐：以前它是被当成普通历史一起摘要掉的。摘要一旦失败
    就退化成一句「较早的 N 条对话已被移除」，那句空话把任务目标也一起抹了，
    模型接下来只能瞎猜——这就是「压缩完不知道要干啥」的直接原因。
    """
    for m in msgs:
        if m.get("role") != "user":
            continue
        text = msg_full_text(m)
        if not text.strip():
            continue
        return {"role": "user", "content": clip_by_tokens(text, max_tokens)}
    return None


def dropped_digest(msgs: list, keep_last: int = 24) -> str:
    """把被移除的历史压成一份确定性清单（不调模型，绝不会失败）。

    摘要失败时的兜底：至少让模型知道「之前动过哪些文件、最后一步结果如何」。
    """
    picked = msgs[-keep_last:] if len(msgs) > keep_last else list(msgs)
    lines = []
    for m in picked:
        role = m.get("role")
        if role == "tool":
            lines.append("  · 工具返回：%s" % clip_by_tokens(
                msg_content(m).strip().replace("\n", " "), 60))
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            if calls:
                for c in calls:
                    fn = c.get("function") or {}
                    lines.append("  · 调用 %s(%s)" % (
                        fn.get("name"), clip_by_tokens(_norm_args(fn.get("arguments")), 90)))
            elif msg_content(m).strip():
                lines.append("  · 说了：%s" % clip_by_tokens(
                    msg_content(m).strip().replace("\n", " "), 90))
    if not lines:
        return ""
    more = len(msgs) - len(picked)
    head = ("（只列最后 %d 步；更早的 %d 条已省略）\n" % (len(picked), more)) if more > 0 else ""
    return head + "\n".join(lines)


def _head_with_marker(head: list, marker: str) -> list:
    """把「已压缩」标记并进 system 消息，而不是另起一条 system。

    2026-12-01 与 llama 对齐修复：以前写的是 `head + [{"role": "system",
    "content": marker}]`，Qwen 系的 chat template 有
    `raise_exception('System message must be at the beginning.')` —— 它要求 system
    只能是**第 0 条**，出现第二条就整个请求 500。strata 侧之前一直没被触发，
    是因为压缩在 strata 上几乎不触发（compaction.jsonl 只有 8 条）。
    """
    if head:
        first = head[0]
        text = msg_content(first)
        merged = (text + "\n\n" + marker) if text else marker
        return [dict(first, content=merged)] + list(head[1:])
    return [{"role": "system", "content": marker}]


def biggest_msg_index(msgs: list, min_tokens: int, allow_system: bool):
    """挑出体积最大的那条「可被摘要」的消息。多模态正文不碰（里面有图片）。

    2026-12-01 与 llama 对齐：按 msg_full_text 算（含 tool_calls.arguments），
    否则「正文很短、参数巨长」的写文件调用会漏掉。
    """
    best_i, best_t = None, 0
    for i, m in enumerate(msgs):
        if m.get("role") == "system" and not allow_system:
            continue
        if isinstance(m.get("content"), list):
            continue
        tok = approx_tokens(msg_full_text(m))
        if tok >= min_tokens and tok > best_t:
            best_i, best_t = i, tok
    return best_i


def merge_leading_systems(raw: bytes) -> bytes:
    """把多条 system 合成第 0 条一条（Qwen 系模板硬要求 system 只能是第 0 条，
    出现第二条或位置靠后整个请求 500；2026-11-27 llama 侧在线实测踩中，strata 同步）。
    代理链会叠出契约前缀 + 客户端自带 system 等多条——全部字符串内容的 system 按原序
    \\n\\n 合并；list（多模态）内容的原样保留。已满足「恰好第 0 条一条」时原字节返回。"""
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return raw
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return raw
    sys_set = {i for i, m in enumerate(msgs)
               if isinstance(m, dict) and m.get("role") == "system"}
    if not sys_set:
        return raw
    if sys_set == {0} and isinstance(msgs[0].get("content"), str):
        return raw
    texts, keep = [], []
    for i, m in enumerate(msgs):
        if i in sys_set and isinstance(m.get("content"), str):
            texts.append(m["content"])
        else:
            keep.append(m)
    merged_text = "\n\n".join(t for t in texts if t and t.strip())
    new_msgs = ([{"role": "system", "content": merged_text}] if merged_text else []) + keep
    body["messages"] = new_msgs
    note("[sys-merge] %d 条 system → 1 条（模板只认第 0 条）" % len(sys_set))
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def maybe_compact(raw: bytes, path: str) -> tuple:
    """转发前称一次重，超预算就把较早历史换成摘要。返回 (新请求体, 压缩记录)。"""
    cfg = current_cfg()
    ac = (cfg.get("proxy", {}) or {}).get("auto_compact", {}) or {}
    if not ac.get("enabled") or not path.startswith(CHAT_PATHS):
        return raw, None
    try:
        body = json.loads(raw)
    except Exception:
        return raw, None

    msgs = body.get("messages") or []
    if len(msgs) < 2:
        return raw, None

    # 触发线按「这个模型自己的 ctx」算，不是某个写死的数字
    model_key = body.get("model") or (cfg.get("server", {}) or {}).get("model_id") or ""
    ctx = model_ctx()
    trigger = float(ac.get("trigger_ratio", 0.90))
    keep_recent = int(ac.get("keep_recent_messages", 4))
    reserve = max(int(ac.get("reserve_for_reply", 2048)), int(body.get("max_tokens") or 0))
    budget = max(1024, ctx - reserve)
    line = budget * trigger

    approx = approx_msgs_tokens(msgs, body)
    if approx < line * 0.7:
        return raw, None                                 # 明显安全，连称都懒得称

    t0 = time.time()
    used = exact_tokens(msgs, body) or approx
    if used <= line:
        return raw, None

    info = {"trigger_tokens": used, "ctx": ctx, "budget": budget, "reserve": reserve,
            "model": model_key, "trigger_ratio": trigger, "approx_tokens": approx,
            "rounds": 0, "dropped": 0, "huge_chunks": 0, "method": None}
    out_msgs = list(msgs)

    # ── 阶段一（首选）：不可变历史块折叠（与 llama 侧共用 _local_guardrails/compact_blocks）。
    #    块字节冻结、只向尾部追加 ⇒ wire 前缀 append-only，前缀缓存能吃满；
    #    折叠边界保回合原子。模块异常时整段退回下面的旧滚动摘要兜底。
    blocks_done = False
    if ac.get("blocks_enabled", True):   # false = 强制走旧滚动摘要（回归/对照用）
        try:
            _gd = str(SKILL_DIR.parent / "_local_guardrails")
            if _gd not in sys.path:
                sys.path.insert(0, _gd)
            import compact_blocks
            folded, binfo = compact_blocks.fold(
                msgs, model=model_key, ac=ac, budget=budget, line=line, body=body,
                H={"full_text": msg_full_text,
                   "tool_text": tool_call_text,
                   "clip": clip_by_tokens, "approx": approx_tokens,
                   "token_est": approx_msgs_tokens,
                   "summarize": lambda t: summarize_transcript(t, model_key, ac),
                   "skeleton": dropped_digest,
                   "chain_path": str(BLOCKS_PATH), "note": note,
                    "archive_path": str(ARCHIVE_PATH), "images_dir": str(IMAGES_DIR),
                     "sections": COMPACT_SECTIONS})  # P5 门禁六段标题
            if folded is not None:
                out_msgs = folded
                info.update(rounds=1, method=binfo["method"], dropped=binfo["dropped"],
                            after_tokens=approx_msgs_tokens(out_msgs, body),
                            n_blocks=binfo["n_blocks"], covered=binfo["covered"],
                            folded_new=binfo["folded_new"], partial=binfo.get("partial"),
                            stable_prefix_tokens=binfo["stable_prefix_tokens"],
                            distilled=binfo.get("distilled", 0))
                blocks_done = True
        except Exception as exc:  # noqa: BLE001
            note("[blocks] 块折叠异常，退回滚动摘要：%s %s" % (type(exc).__name__, exc))

    if not blocks_done:
        anchor = None

        for _round in range(1, int(ac.get("max_rounds", 3)) + 1):
            head = []
            i = 0
            while i < len(out_msgs) and out_msgs[i].get("role") == "system" and len(head) < 2:
                head.append(out_msgs[i])
                i += 1

            # 用户最初的任务原文永远原样留着，绝不进摘要（摘要只负责中途经过）。
            # 第 2 轮起它已经贴在 head 后面，靠对象身份认出来并跳过。
            if anchor is None:
                anchor = goal_anchor(out_msgs[i:])
            anchor_here = (anchor is not None and i < len(out_msgs) and out_msgs[i] is anchor)
            start = i + 1 if anchor_here else i

            last = out_msgs[-1]
            cut_at = len(out_msgs) - 1 - keep_recent
            if cut_at - start <= 0:
                break                                    # 没有可裁的中间段了

            to_summarize = out_msgs[start:cut_at]
            # 增量摘要：先看这段中间历史里有多大一截是「上一轮已经压过的」。
            # 客户端每轮都把整段历史重发，中间段只会变长不会变短，所以几乎每次都能
            # 命中一个不小的前缀——只把新增的尾巴交给模型，摘要接起来继续用。
            sigs = [msg_sig(m) for m in to_summarize]
            try:
                prev_digest, covered = digest_lookup(sigs, model_key)
            except Exception:  # noqa: BLE001
                prev_digest, covered = None, 0
            if covered > len(to_summarize):
                prev_digest, covered = None, 0
            fresh = to_summarize[covered:]

            parts = []
            if anchor_here:
                # 喂给摘要器，让它能把【任务目标】写对；原文另有保留，不怕写歪
                parts.append("user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：%s"
                             % msg_full_text(anchor))
            if prev_digest:
                parts.append("以下是这段历史更早部分的既有摘要（不要重复它，只需在末尾补充新增内容）：\n%s"
                             % prev_digest)
            if fresh:
                parts.extend("%s: %s" % (m.get("role"), msg_full_text(m)) for m in fresh)
            # 输入上限：strata 冷盘 prefill 慢，summary_input_max_tokens 兜住超时线
            transcript = clip_by_tokens(
                "\n".join(parts),
                min(int(budget * 0.6), int(ac.get("summary_input_max_tokens", 60000))))

            if not fresh and prev_digest:
                summary, method = prev_digest, "reuse"
                note("压缩复用上一轮摘要[%s]：这 %d 条历史早已压过，本轮不再自调"
                     % (model_key, len(to_summarize)))
            else:
                summary, method = summarize_transcript(transcript, model_key, ac)
                if summary and prev_digest:
                    summary = (prev_digest.rstrip()
                               + "\n\n[其后新增 %d 条的摘要]\n" % len(fresh)
                               + summary.strip())
                    method = method + "+append"
            if summary:
                try:
                    digest_store(sigs, summary, model_key)
                except Exception:  # noqa: BLE001
                    pass

            if summary:
                marker = ("[上下文自动压缩] 下面这段是较早 %d 条对话的交接摘要，"
                          "原文已移除以腾出上下文空间。请据此理解已完成的工作与约束：\n%s"
                          ) % (len(to_summarize), summary)
            else:
                digest = dropped_digest(to_summarize)
                if digest:
                    marker = ("[上下文压缩] 较早 %d 条对话已被移除（摘要没写成，这里只列骨架，"
                              "细节已不可恢复，需要时重新读文件确认）。\n%s"
                              ) % (len(to_summarize), digest)
                else:
                    marker = "[上下文压缩] 较早的 %d 条对话已被移除以腾出上下文空间。" % len(to_summarize)

            middle = out_msgs[cut_at:-1]
            kept = ([anchor] + middle) if anchor is not None else middle
            out_msgs = _head_with_marker(head, marker) + kept + [last]
            after = approx_msgs_tokens(out_msgs, body)
            info.update(rounds=_round, method=method,
                        dropped=info["dropped"] + len(to_summarize), after_tokens=after)
            if after <= line:
                break

    # ── 阶段二：巨型单条（历史压完还超线，或压根没有历史可压）
    hm = ac.get("huge_message") or {}
    if hm.get("enabled"):
        deadline = t0 + float(hm.get("budget_sec", 300))
        min_tokens = int(hm.get("min_tokens", 8000))
        defer_system = bool(hm.get("touch_system_only_if_needed", True))

        for _pass in (1, 2):
            if approx_msgs_tokens(out_msgs, body) <= line:
                break
            allow_system = (_pass == 2) or not defer_system
            idx = biggest_msg_index(out_msgs, min_tokens, allow_system)
            if idx is None:
                break

            text = msg_full_text(out_msgs[idx])
            summary, method, chunks = summarize_huge(text, model_key, ac, deadline)
            # 大头在 tool_calls.arguments 时，只换 content 没用——参数还在那儿。
            # 摘要后把 tool_calls 摘掉，只留工具名，避免参数原样占着上下文。
            trimmed = {k: v for k, v in out_msgs[idx].items() if k != "tool_calls"}
            if summary:
                out_msgs[idx] = dict(trimmed, content=(
                    "[上下文自动压缩] 原文过长已按 %d 段分别摘要再合并，"
                    "下面是它的摘要：\n%s" % (chunks, summary)))
                info["huge_chunks"] += chunks
                tag = method
            else:
                out_msgs[idx] = dict(trimmed, content=clip_by_tokens(text, int(line * 0.7)))
                tag = "trim"
            info.update(method="+".join([p for p in (info.get("method"), tag) if p]),
                        after_tokens=approx_msgs_tokens(out_msgs, body))

    if not info.get("method"):
        return raw, None                                 # 两个阶段都没动手，别白记一笔

    body["messages"] = out_msgs
    info["elapsed_sec"] = round(time.time() - t0, 1)
    info["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    note("上下文压缩[%s ctx=%d]：%d → %s tokens（%s，丢 %d 条历史 / %d 段摘要，%.1fs）"
         % (info.get("model"), ctx, used, info.get("after_tokens"), info.get("method"),
            info["dropped"], info["huge_chunks"], info["elapsed_sec"]))
    try:
        with COMPACT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(info, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return json.dumps(body, ensure_ascii=False).encode("utf-8"), info


# ---------------------------------------------------------------- 代理


HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host",
}


def _apply_guardrails(body, path: str):
    """共享护栏（llama / strata 通用）的薄封装：延迟导入、热重载配置、关思考适配器。

    STRATA 走的是自己的 serve/server.py，没有 llama 的 loop_guard，所以这里
    detect_repeat 交给 config.json 的 guardrails 段决定。入参可能是 bytes 也可能是
    dict，出参与入参同型。任何异常都吞掉原样放行——护栏绝不能挡住正常请求。
    """
    was_bytes = isinstance(body, (bytes, bytearray))
    try:
        payload = json.loads(body) if was_bytes else body
    except Exception:
        return body
    if not isinstance(payload, dict):
        return body
    try:
        guard_dir = str(SKILL_DIR.parent / "_local_guardrails")
        if guard_dir not in sys.path:
            sys.path.insert(0, guard_dir)
        from guardrails import run_guardrails

        def _think_off(b):
            kw = dict(b.get("chat_template_kwargs") or {})
            if kw.get("enable_thinking") is not False:
                kw["enable_thinking"] = False
                b["chat_template_kwargs"] = kw
                return True
            return False

        new_body, _info = run_guardrails(payload, path, current_cfg(), log=note, think_off=_think_off)
        if _info is None:
            return body
        return json.dumps(new_body, ensure_ascii=False).encode() if was_bytes else new_body
    except Exception as exc:  # noqa: BLE001
        note("[guardrails] 异常，原样放行：%s %s" % (type(exc).__name__, exc))
        return body


def _trim_codex_app_tools(body, path: str):
    """STRATA 专用：裁剪 Codex 桌面端塞给本地模型的云端 Apps 工具 schema。

    Codex 会把账号里所有 Apps 连接器（GitHub / Google Drive / Gmail / 日历等）
    的完整工具定义都放进每个 `/v1/responses` 请求。实测 17 个连接器约占 428KB
    文本、折合约 11 万 token，单是工具定义就能把本地 Qwen4 的 131072 窗口撑爆，
    而正文只有 ~9KB。云端模型不受本代理影响，所以这里只裁剪经过本代理的本地请求。
    保留 shell / 文件 / 浏览器 / 子代理等本地工具；任何异常原样放行。
    """
    try:
        proxy_cfg = (current_cfg().get("proxy", {}) or {})
        trim_cfg = proxy_cfg.get("codex_trim_app_tools", {}) or {}
        if isinstance(trim_cfg, dict) and trim_cfg.get("enabled", True) is False:
            return body, None
        if path.split("?", 1)[0].rstrip("/").endswith("/responses") is False:
            return body, None
        prefixes = trim_cfg.get("prefixes") if isinstance(trim_cfg, dict) else None
        if not prefixes:
            prefixes = ["mcp__codex_apps__"]
        payload = json.loads(body)
        if not isinstance(payload, dict):
            return body, None
        tools = payload.get("tools")
        if not isinstance(tools, list) or not tools:
            return body, None
        kept = []
        dropped = []
        for tool in tools:
            name = tool.get("name") if isinstance(tool, dict) else None
            if isinstance(name, str) and any(name.startswith(p) for p in prefixes):
                dropped.append((name, len(json.dumps(tool, ensure_ascii=False).encode("utf-8"))))
            else:
                kept.append(tool)
        if not dropped:
            return body, None
        payload["tools"] = kept
        # 如果 tool_choice 被强制指定到被裁掉的工具，退回自动选择，避免上游 400。
        choice = payload.get("tool_choice")
        if isinstance(choice, dict):
            cname = choice.get("name")
            if isinstance(cname, str) and any(cname.startswith(p) for p in prefixes):
                payload["tool_choice"] = "auto"
        new_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        info = {
            "dropped": len(dropped),
            "tools_before": len(tools),
            "tools_after": len(kept),
            "bytes_before": len(body),
            "bytes_after": len(new_body),
            "dropped_bytes": sum(b for _, b in dropped),
        }
        return new_body, info
    except Exception as exc:  # noqa: BLE001
        note("[codex] 工具裁剪异常，原样放行：%s %s" % (type(exc).__name__, exc))
        return body, None


def _apply_external_state(body, path: str, state_dir):
    """外置任务契约/进度状态/循环硬中断——llama / strata 共用。

    注入的 system 前缀放在消息数组位置 0，STRATA 的 maybe_compact head 保留前两条
    system，所以契约永远不会被压掉。异常吞掉原样放行。
    """
    try:
        cfg = current_cfg()
        es_cfg = (cfg.get("proxy", {}) or {}).get("external_state", {}) or {}
        if not es_cfg.get("enabled"):
            return body, None
        guard_dir = str(SKILL_DIR.parent / "_local_guardrails")
        if guard_dir not in sys.path:
            sys.path.insert(0, guard_dir)
        from external_state import run_external_state

        def _think_off(b):
            kw = dict(b.get("chat_template_kwargs") or {})
            if kw.get("enable_thinking") is not False:
                kw["enable_thinking"] = False
                b["chat_template_kwargs"] = kw
                return True
            return False

        sd = es_cfg.get("state_dir") or str(SKILL_DIR / "_STATE")
        new_body, info = run_external_state(
            body, path, cfg, sd, log=note, think_off=_think_off)
        return new_body, info
    except Exception as exc:  # noqa: BLE001
        note("[external_state] 异常，原样放行：%s %s" % (type(exc).__name__, exc))
        return body, None


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "strata-autopilot-proxy"
    timeout = 3600

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except Exception as exc:  # noqa: BLE001
            note(f"[proxy] 请求处理异常：{type(exc).__name__} {exc}\n{traceback.format_exc()}")
            raise

    def log_message(self, fmt, *args):
        try:
            note(f"[proxy] {self.command} {self.path}")
        except Exception:
            pass

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            data = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(size)
                self.rfile.readline()
            return data
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _relay(self, method: str, body: bytes) -> None:
        try:
            self._do_relay(method, body)
        except Exception as exc:  # noqa: BLE001
            note(f"[proxy] 转发异常：{type(exc).__name__} {exc}\n{traceback.format_exc()}")
            try:
                self._send(500, json.dumps({"error": f"proxy internal error: {exc}"}).encode())
            except Exception:
                pass

    def _do_relay(self, method: str, body: bytes) -> None:
        path = self.path
        self._compact_info = None                 # keep-alive 会复用同一个 handler，别让上一轮的标记串台
        self._external_info = None
        self._codex_trim_info = None
        proxy = CFG.get("proxy", {})
        hot = [p for p in proxy.get("hotload_on_paths", [])]

        # /v1/models 探活：按配置把模型 id 与全部 alias 都报 loaded，直接 200，不叫醒模型。
        # DSH 切会话模型前会先 GET 这里，发现目标 id 不在列表里就直接弹回——所以
        # 模型睡着时也必须如实列出 id 与全部 alias（真实装载交给第一句推理请求 pick_model）。
        if (method in ("GET", "HEAD")
                and path.split("?")[0].rstrip("/").endswith("/v1/models")
                and proxy.get("wake_on_models_probe")):
            if parse_qs(urlsplit(path).query).get("client_version"):
                # Codex 模型目录探针：必须回它自己的 {"models":[ModelInfo...]} 结构。
                payload = codex_models_catalog()
            else:
                payload = merged_models({"data": []})
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            LAST_RELAY["at"] = time.time()
            return

        if method in ("POST", "PUT") and any(path.startswith(p) for p in hot):
            # 只有真要推理的请求才把 Q6_K 模型叫醒。传改写前的原始 body，
            # 让 ensure_loaded → pick_model 能读到客户端真实的 model id。
            if not ensure_loaded(body, float(current_cfg()["lifecycle"]["startup_timeout_sec"])):
                self._send(504, json.dumps({"error": "local model failed to load in time"}).encode())
                return
            LAST_RELAY["at"] = time.time()
            # Codex 桌面请求会携带巨量云端 Apps 工具 schema，先裁掉再进护栏/压缩/引擎。
            body, trim_info = _trim_codex_app_tools(body, path)
            if trim_info:
                self._codex_trim_info = trim_info
                note("[codex] 裁剪云端 apps 工具：%d/%d 个，%d → %d 字节（省 %d 字节）"
                     % (trim_info["dropped"], trim_info["tools_before"],
                        trim_info["bytes_before"], trim_info["bytes_after"],
                        trim_info["dropped_bytes"]))
            # 共享护栏 + 外置任务契约：都要早于压缩。压缩 head 保留前两条 system，
            # 所以外置状态注入的位置 0 system 前缀不会被压掉；护栏签名也要在剪历史前配。
            body = _apply_guardrails(body, path)
            body, ext_info = _apply_external_state(body, path, None)
            if ext_info:
                self._external_info = ext_info
            # 模型已热，转发前称一次重：超触发线（0.90）就折叠较早历史再发
            body = merge_leading_systems(body)
            try:
                body, cinfo = maybe_compact(body, path)
                if cinfo:
                    self._compact_info = cinfo
            except Exception as exc:  # noqa: BLE001
                note(f"[compact] 压缩环节异常，原样转发：{type(exc).__name__} {exc}")
            # P1 召回：放在压缩之后——原文是一次性尾部 user，不进块链签名
            ac_now = ((CFG.get("proxy", {}) or {}).get("auto_compact", {}) or {})
            if ac_now.get("recall_enabled", True):
                try:
                    _gd = str(SKILL_DIR.parent / "_local_guardrails")
                    if _gd not in sys.path:
                        sys.path.insert(0, _gd)
                    from compact_archive import apply_recall
                    body, recall_info = apply_recall(
                        body, archive_path=str(ARCHIVE_PATH),
                        ledger_path=str(RECALL_LEDGER_PATH), note=note)
                    if recall_info:
                        note("[recall] 召回注入 %s" % ",".join(recall_info["injected"]))
                except Exception as exc:  # noqa: BLE001
                    note("[recall] 召回异常（不影响正常请求）：%s %s" % (type(exc).__name__, exc))
        elif not server_up():
            # 探活/列表类请求：模型睡着就如实说没货，不打扰它
            self._send(503, json.dumps({"error": "local model not loaded"}).encode())
            return
        else:
            LAST_RELAY["at"] = time.time()

        up_headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
        up_headers["Host"] = f"127.0.0.1:{internal_port()}"
        url = f"http://127.0.0.1:{internal_port()}{path}"
        req = urllib.request.Request(url, data=body or None, headers=up_headers, method=method)
        try:
            resp = _NO_PROXY.open(req, timeout=float(proxy.get("relay_timeout_sec", 3600)))
        except urllib.error.HTTPError as exc:
            resp = exc
        except Exception as exc:  # noqa: BLE001
            note(f"转发失败 {method} {path}：{type(exc).__name__} {exc}")
            self._send(502, json.dumps({"error": f"upstream unreachable: {exc}"}).encode())
            return

        self.send_response(int(resp.status))
        cinfo = getattr(self, "_compact_info", None)
        if cinfo:
            # 让调用方能直接从响应头看出「这次请求被压缩了」，不用翻日志
            self.send_header("X-Context-Compacted", "%s dropped=%d %s->%s tokens in %.1fs" % (
                cinfo.get("method"), cinfo.get("dropped"), cinfo.get("trigger_tokens"),
                cinfo.get("after_tokens"), cinfo.get("elapsed_sec")))
            self._compact_info = None
        ext_info = getattr(self, "_external_info", None)
        if ext_info:
            self.send_header("X-External-State", "injected=%s loop_break=%s%s" % (
                ext_info.get("injected", False), ext_info.get("loop_break", False),
                (" sim=%s" % ext_info.get("similarity")) if ext_info.get("loop_break") else ""))
            self._external_info = None
        trim_info = getattr(self, "_codex_trim_info", None)
        if trim_info:
            self.send_header("X-Codex-Tools-Trimmed", "%d/%d bytes=%d->%d" % (
                trim_info["dropped"], trim_info["tools_before"],
                trim_info["bytes_before"], trim_info["bytes_after"]))
            self._codex_trim_info = None
        for key, val in resp.headers.items():
            if key.lower() in HOP_HEADERS:
                continue
            try:
                self.send_header(key, val)
            except Exception:
                pass
        self._stream_body(resp)

    def _stream_body(self, resp) -> None:
        """流式优先：chunked 边收边吐，SSE 不被憋住。"""
        try:
            if self.request_version == "HTTP/1.0":
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            # 用 read1 而非 read：HTTPResponse.read(n) 会一直攒够 n 字节（或等到 EOF）
            # 才返回，短回答（<16KB 的 SSE）会被整段憋到生成结束才吐出来，用户侧表现
            # 就是"问一句话几分钟不出字、然后一次性刷屏"。read1 有多少吐多少。
            # 2026-11-28 实测首块延迟 read=3.61s vs read1=0.30s。
            _reader = getattr(resp, "read1", None) or resp.read
            while True:
                chunk = _reader(16384)
                if not chunk:
                    break
                # 长流式请求期间持续刷新活跃时间：watchdog_loop 判 idle 只看
                # LAST_RELAY/req_last_use/CPU 增量；GPU 主导 decode 时 CPU 增量可能
                # 低于 cpu_activity_delta_sec，若这里不刷新，>idle_timeout_sec 的
                # 单次请求会被误判空闲而强杀引擎（2026-11-30 扩大审查修）。
                LAST_RELAY["at"] = time.time()
                self.wfile.write(b"%X\r\n" % len(chunk) + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except Exception as exc:  # noqa: BLE001
            note(f"回写响应出错：{type(exc).__name__} {exc}")
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        self._relay("GET", None)

    def do_POST(self):
        self._relay("POST", self._read_body())

    def do_PUT(self):
        self._relay("PUT", self._read_body())

    def do_DELETE(self):
        self._relay("DELETE", None)

    def do_HEAD(self):
        self._relay("HEAD", None)

    def do_OPTIONS(self):
        self._send(200, b"{}")


# ---------------------------------------------------------------- 守夜循环


def watchdog_loop() -> None:
    last_cpu = None
    last_engine_cpu = None
    last_report = 0.0
    was_ready = False
    activity = time.time()

    while True:
        try:
            cfg_now = current_cfg()
            lc = cfg_now.get("lifecycle", {})
            # 2026-11-23 用户要求恢复空闲 300s 自动卸载（旧 11-22 "取消卸载" 注释已作废）；
            # 读 config 的 auto_unload_on_idle 键，默认 true。显式 stop / 切模型互斥 / 自愈重启照常。
            auto_unload_on_idle = bool(lc.get("auto_unload_on_idle", True))
            timeout = float(lc.get("idle_timeout_sec", 300))
            loop = float(lc.get("service_loop_sec", 3))
            cpu_thr = float(lc.get("cpu_activity_delta_sec", 0.05))

            req = load_json(REQUEST_PATH, {}) or {}
            action = req.get("action", "stopped")
            req_last_use = float(req.get("last_use", 0) or 0)
            now = time.time()

            running = server_up()
            if action != "start" and running:
                with LOCK:
                    shutdown("request-stopped")
                running = False
                last_cpu = last_engine_cpu = None
                was_ready = False
                activity = now

            # AI 端 `use` 写了 action=start 却没人执行 —— 守夜循环必须自己动手。
            # （代理那条路只能等真实推理请求进来才触发，预加载命令得在这里落实。）
            if action == "start" and not running:
                with LOCK:
                    if not server_up():
                        if port_busy(internal_port()):
                            # 可能是上一任守夜人留下的孤儿服务端，先清一次再判
                            reap_orphans()
                        if port_busy(internal_port()):
                            note(f"内部端口 {internal_port()} 被非托管进程占用，跳过启动")
                        else:
                            leftover = engine_pids()
                            if leftover:
                                note(f"上一任引擎 {leftover} 仍在退出，等它走干净再加载")
                                wait_engines_gone(float(lc.get("engine_exit_timeout_sec", 90)))
                            want = req.get("model_key") or (cfg_now.get("models", {}) or {}).get("default")
                            launch(want)
                running = server_up()
                if running:
                    activity = now

            if running:
                # 三个信号取最新：代理自己的转发时刻、服务端 CPU、引擎 CPU
                cur_cpu = cpu_seconds(SRV["pid"])
                eps = engine_pids()
                cur_engine = max([cpu_seconds(p) or 0.0 for p in eps], default=None)

                active = False
                if cur_cpu is not None and last_cpu is not None and (cur_cpu - last_cpu) > cpu_thr:
                    active = True
                if cur_engine is not None and last_engine_cpu is not None and (cur_engine - last_engine_cpu) > cpu_thr:
                    active = True
                last_cpu, last_engine_cpu = cur_cpu, cur_engine

                # 刚就绪的那一刻要重置倒计时：冷启动本身要 100 s，
                # 不能让「发起加载的时刻」就开始算空闲，否则刚起来就被判闲置。
                healthy_now = ready_ok(internal_port())
                if healthy_now and not was_ready:
                    note("模型就绪，空闲倒计时从现在起算")
                    activity = now
                was_ready = healthy_now

                activity = max(activity, req_last_use, LAST_RELAY["at"])
                if active:
                    activity = now
                idle = now - activity

                if auto_unload_on_idle and idle >= timeout:
                    with LOCK:
                        shutdown("idle-timeout")
                    running = False
                    last_cpu = last_engine_cpu = None
                    activity = now
                    idle = 0.0
            else:
                idle = 0.0
                activity = now

            dump_json(HEARTBEAT_PATH, {
                "watchdog_pid": os.getpid(),
                "watchdog_alive": True,
                "heartbeat_at": now,
                "running": running,
                "healthy": ready_ok(internal_port()) if running else False,
                "server_pid": SRV.get("pid"),
                "model_id": SRV.get("model_id"),
                "model_key": SRV.get("model_key"),
                "internal_port": internal_port(),
                "proxy_port": proxy_port(),
                "base_url": f"http://127.0.0.1:{proxy_port()}/v1",
                "uptime_sec": round(now - float(SRV.get("started_at") or now), 1) if running else 0.0,
                "idle_sec": round(idle, 1),
                "idle_remaining_sec": round(max(0.0, timeout - idle), 1) if auto_unload_on_idle else None,
                "idle_timeout_sec": timeout,
                "auto_unload_on_idle": auto_unload_on_idle,
                "log_path": SRV.get("log_path"),
            })

            if now - last_report > 30:
                last_report = now
                note(f"心跳 running={running} idle={idle:.0f}s/{timeout:.0f}s")
        except Exception as exc:  # noqa: BLE001
            note(f"守夜循环异常：{type(exc).__name__}: {exc}\n{traceback.format_exc()}")

        time.sleep(float(CFG.get("lifecycle", {}).get("service_loop_sec", 3)))


# ---------------------------------------------------------------- 入口


def main() -> int:
    global CFG, CFG_MTIME
    CFG = load_json(CONFIG_PATH, None)
    if CFG is None:
        note(f"配置文件缺失：{CONFIG_PATH}")
        return 1
    CFG_MTIME = CONFIG_PATH.stat().st_mtime

    proxy = CFG.get("proxy", {})
    host = proxy.get("listen_host", "0.0.0.0")
    port = int(proxy.get("listen_port", 11500))

    # 先把上一任留下的孤儿清掉：Stop-ScheduledTask 只杀守夜人自己，
    # 它拉的 serve/server.py 会活下来占住内部端口，不清的话新实例永远起不来服务端。
    killed = reap_orphans(force=True)
    if killed:
        note(f"启动时清理了 {killed} 个遗留进程")

    # 守夜人是开机自启的：在这里对齐一次，桌面端任何时候去启动模型都能读到有效路径，
    # 不必等到第一次切模型才发现路径过期。
    fix_engine_paths()

    threading.Thread(target=watchdog_loop, daemon=True).start()

    httpd = ThreadingHTTPServer((host, port), ProxyHandler)
    note(f"守夜人苏醒 pid={os.getpid()} 代理 {host}:{port} -> 内部 {internal_port()}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if server_up():
            shutdown("watchdog-exit")
    return 0




# === 多模型三方互斥补丁（幂等，可重复执行）====================================
# 三份本地模型共用一张 10GB 卡，切模型必须把上一个卸掉。原版只认一个 peer，
# 这里在不改动原有调用点的前提下覆盖 maybe_evict_peer：配置了 peers 列表就逐个
# 驱逐，没配置就完全保持原样（向后兼容）。
if not globals().get("_MULTIPEER_PATCHED"):
    _MULTIPEER_PATCHED = True
    _ORIG_MAYBE_EVICT_PEER = maybe_evict_peer

    def _peer_alive_for(p):
        d = p.get("peer_dir")
        if not d:
            return False
        hb = load_json(Path(d) / "runtime" / "heartbeat.json", {}) or {}
        if hb.get("running") or hb.get("server_pid") or hb.get("engines"):
            return True
        port = p.get("peer_internal_port")
        return bool(port) and port_busy(int(port), timeout=0.3)

    def maybe_evict_peer(reason: str) -> None:
        c = peer_cfg()
        peers = c.get("peers")
        if not peers:
            return _ORIG_MAYBE_EVICT_PEER(reason)
        if not c.get("enabled", True):
            return
        for p in peers:
            if not p.get("enabled", True) or not p.get("peer_dir"):
                continue
            if not _peer_alive_for(p):
                continue
            if time.time() - PEER.get("last_fail", 0.0) < 60:
                continue                      # 刚失败过，60s 内不再反复 spawn
            name = p.get("peer_name", "对面的本地模型")
            script = Path(p["peer_dir"]) / p.get("peer_script", "scripts/llama_lifecycle.py")
            if not script.exists():
                note("[互斥] 找不到 %s，跳过关闭 %s" % (script, name))
                continue
            t0 = time.time()
            try:
                r = subprocess.run(
                    [_peer_python(), str(script), "stop"],
                    capture_output=True, timeout=float(p.get("timeout_sec", 150)),
                    creationflags=CREATE_NO_WINDOW,
                )
                cost = time.time() - t0
                if r.returncode == 0 and not _peer_alive_for(p):
                    note("[互斥] %s → 已关闭 %s（%.1fs）" % (reason, name, cost))
                else:
                    PEER["last_fail"] = time.time()
                    note("[互斥] %s → 关 %s 没干净（rc=%s，%.1fs）" % (reason, name, r.returncode, cost))
            except Exception as exc:  # noqa: BLE001
                PEER["last_fail"] = time.time()
                note("[互斥] 关 %s 失败：%s: %s" % (name, type(exc).__name__, exc))
# === 三方互斥补丁结束 ==========================================================

# === V2 入口转发（A3-migration-map）==========================================
# 计划任务仍然运行本脚本；__main__ 段优先转发到 V2 包树的应用入口
# （watchdog.app.application.main），V2 装配失败（包树未安装/端口冲突/配置
# 损坏被拒）时打印原因并原样回落到上面的 V1 main()，保证过渡期行为可控。
# 用 DSH_WATCHDOG_V2=0 可显式强制走 V1（回滚开关）。
if __name__ == "__main__":
    if os.environ.get("DSH_WATCHDOG_V2", "1") != "0":
        try:
            sys.path.insert(0, str(SKILL_DIR))
            from watchdog.app.application import main as _v2_main
            sys.exit(_v2_main())
        except SystemExit:
            raise
        except BaseException as exc:  # noqa: BLE001 — 转发失败必须回落，不能让守夜人空转
            try:
                note(f"[V2] 入口转发失败，回落 V1：{type(exc).__name__}: {exc}")
            except Exception:
                print(f"[V2] 入口转发失败，回落 V1：{type(exc).__name__}: {exc}",
                      file=sys.stderr)
    sys.exit(main())
