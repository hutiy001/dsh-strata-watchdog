# -*- coding: utf-8 -*-
"""compact_blocks.py — 不可变历史块折叠（llama / strata 守夜人共用，2026-11-27）。

为什么（对齐 DSH/billion-context 的块模型）：
旧实现把中段历史滚成**一份可变摘要**并并进第一条 system 的尾部。摘要每轮变长、
marker 每轮换计数，转发体的前缀每轮都在 head[0] 之后发散——llama.cpp 前缀缓存
中段改写场景实测复用只有 4.3%（同 prompt 99.9%），压缩触发后每轮近乎全量重 prefill。

本模块的做法：
1. **块模型**：被折叠的历史段拆成一条条**冻结的历史块**（user 角色，写定后字节永不
   改）；后续轮次只在块序列**尾部追加**新块。wire 前缀 append-only，首折之后各轮的
   发散点被推到很靠后的原文窗口处，前缀缓存能吃满。
2. **回合原子**：折叠边界不撕开 assistant(tool_calls)+tool 结果簇（P3）。
3. **全折策略**：触发一次就把折叠区尽量折到底（帽：max_blocks_per_call /
   block_time_budget_sec / 单段 block_max_chunk_tokens），wire 收敛为
   head+锚点+块链+最近几条；只剩碎料（< block_min_tokens/2）且已放得下才留原文到下批。
4. **摘要失败**：产出**确定性骨架临时块**——不写链、每轮确定性重算（字节同样稳定），
   下一轮摘要器（含 summary_cache）仍会重试这段，成功后才转正。

模块不依赖任何一个 watchdog 的内部：文本提取 / 摘要调用 / 骨架兜底等全部由宿主
通过 H 字典注入，两边各自保持自己的称量与摘要原语（llama 带 tools schema 账，
strata 带图片记账）。缓存链写宿主指定的 JSON 文件（各自 LOGS_DIR，互不干扰）。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

_LOCK = threading.Lock()
CHAIN_MAX = 24          # 同时记住的会话链条数（超限按 ts 淘汰最旧）


def _tool_text_generic(m: dict) -> str:
    """assistant.tool_calls 的通用文本化（宿主没提供 tool_text 时用）。"""
    calls = m.get("tool_calls")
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
            except Exception:
                args = str(args or "")
        parts.append("%s%s" % (name, args))
    return " ".join(parts)


def _sig(role: str, text: str, tool: str) -> str:
    h = hashlib.sha1()
    h.update((role or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((text or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((tool or "").encode("utf-8"))
    return h.hexdigest()


def msg_sig(m: dict, H: dict) -> str:
    tt = H.get("tool_text") or _tool_text_generic
    return _sig(str(m.get("role") or ""), H["full_text"](m) or "", tt(m) or "")


def _disp(m: dict, H: dict) -> str:
    """摘要 transcript 里一条消息的可读文本：正文为空但有 tool_calls 时退化为工具行。"""
    t = (H["full_text"](m) or "").strip()
    if not t and m.get("tool_calls"):
        tt = (H.get("tool_text") or _tool_text_generic)(m)
        t = "（调用工具）" + (tt or "")
    return t


def _chain_key(model: str, sigs: list) -> str:
    """会话链指纹：模型 + 折叠区最前几条消息的签名。
    客户端每轮重发完整历史 → 前几条不变 ⇒ 链认得出来。"""
    h = hashlib.sha1()
    h.update((model or "").encode("utf-8"))
    h.update(b"\x00")
    for s in sigs[:3]:
        h.update(s.encode("ascii"))
        h.update(b",")
    return h.hexdigest()


# —— 块消息模板（固定文字，块自身字节冻结 ⇒ 这些都在稳定前缀里）——
PREAMBLE = (
    "[上下文自动压缩·历史块] 下面几条 user 消息不是用户本人发言，是代理把较早历史"
    "自动转换出的交接摘要块，每条以【历史块 B__】开头；靠前的块覆盖更早的历史，"
    "合起来是一份连续交接文档。请据此理解已完成的工作与约束继续干活；"
    "需要精确细节（原文措辞、完整报错、被截断的文件内容）时明确说出来，由宿主找回。"
)


def _block_header(bid: int, n: int) -> str:
    return "【历史块 B%02d · 折叠 %d 条】" % (bid, n)


def _block_msg(idx: int, block: dict) -> dict:
    text = str(block.get("text") or "").strip()
    head = _block_header(int(block.get("bid") or (idx + 1)), int(block.get("n") or 0))
    content = (PREAMBLE + "\n\n" + head + "\n" + text) if idx == 0 else (head + "\n" + text)
    return {"role": "user", "content": content}


def _default_skeleton(msgs: list, H: dict) -> str:
    """宿主没给 skeleton 时的确定性骨架：每条一行，工具调用带名字。"""
    lines = []
    for m in msgs:
        role = m.get("role")
        text = (H["full_text"](m) or "").strip().replace("\n", " ")
        if not text and _tool_text_generic(m):
            lines.append("  · %s 调用: %s" % (role, H["clip"](_tool_text_generic(m)[:400], 60)))
            continue
        if not text:
            continue
        lines.append("  · %s: %s" % (role, H["clip"](text[:300], 60)))
    return "\n".join(lines)


def _load_chains(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("chains"), dict):
            return data
    except Exception:
        pass
    return {"v": 2, "chains": {}}


def _save_chains(path: str, store: dict) -> None:
    try:
        chains = store.get("chains") or {}
        if len(chains) > CHAIN_MAX:
            items = sorted(chains.items(),
                           key=lambda kv: (kv[1].get("ts") or "",), reverse=True)
            chains = dict(items[:CHAIN_MAX])
            store["chains"] = chains
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, ensure_ascii=False)
        import os as _os
        _os.replace(tmp, path)
    except Exception:
        pass


def fold(msgs: list, *, model: str, ac: dict, budget: int, line: float,
         body: dict, H: dict) -> tuple:
    """把 msgs 的较早历史折叠成块序列。

    返回 (新消息列表, info) —— 无事可做时返回 (None, None)。
    info: {method, dropped, n_blocks, covered, folded_new, stable_prefix_tokens, after_tokens}
    H 必含: full_text(m), clip(text,n), approx(text), token_est(msgs), summarize(transcript)->(txt,method),
            chain_path(str)；可选: tool_text(m), skeleton(msgs)->str, note(str), head_systems(int),
            archive_path(str), images_dir(str)  ← P1 原文归档：每次成功提交块后把该段原文落 JSONL
    """
    note = H.get("note") or (lambda _m: None)
    head_n = int(ac.get("head_systems", 2))
    anchor_max = int(ac.get("anchor_max_tokens", 2000))
    keep_recent = int(ac.get("keep_recent_messages", 4))
    min_seg = int(ac.get("block_min_tokens", 1500))

    n = len(msgs)
    if n < keep_recent + 4:
        return None, None

    # ── head：开头的 system（外置契约 + 客户端原始 system），原样保留
    i = 0
    head = []
    while i < n and msgs[i].get("role") == "system" and len(head) < head_n:
        head.append(msgs[i])
        i += 1

    # ── 原文保留窗口的起点：最后 keep_recent 条 + 当前消息；
    #    向左回退到回合边界（P3：不拆散 assistant+tool 簇，不留孤儿 tool 结果）
    cut_tail = n - keep_recent - 1
    if cut_tail <= i:
        return None, None
    while cut_tail > i + 1:
        prev = msgs[cut_tail - 1]
        if (prev.get("role") == "tool"
                or (prev.get("role") == "assistant" and prev.get("tool_calls"))
                or msgs[cut_tail].get("role") == "tool"):
            cut_tail -= 1
        else:
            break

    # ── 任务锚点：head 之后第一条非空 user，永远原文保留（不进折叠区）
    a_idx = None
    for j in range(i, cut_tail):
        if msgs[j].get("role") == "user" and (H["full_text"](msgs[j]) or "").strip():
            a_idx = j
            break
    anchor = None
    if a_idx is not None:
        anchor = {"role": "user",
                  "content": H["clip"](H["full_text"](msgs[a_idx]), anchor_max)}

    foldable = [msgs[j] for j in range(i, cut_tail) if j != a_idx]
    if not foldable:
        return None, None
    sigs = [msg_sig(m, H) for m in foldable]

    # ── 找回本会话已提交的历史块链
    chain_path = H["chain_path"]
    with _LOCK:
        store = _load_chains(chain_path)
    key = _chain_key(model, sigs)
    blocks = []
    covered = 0
    ch = (store.get("chains") or {}).get(key)
    if isinstance(ch, dict):
        # 逐块重放：只认「签名逐条对上」的前缀块。客户端中途编辑了某条历史 → 从那块
        # 起整段作废重折；回合边界回滚导致折叠区短暂变短 → 只是尾部对不上，
        # 前面的冻结块照常复用（发散点仍尽量靠后）。
        valid, k = [], 0
        for b in ch.get("blocks") or []:
            bs = b.get("sigs") or []
            if k + len(bs) > len(sigs) or sigs[k:k + len(bs)] != bs:
                break
            valid.append(b)
            k += len(bs)
        if valid:
            blocks = valid
            covered = k
            if k < len(ch.get("blocks") or []):
                note("[blocks] 尾部 %d 个块对不上当前历史，暂回退为原文待下轮重折"
                     % (len(ch.get("blocks") or []) - k))
        elif ch.get("blocks"):
            note("[blocks] 链校验失败（历史被编辑/客户端改了前缀），本会话重新折叠")

    # ── P5 块摘要总量帽：摘要本体无限长大反噬预算 → 超限蒸馏最老的一批块。
    # 蒸馏会改写块链前缀（老块合并），所以只在总量真超帽时做，且只做一次/请求。
    dist_info = {"distilled": 0}
    cap_ratio = float(ac.get("block_summary_cap_ratio", 0.15))
    cap = int(line * cap_ratio) if line else 0
    if ac.get("block_distill_enabled", True) and blocks and cap > 0:
        total = sum(H["approx"](str(b.get("text") or "")) for b in blocks)
        if total > cap:
            try:
                from compact_gate import distill
                distilled, dist_info = distill(
                    blocks, approx=lambda t: H["approx"](str(t)), cap=cap,
                    sections=H.get("sections"),
                    max_chars=int(ac.get("gate_extractive_max_chars", 4000)))
                if dist_info.get("distilled"):
                    blocks = distilled
                    store.setdefault("chains", {})[key] = {
                        "model": model, "blocks": blocks,
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
                    with _LOCK:
                        _save_chains(chain_path, store)
                    note("[distill] 块摘要 %d→%d tok 超帽(%d)，蒸馏最老 %d 块为一块"
                         % (total, dist_info.get("after") or 0, cap,
                            dist_info["distilled"]))
            except Exception as exc:
                note("[distill] 蒸馏异常（跳过）：%s %s" % (type(exc).__name__, exc))

    def assemble(cut: int, extra: dict | None = None) -> list:
        bm = list(blocks) + ([extra] if extra else [])
        out = list(head)
        if anchor is not None:
            out.append(anchor)
        for idx, b in enumerate(bm):
            out.append(_block_msg(idx, b))
        out.extend(foldable[cut:])
        out.extend(msgs[cut_tail:])
        return out

    # ── 折叠循环（全折策略）：一旦触发，尽量把折叠区**全部**变成冻结块，
    #    而不是只折到放得下。线上形态随之收敛为 head+锚点+块链+最近几条，
    #    后续请求要么整链复用（字节级前缀 100%），要么只在块链尾部追加一块，
    #    发散点被推到很靠后 —— 这正是 llama.cpp 前缀缓存吃满的关键。
    #    帽：单次调用最多 max_blocks 块 / t_budget 秒 / 单段输入 max_chunk。
    #    迟滞：剩料太小（<min_seg/2）且已放得下就留给下批一起折，不为碎料单调模型。
    min_seg = int(ac.get("block_min_tokens", 1500))
    max_chunk = int(ac.get("block_max_chunk_tokens", 6000))

    def _rem_tokens(j: int) -> int:
        s = 0
        for m in foldable[j:]:
            s += H["approx"](H["full_text"](m)) + 6
        return s

    # max_blocks 默认**按待折料量自适应**而不是写死 10，也不能按触发线 line 算：
    # line 只是「超过就该压了」的门槛，真正的折叠区可能远大于它——线上实测 ctx 65536
    # 一次触发就带进 116k token（客户端一次性重发全量历史），line(57139)/6000+2=11 块
    # 只够折 6.6 万 token，首轮必然 partial=True，要第二轮再追一块才干净，同历史重发的
    # reuse 也就第一次拿不到。所以按 `_rem_tokens(0)`（折叠区实际料量）算块数。
    _fold_tokens = _rem_tokens(0)
    _auto_blocks = max(10, int(max(line, _fold_tokens) / max(1, max_chunk)) + 2)
    max_blocks = int(ac.get("max_blocks_per_call") or _auto_blocks)
    # 时间帽同理自适应：块数多了，单次摘要耗时也跟着线性涨（strata 实测 ~17s/块），
    # 写死 300s 会在 ctx 131072 上正好卡在第 18 块左右中断 → 又变成 partial。
    # 代理侧 relay_timeout_sec 是 3600，这里留足余量但不无限。
    t_budget = float(ac.get("block_time_budget_sec") or min(1800, max(300, max_blocks * 45)))
    t0 = time.time()

    cut = covered
    tmp_block = None
    methods = []

    def _over_line():
        return H["token_est"](assemble(cut)) > line

    while cut < len(foldable) and (len(methods) < max_blocks or not methods) \
            and (time.time() - t0) < t_budget:
        rem = _rem_tokens(cut)
        if rem < min_seg // 2 and not _over_line():
            break   # 只剩碎料且已放得下：并入下一批再折
        target = rem if rem <= min_seg * 2 else max_chunk
        cut2, acc = cut, 0
        while cut2 < len(foldable) and acc < target:
            acc += H["approx"](H["full_text"](foldable[cut2])) + 6
            cut2 += 1
        # 段边界同样要对齐回合：切点若落在 assistant(tool_calls) 与它的 tool 结果之间，
        # 折叠后保留区就会以一条「孤儿 tool」开头，Qwen/Gemma 模板直接 500。
        # 段内多出几条 tool 只是摘要里多几行，没有副作用，所以一律向后并入。
        while cut2 < len(foldable) and foldable[cut2].get("role") == "tool":
            cut2 += 1
        seg = foldable[cut:cut2]
        if not seg:
            break
        cut = cut2
        parts = []
        if anchor is not None:
            parts.append("user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：%s"
                         % anchor["content"])
        if blocks:
            parts.append("下面是紧邻本段之前的历史块交接（只作背景，不要重复）：\n%s"
                         % H["clip"](str(blocks[-1].get("text") or ""),
                                     max(500, int(budget * 0.15))))
        parts.append("现在要为**新增的这一段**历史写交接摘要（只写这一段新增的内容）：")
        for m in seg:
            parts.append("%s: %s" % (m.get("role"), _disp(m, H)))
        # 输入上限统一由 summary_input_max_tokens 兜底（两侧同口径）：
        # strata 冷盘 prefill 慢，budget*0.6 在 ctx 131072 上约 7 万 token，
        # 实测摘要要 133.6 s 逼近 summary_timeout_sec=180；压到 6 万约 70 s。
        _in_cap = int(ac.get("summary_input_max_tokens") or 0)
        _in_budget = int(budget * 0.6)
        transcript = H["clip"]("\n".join(parts),
                               min(_in_budget, _in_cap) if _in_cap > 0 else _in_budget)
        text, m = H["summarize"](transcript)
        # ── P5 结构门禁：缺段补齐（已有段逐字节保留），空摘要转抽取式兜底。
        # 默认开启；ac.summary_gate_enabled=false 可关（老宿主/对比实验）。
        if ac.get("summary_gate_enabled", True):
            try:
                from compact_gate import gate_summarize
                text, m = gate_summarize(
                    text, m, transcript,
                    sections=H.get("sections"),
                    max_chars=int(ac.get("gate_extractive_max_chars", 4000)))
            except Exception as exc:
                note("[gate] 摘要门禁异常（原样采用）：%s %s" % (type(exc).__name__, exc))
        if text:
            newb = {"bid": len(blocks) + 1, "n": len(seg),
                    "sigs": sigs[cut - len(seg):cut], "text": text.strip(),
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            blocks.append(newb)
            store.setdefault("chains", {})[key] = {
                "model": model, "blocks": blocks, "ts": newb["ts"]}
            with _LOCK:
                _save_chains(chain_path, store)
            # ── P1：原文归档（摘要有损，归档才是「不丢记忆」的账本）。
            # 归档失败绝不影响块链提交；缺 archive_path 时静默跳过（兼容老宿主）。
            if H.get("archive_path"):
                try:
                    from compact_archive import archive_segment
                    archive_segment(H["archive_path"], H.get("images_dir") or "",
                                    model=model, chain_key=key, bid=newb["bid"],
                                    sigs=newb["sigs"], seg=seg, note=note)
                except Exception as exc:
                    note("[archive] 原文归档异常（块链不受影响）：%s %s"
                         % (type(exc).__name__, exc))
            methods.append("block" + ("+" + m if m and m not in ("summarize", "cache") else ""))
        else:
            sk = (H.get("skeleton") or (lambda ms: _default_skeleton(ms, H)))(seg)
            tmp_block = {"bid": len(blocks) + 1, "n": len(seg), "sigs": [],
                         "text": (sk or "（较早 %d 条已移除，摘要器没写成，细节需宿主找回）"
                                  % len(seg)) +
                                 "\n（临时骨架块：原文仍留存宿主归档，摘要器稍后会自动重试转正）",
                         "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            methods.append("skeleton")
            break   # 摘要器没写成，别再往下折了，下一请求重试这段

    out = assemble(cut, tmp_block)
    stable = 0
    for m0 in head:
        stable += H["approx"](H["full_text"](m0)) + 6
    if anchor is not None:
        stable += H["approx"](anchor["content"]) + 6
    for idx, b in enumerate(list(blocks) + ([tmp_block] if tmp_block else [])):
        stable += H["approx"](_block_msg(idx, b)["content"]) + 6

    info = {"method": "+".join(methods) if methods else "reuse", "dropped": cut,
            "n_blocks": len(blocks) + (1 if tmp_block else 0),
            "covered": covered, "folded_new": (cut - covered),
            "distilled": dist_info.get("distilled", 0),
            # partial 的语义是「折叠区还有**够折**的料没折完，下次请求得接着折」，
            # 不是「折叠区一条不剩」。剩下那点碎料（<min_seg/2）是迟滞设计故意留的，
            # 2026-11-27 strata 在线实测里它让 partial 永远为 True，把真正的
            # 「没折干净」淹没了 —— 所以碎料不算 partial。
            "partial": _over_line() or (cut < len(foldable)
                                        and _rem_tokens(cut) >= min_seg // 2),
            "stable_prefix_tokens": stable}
    return out, info
