#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""strata 守夜人块模型折叠的离线自检（与 llama 侧 selftest_block_prefix.py 同族）。

strata 侧没有独立回归族，这个脚本把「接线」本身测穿：H 注入（msg_content 单参
token_est、无 tool_text/skeleton → 走模块通用兜底）、maybe_compact 阶段一、
旧滚动摘要兜底、exact_tokens 缺席时的降级。全离线，不需要 STRATA 引擎在线。

跑法：python scripts/selftest_strata_blocks.py    全绿退出 0，否则 1
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SKILL_DIR = Path(__file__).resolve().parents[1]
RESULTS = []


def section(t):
    print("\n── %s %s" % (t, "─" * max(2, 46 - len(t) * 2)))


def check(name, cond, detail=""):
    RESULTS.append((bool(cond), name))
    print(("  PASS  " if cond else "  FAIL  ") + name
          + ("" if cond or not detail else "   [%s]" % (detail,)))


_spec = importlib.util.spec_from_file_location(
    "st_blk", SKILL_DIR / "scripts" / "watchdog_service.py")
WD = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(WD)

TMP = Path(tempfile.mkdtemp(prefix="strata_blkselftest_"))
for attr in ("SUMMARY_CACHE",):
    if hasattr(WD, attr):
        setattr(WD, attr, TMP / "summary_cache.jsonl")
WD.DIGEST_PATH = TMP / "digest_cache.json"
WD.BLOCKS_PATH = TMP / "blocks_cache.json"
WD.COMPACT_LOG = TMP / "compaction.jsonl"
WD.note = lambda msg: None
WD.model_ctx = lambda: 98304
WD.exact_tokens = lambda msgs, body=None: 0   # 离线：逼 maybe_compact 用粗估

CFG = {"proxy": {"auto_compact": {
    "enabled": True, "trigger_ratio": 0.9, "reserve_for_reply": 2048,
    "keep_recent_messages": 4, "summary_max_tokens": 1024,
    "summary_timeout_sec": 180, "max_rounds": 3, "cache_summaries": True,
    "huge_message": {"enabled": False},
    "blocks_enabled": True, "block_min_tokens": 1500,
    "block_max_chunk_tokens": 6000, "max_blocks_per_call": 30,
    "block_time_budget_sec": 300,
    # 前缀稳定套只验块冻结；关掉 P5 门禁补段与蒸馏，二者由 selftest_final 覆盖。
    "summary_gate_enabled": False, "block_distill_enabled": False,
}}}
WD.current_cfg = lambda: CFG

CALLS = []


def fake_summarize(text, model, system_prompt, max_tokens, timeout):
    CALLS.append(len(text))
    return "【任务目标】整理笔记。\n" + "细节记录一行若干字。" * 120, "summarize"


if hasattr(WD, "summarize_with"):
    WD.summarize_with = fake_summarize
elif hasattr(WD, "_summarize_with"):
    WD._summarize_with = fake_summarize

FILLER = ("这一轮在整理笔记目录，逐条核对标题与正文的对应关系，"
          "把发现的问题记到待办文件里供下一步处理。")


def history(n_rounds):
    msgs = [{"role": "system", "content": "你是工作助手。"}]
    msgs.append({"role": "user", "content": "把笔记目录去重整理，缺的补上。"})
    for i in range(n_rounds):
        msgs.append({"role": "user", "content": "第 %d 轮：整理第 %d 篇" % (i + 1, i + 1)})
        msgs.append({"role": "assistant",
                     "content": FILLER * 10 + "（第 %d 篇 OK）" % (i + 1)})
    msgs.append({"role": "user", "content": "继续"})
    return msgs


def compact(msgs):
    raw = json.dumps({"model": "fixture-model", "messages": msgs},
                     ensure_ascii=False).encode()
    return WD.maybe_compact(raw, "/v1/chat/completions")


def wire_msgs(out_bytes):
    return json.loads((out_bytes or b"{}").decode("utf-8", "replace")).get("messages") or []


def prefix_ratio(a_bytes, b_bytes):
    x = json.dumps(wire_msgs(a_bytes), ensure_ascii=False)
    y = json.dumps(wire_msgs(b_bytes), ensure_ascii=False)
    i, m = 0, min(len(x), len(y))
    while i < m and x[i] == y[i]:
        i += 1
    return i / max(1, m)


