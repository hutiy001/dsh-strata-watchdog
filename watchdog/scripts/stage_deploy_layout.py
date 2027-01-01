#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按「部署布局」搭临时舞台（跨平台，纯标准库）。

为什么需要这个工具
------------------
``watchdog/scripts/selftest_strata_blocks.py`` 与 ``selftest_strata_compact_sync.py``
按 **部署布局契约** 解析路径：

    SKILL_DIR = Path(__file__).resolve().parents[1]          # 技能目录
    GUARD     = SKILL_DIR.parent / "_local_guardrails"       # 与技能目录同级的共享护栏
    CONFIG    = SKILL_DIR / "config.json"                    # 技能目录下的真配置

仓库里 ``watchdog/`` 既不是技能目录，``watchdog/_local_guardrails/`` 也不是
``watchdog/`` 的同级兄弟，``watchdog/config.json`` 也不存在（只有 ``config.example.json``），
所以这两个自检脚本 **在仓库内直接跑必然失败** —— 这是布局问题，不是代码缺陷。

本工具把仓库内容按部署布局复制到一个临时目录，于是自检脚本可以在「正确布局」里跑：

    <dest>/<skill-name>/scripts/*.py            ← 仓库 watchdog/scripts/*.py
    <dest>/<skill-name>/config.json              ← 仓库 watchdog/config.example.json
    <dest>/<skill-name>/runtime|logs|_STATE/     ← 占位目录（.gitkeep）
    <dest>/_local_guardrails/*.py                ← 仓库 watchdog/_local_guardrails/*.py

用法
----
    python watchdog/scripts/stage_deploy_layout.py --dest %TEMP%\\v21-ci-stage
    python watchdog/scripts/stage_deploy_layout.py --dest %TEMP%\\v21-ci-stage --run-selftests
    python watchdog/scripts/stage_deploy_layout.py --dest ... --json

约束
----
* 只读仓库、只写 ``--dest``：**绝不修改仓库任何文件**。
* 可重复执行（重复调用只会刷新舞台内容，不会残留旧文件）。
* 退出码：0 成功；1 舞台搭建/自检失败；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

DEFAULT_SKILL_NAME = "strata-local-autopilot"

# 会被复制进舞台的自检脚本（部署布局契约的消费者）
SELFTESTS = (
    "selftest_strata_blocks.py",
    "selftest_strata_compact_sync.py",
)

# 真实部署位的路径特征：命中即拒绝（防止手滑把线上部署当 --dest 删了）
DEPLOY_GUARDS = (
    ".workbuddy" + os.sep + "skills",
    ".dsh" + os.sep + "skills",
)


def default_repo_root() -> Path:
    # watchdog/scripts/stage_deploy_layout.py → 仓库根
    return Path(__file__).resolve().parents[2]


def usage_error(msg: str) -> int:
    sys.stderr.write("[搭台] 参数错误：%s\n" % msg)
    return EXIT_USAGE


def _guard_dest(dest: Path) -> None:
    """安全栏：拒绝把真实部署位当舞台，避免误删线上文件。"""
    text = str(dest)
    lowered = text.lower().replace("/", os.sep)
    for marker in DEPLOY_GUARDS:
        if marker.lower() in lowered:
            raise ValueError(
                "拒绝在真实部署位上搭台：%s（--dest 不得指向 .workbuddy/skills 或 .dsh/skills）" % dest)
    if dest == Path(dest.anchor) or len(dest.parts) <= 2:
        raise ValueError("拒绝把根目录当舞台：%s" % dest)


def _copy_py(src_dir: Path, dst_dir: Path) -> list[str]:
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    for src in sorted(src_dir.glob("*.py")):
        if not src.is_file():
            continue
        shutil.copy2(src, dst_dir / src.name)
        copied.append(src.name)
    return copied


def _copy_placeholders(repo: Path, skill_dir: Path) -> list[str]:
    """复制 runtime/logs/_STATE 的占位文件（.gitkeep 之类）。"""
    made = []
    for name in ("runtime", "logs", "_STATE"):
        src_dir = repo / "watchdog" / name
        dst_dir = skill_dir / name
        dst_dir.mkdir(parents=True, exist_ok=True)
        if not src_dir.is_dir():
            continue
        for src in sorted(src_dir.iterdir()):
            if not src.is_file():
                continue
            if src.name.endswith(".log") or src.suffix in (".json", ".jsonl"):
                continue  # 运行期产物，不进舞台
            shutil.copy2(src, dst_dir / src.name)
            made.append("%s/%s" % (name, src.name))
    return made


def build_stage(repo: Path, dest: Path, skill_name: str, clean: bool = True) -> dict:
    """按部署布局搭台。返回结构化结果（供 --json 输出）。"""
    _guard_dest(dest)

    skill_dir = dest / skill_name
    guard_dir = dest / "_local_guardrails"
    scripts_src = repo / "watchdog" / "scripts"
    guards_src = repo / "watchdog" / "_local_guardrails"
    config_example = repo / "watchdog" / "config.example.json"

    for required in (scripts_src, guards_src):
        if not required.is_dir():
            raise ValueError("仓库源目录不存在：%s" % required)
    if not config_example.is_file():
        raise ValueError("仓库缺少 %s（无法生成 config.json）" % config_example)

    if clean:
        # 只清理本工具管理的两个子树，不动 dest 里其他东西
        for target in (skill_dir, guard_dir):
            if target.exists():
                shutil.rmtree(target)

    dest.mkdir(parents=True, exist_ok=True)
    skill_dir.mkdir(parents=True, exist_ok=True)
    scripts_dst = skill_dir / "scripts"
    guard_dir.mkdir(parents=True, exist_ok=True)

    scripts = _copy_py(scripts_src, scripts_dst)
    guards = _copy_py(guards_src, guard_dir)
    shutil.copy2(config_example, skill_dir / "config.json")
    placeholders = _copy_placeholders(repo, skill_dir)

    return {
        "dest": str(dest),
        "skill_name": skill_name,
        "skill_dir": str(skill_dir),
        "guardrails_dir": str(guard_dir),
        "scripts_dir": str(scripts_dst),
        "config_json": str(skill_dir / "config.json"),
        "scripts": scripts,
        "guardrails": guards,
        "placeholders": placeholders,
    }


def posix_cannot_load_windll() -> bool:
    """POSIX 上 ``ctypes`` 根本不定义 ``WinDLL``（CPython 只在 os.name=="nt" 下定义）。

    用于**结构化**判定「这是平台限制而不是回归失败」，而不是靠匹配报错文本
    （报错文本随 Python 版本会变，字符串匹配太脆）。
    """
    try:
        import ctypes  # noqa: PLC0415 - 运行时按需探测
    except Exception:
        return True
    return not hasattr(ctypes, "WinDLL")


def failure_is_windll_related(out: str) -> bool:
    """判定失败**是否可以归因于** POSIX 上缺少 ``ctypes.WinDLL``。

    只认两种**结构化**证据：
      1. 报错类型是 ``AttributeError`` 且属性名是 ``WinDLL``；
      2. 报错文本里出现 ``has no attribute 'WinDLL'``（CPython 3.10+ 的措辞）。

    为什么要这么严：POSIX 腿把失败归类成 ``SKIPPED_PLATFORM`` 就等于**豁免**了这次
    检查；如果任何失败都被豁免，真回归会被绿灯掩盖。只有能归因到 WinDLL 的失败
    才是真平台限制，其余一律按 FAIL 报出去。
    """
    if "WinDLL" not in out:
        return False
    if "has no attribute" in out and "WinDLL" in out:
        return True
    return "AttributeError" in out


def run_selftests(stage: dict) -> tuple[int, list[dict]]:
    """在舞台上依次跑两个自检脚本，透传退出码。

    返回 (整体退出码, 每项结果列表)。
    """
    results: list[dict] = []
    overall = EXIT_OK
    scripts_dir = Path(stage["scripts_dir"])
    skill_dir = Path(stage["skill_dir"])

    for name in SELFTESTS:
        script = scripts_dir / name
        if not script.is_file():
            results.append({"name": name, "status": "MISSING", "returncode": None,
                            "output": "舞台里没有 %s" % name})
            overall = EXIT_FAIL
            continue
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(skill_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        # 非 Windows 平台：watchdog_service.py 模块级 ctypes.WinDLL("kernel32")
        # 在 POSIX 上不存在（ctypes 只在 os.name=="nt" 下定义 WinDLL）→ 这两个自检
        # 依赖 Windows 内核 API，本质上只能在 Windows 跑。这是**平台限制**，
        # 不是回归失败：单独归类为 SKIPPED，并把真实原因如实打出来。
        # 判定用结构化探测（ctypes 有无 WinDLL），不靠匹配报错文本。
        platform_limited = False
        if (proc.returncode != 0 and os.name != "nt"
                and posix_cannot_load_windll()
                and failure_is_windll_related(out)):
            platform_limited = True
        if proc.returncode == 0:
            status = "PASS"
        elif platform_limited:
            status = "SKIPPED_PLATFORM"
        else:
            status = "FAIL"
        results.append({
            "name": name,
            "status": status,
            "returncode": proc.returncode,
            "output": out,
        })
        if status == "FAIL":
            overall = EXIT_FAIL
    return overall, results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="按部署布局搭临时舞台（跨平台，纯标准库）")
    ap.add_argument("--dest", required=True, help="舞台根目录（会被创建/刷新）")
    ap.add_argument("--skill-name", default=DEFAULT_SKILL_NAME,
                    help="技能目录名（默认 %s）" % DEFAULT_SKILL_NAME)
    ap.add_argument("--repo-root", default="",
                    help="仓库根（默认按本脚本位置推导）")
    ap.add_argument("--no-clean", dest="clean", action="store_false",
                    help="不清空已存在的舞台子树（默认清空，保证可重复执行）")
    ap.add_argument("--run-selftests", action="store_true",
                    help="搭完后自动跑两个 strata 自检脚本并透传退出码")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args(argv)

    repo = Path(args.repo_root).resolve() if args.repo_root else default_repo_root()
    if not (repo / "watchdog").is_dir():
        return usage_error("仓库根不对：%s（缺少 watchdog/）" % repo)

    try:
        dest = Path(args.dest).resolve()
    except OSError as exc:
        return usage_error("--dest 无法解析：%s" % exc)

    try:
        stage = build_stage(repo, dest, args.skill_name, clean=args.clean)
    except ValueError as exc:
        return usage_error(str(exc))
    except OSError as exc:
        sys.stderr.write("[搭台] 失败：%s\n" % exc)
        return EXIT_FAIL

    exit_code = EXIT_OK
    selftests: list[dict] = []
    if args.run_selftests:
        exit_code, selftests = run_selftests(stage)
        stage["selftests"] = selftests

    stage["ok"] = exit_code == EXIT_OK
    stage["exit_code"] = exit_code

    if args.json:
        print(json.dumps(stage, ensure_ascii=False, indent=2))
    else:
        print("[搭台] 舞台根：%s" % stage["dest"])
        print("[搭台] 技能目录：%s" % stage["skill_dir"])
        print("[搭台] 共享护栏：%s" % stage["guardrails_dir"])
        print("[搭台] config.json：%s（源：watchdog/config.example.json）"
              % stage["config_json"])
        print("[搭台] 脚本 %d 个：%s" % (len(stage["scripts"]), ", ".join(stage["scripts"])))
        print("[搭台] 护栏 %d 个：%s" % (len(stage["guardrails"]), ", ".join(stage["guardrails"])))
        for item in selftests:
            print("")
            print("[搭台] ── 自检 %s → %s（exit=%s）"
                  % (item["name"], item["status"], item["returncode"]))
            if item.get("output"):
                print(item["output"].rstrip())
        if selftests:
            failed = [i for i in selftests if i["status"] == "FAIL"]
            skipped = [i for i in selftests if i["status"] == "SKIPPED_PLATFORM"]
            if failed:
                print("[搭台] 自检失败：%s" % ", ".join(i["name"] for i in failed))
            if skipped:
                print("[搭台] 平台限制跳过：%s（watchdog_service.py 依赖 Windows "
                      "kernel32，POSIX 上无法导入；权威结果看 Windows 腿）"
                      % ", ".join(i["name"] for i in skipped))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
