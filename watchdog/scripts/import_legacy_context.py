#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""watchdog.scripts.import_legacy_context — V1 旧上下文**只读**导入为 V2 不可变归档对象。

依据 ADR-008 第 8 条与 ADR-011 迁移顺序第 1 步（V1 只读导入 → V2 聚合写者生成新快照）。

来源格式
--------
V1 的「旧上下文」有两处文件（本脚本对它们只有读权限）：

1. ``compact_archive.jsonl`` —— append-only 账本，每行一条被折叠掉的消息::

       {"v":1,"ts":"2026-11-27 18:43:18","model":"inkling-2-mini-chips",
        "chain":"<sha1 链指纹>","block":"B01","seq":0,"sig":"<sha1 消息签名>",
        "role":"user","images":[],"msg":{...原始消息...}}

   ``msg`` 是原始消息对象：``content`` 可能是字符串，也可能是多模态 part 列表
   （``{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}``）。

2. ``blocks_cache.json`` —— 块链摘要::

       {"v":2,"chains":{"<chain>":{"model":"...","blocks":[
           {"bid":1,"n":1,"sigs":["<sha1>"],"text":"目标：补齐 ...","ts":"..."}]}}}

导入映射
--------
- 分组键 = ``(chain, block)``；一个分组 ⇒ 一个 V2 不可变归档对象。
- ``archive_id``（确定性，保证幂等）：``legacy-<chain[:8]>-<block>-<序号>``；
  块摘要对象：``legacy-blocks-<chain[:8]>-<bid>``。
- 字段映射：``chain`` → ``chain_key``；``block`` → ``block``；``model`` → ``model``；
  ``msg`` → ``messages``；``meta`` = ``{"kind":"legacy_import","v1_ts":...,
  "v1_model":...,"v1_sigs":[...],"v1_images":[...]}``。
- 块摘要对象 ``meta["kind"] = "legacy_blocks"``，``block`` 填 ``B%02d`` 形式的块号
  （块号不可解析时退化为 ``CHAIN-<chain[:8]>``），其摘要文本作为一条 assistant 消息入档，
  保证块摘要文本能被哨兵召回（``RecallService.find_block`` 按块号跨对象查找）找回。
- data URI 图片由 ``ArchiveStore.write`` 落盘成 ``images/<sha12>.<ext>``，正文换成占位引用
  （这是 V2 的既定语义，脚本不干预）。

只读保证
--------
- V1 文件只以 ``open(path, "r", encoding="utf-8")`` 打开：**不写、不追加、不改名、不删除**；
- 导入前后各 stat 一次（size + mtime），写进报告的 ``v1_files``，``v1_unchanged`` 为二者一致；
- 脚本拒绝把输出目录指向 V1 文件所在目录（或其子目录），避免在 V1 目录里落新文件；
- 所有产物只写进 ``<out>/archive/``。

幂等策略
--------
- ``archive_id`` 由 V1 数据**确定性**派生，不含 uuid；
- ``transaction_id`` / ``created_at`` / ``meta`` 也全部由 V1 数据确定性派生
  （**不**写导入时刻、不写随机数），否则重放会因内容变化被 ``ArchiveStore.write``
  判为「同名内容不同」而报错；
- 因此同一份 V1 重复导入，全部命中 ``ArchiveStore.write`` 的同内容幂等分支：
  不产生新文件、不抛异常、对象内容逐字节一致。

保留策略
--------
- 不删除、不改写 V1 文件：导入只是把旧账本**投影**成 V2 归档对象，V1 原样留存；
- 导入后 V2 侧仍以 **Manifest 引用为准**：未被任何 Manifest 引用的导入对象
  可由清理器（``ArchiveStore.collect_garbage``）回收——本脚本不自动回收、也不写 Manifest。

用法
----
::

    python watchdog/scripts/import_legacy_context.py \
        --archive <compact_archive.jsonl> [--blocks <blocks_cache.json>] \
        --out <V2 context root 目录> [--session-id legacy] [--dry-run] [--limit N] [--report <path>]

报告字段
--------
``scanned`` V1 非空行数；``groups`` 计划写入的归档对象数；``written`` 成功写入（含幂等命中）；
``created`` 本次真正新建文件的对象数；``skipped`` 被跳过的坏行数；``errors`` 错误明细；
``v1_unchanged`` V1 文件导入前后 size/mtime 是否全部一致；
``v1_files`` 每个 V1 文件的前后快照；``out_dir`` 输出根目录。

