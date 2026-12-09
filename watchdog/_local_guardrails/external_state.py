#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
外置任务记忆（external state）—— llama / strata 两个守夜人共用的「无状态执行器」记忆层。

解决的问题（2026-11-22 用户提问的落地）：
  本地小模型压缩几次上下文后就开始循环 / 忘了最初任务。根因是「任务目标 + 进度」
  只活在对话历史里，压缩会把它摘要掉、多轮后语义漂移。DSH 之所以不丢，是因为
  目标/进度/摘要外置在宿主侧（goal / todo / 摘要模板），模型每轮都能重新读到。

本模块把这套机制搬到两个本地模型：
  _STATE/CONTRACT.md   任务契约（目标原话 + 硬约束 + 完成标准 + 当前阶段）——外部写，模型只读
  _STATE/progress.json 步骤状态（done/current/pending + evidence）——外部证据驱动
  _STATE/summary.md    滚动摘要（只记「做过什么」，每轮基于原文重写，不做摘要的摘要）
  _STATE/log/turn-*.md 每轮原文留档，可搜索，可回溯重写 summary

守夜人每轮把契约/进度/摘要拼成一个 system 前缀插到请求最前面（压缩 head 保留前两条
system，前缀永远在位置 0，所以不会被压掉）。同时用 difflib 比较相邻 assistant 轮，
相似度 >= 阈值就判定「复读循环」，注入硬纠正并重灌完整契约。

设计原则（与 guardrails.py 一致）：
  - 只作用于 POST 推理请求；探活/列表放行；
  - 注入幂等（用标记识别，重复调用只更新不叠加）；
  - 缺文件/坏配置一律静默放行，绝不挡正常请求；
  - body 可能是 bytes（loop_guard 之后），出参与入参同型。

接口
----
    from external_state import run_external_state
    body, info = run_external_state(body, path, cfg, state_dir, log=note, think_off=adapter)

  cfg 读 cfg["proxy"]["external_state"]（下面各开关默认值见 _default_cfg）。
  info 为 None 表示本轮无任何改动；否则 dict(kind, injected, loop_break, ...)。