_line = (98304 - 2048) * 0.9
_n = 60
while WD.approx_msgs_tokens(history(_n)) < _line * 1.25:
    _n = int(_n * 1.25)

section("1. strata 接线：触发一次全折")
outA, infoA = compact(history(_n))
check("触发压缩（返回了 info）", bool(infoA), infoA)
_m = str((infoA or {}).get("method", ""))
check("method 以 block 开头（块路径生效，不是滚动兜底）", _m.startswith("block"), _m)
check("折出多块（>=4）", (infoA or {}).get("n_blocks", 0) >= 4, (infoA or {}).get("n_blocks"))
check("压到线以下或如实 partial", (infoA or {}).get("after_tokens", 1e9) <= _line
      or (infoA or {}).get("partial"), (infoA or {}).get("after_tokens"))
check("块链文件已落盘", WD.BLOCKS_PATH.exists() and
      len((WD.BLOCKS_PATH.read_text(encoding="utf-8") or "{}")) > 10)
check("锚点原文仍在转发体", "笔记目录" in json.dumps(wire_msgs(outA), ensure_ascii=False))

section("2. 同历史重发：reuse、零自调、字节全等")
CALLS.clear()
outA2, infoA2 = compact(history(_n))
check("reuse（或不触发）", (infoA2 or {}).get("method") in (None, "reuse"),
      (infoA2 or {}).get("method"))
check("摘要器零调用", len(CALLS) == 0, CALLS)
check("转发体逐字节全等", wire_msgs(outA2) == wire_msgs(outA))

section("3. 增量：老块冻结、前缀靠前")
CALLS.clear()
outB, infoB = compact(history(_n + 5))
rB = prefix_ratio(outA, outB)
check("公共前缀占比 >=75%", rB >= 0.75, "ratio=%.3f method=%s" %
      (rB, (infoB or {}).get("method")))
check("摘要器调用 <=2", len(CALLS) <= 2, CALLS)

section("4. blocks_enabled=false → 旧滚动路径照常")
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
CALLS.clear()
outC, infoC = compact(history(_n + 20))
check("旧路径仍触发", bool(infoC), infoC)
check("旧路径无历史块消息",
      not any("【历史块 B" in str(m.get("content") or "") for m in wire_msgs(outC)))
CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

section("5. 多条 system 必须先合成一条（模板只认第 0 条，否则 500）")
# 代理链会叠契约前缀 + 客户端 system：Qwen 系模板见第二条 system 直接抛异常。
_multi = history(_n)
_multi.insert(0, {"role": "system", "content": "外置契约前缀：任务=整理笔记。"})
_multi.insert(1, {"role": "system", "content": "视觉自察声明：本机可读图。"})
_multi.append({"role": "system", "content": "护栏规则：别复读。"})
_raw = json.dumps({"model": "fixture-model", "messages": _multi},
                  ensure_ascii=False).encode()
_merged = json.loads(WD.merge_leading_systems(_raw).decode())["messages"]
_roles = [m.get("role") for m in _merged]
check("只剩 1 条 system", _roles.count("system") == 1, _roles.count("system"))
check("system 在第 0 位", _roles[0] == "system", _roles[:3])
_sys0 = str(_merged[0].get("content") or "")
check("三段原文都合进去了",
      "外置契约前缀" in _sys0 and "视觉自察" in _sys0 and "护栏规则" in _sys0)
check("尾部那条 system 也被并入（没有留在中段/结尾）",
      not any(r == "system" for r in _roles[1:]))
# 已合规时不许重序列化：字节必须原样返回，免得打坏前缀缓存
_ok_raw = json.dumps({"model": "m", "messages": [
    {"role": "system", "content": "只有一条"},
    {"role": "user", "content": "hi"}]}, ensure_ascii=False).encode()
check("已合规时字节原样返回", WD.merge_leading_systems(_ok_raw) == _ok_raw)
# 多模态 system 的 content 是 list，原样保留不动
_mm = json.dumps({"model": "m", "messages": [
    {"role": "system", "content": "文本规则"},
    {"role": "system", "content": [{"type": "text", "text": "图规则"}]},
    {"role": "user", "content": "hi"}]}, ensure_ascii=False).encode()
