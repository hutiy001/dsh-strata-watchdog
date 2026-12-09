#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""strata 守夜人「与 llama 压缩对齐」的离线自检：7 项加固逐条锁死。

背景（2026-12-01）：strata 与 llama 共用 _local_guardrails/compact_blocks.py 的块折叠，
但代码层停在 llama 2026-11-14 那批加固之前。本次把 7 项全部回灌，本脚本把它们测穿：

  1) 称重口径：tool_calls.arguments 与 tools schema 必须进账（否则触发线形同虚设）
  2) _head_with_marker：压缩标记并进第 0 条 system，绝不再造第二条 system
  3) 巨型单条压完要摘掉 tool_calls（只换 content 没用，arguments 还在那儿）
  4) goal_anchor：最初任务原文永远原样保留，绝不进摘要
  5) 增量摘要：digest_lookup / digest_store，同历史下游记 reuse、加长记 +append
  6) 摘要缓存：同一输入第二次直接命中，不再自调模型
  7) dropped_digest：摘要失败时的确定性骨架兜底，不是一句空话

另外锁住 summary_input_max_tokens 在「块折叠」与「滚动兜底」两条路径都生效。

跑法：python scripts/selftest_strata_compact_sync.py   全绿退出 0，否则 1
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
GUARD = SKILL_DIR.parent / "_local_guardrails"
RESULTS = []


def section(t):
    print("\n── %s %s" % (t, "─" * max(2, 46 - len(t) * 2)))


def check(name, cond, detail=""):
    RESULTS.append((bool(cond), name))
    print(("  PASS  " if cond else "  FAIL  ") + name
          + ("" if cond or not detail else "   [%s]" % (detail,)))


_spec = importlib.util.spec_from_file_location(
    "st_sync", SKILL_DIR / "scripts" / "watchdog_service.py")
WD = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(WD)

# 隔离：所有落盘文件指到临时目录，绝不污染真实 logs/
TMP = Path(tempfile.mkdtemp(prefix="strata_sync_"))
WD.SUMMARY_CACHE = TMP / "summary_cache.jsonl"
WD.DIGEST_PATH = TMP / "digest_cache.json"
WD.BLOCKS_PATH = TMP / "blocks_cache.json"
WD.COMPACT_LOG = TMP / "compaction.jsonl"
WD.ARCHIVE_PATH = TMP / "compact_archive.jsonl"
WD.IMAGES_DIR = TMP / "images"
WD.note = lambda msg: None
WD.model_ctx = lambda: 98304          # strata 侧 model_ctx() 无参
WD.tokenizer = lambda: None           # 离线：精确称重直接不可用 → 逼粗估

CFG = {
    "server": {"model_id": "fixture-model", "ctx_size": 98304,
               "host": "127.0.0.1", "port": 11501,
               "vision_max_tokens": 300, "prompt_overhead_tokens": 64},
    "models": {"default": "fixture-model",
               "fixture-model": {"ctx_size": 98304}},
    "proxy": {"auto_compact": {
        "enabled": True, "trigger_ratio": 0.9, "reserve_for_reply": 2048,
        "keep_recent_messages": 4, "summary_max_tokens": 1024,
        "summary_timeout_sec": 180, "max_rounds": 3, "cache_summaries": True,
        "summary_input_max_tokens": 60000,
        "huge_message": {"enabled": False},
        "blocks_enabled": True, "block_min_tokens": 1500,
        "block_max_chunk_tokens": 6000, "max_blocks_per_call": 30,
        "block_time_budget_sec": 300,
        # 前缀稳定套只验冻结；门禁/蒸馏由 selftest_final 覆盖
        "summary_gate_enabled": False, "block_distill_enabled": False,
    }},
}
WD.current_cfg = lambda: CFG
WD.effective_server = lambda key=None: dict(CFG["server"])

CALLS = []


def fake_summarize(text, model, system_prompt, max_tokens, timeout):
    CALLS.append(WD.approx_tokens(text))
    return "【任务目标】整理笔记。\n【已完成】已处理。", "summarize"


# 记住真实现：第 6/7 节要绕过 fake 直接测 summarize_with 本身
REAL_SUMMARIZE = WD.summarize_with
WD.summarize_with = fake_summarize