校验口径
--------
``watchdog/context/archive.py`` 的 ``ArchiveStore.write()`` 落盘的是 ``payload()``
（**不含** ``checksum`` / ``byte_size`` 字段 —— 把文件自身的哈希写回文件是循环定义），
校验以 **``.sha256`` 边车**为准：边车登记的 SHA256 必须等于对象文件的字节 SHA256。
（阶段 F 早期实现让 ``verify()`` 从对象内读这两个字段，导致 ``verify()`` 对任何对象恒返回
``checksum_mismatch``、进而让 §10.1 压缩事务永远 ABORTED —— 已修正为边车口径，
边车缺失时回退到内嵌字段。）
本脚本另有一套**独立**的边车口径自校验（``_verify_written``），并把 ``store.verify()``
的原始结论记入报告的 ``warnings``（两条口径都通过时 warnings 为空）。
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from watchdog.context.archive import ArchiveObject, ArchiveStore  # noqa: E402

__all__ = [
    "ImportGuardError",
    "build_report",
    "import_legacy",
    "main",
]

V1_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
FALLBACK_CREATED_AT = 1.0          # 非 0：ArchiveStore.write 用 `created_at or clock()`，0 会被换成当前时间


class ImportGuardError(Exception):
    """只读/目录护栏触发（输出目录落进 V1 目录等）。"""


# ---------------------------------------------------------------- 工具


def _safe_id(text: Any, fallback: str = "x") -> str:
    """文件名安全化（保留可读性，确定性）。"""
    out = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(text or ""))
    return out or fallback


def _block_sort_key(block: str) -> Tuple[int, int, str]:
    """块号排序：B2 < B10（数字优先），非数字块排最后。"""
    digits = "".join(ch for ch in str(block) if ch.isdigit())
    if digits:
        return (0, int(digits), str(block))
    return (1, 0, str(block))


def _seq_key(row: Dict[str, Any]) -> Tuple[int, int]:
    """V1 行内序号（seq 可能是非数字，退化为大数并保持文件顺序稳定）。"""
    try:
        return (0, int(row.get("seq")))
    except (TypeError, ValueError):
        return (1, 0)


def _parse_v1_ts(value: Any) -> Optional[float]:
    """V1 时间戳 → epoch 秒（按 UTC 解析，保证跨机器可复现）。"""
    try:
        parsed = time.strptime(str(value).strip(), V1_TS_FORMAT)
    except (TypeError, ValueError):
        return None
    return float(calendar.timegm(parsed))


def _stat_snapshot(path: str) -> Optional[Dict[str, Any]]:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return {"path": os.path.abspath(path), "size": int(info.st_size), "mtime": float(info.st_mtime)}


def _is_within(child: str, parent: str) -> bool:
    """child 是否在 parent 之内（含相等）。"""
    try:
        common = os.path.commonpath([os.path.abspath(child), os.path.abspath(parent)])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(os.path.abspath(parent))


def _unique_id(base: str, used: set) -> str:
    """同批次内去重（确定性后缀）。"""
    candidate = base
    index = 0
    while candidate in used:
        index += 1
        candidate = "%s-d%d" % (base, index)
    used.add(candidate)
    return candidate


# ---------------------------------------------------------------- 扫描


def _scan_archive_jsonl(path: str, limit: Optional[int] = None
                         ) -> Tuple[Dict[str, Dict[str, List[Dict[str, Any]]]], Dict[str, Any]]:
    """扫描 V1 JSONL → (分组, 统计)。

    分组结构：``{chain: {block: [row 记录, ...]}}``。单行 JSON 解析失败只跳过该行。
    """
    groups: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    scanned = 0
    skipped = 0
    truncated = False
    errors: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            if limit is not None and scanned >= limit:
                truncated = True
                break
            scanned += 1
            try:
                row = json.loads(line)
            except ValueError as exc:
                skipped += 1
                errors.append({"stage": "parse", "line": lineno, "reason": "非法 JSON：%s" % exc})
                continue
            if not isinstance(row, dict):
                skipped += 1
                errors.append({"stage": "parse", "line": lineno, "reason": "行不是 JSON 对象"})
                continue
            chain = str(row.get("chain") or "")
            block = str(row.get("block") or "")
            msg = row.get("msg")
            if not chain or not block or not isinstance(msg, dict):
                skipped += 1
                errors.append({"stage": "record", "line": lineno,
                               "reason": "缺 chain/block/msg 字段（或 msg 不是对象）"})
                continue
            groups.setdefault(chain, {}).setdefault(block, []).append(
                {"row": row, "msg": msg, "line": lineno})
    stats = {"scanned": scanned, "skipped": skipped, "truncated": truncated, "errors": errors}
    return groups, stats


