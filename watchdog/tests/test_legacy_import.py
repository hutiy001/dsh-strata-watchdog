# -*- coding: utf-8 -*-
"""V1 旧上下文**只读**导入 V2 不可变归档对象的单元测试。

运行：python -m unittest watchdog.tests.test_legacy_import -v

测试自造 tmpdir 里的 V1 样本（JSONL + blocks_cache.json），**不依赖**线上真实数据；
真实文件只提供一个默认跳过的只读统计用例（需显式设置环境变量才跑）。

被测对象：watchdog/scripts/import_legacy_context.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from watchdog.context.archive import ArchiveStore  # noqa: E402
from watchdog.scripts.import_legacy_context import (  # noqa: E402
    ImportGuardError,
    build_report,
    import_legacy,
)

CHAIN_A = "5555b80335100d2270988b0d1ef1333fb09d6712"
CHAIN_B = "abc1230011223344556677889900aabbccddee"

# 一张 1×1 的 PNG（base64），用于验证多模态图片落盘与占位替换
PNG_DATA_URI = ("data:image/png;base64,"
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def _row(chain, block, seq, sig, msg, ts="2026-11-27 18:43:18", model="inkling-2-mini-chips",
         images=None):
    """构造一行 V1 JSONL 记录（字段与线上实测一致）。"""
    return {
        "v": 1, "ts": ts, "model": model, "chain": chain, "block": block,
        "seq": seq, "sig": sig, "role": (msg or {}).get("role", "user"),
        "images": list(images or []), "msg": msg,
    }


class _Fixture:
    """tmpdir 里的 V1 样本 + 导入产物目录。"""

    def __init__(self, rows=None, blocks=None):
        self.root = tempfile.mkdtemp(prefix="legacy-import-")
        self.v1_dir = os.path.join(self.root, "v1")
        os.makedirs(self.v1_dir, exist_ok=True)
        self.out_dir = os.path.join(self.root, "out")
        self.archive_path = os.path.join(self.v1_dir, "compact_archive.jsonl")
        self.blocks_path = os.path.join(self.v1_dir, "blocks_cache.json")
        if rows is not None:
            self.write_archive(rows)
        if blocks is not None:
            self.write_blocks(blocks)

    def write_archive(self, rows):
        with open(self.archive_path, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                if isinstance(row, str):              # 允许直接塞坏行
                    handle.write(row + "\n")
                else:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def write_blocks(self, blocks):
        with open(self.blocks_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(blocks, handle, ensure_ascii=False)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def _default_rows():
    """一组覆盖多 chain / 多 block / 多模态 / 空 content 的 V1 行。"""
    return [
        _row(CHAIN_A, "B01", 0, "sig-a-0",
             {"role": "user", "content": "第 1 轮：整理第 1 篇"}),
        _row(CHAIN_A, "B01", 1, "sig-a-1",
             {"role": "assistant", "content": "好的，第 1 篇已整理"}, ts="2026-11-27 18:44:00"),
        _row(CHAIN_A, "B02", 0, "sig-a-2",
             {"role": "user", "content": "第 2 轮：整理第 2 篇"}, ts="2026-11-27 18:45:00"),
        _row(CHAIN_B, "B01", 0, "sig-b-0",
             {"role": "user", "content": "另一条链的消息"},
             model="Qwen4-GSQ-RCO-OfficialIQ3XS"),
    ]


def _default_blocks():
    return {
        "v": 2,
        "chains": {
            CHAIN_A: {
                "model": "strata-Qwen3.8-Flash-Next",
                "blocks": [
                    {"bid": 1, "n": 1, "sigs": ["sig-a-0"],
                     "text": "目标：补齐 F:\\XS_ops\\work\\vote 缺失章节。",
                     "ts": "2026-11-27 08:24:28"},
                    {"bid": 2, "n": 1, "sigs": ["sig-a-2"],
                     "text": "第 2 轮结论：已完成。",
                     "ts": "2026-11-27 08:30:00"},
                ],
                "ts": "2026-11-27 08:31:00",
            },
        },
    }


class LegacyImportTests(unittest.TestCase):
    """导入行为主用例。"""

    def setUp(self):
        self.fixture = _Fixture()
        self.addCleanup(self.fixture.cleanup)

    # ---------------------------------------------------------- 工具

    def _store(self, out_dir=None):
        return ArchiveStore(os.path.join(out_dir or self.fixture.out_dir, "archive"))

    def _run(self, **kwargs):
        params = dict(archive_path=self.fixture.archive_path,
                      blocks_path=self.fixture.blocks_path,
                      out_dir=self.fixture.out_dir,
                      session_id="legacy")
        params.update(kwargs)
        return import_legacy(**params)

    def _snapshot(self, path):
        info = os.stat(path)
        return (info.st_size, info.st_mtime)

    # ---------------------------------------------------------- 基本导入

    def test_import_creates_expected_objects(self):
        """导入后对象数量正确（(chain, block) 分组 + 块摘要对象）。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        report = self._run()
        self.assertEqual(report["scanned"], 4)
        self.assertEqual(report["groups"], 3 + 2)     # 3 个消息分组 + 2 个块摘要
        self.assertEqual(report["written"], 5)
        self.assertEqual(report["created"], 5)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["v1_unchanged"])

        store = self._store()
        self.assertEqual(len(store.list_objects("legacy")), 5)

    def test_all_written_objects_are_self_consistent(self):
        """每个落盘对象的 .sha256 边车与文件字节 SHA256 一致（内容完整可校验）。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        self._run()
        store = self._store()
        for archive_id in store.list_objects("legacy"):
            path = store.object_path("legacy", archive_id)
            with open(path, "rb") as handle:
                body = handle.read()
            import hashlib
            with open(store.checksum_path("legacy", archive_id), "r", encoding="utf-8") as handle:
                recorded = handle.read().split()[0]
            self.assertEqual(hashlib.sha256(body).hexdigest(), recorded, archive_id)
            self.assertEqual(len(body), os.path.getsize(path))

    def test_verify_outcome_is_consistent(self):
        """导入对象的校验结论自洽。

        口径：``ArchiveStore.verify()`` 以 **``.sha256`` 边车**为准（对象文件不自含
        校验字段 —— 把文件自身的哈希写回文件是循环定义），因此导入对象的
        ``verify()`` 必须直接 ok=True；同时边车登记值必须等于文件字节 SHA256
        （独立口径交叉验证）。
        """
        self.fixture.write_archive(_default_rows())
        self._run()
        store = self._store()
        import hashlib
        for archive_id in store.list_objects("legacy"):
            check = store.verify("legacy", archive_id)
            self.assertTrue(check["ok"], "%s: verify 应通过，实际 %s" % (archive_id, check))
            with open(store.object_path("legacy", archive_id), "rb") as handle:
                body = handle.read()
            with open(store.checksum_path("legacy", archive_id), "r", encoding="utf-8") as handle:
                recorded = handle.read().split()[0]
            self.assertEqual(hashlib.sha256(body).hexdigest(), recorded, archive_id)

    def test_verify_detects_corrupted_object(self):
        """对象被篡改 ⇒ verify() 必须报 checksum_mismatch（边车口径真的在生效）。"""
        self.fixture.write_archive(_default_rows())
        self._run()
        store = self._store()
        archive_id = store.list_objects("legacy")[0]
        path = store.object_path("legacy", archive_id)
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        raw["model"] = str(raw.get("model") or "") + "-tampered"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(raw, handle, ensure_ascii=False, sort_keys=True)
        check = store.verify("legacy", archive_id)
        self.assertFalse(check["ok"])
        self.assertEqual(check["reason"], "checksum_mismatch")

    def test_messages_read_back_equal_v1_original(self):
        """读回的 messages 与 V1 原始 msg 一致。"""
        rows = _default_rows()
        self.fixture.write_archive(rows)
        self._run()
        store = self._store()
        objects = {aid: store.read("legacy", aid) for aid in store.list_objects("legacy")}

        legacy = [obj for obj in objects.values() if obj.meta.get("kind") == "legacy_import"]
        self.assertEqual(len(legacy), 3)
        by_block = {(obj.chain_key, obj.block): obj for obj in legacy}
        first = by_block[(CHAIN_A, "B01")]
        self.assertEqual(len(first.messages), 2)
        self.assertEqual(first.messages[0], rows[0]["msg"])
        self.assertEqual(first.messages[1], rows[1]["msg"])
        self.assertEqual(first.chain_key, CHAIN_A)
        self.assertEqual(first.block, "B01")
        self.assertEqual(first.model, "inkling-2-mini-chips")
        self.assertEqual(first.meta["kind"], "legacy_import")
        self.assertEqual(first.meta["v1_sigs"], ["sig-a-0", "sig-a-1"])
        self.assertEqual(first.meta["v1_ts"], "2026-11-27 18:44:00")

        second = by_block[(CHAIN_A, "B02")]
        self.assertEqual(second.messages, [rows[2]["msg"]])

    def test_block_summaries_imported_and_recallable_by_block(self):
        """blocks_cache 的摘要文本也入档，且按块号可被召回服务找到。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        self._run()
        store = self._store()
        objects = {aid: store.read("legacy", aid) for aid in store.list_objects("legacy")}
        blocks = [obj for obj in objects.values() if obj.meta.get("kind") == "legacy_blocks"]
        self.assertEqual(len(blocks), 2)
        by_block = {obj.block: obj for obj in blocks}
        self.assertIn("B01", by_block)
        self.assertIn("B02", by_block)
        self.assertEqual(by_block["B01"].messages[0]["content"],
                         "目标：补齐 F:\\XS_ops\\work\\vote 缺失章节。")
        self.assertEqual(by_block["B01"].meta["v1_sigs"], ["sig-a-0"])

        # RecallService 按块号跨对象查找 ⇒ 导入后块摘要文本能被找回
        from watchdog.context.recall import RecallService
        recall = RecallService(store, os.path.join(self.fixture.out_dir, "recall.json"))
        rows = recall.find_block("legacy", "B01")
        self.assertTrue(rows)
        self.assertTrue(any("XS_ops" in row["text"] for row in rows))

    def test_multimodal_image_is_scrubbed_to_file(self):
        """多模态 part 的 data URI 落盘成 images/<sha12>.png，正文换占位。"""
        row = _row(CHAIN_A, "B01", 0, "sig-img",
                   {"role": "user", "content": [
                       {"type": "text", "text": "看图"},
                       {"type": "image_url", "image_url": {"url": PNG_DATA_URI}},
                   ]})
        self.fixture.write_archive([row])
        self._run()
        store = self._store()
        archive_id = store.list_objects("legacy")[0]
        obj = store.read("legacy", archive_id)
        self.assertEqual(len(obj.images), 1)
        self.assertTrue(obj.images[0].startswith("images/"))
        image_path = os.path.join(store.images_dir("legacy"), os.path.basename(obj.images[0]))
        self.assertTrue(os.path.exists(image_path))
        content = obj.messages[0]["content"]
        self.assertIsInstance(content, list)
        self.assertNotIn(PNG_DATA_URI, json.dumps(content, ensure_ascii=False))
        self.assertIn("图片已归档", json.dumps(content, ensure_ascii=False))

    # ---------------------------------------------------------- 幂等

    def test_reimport_is_idempotent(self):
        """重复导入：对象数不变、内容逐字节一致、无异常、created=0。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        first = self._run()
        store = self._store()
        before = {}
        for archive_id in store.list_objects("legacy"):
            with open(store.object_path("legacy", archive_id), "rb") as handle:
                before[archive_id] = handle.read()

        second = self._run()
        self.assertEqual(second["written"], first["written"])
        self.assertEqual(second["created"], 0)          # 本次没有新建任何文件
        self.assertEqual(second["errors"], [])
        self.assertEqual(len(store.list_objects("legacy")), len(before))
        for archive_id, body in before.items():
            with open(store.object_path("legacy", archive_id), "rb") as handle:
                self.assertEqual(handle.read(), body, archive_id)

    # ---------------------------------------------------------- 只读保证

    def test_v1_sources_unchanged_after_import(self):
        """导入前后 V1 源文件 size/mtime 不变。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        before_archive = self._snapshot(self.fixture.archive_path)
        before_blocks = self._snapshot(self.fixture.blocks_path)
        before_names = sorted(os.listdir(self.fixture.v1_dir))

        report = self._run()

        self.assertTrue(report["v1_unchanged"])
        self.assertEqual(self._snapshot(self.fixture.archive_path), before_archive)
        self.assertEqual(self._snapshot(self.fixture.blocks_path), before_blocks)
        self.assertEqual(sorted(os.listdir(self.fixture.v1_dir)), before_names)
        self.assertEqual(len(report["v1_files"]), 2)
        for item in report["v1_files"]:
            self.assertTrue(item["unchanged"])
            self.assertEqual(item["size_before"], item["size_after"])
            self.assertEqual(item["mtime_before"], item["mtime_after"])

    def test_refuse_to_write_into_v1_directory(self):
        """输出目录落在 V1 数据目录内 ⇒ 拒绝执行（只读护栏）。"""
        self.fixture.write_archive(_default_rows())
        with self.assertRaises(ImportGuardError):
            self._run(out_dir=os.path.join(self.fixture.v1_dir, "archive"))

    # ---------------------------------------------------------- 容错

    def test_broken_line_skipped_without_aborting(self):
        """损坏行只跳过该行并计入 errors，其余行照常导入。"""
        rows = _default_rows()
        rows.insert(2, "{这不是合法 JSON")
        rows.append("")                       # 空行不计入 scanned
        self.fixture.write_archive(rows)
        report = self._run(blocks_path=None)
        self.assertEqual(report["scanned"], 5)          # 4 条合法 + 1 条坏行
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["errors"][0]["stage"], "parse")
        self.assertTrue(report["errors"][0]["reason"])
        self.assertEqual(report["written"], 3)          # 3 个消息分组仍全部导入
        self.assertEqual(report["created"], 3)
        store = self._store()
        self.assertEqual(len(store.list_objects("legacy")), 3)

    def test_row_missing_fields_skipped(self):
        """缺 chain/block/msg 的行被跳过并计入 errors，不中断整体。"""
        bad = {"v": 1, "ts": "2026-11-27 18:43:18", "model": "m", "sig": "x"}
        self.fixture.write_archive([bad, _row(CHAIN_A, "B01", 0, "sig-ok",
                                              {"role": "user", "content": "ok"})])
        report = self._run(blocks_path=None)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["errors"][0]["stage"], "record")
        self.assertEqual(report["written"], 1)

    # ---------------------------------------------------------- dry-run

    def test_dry_run_writes_nothing(self):
        """--dry-run 只统计，不产生任何文件。"""
        self.fixture.write_archive(_default_rows())
        self.fixture.write_blocks(_default_blocks())
        report = self._run(dry_run=True)
        self.assertEqual(report["scanned"], 4)
        self.assertEqual(report["groups"], 5)
        self.assertEqual(report["written"], 0)
        self.assertEqual(report["created"], 0)
        self.assertTrue(report["dry_run"])
        self.assertFalse(os.path.exists(self.fixture.out_dir))

    def test_limit_caps_scanned_rows(self):
        """--limit 只扫描前 N 行。"""
        self.fixture.write_archive(_default_rows())
        report = self._run(limit=2, blocks_path=None)
        self.assertEqual(report["scanned"], 2)
        self.assertEqual(report["groups"], 1)          # 前两行同属 (CHAIN_A, B01)

    # ---------------------------------------------------------- 报告

    def test_report_is_json_serialisable(self):
        """报告可 JSON 序列化（stdout / --report 落盘用同一份文本）。"""
        self.fixture.write_archive(_default_rows())
        report = self._run()
        text = build_report(report)
        parsed = json.loads(text)
        for key in ("scanned", "groups", "written", "skipped", "errors",
                    "v1_unchanged", "v1_files", "out_dir"):
            self.assertIn(key, parsed)
        self.assertTrue(parsed["v1_unchanged"])