def reset_state():
    WD._DIGEST["prefixes"] = {}
    WD._DIGEST_LOADED["done"] = False
    WD._SUMMARY_MEM.clear()
    if TMP.exists():
        for f in TMP.glob("*"):
            if f.is_file():
                f.unlink()
    CALLS.clear()


FILLER = ("这一轮在整理笔记目录，逐条核对标题与正文的对应关系，"
          "把发现的问题记到待办文件里供下一步处理。")


def history(n_rounds, with_tools=False):
    msgs = [{"role": "system", "content": "你是工作助手。"},
            {"role": "user", "content": "把笔记目录去重整理，缺的补上。"}]
    for i in range(n_rounds):
        if with_tools:
            msgs.append({"role": "assistant", "content": None,
                         "tool_calls": [{"id": "c%d" % i, "type": "function",
                                         "function": {"name": "write_file",
                                                      "arguments": json.dumps(
                                                          {"path": "notes/%d.md" % i,
                                                           "body": FILLER * 6},
                                                          ensure_ascii=False)}}]})
            msgs.append({"role": "tool", "tool_call_id": "c%d" % i,
                         "content": "ok"})
        msgs.append({"role": "user", "content": "第 %d 轮：整理第 %d 篇" % (i + 1, i + 1)})
        msgs.append({"role": "assistant",
                     "content": FILLER * 10 + "（第 %d 篇 OK）" % (i + 1)})
    msgs.append({"role": "user", "content": "继续"})
    return msgs


def compact(msgs, model="fixture-model", extra=None):
    body = {"model": model, "messages": msgs}
    if extra:
        body.update(extra)
    raw = json.dumps(body, ensure_ascii=False).encode()
    return WD.maybe_compact(raw, "/v1/chat/completions")


def wire(out_bytes):
    return json.loads((out_bytes or b"{}").decode("utf-8", "replace")).get("messages") or []


_line = (98304 - 2048) * 0.9

# ── 1. 称重口径：工具参数与 tools schema 必须进账 ──────────────────────
section("1. 称重口径（tool_calls.arguments + tools schema）")
_tm = {"role": "assistant", "content": "",
       "tool_calls": [{"id": "t1", "type": "function",
                       "function": {"name": "write_file",
                                    "arguments": json.dumps({"body": "x" * 4000})}}]}
check("tool_call_text 取到参数", len(WD.tool_call_text(_tm)) > 3000,
      len(WD.tool_call_text(_tm)))
check("msg_full_text 含正文与参数",
      "x" * 100 in WD.msg_full_text(_tm))
check("无 tool_calls 时 msg_full_text 等于正文",
      WD.msg_full_text({"role": "user", "content": "hi"}) == "hi")
check("tools_schema_text 序列化 tools",
      len(WD.tools_schema_text({"tools": [{"type": "function"}]})) > 10)
check("无 tools 时返回空串", WD.tools_schema_text({}) == "")
check("无 body 也不抛异常", WD.tools_schema_text(None) == "")

_t_only = WD.approx_msgs_tokens([_tm])
_t_body = WD.approx_msgs_tokens([_tm], {"tools": [{"type": "function",
                                                  "function": {"name": "w" * 800}}]})
check("只数 content 会漏账（旧行为）",
      WD.approx_tokens(WD.msg_content(_tm)) == 0, WD.approx_tokens(WD.msg_content(_tm)))
check("新口径把 arguments 算进来", _t_only > 1000, _t_only)
check("tools schema 也进账", _t_body > _t_only, (_t_only, _t_body))
check("msg_full_text 长度约等于参数长度（参数没丢）",
      abs(len(WD.msg_full_text(_tm)) - len(WD.tool_call_text(_tm))) <= 1,
      (len(WD.msg_full_text(_tm)), len(WD.tool_call_text(_tm))))

# 真实影响：同一份含工具调用的历史，旧口径够不到线、新口径必须够到
_n = 40
while WD.approx_msgs_tokens(history(_n, with_tools=True)) < _line * 1.05:
    _n += 20