"""
from __future__ import annotations

import difflib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

CHAT_PATHS = ("/v1/chat/completions", "/v1/messages", "/chat/completions",
              "/v1/completions", "/completions", "/completion")

# 守夜人是 ThreadingHTTPServer（每个请求一条线程），而 _STATE 是「读-改-写」的共享文件。
# 不加锁时实测（2026-11-28 复审）：8 个并发请求同时锚定，CONTRACT.md 被交错写成无法解码的
# 乱码字节（UnicodeDecodeError: 0x8b 是孤立的 UTF-8 续字节）；并发写摘要时 8 条丢 7 条。
# 锁只保护本进程内的读写——llama / strata 两个守夜人是两个进程、各用各的 _STATE 目录，
# 不存在跨进程共享，所以进程内锁足够。
_STATE_LOCK = threading.RLock()

# turn 原文留档上限：每请求一个文件、永不覆盖，长期运行会无限膨胀（三轮复审实测
# strata 侧已 229 个）。保留最近这么多份，更早的删掉。
_MAX_TURN_LOGS = 300
# turn 留档文件名的序号计数器。不能用 int(time.time()*1e6)%1000000：Windows 上 time()
# 按 ~15.6ms 的 tick 跳（2026-11-30 实测），同一 tick 内微秒字段完全相同，连写两条
# 会生成同名文件，_write_atomic 的 os.replace 把上一轮静默覆盖（6 条只留 4 条）。
# 改用进程内单调计数 + 存在性检查，保证同一秒内的多次写入各有独立文件。
_TURN_FILE_SEQ = 0
# 单份留档的正文上限。留档要能回溯原文，但用户粘一段 2MB 日志进对话不该把磁盘写爆；
# 超出部分截断并标注（原文仍在会话里，只是不重复落盘）。
_MAX_TURN_LOG_CHARS = 200_000

# 留档脱敏（2026-11-28 十一轮复审）：留档是**明文落盘且永久保留**的（最近 300 份、没有
# 有效期），用户完全可能在对话里粘 API key、口令、私钥来让人看配置。实测把
# "api_key=sk-proj-…" 写进对话后，原文一字不改进了 _STATE/log/turn-*.md —— 等于把密钥
# 长期摊在磁盘上，还会被后续的 grep/打包/备份带出去。
# 只脱**留档**这一份：发给模型的请求体、契约、摘要一律不动（脱敏会破坏模型理解上下文）。
_SECRET_PATTERNS = (
    # 顺序很重要（十一轮复审实测）：先把"最具体"的匹配掉，再让宽泛规则兜底。
    # 原先通用的 `key=值` 排在中文口令规则前面，`api_key=sk-xxx，口令是` 被它整段
    # 吞掉，导致后面那条「口令是 xxx」再也匹配不上，密码原样留在盘上。
    # PEM 私钥整块
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
               re.S),
    # sk-xxx / sk-proj-xxx 这类前缀明确的密钥
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{12,}", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}"),
    # 中文口令写法：口令是 xxx / 密码: xxx（值必须是非中文的连续符号串）
    re.compile(r"(?:口令|密码|密钥|秘钥)\s*(?:是|为|:|：|=)?\s*[A-Za-z0-9!@#$%^&*._\-]{6,}"),
    # key/token/secret/password=xxx 显式赋值。值的字符集**排除中文与中文标点**，
    # 否则会把后面的「，口令是」一起吃进匹配值里（上面那条就再没机会命中）。
    re.compile(r"(?i)\b(api[_\- ]?key|access[_\- ]?token|secret|password|passwd|pwd|"
               r"authorization)\b\s*[:=]\s*[A-Za-z0-9!@#$%^&*._\-+/=]{6,}"),
)
_REDACT_TOKEN = "«已脱敏»"


def _redact_secrets(text: str) -> str:
    """把凭据替换成占位符。**唯一用途是落盘**，不碰发给模型的请求体。

    作用面（2026-11-28 十一轮复审）：不只是 turn 留档——CONTRACT.md、summary.md、
    archive/ 下的旧契约、progress.json 的 evidence、_meta.json 的 task 摘要，全都是
    用户原文的持久化副本，全都要过这一关。落盘点统一走 `_write_atomic(redact=True)`。
    """
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        try:
            out = pat.sub(_REDACT_TOKEN, out)
        except Exception:
            continue
    return out

# 前缀标记：既是幂等键，也是压缩后辨认「这是我们注入的契约」的锚
STATE_MARK = "【外部任务契约·只读·压缩不会删除】"
LOOP_MARK = "【循环硬中断】"
PROGRESS_MARK = "【进度状态·只读】"
SUMMARY_MARK = "【滚动摘要·仅记录已做】"

_DEFAULTS = {
    "enabled": False,
    "inject_contract": True,
    "inject_progress": True,
    "inject_summary": True,
    "record_turns": True,
    # 2026-11-28 自动维护：空模板契约自动锚定 + 滚动原文摘要（纯规则，零模型调用）
    "auto_maintain": True,
    "auto_contract_min_chars": 30,
    "auto_summary_items": 6,
    # 稳定段（契约）留头部吃前缀缓存、易变段（进度/摘要）挪到尾部。
    # 2026-11-28 十轮复审：这个开关原先只存在于 inject_state 的 .get(..., True)，
    # _DEFAULTS 和 config.json 里都看不到，用户既发现不了也关不掉。
    "split_head_state": True,
    "loop_break": {
        "enabled": True,
        "similarity": 0.85,
        "min_chars": 80,
        "adjacent": True,
        "reinject_contract": True,
        "think_off_on_break": True,
    },
}


def _cfg(cfg: dict) -> dict:
    d = dict(_DEFAULTS)
    got = ((cfg or {}).get("proxy", {}) or {}).get("external_state", {}) or {}
    d.update({k: v for k, v in got.items() if k != "loop_break"})
    lb = dict(_DEFAULTS["loop_break"])
    lb.update(got.get("loop_break", {}) or {})
    d["loop_break"] = lb
    return d


def _state_dir(state_dir) -> Path | None:
    try:
        p = Path(state_dir)
        return p if p.is_dir() else None
    except Exception:
        return None


def _as_int(v, default: int, lo: int = 0) -> int:
    """把配置值稳妥地取成整数——写错类型不能打死整个自动维护。

    2026-11-28 十轮复审实测：`auto_contract_min_chars` 写成字符串 "abc" 时
    `int(...)` 抛 ValueError，被外层 `except Exception` 兜成「原样放行」，
    于是**契约锚定 + 滚动摘要 + 注入 + 记录全部静默失效**，日志只留一行
    「自动锚定契约失败 invalid literal for int()」。用户手滑一个引号，
    表现就是「模型又开始忘任务」，极难自查。配置读错只应退化成默认值。
    """
    try:
        n = int(float(v))  # 容忍 "30" / 30.0 / True
    except Exception:
        return default
    return max(lo, n)


def _as_float(v, default: float) -> float:
    """同 _as_int：相似度阈值写成字符串也不能让复读检测整个失效。"""
    try:
        return float(v)
    except Exception:
        return default


def _read(path: Path) -> str:
    # Windows 上 os.replace 顶替文件的瞬间，恰好并发的 open() 会撞 ERROR_SHARING_VIOLATION
    # → PermissionError [WinError 32]。这不是真错误，几十毫秒后就没有了，重试即可；
    # 否则一次瞬时冲突就会让 load_state 读到空、整份状态本轮失效。
    #
    # 注意：FileNotFoundError 不重试。文件不存在是稳定事实，重试只是白等
    # （2026-11-28 三轮复审实测：首次加载三个文件都不存在时白等 20ms×N）。
    for i in range(6):
        try:
            return path.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            return ""
        except PermissionError:
            time.sleep(0.02 * (i + 1))
        except Exception:
            return ""
    return ""


def _write_atomic(path: Path, text: str, redact: bool = True) -> None:
    """原子写：先写同目录临时文件再 os.replace 顶替。

    直接 write_text 有两个坑（2026-11-28 复审实测）：①并发交错会写出无法解码的乱码
    （UnicodeDecodeError: 孤立 UTF-8 续字节）；②写到一半被读到会读到空/半截，而
    load_state 读到空就判「整份状态未激活」，本轮注入直接失效。os.replace 同盘原子，
    读方要么看到旧内容、要么看到新内容。

    redact=True（默认）：落盘前脱敏凭据。_STATE 里每个文件都是用户原文的持久副本
    （契约/摘要/归档/留档/进度证据），用户把 API key 粘进对话就会长期明文留在磁盘上
    （2026-11-28 十一轮复审实测）。发给模型的请求体走的是 payload，不经过本函数，
    因此脱敏不会影响模型理解上下文。
    """
    if redact:
        text = _redact_secrets(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        # Windows：目标文件正被其他线程 open 着时 os.replace 会 PermissionError
        # [WinError 32]。短暂退避重试，绝大多数情况下一两次就成功。
        last = None
        for i in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last = exc
                time.sleep(0.02 * (i + 1))
        if last:
            raise last
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _cleanup_stale_tmp(folder: Path, older_than_sec: int = 600) -> None:
    """清理本模块遗留的 .tmp-* 残骸。

    _write_atomic 正常情况下会 os.replace 掉临时文件、异常时 unlink，但**进程被强杀 /
    断电 / 重启**时来不及清理，.tmp-* 就会永久留在 _STATE 目录里（2026-11-28 六轮复审
    实测：人为放 3 个残骸，跑完整轮自动维护后一个都没少）。

    宽限时间不能取 0：cutoff 与文件 mtime 都是毫秒级，新建文件的 mtime 有时略晚于
    cutoff，判据 `mtime < cutoff` 会随机落两侧——实测连跑 6 次，删掉的数量在 0~3 之间
    乱跳。真实要清的是崩溃遗留的旧文件（分钟级以上），宽限 600s 既安全又够快；
    正在写入的临时文件存活期是毫秒级，绝不会被这个阈值误删。
    """
    try:
        if not folder.is_dir():
            return
        cutoff = time.time() - older_than_sec
        # 先 list() 物化：Path.glob() 是惰性生成器，边遍历边 unlink 在某些平台上
        # 会让目录枚举跳过下一项。
        # 子目录也要扫（八轮复审实测）：归档目录 archive/ 里同样会有崩溃遗留的
        # .tmp-*，只清 _STATE 根会让它们留一辈子，而 archive 还会被检索/备份。
        for f in list(folder.glob(".tmp-*")) + list(folder.glob("*/.tmp-*")):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _part_text(p) -> str:
    if isinstance(p, str):
        return p
    if isinstance(p, dict):
        t = str(p.get("type", ""))
        if p.get("type") == "image_url" or "image" in t:
            return "[图片]"
        return str(p.get("text") or "")
    return ""


def _content(msg: dict) -> str:
    if not isinstance(msg, dict):  # 十六轮复审：纵深防御，畸形元素不当崩
        return ""
    c = msg.get("content")
    if isinstance(c, list):
        return " ".join(x for x in (_part_text(p) for p in c) if x)
    return str(c or "")


def _norm(s: str) -> str:
    return " ".join((s or "").split())


def _assistant_texts(msgs: list, min_chars: int) -> list:
    out = []
    for m in msgs:
        # 十六轮复审：messages 里可能混入非 dict 元素（畸形/半截请求），
        # m.get() 会抛 AttributeError 被最外层吞掉 ⇒ 整条注入静默失效。
        if not isinstance(m, dict):
            continue
        if m.get("role") != "assistant" or m.get("tool_calls"):
            continue
        c = _norm(_content(m))
        if len(c) >= min_chars:
            out.append(c)
    return out


def _similar_ratio(a: str, b: str, cap: int = 1500) -> float:
    """返回真实相似度（0~1），供日志/诊断用。_similar 只要布尔，两者共用同一算法。"""
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if min(la, lb) == 0:
        return 0.0
    head = difflib.SequenceMatcher(None, a[:cap], b[:cap], autojunk=False).ratio()
    tail = difflib.SequenceMatcher(None, a[-cap:], b[-cap:], autojunk=False).ratio()
    return min(head, tail)


def _similar(a: str, b: str, threshold: float, cap: int = 1500) -> bool:
    if a == b:
        return True
    la, lb = len(a), len(b)
    if min(la, lb) == 0:
        return False
    if 2.0 * min(la, lb) / (la + lb) < threshold:
        return False
    return _similar_ratio(a, b, cap) >= threshold


# ---------------------------------------------------------------- 读状态文件
# 契约模板里未填的占位。区分「空模板」和「宿主已填但正文里恰好出现『待填』二字」：
# 后者是真实契约，绝不能被自动锚定覆盖（2026-11-28 复审实测踩到：宿主写了
# 「待填写完成标准」当备注，整份契约就被自动锚定顶掉，真任务丢失）。
_PLACEHOLDER_RE = re.compile(
    r"（待宿主填入[^）]*）|\(待宿主填入[^)]*\)|（待填）|\(待填\)|（待填写[^）]*）|（待填写）", re.I)
_TEMPLATE_NOISE_RE = re.compile(r"^[\s#>\-\*·•\d\.、]+$")  # 纯标题/项目符号/编号行
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")              # markdown 标题行
_QUOTE_RE = re.compile(r"^\s{0,3}>")                        # 引用块行（模板里的说明文字）
_GOAL_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*目标")     # "## 目标（用户原话…）"
# 「目标」段剔除占位符后实质内容少于这么多字，才算契约没被填过。
# 2026-11-28 五轮复审改成 0（严格大于才算填过）：实测官方空模板与 state_cli 空模板在剥掉
# 「（待宿主填入…）」后残留都是 0 字，而宿主实打实写的「整理图纸」只有 4 字——阈值取 6
# 会把宿主真实的短契约判成空模板，进而被自动锚定顶掉（实测 D 组：宿主契约还在=False）。
# 宁可让非常短的宿主契约也算数（它确实表达了意图），也不要覆盖宿主的手写内容。
_EMPTY_CONTRACT_MIN_CHARS = 1

# 自动锚定的契约长度上限（字符）。契约是**每轮都要重发的 system 前缀**，没有上限时
# 用户随手粘一段 12800 字日志就会被固化成契约、此后每轮都多喂约 8.5K token（2026-11-28
# 三轮复审实测）。本机 prefill 只有 38–88 tok/s，这相当于每轮白烧 2–4 分钟，
# 正是用户抱怨的"几分钟不出字"的放大器。超出就截断并明确标注。
_MAX_CONTRACT_CHARS = 4000
# 进度段是每轮重发的**易变段**，本机 prefill 仅 38–88 tok/s，长一点就是每轮白烧。
# 九轮复审实测：40 步 × evidence 400 字 = 5398 字 ≈ 1799 token/轮，宿主用 CLI 写、
# 或别的工具直接改 progress.json，都能绕开写入侧限制——所以渲染侧（load_state）
# 必须自己封顶，这里是最后一道闸。
_MAX_PROGRESS_CHARS = 1200

# 「逐字保留」不能靠 _norm 把整段压成一行：用户的任务常是分条编号的（1. … 2. …），
# 压平后结构全丢，模型反而更容易漏步骤。只做行尾清理 + 压缩连续空行。
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _tidy_text(text: str) -> str:
    """保留换行与分段，只清行尾空白、压缩连续空行。用于契约写入。"""
    t = "\n".join(ln.rstrip() for ln in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    return _MULTI_BLANK_RE.sub("\n\n", t).strip()


def _substantive_lines(text: str) -> list:
    """取出一段文字里真正的正文行：剔除空行、标题、引用块（模板说明）、纯结构行。"""
    out = []
    for ln in (text or "").splitlines():
        if _TEMPLATE_NOISE_RE.match(ln):
            continue
        if _HEADING_RE.match(ln):   # 标题是模板骨架，不是宿主填的内容
            continue
        if _QUOTE_RE.match(ln):     # "> 本文件由宿主写…" 这类说明同样是骨架
            continue
        core = re.sub(r"^[\s\-\*·•\d\.、]+", "", ln).strip()
        if core:
            out.append(core)
    return out


def _demote_headings(text: str) -> str:
    """把用户原文里的 markdown 标题降级成普通文字，防止写进契约后把自己截断。

    2026-11-28 三轮复审实测的严重缺陷：用户任务原文常以「## 背景」「### 需求」开头
    （贴日志/贴需求文档极常见）。这样的文本被原样写进「## 目标」段后，_goal_section()
    读到第一个内嵌标题就认为目标段结束 → 目标段为空 → contract_unfilled() 判 True
    → 每轮都重新锚定，且注入的契约实质内容永远为空。降级成全角「＃」保住文字，
    又不再是标题。
    """
    out = []
    for ln in (text or "").splitlines():
        m = re.match(r"^(\s{0,3})(#{1,6})(\s+)", ln)
        if m:
            ln = m.group(1) + "＃" * len(m.group(2)) + m.group(3) + ln[m.end():]
        out.append(ln)
    return "\n".join(out)


def _goal_section(contract: str):
    """取出「## 目标」段的正文（到下一个同级标题为止）；没有这一节返回 None。"""
    lines = (contract or "").splitlines()
    start = None
    for i, ln in enumerate(lines):
        if _GOAL_HEADING_RE.match(ln):
            start = i + 1
            break
    if start is None:
        return None
    body = []
    for ln in lines[start:]:
        if _HEADING_RE.match(ln):
            break
        body.append(ln)
    return "\n".join(body)