_mm_out = json.loads(WD.merge_leading_systems(_mm).decode())["messages"]
check("多模态 system 的 list 内容原样保留",
      any(isinstance(m.get("content"), list) for m in _mm_out), _mm_out[:2])

section("6. 折叠段边界必须对齐工具簇（否则保留区以孤儿 tool 开头 → 模板 500）")
# 段切点落在 assistant(tool_calls) 与它的 tool 结果之间时，折走调用、留下结果，
# Qwen 系模板会报「tool 消息必须紧跟 tool_calls」→ 整请求 500。段边界一律向后并入。
def _tool_history(n_rounds, per_call=3):
    _msgs = [{"role": "system", "content": "你是工作助手。"},
             {"role": "user", "content": "把笔记目录去重整理。"}]
    for i in range(n_rounds):
        _msgs.append({"role": "assistant", "content": None,
                      "tool_calls": [{"id": "c%d_%d" % (i, j), "type": "function",
                                      "function": {"name": "read", "arguments": "{}"}}
                                     for j in range(per_call)]})
        for j in range(per_call):
            _msgs.append({"role": "tool", "tool_call_id": "c%d_%d" % (i, j),
                          "content": FILLER * 10})
        _msgs.append({"role": "assistant", "content": "第 %d 篇 OK。" % i + FILLER * 10})
    _msgs.append({"role": "user", "content": "继续"})
    return _msgs


def _orphan_tools(msgs):
    _bad = []
    for i, m in enumerate(msgs):
        if m.get("role") != "tool":
            continue
        j = i
        while j > 0 and msgs[j - 1].get("role") == "tool":
            j -= 1
        _own = msgs[j - 1] if j > 0 else None
        if _own is None or _own.get("role") != "assistant" or not _own.get("tool_calls"):
            _bad.append("idx=%d 簇无归属（前一条 role=%s）"
                        % (j, _own.get("role") if _own else "无"))
            continue
        _n = sum(1 for x in msgs[j:i + 1] if x.get("role") == "tool")
        if _n > len(_own["tool_calls"]):
            _bad.append("idx=%d tool %d > tool_calls %d" % (j, _n, len(_own["tool_calls"])))
    return _bad


_tn = 8
while WD.approx_msgs_tokens(_tool_history(_tn)) < _line * 1.15:
    _tn += 4
_traw = json.dumps({"model": "fixture-model", "messages": _tool_history(_tn)},
                   ensure_ascii=False).encode()
_tout, _tinfo = WD.maybe_compact(_traw, "/v1/chat/completions")
check("含工具簇的历史确实触发了折叠", bool(_tinfo) and (_tinfo.get("n_blocks") or 0) > 0,
      (_tinfo or {}).get("n_blocks"))
check("折叠后 wire 里没有孤儿 tool（段边界已对齐回合）",
      not _orphan_tools(wire_msgs(_tout)), _orphan_tools(wire_msgs(_tout))[:2])

section("7. 折叠区远大于触发线时，首轮仍须一次折干净（块数帽按料量算，不按 line 算）")
# strata 线上实测过：ctx 131072、触发线 116k，而折叠区可能更大（客户端一次性重发全量）。
# 块数帽若按 line/max_chunk+2 算，首轮必然 partial=True，reuse 第一次拿不到。
_n2 = _n
while WD.approx_msgs_tokens(history(_n2)) < _line * 1.9:
    _n2 = int(_n2 * 1.15)
outD, infoD = compact(history(_n2))
_before = WD.approx_msgs_tokens(history(_n2))
check("超长历史（约触发线的 %.1f 倍）首轮折完没有 partial"
      % (_before / _line), infoD is not None and not (infoD or {}).get("partial"),
      (_before, (infoD or {}).get("partial"), (infoD or {}).get("n_blocks")))
check("首轮折出的块数超过「按 line 算」的旧帽",
      (infoD or {}).get("n_blocks", 0) > int(_line / 6000) + 2,
      ((infoD or {}).get("n_blocks"), int(_line / 6000) + 2))

try:
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass

passed = sum(1 for ok, _ in RESULTS if ok)
print("\n" + "=" * 52)
print("  结果：%d/%d 通过" % (passed, len(RESULTS)))
print("=" * 52)
sys.exit(0 if passed == len(RESULTS) else 1)
