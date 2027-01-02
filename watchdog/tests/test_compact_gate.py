# -*- coding: utf-8 -*-
"""compact_gate.py（摘要结构门禁 + 块摘要蒸馏）与 compact_recall.py（人工召回 CLI）的单元测试。

运行：python -m unittest watchdog.tests.test_compact_gate -v

覆盖范围：

- **distill**：总量超帽 ⇒ 合并最老若干块为一块，返回正确的 `distilled`/`after`；
  总量未超帽 ⇒ 原样返回（`distilled == 0`，块内容一字不改）；
  **确定性**（同输入两次结果完全相等）；返回的块是 **dict** 且保留 `bid/n/sigs/ts` 键。
- **gate_summarize**：合格的六段摘要原样返回；缺标题 / 段落乱序 / 超长摘要做**确定性修复**
  且**不抛异常**；`m` 里能看到门禁结论（`m["gate"]["ok"]` / `failures`）；
  数值缺失只记 warning 不判失败；空摘要保持空（保留 V1 重试语义）。
- **compact_recall.py**：`--list` / `--grep` / `--block` 在**临时造的 V1 格式归档**上
  跑出预期结果（用 `tempfile`，不依赖线上真实归档）；`--help` 独立可跑。

所有用例都在 tmpdir 里跑，**不依赖**线上真实数据，也不修改任何冻结文件。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO_ROOT)

GUARD_DIR = os.path.join(REPO_ROOT, "watchdog", "_local_guardrails")
SCRIPTS_DIR = os.path.join(REPO_ROOT, "watchdog", "scripts")
if GUARD_DIR not in sys.path:
    sys.path.insert(0, GUARD_DIR)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import compact_gate                                          # noqa: E402
import compact_recall                                        # noqa: E402

SECTIONS = ("任务目标", "未了请求", "硬约束", "已完成", "当前进度", "下一步")

#: 一份合格的六段交接摘要
GOOD_SUMMARY = (
    "【任务目标】把压缩事务做完。\n"
    "【未了请求】用户原话：保持原文可找回。\n"
    "【硬约束】不得丢原文。\n"
    "【已完成】已完成第 1 步。\n"
    "【当前进度】正在折叠历史块。\n"
    "【下一步】写测试并提交。\n"
)


def _approx(text: str) -> int:
    """粗略 token 估算：中文按字算，英文按 4 字符 1 token。"""
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    return cjk + (len(text) - cjk) // 4


def _block(bid: int, n: int, text: str, sigs=None, ts: str = "2026-12-01 10:00:00") -> dict:
    return {"bid": bid, "n": n, "sigs": list(sigs or ["sig%d" % bid]),
            "text": text, "ts": ts}


def _child_env() -> dict:
    """子进程环境：强制 UTF-8 输出（Windows 管道默认走 GBK，中文会解码失败）。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


# ---------------------------------------------------------------- distill

