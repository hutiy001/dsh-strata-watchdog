#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""compact_recall.py — 人工召回通道：从归档账本里把被折叠掉的原文捞回来。

为什么需要它
------------
`watchdog/_local_guardrails/compact_archive.py`（V1）把每一条被折叠掉的原消息
写进 `compact_archive.jsonl`（JSONL，一行一条），但**光有账本没有取数入口**：
V1 的 docstring 宣称宿主脚本 `compact_recall.py` 负责 `--grep/--block/--list/--to-file`
这条人工召回通道，而该脚本从未随仓交付 ⇒ 排查时只能手工 `Select-String` 翻 JSONL，
图片归档引用（`images/<sha12>.<ext>`）更是无从定位。

本脚本补齐这条通道，**纯人工排查用，不是运行时路径**：
运行时召回走的是模型哨兵 `【RECALL block=B03】`（`compact_archive.apply_recall`），
本脚本与之互补 —— 哨兵只能召回「模型自己知道块号」的情形，人工召回是「人知道
关键词/块号」的情形。

用法（数据源统一走 `compact_archive` 的既有函数，不另造读取逻辑）：

    python watchdog/scripts/compact_recall.py --archive <compact_archive.jsonl> --list
    python watchdog/scripts/compact_recall.py --archive <...> --grep "关键词|正则"
    python watchdog/scripts/compact_recall.py --archive <...> --block 3
    python watchdog/scripts/compact_recall.py --archive <...> --grep "x" --to-file out.txt

只依赖 Python 标准库。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# ── 定位 `_local_guardrails/compact_archive.py`
# 仓库布局：watchdog/scripts/compact_recall.py + watchdog/_local_guardrails/
# 部署布局：<SkillDir>/scripts/compact_recall.py + <SkillDir>/../_local_guardrails/
# （install-watchdog-bom.ps1 把 `_local_guardrails\*.py` 装到技能目录**同级**）
# 两种布局都试一遍，找不到再走环境变量，最后退化为纯 stdlib 直读 JSONL。
_GUARD_CANDIDATES = (
    Path(__file__).resolve().parent.parent / "_local_guardrails",   # 仓库布局
    Path(__file__).resolve().parent.parent.parent / "_local_guardrails",  # 部署布局
)


def _load_archive_module():
    """返回 compact_archive 模块；实在找不到就返回一个最小兼容壳（只读 JSONL）。"""
    env = os.environ.get("WATCHDOG_GUARDRAILS_DIR")
    candidates = list(_GUARD_CANDIDATES)
    if env:
        candidates.insert(0, Path(env))
    for path in candidates:
        try:
            if path.is_dir() and (path / "compact_archive.py").is_file():
                if str(path) not in sys.path:
                    sys.path.insert(0, str(path))
                import compact_archive                     # noqa: WPS433
                return compact_archive
        except Exception:
            continue
    try:
        import compact_archive                            # noqa: WPS433
        return compact_archive
    except Exception:
        return None


ARCHIVE = _load_archive_module()

#: 预览截断长度（--grep 用；--block 打印全文）
PREVIEW_CHARS = 160


# ---------------------------------------------------------------- 文本取用

def _text_of(row: dict) -> str:
    """取一条归档记录里的消息正文（图片已是占位引用，不是 base64）。"""
    msg = row.get("msg")
    if ARCHIVE is not None and hasattr(ARCHIVE, "message_view"):
        try:
            return ARCHIVE.message_view(msg) if isinstance(msg, dict) else str(msg or "")
        except Exception:
            pass
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and part.get("text"):
                    parts.append(str(part["text"]))
            return " ".join(parts)
        return str(content or "")
    return str(msg or "")


def _iter_records(archive_path: str):
    if ARCHIVE is not None and hasattr(ARCHIVE, "iter_records"):
        return ARCHIVE.iter_records(archive_path)
    import json                                        # 兜底：纯 stdlib 读 JSONL
    def _fallback(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        yield json.loads(line)
                    except Exception:
                        pass
        except Exception:
            return
    return _fallback(archive_path)


def _grep(archive_path: str, pattern: str, limit: int, chain):
    if ARCHIVE is not None and hasattr(ARCHIVE, "grep"):
        return ARCHIVE.grep(archive_path, pattern, limit=limit, chain=chain)
    import re
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)
    out = []
    for row in _iter_records(archive_path):
        if chain and row.get("chain") != chain:
            continue
        if rx.search(_text_of(row)):
            out.append(row)
            if len(out) >= limit:
                break
    return out


def _blocks(archive_path: str, bid, chain):
    if ARCHIVE is not None and hasattr(ARCHIVE, "blocks"):
        return ARCHIVE.blocks(archive_path, bid=bid, chain=chain)
    want = None
    if bid is not None:
        try:
            want = int(str(bid).lstrip("B"))
        except Exception:
            want = None
    out = []
    for row in _iter_records(archive_path):
        if chain and row.get("chain") != chain:
            continue
        if want is not None:
            raw = str(row.get("block") or "")
            try:
                if int(raw.lstrip("B")) != want:
                    continue
            except Exception:
                continue
        out.append(row)
    return out


def _clip(text: str, limit: int = 0) -> str:
    limit = limit or PREVIEW_CHARS
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _bid_of(row: dict) -> str:
    return str(row.get("block") or "?")


# ---------------------------------------------------------------- 三种视图