_nt = _n                                   # 含工具的轮数，另存
_n = 40
while WD.approx_msgs_tokens(history(_n)) < _line * 1.1:
    _n += 10
check("能构造出触发压缩的历史（后续用例的前提）",
      WD.approx_msgs_tokens(history(_n)) > _line * 1.0,
      WD.approx_msgs_tokens(history(_n)))
_old = sum(WD.approx_tokens(WD.msg_content(m)) + 6 for m in history(_nt, with_tools=True)) + 8
_new = WD.approx_msgs_tokens(history(_nt, with_tools=True))
check("旧口径（只数 content）远低于新口径", _old < _new * 0.75, "old=%d new=%d" % (_old, _new))

# ── 2. _head_with_marker：绝不造第二条 system ─────────────────────────
section("2. _head_with_marker（模板只认第 0 条 system）")
_h = WD._head_with_marker([{"role": "system", "content": "原始规则"}], "[压缩]")
check("标记并进第 0 条 system", _h[0]["content"].startswith("原始规则")
      and "[压缩]" in _h[0]["content"], _h[0]["content"][:40])
check("仍然只有 1 条 system", sum(1 for m in _h if m.get("role") == "system") == 1)
check("不会出现第二条 system", not any(m.get("role") == "system" for m in _h[1:]))
_noh = WD._head_with_marker([], "[压缩]")
check("无 head 时才新建单条 system",
      len(_noh) == 1 and _noh[0]["role"] == "system", _noh)

reset_state()
_out, _info = compact(history(_n))
_roles = [m.get("role") for m in wire(_out)]
check("压缩后 wire 里 system 只有 1 条", _roles.count("system") == 1, _roles.count("system"))
check("system 仍在第 0 位", bool(_roles) and _roles[0] == "system", _roles[:3])

# 旧路径（blocks_enabled=false）同样不许再造第二条 system
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
reset_state()
_out_r, _info_r = compact(history(_n))
_roles_r = [m.get("role") for m in wire(_out_r)]
check("旧滚动兜底路径 system 也只有 1 条", _roles_r.count("system") == 1, _roles_r.count("system"))
CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 3. 巨型单条压完要摘掉 tool_calls ─────────────────────────────────
section("3. 巨型单条：摘要后摘掉 tool_calls")
big = {"role": "assistant", "content": "写文件",
       "tool_calls": [{"id": "b1", "type": "function",
                       "function": {"name": "write_file",
                                    "arguments": json.dumps({"body": "y" * 60000})}}]}
_huge = [{"role": "system", "content": "助手"},
         {"role": "user", "content": "写一个大文件"},
         big,
         {"role": "user", "content": "继续"}]
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
CFG["proxy"]["auto_compact"]["huge_message"] = {"enabled": True, "min_tokens": 8000,
                                                "chunk_tokens": 6000,
                                                "chunk_summary_tokens": 384,
                                                "max_chunks": 30, "budget_sec": 300,
                                                "touch_system_only_if_needed": True}
reset_state()
_orig_ctx = WD.model_ctx
WD.model_ctx = lambda: 16384        # 临时压低 ctx，让这条巨型消息真的过线
try:
    _hout, _hinfo = compact(_huge)
finally:
    WD.model_ctx = _orig_ctx
_hmsgs = wire(_hout)
_big_after = [m for m in _hmsgs if isinstance(m.get("content"), str)
              and "原文过长已按" in m["content"]]
check("巨型消息被改写（摘要或截断）", bool(_big_after), len(_big_after))
check("改写后 tool_calls 已被摘掉",
      all("tool_calls" not in m for m in _big_after),
      [list(m.keys()) for m in _big_after])
CFG["proxy"]["auto_compact"]["huge_message"] = {"enabled": False}
CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 4. goal_anchor：最初任务原文永远原样保留 ──────────────────────────
section("4. goal_anchor（任务原文不进摘要）")
_msgs = [{"role": "system", "content": "助手"},
         {"role": "user", "content": "把 F:\\notes 去重整理，缺的补上"},
         {"role": "assistant", "content": "好"}]