def contract_unfilled(contract: str) -> bool:
    """判断 CONTRACT.md 是否仍是「从未被填写的空模板」。

    只看「## 目标」这一节：它是整份契约的实质，也是唯一必须由宿主填的东西。
    模板里的「## 硬约束」等项目符号是**预置样板**（- 任务未完成前不得自行宣布完成…），
    它们本来就非空，若拿整份文档的字数当判据，空模板会被误判成「已填写」，自动锚定
    永远不触发（2026-11-28 复审实测踩到）。同理标题行要整行剔除，不能「去掉 # 号再算」。

    宿主只要在目标段写了任何一句真实内容（>= _EMPTY_CONTRACT_MIN_CHARS 字），
    自动锚定就永久让位，不再覆盖。
    """
    if not contract:
        return True
    goal = _goal_section(contract)
    if goal is None:
        # 没有「目标」节的自由格式契约：退回整份文档的实质内容判据
        body = _substantive_lines(_PLACEHOLDER_RE.sub("", contract))
        return len(_norm("".join(body))) < _EMPTY_CONTRACT_MIN_CHARS
    body = _substantive_lines(_PLACEHOLDER_RE.sub("", goal))
    return len(_norm("".join(body))) < _EMPTY_CONTRACT_MIN_CHARS


_TASK_SWITCH_SIM = 0.35     # 最新发言与现有契约目标的相似度低于此值，才算「换任务」
_TASK_SWITCH_VOTES = 2      # 连续几轮都像新任务才真的切换（一轮误判不能丢契约）
_TASK_SWITCH_MAX_MSGS = 6   # 只在新会话开头（消息条数少）才允许投票，长对话里粘贴不算
_RETRY_DEDUP_SEC = 90       # 同一 user 原文在这个秒数内再次出现，才判为客户端重试
# _anchor_contract 写进契约的两种标题都含这个串（新建模板 / 追加目标段），
# 用来区分「守夜人锚的」和「宿主手写的」，meta 丢失/损坏时靠它恢复身份。
_AUTO_CONTRACT_MARK = "守夜人自动锚定"


def _meta_path(p: Path) -> Path:
    return p / "_meta.json"


def _read_meta(p: Path) -> dict:
    """读 _meta.json（记录契约是谁锚的、锚的什么、换任务投票数）。

    没有这个文件的两种可能必须区分（八轮复审实测的严重坑）：
      - 契约是宿主用 state_cli apply 手写的 → 换任务逻辑一律不介入（尊重宿主）；
      - **文件被写坏**（手改、断电半截、编码错）→ 若也当成"宿主手写"，换任务检测
        会永久瘫痪，用户只看到"它又开始记着上一个任务了"，且日志一个字都不说。
    判据是 CONTRACT.md 里有没有守夜人的自动锚定痕迹，有这个痕迹就说明原本是自动的，
    meta 坏了要按损坏处理（当作自动契约、投票清零重来），而不是静默放弃。
    """
    try:
        raw = _read(_meta_path(p))
    except Exception:
        raw = ""
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        # 文件存在但解析失败：往下走"损坏"分支
        try:
            contract = _read(p / "CONTRACT.md")
        except Exception:
            contract = ""
        if _AUTO_CONTRACT_MARK in contract:
            return {"auto": True, "recovered": True}
        return {}
    # 文件不存在：仍要看一眼契约是不是自动锚定的（meta 被误删的情况同样常见）
    try:
        contract = _read(p / "CONTRACT.md")
    except Exception:
        contract = ""
    if _AUTO_CONTRACT_MARK in contract:
        return {"auto": True, "recovered": True}
    return {}