class RealV1ReadOnlyTests(unittest.TestCase):
    """真实 V1 文件的只读统计（默认跳过；不写、不改名、不删除）。"""

    REAL_ARCHIVE = r"C:\Users\Administrator\.dsh\skills\strata-local-autopilot\logs\compact_archive.jsonl"
    REAL_BLOCKS = r"C:\Users\Administrator\.dsh\skills\strata-local-autopilot\logs\blocks_cache.json"

    @unittest.skipUnless(os.environ.get("DSH_LEGACY_REAL") == "1"
                         and os.path.exists(REAL_ARCHIVE),
                         "需显式设置 DSH_LEGACY_REAL=1 且真实 V1 文件存在")
    def test_real_file_is_readable_and_untouched(self):
        """对真实 V1 文件做**只读统计**（dry-run：不写任何盘），并确认文件未被改动。"""
        before = os.stat(self.REAL_ARCHIVE)
        root = tempfile.mkdtemp(prefix="legacy-real-")
        self.addCleanup(shutil.rmtree, root, True)
        report = import_legacy(archive_path=self.REAL_ARCHIVE,
                               blocks_path=self.REAL_BLOCKS if os.path.exists(self.REAL_BLOCKS) else None,
                               out_dir=os.path.join(root, "out"),
                               session_id="legacy",
                               dry_run=True)
        after = os.stat(self.REAL_ARCHIVE)
        self.assertEqual(report["scanned"], 2726)
        self.assertEqual(report["skipped"], 0)
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["v1_unchanged"])
        self.assertEqual(report["written"], 0)          # dry-run：只统计不写盘
        self.assertFalse(os.path.exists(os.path.join(root, "out")))
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime, after.st_mtime)


if __name__ == "__main__":
    unittest.main()