_a = WD.goal_anchor(_msgs)
check("取到第一条非空 user", _a is not None and "去重整理" in _a["content"], _a)
check("锚点是 user 角色", _a.get("role") == "user")
check("只有 system 时返回 None",
      WD.goal_anchor([{"role": "system", "content": "x"}]) is None)
check("空 user 被跳过",
      WD.goal_anchor([{"role": "user", "content": "  "},
                      {"role": "user", "content": "真任务"}])["content"] == "真任务")

reset_state()
_aout, _ainfo = compact(history(_n))
_all = json.dumps(wire(_aout), ensure_ascii=False)
check("压缩后最初任务原文仍在转发体里",
      "笔记目录" in _all and "去重整理" in _all, _all[:160])

# 旧滚动路径：锚点也必须在
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
reset_state()
_cout, _cinfo = compact(history(_n))
_call = json.dumps(wire(_cout), ensure_ascii=False)
check("旧滚动路径同样保住任务原文", "去重整理" in _call, _call[:160])
CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 5. 增量摘要：digest_lookup / digest_store ────────────────────────
section("5. 增量摘要（最长前缀复用）")
reset_state()
_sig = [WD.msg_sig(m) for m in history(6)]
check("空缓存不命中", WD.digest_lookup(_sig)[0] is None)
WD.digest_store(_sig, "【旧摘要】前 6 轮完成")
_hit, _cov = WD.digest_lookup(_sig)
check("存过能取回", _hit == "【旧摘要】前 6 轮完成", _hit)
check("覆盖条数正确", _cov == len(_sig), _cov)
_sig9 = _sig + [WD.msg_sig(m) for m in history(9)[len(_sig):]]
_hit2, _cov2 = WD.digest_lookup(_sig9)
check("历史加长后仍命中旧前缀", _hit2 is not None and _cov2 == len(_sig), (_hit2, _cov2))
check("只覆盖旧前缀（新增尾巴留给模型）", _cov2 < len(_sig9))
check("换模型不命中（隔离）", WD.digest_lookup(_sig, "别的模型")[0] is None)
check("prefix key 定长 hex", len(WD._digest_prefix_key(_sig, "m")) == 40)

reset_state()
for i in range(WD._DIGEST_MAX + 6):
    WD.digest_store([WD.msg_sig(m) for m in history(3 + i)], "【摘要%d】" % i)
_le = json.loads(WD.DIGEST_PATH.read_text(encoding="utf-8"))["prefixes"]
check("digest 缓存不超过上限 %d" % WD._DIGEST_MAX, len(_le) <= WD._DIGEST_MAX, len(_le))

# 旧滚动路径：同历史第二轮必须 reuse，一次模型都不调
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
reset_state()
_o1, _i1 = compact(history(_n))
CALLS.clear()
_o2, _i2 = compact(history(_n))
_m2 = (_i2 or {}).get("method") or ""
check("旧路径同历史 -> reuse", _m2 == "reuse", _m2)
check("reuse 时零自调", len(CALLS) == 0, CALLS)
CALLS.clear()
_o3, _i3 = compact(history(_n + 4))
_m3 = (_i3 or {}).get("method") or ""
check("历史加长 -> summarize+append", "+append" in _m3 or _m3 == "reuse", _m3)
check("加长后自调次数很少（只压新增尾巴）", len(CALLS) <= 2, CALLS)
CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 6. 摘要缓存 ─────────────────────────────────────────────────────
section("6. 摘要缓存（同一输入只摘一次）")
reset_state()
_k = WD._summary_key("同一段输入", "同一个 system", 1024)
check("同输入同 key", _k == WD._summary_key("同一段输入", "同一个 system", 1024))
check("输入不同 key 不同", _k != WD._summary_key("别段", "同一个 system", 1024))
check("system 不同 key 不同", _k != WD._summary_key("同一段输入", "别 system", 1024))
check("max_tokens 不同 key 不同", _k != WD._summary_key("同一段输入", "同一个 system", 512))
check("未写入查不到", WD._summary_cache_get(_k) is None)
WD._summary_cache_put(_k, "【缓存摘要】", 5000)
check("写入后能查到", WD._summary_cache_get(_k) == "【缓存摘要】")
check("已写盘", WD.SUMMARY_CACHE.exists())
WD._SUMMARY_MEM.clear()
check("清内存后仍能从磁盘查到", WD._summary_cache_get(_k) == "【缓存摘要】")

