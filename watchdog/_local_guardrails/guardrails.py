#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地模型作业护栏（local model guardrails）—— llama / strata 两个守夜人共用的防呆模块。

解决三类"本地小模型做任务翻车"：
  1) 思考过多 / 时间过长无输出：reasoning 吃满 max_tokens，content 为空，客户端拿到空回答反复重发；
  2) 循环空转：连续重复同一个工具调用 / 同一段话 / 同一个错误，任务没有实质进展；
  3) 偏离任务目标：长任务聊着聊着忘了最初要干什么。

设计原则（照抄 llama 守夜人 loop_guard 的教训）：
  - 只作用于 POST 推理请求（CHAT_PATHS），探活/列表一律放行；
  - 预防规则只对"确实是多轮的任务"注入，单轮提问零打扰（零回归）；
  - 检测"宁漏勿错"：成功类返回绝不判成失败，短寒暄绝不算重复；
  - 所有干预都幂等（同一标记不重复插），并留日志；
  - 关思考按平台适配：两个平台实际都认 chat_template_kwargs.enable_thinking=False
    （strata 的 reasoning_budget_tokens=0 是「无预算＝不限思考」，不能用）——
    具体写法由调用方传 adapter 决定，本模块不写死；
  - 关思考是「粘性」的：命中一次后，接下来 sticky_turns 轮即使未再命中
    也保持关闭，否则模型下一轮又回到长思考（实测 strata 第 4 轮复燃）。

接口
----
    from guardrails import run_guardrails
    body, info = run_guardrails(body, path, cfg, log=note, think_off=my_adapter)

  body : dict               已 json.loads 的请求体
  path : str                请求路径
  cfg  : dict               守夜人完整配置；读 cfg["proxy"]["guardrails"]
  log  : callable(str)      日志函数
  think_off : callable(body)->bool  平台专属"关闭思考"适配器，返回是否改动

  cfg["proxy"]["guardrails"] 可选项（各平台独立开关）：
    enabled                  总开关（默认 False，显式开启才生效）
    inject_rules             是否注入预防规则（默认 True）
    detect_repeat            是否检测循环/重复（llama 已有 loop_guard → 设 False 避免重复）
    repeat_detect_after      连续几次算重复（默认 2）
    text_repeat_min_chars    纯文字判重复的最小长度（默认 80）
    text_repeat_similarity   纯文字判重复的相似度（默认 0.90）
    detect_reasoning_flood   是否检测"思考吞噬输出"（默认 True，本模块新维度）
    flood_min_chars          reasoning 至少多长才算异常（默认 400）
    flood_ratio              reasoning/content 长度比阈值（默认 3.0）
    reinject_goal            命中后是否重新贴回最初任务（默认 True，对抗目标偏离）
    think_off_on_hit         命中后是否调用 think_off 适配器（strata True / llama 已有则 False）

