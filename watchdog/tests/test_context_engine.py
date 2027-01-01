# -*- coding: utf-8 -*-
"""Context Engine 事务语义 + ADR-008 五点崩溃注入的单元测试。

运行：python -m unittest watchdog.tests.test_context_engine -v

覆盖范围：

- 事务主路径：WAL 状态序列 PREPARING → ARCHIVED → SUMMARY_READY → COMMITTED、
  不可变归档对象 + SHA256 边车、Manifest 指针原子切换、revision 递增；
- 失败语义：归档失败 / 质量门禁失败 ⇒ ABORTED 且**保留原会话**（请求体原样返回）；
- 前置规范化：多条 system 必须合成第 0 条一条（Qwen 模板硬要求），
  **即使跳过压缩也要生效**；
- 并发防护：revision CAS 冲突 ⇒ aborted=revision_conflict + WAL RECOVERY_REQUIRED；
- 召回：哨兵 `【RECALL block=B01】` ⇒ 原文一次性注入 + ledger 去重（不重复注入）；
- 归档回收：只有「不被任何 Manifest 引用」**且**「备份校验通过」才回收；
  崩溃回滚落进保护清单的归档对象不得回收；
- **ADR-008 §验证方法**：在 PREPARE 后 / 归档写中 / checksum 后 / 摘要写出 /
  Manifest 切换前 五个点位 kill ⇒ 重启后会话可读、原文可从归档找回、无半状态。

所有用例都在 tmpdir 里跑，**不依赖**线上真实数据。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.context.archive import ArchiveObject, ArchiveStore  # noqa: E402
from watchdog.context.engine import ContextEngine  # noqa: E402
from watchdog.context.manifest import Manifest, ManifestStore, RevisionConflict  # noqa: E402
from watchdog.context.policy import CompactPolicy  # noqa: E402
from watchdog.context.wal import (  # noqa: E402
    STATE_ABORTED,
    STATE_ARCHIVED,
    STATE_COMMITTED,
    STATE_PREPARING,
    STATE_RECOVERY_REQUIRED,
    STATE_SUMMARY_READY,
    TERMINAL_STATES,
)

SESSION = "s1"
MODEL = "strata-test"
CTX = 2000

#: 原文标记：用来验证「原文可从归档找回」
MARKER = "原始证据-ALPHA"

#: 合格的六段交接摘要（质量门禁按这个顺序逐段找标题）
SIX_SECTION = (
    "【任务目标】把压缩事务做完。\n"
    "【未了请求】用户原话：保持原文可找回。\n"
    "【硬约束】不得丢原文。\n"
    "【已完成】已完成第 1 步。\n"
    "【当前进度】正在折叠历史块。\n"
    "【下一步】写测试并提交。\n"
)


class _Crash(BaseException):
    """模拟「进程被 kill」。

    刻意继承 `BaseException` 而不是 `Exception`：引擎内部的
    `except Exception`（归档失败 / 质量门禁失败 ⇒ ABORTED）**不能**捕获它，
    否则崩溃就被「干净地回滚」掉了，测不到真正的半状态。
    """


def _filler(index: int) -> str:
    return "第 %d 条 %s %s" % (index, MARKER, "这是一段用于压测的历史对话内容。" * 40)


def _messages(count: int = 16) -> list:
    """一组长会话消息：1 条 system + 16 条 user/assistant 交替。"""
    out = [{"role": "system", "content": "你是一个只会照做的执行代理。" + MARKER}]
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        out.append({"role": role, "content": _filler(index)})
    return out


def _text_of(message) -> str:
    content = message.get("content") if isinstance(message, dict) else message
    if isinstance(content, list):
        return " ".join(str(part.get("text") or "") for part in content
                        if isinstance(part, dict))
    return str(content or "")


class ContextEngineTestCase(unittest.TestCase):
    """公共脚手架：tmpdir + 可配置引擎 + 崩溃注入器。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ctx-engine-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ac_config = {
            "enabled": True,
            "trigger_ratio": 0.9,
            "keep_recent_messages": 2,
            "blocks_enabled": False,
            "recall_enabled": True,
            "strict_quality": True,
        }

    # ------------------------------------------------------------ 脚手架

    def _engine(self, *, summary: str = SIX_SECTION, root: str = "",
                **ac_overrides) -> ContextEngine:
        ac = dict(self.ac_config)
        ac.update(ac_overrides)
        config = {"proxy": {"auto_compact": ac}}
        policy = CompactPolicy.from_config(config)
        return ContextEngine(root or self.root, policy=policy, config=config,
                              summarize_fn=lambda text: summary)

    @staticmethod
    def _raw(messages=None) -> bytes:
        body = {"model": MODEL, "messages": messages if messages is not None else _messages()}
        return json.dumps(body, ensure_ascii=False).encode("utf-8")

    # ------------------------------------------------------------ 崩溃注入

    def _inject_crash(self, engine: ContextEngine, point: str) -> None:
        """把引擎改造成「在指定点位死掉」。"""
        if point == "after_prepare":
            def boom(*args, **kwargs):
                raise _Crash("kill after PREPARE")
            engine._compress = boom

        elif point == "during_archive_write":
            original_write = engine.archive.write

            def crashing_write(archive, **kwargs):
                original_write(archive, **kwargs)      # 对象已落盘
                raise _Crash("kill during archive write")
            engine.archive.write = crashing_write

        elif point == "after_checksum":
            original_verify = engine.archive.verify

            def crashing_verify(session_id, archive_id):
                original_verify(session_id, archive_id)  # checksum 已算完
                raise _Crash("kill after checksum")
            engine.archive.verify = crashing_verify

        elif point == "after_summary":
            original_compress = engine._compress

            def crashing_compress(*args, **kwargs):
                original_compress(*args, **kwargs)      # 摘要已产出
                raise _Crash("kill after summary")
            engine._compress = crashing_compress

        elif point == "before_manifest_switch":
            def crashing_commit(manifest, **kwargs):
                engine.manifests.write_manifest(manifest)  # 对象写了，指针没切
                raise _Crash("kill before manifest switch")
            engine.manifests.commit = crashing_commit

        else:
            raise ValueError("未知崩溃点位：%s" % point)

    # ------------------------------------------------------------ 断言工具

    def _archives_containing(self, engine: ContextEngine, needle: str) -> list:
        found = []
        for archive_id in engine.archive.list_objects(SESSION):
            try:
                obj = engine.archive.read(SESSION, archive_id)
            except Exception:  # noqa: BLE001
                continue
            for message in obj.messages:
                if needle in _text_of(message):
                    found.append(archive_id)
                    break
        return found

    def _assert_no_half_state(self, engine: ContextEngine) -> None:
        """WAL 必须收尾到终态；指针必须指向一个完整可读的 Manifest。"""
        for txid, records in engine.wal.transactions(SESSION).items():
            self.assertIn(records[-1].state, TERMINAL_STATES,
                          "事务 %s 未收尾：%s" % (txid, records[-1].state))
        current = engine.manifests.current(SESSION)
        if current is not None:
            self.assertGreaterEqual(current.revision, 1)
            self.assertTrue(current.transaction_id)

    # ============================================================ 事务主路径

    def test_commit_writes_archive_manifest_and_wal(self) -> None:
        engine = self._engine()
        outcome = engine.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)

        self.assertTrue(outcome.changed)
        self.assertTrue(outcome.committed)
        self.assertEqual(outcome.info["revision"], 1)
        self.assertEqual(outcome.info["source_revision"], 0)
        self.assertTrue(outcome.info["archives"])

        # WAL 状态序列
        states = [record.state for record in engine.wal.read(SESSION)]
        self.assertEqual(states[0], STATE_PREPARING)
        self.assertIn(STATE_ARCHIVED, states)
        self.assertIn(STATE_SUMMARY_READY, states)
        self.assertEqual(states[-1], STATE_COMMITTED)

        # 归档对象 + SHA256 边车
        for archive_id in outcome.info["archives"]:
            check = engine.archive.verify(SESSION, archive_id)
            self.assertTrue(check["ok"], check["reason"])
            self.assertTrue(os.path.exists(engine.archive.checksum_path(SESSION, archive_id)))

        # Manifest 指针
        current = engine.manifests.current(SESSION)
        self.assertIsNotNone(current)
        self.assertEqual(current.revision, 1)
        self.assertEqual(current.archive_refs, list(outcome.info["archives"]))
        self.assertEqual(current.source_revision, 0)

        # 压缩后消息确实变短，且 system/锚点仍在
        body = json.loads(outcome.body.decode("utf-8"))
        messages = body["messages"]
        self.assertLess(len(messages), 17)
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn(MARKER, _text_of(messages[0]))

    def test_original_is_archived_and_recoverable(self) -> None:
        engine = self._engine()
        outcome = engine.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        found = self._archives_containing(engine, MARKER)
        self.assertTrue(found, "压缩后原文必须留在不可变归档对象里")
        self.assertTrue(set(found) & set(outcome.info["archives"]))

    # ============================================================ 失败语义

    def test_archive_failure_aborts_and_keeps_session(self) -> None:
        engine = self._engine()

        def boom(archive, **kwargs):
            raise OSError("磁盘写满")

        engine.archive.write = boom
        raw = self._raw()
        outcome = engine.compact(raw, session_id=SESSION, model=MODEL, ctx_size=CTX)

        self.assertFalse(outcome.committed)
        self.assertEqual(outcome.info["aborted"], "archive_or_summary")
        self.assertEqual(outcome.body, raw, "失败必须原样返回请求体（保留原会话）")
        self.assertEqual(engine.manifests.current_revision(SESSION), 0)
        states = [record.state for record in engine.wal.read(SESSION)]
        self.assertEqual(states[-1], STATE_ABORTED)

    def test_quality_gate_aborts_and_keeps_session(self) -> None:
        engine = self._engine(summary="这段摘要没有六段标题")
        raw = self._raw()
        outcome = engine.compact(raw, session_id=SESSION, model=MODEL, ctx_size=CTX)

        self.assertFalse(outcome.committed)
        self.assertEqual(outcome.info["aborted"], "quality_gate")
        self.assertTrue(any("缺少摘要段落标题" in reason
                            for reason in outcome.info["quality"]["failures"]))
        self.assertEqual(outcome.body, raw)
        self.assertEqual(engine.manifests.current_revision(SESSION), 0)

    def test_below_trigger_line_is_skipped_without_transaction(self) -> None:
        engine = self._engine()
        raw = self._raw([{"role": "system", "content": "简短"},
                         {"role": "user", "content": "你好"}])
        outcome = engine.compact(raw, session_id=SESSION, model=MODEL, ctx_size=CTX)

        self.assertFalse(outcome.changed)
        self.assertIn(outcome.info["skipped"], ("below_early_exit", "below_line"))
        self.assertEqual(outcome.body, raw)
        self.assertEqual(engine.wal.read(SESSION), [])

    # ============================================================ 规范化

    def test_merge_leading_systems_applies_even_when_skipped(self) -> None:
        engine = self._engine()
        messages = [{"role": "system", "content": "甲"},
                    {"role": "system", "content": "乙"},
                    {"role": "user", "content": "你好"}]
        raw = json.dumps({"model": MODEL, "messages": messages},
                         ensure_ascii=False).encode("utf-8")
        outcome = engine.compact(raw, session_id=SESSION, model=MODEL, ctx_size=CTX)

        body = json.loads(outcome.body.decode("utf-8"))
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("甲", body["messages"][0]["content"])
        self.assertIn("乙", body["messages"][0]["content"])
        self.assertEqual(body["messages"][1]["role"], "user")
        self.assertEqual(engine.stats["normalized"], 1)

    # ============================================================ 并发防护

    def test_revision_conflict_does_not_overwrite(self) -> None:
        engine_a = self._engine()
        engine_b = self._engine()

        # engine_a 先提交一版（revision 1）
        first = engine_a.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        self.assertTrue(first.committed)

        # engine_b 拿着过期的 source_revision（0）提交 ⇒ CAS 失败
        engine_b.manifests.current_revision = lambda session_id: 0
        second = engine_b.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)

        self.assertFalse(second.committed)
        self.assertEqual(second.info["aborted"], "revision_conflict")
        states = [record.state for record in engine_b.wal.read(SESSION)]
        self.assertIn(STATE_RECOVERY_REQUIRED, states)
        # engine_a 的版本没被覆盖
        self.assertEqual(engine_a.manifests.current(SESSION).revision, 1)

    def test_manifest_store_cas_raises(self) -> None:
        store = ManifestStore(os.path.join(self.root, "manifests-cas"))
        manifest = Manifest(session_id=SESSION, revision=1, transaction_id="t1",
                            created_at=1.0)
        store.commit(manifest, expected_source_revision=0)
        with self.assertRaises(RevisionConflict):
            store.commit(Manifest(session_id=SESSION, revision=2, transaction_id="t2",
                                   created_at=2.0),
                         expected_source_revision=0)

    # ============================================================ 召回

    def test_recall_injects_original_once(self) -> None:
        engine = self._engine(blocks_enabled=True, block_min_tokens=50,
                              block_max_chunk_tokens=400,
                              block_summary_cap_ratio=0.6,
                              max_blocks_per_call=4, head_systems=1)
        outcome = engine.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        self.assertTrue(outcome.committed, outcome.info)

        # 块归档带 block 编号 ⇒ 召回能按块号找回原文
        blocks = [obj.block for obj in
                  (engine.archive.read(SESSION, aid)
                   for aid in engine.archive.list_objects(SESSION))]
        self.assertIn("B01", blocks)

        body = json.loads(outcome.body.decode("utf-8"))
        body["messages"].append({"role": "assistant",
                                  "content": "我把细节忘了。【RECALL block=B01】"})
        recalled = engine.apply_recall(body, SESSION)
        self.assertIsNotNone(recalled)
        self.assertIn("B01", recalled["info"]["injected"])
        injected = recalled["body"]["messages"][-1]
        self.assertEqual(injected["role"], "user")
        self.assertIn(MARKER, injected["content"])
        self.assertEqual(engine.stats["recalls"], 1)

        # ledger 去重：同一块不再重复注入
        again = engine.apply_recall(body, SESSION)
        self.assertIsNone(again)
        self.assertEqual(engine.stats["recalls"], 1)

    def test_recall_missing_block_is_noop(self) -> None:
        engine = self._engine()
        body = {"messages": [{"role": "assistant", "content": "【RECALL block=B07】"}]}
        self.assertIsNone(engine.apply_recall(body, SESSION))
        self.assertEqual(engine.stats["recalls"], 0)

    # ============================================================ 归档回收

    def test_collect_garbage_respects_reference_and_protection(self) -> None:
        engine = self._engine()
        outcome = engine.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        referenced = list(outcome.info["archives"])

        # 孤儿对象（不被任何 Manifest 引用）
        orphan = ArchiveObject(archive_id="orphan-1", session_id=SESSION,
                               transaction_id="tx-orphan", created_at=1.0,
                               messages=[{"role": "user", "content": "孤儿原文"}])
        engine.archive.write(orphan)
        # 保护清单里的对象（模拟崩溃回滚留下的原文）
        protected = ArchiveObject(archive_id="protected-1", session_id=SESSION,
                                  transaction_id="tx-protected", created_at=1.0,
                                  messages=[{"role": "user", "content": "受保护原文"}])
        engine.archive.write(protected)
        engine.protect_archives(SESSION, ["protected-1"])

        # 备份没校验 ⇒ 一律不回收
        skipped = engine.collect_garbage(SESSION, backup_verified=False)
        self.assertEqual(skipped["removed"], [])
        self.assertEqual(skipped["skipped"], "backup_not_verified")
        self.assertIn("orphan-1", engine.archive.list_objects(SESSION))

        # 备份校验通过 ⇒ 只回收「不被引用且不在保护清单」的
        result = engine.collect_garbage(SESSION, backup_verified=True)
        self.assertIn("orphan-1", result["removed"])
        self.assertNotIn("protected-1", result["removed"])
        for archive_id in referenced:
            self.assertNotIn(archive_id, result["removed"])
        self.assertIn("protected-1", engine.archive.list_objects(SESSION))
        self.assertNotIn("orphan-1", engine.archive.list_objects(SESSION))

    # ============================================================ ADR-008 崩溃注入

    def test_crash_injection_points(self) -> None:
        """五个点位 kill ⇒ 重启后会话可读、原文可从归档找回、无半状态。"""
        points = ["after_prepare", "during_archive_write", "after_checksum",
                  "after_summary", "before_manifest_switch"]
        for point in points:
            with self.subTest(point=point):
                self._assert_crash_point(point)

    def _assert_crash_point(self, point: str) -> None:
        # 每个崩溃点位必须用**独立的根目录**：否则上一个点位结尾的
        # 「崩溃后再压缩一次」会把 revision 提交到 1，污染下一个点位的
        # 初始状态（current_revision 断言会误判为「崩溃前就提交过」）。
        root = os.path.join(self.root, "crash-%s" % point)
        engine = self._engine(root=root)
        raw = self._raw()
        self._inject_crash(engine, point)

        # ── 崩溃：引擎来不及返回任何结果
        with self.assertRaises(_Crash):
            engine.compact(raw, session_id=SESSION, model=MODEL, ctx_size=CTX)

        # 崩溃瞬间：指针没动（事务没提交 ⇒ 没切版本）
        self.assertEqual(engine.manifests.current_revision(SESSION), 0)
        records = engine.wal.read(SESSION)
        self.assertTrue(records, "崩溃前至少应有 PREPARING 记录")
        txid = records[-1].transaction_id

        # ── 重启：新实例读同一份磁盘状态
        restarted = self._engine(root=root)
        report = restarted.recover()
        self.assertEqual(report["scanned"], 1)
        self.assertEqual(report["committed"], 0, "未提交的事务不得被补提交")
        self.assertEqual(report["rolled_back"], 1)

        # ① 无半状态：WAL 收尾到终态，指针指向完整 Manifest
        states = [record.state for record in restarted.wal.read(SESSION)
                  if record.transaction_id == txid]
        self.assertEqual(states[-1], STATE_ABORTED)
        self._assert_no_half_state(restarted)

        # ② 会话可读：指针仍指向 revision 0（= 崩溃前的版本），
        #    且随后的压缩请求能正常提交（没被半状态卡住）
        self.assertEqual(restarted.manifests.current_revision(SESSION), 0)
        self.assertIsNone(restarted.manifests.current(SESSION))

        # ③ 恢复是幂等的：再跑一次 recover() 没有待处理事务
        self.assertEqual(restarted.recover()["scanned"], 0)

        # ④ 原文可从归档找回：
        #    - 归档对象已落盘的点位（写中/checksum/摘要/切换前）必须找得到原文；
        #    - 还没落盘的点位（PREPARE 后）本来就没有原文落盘，
        #      此时保证的是「事务没提交 ⇒ 客户端手里的原会话完好」。
        landed = self._archives_containing(restarted, MARKER)
        if point == "after_prepare":
            self.assertEqual(landed, [])
        else:
            self.assertTrue(landed, "原文必须还能从归档找回：%s" % point)
            for archive_id in landed:
                check = restarted.archive.verify(SESSION, archive_id)
                self.assertTrue(check["ok"], check["reason"])
            protected = restarted.load_protected_archives(SESSION)
            self.assertTrue(set(landed) & set(protected),
                            "崩溃回滚的原文必须进保护清单，不得被清理器回收")

        # ⑤ 崩溃后同会话仍能正常压缩并提交（session 没被半状态锁死）
        after = restarted.compact(self._raw(), session_id=SESSION, model=MODEL, ctx_size=CTX)
        self.assertTrue(after.committed, after.info)
        self.assertEqual(after.info["revision"], 1)
        self._assert_no_half_state(restarted)


if __name__ == "__main__":
    unittest.main()