# summarize_with 真走缓存：第一次调用 HTTP（失败→trim），第二次同输入应命中
reset_state()
_hits = []


def _boom(req, timeout=0):
    _hits.append(1)
    raise RuntimeError("offline")


_orig_open = WD._NO_PROXY.open
WD._NO_PROXY.open = _boom
try:
    _out1, _m1 = REAL_SUMMARIZE("缓存用例输入", "m", "sys", 256, 5)
    _out2, _m2 = REAL_SUMMARIZE("缓存用例输入", "m", "sys", 256, 5)
finally:
    WD._NO_PROXY.open = _orig_open
check("首次失败退化 trim", _m1 == "trim" and _out1 is None, (_out1, _m1))
check("失败不写缓存（第二次仍要试）", _m2 == "trim" and len(_hits) == 2, (_m2, len(_hits)))

# 成功路径：同输入第二次必须命中缓存，且不再发 HTTP
reset_state()
_hits.clear()


def _ok(req, timeout=0):
    _hits.append(1)

    class _R:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": "【缓存成功】"}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return _R()


WD._NO_PROXY.open = _ok
try:
    _s1, _sm1 = REAL_SUMMARIZE("缓存成功输入", "m", "sys", 256, 5)
    _s2, _sm2 = REAL_SUMMARIZE("缓存成功输入", "m", "sys", 256, 5)
finally:
    WD._NO_PROXY.open = _orig_open
check("首次摘要成功", _sm1 == "summarize" and _s1 == "【缓存成功】", (_s1, _sm1))
check("第二次命中缓存（method=cache）", _sm2 == "cache", _sm2)
check("命中缓存后不再发 HTTP", len(_hits) == 1, len(_hits))
check("缓存取回的内容一致", _s2 == "【缓存成功】", _s2)

# cache_summaries=false 时读不到缓存
reset_state()
_key2 = WD._summary_key("关缓存输入", "sys", 256)
WD._summary_cache_put(_key2, "【不该命中】", 10)
CFG["proxy"]["auto_compact"]["cache_summaries"] = False
try:
    WD._NO_PROXY.open = _boom
    _hits.clear()
    _o, _m = REAL_SUMMARIZE("关缓存输入", "m", "sys", 256, 5)
    WD._NO_PROXY.open = _orig_open
    check("cache_summaries=false 时不命中缓存", _m != "cache", _m)
    check("关缓存后确实又发了 HTTP", len(_hits) == 1, len(_hits))
finally:
    WD._NO_PROXY.open = _orig_open
    CFG["proxy"]["auto_compact"]["cache_summaries"] = True

# ── 7. dropped_digest：摘要失败的确定性骨架 ──────────────────────────
section("7. dropped_digest（摘要失败也不留空话）")
_hist = [{"role": "tool", "content": "文件写入成功 ok"},
         {"role": "assistant", "content": ""},
         {"role": "assistant", "content": "",
          "tool_calls": [{"id": "z", "type": "function",
                          "function": {"name": "read_file",
                                       "arguments": '{"path":"a.md"}'}}]},
         {"role": "assistant", "content": "已经读完了"}]
_dg = WD.dropped_digest(_hist)
check("工具返回被列出", "工具返回" in _dg and "文件写入成功" in _dg, _dg[:80])
check("工具调用被列出（含参数）", "read_file" in _dg and "a.md" in _dg, _dg[:120])
check("普通发言被列出", "已经读完了" in _dg)
check("空历史返回空串", WD.dropped_digest([]) == "")
check("_norm_args 归一 JSON 字符串",
      WD._norm_args('{"b":1,"a":2}') == WD._norm_args({"a": 2, "b": 1}))

# 摘要器连续失败时，转发体里必须留骨架而不是一句空话
CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
reset_state()
WD.summarize_with = lambda *a, **k: (None, "trim")
try:
    _fout, _finfo = compact(history(_nt, with_tools=True))
    _fall = json.dumps(wire(_fout), ensure_ascii=False)
    check("摘要失败仍触发压缩", bool(_finfo), _finfo)
    check("失败时 method 记 trim", (_finfo or {}).get("method") == "trim",
          (_finfo or {}).get("method"))
    check("失败降级为骨架清单（不是空话）",
          "只列最后" in _fall or "调用 write_file" in _fall or "工具返回" in _fall,
          _fall[:300])
