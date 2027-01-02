# -*- coding: utf-8 -*-
"""watchdog.context.summarizer — 摘要器（规范 §10.3，ADR-008 第 9 条）。

保留 V1 的全部摘要能力（§10.3 第 5 条「摘要缓存、递进摘要、巨型消息处理、
确定性兜底和原文召回全部保留」），但把**模型调用抽成注入的回调**：

    Summarizer(model=..., summarize_fn=..., clock=...)

`summarize_fn(transcript: str) -> str` 由调用方（Proxy 数据面）注入，指向本地引擎的
`/v1/chat/completions`。这样本模块**可离线单测**（用假回调），不依赖 GPU、不发网络。

能力清单：
  1. **摘要缓存**：同一份输入只摘一次（key = 输入 + prompt + max_tokens），
     命中缓存不占 GPU（V1 `_summary_cache_*`）。
  2. **超时降级**：输入过大时**砍一半再试一次**（V1 `summarize_with`：
     2026-12-01 与 llama 对齐加固，冷盘 prefill 只有热盘三分之一，57K token 摘要
     会撞 180s 超时后一路降级成硬截断）。
  3. **递进摘要**：客户端每轮重发全量历史 ⇒ 中间段只变长不变短 ⇒
     命中「上一轮摘要前缀」，只把新增尾巴交给模型，摘要接起来继续用
     （V1 `digest_lookup` / `digest_store`）。
  4. **巨型消息 map-reduce**：分段各压一份再合并（V1 `summarize_huge`）。
  5. **确定性兜底**：模型没写成时产出**绝不失真**的骨架清单
     （V1 `dropped_digest`）—— 至少让模型知道动过哪些文件、最后一步结果如何。

六段提示词与 V1 逐字一致（`COMPACT_SECTIONS` 顺序不可变，§10.3 门禁依赖它）。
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

from .token import approx_tokens, clip_by_tokens, message_full_text, message_signature
from .quality import COMPACT_SECTIONS

#: 与 V1 `watchdog_service.py` 逐字一致（顺序即门禁依赖，不可改）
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

__all__ = [
    "COMPACT_SECTIONS",
    "COMPACT_PROMPT",
    "HUGE_CHUNK_PROMPT",
    "HUGE_REDUCE_PROMPT",
    "SummarizeResult",
    "Summarizer",
    "split_for_summary",
    "dropped_digest",
    "goal_anchor",
    "merge_leading_systems",
    "biggest_msg_index",
]


@dataclass
class SummarizeResult:
    """一次摘要的结果。"""

    text: str = ""
    method: str = "none"          # summarize | cache | reuse | append | mapreduce | trim | skeleton
    tokens_in: int = 0
    tokens_out: int = 0
    degraded: bool = False
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "method": self.method,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "degraded": self.degraded,
            "detail": dict(self.detail),
        }


# ---------------------------------------------------------------- 文本工具

def split_for_summary(text: str, chunk_tokens: int) -> List[str]:
    """把长文切成不超过 chunk_tokens 的若干段（优先按行聚合，超长行才硬切）。

    与 V1 `split_for_summary` 同口径。
    """
    lines = text.splitlines() or [text]
    units: List[str] = []
    for line in lines:
        if approx_tokens(line) <= chunk_tokens:
            units.append(line)
            continue
        span = max(400, int(chunk_tokens * 1.8))
        for i in range(0, len(line), span):
            units.append(line[i:i + span])
    chunks: List[str] = []
    current: List[str] = []
    current_tokens = 0
    for unit in units:
        tokens = approx_tokens(unit)
        if current and current_tokens + tokens > chunk_tokens:
            chunks.append("\n".join(current))
            current, current_tokens = [], 0
        current.append(unit)
        current_tokens += tokens + 1
    if current:
        chunks.append("\n".join(current))
    return chunks or [text]


def dropped_digest(messages: Sequence[Dict[str, Any]], keep_last: int = 24) -> str:
    """把被移除的历史压成一份**确定性**清单（不调模型，绝不会失败）。

    摘要失败时的兜底：至少让模型知道「之前动过哪些文件、最后一步结果如何」。
    与 V1 `dropped_digest` 同口径。
    """
    picked = list(messages[-keep_last:]) if len(messages) > keep_last else list(messages)
    lines: List[str] = []
    for message in picked:
        role = message.get("role")
        content = message.get("content")
        text = content if isinstance(content, str) else ""
        if role == "tool":
            lines.append("  · 工具返回：%s" % clip_by_tokens(text.strip().replace("\n", " "), 60))
            continue
        if role == "assistant":
            calls = message.get("tool_calls") or []
            if calls:
                for call in calls:
                    fn = (call or {}).get("function") or {}
                    args = fn.get("arguments")
                    if not isinstance(args, str):
                        try:
                            args = json.dumps(args, ensure_ascii=False, sort_keys=True)
                        except Exception:  # noqa: BLE001
                            args = str(args or "")
                    lines.append("  · 调用 %s(%s)" % (
                        fn.get("name"), clip_by_tokens(args, 90)))
            elif text.strip():
                lines.append("  · 说了：%s" % clip_by_tokens(text.strip().replace("\n", " "), 90))
            continue
    if not lines:
        return ""
    more = len(messages) - len(picked)
    head = ("（只列最后 %d 步；更早的 %d 条已省略）\n" % (len(picked), more)) if more > 0 else ""
    return head + "\n".join(lines)


def goal_anchor(messages: Sequence[Dict[str, Any]], max_tokens: int = 2000) -> Optional[Dict[str, Any]]:
    """取出「用户最初的任务」那条消息，压缩时永远原样留着。

    V1 2026-12-01 修复：以前它被当成普通历史一起摘要掉；摘要一失败就退化成
    「较早的 N 条对话已被移除」，把任务目标也一起抹了。
    """
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message_full_text(message)
        if not text.strip():
            continue
        return {"role": "user", "content": clip_by_tokens(text, max_tokens)}
    return None


def merge_leading_systems(messages: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把所有 system 消息合成第 0 条一条（Qwen 系模板硬要求 system 只能是第 0 条）。

    与 V1 `merge_leading_systems` 同口径（V1 处理字节，这里处理已解析的消息列表）。

    为什么要合并**全部** system（不只开头几条）：Qwen 系 chat template 对任何
    非第 0 条的 system 消息直接 `raise_exception('System message must be at the
    beginning.')`；历史里夹带的 system 消息同样会炸模板，所以一并前移合并。
    content 是 part 列表的 system 也按文本拼接（模板不吃多模态 system）。

    **无变化时返回入参对象本身**（同一 list 实例）——调用方据此判断
    「需不需要重新序列化整个请求体」；不必要的重序列化会白白打坏前缀缓存。
    """
    if not messages:
        return list(messages or [])
    system_indexes = {i for i, m in enumerate(messages)
                      if isinstance(m, dict) and m.get("role") == "system"}
    if not system_indexes:
        return messages                       # 原对象：无需改动
    if system_indexes == {0} and isinstance(messages[0].get("content"), str):
        return messages                       # 原对象：已合规
    texts: List[str] = []
    keep: List[Dict[str, Any]] = []
    for i, message in enumerate(messages):
        if i in system_indexes:
            content = message.get("content")
            if isinstance(content, list):
                content = " ".join(str(p.get("text") or "") for p in content
                                   if isinstance(p, dict))
            text = str(content or "")
            if text.strip():
                texts.append(text)
        else:
            keep.append(message)
    merged = "\n\n".join(texts)
    head = [{"role": "system", "content": merged}] if merged else []
    return head + keep