def _load_blocks_cache(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """读 V1 blocks_cache.json → (chains 映射, 错误)。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        return None, {"stage": "blocks", "reason": "读取失败：%s" % exc}
    if not isinstance(data, dict):
        return None, {"stage": "blocks", "reason": "顶层不是 JSON 对象"}
    chains = data.get("chains")
    if not isinstance(chains, dict):
        return None, {"stage": "blocks", "reason": "缺 chains 字段"}
    return chains, None


# ---------------------------------------------------------------- 构造对象


def _build_message_objects(groups: Dict[str, Dict[str, List[Dict[str, Any]]]],
                           session_id: str, used_ids: set) -> List[ArchiveObject]:
    """把 ``(chain, block)`` 分组组装成归档对象（确定性 archive_id）。"""
    objects: List[ArchiveObject] = []
    for chain in sorted(groups):
        blocks = groups[chain]
        for index, block in enumerate(sorted(blocks, key=_block_sort_key)):
            entries = sorted(blocks[block], key=lambda item: (_seq_key(item["row"]), item["line"]))
            rows = [entry["row"] for entry in entries]
            messages = [entry["msg"] for entry in entries]
            sigs = [str(row.get("sig") or "") for row in rows]
            ts_values = [str(row.get("ts") or "") for row in rows if row.get("ts")]
            latest_ts = max(ts_values) if ts_values else ""
            model = ""
            for row in rows:
                if row.get("model"):
                    model = str(row.get("model"))
                    break
            images: List[str] = []
            for row in rows:
                for rel in row.get("images") or []:
                    if isinstance(rel, str) and rel not in images:
                        images.append(str(rel))
            created_at = _parse_v1_ts(latest_ts)
            if created_at is None:
                created_at = FALLBACK_CREATED_AT
            chain8 = _safe_id(chain[:8])
            # 序号取**块号里的数字**（B01 → 1），而不是分组内的位置：
            # V1 账本是只追加的，后续新增块不会让既有块的序号漂移 ⇒ archive_id 稳定。
            digits = "".join(ch for ch in block if ch.isdigit())
            seq_no = int(digits) if digits else (index + 1)
            archive_id = _unique_id("legacy-%s-%s-%d" % (chain8, _safe_id(block), seq_no), used_ids)
            objects.append(ArchiveObject(
                archive_id=archive_id,
                session_id=session_id,
                transaction_id="legacy-%s-%s" % (chain8, _safe_id(block)),
                created_at=created_at,
                model=model,
                block=block,
                chain_key=chain,
                messages=messages,
                meta={
                    "kind": "legacy_import",
                    "v1_ts": latest_ts,
                    "v1_model": model,
                    "v1_sigs": sigs,
                    "v1_images": images,
                },
            ))
    return objects


def _build_block_objects(chains: Dict[str, Any], session_id: str,
                          used_ids: set) -> List[ArchiveObject]:
    """把 V1 blocks_cache 的块摘要文本组装成归档对象（可被召回找回）。"""
    objects: List[ArchiveObject] = []
    for chain in sorted(chains):
        entry = chains.get(chain)
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("model") or "")
        chain_ts = str(entry.get("ts") or "")
        blocks = entry.get("blocks")
        if not isinstance(blocks, list):
            blocks = []
        chain8 = _safe_id(chain[:8])
        ordered = sorted(
            [b for b in blocks if isinstance(b, dict)],
            key=lambda b: (int(b["bid"]) if str(b.get("bid") or "").isdigit() else 1 << 30,
                           str(b.get("bid") or "")))
        for block in ordered:
            text = str(block.get("text") or "")
            bid_raw = block.get("bid")
            try:
                bid = int(bid_raw)
            except (TypeError, ValueError):
                bid = None
            if bid is None:
                block_field = "CHAIN-%s" % chain8
                archive_id = _unique_id("legacy-blocks-%s-chain" % chain8, used_ids)
            else:
                block_field = "B%02d" % bid
                archive_id = _unique_id("legacy-blocks-%s-%02d" % (chain8, bid), used_ids)
            created_at = _parse_v1_ts(block.get("ts") or chain_ts)
            if created_at is None:
                created_at = FALLBACK_CREATED_AT
            objects.append(ArchiveObject(
                archive_id=archive_id,
                session_id=session_id,
                transaction_id="legacy-blocks-%s" % chain8,
                created_at=created_at,
                model=model,
                block=block_field,
                chain_key=chain,
                messages=[{"role": "assistant", "content": text}],
                meta={
                    "kind": "legacy_blocks",
                    "v1_ts": str(block.get("ts") or chain_ts),
                    "v1_model": model,
                    "v1_sigs": [str(s) for s in (block.get("sigs") or [])],
                    "v1_bid": bid_raw,
                },
            ))
    return objects


# ---------------------------------------------------------------- 校验


def _verify_written(store: ArchiveStore, session_id: str, archive_id: str,
                    written: ArchiveObject) -> Dict[str, Any]:
    """独立校验已落盘的归档对象（边车口径）。

    「对象文件字节的 SHA256 == ``.sha256`` 边车登记值」这一真正的不变量。
    （``ArchiveStore.verify()`` 现已是同一口径；这里保留一套独立实现做交叉验证，
    避免单一实现自说自话。）
    """
    result: Dict[str, Any] = {"ok": False, "checksum_ok": False, "size_ok": False,
                              "checksum": "", "reason": ""}
    path = store.object_path(session_id, archive_id)
    sidecar = store.checksum_path(session_id, archive_id)
    try:
        with open(path, "rb") as handle:
            body = handle.read()
    except OSError as exc:
        result["reason"] = "read_failed: %s" % exc
        return result
    computed = hashlib.sha256(body).hexdigest()
    result["checksum"] = computed
    try:
        with open(sidecar, "r", encoding="utf-8") as handle:
            fields = handle.read().split()
        recorded = fields[0] if fields else ""
    except (OSError, IndexError) as exc:
        result["reason"] = "sidecar_missing: %s" % exc
        return result
    expected = str(written.checksum or "")
    result["checksum_ok"] = bool(recorded) and recorded == computed and (not expected or expected == computed)
    result["size_ok"] = len(body) == int(written.byte_size or 0)
    result["ok"] = bool(result["checksum_ok"] and result["size_ok"])
    result["reason"] = ("ok" if result["ok"]
                        else ("checksum_mismatch" if not result["checksum_ok"] else "size_mismatch"))
    return result


# ---------------------------------------------------------------- 导入主流程


def import_legacy(*, archive_path: str, out_dir: str, blocks_path: Optional[str] = None,
                  session_id: str = "legacy", dry_run: bool = False,
                  limit: Optional[int] = None, fsync: bool = True) -> Dict[str, Any]:
    """执行 V1 → V2 只读导入，返回报告字典。"""
    archive_path = os.path.abspath(archive_path)
    out_dir = os.path.abspath(out_dir)
    blocks_abs = os.path.abspath(blocks_path) if blocks_path else None

    # 护栏：输出目录不得落进 V1 文件所在目录（只读保证）
    for v1_path in [archive_path] + ([blocks_abs] if blocks_abs else []):
        v1_dir = os.path.dirname(v1_path)
        if _is_within(out_dir, v1_dir):
            raise ImportGuardError("输出目录 %s 位于 V1 数据目录 %s 内，拒绝写入"
                                   % (out_dir, v1_dir))

    before: Dict[str, Dict[str, Any]] = {}
    snapshot = _stat_snapshot(archive_path)
    if snapshot is None:
        raise ImportGuardError("V1 归档文件不存在：%s" % archive_path)
    before[archive_path] = snapshot
    if blocks_abs:
        blocks_snapshot = _stat_snapshot(blocks_abs)
        if blocks_snapshot is None:
            # 可选文件缺失：记错误并继续（只导入 JSONL），不中断整体。
            blocks_abs = None
        else:
            before[blocks_abs] = blocks_snapshot

    groups, stats = _scan_archive_jsonl(archive_path, limit)
    errors: List[Dict[str, Any]] = list(stats["errors"])
    if blocks_path and not blocks_abs:
        errors.append({"stage": "blocks",
                       "reason": "块缓存文件不存在：%s（已跳过块摘要导入）"
                                 % os.path.abspath(blocks_path)})

    used_ids: set = set()
    objects = _build_message_objects(groups, session_id, used_ids)
    message_groups = len(objects)

    block_objects: List[ArchiveObject] = []
    if blocks_abs:
        chains, blocks_error = _load_blocks_cache(blocks_abs)
        if blocks_error:
            errors.append(blocks_error)
        else:
            block_objects = _build_block_objects(chains or {}, session_id, used_ids)
    objects.extend(block_objects)

    report: Dict[str, Any] = {
        "scanned": stats["scanned"],
        "groups": len(objects),
        "written": 0,
        "created": 0,
        "skipped": stats["skipped"],
        "errors": errors,
        "v1_unchanged": True,
        "v1_files": [],
        "out_dir": out_dir,
        "session_id": session_id,
        "dry_run": bool(dry_run),
        "message_groups": message_groups,
        "block_objects": len(block_objects),
        "truncated": bool(stats["truncated"]),
        "warnings": [],
    }

    if not dry_run:
        archive_root = os.path.join(out_dir, "archive")
        store = ArchiveStore(archive_root, fsync=fsync, instance_id="legacy-import")
        for obj in objects:
            existed = os.path.exists(store.object_path(session_id, obj.archive_id))
            try:
                written = store.write(obj)
            except Exception as exc:  # noqa: BLE001 —— 单个对象失败不中断整体
                errors.append({"stage": "write", "archive_id": obj.archive_id,
                               "reason": "%s: %s" % (type(exc).__name__, exc)})
                continue
            check = _verify_written(store, session_id, obj.archive_id, written)
            raw = store.verify(session_id, obj.archive_id)
            if not check["ok"]:
                errors.append({"stage": "verify", "archive_id": obj.archive_id,
                               "reason": check["reason"], "checksum": check["checksum"]})
                continue
            report["written"] += 1
            if not existed:
                report["created"] += 1
            if not raw.get("ok") and not any("ArchiveStore.verify" in w for w in report["warnings"]):
                report["warnings"].append(
                    "ArchiveStore.verify() 对导入对象返回 ok=False；本脚本改用 .sha256 边车口径"
                    "自校验，结果 ok（reason=%s）" % raw.get("reason"))

    # 导入后复核：V1 文件必须原样未动
    unchanged = True
    v1_files: List[Dict[str, Any]] = []
    for v1_path in [archive_path] + ([blocks_abs] if blocks_abs else []):
        after = _stat_snapshot(v1_path) or {"path": v1_path, "size": -1, "mtime": -1.0}
        same = (after["size"] == before[v1_path]["size"]
                and after["mtime"] == before[v1_path]["mtime"])
        unchanged = unchanged and same
        v1_files.append({
            "path": v1_path,
            "size": after["size"],
            "mtime_before": before[v1_path]["mtime"],
            "mtime_after": after["mtime"],
            "size_before": before[v1_path]["size"],
            "size_after": after["size"],
            "unchanged": same,
        })
    report["v1_files"] = v1_files
    report["v1_unchanged"] = unchanged
    report["errors"] = errors
    return report


def build_report(report: Dict[str, Any]) -> str:
    """报告序列化（UTF-8、不转义中文、缩进 2）。"""
    return json.dumps(report, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- CLI


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="V1 旧上下文（compact_archive.jsonl / blocks_cache.json）只读导入为 V2 不可变归档对象")
    parser.add_argument("--archive", required=True, help="V1 compact_archive.jsonl 路径（只读）")
    parser.add_argument("--blocks", default=None, help="V1 blocks_cache.json 路径（只读，可选）")
    parser.add_argument("--out", required=True, help="V2 context root 目录（产物写入 <out>/archive/）")
    parser.add_argument("--session-id", default="legacy", help="V2 会话 ID（默认 legacy）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写盘")
    parser.add_argument("--limit", type=int, default=None, help="最多扫描的 V1 归档行数")
    parser.add_argument("--report", default=None, help="把 JSON 报告写到该路径")
    parser.add_argument("--no-fsync", action="store_true", help="关闭 fsync（仅调试用）")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    try:
        report = import_legacy(
            archive_path=args.archive,
            blocks_path=args.blocks,
            out_dir=args.out,
            session_id=args.session_id,
            dry_run=bool(args.dry_run),
            limit=args.limit,
            fsync=not args.no_fsync,
        )
    except ImportGuardError as exc:
        sys.stderr.write("[import-legacy] 拒绝执行：%s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("[import-legacy] 失败：%s: %s\n" % (type(exc).__name__, exc))
        return 2
    text = build_report(report)
    if args.report:
        report_dir = os.path.dirname(os.path.abspath(args.report))
        if report_dir:
            os.makedirs(report_dir, exist_ok=True)
        with open(args.report, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "\n")
    sys.stdout.write(text + "\n")
    # 退出码：只有**写盘/校验失败**算失败（1）；坏行/跳过只记录在报告里，不影响退出码。
    fatal = [item for item in (report.get("errors") or [])
             if item.get("stage") in ("write", "verify", "read")]
    return 1 if fatal else 0


if __name__ == "__main__":
    raise SystemExit(main())
