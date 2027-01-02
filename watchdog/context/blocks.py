# -*- coding: utf-8 -*-
"""watchdog.context.blocks — 不可变历史块折叠（规范 §10.3，ADR-008 第 9 条）。

V2 端口：语义与 V1 `watchdog/_local_guardrails/compact_blocks.py` 一致（块字节冻结、
只向尾部追加 ⇒ wire 前缀 append-only，前缀缓存能吃满；折叠边界保回合原子），
但归档落盘改为 V2 不可变归档对象（由 engine 注入回调完成），链状态按**会话**分文件
（V1 是全局单文件 `blocks_cache.json`，多会话会互相污染）。

与 V1 的关键对应：
  - head（开头 system，原样保留）→ `head_systems`（默认 2）
  - 任务锚点（head 之后第一条非空 user，永远原文保留）→ `anchor`
  - 折叠区 = head 之后、cut_tail 之前、去掉锚点
  - 回合边界回退：不拆散 assistant(tool_calls)+tool 簇，不留孤儿 tool 结果
  - 链复用：只认「签名逐条对上」的前缀块；客户端中途编辑历史 ⇒ 从该块起整段作废重折
  - 块摘要总量帽：超 `block_summary_cap_ratio` 时蒸馏最老的一批块（V1 走
    `compact_gate.distill`，V1 仓缺 `compact_gate.py` ⇒ V2 内置确定性蒸馏）
  - 摘要失败 ⇒ 产**临时骨架块**（确定性，绝不失真），下一请求重试转正
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..infrastructure.persistence import replace_with_retry
from .summarizer import dropped_digest
from .token import approx_tokens, clip_by_tokens, message_full_text, message_signature

#: 块消息模板（固定文字，块自身字节冻结 ⇒ 都在稳定前缀里）
PREAMBLE = (
    "[上下文自动压缩·历史块] 下面几条 user 消息不是用户本人发言，是代理把较早历史"
    "自动转换出的交接摘要块，每条以【历史块 B__】开头；靠前的块覆盖更早的历史，"
    "合起来是一份连续交接文档。请据此理解已完成的工作与约束继续干活；"
    "需要精确细节（原文措辞、完整报错、被截断的文件内容）时明确说出来，由宿主找回。"
)

CHAIN_MAX = 24          # 同时记住的会话链数（超限按 ts 倒序淘汰）

__all__ = [
    "PREAMBLE",
    "CHAIN_MAX",
    "Block",
    "BlockFolder",
    "FoldInfo",
]


@dataclass
class Block:
    """一个冻结的历史块。"""

    bid: int
    n: int
    text: str
    sigs: List[str] = field(default_factory=list)
    ts: str = ""
    archive_id: str = ""
    provisional: bool = False      # 临时骨架块（摘要器没写成）
    #: 本块覆盖的原文归档对象（一个块可能由多段合并而来 ⇒ 多个）
    archive_ids: List[str] = field(default_factory=list)

    def archive_refs(self) -> List[str]:
        """本块覆盖的原文归档对象 id（去重、保序）。"""
        out: List[str] = []
        for aid in list(self.archive_ids) + ([self.archive_id] if self.archive_id else []):
            if aid and aid not in out:
                out.append(aid)
        return out

    def to_dict(self) -> Dict[str, Any]:
        ids = list(self.archive_ids)
        if self.archive_id and self.archive_id not in ids:
            ids.insert(0, self.archive_id)
        return {"bid": self.bid, "n": self.n, "text": self.text, "sigs": list(self.sigs),
                "ts": self.ts, "archive_id": self.archive_id, "provisional": self.provisional,
                "archive_ids": ids}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Block":
        ids = [str(x) for x in (raw.get("archive_ids") or []) if x]
        single = str(raw.get("archive_id") or "")
        if single and single not in ids:
            ids.insert(0, single)
        return cls(
            bid=int(raw.get("bid") or 0),
            n=int(raw.get("n") or 0),
            text=str(raw.get("text") or ""),
            sigs=[str(s) for s in (raw.get("sigs") or [])],
            ts=str(raw.get("ts") or ""),
            archive_id=single,
            provisional=bool(raw.get("provisional")),
            archive_ids=ids,
        )


@dataclass
class FoldInfo:
    """折叠结果说明。"""

    method: str = "reuse"
    dropped: int = 0
    n_blocks: int = 0
    covered: int = 0
    folded_new: int = 0
    partial: bool = False
    stable_prefix_tokens: int = 0
    distilled: int = 0
    archive_ids: List[str] = field(default_factory=list)
    #: 各块正文（模型摘要原文），供 Manifest 的 summary 与质量门禁使用
    block_texts: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "method": self.method,
            "dropped": self.dropped,
            "n_blocks": self.n_blocks,
            "covered": self.covered,
            "folded_new": self.folded_new,
            "partial": self.partial,
            "stable_prefix_tokens": self.stable_prefix_tokens,
            "distilled": self.distilled,
            "archive_ids": list(self.archive_ids),
            "block_texts": list(self.block_texts),
        }


def block_header(bid: int, n: int) -> str:
    return "【历史块 B%02d · 折叠 %d 条】" % (int(bid), int(n))


def block_message(index: int, block: Block) -> Dict[str, Any]:
    """块 → 一条 user 消息（保持 wire 稳定前缀）。"""
    text = str(block.text or "").strip()
    head = block_header(block.bid, block.n)
    content = (PREAMBLE + "\n\n" + head + "\n" + text) if index == 0 else (head + "\n" + text)
    return {"role": "user", "content": content}


def default_skeleton(messages: Sequence[Dict[str, Any]]) -> str:
    """宿主没给骨架时的确定性骨架：每条一行，工具调用带名字。"""
    lines: List[str] = []
    for message in messages:
        role = message.get("role")
        text = (message_full_text(message) or "").strip().replace("\n", " ")
        if not text:
            calls = message.get("tool_calls") or []
            if calls:
                for call in calls:
                    fn = (call or {}).get("function") or {}
                    lines.append("  · %s 调用: %s" % (role, clip_by_tokens(str(fn.get("arguments") or ""), 60)))
            continue
        lines.append("  · %s: %s" % (role, clip_by_tokens(text[:300], 60)))
    return "\n".join(lines)


def distill_blocks(blocks: List[Block], cap_tokens: int) -> Tuple[List[Block], int]:
    """块摘要总量超帽时，把最老的一批块**确定性**蒸馏成一块（V1 `compact_gate.distill` 的 V2 内置版）。

    蒸馏是确定性抽取（每块保留首尾要点行），不调模型 —— 宁可略损也不引入
    「压缩时又触发压缩」的风险。返回 (新块列表, 被合并的块数)。
    """
    if len(blocks) < 2:
        return blocks, 0
    head = blocks[0]
    tail = blocks[1:]
    total = sum(approx_tokens(b.text) for b in blocks)
    if cap_tokens <= 0 or total <= cap_tokens:
        return blocks, 0
    merge_count = 1
    for count in range(2, len(blocks)):
        candidate = sum(approx_tokens(b.text) for b in [head] + blocks[1:count]) * 0.6
        if candidate <= cap_tokens:
            merge_count = count
            break
        merge_count = count
    merged_sources = blocks[:merge_count]
    rest = blocks[merge_count:]
    lines: List[str] = []
    for block in merged_sources:
        body_lines = [ln for ln in str(block.text or "").splitlines() if ln.strip()]
        if not body_lines:
            continue
        lines.append("- B%02d（%d 条）%s" % (block.bid, block.n, body_lines[0].strip()))
        for extra in body_lines[1:3]:
            lines.append("  %s" % extra.strip())
    merged = Block(
        bid=head.bid,
        n=sum(b.n for b in merged_sources),
        text="【早期历史合并】\n" + "\n".join(lines),
        sigs=[sig for b in merged_sources for sig in b.sigs],
        ts=head.ts,
        archive_ids=[aid for b in merged_sources for aid in b.archive_refs()],
    )
    new_blocks = [merged]
    for offset, block in enumerate(rest, start=merge_count + 1):
        new_blocks.append(Block(bid=offset, n=block.n, text=block.text, sigs=list(block.sigs),
                                ts=block.ts, archive_id=block.archive_id,
                                provisional=block.provisional,
                                archive_ids=list(block.archive_ids)))
    return new_blocks, merge_count - 1


class BlockFolder:
    """按会话维护块链，并把折叠段交给注入的归档回调。"""

    def __init__(self,
                 root: str,
                 *,
                 summarize_fn: Callable[[str], Any],
                 archive_fn: Optional[Callable[[List[Dict[str, Any]], List[str], int], Optional[str]]] = None,
                 clock: Callable[[], float] = time.time):
        self.root = root
        self.summarize_fn = summarize_fn
        self.archive_fn = archive_fn
        self._clock = clock
        self._lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)

    # ------------------------------------------------------------ 链状态

    def _chain_path(self, session_id: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(session_id or "default"))
        return os.path.join(self.root, "%s.json" % (safe or "default"))

    def _load(self, session_id: str) -> Dict[str, Any]:
        try:
            with open(self._chain_path(session_id), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("chains"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"v": 2, "chains": {}}

    def _save(self, session_id: str, store: Dict[str, Any]) -> None:
        """链状态原子落盘。

        原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
        文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
        [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        chains = store.get("chains") or {}
        if len(chains) > CHAIN_MAX:
            items = sorted(chains.items(), key=lambda kv: (kv[1].get("ts") or ""), reverse=True)
            chains = dict(items[:CHAIN_MAX])
            store["chains"] = chains
        path = self._chain_path(session_id)
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(store, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retry(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def chain_key(model: str, sigs: Sequence[str]) -> str:
        """会话链指纹：模型 + 折叠区最前几条消息的签名。"""
        digest = hashlib.sha1()
        digest.update((model or "").encode("utf-8"))
        digest.update(b"\x00")
        for sig in list(sigs)[:3]:
            digest.update(sig.encode("ascii"))
            digest.update(b",")
        return digest.hexdigest()

    # ------------------------------------------------------------ 折叠

    def fold(self, messages: Sequence[Dict[str, Any]], *,
             session_id: str,
             model: str,
             ac: Dict[str, Any],
             budget: int,
             line: float,
             token_est: Callable[[Sequence[Dict[str, Any]]], int],
             anchor_max_tokens: int = 2000) -> Tuple[Optional[List[Dict[str, Any]]], FoldInfo]:
        """把较早历史折叠成块序列。无可折叠时返回 (None, FoldInfo)。"""
        head_n = int(ac.get("head_systems", 2))
        keep_recent = int(ac.get("keep_recent_messages", 4))
        min_seg = int(ac.get("block_min_tokens", 1500))
        max_chunk = int(ac.get("block_max_chunk_tokens", 6000))
        items = list(messages or [])
        n = len(items)
        if n < keep_recent + 4:
            return None, FoldInfo()

        # head：开头的 system，原样保留
        # 注意：engine 在进入 fold 之前已把所有 system 合成第 0 条一条
        # （merge_leading_systems），所以这里最多只会拿到 1 条 system。
        # 保留 head_n 的读取逻辑只为兼容直接调用 fold 的场景。
        index = 0
        head: List[Dict[str, Any]] = []
        while index < n and items[index].get("role") == "system" and len(head) < head_n:
            head.append(items[index])
            index += 1

        # 折叠区终点：最后 keep_recent 条 + 当前消息，向左回退到回合边界
        cut_tail = n - keep_recent - 1
        if cut_tail <= index:
            return None, FoldInfo()
        while cut_tail > index + 1:
            prev = items[cut_tail - 1]
            if (prev.get("role") == "tool"
                    or (prev.get("role") == "assistant" and prev.get("tool_calls"))
                    or items[cut_tail].get("role") == "tool"):
                cut_tail -= 1
            else:
                break

        # 任务锚点：head 之后第一条非空 user，永远原文保留
        anchor_index: Optional[int] = None
        for j in range(index, cut_tail):
            if items[j].get("role") == "user" and (message_full_text(items[j]) or "").strip():
                anchor_index = j
                break
        anchor: Optional[Dict[str, Any]] = None
        if anchor_index is not None:
            anchor = {"role": "user",
                      "content": clip_by_tokens(message_full_text(items[anchor_index]), anchor_max_tokens)}

        foldable = [items[j] for j in range(index, cut_tail) if j != anchor_index]
        if not foldable:
            return None, FoldInfo()
        sigs = [message_signature(m) for m in foldable]

        # 找回本会话已提交的历史块链
        with self._lock:
            store = self._load(session_id)
        key = self.chain_key(model, sigs)
        blocks: List[Block] = []
        covered = 0
        chain = (store.get("chains") or {}).get(key)
        if isinstance(chain, dict):
            valid: List[Block] = []
            index_match = 0
            for raw in chain.get("blocks") or []:
                block = Block.from_dict(raw)
                block_sigs = block.sigs
                if index_match + len(block_sigs) > len(sigs) or sigs[index_match:index_match + len(block_sigs)] != block_sigs:
                    break
                valid.append(block)
                index_match += len(block_sigs)
            if valid:
                blocks = valid
                covered = index_match

        # 块摘要总量帽：超限蒸馏最老的一批块
        distilled = 0
        cap_ratio = float(ac.get("block_summary_cap_ratio", 0.15))
        cap = int(line * cap_ratio) if line else 0
        if ac.get("block_distill_enabled", True) and blocks and cap > 0:
            total = sum(approx_tokens(b.text) for b in blocks)
            if total > cap:
                blocks, distilled = distill_blocks(blocks, cap)

        def assemble(cut: int, extra: Optional[Block] = None) -> List[Dict[str, Any]]:
            block_list = list(blocks) + ([extra] if extra else [])
            out = list(head)
            if anchor is not None:
                out.append(anchor)
            for idx, block in enumerate(block_list):
                out.append(block_message(idx, block))
            out.extend(foldable[cut:])
            out.extend(items[cut_tail:])
            return out

        def remaining_tokens(start: int) -> int:
            total = 0
            for message in foldable[start:]:
                total += approx_tokens(message_full_text(message)) + 6
            return total

        # max_blocks / t_budget 按待折料量自适应（V1 口径：line 只是门槛）
        fold_tokens = remaining_tokens(0)
        auto_blocks = max(10, int(max(line, fold_tokens) / max(1, max_chunk)) + 2)
        max_blocks = int(ac.get("max_blocks_per_call") or auto_blocks)
        t_budget = float(ac.get("block_time_budget_sec") or min(1800, max(300, max_blocks * 45)))
        started = self._clock()

        cut = covered
        provisional: Optional[Block] = None
        methods: List[str] = []
        archive_ids: List[str] = []
        def over_line() -> bool:
            return token_est(assemble(cut)) > line

        while cut < len(foldable) and (len(methods) < max_blocks or not methods) \
                and (self._clock() - started) < t_budget:
            remaining = remaining_tokens(cut)
            if remaining < min_seg // 2 and not over_line():
                break               # 只剩碎料且已放得下：并入下一批再折
            target = remaining if remaining <= min_seg * 2 else max_chunk
            cut2 = cut
            acc = 0
            while cut2 < len(foldable) and acc < target:
                acc += approx_tokens(message_full_text(foldable[cut2])) + 6
                cut2 += 1
            # 段边界对齐回合：切点不能落在 assistant(tool_calls) 与它的 tool 结果之间
            while cut2 < len(foldable) and foldable[cut2].get("role") == "tool":
                cut2 += 1
            segment = foldable[cut:cut2]
            if not segment:
                break
            cut = cut2
            segment_sigs = sigs[cut - len(segment):cut]
            # ── 归档优先（§10.1 第 3/4 步在摘要之前）：
            #    原文先落不可变归档对象并校验 checksum，**再**去写摘要。
            #    归档失败直接抛出（上层 ABORTED，保留原会话）——
            #    绝不出现「有摘要、无原文」的块（那会让原文不可找回）。
            if self.archive_fn is not None:
                archive_id = self.archive_fn(segment, segment_sigs, len(blocks) + 1)
                if archive_id:
                    archive_ids.append(archive_id)
            parts: List[str] = []
            if anchor is not None:
                parts.append("user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：%s"
                             % anchor["content"])
            if blocks:
                parts.append("下面是紧邻本段之前的历史块交接（只作背景，不要重复）：\n%s"
                             % clip_by_tokens(str(blocks[-1].text or ""), max(500, int(budget * 0.15))))
            parts.append("现在要为**新增的这一段**历史写交接摘要（只写这一段新增的内容）：")
            for message in segment:
                parts.append("%s: %s" % (message.get("role"), message_full_text(message)))
            transcript = clip_by_tokens("\n".join(parts),
                                        min(int(budget * 0.6),
                                            int(ac.get("summary_input_max_tokens") or 60000)))
            result = self.summarize_fn(transcript)
            text = getattr(result, "text", "") or ""
            method = getattr(result, "method", "summarize") or "summarize"
            if text:
                block = Block(bid=len(blocks) + 1, n=len(segment),
                              sigs=segment_sigs, text=text.strip(),
                              ts=time.strftime("%Y-%m-%d %H:%M:%S"))
                if archive_ids:
                    block.archive_id = archive_ids[-1]
                blocks.append(block)
                with self._lock:
                    store.setdefault("chains", {})[key] = {
                        "model": model, "blocks": [b.to_dict() for b in blocks],
                        "ts": block.ts}
                    self._save(session_id, store)
                methods.append("block" + ("+" + method if method not in ("summarize", "cache") else ""))
            else:
                skeleton = dropped_digest(segment) or default_skeleton(segment)
                provisional = Block(
                    bid=len(blocks) + 1, n=len(segment), sigs=[],
                    text=(skeleton or ("（较早 %d 条已移除，摘要器没写成，细节需宿主找回）" % len(segment)))
                    + "\n（临时骨架块：原文仍留存宿主归档，摘要器稍后会自动重试转正）",
                    ts=time.strftime("%Y-%m-%d %H:%M:%S"), provisional=True)
                methods.append("skeleton")
                break       # 摘要器没写成，本轮别再往下折，下一请求重试这段

        out = assemble(cut, provisional)
        if cut == 0:
            # 一条都没折 ⇒ 不改写请求（否则会把锚点挪位、白白触发一次事务）
            return None, FoldInfo()
        # 复用块的原文归档对象也要一并交出去：本轮没有新归档，但被复用的块
        # 仍指向旧事务写下的原文；Manifest 不引用 ⇒ 清理器会把它当孤儿回收，
        # 哨兵召回就再也找不回那段原文（§10.2 保留策略）。
        reused_archives: List[str] = []
        for block in blocks:
            for aid in block.archive_refs():
                if aid not in reused_archives:
                    reused_archives.append(aid)
        for aid in archive_ids:
            if aid not in reused_archives:
                reused_archives.append(aid)
        stable = 0
        for message in head:
            stable += approx_tokens(message_full_text(message)) + 6
        if anchor is not None:
            stable += approx_tokens(anchor["content"]) + 6
        block_list = list(blocks) + ([provisional] if provisional else [])
        for idx, block in enumerate(block_list):
            stable += approx_tokens(block_message(idx, block)["content"]) + 6

        info = FoldInfo(
            method="+".join(methods) if methods else "reuse",
            dropped=cut,
            n_blocks=len(block_list),
            covered=covered,
            folded_new=cut - covered,
            partial=over_line() or (cut < len(foldable) and remaining_tokens(cut) >= min_seg // 2),
            stable_prefix_tokens=stable,
            distilled=distilled,
            archive_ids=reused_archives,
            block_texts=[str(b.text or "") for b in block_list],
        )
        return out, info
