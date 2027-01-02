# -*- coding: utf-8 -*-
"""watchdog.context.engine — Context Engine 事务编排（规范 §10.1/§10.2/§10.3，ADR-008）。

本模块把 §10.1 的八步事务落成可执行代码，并用**同一个事务**同时管住：

- 历史块折叠（`blocks.BlockFolder`，wire 前缀 append-only）；
- 滚动摘要兜底（V1 `maybe_compact` 阶段一失败时的那条路）；
- 巨型单条处理（V1 阶段二）；
- 原文召回（`recall.RecallService`，哨兵触发）。

八步（每步都有 WAL 落点）：

    1. 取当前 Manifest revision N（不可变源）
    2. WAL: PREPARING
    3. 写不可变归档对象 + SHA256（每个折叠段一个对象）
    4. 复核归档 durability + checksum
    5. 写摘要候选（块文本 / 滚动摘要）⇒ 视为 Revision N+1 的内容
    6. WAL: ARCHIVED → 质量门禁 → WAL: SUMMARY_READY
    7. 写新不可变 Manifest 对象
    8. 原子切换 current 指针（revision CAS）→ WAL: COMMITTED

失败语义（§10.2 末条）：归档失败 / 质量门禁失败 ⇒ `ABORTED`，**保留原会话**，
按 V1 降级语义继续推理（请求体原样转发），并把原因写进返回的 info；
CAS 冲突 ⇒ `RECOVERY_REQUIRED`（不覆盖对方）。

启动恢复（`recover()`）：扫描 WAL 里未完成事务，按「归档已校验 + Manifest 已提交」
的证据**确定性提交或回滚**，不重跑摘要（§10.2 第 6 条）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..infrastructure.persistence import replace_with_retry
from .archive import ArchiveObject, ArchiveStore
from .blocks import BlockFolder, FoldInfo, default_skeleton
from .manifest import Manifest, ManifestError, ManifestStore, RevisionConflict
from .policy import CompactPolicy, extract_auto_compact
from .quality import evaluate
from .recall import RecallService
from .summarizer import (
    SummarizeResult,
    Summarizer,
    dropped_digest,
    goal_anchor,
    merge_leading_systems,
)
from .token import approx_messages_tokens, approx_tokens, clip_by_tokens, exact_tokens, message_full_text
from .wal import (
    STATE_ABORTED,
    STATE_ARCHIVED,
    STATE_COMMITTED,
    STATE_PREPARING,
    STATE_RECOVERY_REQUIRED,
    STATE_SUMMARY_READY,
    WALRecord,
    WriteAheadLog,
)

__all__ = [
    "ContextEngine",
    "CompactOutcome",
    "SessionLocks",
]


# ---------------------------------------------------------------- 工具

class SessionLocks:
    """会话级锁（进程内）。同一会话的压缩事务串行，不同会话并行。"""

    def __init__(self) -> None:
        self._locks: Dict[str, threading.RLock] = {}
        self._guard = threading.Lock()

    def get(self, session_id: str) -> threading.RLock:
        key = str(session_id or "default")
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._locks[key] = lock
            return lock


@dataclass
class CompactOutcome:
    """一次压缩尝试的结果。"""

    body: bytes
    changed: bool = False
    committed: bool = False
    info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"changed": self.changed, "committed": self.committed, "info": dict(self.info)}


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 引擎

class ContextEngine:
    """Context Engine：压缩事务 + 原文召回。

    外部依赖全部通过构造参数注入，可离线单测；唯一例外是基础设施层的
    落盘原语 `replace_with_retry`（原子切换 + Windows 独占冲突退避重试），
    它是**叶子层**标准库封装，不引入任何跨层依赖。
    """

    def __init__(self,
                 root: str,
                 *,
                 policy: Optional[CompactPolicy] = None,
                 config: Optional[Dict[str, Any]] = None,
                 summarize_fn: Optional[Callable[[str], str]] = None,
                 tokenizer: Optional[Callable[[str], List[int]]] = None,
                 model_ctx_fn: Optional[Callable[[str], int]] = None,
                 clock: Callable[[], float] = time.time,
                 instance_id: str = "",
                 capacity_gate: Optional[Callable[[], bool]] = None,
                 cache_write_allowed_fn: Optional[Callable[[], bool]] = None) -> None:
        self.root = os.path.abspath(root)
        self.config = config or {}
        self.policy = policy or CompactPolicy.from_config(self.config)
        self.ac = dict(extract_auto_compact(self.config))
        self.summarize_fn = summarize_fn
        self.tokenizer = tokenizer
        self.model_ctx_fn = model_ctx_fn
        self._clock = clock
        self.instance_id = instance_id or ("ctx-%s" % uuid.uuid4().hex[:8])
        # §14 容量保护：capacity_gate=False 时冻结**新压缩事务**（规范化照常，
        # 原会话照常推理）；cache_write_allowed_fn=False 时摘要缓存停落盘。
        # 回调异常一律按「允许」处理 —— 闸门故障不许挡推理主链路。
        self._capacity_gate = capacity_gate
        self._cache_write_allowed_fn = cache_write_allowed_fn
        self.stats = {"transactions": 0, "committed": 0, "aborted": 0,
                      "recovered": 0, "recalls": 0, "skipped": 0,
                      "normalized": 0, "capacity_frozen": 0}

        fsync = self.policy.fsync_mode != "fast"
        self.wal = WriteAheadLog(os.path.join(self.root, "wal"),
                                 fsync_mode=self.policy.fsync_mode,
                                 clock=clock, instance_id=self.instance_id)
        self.archive = ArchiveStore(os.path.join(self.root, "archive"),
                                    fsync=fsync, clock=clock, instance_id=self.instance_id)
        self.manifests = ManifestStore(os.path.join(self.root, "manifests"),
                                       fsync=fsync, clock=clock, instance_id=self.instance_id)
        self.recall = RecallService(self.archive,
                                    os.path.join(self.root, "recall", "ledger.json"),
                                    clock=clock, instance_id=self.instance_id)
        self.locks = SessionLocks()
        self._summarizers: Dict[str, Summarizer] = {}
        self._guard = threading.Lock()

    # ------------------------------------------------------------ 摘要器

    def summarizer_for(self, model: str) -> Summarizer:
        key = str(model or "default")
        with self._guard:
            item = self._summarizers.get(key)
            if item is None:
                item = Summarizer(
                    model=key,
                    summarize_fn=self.summarize_fn,
                    cache_path=os.path.join(self.root, "cache", "summaries-%s.jsonl"
                                           % key.replace(os.sep, "_")),
                    max_tokens=self.policy.summary_max_tokens,
                    timeout_sec=self.policy.summary_timeout_sec,
                    summary_input_max_tokens=self.policy.summary_input_max_tokens,
                    clock=self._clock,
                    cache_write_allowed_fn=self._cache_write_allowed_fn,
                )
                self._summarizers[key] = item
            return item

    def ctx_size(self, model: str) -> int:
        if self.model_ctx_fn is not None:
            try:
                return int(self.model_ctx_fn(model))
            except Exception:  # noqa: BLE001
                pass
        return 131072

    # ------------------------------------------------------------ 归档

    def _archive_segment(self, session_id: str, txid: str, model: str,
                         segment: Sequence[Dict[str, Any]], *, block: str = "",
                         chain_key: str = "", meta: Optional[Dict[str, Any]] = None,
                         source_revision: int = 0, target_revision: int = 0
                         ) -> Tuple[str, Dict[str, Any]]:
        """写一个不可变归档对象并复核 checksum（§10.1 第 3、4 步）。"""
        archive_id = "%s-%s" % (txid[:8], uuid.uuid4().hex[:8])
        # ── 意图日志：**先**把「打算写哪个归档对象」记进 WAL，再写对象文件。
        #    崩溃落在「对象已落盘、WAL 还没记这个 id」这个窗口时，重启后仍知道
        #    原文写在哪 ⇒ recover() 能把它落进保护清单 ⇒ 清理器不回收 ⇒ 原文找得回。
        #    没有这一步，窗口期崩溃就等于永久丢原文（ADR-008 §验证方法）。
        self.wal.append(WALRecord(
            transaction_id=txid, session_id=session_id, state=STATE_PREPARING,
            source_revision=source_revision, target_revision=target_revision,
            detail={"stage": "archive_planned", "archives": [archive_id]}))
        obj = ArchiveObject(
            archive_id=archive_id,
            session_id=session_id,
            transaction_id=txid,
            created_at=self._clock(),
            model=model,
            block=block,
            chain_key=chain_key,
            messages=[m for m in segment if isinstance(m, dict)],
            meta=dict(meta or {}),
        )
        written = self.archive.write(obj)
        check = self.archive.verify(session_id, written.archive_id)
        # 归档一落盘就写 WAL（ARCHIVED）——否则「对象写完、进程被杀」这个点位
        # 在重启后无从得知曾存在哪些归档对象，原文就真的找不回来了（ADR-008）。
        # revision 必须带上真实值：recover() 用 target_revision 判断「是否已提交」，
        # 写成 0 会被误判成「指针已到目标版本 ⇒ 提交」。
        self.wal.append(WALRecord(
            transaction_id=txid, session_id=session_id, state=STATE_ARCHIVED,
            source_revision=source_revision, target_revision=target_revision,
            detail={"stage": "archive", "archives": [written.archive_id],
                    "checksum": check.get("checksum"), "bytes": written.byte_size}))
        if not check.get("ok"):
            raise RuntimeError("归档校验失败：%s（%s）" % (written.archive_id, check.get("reason")))
        return written.archive_id, {"checksum": check.get("checksum"), "bytes": written.byte_size}

    # ---------------------------------------------------- 归档保护（崩溃恢复）

    @staticmethod
    def _safe_name(session_id: str) -> str:
        return "".join(ch if (ch.isalnum() or ch in "-_.") else "_"
                       for ch in str(session_id or "default")) or "default"

    def _protection_path(self, session_id: str) -> str:
        return os.path.join(self.root, "recovery",
                            "protected-%s.json" % self._safe_name(session_id))

    def load_protected_archives(self, session_id: str) -> List[str]:
        """崩溃后被回滚的事务留下的归档对象 id（清理器必须保着它们）。

        事务在「归档写完、Manifest 还没提交」时崩溃 ⇒ 归档对象成了孤儿。
        但那些原文正是用户还没被告知已被压缩掉的内容 —— 一旦本轮已经返回过
        压缩结果，原文就只能靠召回找回。因此回滚时把归档 id 落到保护清单里，
        清理器不得回收（ADR-008 §验证方法：「重启后……原文可从归档找回」）。
        """
        path = self._protection_path(session_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        return [str(x) for x in (data.get("archives") or []) if x]

    def protect_archives(self, session_id: str, archive_ids: Sequence[str]) -> List[str]:
        """把归档 id 追加进保护清单（幂等）。

        原子切换走基础设施层共享原语 `replace_with_retry()`：Windows 上目标
        文件正被另一个 replace 独占时，落败方会拿到 `PermissionError:
        [WinError 5]`，由原语做有限次退避重试（重试耗尽仍原样抛出，不吞错）。
        """
        current = self.load_protected_archives(session_id)
        merged = list(current)
        for archive_id in archive_ids or []:
            if archive_id and archive_id not in merged:
                merged.append(archive_id)
        if merged == current:
            return current
        path = self._protection_path(session_id)
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        payload = {"session_id": session_id, "archives": merged,
                   "updated_at": self._clock()}
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=1)
                handle.flush()
                os.fsync(handle.fileno())
            replace_with_retry(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return merged

    # ------------------------------------------------------------ 质量门禁

    @staticmethod
    def _protected_items(messages: Sequence[Dict[str, Any]], *, anchor_max_tokens: int
                         ) -> List[Dict[str, str]]:
        """保护项：system prompt、最初任务目标、最近对话。"""
        items: List[Dict[str, str]] = []
        head = []
        for message in messages:
            if message.get("role") == "system" and len(head) < 2:
                head.append(message)
            else:
                break
        for message in head:
            text = message_full_text(message)
            if text.strip():
                items.append({"kind": "system", "text": text})
        anchor = goal_anchor(messages, max_tokens=anchor_max_tokens)
        if anchor is not None:
            items.append({"kind": "goal", "text": message_full_text(anchor)})
        return items

    # ------------------------------------------------------------ 压缩主流程

    def normalize(self, raw: bytes) -> Optional[bytes]:
        """只做前置规范化（合并多条 system），不压缩。

        供数据面在**压缩被关闭**时使用：Qwen 系 chat template 对任何非第 0 条的
        system 消息直接 `raise_exception('System message must be at the beginning.')`
        ⇒ 整请求 500。关压缩 ≠ 放过非法模板。

        返回规范化后的请求体；无需改动时返回 None（调用方原样转发）。
        """
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(body, dict):
            return None
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return None
        merged = merge_leading_systems(messages)
        if merged is messages:
            return None
        new_body = dict(body)
        new_body["messages"] = merged
        try:
            return json.dumps(new_body, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return None

    def compact(self, raw: bytes, *, session_id: str, model: str,
                max_tokens: int = 0, ctx_size: int = 0) -> CompactOutcome:
        """按 §10.1 八步事务压缩一次请求。失败一律保留原会话（返回原 body）。"""
        self.stats["transactions"] += 1
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.stats["skipped"] += 1
            return CompactOutcome(body=raw, info={"skipped": "not_json"})
        if not isinstance(body, dict):
            return CompactOutcome(body=raw, info={"skipped": "not_object"})
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            self.stats["skipped"] += 1
            return CompactOutcome(body=raw, info={"skipped": "too_few_messages"})

        # ── 前置规范化：多条 system 必须合成第 0 条一条。
        #    Qwen 系 chat template 对任何非第 0 条的 system 消息直接
        #    `raise_exception('System message must be at the beginning.')` ⇒ 整请求 500。
        #    V1 口径（watchdog_service.merge_leading_systems）在此处做；V2 沿用，
        #    且**只改 messages 数组**，其余字段（model/tools/stream…）原样保留，
        #    避免无谓地破坏前缀缓存。
        #    ※ 规范化与「是否压缩」解耦：policy.enabled=False 时同样要做规范化，
        #      否则关掉压缩反而让上游模板直接 500（关压缩 ≠ 放过非法模板）。
        messages = merge_leading_systems(messages)
        merged = messages is not body.get("messages")
        if merged:
            body = dict(body)
            body["messages"] = messages
            # 归一化后的 body 要作为「未压缩时的返回值」—— 否则下游模板仍会
            # 因为第 0 条以外的 system 消息直接 500（跳过压缩 ≠ 跳过规范化）。
            try:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                merged = False
        if merged:
            self.stats["normalized"] = int(self.stats.get("normalized") or 0) + 1

        # 规范化之后再看条数：原本 [sysA, sysB] 只有两条 system 时，
        # 合并后会变成一条 —— 若按合并前的条数判定就会把**未规范化的** body
        # 原样返回给上游，Qwen 模板照样 500（先规范化、后判条数）。
        if len(messages) < 2:
            self.stats["skipped"] += 1
            info = {"skipped": "too_few_messages"}
            if merged:
                info["normalized"] = True
            return CompactOutcome(body=raw, info=info)

        if not self.policy.enabled:
            self.stats["skipped"] += 1
            info: Dict[str, Any] = {"skipped": "policy_disabled"}
            if merged:
                info["normalized"] = True
            return CompactOutcome(body=raw, info=info)

        # §14 容量保护：磁盘低于保留水位时冻结**新压缩事务**（规范化已完成，
        # 原会话照常推理）。与 policy_disabled 同构：不开事务、不留 WAL。
        if self._capacity_gate is not None:
            try:
                compaction_allowed = bool(self._capacity_gate())
            except Exception:  # noqa: BLE001 — 闸门故障按允许处理
                compaction_allowed = True
            if not compaction_allowed:
                self.stats["skipped"] += 1
                self.stats["capacity_frozen"] = int(
                    self.stats.get("capacity_frozen") or 0) + 1
                info = {"skipped": "capacity_frozen"}
                if merged:
                    info["normalized"] = True
                return CompactOutcome(body=raw, info=info)

        ctx = int(ctx_size or self.ctx_size(model))
        budget = self.policy.budget(ctx, max_tokens)
        line = self.policy.trigger_line(ctx, max_tokens)

        approx = approx_messages_tokens(messages, body, self.config)
        if approx < line * 0.7:
            self.stats["skipped"] += 1
            return CompactOutcome(body=raw, info={"skipped": "below_early_exit",
                                                  "approx_tokens": approx, "line": line})
        used = exact_tokens(messages, body, tokenizer=self.tokenizer, config=self.config) or approx
        if used <= line:
            self.stats["skipped"] += 1
            return CompactOutcome(body=raw, info={"skipped": "below_line",
                                                  "trigger_tokens": used, "line": line})

        with self.locks.get(session_id):
            try:
                return self._run_transaction(raw, body, messages, session_id=session_id,
                                             model=model, budget=budget, line=line,
                                             used=used)
            except RevisionConflict as exc:
                self.stats["aborted"] += 1
                return CompactOutcome(body=raw, info={"aborted": "revision_conflict",
                                                      "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 —— 任何异常都保留原会话
                self.stats["aborted"] += 1
                return CompactOutcome(body=raw, info={"aborted": type(exc).__name__,
                                                      "error": str(exc)})

    # ------------------------------------------------------------ 事务体

    def _run_transaction(self, raw: bytes, body: Dict[str, Any],
                         messages: Sequence[Dict[str, Any]], *, session_id: str,
                         model: str, budget: int, line: int, used: int) -> CompactOutcome:
        txid = uuid.uuid4().hex
        source_revision = self.manifests.current_revision(session_id)
        target_revision = source_revision + 1
        started = self._clock()

        self.wal.append(WALRecord(
            transaction_id=txid, session_id=session_id, state=STATE_PREPARING,
            source_revision=source_revision, target_revision=target_revision,
            ts=started, detail={"trigger_tokens": used, "line": line, "model": model}))

        archive_refs: List[str] = []
        archive_meta: List[Dict[str, Any]] = []
        try:
            new_messages, summary_text, method, degraded, info = self._compress(
                messages, session_id=session_id, model=model, budget=budget, line=line,
                body=body, txid=txid, archive_refs=archive_refs, archive_meta=archive_meta,
                source_revision=source_revision, target_revision=target_revision)
        except Exception as exc:  # noqa: BLE001
            self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                      state=STATE_ABORTED, source_revision=source_revision,
                                      target_revision=target_revision,
                                      detail={"stage": "archive_or_summary",
                                              "error": "%s %s" % (type(exc).__name__, exc)}))
            self.stats["aborted"] += 1
            return CompactOutcome(body=raw, info={"aborted": "archive_or_summary",
                                                  "error": str(exc)})

        # ── 第 6 步：质量门禁（确定性检查为基础）
        protected = self._protected_items(messages, anchor_max_tokens=int(self.ac.get("anchor_max_tokens", 2000)))
        quality = evaluate(summary_text, new_messages,
                           source_messages=messages, protected=protected,
                           method=method, require_sections=not degraded)
        if not quality.ok and not self.policy.strict_quality:
            # 非严格模式：只允许「摘要文本不合六段格式」这一类**语义**失败降级。
            # 结构非法 / 保护项丢失 / tool 配对断裂**一律不许降级**——
            # 那是真丢信息或会让上游模板 500，提交了比不提交更糟。
            soft = [reason for reason in quality.failures
                    if reason.startswith("缺少摘要段落标题")
                    or reason.startswith("摘要段落顺序不对")]
            if soft and len(soft) == len(quality.failures):
                summary_text = dropped_digest(messages) or default_skeleton(messages)
                method = "skeleton+fallback"
                degraded = True
                quality = evaluate(summary_text, new_messages,
                                   source_messages=messages, protected=protected,
                                   method="fallback", require_sections=True)
                quality.warn("非严格模式：摘要不合六段格式，已换确定性骨架摘要")
        if not quality.ok:
            self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                      state=STATE_ABORTED, source_revision=source_revision,
                                      target_revision=target_revision,
                                      detail={"stage": "quality_gate",
                                              "failures": list(quality.failures)}))
            self.stats["aborted"] += 1
            return CompactOutcome(body=raw, info={"aborted": "quality_gate",
                                                  "quality": quality.to_dict()})

        # ── 第 7 步：写新不可变 Manifest（先写对象，后切指针）
        self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                  state=STATE_ARCHIVED, source_revision=source_revision,
                                  target_revision=target_revision,
                                  detail={"archives": list(archive_refs),
                                          "method": method, "degraded": degraded}))
        self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                  state=STATE_SUMMARY_READY, source_revision=source_revision,
                                  target_revision=target_revision,
                                  detail={"tokens_after": approx_messages_tokens(new_messages, body,
                                                                                 self.config)}))

        manifest = Manifest(
            session_id=session_id,
            revision=target_revision,
            transaction_id=txid,
            created_at=self._clock(),
            source_revision=source_revision,
            summary=summary_text,
            summary_method=method,
            archive_refs=list(archive_refs),
            block_count=int(info.get("n_blocks") or 0),
            dropped_messages=int(info.get("dropped") or 0),
            tokens_before=int(used),
            tokens_after=int(approx_messages_tokens(new_messages, body, self.config)),
            extra={"degraded": bool(degraded), "quality": quality.to_dict(),
                   "info": {k: v for k, v in info.items() if k != "quality"}},
        )
        try:
            self.manifests.commit(manifest, expected_source_revision=source_revision)
        except RevisionConflict as exc:
            self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                      state=STATE_RECOVERY_REQUIRED,
                                      source_revision=source_revision,
                                      target_revision=target_revision,
                                      detail={"error": str(exc)}))
            self.stats["aborted"] += 1
            return CompactOutcome(body=raw, info={"aborted": "revision_conflict",
                                                  "error": str(exc)})

        # ── 第 8 步：指针已切换 ⇒ COMMITTED
        self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                  state=STATE_COMMITTED, source_revision=source_revision,
                                  target_revision=target_revision,
                                  detail={"manifest_revision": target_revision}))
        self.stats["committed"] += 1

        new_body = dict(body)
        new_body["messages"] = new_messages
        out = json.dumps(new_body, ensure_ascii=False).encode("utf-8")
        info.update({
            "method": method,
            "degraded": degraded,
            "revision": target_revision,
            "source_revision": source_revision,
            "transaction_id": txid,
            "archives": list(archive_refs),
            "quality": quality.to_dict(),
            "elapsed_sec": round(self._clock() - started, 2),
            "ts": _now_text(),
            "trigger_tokens": used,
            "after_tokens": manifest.tokens_after,
            "line": line,
        })
        return CompactOutcome(body=out, changed=True, committed=True, info=info)

    # ------------------------------------------------------------ 压缩实现

    def _compress(self, messages: Sequence[Dict[str, Any]], *, session_id: str,
                  model: str, budget: int, line: int, body: Dict[str, Any], txid: str,
                  archive_refs: List[str], archive_meta: List[Dict[str, Any]],
                  source_revision: int = 0, target_revision: int = 0
                  ) -> Tuple[List[Dict[str, Any]], str, str, bool, Dict[str, Any]]:
        """产出压缩后的消息、摘要文本、方法标记与信息。"""
        summarizer = self.summarizer_for(model)
        info: Dict[str, Any] = {}
        folded: Optional[List[Dict[str, Any]]] = None
        fold_info: Optional[FoldInfo] = None
        summary_text = ""
        method = "none"
        degraded = False

        # ── 阶段一：不可变历史块折叠（首选）
        if self.policy.blocks_enabled:
            folder = BlockFolder(
                os.path.join(self.root, "blocks"),
                summarize_fn=summarizer.summarize_transcript,
                archive_fn=lambda segment, sigs, bid=0, _m=model: self._archive_segment(
                    session_id, txid, _m, segment,
                    block="B%02d" % int(bid or 0),
                    chain_key="", meta={"sigs": list(sigs)},
                    source_revision=source_revision, target_revision=target_revision)[0],
                clock=self._clock,
            )
            try:
                folded, fold_info = folder.fold(
                    messages, session_id=session_id, model=model, ac=self.ac,
                    budget=budget, line=line,
                    token_est=lambda msgs: approx_messages_tokens(msgs, body, self.config),
                    anchor_max_tokens=int(self.ac.get("anchor_max_tokens", 2000)))
            except Exception as exc:  # noqa: BLE001 —— 块折叠异常退回滚动摘要
                info["blocks_error"] = "%s %s" % (type(exc).__name__, exc)
                folded = None

        if folded is not None and fold_info is not None:
            method = "blocks+%s" % fold_info.method
            summary_text = self._blocks_summary_text(session_id, fold_info)
            degraded = ("skeleton" in fold_info.method) or bool(fold_info.distilled)
            # 块归档对象必须进 Manifest 的 archive_refs —— 否则清理器会把它们当孤儿回收，
            # 哨兵召回就再也找不到原文了（§10.2 保留策略：只回收不被引用的对象）。
            for archive_id in fold_info.archive_ids:
                if archive_id not in archive_refs:
                    archive_refs.append(archive_id)
                    archive_meta.append({"kind": "block"})
            info.update(fold_info.to_dict())
            info["n_blocks"] = fold_info.n_blocks
        else:
            # ── 阶段一兜底：滚动摘要（V1 同款语义）
            rolled, roll_summary, roll_method, roll_degraded, roll_info = self._rolling_summary(
                messages, session_id=session_id, model=model, budget=budget, line=line,
                body=body, txid=txid, archive_refs=archive_refs, archive_meta=archive_meta,
                summarizer=summarizer,
                source_revision=source_revision, target_revision=target_revision)
            folded = rolled
            summary_text = roll_summary
            method = roll_method
            degraded = roll_degraded
            info.update(roll_info)

        # ── 阶段二：巨型单条（压完还超线）
        if self.policy.huge_message.enabled:
            folded, huge_info = self._huge_message(
                folded, session_id=session_id, model=model, line=line, body=body, txid=txid,
                archive_refs=archive_refs, archive_meta=archive_meta, summarizer=summarizer,
                source_revision=source_revision, target_revision=target_revision)
            info.update(huge_info)
            if huge_info.get("huge_chunks"):
                method = "+".join([method, "huge"]) if method != "none" else "huge"
                degraded = degraded or bool(huge_info.get("huge_degraded"))

        if not summary_text:
            summary_text = dropped_digest(messages) or default_skeleton(messages)
            method = "skeleton"
            degraded = True

        info["dropped"] = int(info.get("dropped") or 0)
        return list(folded), summary_text, method, degraded, info

    # ---------------------------------------------------------- 块摘要文本

    def _blocks_summary_text(self, session_id: str, fold_info: FoldInfo) -> str:
        """块模式下「摘要候选」= 各块正文（供 Manifest 与质量门禁使用）。"""
        if fold_info.block_texts:
            return "\n\n".join(text for text in fold_info.block_texts if text.strip())
        chunks: List[str] = []
        for archive_id in fold_info.archive_ids:
            try:
                archive = self.archive.read(session_id, archive_id)
            except Exception:  # noqa: BLE001
                continue
            for message in archive.messages:
                text = message_full_text(message) if isinstance(message, dict) else ""
                if text.strip():
                    chunks.append(text.strip())
        if chunks:
            return "\n\n".join(chunks)
        # 没有归档文本（纯复用的旧块）时用块摘要的稳定前缀占位
        return "【历史块折叠】已折叠 %d 段、共 %d 条历史" % (fold_info.n_blocks, fold_info.dropped)

    # ---------------------------------------------------------- 滚动摘要

    def _rolling_summary(self, messages: Sequence[Dict[str, Any]], *, session_id: str,
                         model: str, budget: int, line: int, body: Dict[str, Any],
                         txid: str, archive_refs: List[str], archive_meta: List[Dict[str, Any]],
                         summarizer: Summarizer,
                         source_revision: int = 0, target_revision: int = 0
                         ) -> Tuple[Optional[List[Dict[str, Any]]], str, str, bool, Dict[str, Any]]:
        """V1 `maybe_compact` 阶段一的等价实现（滚动摘要 + 原文归档）。"""
        keep_recent = int(self.ac.get("keep_recent_messages", self.policy.keep_recent_messages))
        out_msgs = list(messages)
        anchor = None
        info: Dict[str, Any] = {"rounds": 0, "dropped": 0}
        method = "none"
        summary_text = ""
        degraded = False

        for round_index in range(1, int(self.policy.max_rounds) + 1):
            head: List[Dict[str, Any]] = []
            index = 0
            while index < len(out_msgs) and out_msgs[index].get("role") == "system" and len(head) < 2:
                head.append(out_msgs[index])
                index += 1
            if anchor is None:
                anchor = goal_anchor(out_msgs[index:])
            anchor_here = (anchor is not None and index < len(out_msgs)
                           and out_msgs[index] is anchor)
            start = index + 1 if anchor_here else index
            last = out_msgs[-1]
            cut_at = len(out_msgs) - 1 - keep_recent
            if cut_at - start <= 0:
                break
            to_summarize = out_msgs[start:cut_at]

            # ── 归档优先（§10.1 第 3/4 步在摘要之前）：
            #    原文先落不可变归档对象并复核 checksum，**再**去写摘要。
            #    归档失败直接抛出（上层 ABORTED，保留原会话）——
            #    绝不出现「有摘要、无原文」的段落（那会让原文不可找回）。
            try:
                archive_id, meta = self._archive_segment(
                    session_id, txid, model, to_summarize, block="",
                    meta={"kind": "rolling", "round": round_index},
                    source_revision=source_revision, target_revision=target_revision)
                archive_refs.append(archive_id)
                archive_meta.append(meta)
            except Exception as exc:  # noqa: BLE001
                # 归档失败 ⇒ 不提交（保留原会话）
                raise RuntimeError("滚动摘要归档失败：%s" % exc)

            sigs = summarizer.signatures(to_summarize)
            prev_digest, covered = summarizer.digest_lookup(sigs)
            if covered > len(to_summarize):
                prev_digest, covered = "", 0
            fresh = to_summarize[covered:]

            parts: List[str] = []
            if anchor_here:
                parts.append("user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：%s"
                             % message_full_text(anchor))
            if prev_digest:
                parts.append("以下是这段历史更早部分的既有摘要（不要重复它，只需在末尾补充新增内容）：\n%s"
                             % prev_digest)
            if fresh:
                parts.extend("%s: %s" % (m.get("role"), message_full_text(m)) for m in fresh)
            transcript = clip_by_tokens("\n".join(parts),
                                        min(int(budget * 0.6),
                                            int(self.ac.get("summary_input_max_tokens", 60000))))
            if not fresh and prev_digest:
                summary, method = prev_digest, "reuse"
            else:
                result: SummarizeResult = summarizer.summarize_transcript(transcript)
                summary = result.text or ""
                method = result.method if summary else "trim"
                if summary and prev_digest:
                    summary = (prev_digest.rstrip() + "\n\n[其后新增 %d 条的摘要]\n" % len(fresh)
                               + summary.strip())
                    method = method + "+append"
                if result.degraded:
                    degraded = True

            if summary:
                summarizer.digest_store(sigs, summary)
            else:
                summary = dropped_digest(to_summarize) or default_skeleton(to_summarize)
                method = "skeleton"
                degraded = True

            if summary:
                marker = ("[上下文自动压缩] 下面这段是较早 %d 条对话的交接摘要，"
                          "原文已移除以腾出上下文空间。请据此理解已完成的工作与约束：\n%s"
                          ) % (len(to_summarize), summary)
            else:
                marker = ("[上下文压缩] 较早 %d 条对话已被移除（摘要没写成，这里只列骨架，"
                          "细节已不可恢复，需要时重新读文件确认）。\n%s"
                          ) % (len(to_summarize), summary)
            middle = out_msgs[cut_at:-1]
            kept = ([anchor] + middle) if anchor is not None else middle
            out_msgs = self._head_with_marker(head, marker) + kept + [last]
            info["rounds"] = round_index
            info["dropped"] = int(info["dropped"]) + len(to_summarize)
            if approx_messages_tokens(out_msgs, body, self.config) <= line:
                break

        if not out_msgs:
            return None, "", "none", False, info
        return out_msgs, summary_text or summary, method, degraded, info

    @staticmethod
    def _head_with_marker(head: Sequence[Dict[str, Any]], marker: str) -> List[Dict[str, Any]]:
        """把压缩标记并进第 0 条 system（Qwen 模板只认第 0 条 system，否则 500）。"""
        if not head:
            return [{"role": "system", "content": marker}]
        first = dict(head[0])
        content = first.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        first["content"] = "%s\n\n%s" % (marker, content or "")
        return [first] + [dict(m) for m in head[1:]]

    # ---------------------------------------------------------- 巨型单条

    def _huge_message(self, messages: List[Dict[str, Any]], *, session_id: str, model: str,
                      line: int, body: Dict[str, Any], txid: str,
                      archive_refs: List[str], archive_meta: List[Dict[str, Any]],
                      summarizer: Summarizer,
                      source_revision: int = 0, target_revision: int = 0
                      ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """阶段二：历史压完仍超线 ⇒ 巨型单条 map-reduce 摘要。"""
        hm = self.policy.huge_message
        info: Dict[str, Any] = {"huge_chunks": 0, "huge_degraded": False}
        deadline = self._clock() + float(hm.budget_sec)
        for pass_index in (1, 2):
            if approx_messages_tokens(messages, body, self.config) <= line:
                break
            allow_system = (pass_index == 2) or not hm.touch_system_only_if_needed
            index = self._biggest_message_index(messages, hm.min_tokens, allow_system)
            if index is None:
                break
            original = messages[index]
            text = message_full_text(original)
            result = summarizer.summarize_huge(text, deadline=deadline,
                                               chunk_tokens=hm.chunk_tokens,
                                               max_chunks=hm.max_chunks,
                                               chunk_summary_tokens=hm.chunk_summary_tokens)
            try:
                archive_id, meta = self._archive_segment(
                    session_id, txid, model, [original], meta={"kind": "huge",
                                                               "index": index},
                    source_revision=source_revision, target_revision=target_revision)
                archive_refs.append(archive_id)
                archive_meta.append(meta)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("巨型消息归档失败：%s" % exc)
            trimmed = {k: v for k, v in original.items() if k != "tool_calls"}
            if result.text:
                messages[index] = dict(trimmed, content=(
                    "[上下文自动压缩] 原文过长已按 %d 段分别摘要再合并，"
                    "下面是它的摘要：\n%s" % (result.detail.get("chunks", 0), result.text)))
                info["huge_chunks"] += int(result.detail.get("chunks") or 0)
            else:
                messages[index] = dict(trimmed, content=clip_by_tokens(text, int(line * 0.7)))
                info["huge_degraded"] = True
        return messages, info

    @staticmethod
    def _biggest_message_index(messages: Sequence[Dict[str, Any]], min_tokens: int,
                                allow_system: bool) -> Optional[int]:
        best = None
        best_size = 0
        for index, message in enumerate(messages):
            if not allow_system and message.get("role") == "system":
                continue
            size = approx_tokens(message_full_text(message))
            if size > best_size:
                best = index
                best_size = size
        if best is None or best_size < int(min_tokens):
            return None
        return best

    # ------------------------------------------------------------ 召回

    def apply_recall(self, body: Dict[str, Any], session_id: str) -> Optional[Dict[str, Any]]:
        """哨兵召回：把找回的原文以一次性 user 消息追加到 messages 末尾。"""
        if not self.policy.recall_enabled:
            return None
        try:
            new_body, info = self.recall.apply(body, session_id)
        except Exception:  # noqa: BLE001 —— 召回失败不得影响推理
            return None
        if info and info.get("injected"):
            self.stats["recalls"] += 1
            return {"body": new_body, "info": info}
        return None

    # ------------------------------------------------------------ 启动恢复

    def recover(self) -> Dict[str, Any]:
        """启动恢复：按 WAL + Manifest 证据确定性提交或回滚（§10.2 第 6 条）。

        回滚语义的关键点：**回滚不等于删除原文**。事务在「归档已写、Manifest 未提交」
        时崩溃，原文对象就成了孤儿；若此时被清理器回收，压缩结果已经返回给用户，
        原文就永久找不回来了（ADR-008 §验证方法要求「重启后……原文可从归档找回」）。
        因此回滚时把该事务写下的归档 id 落进保护清单，清理器不得回收它们。
        """
        result = {"scanned": 0, "committed": 0, "rolled_back": 0, "aborted": 0,
                  "protected_archives": 0, "details": []}
        pending = self.wal.pending()
        for txid, record in pending.items():
            result["scanned"] += 1
            session_id = record.session_id
            try:
                current = self.manifests.current(session_id)
            except ManifestError as exc:
                self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                          state=STATE_RECOVERY_REQUIRED,
                                          source_revision=record.source_revision,
                                          target_revision=record.target_revision,
                                          detail={"error": "current_unreadable: %s" % exc}))
                result["aborted"] += 1
                result["details"].append({"txid": txid, "action": "recovery_required",
                                          "reason": str(exc)})
                continue
            current_revision = current.revision if current else 0
            if current_revision >= record.target_revision > 0:
                # 指针已指向（或超过）目标版本 ⇒ 事务其实已完成，补 COMMITTED
                self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                          state=STATE_COMMITTED,
                                          source_revision=record.source_revision,
                                          target_revision=record.target_revision,
                                          detail={"recovered": True,
                                                  "reason": "manifest_already_at_target"}))
                result["committed"] += 1
                result["details"].append({"txid": txid, "action": "commit",
                                          "revision": current_revision})
                continue
            # 未提交 ⇒ 回滚到 source_revision（归档对象留作孤儿，由清理器回收）
            rolled = None
            if record.source_revision and current_revision != record.source_revision:
                rolled = self.manifests.rollback_to(session_id, record.source_revision)
            # 收集该事务写下的全部归档 id（含 ARCHIVED 记录里的），落进保护清单。
            archives = self._transaction_archives(session_id, txid)
            if archives:
                try:
                    self.protect_archives(session_id, archives)
                except OSError as exc:
                    self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                              state=STATE_RECOVERY_REQUIRED,
                                              source_revision=record.source_revision,
                                              target_revision=record.target_revision,
                                              detail={"error": "protect_failed: %s" % exc}))
            self.wal.append(WALRecord(transaction_id=txid, session_id=session_id,
                                      state=STATE_ABORTED,
                                      source_revision=record.source_revision,
                                      target_revision=record.target_revision,
                                      detail={"recovered": True, "action": "rollback",
                                              "rolled_back_to": rolled,
                                              "protected_archives": archives,
                                              "reason": "no_manifest_at_target"}))
            result["rolled_back"] += 1
            result["protected_archives"] += len(archives)
            result["details"].append({"txid": txid, "action": "rollback",
                                      "rolled_back_to": rolled,
                                      "protected_archives": archives})
        self.stats["recovered"] += result["committed"] + result["rolled_back"]
        return result

    def _transaction_archives(self, session_id: str, txid: str) -> List[str]:
        """某事务在 WAL 里登记过的全部归档 id（按出现顺序去重）。"""
        out: List[str] = []
        for record in self.wal.read(session_id):
            if record.transaction_id != txid:
                continue
            for archive_id in (record.detail or {}).get("archives") or []:
                archive_id = str(archive_id)
                if archive_id and archive_id not in out:
                    out.append(archive_id)
        return out

    # ------------------------------------------------------------ 归档清理

    def collect_garbage(self, session_id: str, *, backup_verified: bool = False) -> Dict[str, Any]:
        """归档回收：只有「不被任何 Manifest 引用」**且**「备份校验通过」才回收（§10.2 清理条）。

        被保护清单里的归档对象（崩溃回滚留下的原文）同样**不得**回收——
        压缩结果可能已经返回给用户，原文是它唯一的找回途径。
        """
        if not backup_verified:
            return {"removed": [], "skipped": "backup_not_verified"}
        referenced = self.manifests.referenced_archive_refs(session_id)
        protected = self.load_protected_archives(session_id)
        keep = set(referenced) | set(protected)
        removed = self.archive.collect_garbage(session_id, keep)
        return {"removed": removed, "referenced": referenced,
                "protected": protected, "kept": len(keep)}