class DistillTest(unittest.TestCase):

    def _blocks(self, count: int = 5) -> list:
        blocks = []
        for index in range(1, count + 1):
            body = "\n".join(["第 %d 块标题" % index,
                              "细节 A" * 20,
                              "细节 B" * 20,
                              "细节 C" * 20,
                              "细节 D" * 20])
            blocks.append(_block(index, index, body, sigs=["s%d" % index]))
        return blocks

    def test_over_cap_merges_and_reports(self):
        """总量超帽 ⇒ 合并最老若干块，`distilled` 与 `after` 正确。"""
        blocks = self._blocks(5)
        cap = 60
        total = sum(_approx(b["text"]) for b in blocks)
        self.assertGreater(total, cap)

        out, info = compact_gate.distill(blocks, _approx, cap, SECTIONS, 4000)

        self.assertIsInstance(out, list)
        self.assertGreater(info["distilled"], 0)
        self.assertEqual(len(out), len(blocks) - info["distilled"])
        # after = 合并后的总 token 量（用同一个 approx 复算）
        expect_after = sum(_approx(str(b.get("text") or "")) for b in out)
        self.assertEqual(info["after"], expect_after)
        # 合并块排最前（最老的历史），标题为【早期历史合并】
        self.assertTrue(out[0]["text"].startswith("【早期历史合并】"))
        # 合并块的 n / sigs 是各来源块之和 / 拼接
        self.assertEqual(out[0]["n"], sum(b["n"] for b in blocks[:info["distilled"] + 1]))
        self.assertEqual(out[0]["sigs"],
                         [s for b in blocks[:info["distilled"] + 1] for s in b["sigs"]])

    def test_under_cap_returns_unchanged(self):
        """总量未超帽 ⇒ 原样返回（distilled == 0，块内容一字不改）。"""
        blocks = self._blocks(3)
        cap = sum(_approx(b["text"]) for b in blocks) + 100

        out, info = compact_gate.distill(blocks, _approx, cap, SECTIONS, 4000)

        self.assertEqual(info["distilled"], 0)
        self.assertEqual(out, blocks)
        self.assertEqual(out[0]["text"], blocks[0]["text"])

    def test_deterministic(self):
        """同样输入两次 ⇒ 结果完全相等（不调模型、纯确定性）。"""
        blocks = self._blocks(5)
        first, info1 = compact_gate.distill(blocks, _approx, 60, SECTIONS, 4000)
        second, info2 = compact_gate.distill(blocks, _approx, 60, SECTIONS, 4000)
        self.assertEqual(first, second)
        self.assertEqual(info1, info2)

    def test_returns_dicts_keeping_keys(self):
        """返回的块必须是 dict，且保留 bid / n / sigs / ts 键。"""
        blocks = self._blocks(4)
        out, _info = compact_gate.distill(blocks, _approx, 50, SECTIONS, 4000)
        self.assertTrue(out)
        for block in out:
            self.assertIsInstance(block, dict)
            for key in ("bid", "n", "sigs", "ts", "text"):
                self.assertIn(key, block)
            self.assertIsInstance(block["bid"], int)
            self.assertIsInstance(block["n"], int)
            self.assertIsInstance(block["sigs"], list)
        # 幸存块的原 bid 不被重排（归档里的块号要能对上）
        rest_bids = [b["bid"] for b in out[1:]]
        self.assertEqual(rest_bids, sorted(rest_bids))

    def test_max_chars_caps_merged_block(self):
        """单块字符上限生效：合并块文本不超过 max_chars。"""
        blocks = self._blocks(5)
        out, info = compact_gate.distill(blocks, _approx, 60, SECTIONS, 120)
        self.assertLessEqual(len(out[0]["text"]), 120)

    def test_sections_none_allowed(self):
        """sections=None 也要能跑（不保留结构锚点）。"""
        blocks = self._blocks(4)
        out, info = compact_gate.distill(blocks, _approx, 50, None, 4000)
        self.assertTrue(out)
        self.assertIsInstance(info["distilled"], int)


# ---------------------------------------------------------------- gate

