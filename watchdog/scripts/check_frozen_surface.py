#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冻结面哈希闸（ADR-011 §3「`_local_guardrails` 4 文件哈希闸」）。

用途
----
校验仓库 ``watchdog/_local_guardrails/`` 下 **V1 冻结的 4 个共享护栏文件** 是否逐字节
未变，并挡住「偷偷往冻结面目录里加文件」。

基线文件：``watchdog/frozen_hashes.json``

    {
      "schema_version": 1,
      "surface": "ADR-011 frozen shared guardrails",
      "updated_at": "2027-01-02",
      "surface_dir": "watchdog/_local_guardrails",
      "files": {"<name>.py": {"sha256": "...", "bytes": 1234}},
      "extra_allowed": ["compact_gate.py", "compact_recall.py"]
    }

两种清单的区别（阶段 H 设计要点）
------------------------------
* ``files`` —— ADR-011 冻结清单：**4 个 V1 文件必须一字不改**（SHA256 + 字节数双校验）。
* ``extra_allowed`` —— V2 新增共享文件白名单：**只允许存在，不校验哈希**。
  同事正在并行往冻结面目录里新增 ``compact_gate.py``（已落地）与可能新增
  ``compact_recall.py``；**新增共享文件不等于「改动冻结面」**，但清单外的 ``.py``
  一律 FAIL（防止偷偷加文件）。
* ``extra_allowed`` 里列了但当前还没落地的文件 → **跳过、不报错**（等同事落地自动纳入）。

退出码
------
* ``0`` = 冻结面全部一致
* ``1`` = 门禁失败（缺文件 / 哈希不符 / 多余文件，三类分别报告）
* ``2`` = 参数或环境错误（基线不可读、``--update`` 缺确认串等）

用法
----
    python watchdog/scripts/check_frozen_surface.py
    python watchdog/scripts/check_frozen_surface.py --json
    python watchdog/scripts/check_frozen_surface.py --update \\
        --i-understand-this-changes-the-frozen-surface
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
from pathlib import Path

try:  # Windows 控制台默认 cp936，中文输出会炸；统一按 utf-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover - 老 Python / 重定向环境
    pass

EXIT_OK = 0
EXIT_GATE = 1
EXIT_USAGE = 2

CONFIRM_TOKEN = "i-understand-this-changes-the-frozen-surface"

PREFIX_MISSING = "【缺文件】"
PREFIX_MISMATCH = "【哈希不符】"
PREFIX_EXTRA = "【多余文件】"


def usage_error(msg: str) -> int:
    sys.stderr.write("[冻结面] 参数错误：%s\n" % msg)
    return EXIT_USAGE