finally:
    WD.summarize_with = fake_summarize
    CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 8. summary_input_max_tokens 两条路径都生效 ───────────────────────
section("8. summary_input_max_tokens（块折叠 + 滚动兜底同口径）")
reset_state()
CFG["proxy"]["auto_compact"]["summary_input_max_tokens"] = 3000
try:
    CALLS.clear()
    CFG["proxy"]["auto_compact"]["blocks_enabled"] = True
    compact(history(_n))
    _blk_max = max(CALLS) if CALLS else 0
    check("块折叠路径的摘要输入被上限截断（<=3000+余量）",
          _blk_max > 0 and _blk_max <= 3600, _blk_max)

    reset_state()
    CALLS.clear()
    CFG["proxy"]["auto_compact"]["blocks_enabled"] = False
    compact(history(_n))
    _roll_max = max(CALLS) if CALLS else 0
    check("滚动兜底路径的摘要输入被上限截断（<=3000+余量）",
          _roll_max > 0 and _roll_max <= 3600, _roll_max)
    check("两条路径同口径（差值在余量内）",
          abs(_blk_max - _roll_max) <= 600 or _roll_max <= 3600,
          (_blk_max, _roll_max))
finally:
    CFG["proxy"]["auto_compact"]["summary_input_max_tokens"] = 60000
    CFG["proxy"]["auto_compact"]["blocks_enabled"] = True

# ── 9. 源码与配置契约（防回退） ──────────────────────────────────────
section("9. 源码与配置契约（防回退）")
_src = (SKILL_DIR / "scripts" / "watchdog_service.py").read_text(encoding="utf-8")
check("源码含 tool_call_text", "def tool_call_text(" in _src)
check("源码含 msg_full_text", "def msg_full_text(" in _src)
check("源码含 tools_schema_text", "def tools_schema_text(" in _src)
check("源码含 goal_anchor", "def goal_anchor(" in _src)
check("源码含 dropped_digest", "def dropped_digest(" in _src)
check("源码含 _head_with_marker", "def _head_with_marker(" in _src)
check("源码含 digest_lookup / digest_store",
      "def digest_lookup(" in _src and "def digest_store(" in _src)
check("源码含摘要缓存落盘 summary_cache.jsonl", "summary_cache.jsonl" in _src)
check("源码含 digest 缓存落盘 digest_cache.json", "digest_cache.json" in _src)
check("不再用裸 system 追加压缩标记（旧 bug）",
      'head + [{"role": "system", "content": marker}]' not in _src)
check("块折叠 H 传了 tool_text", '"tool_text": tool_call_text' in _src)
check("块折叠 H 传了 skeleton", '"skeleton": dropped_digest' in _src)

_cfg = json.loads((SKILL_DIR / "config.json").read_text(encoding="utf-8"))
_ac = (_cfg.get("proxy") or {}).get("auto_compact") or {}
check("config 有 cache_summaries 且默认开", _ac.get("cache_summaries") is True,
      _ac.get("cache_summaries"))
check("config 有 summary_input_max_tokens", "summary_input_max_tokens" in _ac,
      _ac.get("summary_input_max_tokens"))
check("两侧 trigger_ratio 对齐 0.9", _ac.get("trigger_ratio") == 0.9, _ac.get("trigger_ratio"))

_blk_src = (GUARD / "compact_blocks.py").read_text(encoding="utf-8")
check("compact_blocks 块摘要也受 summary_input_max_tokens 约束",
      "summary_input_max_tokens" in _blk_src)

# ── 结果 ─────────────────────────────────────────────────────────────
try:
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass

passed = sum(1 for ok, _ in RESULTS if ok)
total = len(RESULTS)
print("\n" + "=" * 52)
print("  结果：%d/%d 通过" % (passed, total))
print("=" * 52)
sys.exit(0 if passed == total else 1)