class GateTest(unittest.TestCase):

    def test_ok_summary_returned_verbatim(self):
        """合格摘要 ⇒ 原样返回（text 不改），结论记进 m["gate"]。"""
        meta = {"origin": "unit-test"}
        out, m = compact_gate.gate_summarize(GOOD_SUMMARY, meta, "user: 原始转写",
                                              SECTIONS, 4000)
        self.assertEqual(out, GOOD_SUMMARY)
        self.assertTrue(m["gate"]["ok"])
        self.assertEqual(m["gate"]["failures"], [])
        # 不能删掉调用方已有的键
        self.assertEqual(m["origin"], "unit-test")

    def test_missing_section_is_repaired(self):
        """缺标题 ⇒ 确定性补标题（内容留空并标注缺失），不抛异常。"""
        broken = "【任务目标】做压缩。\n【硬约束】不丢原文。\n【下一步】写测试。\n"
        out, m = compact_gate.gate_summarize(broken, {}, "user: 做压缩",
                                             SECTIONS, 4000)
        self.assertFalse(m["gate"]["ok"])
        self.assertTrue(any("缺少段落标题" in f for f in m["gate"]["failures"]))
        for title in SECTIONS:
            self.assertIn("【%s】" % title, out)
        self.assertIn("本段缺失", out)

    def test_out_of_order_is_reordered(self):
        """段落乱序 ⇒ 按 sections 顺序重排。"""
        broken = ("【下一步】写测试。\n【任务目标】做压缩。\n【未了请求】保持原文可找回。\n"
                  "【硬约束】不丢原文。\n【已完成】第 1 步。\n【当前进度】折叠中。\n")
        out, m = compact_gate.gate_summarize(broken, {}, "user: 做压缩",
                                             SECTIONS, 4000)
        self.assertFalse(m["gate"]["ok"])
        self.assertTrue(any("顺序" in f for f in m["gate"]["failures"]))
        positions = [out.index("【%s】" % t) for t in SECTIONS]
        self.assertEqual(positions, sorted(positions))

    def test_too_long_is_truncated_from_tail(self):
        """超长 ⇒ 从尾部截断，且六段标题都还在。"""
        long_text = GOOD_SUMMARY + ("补充说明" * 4000)
        out, m = compact_gate.gate_summarize(long_text, {}, "user: 做压缩",
                                             SECTIONS, 2000)
        self.assertFalse(m["gate"]["ok"])
        self.assertTrue(any("超长" in f for f in m["gate"]["failures"]))
        self.assertLessEqual(len(out), 2000)
        for title in SECTIONS:
            self.assertIn("【%s】" % title, out)

    def test_never_raises(self):
        """门禁绝不抛异常（各种畸形输入）。"""
        for text in (None, "", "   ", "没有标题的一段散文", GOOD_SUMMARY * 3):
            for meta in ({}, "summarize", None):
                try:
                    compact_gate.gate_summarize(text, meta, "", SECTIONS, 100)
                except Exception as exc:                # pragma: no cover - 失败即报错
                    self.fail("门禁抛异常：%r %r %s" % (text, meta, exc))

    def test_meta_is_string_method(self):
        """m 是字符串 method（V1 compact_blocks 的实际口径）⇒ 不炸，且能看出门禁跑过。"""
        out, m = compact_gate.gate_summarize(GOOD_SUMMARY, "summarize", "user: x",
                                             SECTIONS, 4000)
        # 字符串 meta 挂不上 dict ⇒ 把「门禁跑过」折进 method（宿主日志可见）。
        self.assertEqual(m, "summarize+gate")
        self.assertEqual(out, GOOD_SUMMARY)

    def test_missing_numbers_only_warning(self):
        """原文有、摘要没有的数字 ⇒ 只记 warning，不判失败。"""
        transcript = "user: 请把端口 8080 和 9090 改掉"
        summary = ("【任务目标】改端口。\n【未了请求】无。\n【硬约束】无。\n"
                   "【已完成】无。\n【当前进度】无。\n【下一步】无。\n")
        out, m = compact_gate.gate_summarize(summary, {}, transcript, SECTIONS, 4000)
        self.assertTrue(m["gate"]["ok"])
        self.assertTrue(m["gate"]["warnings"])
        self.assertEqual(out, summary)

    def test_empty_summary_stays_empty(self):
        """空摘要保持空（保留 V1「下轮重试」语义，门禁不代为编造）。"""
        out, m = compact_gate.gate_summarize("", {}, "user: x", SECTIONS, 4000)
        self.assertEqual(out, "")
        self.assertFalse(m["gate"]["ok"])
        self.assertTrue(m["gate"]["empty"])

    def test_skeleton_fallback_when_no_content(self):
        """摘要没有任何实质文字 ⇒ 走抽取式兜底骨架（六段齐整、不抛异常）。"""
        out, m = compact_gate.gate_summarize("？？？", {},
                                             "user: 用户最初要求做守夜人重构\n"
                                             "assistant: 已经开始写代码\n",
                                             SECTIONS, 4000)
        self.assertFalse(m["gate"]["ok"])
        self.assertTrue(m["gate"]["degraded"])
        for title in SECTIONS:
            self.assertIn("【%s】" % title, out)
        self.assertIn("守夜人重构", out)

    def test_skeleton_from_host_transcript_shape(self):
        """按宿主 compact_blocks 的 transcript 拼装形态抽骨架（user（…）：/ assistant: / tool:）。"""
        transcript = "\n".join([
            "user（最初的原始任务，后面已原样保留，这里只用它归纳目标）：请实现守夜人重构",
            "assistant: 我先看现有文件",
            "user: 端口 8080 要保留",
            "assistant: 调用 read_file",
            "tool: 文件内容如下",
        ])
        out, m = compact_gate.gate_summarize("？？？", "summarize",
                                             transcript, SECTIONS, 4000)
        self.assertEqual(m, "summarize+gate")           # 字符串 meta ⇒ method 折进 +gate
        self.assertIn("【任务目标】", out)
        for title in SECTIONS:
            self.assertIn("【%s】" % title, out)
        self.assertIn("守夜人重构", out)
        self.assertIn("端口 8080 要保留", out)

    def test_unstructured_content_is_kept_verbatim(self):
        """摘要没有结构但有实义 ⇒ 走修复路径：原文照录 + 六段补空（不丢内容）。"""
        out, m = compact_gate.gate_summarize("随便一句没有结构的话", {},
                                             "user: x", SECTIONS, 4000)
        self.assertFalse(m["gate"]["ok"])
        self.assertFalse(m["gate"]["degraded"])
        self.assertIn("随便一句没有结构的话", out)
        for title in SECTIONS:
            self.assertIn("【%s】" % title, out)
        self.assertTrue(m["gate"]["repaired"])


# ---------------------------------------------------------------- recall CLI

