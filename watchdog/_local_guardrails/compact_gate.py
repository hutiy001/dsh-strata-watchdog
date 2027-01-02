# -*- coding: utf-8 -*-
"""compact_gate.py — 摘要结构门禁 + 块摘要蒸馏（V1 缺失件，V2.1 补齐）。

为什么补这个文件
----------------
V1 `watchdog/_local_guardrails/compact_blocks.py` 在两处**动态 import**本模块：

- `compact_blocks.py:249` → `from compact_gate import distill`
  （块摘要总量超帽时，把最老的一批块蒸馏成一块）
- `compact_blocks.py:356` → `from compact_gate import gate_summarize`
  （摘要六段交接文档的结构门禁）

但 `compact_gate.py` 从未随仓交付 ⇒ **独立部署时这两条路径静默降级**：
`compact_blocks.py` 把 import 异常 catch 掉只记一行日志（"[distill] 蒸馏异常（跳过）"
/ "[gate] 摘要门禁异常（原样采用）"），于是「蒸馏」与「结构门禁」形同不存在，
外部看起来一切正常。本模块补齐该缺件，行为对齐 V2 内置实现
`watchdog/context/blocks.py:distill_blocks`（V1 `compact_gate.distill` 的 V2 内置版），
差别只有一处：输入输出用 **dict**（V1 的块就是 dict）。

设计原则（与 `watchdog/context/quality.py` 同口径）
--------------------------------------------------
1. **确定性检查为基础**：只做可判定的结构 / 顺序 / 长度 / 数值检查，不调模型、不猜语义。
2. **绝不抛异常**：门禁自己出错也只降级记录。调用点把异常当降级处理，
   但门禁必须能正常返回 —— 否则「异常」会掩盖「门禁判定失败」这个真实原因。
3. **数值只记 warning**：原文有、摘要没有的数字，可能是被改写/换算的，
   语义判定需要模型（违反「确定性为基础」），所以不判失败。
4. **不臆造内容**：修复只做搬移 / 补标题 / 截断；实在修不出内容时，
   退到**抽取式兜底骨架**（从 transcript 逐条抽消息），同样不编造语义。
5. **不破坏 V1 既有语义**：摘要**为空**时门禁**不**替它编一份六段文档 ——
   V1 对「摘要器没写成」有专门的处理（`compact_blocks.py` 的临时骨架块 + 下轮重试），
   门禁若把空摘要改写成六段空壳，会把失败伪装成成功、永久丢掉重试机会。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

#: 六段交接文档标题（顺序必须与 prompt 一致；与 `watchdog_service.COMPACT_SECTIONS` 同口径）
DEFAULT_SECTIONS: Tuple[str, ...] = ("任务目标", "未了请求", "硬约束", "已完成", "当前进度", "下一步")

#: 蒸馏合并块的标题（与 `watchdog/context/blocks.py:distill_blocks` 同文案）
MERGE_TITLE = "【早期历史合并】"

#: 数值抽取（只用于 warning，不判失败）
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")

#: transcript 里一条消息行的形态：`role: 正文` / `role（说明）：正文`
_MSG_RE = re.compile(r"^(user|assistant|system|tool)\s*(?:[（(][^）)]*[）)]\s*)?[:：]\s*(.*)$")

#: 兜底骨架里每条消息预览的字符上限
_SKELETON_CLIP = 300

__all__ = ["DEFAULT_SECTIONS", "MERGE_TITLE", "distill", "gate_summarize"]


# ---------------------------------------------------------------- 工具

def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _block_text(block: Any) -> str:
    if isinstance(block, dict):
        return str(block.get("text") or "")
    return str(block or "")


def _marker(title: str) -> str:
    return "【%s】" % title


def _is_heading(line: str, titles: Sequence[str]) -> bool:
    """该行是不是六段标题行（用于蒸馏时保住结构锚点）。"""
    stripped = (line or "").strip()
    for title in titles:
        if stripped.startswith(_marker(title)):
            return True
    return False


# ---------------------------------------------------------------- 蒸馏

def distill(blocks: Any, approx: Callable[[str], int], cap: Any,
            sections: Optional[Sequence[str]], max_chars: Any) -> Tuple[List[dict], dict]:
    """块摘要总量超帽时，把最老的一批块**确定性**蒸馏成一块。

    签名与返回形状由 V1 `compact_blocks.py` 的动态 import 约定，**不可改**：

    - `blocks`   : list[dict]，每个块至少含 `bid`(int) / `n`(int) / `sigs`(list) /
                   `text`(str) / `ts`；**返回的块也必须是 dict**（不是 dataclass）。
    - `approx`   : 可调用对象 `approx(text) -> int`（宿主自己的 token 估算）。
    - `cap`      : int，总 token 帽。
    - `sections` : 段落标题序列（如 `("任务目标","未了请求","硬约束","已完成","当前进度","下一步")`），
                   可为 None（None ⇒ 不保留结构锚点，只按前 3 行抽取）。
    - `max_chars`: int，单块文本字符上限（对**新生成的合并块**生效）。

    返回 `(distilled_blocks, dist_info)`；`dist_info` 至少含：

    - `distilled` : 被合并掉的块数（k 个来源块合成 1 块 ⇒ k-1）。
    - `after`     : 合并后的总 token 量。

    语义与 `watchdog/context/blocks.py:distill_blocks`（V1 `compact_gate.distill`
    的 V2 内置版）一致：

    1. 总量未超帽 ⇒ **原样返回**（`distilled=0`，块内容一个字都不改）；
    2. 超帽 ⇒ 把最老的一批块合并成一块，标题 `【早期历史合并】`，
       每个来源块保留**首行 + 后续 2 行**（结构锚点行额外保留）；
    3. 合并块的 `bid` 沿用最老块的 `bid`，`n` 为各来源块 `n` 之和，
       `sigs` 为各来源块 `sigs` 依次拼接（⇒ 链重放仍能逐条对上签名）；
    4. **确定性**：同样输入必得同样输出；不调模型。

    与 V2 内置版的一处刻意偏差：V2 会把幸存块的 `bid` 重排成连续号
    （`blocks.py:201`），本模块**保留幸存块原 `bid`**。理由：V1 的归档账本
    `compact_archive.jsonl` 用的是**块号**（`"block": "B%02d" % bid`）而不是
    V2 的 `archive_ids`；模型的召回哨兵 `【RECALL block=B03】` 也是按块号找原文。
    块号一旦被重排，链里的 B03 与归档里的 B03 就会指向**不同的块** ⇒
    运行时召回会注入错块的原文（比「块号重复」严重得多）。
    已知代价：V1 冻结面 `compact_blocks.py` 用 `bid = len(blocks) + 1` 给新块编号，
    蒸馏后链变短 ⇒ 新块号可能与幸存块的原号撞号（两个 B05）。
    撞号的影响面被刻意限制在「展示与归档分组」：链完整性校验走 `sigs`（不看 bid），
    召回命中两条也只是多注入一段原文，不会取错块。
    """
    items = list(blocks or [])
    titles = [str(t).strip() for t in (sections or ()) if str(t or "").strip()]
    cap_i = _as_int(cap)
    limit = _as_int(max_chars)

    def _tokens(text: str) -> int:
        try:
            return _as_int(approx(text))
        except Exception:
            return 0

    before = sum(_tokens(_block_text(b)) for b in items)
    info: Dict[str, Any] = {"distilled": 0, "after": before, "before": before,
                             "merged": 0, "n_blocks": len(items), "cap": cap_i,
                             "truncated": False}
    if len(items) < 2 or cap_i <= 0 or before <= cap_i:
        return items, info                      # 未超帽 ⇒ 原样返回

    # ── 选合并范围：取「最小的前缀，使 源 token×0.6 ≤ 帽」的块数
    #    （0.6 是抽取式合并后的粗略压缩比，与 V2 内置版同口径）
    merge_count = 1
    for count in range(2, len(items)):
        candidate = int(sum(_tokens(_block_text(b)) for b in items[:count]) * 0.6)
        if candidate <= cap_i:
            merge_count = count
            break
        merge_count = count
    if merge_count < 2:
        # 合并一块 = 没合并（V2 内置版在「只有两块」时的退化分支）。
        # 此时原样返回而不是「改写单块却报 distilled=0」——
        # 保证「distilled == 0 ⇒ 块内容一字未改」这条契约恒成立。
        return items, info

    sources = items[:merge_count]
    rest = items[merge_count:]

    # ── 合并正文：每个来源块保留首行 + 后续 2 行（另加结构锚点行）
    lines: List[str] = []
    for block in sources:
        body = [ln for ln in _block_text(block).splitlines() if ln.strip()]
        if not body:
            continue
        kept: List[str] = []
        for index, line in enumerate(body):
            if index < 3 or _is_heading(line, titles):
                kept.append(line.strip())
        if not kept:
            continue
        bid = _as_int(block.get("bid"), 1) if isinstance(block, dict) else 1
        count = _as_int(block.get("n")) if isinstance(block, dict) else 0
        lines.append("- B%02d（%d 条）%s" % (bid, count, kept[0]))
        for extra in kept[1:]:
            lines.append("  %s" % extra)

    text = MERGE_TITLE + "\n" + "\n".join(lines)
    truncated = False
    if limit > 0 and len(text) > limit:
        text = text[:limit]                    # 单块文本上限：从尾部截断
        truncated = True

    head = sources[0] if isinstance(sources[0], dict) else {}
    merged: Dict[str, Any] = dict(head)
    merged["bid"] = _as_int(head.get("bid"), 1)
    merged["n"] = sum(_as_int(b.get("n")) for b in sources if isinstance(b, dict))
    merged["sigs"] = [s for b in sources if isinstance(b, dict)
                      for s in (b.get("sigs") or [])]
    merged["text"] = text
    merged["ts"] = str(head.get("ts") or "")

    new_blocks = [merged] + list(rest)
    after = sum(_tokens(_block_text(b)) for b in new_blocks)
    info.update({"distilled": merge_count - 1, "after": after, "merged": merge_count,
                 "n_blocks": len(new_blocks), "truncated": truncated})
    return new_blocks, info


# ---------------------------------------------------------------- 门禁

def _all_markers(text: str, titles: Sequence[str]) -> List[Tuple[int, str, int]]:
    """找出正文里所有六段标题出现位置：(pos, title, 标题长度)。"""
    marks: List[Tuple[int, str, int]] = []
    for title in titles:
        marker = _marker(title)
        start = 0
        while True:
            idx = text.find(marker, start)
            if idx < 0:
                break
            marks.append((idx, title, len(marker)))
            start = idx + len(marker)
    marks.sort()
    return marks


def _missing_numbers(summary: str, source: str) -> List[str]:
    """原文里出现、摘要里没有的数值（只作 warning 依据）。"""
    if not source:
        return []
    have = set(_NUMBER_RE.findall(summary or ""))
    missing: List[str] = []
    for number in _NUMBER_RE.findall(source):
        if number not in have and number not in missing:
            missing.append(number)
            if len(missing) >= 50:
                break
    return missing


def _extract_message_lines(transcript: str) -> List[Tuple[str, str]]:
    """从 transcript 里逐条抽消息：(role, 正文)。抽不到就退成「每行一条」泛化摘录。"""
    out: List[Tuple[str, str]] = []
    for raw in str(transcript or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _MSG_RE.match(line)
        if match:
            content = match.group(2).strip()
            if content:
                out.append((match.group(1), content))
    if out:
        return out
    for raw in str(transcript or "").splitlines():
        line = raw.strip()
        if line:
            out.append(("?", line[:_SKELETON_CLIP]))
    return out


def _skeleton_segments(transcript: str, titles: Sequence[str],
                       original: str = "") -> List[List[str]]:
    """确定性兜底骨架：从 transcript 逐条抽消息，每条一行，落到六段里。

    落位规则（确定性，无语义判断）：

    - 第一条 user → 【任务目标】；其余 user → 【未了请求】，且最后一条 user
      另抄一份到【下一步】（逐字照抄，不改写）；
    - system → 【硬约束】（system prompt 多为硬性约束）；
    - assistant / tool → 【已完成】，其中最后一条 assistant 另抄到【当前进度】。

    返回 `[head, body]` 形态的分段列表（与 `_assemble` 对口）。
    原摘要正文（若有）照录在开头，避免「降级 = 丢内容」。
    """
    lines = _extract_message_lines(transcript)
    buckets: List[List[str]] = [[] for _ in titles]

    def _put(index: int, role: str, content: str) -> None:
        if 0 <= index < len(buckets):
            buckets[index].append("· %s: %s" % (role, content[:_SKELETON_CLIP]))

    i_task, i_pending, i_constraint, i_done, i_progress, i_next = range(6)
    first_user = True
    users: List[Tuple[str, str]] = []
    assistants: List[Tuple[str, str]] = []
    for role, content in lines:
        if role == "user":
            if first_user:
                first_user = False
                _put(i_task, role, content)
            else:
                users.append((role, content))
                _put(i_pending, role, content)
        elif role == "system":
            _put(i_constraint, role, content)
        elif role == "tool":
            _put(i_done, role, content)
        else:
            assistants.append((role, content))
            _put(i_done, role, content)
    if assistants:
        _put(i_progress, assistants[-1][0], assistants[-1][1])
    if users:
        _put(i_next, users[-1][0], users[-1][1])

    preamble = ("（门禁兜底骨架：以下为原文逐条摘录，段落归位未判定，"
                "语义需人工/模型补全）")
    if str(original or "").strip():
        preamble += "\n（原摘要不含六段标题，原文照录：%s）" % str(original).strip()
    segments: List[List[str]] = [[preamble, ""]]
    for index, title in enumerate(titles):
        body = buckets[index] if index < len(buckets) else []
        segments.append([_marker(title), "\n".join(body) if body else "（无）"])
    return segments


def _assemble(segments: List[List[str]], limit: int) -> Tuple[str, bool]:
    """拼装分段；超长时**从尾部截断**（六段标题不截断）。

    segments 每项是 `[head, body]`：head 是标题行（可为空），body 是正文。
    """
    def build() -> str:
        parts: List[str] = []
        for head, body in segments:
            if head:
                text = head + ("\n" + body if body else "")
            else:
                text = body
            if text:
                parts.append(text)
        return "\n\n".join(parts)

    out = build()
    if limit <= 0 or len(out) <= limit:
        return out, False
    for index in range(len(segments) - 1, -1, -1):
        head, body = segments[index]
        if not body:
            continue
        overflow = len(out) - limit
        segments[index] = [head, body[:max(0, len(body) - overflow)]]
        out = build()
        if len(out) <= limit:
            return out, True
    return out, True                    # 标题本身超上限 ⇒ 标题不截断，原样保留


def _finish(text: Any, m: Any, info: Dict[str, Any]) -> Tuple[Any, Any]:
    """把门禁结论落到 `m` 上，并返回 (text, m)。

    - `m` 是 dict（V2/新调用方口径）⇒ 写 `m["gate"]`，**不删除**调用方已有键。
    - `m` 是字符串（V1 `compact_blocks.py` 实际传的是 `summarize_with` 的 method 串）
      ⇒ 不能挂 dict 上去，只能把「门禁跑过」折进 method（`"summarize"` → `"summarize+gate"`）。
      无论合格与否都加，这样宿主日志里能看出门禁确实执行了（原先「异常即降级」
      的静默失败模式，正是因为日志里看不出门禁跑没跑）。
    """
    if isinstance(m, dict):
        m["gate"] = info
        return text, m
    if isinstance(m, str) and m:
        if m.endswith("+gate"):
            return text, m
        return text, m + "+gate"
    return text, m


def _gate(text: Any, m: Any, transcript: str,
          sections: Optional[Sequence[str]], max_chars: Any) -> Tuple[Any, Any]:
    titles = [str(t).strip() for t in (sections or DEFAULT_SECTIONS) if str(t or "").strip()]
    if not titles:
        titles = list(DEFAULT_SECTIONS)
    limit = _as_int(max_chars)
    body_text = "" if text is None else str(text)

    info: Dict[str, Any] = {"ok": True, "failures": [], "warnings": [],
                             "repaired": [], "sections": list(titles),
                             "degraded": False}

    # ── 空摘要：保持 V1 语义（摘要失败 ⇒ 临时骨架块 ⇒ 下轮重试），门禁不代劳
    if not body_text.strip():
        info.update({"ok": False, "empty": True,
                     "failures": ["摘要为空（门禁不代为编造，保留空摘要以维持 V1 重试语义）"]})
        return _finish(text, m, info)

    # ── 切段
    marks = _all_markers(body_text, titles)
    first: Dict[str, Tuple[int, int]] = {}
    duplicated: List[str] = []
    for pos, title, length in marks:
        if title in first:
            if title not in duplicated:
                duplicated.append(title)
        else:
            first[title] = (pos, length)
    bodies: Dict[str, str] = {}
    for title, (pos, length) in first.items():
        end = len(body_text)
        for mpos, _mt, _ml in marks:
            if mpos > pos:
                end = mpos
                break
        bodies[title] = body_text[pos + length:end]
    preamble_end = min((pos for pos, _t, _l in marks), default=len(body_text))
    preamble = body_text[:preamble_end].rstrip()

    # ── 失败项（确定性检查）
    failures: List[str] = []
    previous = -1
    for title in titles:
        if title not in first:
            failures.append("缺少段落标题：%s" % title)
            continue
        pos = first[title][0]
        if pos <= previous:
            failures.append("段落顺序不对：%s" % title)
        previous = pos
    if limit > 0 and len(body_text) > limit:
        failures.append("摘要超长：%d 字符 > %d" % (len(body_text), limit))

    warnings: List[str] = []
    for title in duplicated:
        warnings.append("标题重复出现：%s" % title)
    missing = _missing_numbers(body_text, transcript)
    if missing:
        warnings.append("摘要未包含原文数值：%s" % ", ".join(missing[:8]))
    info["warnings"] = warnings

    # ── 合格 ⇒ 原样返回（text 一个字节都不改）
    if not failures:
        info["ok"] = True
        return _finish(text, m, info)

    info["failures"] = list(failures)

    # ── 修不出内容（既无任何段正文、抬头也没有实义字符）⇒ 抽取式兜底骨架
    #    判据只看「有没有实质文字」：抬头里若还有可读内容，就走下面的修复路径
    #    （把无标题正文原样留作抬头 + 六段补空），不必退到骨架。
    has_body = any(bodies.get(t, "").strip() for t in titles)
    has_text = any(ch.isalnum() for ch in preamble)
    if not has_body and not has_text:
        segments = _skeleton_segments(transcript, titles, body_text)
        out, cut = _assemble(segments, limit)
        info.update({"ok": False, "degraded": True,
                     "repaired": ["抽取式兜底骨架（原文逐条摘录）"]})
        if cut:
            info["repaired"].append("尾部截断至 %d 字符" % limit)
        return _finish(out, m, info)

    # ── 确定性修复：补标题（内容留空并标注缺失）+ 按 sections 顺序重排
    segments = [[preamble, ""]] if preamble else []
    repaired: List[str] = []
    for title in titles:
        marker = _marker(title)
        if title in bodies:
            body = bodies[title].strip()
            segments.append([marker, body])
        else:
            segments.append([marker, "（本段缺失：摘要未包含该段，内容留空）"])
            repaired.append("补标题：%s" % title)
    if any(f.startswith("段落顺序不对") for f in failures):
        repaired.append("按 sections 顺序重排段落")

    out, cut = _assemble(segments, limit)
    if cut:
        repaired.append("尾部截断至 %d 字符" % limit)
    info["ok"] = False
    info["repaired"] = repaired
    return _finish(out, m, info)


def gate_summarize(text: Any, m: Any, transcript: str,
                   sections: Optional[Sequence[str]], max_chars: Any) -> Tuple[Any, Any]:
    """摘要六段交接文档的**结构门禁**（确定性检查 + 确定性修复）。

    签名与返回形状由 V1 `compact_blocks.py` 的动态 import 约定，**不可改**：

    - `text`      : 摘要正文 str。
    - `m`         : 摘要元信息（dict 口径：可挂 `m["gate"]`；字符串口径：折进 method）。
    - `transcript`: 原始转写文本（数值核对 + 兜底骨架的来源）。
    - `sections`  : 段落标题序列；None ⇒ 用默认六段。
    - `max_chars` : 单块文本字符上限。

    返回 `(text, m)`；**绝不抛异常**。

    判定口径：

    - 六段标题 `【任务目标】【未了请求】【硬约束】【已完成】【当前进度】【下一步】`
      必须原样出现且顺序一致；
    - 合格 ⇒ **原样返回**（text 不改），结论记进 `m["gate"]`；
    - 不合格 ⇒ 确定性修复：缺标题的补上（内容留空并标注「本段缺失」）、
      顺序错的按 sections 顺序重排、超长的**从尾部截断**（六段标题不截断），
      并在 `m["gate"]` 里记 `ok=False` 与 `failures`；
    - 实在修不出内容 ⇒ 返回**确定性兜底骨架**（从 transcript 逐条抽消息），不抛异常；
    - 原文有、摘要没有的数值**只记 warning**，不判失败。
    """
    try:
        return _gate(text, m, transcript, sections, max_chars)
    except Exception as exc:       # 门禁绝不抛异常
        info = {"ok": False, "failures": ["门禁内部异常：%s %s" % (type(exc).__name__, exc)],
                "warnings": [], "repaired": [], "degraded": True,
                "sections": [str(t) for t in (sections or DEFAULT_SECTIONS)]}
        return _finish(text, m, info)