返回 (body, info)：info 为 None 表示没动；否则 dict(kind, repeat/injected/...)。
"""
from __future__ import annotations

import difflib
import json

CHAT_PATHS = ("/v1/chat/completions", "/v1/messages", "/chat/completions",
              "/v1/completions", "/completions", "/completion")

RULES_MARK = "【本地模型作业护栏，必须遵守】"
GATE_MARK = "【作业纠正】"
GOAL_MARK = "【回到最初的任务】"

# 预防规则：短、硬、可执行。只讲行为不讲道理，小模型才吃得下。
GUARDRAIL_RULES = (
    "\n\n" + RULES_MARK + "\n"
    "1. 先给结论或直接可交付的结果，推理/思考放在结论之后，且尽量简短；不要在思考里反复推敲不落地。\n"
    "2. 每一轮都对照下面这条" + GOAL_MARK + "里的最初任务：本轮动作必须推进它；推不动就明确说卡在哪，不要绕。\n"
    "3. 禁止连续输出内容相同（或几乎相同）的回复，禁止用相同参数反复调用同一个工具。\n"
    "4. 同一个错误出现 2 次就停止重试，换一个完全不同的做法；如实报告卡住比假装推进更有价值。\n"
    "5. 任务很大时主动分段交付：先完成并说清第一部分，再做下一部分，不要试图一次性想完再一次性写完。\n"
)


# ---------- 消息内容工具（两守夜人的 msg_content 语义对齐） ----------
def _part_text(p) -> str:
    if isinstance(p, str):
        return p
    if isinstance(p, dict):
        # 图片只留占位，绝不当正文（否则 token 估算爆炸）
        if p.get("type") == "image_url" or "image" in str(p.get("type", "")):
            return "[图片]"
        return str(p.get("text") or "")
    return ""


def _content(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, list):
        return " ".join(x for x in (_part_text(p) for p in c) if x)
    return str(c or "")


def _reasoning(msg: dict) -> str:
    r = msg.get("reasoning_content")
    if isinstance(r, list):
        return " ".join(x for x in (_part_text(p) for p in r) if x)
    return str(r or "")


def _norm(s: str) -> str:
    return " ".join((s or "").split())


# ---------- 检测 1：循环 / 重复（strata 用；llama 已有 loop_guard 则关掉） ----------
def _assistant_texts(msgs: list, min_chars: int) -> list:
    out = []
    for m in msgs:
        if m.get("role") != "assistant" or m.get("tool_calls"):
            continue
        c = _content(m).strip()
        if not c:
            c = _reasoning(m).strip()
        c = _norm(c)
        if len(c) >= min_chars:
            out.append(c)
    return out


def _tool_steps(msgs: list) -> list:
    steps, i, n = [], 0, len(msgs)
    while i < n:
        m = msgs[i]
        calls = m.get("tool_calls") if m.get("role") == "assistant" else None
        if calls:
            results, j = {}, i + 1
            while j < n and msgs[j].get("role") == "tool":
                results[str(msgs[j].get("tool_call_id") or "")] = _content(msgs[j])
                j += 1
            for c in calls:
                fn = c.get("function") or {}
                try:
                    arg = json.dumps(json.loads(fn.get("arguments") or "{}"),
                                     sort_keys=True, ensure_ascii=False)
                except Exception:
                    arg = _norm(str(fn.get("arguments") or ""))
                sig = "%s(%s)" % (fn.get("name"), arg[:400])
                steps.append(sig)
            i = j
            continue
        i += 1
    return steps


def _repeat_state(msgs: list, detect_after: int, min_chars: int, similarity: float):
    """返回 (kind, repeat) 或 None。same-tool 优先，再看 same-text。"""
    steps = _tool_steps(msgs)
    if len(steps) >= detect_after and len(set(steps[-detect_after:])) == 1:
        return "same-tool", detect_after
    texts = _assistant_texts(msgs, min_chars)
    n = detect_after + 1
    if len(texts) >= n:
        tail = texts[-n:]
        # 相邻比较：模型常「第一轮试探、之后稳定重复」，拿首条当基准会漏判
        if all(_similar(prev, cur, similarity) for prev, cur in zip(tail, tail[1:])):
            return "same-text", n
    return None


def _similar(a: str, b: str, threshold: float, cap: int = 1500) -> bool:
    if a == b:
        return True
    la, lb = len(a), len(b)
    if min(la, lb) == 0:
        return False
    if 2.0 * min(la, lb) / (la + lb) < threshold:
        return False
    head = difflib.SequenceMatcher(None, a[:cap], b[:cap], autojunk=False).ratio()
    tail = difflib.SequenceMatcher(None, a[-cap:], b[-cap:], autojunk=False).ratio()
    return min(head, tail) >= threshold


# ---------- 检测 2：思考吞噬输出（本模块新维度，两套守夜人都需要） ----------
def _flood_state(msgs: list, min_chars: int, ratio: float):
    """末尾若干轮 assistant 里，reasoning 远大于 content 且 content 很短 → 思考吃满没产出。"""
    hits = 0
    for m in msgs[-4:]:
        if m.get("role") != "assistant":
            continue
        r, c = len(_norm(_reasoning(m))), len(_norm(_content(m)))
        if r >= min_chars and (c == 0 or r >= ratio * max(c, 1)):
            hits += 1
    return ("reasoning-flood", hits) if hits >= 2 else None


# ---------- 目标锚定 ----------
def _first_task(msgs: list, cap: int = 1600) -> str:
    for m in msgs:
        if m.get("role") != "user":
            continue
        t = _norm(_content(m))
        if t:
            return t[:cap]
    return ""


# ---------- 干预文案 ----------
def _gate(kind: str, repeat: int) -> str:
    if kind == "reasoning-flood":
        why = ("你最近几轮把篇幅都花在思考上，几乎没有给出可见的正文结果。"
               "从现在起停止长篇推敲，直接把结论和已完成的部分写出来。")
    elif kind == "same-tool":
        why = ("你已经连续 %d 次用相同参数调用同一个工具，结果不会变化。立即停止重试。" % repeat)
    else:
        why = ("你已经连续 %d 次输出几乎相同的内容，任务没有实质进展，别再复述。" % repeat)
    return (GATE_MARK + " " + why + "\n"
            "现在只做三件事：\n"
            "1) 直接给出当前能交付的结论/结果（哪怕只是部分）；\n"
            "2) 说明卡在哪一步、为什么；\n"
            "3) 列出至少一个与刚才完全不同的做法，或指出需要用户补充什么。\n"
            "不要再重复之前的内容，也不要再长时间思考而不输出。\n")


def _append_or_insert(msgs: list, text: str) -> None:
    if msgs and msgs[0].get("role") == "system" and not isinstance(msgs[0].get("content"), list):
        msgs[0] = dict(msgs[0], content=_content(msgs[0]) + text)
    else:
        msgs.insert(0, {"role": "system", "content": text.strip()})


def _append_turn(msgs: list, text: str) -> None:
    """把干预作为一条 user 消息追加到末尾。

    但对话若正以 assistant 结尾（客户端 prefill / 续写请求），追加 user 消息会改变语义，
    且 llama.cpp 会直接 400（"Cannot have 2 or more assistant messages at the end"）。
    这种情况改为注入 system 提示，尾部保持原样。
    """
    if msgs and msgs[-1].get("role") == "assistant":
        _append_or_insert(msgs, "\n\n" + text.strip() + "\n")
        return
    msgs.append({"role": "user", "content": text})


def _inject_rules(msgs: list, goal_only: bool = False) -> bool:
    """注入预防规则。goal_only=True 时只贴目标锚（llama 已有 loop_guard 规则时用，
    避免两套规则打架）。两种模式都幂等。"""
    joined = "\n".join(_content(m) for m in msgs if m.get("role") == "system")
    task = _first_task(msgs)
    if goal_only:
        if not task or GOAL_MARK in joined:
            return False
        _append_or_insert(msgs, "\n\n" + GOAL_MARK + "：本轮任务——" + task + "\n每轮都要推进它，别绕开。\n")
        return True
    if RULES_MARK in joined:
        return False
    rules = GUARDRAIL_RULES if not task else (
        GUARDRAIL_RULES.rstrip() + "\n" + GOAL_MARK + "：" + task + "\n")
    _append_or_insert(msgs, rules)
    return True


# ---------- 粘性关思考 ----------
# 命中一次后，接下来若干轮即使没再命中也不允许思考。key = model 名。
_STICKY = {}


def _sticky_take(model: str) -> int:
    """取出并递减剩余粘性轮数。"""
    left = int(_STICKY.get(model, 0) or 0)
    if left > 0:
        _STICKY[model] = left - 1
    return left


def _sticky_set(model: str, turns: int) -> None:
    if turns > 0:
        _STICKY[model] = max(int(_STICKY.get(model, 0) or 0), int(turns))


def _sticky_clear(model: str) -> None:
    _STICKY.pop(model, None)


def run_guardrails(body: dict, path: str, cfg: dict, log=None, think_off=None):
    """主入口。返回 (body, info)。本函数不抛异常（调用方无需 try）。"""
    log = log or (lambda _m: None)
    try:
        g = ((cfg or {}).get("proxy", {}) or {}).get("guardrails", {}) or {}
        if not g.get("enabled") or not path.startswith(CHAT_PATHS):
            return body, None
        msgs = body.get("messages")
        if not msgs:
            # /v1/completions 用 prompt 而非 messages：护栏只覆盖 chat 形态，其余放行
            return body, None

        changed = False
        info = {"kind": "rules", "injected": False, "hit": None}

        # ① 预防规则：只给多轮任务注入（至少 1 条 assistant 历史），单轮零打扰
        if g.get("inject_rules", True):
            prior = sum(1 for m in msgs if m.get("role") == "assistant")
            if prior >= max(1, int(g.get("min_prior_assistant", 1))):
                # llama 已有自己的 loop_guard 规则 → 只贴目标锚，避免两套防重复规则打架
                if _inject_rules(msgs, goal_only=not g.get("detect_repeat", False)):
                    changed = True
                    info["injected"] = True

        # ② 检测异常
        hit = None
        if g.get("detect_repeat", False):
            hit = _repeat_state(msgs, int(g.get("repeat_detect_after", 2)),
                                int(g.get("text_repeat_min_chars", 80)),
                                float(g.get("text_repeat_similarity", 0.90)))
            if hit:
                info["kind"] = hit[0]
                info["repeat"] = hit[1]
        if not hit and g.get("detect_reasoning_flood", True):
            hit = _flood_state(msgs, int(g.get("flood_min_chars", 400)),
                               float(g.get("flood_ratio", 3.0)))
            if hit:
                info["kind"] = hit[0]
                info["repeat"] = hit[1]

        # ③ 干预：硬纠正 + 目标重锚 + 关思考（关思考带粘性）
        model_key = str(body.get("model") or "?")
        if hit:
            tail_text = "\n".join(_content(m) for m in msgs[-3:])
            if GATE_MARK not in tail_text:
                _append_turn(msgs, _gate(hit[0], hit[1]))
                changed = True
            if g.get("reinject_goal", True):
                task = _first_task(msgs[:-1])  # 别把刚插的纠正消息当任务
                if task:
                    reminder = GOAL_MARK + "：最初任务是——" + task + "\n请先交付结果，再谈其他。"
                    if reminder not in "\n".join(_content(m) for m in msgs[-4:]):
                        _append_turn(msgs, reminder)
                        changed = True
            info["hit"] = hit[0]
            log("护栏命中[%s]：%s，已插入纠正" % (model_key, hit[0]))
            # 命中即续期粘性：接下来若干轮强制保持不思考
            _sticky_set(model_key, int(g.get("sticky_think_off_turns", 3)))

        # 关思考：命中当轮 + 粘性余量轮都要关
        want_off = hit is not None or _sticky_take(model_key) > 0
        if want_off and callable(think_off):
            try:
                if think_off(body):
                    changed = True
                    info["thinking_off"] = True
                    if hit:
                        log("护栏命中[%s]：本次转发关闭思考" % model_key)
            except Exception as exc:  # noqa: BLE001
                log("护栏：关闭思考失败 %s" % exc)

        # 连续很长时间没有任何命中 → 清掉粘性，恢复正常思考
        if not hit and not want_off:
            _sticky_clear(model_key)

        if not changed:
            return body, None
        return body, info
    except Exception as exc:  # noqa: BLE001  —— 护栏绝不能挡住正常请求
        log("护栏异常，原样放行：%s %s" % (type(exc).__name__, exc))
        return body, None