def _write_archive(path: str) -> None:
    """造一份 V1 格式归档（字段与 compact_archive.archive_segment 一致）。"""
    rows = [
        {"v": 1, "ts": "2026-12-01 10:00:00", "model": "strata", "chain": "c1",
         "block": "B01", "seq": 0, "sig": "s1", "role": "user", "images": [],
         "msg": {"role": "user", "content": "请实现守夜人重构"}},
        {"v": 1, "ts": "2026-12-01 10:00:05", "model": "strata", "chain": "c1",
         "block": "B01", "seq": 1, "sig": "s2", "role": "assistant", "images": [],
         "msg": {"role": "assistant", "content": "已开始写 watchdog/context/engine.py"}},
        {"v": 1, "ts": "2026-12-01 11:00:00", "model": "strata", "chain": "c1",
         "block": "B02", "seq": 0, "sig": "s3", "role": "user", "images": [],
         "msg": {"role": "user", "content": "再补一个召回脚本 compact_recall"}},
        {"v": 1, "ts": "2026-12-01 11:00:03", "model": "strata", "chain": "c1",
         "block": "B02", "seq": 1, "sig": "s4", "role": "assistant", "images": [],
         "msg": {"role": "assistant", "content": "已经写好了脚本"}},
    ]
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class RecallCliTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="compact-recall-")
        self.archive = os.path.join(self.tmp, "compact_archive.jsonl")
        _write_archive(self.archive)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args) -> str:
        out = os.path.join(self.tmp, "out.txt")
        argv = list(args)
        if "--to-file" not in argv:
            argv += ["--to-file", out]
        code = compact_recall.main(argv)
        self.assertEqual(code, 0)
        with open(out, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_list(self):
        """--list 列出所有块（块号、条数、时间范围、字符数）。"""
        text = self._run("--archive", self.archive, "--list")
        self.assertIn("B01", text)
        self.assertIn("B02", text)
        self.assertIn("共 2 个块", text)
        self.assertIn("条数=2", text)

    def test_grep(self):
        """--grep 搜到命中的消息并给出预览。"""
        text = self._run("--archive", self.archive, "--grep", "compact_recall")
        self.assertIn("命中 1 条", text)
        self.assertIn("B02", text)
        self.assertIn("召回脚本", text)

    def test_grep_regex_and_limit(self):
        """--grep 支持正则；--limit 生效。"""
        text = self._run("--archive", self.archive, "--grep", "已.*(engine|好)",
                         "--limit", "1")
        self.assertIn("命中 1 条", text)
        text = self._run("--archive", self.archive, "--grep", "已.*(engine|好)")
        self.assertIn("命中 2 条", text)

    def test_block(self):
        """--block 取回该块的全部原文消息。"""
        text = self._run("--archive", self.archive, "--block", "1")
        self.assertIn("共 2 条原文", text)
        self.assertIn("守夜人重构", text)
        self.assertIn("engine.py", text)

    def test_block_missing(self):
        """块号不存在 ⇒ 给出明确提示，不抛异常。"""
        text = self._run("--archive", self.archive, "--block", "99")
        self.assertIn("没有该块", text)

    def test_to_file(self):
        """--to-file 把结果写文件而不是标准输出。"""
        out = os.path.join(self.tmp, "res.txt")
        code = compact_recall.main(["--archive", self.archive, "--list",
                                    "--to-file", out])
        self.assertEqual(code, 0)
        with open(out, "r", encoding="utf-8") as fh:
            self.assertIn("B01", fh.read())

    def test_missing_archive_exit_code(self):
        """归档不存在 ⇒ 退出码 2 + 明确报错。"""
        code = compact_recall.main(["--archive", os.path.join(self.tmp, "nope.jsonl"),
                                    "--list"])
        self.assertEqual(code, 2)

    def test_script_help_runs_standalone(self):
        """脚本能独立运行（python watchdog/scripts/compact_recall.py --help）。"""
        proc = subprocess.run([sys.executable,
                               os.path.join(SCRIPTS_DIR, "compact_recall.py"), "--help"],
                              capture_output=True, text=True, encoding="utf-8",
                              env=_child_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--archive", proc.stdout)
        self.assertIn("--grep", proc.stdout)
        self.assertIn("--block", proc.stdout)
        self.assertIn("--list", proc.stdout)
        self.assertIn("--to-file", proc.stdout)

    def test_script_runs_standalone_against_archive(self):
        """脚本能独立跑出与库函数一致的结果。"""
        proc = subprocess.run([sys.executable,
                               os.path.join(SCRIPTS_DIR, "compact_recall.py"),
                               "--archive", self.archive, "--grep", "召回脚本"],
                              capture_output=True, text=True, encoding="utf-8",
                              env=_child_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("命中 1 条", proc.stdout)


if __name__ == "__main__":
    unittest.main()