def biggest_msg_index(messages: Sequence[Dict[str, Any]], min_tokens: int,
                      allow_system: bool) -> Optional[int]:
    """挑出体积最大的那条「可被摘要」的消息。多模态正文不碰（含图片）。

    与 V1 `biggest_msg_index` 同口径（按含 tool_calls.arguments 的全文本算）。
    """
    best_index: Optional[int] = None
    best_tokens = 0
    for index, message in enumerate(messages):
        if message.get("role") == "system" and not allow_system:
            continue
        if isinstance(message.get("content"), list):
            continue
        tokens = approx_tokens(message_full_text(message))
        if tokens >= min_tokens and tokens > best_tokens:
            best_index, best_tokens = index, tokens
    return best_index


# ---------------------------------------------------------------- 摘要器

class Summarizer:
    """V1 摘要语义的 V2 实现（模型调用走注入回调，可离线单测）。"""

    def __init__(self,
                 model: str,
                 summarize_fn: Optional[Callable[[str], str]] = None,
                 *,
                 cache_path: str = "",
                 max_tokens: int = 1024,
                 timeout_sec: float = 180.0,
                 summary_input_max_tokens: int = 60000,
                 clock: Callable[[], float] = time.time,
                 cache_write_allowed_fn: Optional[Callable[[], bool]] = None):
        self.model = model
        self.summarize_fn = summarize_fn
        self.cache_path = cache_path
        self.max_tokens = int(max_tokens)
        self.timeout_sec = float(timeout_sec)
        self.summary_input_max_tokens = int(summary_input_max_tokens)
        self._clock = clock
        # §14 容量保护：磁盘不足时停摘要缓存**落盘**（内存缓存保留，读不受影响）。
        # 回调异常按「允许」处理 —— 闸门故障不许冻结摘要主链路。
        self._cache_write_allowed_fn = cache_write_allowed_fn
        self._lock = threading.Lock()
        self._cache_mem: Dict[str, str] = {}
        self._cache_mem_max = 256
        self._digest: Dict[str, Dict[str, Any]] = {}
        self.stats = {"cache_hit": 0, "model_calls": 0, "failures": 0, "digest_hit": 0}

    # ------------------------------------------------------------ 缓存

    def _cache_key(self, text: str, prompt: str) -> str:
        digest = hashlib.sha1()
        digest.update(prompt.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(str(self.max_tokens).encode("ascii"))
        digest.update(b"\x00")
        digest.update(text.encode("utf-8"))
        return digest.hexdigest()

    def _cache_load(self) -> Dict[str, str]:
        if not self.cache_path or not os.path.exists(self.cache_path):
            return {}
        out: Dict[str, str] = {}
        try:
            with open(self.cache_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    key = row.get("key")
                    text = row.get("text")
                    if key and text:
                        out[str(key)] = str(text)
        except OSError:
            return {}
        return out

    def _cache_store(self, key: str, text: str) -> None:
        with self._lock:
            self._cache_mem[key] = text
            if len(self._cache_mem) > self._cache_mem_max:
                for stale in list(self._cache_mem)[:len(self._cache_mem) - self._cache_mem_max]:
                    self._cache_mem.pop(stale, None)
        if not self.cache_path:
            return
        if self._cache_write_allowed_fn is not None:
            try:
                allowed = bool(self._cache_write_allowed_fn())
            except Exception:  # noqa: BLE001 — 闸门故障按允许处理
                allowed = True
            if not allowed:
                self.stats["cache_write_frozen"] = int(
                    self.stats.get("cache_write_frozen") or 0) + 1
                return
        try:
            directory = os.path.dirname(os.path.abspath(self.cache_path))
            os.makedirs(directory, exist_ok=True)
            row = {"key": key, "text": text, "ts": self._clock(),
                   "tokens": approx_tokens(text)}
            with open(self.cache_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            pass

    def cache_get(self, key: str) -> str:
        with self._lock:
            hit = self._cache_mem.get(key)
        if hit:
            self.stats["cache_hit"] += 1
            return hit
        if self.cache_path:
            hit = self._cache_load().get(key)
            if hit:
                self.stats["cache_hit"] += 1
                with self._lock:
                    self._cache_mem[key] = hit
                return hit
        return ""

    # ------------------------------------------------------------ 递进摘要账本

    @staticmethod
    def _digest_prefix_key(sigs: Sequence[str], model: str) -> str:
        digest = hashlib.sha1()
        digest.update((model or "").encode("utf-8"))
        for sig in sigs:
            digest.update(sig.encode("ascii"))
            digest.update(b",")
        return digest.hexdigest()

    def digest_lookup(self, sigs: Sequence[str]) -> Tuple[str, int]:
        """找出最长可复用的历史摘要前缀（递进摘要）。返回 (摘要, 覆盖条数)。"""
        for k in range(len(sigs), 0, -1):
            key = self._digest_prefix_key(sigs[:k], self.model)
            record = self._digest.get(key)
            if record:
                text = str(record.get("digest") or "")
                if text:
                    self.stats["digest_hit"] += 1
                    return text, k
        return "", 0

    def digest_store(self, sigs: Sequence[str], digest: str) -> None:
        if not sigs or not digest:
            return
        key = self._digest_prefix_key(sigs, self.model)
        self._digest[key] = {"n": len(sigs), "digest": digest, "ts": self._clock()}

    # ------------------------------------------------------------ 核心

    def summarize(self, text: str, *, prompt: str = COMPACT_PROMPT,
                  max_tokens: Optional[int] = None,
                  timeout_sec: Optional[float] = None,
                  use_cache: bool = True) -> SummarizeResult:
        """拿一段文本换一段更短的摘要。

        超时降级口径与 V1 一致：输入过大时**砍一半再试一次**（两段超时预算之和
        不超过总 timeout）；缓存只对「原样输入」那一次尝试生效。
        """
        limit = int(max_tokens if max_tokens is not None else self.max_tokens)
        budget = float(timeout_sec if timeout_sec is not None else self.timeout_sec)
        tokens_in = approx_tokens(text)
        key = self._cache_key(text, prompt)
        if use_cache:
            hit = self.cache_get(key)
            if hit:
                return SummarizeResult(text=hit, method="cache", tokens_in=tokens_in,
                                       tokens_out=approx_tokens(hit))

        if self.summarize_fn is None:
            self.stats["failures"] += 1
            return SummarizeResult(text="", method="trim", tokens_in=tokens_in,
                                   degraded=True,
                                   detail={"reason": "no_summarize_fn"})

        attempts: List[Tuple[str, float]] = [(text, budget)]
        if tokens_in > 8000:
            attempts.append((clip_by_tokens(text, max(2000, tokens_in // 2)),
                             max(30.0, budget * 0.5)))

        last_error = ""
        for index, (chunk, timeout) in enumerate(attempts, 1):
            try:
                self.stats["model_calls"] += 1
                out = self.summarize_fn(chunk) or ""
                out = out.strip()
            except Exception as exc:  # noqa: BLE001
                last_error = "%s %s" % (type(exc).__name__, exc)
                continue
            if out:
                if use_cache and index == 1:
                    self._cache_store(key, out)
                return SummarizeResult(text=out, method="summarize", tokens_in=tokens_in,
                                       tokens_out=approx_tokens(out),
                                       detail={"attempt": index})
            last_error = last_error or "empty_output"

        self.stats["failures"] += 1
        return SummarizeResult(text="", method="trim", tokens_in=tokens_in, degraded=True,
                               detail={"reason": last_error or "summarize_failed",
                                       "attempts": len(attempts)})

    def summarize_transcript(self, transcript: str) -> SummarizeResult:
        return self.summarize(transcript, prompt=COMPACT_PROMPT)

    def summarize_huge(self, text: str, *,
                       deadline: Optional[float] = None,
                       chunk_tokens: int = 6000,
                       max_chunks: int = 30,
                       chunk_summary_tokens: int = 384) -> SummarizeResult:
        """map-reduce 摘要：分段各压一份，再合并。"""
        deadline = deadline if deadline is not None else (self._clock() + 300.0)
        chunks = split_for_summary(text, chunk_tokens)[:max_chunks]
        partials: List[str] = []
        for index, chunk in enumerate(chunks, 1):
            if self._clock() > deadline:
                break
            part = self.summarize("（长文第 %d/%d 段）\n%s" % (index, len(chunks), chunk),
                                  prompt=HUGE_CHUNK_PROMPT,
                                  max_tokens=chunk_summary_tokens,
                                  timeout_sec=self.timeout_sec)
            if part.text:
                partials.append(part.text)
        if not partials:
            return SummarizeResult(text="", method="trim", tokens_in=approx_tokens(text),
                                   degraded=True, detail={"chunks": 0})
        merged = "\n\n".join("[片段 %d/%d 摘要]\n%s" % (i, len(partials), p)
                             for i, p in enumerate(partials, 1))
        final_cap = self.max_tokens
        if len(partials) > 1 and approx_tokens(merged) > final_cap * 1.5:
            reduced = self.summarize(merged, prompt=HUGE_REDUCE_PROMPT,
                                     max_tokens=final_cap, timeout_sec=self.timeout_sec)
            if reduced.text:
                merged = reduced.text
        return SummarizeResult(text=merged, method="mapreduce",
                               tokens_in=approx_tokens(text),
                               tokens_out=approx_tokens(merged),
                               detail={"chunks": len(partials)})

    # ------------------------------------------------------------ 消息级辅助

    def signatures(self, messages: Sequence[Dict[str, Any]]) -> List[str]:
        return [message_signature(m) for m in messages]

    def build_transcript(self, fresh: Sequence[Dict[str, Any]],
                         anchor: Optional[Dict[str, Any]] = None,
                         prev_digest: str = "") -> str:
        """组装喂给摘要器的 transcript（与 V1 同结构）。"""
        parts: List[str] = []
        if anchor is not None:
            parts.append("user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：%s"
                         % message_full_text(anchor))
        if prev_digest:
            parts.append("以下是这段历史更早部分的既有摘要（不要重复它，只需在末尾补充新增内容）：\n%s"
                         % prev_digest)
        for message in fresh:
            parts.append("%s: %s" % (message.get("role"), message_full_text(message)))
        cap = min(int(self.summary_input_max_tokens), 60000)
        return clip_by_tokens("\n".join(parts), cap)