def view_list(archive_path: str, chain) -> list:
    """列出归档里的所有块：块号、条数、时间范围、字符数。"""
    groups = {}
    order = []
    for row in _iter_records(archive_path):
        if chain and row.get("chain") != chain:
            continue
        bid = _bid_of(row)
        if bid not in groups:
            groups[bid] = {"n": 0, "chars": 0, "ts_min": "", "ts_max": "",
                            "chain": row.get("chain") or ""}
            order.append(bid)
        item = groups[bid]
        item["n"] += 1
        text = _text_of(row)
        item["chars"] += len(text)
        ts = str(row.get("ts") or "")
        if ts:
            if not item["ts_min"] or ts < item["ts_min"]:
                item["ts_min"] = ts
            if not item["ts_max"] or ts > item["ts_max"]:
                item["ts_max"] = ts
    lines = []
    for bid in order:
        item = groups[bid]
        span = item["ts_min"] if item["ts_min"] == item["ts_max"] else \
            "%s ~ %s" % (item["ts_min"] or "?", item["ts_max"] or "?")
        lines.append("%s  条数=%-4d 时间=%-40s 字符=%-8d chain=%s"
                     % (bid, item["n"], span, item["chars"], item["chain"] or "-"))
    return lines


def view_grep(archive_path: str, pattern: str, limit: int, chain,
              preview_chars: int = 0) -> list:
    """按关键词/正则搜归档，打印命中条数与每条摘要。"""
    hits = _grep(archive_path, pattern, limit=limit, chain=chain)
    lines = ["命中 %d 条（模式：%s，limit=%d）" % (len(hits), pattern, limit)]
    for index, row in enumerate(hits, 1):
        lines.append("[%d] %s  %s  %s  seq=%s" % (
            index, _bid_of(row), str(row.get("role") or "?"),
            str(row.get("ts") or "?"), str(row.get("seq", "?"))))
        lines.append("    %s" % _clip(_text_of(row), preview_chars))
        images = row.get("images") or []
        if images:
            lines.append("    [原图已落盘：%s]" % ", ".join(str(i) for i in images))
    return lines


def view_block(archive_path: str, bid, chain) -> list:
    """取回某个块的全部原文消息并打印（不截断）。"""
    rows = _blocks(archive_path, bid=bid, chain=chain)
    label = str(bid)
    lines = ["块 %s 共 %d 条原文" % (label, len(rows))]
    if not rows:
        lines.append("（归档里没有该块；可先 --list 看有哪些块）")
        return lines
    for index, row in enumerate(rows, 1):
        lines.append("── 第 %d 条 · %s · %s · %s ──"
                     % (index, str(row.get("role") or "?"),
                        str(row.get("ts") or "?"), str(row.get("sig") or "")))
        lines.append(_text_of(row))
        images = row.get("images") or []
        if images:
            lines.append("[原图已落盘：%s]" % ", ".join(str(i) for i in images))
    return lines


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="compact_recall.py",
        description="人工召回通道：从 compact_archive.jsonl 里检索/取回被折叠掉的原文",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("示例：\n"
                "  python watchdog/scripts/compact_recall.py --archive compact_archive.jsonl --list\n"
                "  python watchdog/scripts/compact_recall.py --archive compact_archive.jsonl "
                "--grep 'RECALL|归档'\n"
                "  python watchdog/scripts/compact_recall.py --archive compact_archive.jsonl --block 3\n"))
    parser.add_argument("--archive", required=True,
                        help="V1 归档账本路径（compact_archive.jsonl）")
    parser.add_argument("--grep", dest="grep", default=None,
                        help="按正则/子串搜索归档里的消息（正则非法时自动退化为子串）")
    parser.add_argument("--block", dest="block", default=None,
                        help="按块号取回该块的全部原文（B03 / 3 / 003 等价）")
    parser.add_argument("--list", dest="list_blocks", action="store_true",
                        help="列出归档里所有块（块号、条数、时间范围、字符数）")
    parser.add_argument("--to-file", dest="to_file", default=None,
                        help="把结果写入文件而不是标准输出")
    parser.add_argument("--limit", dest="limit", type=int, default=50,
                        help="--grep 最多返回多少条（默认 50）")
    parser.add_argument("--chain", dest="chain", default=None,
                        help="只看某个会话链（chain key）")
    parser.add_argument("--preview-chars", dest="preview_chars", type=int, default=PREVIEW_CHARS,
                        help="--grep 每条预览的字符上限（默认 %d）" % PREVIEW_CHARS)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    archive_path = os.path.abspath(os.path.expanduser(args.archive))
    if not os.path.isfile(archive_path):
        sys.stderr.write("归档账本不存在：%s\n" % archive_path)
        return 2
    if not (args.list_blocks or args.grep is not None or args.block is not None):
        parser.print_help()
        return 0

    preview_chars = max(20, int(args.preview_chars or PREVIEW_CHARS))

    lines = []
    if args.list_blocks:
        rows = view_list(archive_path, args.chain)
        if not rows:
            lines.append("（归档为空：%s）" % archive_path)
        else:
            lines.append("归档 %s 共 %d 个块：" % (archive_path, len(rows)))
            lines.extend(rows)
    if args.grep is not None:
        if lines:
            lines.append("")
        lines.extend(view_grep(archive_path, args.grep,
                               max(1, int(args.limit or 50)), args.chain,
                               preview_chars))
    if args.block is not None:
        if lines:
            lines.append("")
        lines.extend(view_block(archive_path, args.block, args.chain))

    text = "\n".join(lines) + "\n"
    if args.to_file:
        out_path = os.path.abspath(os.path.expanduser(args.to_file))
        try:
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception as exc:
            sys.stderr.write("写入失败 %s：%s %s\n" % (out_path, type(exc).__name__, exc))
            return 2
        sys.stdout.write("已写入 %s（%d 字符）\n" % (out_path, len(text)))
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