def default_repo_root() -> Path:
    # watchdog/scripts/check_frozen_surface.py → 仓库根
    return Path(__file__).resolve().parents[2]


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_baseline(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError("基线文件不可读：%s（%s）" % (path, exc))
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("基线文件不是合法 JSON：%s（%s）" % (path, exc))
    if not isinstance(data, dict):
        raise ValueError("基线文件顶层必须是对象：%s" % path)
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("基线文件缺少非空的 files 段：%s" % path)
    for name, entry in files.items():
        if not isinstance(entry, dict) or "sha256" not in entry:
            raise ValueError("基线 files[%r] 缺少 sha256 字段" % name)
    extra = data.get("extra_allowed", [])
    if not isinstance(extra, list) or any(not isinstance(x, str) for x in extra):
        raise ValueError("基线 extra_allowed 必须是字符串数组")
    return data


def scan(surface_dir: Path, baseline: dict) -> dict:
    """扫描冻结面目录，产出机器可读报告（不做任何写操作）。"""
    files = baseline.get("files", {})
    extra_allowed = list(baseline.get("extra_allowed", []))

    present = sorted(p.name for p in surface_dir.glob("*.py") if p.is_file())

    rows = []
    missing: list[str] = []
    mismatched: list[str] = []
    for name in sorted(files):
        entry = files[name] or {}
        expected_sha = str(entry.get("sha256") or "").lower()
        expected_bytes = entry.get("bytes")
        path = surface_dir / name
        row = {
            "name": name,
            "expected_sha256": expected_sha,
            "expected_bytes": expected_bytes,
            "actual_sha256": None,
            "actual_bytes": None,
            "status": "MISSING",
        }
        if path.is_file():
            row["actual_sha256"] = sha256_of(path)
            row["actual_bytes"] = path.stat().st_size
            if expected_sha and row["actual_sha256"] == expected_sha:
                row["status"] = "OK"
            else:
                row["status"] = "MISMATCH"
        rows.append(row)
        if row["status"] == "MISSING":
            missing.append(name)
        elif row["status"] == "MISMATCH":
            mismatched.append(name)

    extra = [n for n in present if n not in files and n not in extra_allowed]
    allowed_present = [n for n in present if n in extra_allowed]

    return {
        "ok": not missing and not mismatched and not extra,
        "checked": len(files),
        "files": rows,
        "missing": missing,
        "mismatched": mismatched,
        "extra": extra,
        "allowed_present": allowed_present,
        "allowed_absent": [n for n in extra_allowed if n not in present],
    }


def render_text(report: dict, baseline: dict, baseline_path: Path, surface_dir: Path) -> str:
    out: list[str] = []
    out.append("[冻结面] 基线：%s" % baseline_path)
    out.append("[冻结面] 目录：%s" % surface_dir)
    out.append("[冻结面] 冻结清单 %d 项（ADR-011 §3，必须一字不改）："
               % report["checked"])
    for row in report["files"]:
        if row["status"] == "OK":
            out.append("  OK          %-22s %8s B  %s"
                       % (row["name"], row["actual_bytes"], row["actual_sha256"][:16]))
        elif row["status"] == "MISSING":
            out.append("  %s %-22s 期望 %s / %s B，文件不存在"
                       % (PREFIX_MISSING, row["name"],
                          (row["expected_sha256"] or "")[:16], row["expected_bytes"]))
        else:
            out.append("  %s %-22s 期望 %s / %s B"
                       % (PREFIX_MISMATCH, row["name"],
                          (row["expected_sha256"] or "")[:16], row["expected_bytes"]))
            out.append("               实际 %s / %s B"
                       % ((row["actual_sha256"] or "")[:16], row["actual_bytes"]))

    allowed = baseline.get("extra_allowed", [])
    if allowed:
        out.append("[冻结面] 新增共享文件白名单（允许存在，不校验哈希）：")
        for name in allowed:
            if name in report["allowed_present"]:
                out.append("  已落地      %s" % name)
            else:
                out.append("  尚未落地    %s（跳过，不报错）" % name)

    if report["extra"]:
        out.append("[冻结面] %s（清单外的新文件，必须先登记再放行）："
                   % PREFIX_EXTRA)
        for name in report["extra"]:
            path = surface_dir / name
            try:
                sha = sha256_of(path)
                size = path.stat().st_size
            except OSError:
                sha, size = "-", "-"
            out.append("  %s %-22s sha256=%s bytes=%s" % (PREFIX_EXTRA, name, sha, size))

    if report["ok"]:
        out.append("冻结面校验通过（%d 项）" % report["checked"])
    else:
        out.append("冻结面校验失败（%d 项）：缺文件 %d / 哈希不符 %d / 多余文件 %d"
                   % (report["checked"], len(report["missing"]),
                      len(report["mismatched"]), len(report["extra"])))
        out.append("处置：冻结文件被改动 → 改回去，或由维护者显式执行 "
                   "--update --%s 刷新基线（ADR-011 需同步修订）" % CONFIRM_TOKEN)
    return "\n".join(out)


def update_baseline(baseline: dict, baseline_path: Path, surface_dir: Path) -> str:
    """刷新基线里已登记文件的 sha256/bytes（只改已登记项，不偷偷新增冻结项）。"""
    files = baseline.get("files", {})
    missing = [n for n in files if not (surface_dir / n).is_file()]
    if missing:
        raise ValueError("基线登记了但文件不存在，无法更新：%s" % ", ".join(sorted(missing)))
    new_files = {}
    for name in sorted(files):
        path = surface_dir / name
        new_files[name] = {
            "sha256": sha256_of(path),
            "bytes": path.stat().st_size,
        }
    baseline["files"] = new_files
    baseline["updated_at"] = datetime.date.today().isoformat()
    baseline.setdefault("schema_version", 1)
    baseline.setdefault("surface", "ADR-011 frozen shared guardrails")
    baseline.setdefault("surface_dir", "watchdog/_local_guardrails")
    baseline.setdefault("extra_allowed", [])
    baseline_path.write_text(
        json.dumps(baseline, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8")
    return baseline["updated_at"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="冻结面哈希闸：校验 ADR-011 冻结的共享护栏文件未被改动。")
    ap.add_argument("--json", action="store_true",
                    help="输出机器可读 JSON（默认输出中文对照表）")
    ap.add_argument("--update", action="store_true",
                    help="刷新基线里已登记文件的 sha256/bytes（仅供维护者显式更新）")
    ap.add_argument("--%s" % CONFIRM_TOKEN, dest="confirm", action="store_true",
                    help="与 --update 搭配的确认串：确认本次会改动冻结面基线")
    ap.add_argument("--baseline", default="",
                    help="基线文件路径（默认 <repo>/watchdog/frozen_hashes.json）")
    ap.add_argument("--surface-dir", default="",
                    help="冻结面目录（默认 <repo>/watchdog/_local_guardrails）")
    args = ap.parse_args(argv)

    if args.update and not args.confirm:
        return usage_error(
            "--update 会改动冻结面基线，必须同时传入 --%s（防止误触）" % CONFIRM_TOKEN)

    repo = default_repo_root()
    baseline_path = Path(args.baseline).resolve() if args.baseline \
        else repo / "watchdog" / "frozen_hashes.json"
    surface_dir = Path(args.surface_dir).resolve() if args.surface_dir \
        else repo / "watchdog" / "_local_guardrails"

    try:
        baseline = load_baseline(baseline_path)
    except ValueError as exc:
        return usage_error(str(exc))

    if not surface_dir.is_dir():
        return usage_error("冻结面目录不存在：%s" % surface_dir)

    if args.update:
        try:
            stamp = update_baseline(baseline, baseline_path, surface_dir)
        except (ValueError, OSError) as exc:
            return usage_error("更新基线失败：%s" % exc)
        if not args.json:
            print("[冻结面] 已刷新基线（updated_at=%s），刷新项：%s"
                  % (stamp, ", ".join(sorted(baseline.get("files", {})))))

    report = scan(surface_dir, baseline)
    report["baseline"] = str(baseline_path)
    report["surface_dir"] = str(surface_dir)
    report["extra_allowed"] = list(baseline.get("extra_allowed", []))
    report["exit_code"] = EXIT_OK if report["ok"] else EXIT_GATE

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report, baseline, baseline_path, surface_dir))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