def _write_meta(p: Path, data: dict) -> bool:
    """写 _meta.json。返回是否真的写成功——换任务分支要靠它决定回滚（八轮复审 E 组）。"""
    try:
        _write_atomic(_meta_path(p), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return True
    except Exception:
        return False


def _unique_archive_path(adir: Path, prefix: str) -> Path:
    """归档文件名精确到秒会互相覆盖——同一秒内连切两次任务，前一份归档直接消失。

    八轮复审实测：A→B→C 连续切换只留下 1 份 CONTRACT 归档，B 的契约永久丢失。
    归档是「误判也能人工捞回」的唯一保险，丢了就等于没有。用 -2/-3 后缀避让。
    """
    stem = "%s-%s" % (prefix, time.strftime("%Y%m%d-%H%M%S"))
    cand = adir / (stem + ".md")
    n = 2
    while cand.exists():
        cand = adir / ("%s-%d.md" % (stem, n))
        n += 1
    return cand


_MAX_ARCHIVES = 40    # 归档总量上限：一次换任务留 2 份（契约+摘要），够留最近 20 次切换


def _prune_archives(adir: Path) -> None:
    """归档目录封顶，否则长期使用会涨成垃圾场。

    八轮复审实测：切换 N 次任务就留 N 份归档，用户一天里反复换任务几百次，
    目录里几千个文件，人工根本捞不动——归档的意义就没了。
    按**修改时间**保留最近 _MAX_ARCHIVES 份，只动 archive/，不碰 CONTRACT.md。

    不能用文件名排序（十一轮复审实测）：文件名形态是 `CONTRACT-20261128-153012.md`、
    `PROGRESS-…`、`SUMMARY-…`，前缀字母序 CONTRACT < PROGRESS < SUMMARY，与时间无关。
    按名字裁会把所有 CONTRACT（唯一定位"当时任务是什么"的文件）先删光，剩下成堆
    PROGRESS/SUMMARY——档案就不成套了，归档的全部意义（误判后能捞回原任务）也没了。
    """
    try:
        if not adir.is_dir():
            return
        files = [p for p in adir.glob("*.md") if p.is_file()]
        if len(files) <= _MAX_ARCHIVES:
            return

        def _mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except Exception:
                return 0.0

        def _group(p: Path) -> str:
            # CONTRACT-20261128-153012.md / CONTRACT-20261128-153012-2.md → 同一组
            stem = p.stem
            parts = stem.split("-", 1)
            tail = parts[1] if len(parts) > 1 else stem
            toks = tail.split("-")
            return "-".join(toks[:2]) if len(toks) >= 2 else tail

        groups = {}
        for f in files:
            groups.setdefault(_group(f), []).append(f)
        # 组按「组内最新 mtime」从新到旧，整组保留，绝不把同一次换任务的三件拆开
        ordered = sorted(groups.values(),
                         key=lambda g: max(_mtime(p) for p in g), reverse=True)
        kept = 0
        for g in ordered:
            if kept + len(g) > _MAX_ARCHIVES and kept > 0:
                for f in g:
                    try:
                        f.unlink()
                    except Exception:
                        pass
            else:
                kept += len(g)
    except Exception:
        pass


def _archive_contract(p: Path) -> None:
    """换任务时把旧契约存一份到 _STATE/archive/，误判也能人工捞回来。"""
    try:
        src = p / "CONTRACT.md"
        old = _read(src)
        if not old.strip():
            return
        adir = p / "archive"
        adir.mkdir(parents=True, exist_ok=True)
        _write_atomic(_unique_archive_path(adir, "CONTRACT"), old + "\n")
        _prune_archives(adir)
    except Exception:
        pass


def _archive_summary(p: Path) -> None:
    """换任务时把旧摘要/钉住段也归档。

    否则旧任务的钉住约束会一直挂在摘要段里每轮重发，新任务被旧约束压制
    （2026-11-28 七轮复审实测：切到任务B后注入里仍是「- [你] 会话A的任务…」）。
    """
    try:
        src = p / "summary.md"
        old = _read(src)
        if not old.strip() or "尚无已做记录" in old:
            return
        adir = p / "archive"
        adir.mkdir(parents=True, exist_ok=True)
        _write_atomic(_unique_archive_path(adir, "SUMMARY"), old + "\n")
        _prune_archives(adir)
    except Exception:
        pass


def _archive_progress(p: Path) -> None:
    """换任务时归档并重置旧进度。

    八轮复审实测：换任务只归档契约和摘要，progress.json 原样留着，注入里仍然是
    「当前阶段：整理图纸（旧任务阶段） / - [✓] 按零件号分组」——新任务的每一轮都被
    旧任务的进度台阶拖着，模型最容易在这里"接着上一个任务往下做"。
    只在进度确实是旧任务内容时重置，空进度不必留档。
    """
    try:
        src = p / "progress.json"
        old = _read(src)
        if not old.strip():
            return
        data = json.loads(old)
        if not isinstance(data, dict):
            return
        steps = data.get("steps") or []
        stage = str(data.get("stage") or "")
        if not steps and stage in ("", "尚未开始"):
            return          # 本来就是空进度，不值得留档
        adir = p / "archive"
        adir.mkdir(parents=True, exist_ok=True)
        _write_atomic(_unique_archive_path(adir, "PROGRESS"), old + "\n")
        _prune_archives(adir)
        _write_atomic(src, json.dumps({"stage": "尚未开始", "steps": []}, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass


def _anchor_contract(old: str, task: str) -> str:
    """把自动锚定的任务写进契约，**保留宿主已经写好的其它小节**。

    2026-11-28 六轮复审实测的严重缺陷（数据丢失）：宿主只填了「## 硬约束」
    （"绝对不能修改 D 盘的原始图纸，只能读取"）而没填「## 目标」时，旧实现直接整份
    重写成新模板，宿主手写的硬约束被一次性冲掉——而且宿主完全无从察觉。
    正确做法是只替换「## 目标」这一节，其余原文一字不动；契约里根本没有目标节时，
    把目标段**追加**到原文后面，而不是替换整份文档。
    """
    body = _demote_headings(task)
    if not (old or "").strip():
        return ("# 任务契约（只读·守夜人自动锚定）\n\n"
                "## 目标（用户原话，保留分段）\n\n" + body + "\n\n"
                "## 完成标准\n\n（宿主后续可补充；守夜人自动锚定，模型只读）\n")
    goal = _goal_section(old)
    if goal is None:
        # 自由格式契约（没有目标节）：保留原文，目标段追加在末尾
        return (old.rstrip() + "\n\n## 目标（用户原话，保留分段·守夜人自动锚定）\n\n"
                + body + "\n")
    # 有目标节：只替换该节正文，前后小节原样保留
    lines = old.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if _GOAL_HEADING_RE.match(ln):
            start = i
            break
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if _HEADING_RE.match(lines[j]):
            end = j
            break
    head = "\n".join(lines[:start + 1])
    # 在目标标题上留一个「守夜人自动锚定」标记：_read_meta 靠它区分
    # 「守夜人锚的契约」和「宿主手写的契约」。没有标记的话，_meta.json 一旦丢失/损坏，
    # 这份自动契约就会被当成宿主手写，换任务检测永久失效（八轮复审实测）。
    # 重复锚定不能把标记叠加成两层，先剥掉旧的再加。
    for _suf in ("（守夜人自动锚定）", "·守夜人自动锚定"):
        head = head.replace(_suf, "")
    head = head + "·" + _AUTO_CONTRACT_MARK
    tail = "\n".join(lines[end:])
    out = head + "\n\n" + body + "\n"
    if tail.strip():
        out += "\n" + tail.strip() + "\n"
    return out


def load_state(state_dir) -> dict:
    """返回 {contract, progress, summary, raw_progress}；任何字段缺失都给空串。"""
    p = _state_dir(state_dir)
    if p is None:
        return {"contract": "", "progress": "", "summary": "", "raw_progress": {}}
    contract = _read(p / "CONTRACT.md")
    summary = _read(p / "summary.md")
    progress_raw = {}
    try:
        # 走 _read 而不是直接 read_text：和 CONTRACT/summary 一样会撞 Windows
        # 共享冲突（os.replace 顶替瞬间），一次瞬时冲突就丢掉整份进度。
        raw_pj = _read(p / "progress.json")
        progress_raw = json.loads(raw_pj) if raw_pj else {}
        if not isinstance(progress_raw, dict):
            progress_raw = {}
    except Exception:
        progress_raw = {}
    # 模板还没被填写时，整份状态视为未激活：否则普通闲聊会被注入一段
    # "目标（待宿主填入…）"的垃圾前缀。注意判据是「实质内容为空」而不是「含『待填』二字」，
    # 否则宿主正式契约里写一句"待填完成标准"就会被误判成空模板而整体不注入。
    if contract_unfilled(contract):
        return {"contract": "", "progress": "", "summary": "", "raw_progress": {}}
    if "尚无已做记录" in summary:
        summary = ""
    # 把 progress.json 渲染成紧凑可读文本（比塞原始 JSON 更省 token、更好读）
    lines = []
    for s in (progress_raw.get("steps") or []):
        if not isinstance(s, dict):
            continue
        title = str(s.get("title") or s.get("id") or "")
        if "待宿主" in title or "待填" in title:  # 跳过未填的占位步骤
            continue
        mark = {"done": "✓", "current": "▶", "pending": "·"}.get(str(s.get("status")), "?")
        ev = str(s.get("evidence") or "").strip()
        lines.append("- [%s] %s%s" % (mark, title, (" — " + ev) if ev else ""))
    stage = str(progress_raw.get("stage") or "")
    if stage and stage != "尚未开始":
        lines.insert(0, "当前阶段：" + stage)
    # 渲染侧封顶：这个字符串每轮都作为易变段重发。按行累加，超限就截断并注明
    # 还有多少步没显示（宿主用 CLI / 手工 / 别的工具写进来的都逃不过这一关）。
    text = ""
    dropped = 0
    for i, ln in enumerate(lines):
        cand = (text + "\n" + ln) if text else ln
        if len(cand) > _MAX_PROGRESS_CHARS:
            dropped = len(lines) - i
            break
        text = cand
    if dropped > 0:
        text += "\n…（另有 %d 步未显示，完整进度见 progress.json）" % dropped
    return {
        "contract": contract,
        "progress": text,
        "summary": summary,
        "raw_progress": progress_raw,
    }


# 注入各段之间的内部分隔符。用 \x00 而不是 "\n\n"：契约正文本身就可能含空行
# （用户任务是分条编号的，见 _tidy_text），按 "\n\n" 切块会把契约拆成几片；
# 若某片恰好以「【进度状态·只读】」开头（用户贴日志时完全可能），整段契约会被
# 误判成易变段挪到尾部——既不钉头部吃缓存，压缩时还可能被删（2026-11-28 三轮复审）。
# \x00 是正文里不可能出现的字符，切分绝对可靠；下发前会换成普通空行。
_PART_SEP = "\n\x00\n"


def _is_injected(text: str) -> bool:
    """这条消息是不是守夜人自己注入的（契约/硬中断/进度/摘要前缀）。

    必须按**前缀**判定，不能用「正文里含有标记字样」——用户完全可能粘贴一段含
    「【进度状态·只读】」的日志（第四轮通读实测：这样的真实任务会被当成注入跳过，
    契约永远锚不上）。_drop_marked 用同一判据，两处必须一致。
    """
    t = (text or "").lstrip()
    return (t.startswith(STATE_MARK) or t.startswith(LOOP_MARK)
            or t.startswith(PROGRESS_MARK) or t.startswith(SUMMARY_MARK))


_MAX_PREFIX_CHARS = 6000


def format_prefix(state: dict, c: dict, loop_hit=None) -> str:
    parts = []
    # 循环硬中断必须排在最前面：模型最先看到「停，别复读」，再看契约。
    if loop_hit:
        lb = c.get("loop_break", {}) or {}
        warn = (LOOP_MARK + " 检测到你最近两轮输出几乎完全相同，这是无效复读，立即停止。\n"
                "现在只做一件事：把当前能交付的结果直接写出来（哪怕是部分），"
                "并说明卡在哪；不要复述，不要再次输出相同内容。")
        if lb.get("reinject_contract", False) and state.get("contract"):
            warn += "\n（下面是被重灌的原始任务契约，务必逐条对照）"
        parts.append(warn)
    if c.get("inject_contract", True) and state.get("contract"):
        parts.append(STATE_MARK + "\n" + state["contract"])
    if c.get("inject_progress", True) and state.get("progress"):
        parts.append(PROGRESS_MARK + "\n" + state["progress"])
    if c.get("inject_summary", True) and state.get("summary"):
        parts.append(SUMMARY_MARK + "\n" + state["summary"])
    if not parts:
        return ""
    # 末尾这句固定说明必须**单独成块**：原先用 `_PART_SEP.join(parts) + "\n\n" + 固定句`
    # 直接拼在最后一个块里，而最后一块常是易变段（summary），固定句就跟着 summary 进了
    # 易变段——有没有摘要会改变 stable 的内容，前缀缓存每轮作废（2026-11-28 六轮复审实测）。
    parts.append("每轮都要对照上面的契约推进；本前缀由宿主注入，只读，不会被上下文压缩删除。")
    # 总体积闸（2026-11-28 十一轮复审）：各段分别有上限，合计却没有——实测契约 3519 +
    # 进度 1172 + 摘要 2024 = 6803 字，而这段前缀**每轮都重发**，本机 prefill 只有
    # 38~88 tok/s，等于每轮固定烧掉 1~3 分钟，正是用户抱怨"问一句话几分钟不出字"的一部分。
    # 超限时从**尾部**（摘要→进度）往前砍：契约是模型保住任务的根，砍它代价最大；摘要里
    # 的「钉住约束」另有一段保留逻辑，砍到这里必须留完整行而不是半个字。
    total = sum(len(p) for p in parts)
    if total > _MAX_PREFIX_CHARS:
        budget = _MAX_PREFIX_CHARS
        kept = []
        # 从前往后按优先级吃预算（硬中断 > 契约 > 进度 > 摘要 > 固定说明）
        for i, p in enumerate(parts):
            if budget <= 0:
                break
            if len(p) <= budget:
                kept.append(p)
                budget -= len(p)
            else:
                # 截断也只截到行边界，避免把一句话切成两半让模型读错
                cut = p[:budget]
                nl = cut.rfind("\n")
                if nl > 200:
                    cut = cut[:nl]
                kept.append(cut + "\n…（注入前缀超出体积上限，此处截断）")
                budget = 0
        # 固定说明永远保留在最后（它只有一句，几十字）
        if kept and kept[-1] is not parts[-1]:
            kept.append(parts[-1])
        parts = kept
    return _PART_SEP.join(parts)


# ---------------------------------------------------------------- 注入 / 硬中断
def _drop_marked(msgs: list) -> None:
    """移除旧的注入前缀 / 硬中断 / 易变状态消息（幂等：只保留最新一份）。

    P6：易变状态段挪位后用 user 角色注入，也要在这里识别并删除，否则每轮叠加。

    判定必须**按前缀**而不是「正文里含有标记字样」（2026-11-28 三轮复审实测的严重缺陷）：
    用户完全可能原样问「为什么【进度状态·只读】这段会进到我的对话里」，用 `in` 判定
    会把用户的真实提问整条删掉——用户看到的就是自己刚问的话凭空消失。
    宿主注入的消息一定以标记**开头**，据此区分。
    """
    keep = []
    for m in msgs:
        if not isinstance(m, dict):  # 非 dict 消息原样保留，不参与注入判定（十六轮复审）
            keep.append(m)
            continue
        txt = _content(m).lstrip()
        if m.get("role") == "system" and (txt.startswith(STATE_MARK) or txt.startswith(LOOP_MARK)):
            continue
        if txt.startswith(PROGRESS_MARK) or txt.startswith(SUMMARY_MARK):
            continue
        keep.append(m)
    msgs[:] = keep

def _insert_front(msgs: list, text: str) -> None:
    text = text.strip()
    if not text:
        return
    # 末尾是 assistant 时插 system 更安全（追加 user 会让 llama.cpp 400）
    msgs.insert(0, {"role": "system", "content": text})


def _split_stable_volatile(text: str) -> tuple[str, str]:
    """把注入前缀拆成「稳定契约」与「每轮变的状态」两段。

    P6（2026-11-27）：CONTRACT.md 少变，留头部（位置 0）吃满前缀缓存；
    progress/summary/loop-break 每轮改写，若也钉在位置 0，整条前缀每轮作废，
    llama.cpp 缓存复用率暴跌。把易变段挪到末尾 user 之前，头部就稳定了。
    按标记切：LOOP_MARK 与 STATE_MARK 归稳定段；PROGRESS_MARK、SUMMARY_MARK 归易变段。

    分隔符必须是 _PART_SEP（\\x00）而不是 "\\n\\n"：契约正文可能自带空行，按空行切
    会把契约撕成几片，误判易变段（2026-11-28 三轮复审实测）。
    """
    blocks = [p.strip() for p in text.split(_PART_SEP) if p.strip()]
    stable, volatile = [], []
    for p in blocks:
        if p.startswith(PROGRESS_MARK) or p.startswith(SUMMARY_MARK):
            volatile.append(p)
        else:
            stable.append(p)
    return "\n\n".join(stable), "\n\n".join(volatile)


def inject_state(msgs: list, state: dict, c: dict, loop_hit=None) -> bool:
    prefix = format_prefix(state, c, loop_hit=loop_hit)
    if not prefix:
        return False
    _drop_marked(msgs)
    if c.get("split_head_state", True):
        stable, volatile = _split_stable_volatile(prefix)
        if stable:
            _insert_front(msgs, stable)
        if volatile:
            # 插到最后一条 user 之前；找不到 user 则退回最前面（保证不丢）。
            # 用 user 角色而非 system：Qwen/Gemma 模板只认第 0 条 system，
            # 中间插 system 会 500（会被引擎层 sys-merge 合并回头部，挪位就白做了）。
            # user 角色既避开了 system 合并，又落在尾部保留区（keep_recent 之后），
            # 不进块链折叠区 ⇒ 每轮改写易变段也不影响块链稳定。
            pos = len(msgs)
            for idx in range(len(msgs) - 1, -1, -1):
                if isinstance(msgs[idx], dict) and msgs[idx].get("role") == "user":
                    pos = idx
                    break
            msgs.insert(pos, {"role": "user", "content": volatile})
    else:
        _insert_front(msgs, prefix.replace(_PART_SEP, "\n\n"))
    return True


def detect_loop(msgs: list, c: dict) -> tuple | None:
    lb = c.get("loop_break", {}) or {}
    if not lb.get("enabled", True):
        return None
    texts = _assistant_texts(msgs, _as_int(lb.get("min_chars"), 80))
    if len(texts) < 2:
        return None
    # adjacent=True：只比最近两条助手输出（最保守，误报最低）。
    # adjacent=False：额外拿「倒数第三条」跟最近一条比，能抓到「A B A」式交替复读。
    # 2026-11-28 五轮复审实测：原写法 `n = max(2, int(lb.get("adjacent", True) and 2 or 2))`
    # 两种取值恒等于 2，这个配置项从来没生效过（死配置）。
    pairs = [(texts[-2], texts[-1])]
    if not lb.get("adjacent", True) and len(texts) >= 3:
        pairs.append((texts[-3], texts[-1]))
    for a, b in pairs:
        if _similar(a, b, _as_float(lb.get("similarity"), 0.85)):
            # 日志要打真实相似度：_similar 只返回 bool，round(True,3) 恒为 1，
            # 排查时看不出「刚过线」还是「完全一样」（2026-11-28 六轮复审实测）。
            return ("adjacent-text", round(_similar_ratio(a, b), 3))
    return None


def loop_break(msgs: list, c: dict, log=None):
    """只检测相邻复读并返回命中信息；不在这里注入（由 format_prefix 统一拼装，
    避免与 inject_state 的 _drop_marked 相互覆盖）。"""
    log = log or (lambda _m: None)
    hit = detect_loop(msgs, c)
    if hit:
        log("外置状态：循环硬中断 kind=%s sim=%s，本轮将重灌契约" % (hit[0], hit[1]))
    return hit


# ---------------------------------------------------------------- 原文留档
def record_turn(state_dir, body: dict) -> bool:
    """把本轮最新 user 原文写到 _STATE/log/turn-*.md（可搜索、可回溯重写 summary）。

    保留最近 `_MAX_TURN_LOGS` 份：这是每请求一个文件、永不覆盖的设计，长期运行会无限
    膨胀（2026-11-28 三轮复审实测：strata 侧已 229 个文件、llama 61 个，此前没有任何清理）。
    裁剪只按文件名排序删最旧的，不影响当前正在写的这一份。
    """
    global _TURN_FILE_SEQ
    p = _state_dir(state_dir)
    if p is None:
        return False
    with _STATE_LOCK:
        _cleanup_stale_tmp(p)
    try:
        msgs = body.get("messages") or []
        text = ""
        for m in reversed(msgs):
            if not isinstance(m, dict):  # 十六轮复审：畸形元素跳过
                continue
            if m.get("role") == "user":
                text = _content(m)
                break
        if not text:
            return False
        if len(text) > _MAX_TURN_LOG_CHARS:
            text = text[:_MAX_TURN_LOG_CHARS] + "\n…（超长，已截断；原文见会话历史）"
        # 落盘前脱敏：留档是明文永久文件，不该把用户粘进来的 key/口令原样摊在磁盘上。
        # 用 saved 做去重比对（旧留档里存的也是脱敏后的文本），否则带凭据的重试永远
        # 判不出是重复。
        saved = _redact_secrets(text)
        log_dir = p / "log"
        with _STATE_LOCK:  # 与 _prune_turn_logs 同一把锁：并发写/删同一目录
            log_dir.mkdir(parents=True, exist_ok=True)
            _cleanup_stale_tmp(log_dir)  # log/ 里同样会有 .tmp-* 残骸
            # 客户端超时重试会把同一条 user 原文连着发几遍（2026-11-28 六轮复审实测：
            # 重试 3 次就写 3 份重复留档），重复份会挤掉真正的历史。
            # 但去重不能只看文本：用户隔一轮又说同一句话（"继续"、重新粘贴同一段）
            # 是合法重复（2026-11-28 七轮复审实测：1→1，应为 1→2）。
            # 判据用「本轮 user 消息条数」：客户端重试重发的是同一个请求体，条数不变；
            # 而合法重复必然是在多轮之后，条数一定变多。时间窗只作为附加约束。
            n_users = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user")
            try:
                now = time.time()
                for old in sorted(log_dir.glob("turn-*.md"), reverse=True)[:8]:
                    head = _read(old).split("\n", 1)[0]
                    try:
                        stamp = old.stem.split("-", 1)[1]           # 20261128-153012-123456
                        ts = time.mktime(time.strptime(stamp[:15], "%Y%m%d-%H%M%S"))
                    except Exception:
                        ts = 0.0
                    if now - ts > _RETRY_DEDUP_SEC:
                        break  # 已按新→旧排序，更老的不用再看
                    prev_users = None
                    mm = re.search(r"users=(\d+)", head)
                    if mm:
                        prev_users = int(mm.group(1))
                    if _read(old).split("\n", 1)[-1].strip() != saved.strip():
                        continue
                    # 条数没变 ⇒ 同一个请求体重发 ⇒ 是重试，跳过
                    # 条数变多 ⇒ 用户在多轮之后又说了同样的话 ⇒ 必须记
                    if prev_users is None or n_users <= prev_users:
                        return True
            except Exception:
                pass
            # 后缀必须用进程内单调计数：Windows 上 time.time() 按 ~15.6ms tick 跳，
            # 用 int(time()*1e6)%1e6 做后缀时同一 tick 内连写两条会同名，os.replace
            # 把前一条静默覆盖（2026-11-30 实测 6 条只留 4 条）。
            # 保留 "turn-YYYYmmdd-HHMMSS-" 前缀，去重逻辑 L980 靠 stamp[:15] 解析时间戳。
            _TURN_FILE_SEQ += 1
            fn = None
            for _ in range(1000000):
                cand = "turn-%s-%06d.md" % (
                    time.strftime("%Y%m%d-%H%M%S"), _TURN_FILE_SEQ % 1000000)
                if not (log_dir / cand).exists():
                    fn = cand
                    break
                _TURN_FILE_SEQ += 1
            if fn is None:  # 极端兜底：同秒写满 100 万份，用 pid 区分
                fn = "turn-%s-%06d.md" % (
                    time.strftime("%Y%m%d-%H%M%S"), os.getpid() % 1000000)
            # 走原子写：留档虽不参与注入，但被并发读到半截会让「回溯原文」拿到坏数据。
            _write_atomic(log_dir / fn,
                          "<!-- %s | users=%d -->\n%s\n" % (
                              time.strftime("%Y-%m-%d %H:%M:%S"), n_users, saved))
            _prune_turn_logs(log_dir)
        return True
    except Exception:
        return False


def _prune_turn_logs(log_dir: Path) -> None:
    """只保留最近 _MAX_TURN_LOGS 份 turn 原文。任何异常都吞掉——清理不能影响主流程。"""
    try:
        files = sorted(log_dir.glob("turn-*.md"))
        extra = len(files) - _MAX_TURN_LOGS
        if extra <= 0:
            return
        for f in files[:extra]:
            try:
                f.unlink()
            except Exception:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------- 自动维护（2026-11-28）
# 纯规则，零模型调用：绝不采用"守夜人再调模型做智能摘要"——那正是 2026-11-28 上午
# 900s 超时的元凶（摘要自调长文 prefill + 主请求二次 prefill + 双模型抢卡）。
_PROBE_HINTS = (
    "只回复", "只回答", "请只", "仅回复", "仅回答", "只说",
    "reply with exactly", "reply exactly", "respond with exactly",
    "ok两个字", "ok 两个字", "longctx_ok", "<acp ", "probe",
)
_SHORT_CHITCHAT = {"你好", "hi", "hello", "ok", "好的", "测试", "test", "收到", "谢谢", "在吗"}
# 关键词护栏只对短文本生效：探针天生是短指令，长文本里出现 "probe"/"测试" 是正常任务用词。
# （2026-11-28 三轮复审实测：「帮我用 probe 的方式测一下 18080 接口」曾被判探针而不锚定。）
_PROBE_HINT_MAX_CHARS = 40


_ACP_RE = re.compile(r"<acp\b[^>]*>.*?</acp\s*>|</?acp\b[^>]*>", re.I | re.S)

# 滚动摘要的已知残余问题（2026-11-28 第四轮）：摘要只留「最近 N 条」，用户前几轮说过的
# 关键约束（"不要动 D 盘"、"必须保留原分段"、"别改权项"）会随窗口滑走，之后模型就开始
# 违反它——这就是"模型忘任务"的最后一块。修法：把带指令词的 user 原文**钉住**，
# 单独一段永不滚动，与滚动段并存。纯规则，零模型调用。
_PIN_HINTS = (
    "必须", "不要", "不能", "禁止", "不得", "一定要", "务必", "记住", "注意",
    "只能", "只准", "别再", "不许", "保留原", "不能改", "不准",
    "must", "never", "must not", "do not", "don't", "always", "required",
)
# 硬指令词：句子本身就是命令（"不要动 D 盘"）。与"注意/记住"这类软提示分开，
# 因为软提示词经常出现在**询问句**里（"注意一下这个时间戳是不是 2026 年的"），
# 那不是约束，钉住只会污染摘要段（2026-11-28 五轮复审实测 E 组）。
_STRONG_PIN_HINTS = (
    "必须", "不要", "不能", "禁止", "不得", "一定要", "只能", "只准",
    "不许", "不准", "保留原", "不能改", "别再", "务必",
    "must", "never", "must not", "do not", "don't", "required",
)
# 疑问句特征：带这些又缺硬指令词的，是提问而不是约束。
_QUESTION_HINTS = (
    "是不是", "是否", "有没有", "能不能", "可不可以", "什么", "怎么", "为什么",
    "哪一个", "哪些", "多少", "吗？", "吗?", "？", "?",
)
# 钉住条目上限：约束要少而硬。太多会把摘要段撑成第二个契约，反而稀释注意力。
_MAX_PINNED_ITEMS = 8
_MAX_PINNED_CHARS = 400          # 钉住段的字符封顶（每轮重发，必须便宜）
_PINNED_HEADING = "## 钉住的约束（不滚动）"
_RECENT_HEADING = "## 最近对话（滚动）"


def _strip_meta(text: str) -> str:
    """剥离 ACP 消息元数据标签（如 <acp ...>m00005</acp>）。

    元数据 + 真实任务同条时不应把整条判为探针、也不应把 <acp> 写进契约/摘要。
    """
    return _ACP_RE.sub("", text or "").strip()


def _low_entropy(text: str) -> bool:
    """内容几乎没有信息量：单个字符反复重复（"xxxx…"、"—"*200）、或去重后字符极少。

    复审实测：'   ' + 'x'*40 这种填充串会被判成够长的真实任务锚进契约，把用户的
    真任务顶掉。这不是探针关键词能覆盖的，只能看信息量。
    """
    t = re.sub(r"\s+", "", text or "")
    if len(t) < 8:
        return False
    uniq = set(t)
    if len(uniq) <= 3:
        return True
    # 最高频字符占比 > 0.6 也算填充（正常中文/英文句子不会这样）
    top = max(t.count(ch) for ch in uniq)
    return top / len(t) > 0.6


def _probe_like(text: str) -> bool:
    """识别测试探针/寒暄，防止短指令被误写进契约污染后续所有对话。

    先剥离 ACP 元数据再判断——元数据 + 够长的真实任务同条时不算探针；
    但"元数据 + 极短碎片"（如 <acp…>m00005</acp>说hi）整体算探针。

    关键词只在**短文本**里生效（2026-11-28 三轮复审实测的误杀）：探针天生是短指令
    （"只回复 OK"），而真实任务里出现 "probe"/"测试" 完全正常，例如
    「帮我用 probe 的方式测一下 18080 的健康检查接口」。原来对全文无脑做 `in` 匹配，
    这类真实任务会被判探针、契约永远锚不上。
    """
    had_meta = bool(_ACP_RE.search(text or ""))
    t = _strip_meta(text).lower()
    if not t:
        return True
    if had_meta and len(t) <= 8:  # 元数据碎片，非真实任务
        return True
    if len(t) <= _PROBE_HINT_MAX_CHARS and any(h in t for h in _PROBE_HINTS):
        return True
    if len(t) <= 8 and t in _SHORT_CHITCHAT:
        return True
    if _low_entropy(t):  # 纯填充串（xxx…、----），信息量为零，不能当任务
        return True
    return False


def _is_pin_candidate(text: str):
    """这条 user 原文是否像「需要长期遵守的约束/指令」。是则返回原文，否则 None。

    只看关键词，不做语义判断（零模型调用的代价）。为了少误伤：
    过长的不钉（多半是整段需求文档，已进契约）、探针不钉（见 _probe_like）。
    """
    t = (text or "").strip()
    if not (8 <= len(t) <= 200):
        return None
    low = t.lower()
    if not any(h in low for h in _PIN_HINTS):
        return None
    # 软提示词（注意/记住）只在陈述句里算约束。像「注意一下这个文件的时间戳是不是
    # 2026 年的」这种提问被钉住后，会永久占着摘要段、每轮重发，反而稀释真约束（E 组实测）。
    if not any(h in low for h in _STRONG_PIN_HINTS) and any(h in low for h in _QUESTION_HINTS):
        return None
    return t


_CONTINUE_WORDS = {
    "继续", "继续吧", "接着", "然后", "然后呢", "下一步", "开始", "开始吧", "来吧", "做吧",
    "好的", "好", "行", "可以", "嗯", "嗯嗯", "是的", "对", "收到", "ok", "okay", "go", "yes",
    "继续做", "接着做", "往下", "往下走", "再来", "继续下一步",
}


def _looks_like_task(text: str) -> bool:
    """这条 user 原文是否「像一个新任务」，用来把补充约束/续写短句挡在换任务判定之外。

    八轮复审实测的误判链：「不要动 D 盘上的任何原始文件」这类补充约束与任务目标相似度天然
    很低，被当成新任务后契约直接归档换掉；「继续」「好的」「嗯，然后呢」同理。
    这里只做零成本的结构判断（长度 + 续写词表 + 疑问收尾），不做语义理解。
    """
    t = _norm(text)
    if not t:
        return False
    core = t.strip("。！？!?.，,、~～ 　")
    if not core:
        return False
    if len(core) <= 12 and core.lower() in _CONTINUE_WORDS:
        return False            # 续写短句：不是新任务
    if _probe_like(t) or _low_entropy(t):
        return False            # 探针 / 填充串
    if len(core) <= 15 and core.endswith(("？", "?")):
        return False            # 短追问（"现在还剩哪几篇？"）：在问现状，不是开新任务
    return len(core) >= 8


def _split_summary_sections(text: str) -> tuple:
    """把 summary.md 拆成 (钉住段的行, 滚动段的行)。老格式（无小节标题）全算滚动段。"""
    pinned, recent = [], []
    mode = "recent"
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith(_PINNED_HEADING):
            mode = "pinned"
            continue
        if s.startswith(_RECENT_HEADING):
            mode = "recent"
            continue
        if not s.startswith("- ["):
            continue
        (pinned if mode == "pinned" else recent).append(s)
    return pinned, recent


def auto_maintain_state(state_dir, payload: dict, c: dict, log=None) -> dict:
    """空模板契约自动锚定 + 滚动原文摘要。返回 {"anchored":bool,"summarized":bool}。

    护栏（load-bearing）：
      - 契约只在 CONTRACT.md 仍是空模板（实质内容为空，见 contract_unfilled）时锚定一次，
        之后绝不覆盖，宿主用 state_cli apply 写的正式契约永远优先；
      - 候选必须是本轮够长（>=auto_contract_min_chars）且不像探针的 user 原文，取最长的一条；
      - 摘要纯字符串截取，绝不调模型；写入文本不含"待填/尚无已做记录"字样，
        否则 load_state() 会把整份状态判为未激活而全部不下发；
      - 全部读写都在 _STATE_LOCK 内 + 原子写，否则并发请求会把文件写坏（实测踩过）。
    """
    log = log or (lambda _m: None)
    out = {"anchored": False, "summarized": False}
    p = _state_dir(state_dir)
    if p is None:
        # 静默死亡是最坏的情况：用户以为自动维护开着，实际一个文件都没写。
        # 目录被删/改名/盘符掉线时必须在日志里说得明白（2026-11-28 六轮复审实测）。
        log("外置状态：state_dir 不存在或不可用，跳过自动维护（%s）" % state_dir)
        return out
    with _STATE_LOCK:
        # 进程被强杀/断电后 _write_atomic 的 .tmp-* 会永久残留；持锁时看到的
        # 临时文件一定不是本进程正在写的（见 _cleanup_stale_tmp 说明）。
        _cleanup_stale_tmp(p)
    msgs = payload.get("messages") or []

    # 1) 契约自动锚定 + 换任务检测
    try:
        with _STATE_LOCK:
            cp = p / "CONTRACT.md"
            contract = _read(cp)
            min_chars = _as_int(c.get("auto_contract_min_chars"), 30)

            # 收集本轮所有「像真实任务」的 user 原文（探针/注入段/太短的一律排除）
            cands = []
            for m in msgs:
                if not isinstance(m, dict):  # 十六轮复审：畸形元素跳过
                    continue
                if m.get("role") != "user":
                    continue
                raw = _content(m)
                # 守夜人自己注入的带 MARK 消息（尤其 user 角色的易变状态段）绝不可以是契约，
                # 否则回传后"滚动摘要"会被当成任务锚定，真实任务反而丢失。
                # 但必须按前缀判定：用户粘贴的日志里出现这些标记字样非常正常（见 _is_injected）。
                if _is_injected(raw):
                    continue
                txt = _tidy_text(_strip_meta(raw))  # 剥离 ACP 元数据；保留分段
                if len(_norm(txt)) >= min_chars and not _probe_like(txt):
                    cands.append(txt)

            def _cap(t):
                if len(t) > _MAX_CONTRACT_CHARS:
                    return t[:_MAX_CONTRACT_CHARS].rstrip() + "\n\n…（首轮任务过长，此处截断；完整原文见 _STATE/log/）"
                return t

            if contract_unfilled(contract):
                if cands:
                    # 取最长的：首个真实任务通常最完整。但必须封顶——契约每轮重发，
                    # 粘贴的长日志被固化成契约会把每轮 prefill 拖垮（见 _MAX_CONTRACT_CHARS）。
                    cands.sort(key=len, reverse=True)
                    task = _tidy_text(_cap(cands[0]))
                    # 先写 _meta.json 再写契约：反过来的话，meta 写失败时契约已变成"已填写"
                    # 却没有 auto 标记，以后换任务永远失效且无从察觉（八轮复审 E 组）。
                    # 这个顺序下 meta 写成功而契约写失败也能自愈——下轮契约仍空，会重新锚定。
                    _write_meta(p, {"auto": True, "task": task[:400], "votes": 0,
                                    "pending": "",
                                    "anchored_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                    # 降级内嵌 markdown 标题：否则「## 背景」开头的任务会把目标段截断成空。
                    # 必须走 _anchor_contract 保留宿主已写的其它小节（硬约束/完成标准），
                    # 否则宿主手写的约束会被整份重写冲掉（2026-11-28 六轮复审实测）。
                    _write_atomic(cp, _anchor_contract(contract, task))
                    out["anchored"] = True
                    log("外置状态：自动锚定契约（%d 字）" % len(task))
                    if not _read_meta(p).get("auto"):
                        # 契约锚上了但 _meta.json 没写进去：以后换任务检测不会介入（会一直
                        # 沿用这份自动契约）。不算致命（宿主可 state_cli apply 覆盖），
                        # 但必须在日志里说清楚，否则用户只会觉得"它又开始记着上一个任务了"。
                        log("外置状态：警告 _meta.json 写入失败，换任务检测将不生效（契约已锚定）")
            else:
                # 契约已填：判断是不是「换任务了」。
                # 场景（2026-11-28 七轮复审实测，设计级缺陷）：同一个模型上先干 A 任务、
                # 再开全新的 B 任务，旧契约永远不覆盖 ⇒ B 的每一轮都被 A 的任务压制，
                # 这正是"模型忘不掉上一个任务"的真因之一。
                # 只在**契约是自动锚的**（有 _meta.json 且 auto=true）且**会话还短**时投票；
                # 宿主手写的契约一律不动（尊重宿主）。
                meta = _read_meta(p)
                if meta.get("auto") and len(msgs) <= _TASK_SWITCH_MAX_MSGS and cands:
                    latest = _tidy_text(cands[-1])
                    goal = _goal_section(contract) or ""
                    sim = _similar_ratio(_norm(latest), _norm(goal)) if _norm(goal) else 0.0
                    # 八轮复审实测的致命误判：任务中途用户补一句约束（"不要动 D 盘上的任何原始
                    # 文件…"）与任务目标相似度天然很低，会被当成新任务；两条不同的约束各投一票，
                    # 凑够 2 票就把契约归档顶掉换成那条约束。正常对话里这极其常见。
                    # 约束不是任务：`_is_pin_candidate` 认得出的，一律不参与换任务投票。
                    is_supplement = bool(_is_pin_candidate(latest)) or not _looks_like_task(latest)
                    if _norm(goal) and sim < _TASK_SWITCH_SIM and not is_supplement:
                        # 会话开头（消息很少）就是「明确换任务」的强信号：用户开了新话题。
                        # 此时要求两票会把新任务的第一轮压给旧契约——而那一轮往往就是
                        # 用户抱怨"模型还在做上一个任务"的那一轮，不能等。
                        strong = len(msgs) <= 2
                        # 两票必须投给**同一个**候选任务：否则两条各不相同的跑题/约束
                        # 各投一票就能凑成"换任务"，等于放行任何两次无关发言。
                        pend = _norm(meta.get("pending") or "")
                        same = bool(pend) and _similar_ratio(_norm(latest), pend) >= 0.6
                        votes = (_as_int(meta.get("votes"), 0) + 1) if same else 1
                        if strong or votes >= _TASK_SWITCH_VOTES:
                            task = _tidy_text(_cap(latest))
                            # 先写 _meta.json 再改契约（八轮复审 E 组）：原来先归档改契约、最后
                            # 写 meta，一旦 meta 写不进去（目录只读/盘满/共享冲突），契约已经被
                            # 换掉而 meta 仍是旧任务——状态撕裂，且下轮 meta.get("auto") 还成立，
                            # 会在一个错误的基准上继续投票。元数据写不进去就**什么都别动**，
                            # 保持旧契约（保守退化：宁可继续做旧任务，也不要把用户契约换成一句
                            # 无关的话），并在日志里说明，宿主可手工 state_cli apply。
                            ok = _write_meta(p, {"auto": True, "task": task[:400], "votes": 0,
                                                 "pending": "",
                                                 "anchored_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                            if not ok:
                                log("外置状态：检测到换任务（相似度 %.2f）但 _meta.json 写失败，"
                                    "保守保持不变、待下轮重试（%d 字）" % (sim, len(task)))
                            else:
                                _archive_contract(p)   # 误判也能人工捞回
                                _archive_summary(p)    # 旧任务的摘要/钉住段同样会压制新任务
                                _archive_progress(p)   # 旧任务的进度台阶会让模型接着上一个任务做
                                # 摘要必须重置：否则旧任务的钉住约束会永远挂在每轮注入里
                                _write_atomic(p / "summary.md", "# 滚动摘要（仅记录已做）\n\n（尚无已做记录）\n")
                                _write_atomic(cp, _anchor_contract("", task))
                                out["anchored"] = True
                                out["task_switch"] = True
                                log("外置状态：检测到换任务（相似度 %.2f%s），已归档旧契约并重锚（%d 字）"
                                    % (sim, "，会话开头" if strong else "", len(task)))
                        else:
                            meta["votes"] = votes
                            meta["pending"] = latest[:400]
                            _write_meta(p, meta)
                            log("外置状态：疑似换任务（相似度 %.2f），等待确认 %d/%d"
                                % (sim, votes, _TASK_SWITCH_VOTES))
                    elif meta.get("votes") or meta.get("pending"):
                        meta["votes"] = 0  # 又像原任务了（或只是一句补充约束），投票作废
                        meta["pending"] = ""
                        _write_meta(p, meta)
    except Exception as exc:  # noqa: BLE001
        log("外置状态：自动锚定契约失败 %s" % exc)

    # 2) 滚动原文摘要 + 钉住约束（纯截取，零模型调用）
    try:
        # auto_summary_items=0 表示用户明确要关掉滚动摘要，不能被 max() 抬成 2
        # （2026-11-28 七轮复审实测：原写法 `max(2, int(...))` 让 0 无效，仍记 4 条）。
        n = _as_int(c.get("auto_summary_items"), 6)
        fresh, pin_fresh = [], []
        for m in msgs:
            if not isinstance(m, dict):  # 十六轮复审：畸形元素跳过
                continue
            role = m.get("role")
            if role not in ("user", "assistant"):
                continue
            raw = _content(m)
            if _is_injected(raw):
                continue
            txt = _norm(_strip_meta(raw))  # 剥离 ACP 元数据，避免 <acp> 写进摘要
            if len(txt) < 2:
                continue
            if role == "user" and _probe_like(raw):  # 探针/寒暄不进摘要（传原文以保留 ACP 元数据信号）
                continue
            pin = _is_pin_candidate(txt) if role == "user" else None
            if pin:
                pin_fresh.append("- [你] " + (pin if len(pin) <= 200 else pin[:200] + "…"))
            if len(txt) > 160:
                txt = txt[:160] + "…"
            fresh.append("- [%s] %s" % ("你" if role == "user" else "助手", txt))
        if n <= 0:
            fresh, pin_fresh = [], []  # 0 = 用户明确关掉自动摘要（含钉住段，它们同在 summary.md）
            with _STATE_LOCK:
                sp0 = p / "summary.md"
                old0 = _read(sp0)
                # 只清自己写的那份（带自动维护标记），宿主手写的摘要不动
                if "守夜人自动维护" in old0:
                    _write_atomic(sp0, "# 滚动摘要（仅记录已做）\n\n（尚无已做记录）\n")
        if fresh or pin_fresh:
            with _STATE_LOCK:  # 读-合并-写必须整体持锁，否则并发会互相覆盖丢条目
                sp = p / "summary.md"
                old = _read(sp)
                old_pinned, old_recent = ([], [])
                if old and "尚无已做记录" not in old:
                    old_pinned, old_recent = _split_summary_sections(old)
                # 多轮对话历史会重发：按文本去重，保留最后一次出现的位置（最新）
                seen, uniq = set(), []
                for line in reversed(old_recent + fresh):
                    if line in seen:
                        continue
                    seen.add(line)
                    uniq.append(line)
                uniq.reverse()
                keep = uniq[-(n * 2):]
                # 钉住段不参与滚动：关键约束一旦说过就一直带着，否则滑出窗口后模型就开始违反。
                # 去重保留最新位置；超过 _MAX_PINNED_ITEMS / _MAX_PINNED_CHARS 时丢最旧的。
                seen_p, pins = set(), []
                for line in reversed(old_pinned + pin_fresh):
                    if line in seen_p:
                        continue
                    seen_p.add(line)
                    pins.append(line)
                pins.reverse()
                if len(pins) > _MAX_PINNED_ITEMS:
                    pins = pins[-_MAX_PINNED_ITEMS:]
                while pins and sum(len(x) + 1 for x in pins) > _MAX_PINNED_CHARS:
                    pins.pop(0)
                body_txt = "# 滚动摘要（仅记录已做·守夜人自动维护）\n\n"
                if pins:
                    body_txt += _PINNED_HEADING + "\n\n" + "\n".join(pins) + "\n\n"
                    keep = [k for k in keep if k not in set(pins)]  # 钉住段已含，不重复占窗口
                body_txt += _RECENT_HEADING + "\n\n" + "\n".join(keep) + "\n"
                _write_atomic(sp, body_txt)
                out["summarized"] = True
                if pins:
                    out["pinned"] = len(pins)
    except Exception as exc:  # noqa: BLE001
        log("外置状态：自动滚动摘要失败 %s" % exc)
    return out


# ---------------------------------------------------------------- 主入口
def run_external_state(body, path: str, cfg: dict, state_dir, log=None, think_off=None):
    """返回 (body, info)。info=None 表示无改动。绝不对正常请求造成干扰。

    约定（2026-11-28 三轮复审加固）：**任何路径都必须返回二元组**。此前几处提前
    `return body` 在 body 恰为 2 键 dict 时会被调用方 `new_body, info = ...` 当成
    「两个键名」静默解包（new_body 变成字符串 "model"），请求体直接报废；3 键时抛
    KeyError 靠外层 try 兜住。二者都不该靠巧合。
    """
    log = log or (lambda _m: None)
    c = _cfg(cfg)
    if not c.get("enabled") or not path.startswith(CHAT_PATHS):
        return body, None
    was_bytes = isinstance(body, (bytes, bytearray))
    was_str = isinstance(body, str)
    try:
        # 2026-11-28 五轮复审：原写法 `payload = json.loads(body) if was_bytes else body`
        # 在 body 是 str 时直接把 str 当 payload，随后 `isinstance(payload, dict)` 判 False
        # 就静默放行了——str 类型的请求体永远走不到外置状态（实测 info=None）。
        payload = json.loads(body) if isinstance(body, (bytes, bytearray, str)) else body
    except Exception:
        return body, None
    if not isinstance(payload, dict):
        return body, None
    msgs = payload.get("messages")
    # 十六轮复审：messages 必须是 list。若为 str/dict，`msgs[:] = keep` 会抛
    # TypeError（str 不支持切片赋值）/ 逻辑错乱，被最外层吞成静默放行——本不该靠
    # 异常兜底。畸形 messages 直接原样放行，不参与注入。
    if not isinstance(msgs, list) or not msgs:
        return body, None

    try:
        changed = False
        info = {"injected": False, "loop_break": False}

        if c.get("record_turns", True) and record_turn(state_dir, payload):
            info["recorded"] = True

        # 2026-11-28 自动维护：先写文件再 load_state，本轮即可注入新锚定的契约/摘要。
        if c.get("auto_maintain", False):
            am = auto_maintain_state(state_dir, payload, c, log=log)
            if am.get("anchored"):
                info["auto_anchored"] = True
            if am.get("summarized"):
                info["auto_summarized"] = True

        state = load_state(state_dir)

        hit = loop_break(msgs, c, log=log)
        if hit:
            changed = True
            info["loop_break"] = True
            info["kind"] = "loop-break"
            info["similarity"] = hit[1]

        if inject_state(msgs, state, c, loop_hit=hit):
            changed = True
            info["injected"] = True

        if hit and callable(think_off) and (c["loop_break"].get("think_off_on_break", True)):
            try:
                if think_off(payload):
                    info["thinking_off"] = True
            except Exception as exc:  # noqa: BLE001
                log("外置状态：关思考失败 %s" % exc)

        if not changed:
            return body, None
        payload["messages"] = msgs
        if was_bytes:
            return json.dumps(payload, ensure_ascii=False).encode(), info
        if was_str:  # 原样返回同类型：调用方按 str 收的话 dict 会被当字符串发出去
            return json.dumps(payload, ensure_ascii=False), info
        return payload, info
    except Exception as exc:  # noqa: BLE001 —— 外置状态绝不能挡住正常请求
        log("外置状态异常，原样放行：%s %s" % (type(exc).__name__, exc))
        return body, None
