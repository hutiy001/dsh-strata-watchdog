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
    <dest>/<skill-name>/watchdog/<子包>/**.py    ← 仓库 watchdog/ 的 V2 python 包树
    <dest>/_local_guardrails/*.py                ← 仓库 watchdog/_local_guardrails/*.py

V2 包树（ADR-013 决策 1）
-----------------------
``watchdog/app/bootstrap.py`` 之类的新代码用**绝对包名**互相 import
（``from watchdog.context.engine import ...``），所以部署位上必须有一棵
可导入的 ``watchdog`` 包树。本工具把它镜像到 ``<dest>/<skill>/watchdog/``：

    <dest>/<skill>/watchdog/{adapters,app,compatibility,context,control,
                            infrastructure,intelligence,lifecycle,proxy,
                            resources}/**.py

排除项（任何层级命中即排除）：``scripts/``（已单独复制到 ``<skill>/scripts/``）、
``tests/``、``logs/``、``runtime/``、``_STATE/``、``__pycache__/``、
以及 ``_local_guardrails/`` —— **护栏不许进包树**（ADR-011 决策 2：
``_local_guardrails`` 只有技能目录同级那一份真源，智能层只转发不复制）。

搭完会做两道自检：
1. **结构自检**：10 个子包齐备 + 包树里没有护栏副本 + 同级护栏在位；
2. **可导入性自检**（ADR-013 决策 5）：把技能目录塞进 ``sys.path`` 后
   ``import watchdog.app.bootstrap``；``bootstrap.py`` 还没落地（并行开发中）
   → 报 SKIPPED_MISSING，**不算失败**；落地了但导入失败 → FAIL。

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

# V2 python 包树里要镜像过去的子包（ADR-013 决策 1）。
# 顺序即规范 §15 的目标结构顺序，读起来像目录清单。
PACKAGE_SUBPACKAGES = (
    "adapters",
    "app",
    "compatibility",
    "context",
    "control",
    "infrastructure",
    "intelligence",
    "lifecycle",
    "proxy",
    "resources",
)

# 包树里**不许**出现的目录名（任何层级命中即排除）。
# _local_guardrails 必须在名单里：ADR-011 决策 2 —— 护栏只有技能目录同级那一份，
# 包树里放一份就等于复制了冻结面（哈希闸只认一个真源）。
PACKAGE_EXCLUDE_DIRS = frozenset({
    "scripts",
    "tests",
    "logs",
    "runtime",
    "_STATE",
    "__pycache__",
    "_local_guardrails",
})

# 可导入性自检的目标模块（ADR-013 决策 5）。
IMPORT_CHECK_MODULE = "watchdog.app.bootstrap"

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


def _copy_package_tree(repo: Path, skill_dir: Path) -> dict:
    """把 V2 python 包树镜像到 ``<skill_dir>/watchdog/``（ADR-013 决策 1）。

    只复制 ``PACKAGE_SUBPACKAGES`` 里列出的子包，复制的是子包下的**全部文件**
    （当前全是 ``.py``；将来子包里出现 ``.json`` 模板之类也不会漏）；
    排除项见 ``PACKAGE_EXCLUDE_DIRS``（scripts/ 与 _local_guardrails/ 尤其关键：
    前者已单独复制到 ``<skill>/scripts/``，后者是 ADR-011 冻结面，只能有同级一份）。

    安装器（install-watchdog.ps1）与对账闸（verify-deploy-parity.ps1）用**同一口径**
    （同一份子包名单 + 同一份排除名单 + 同样的「全文件」范围），三边才对得上。

    返回 ``{"dir": str, "files": [...], "missing_subpackages": [...]}``。
    """
    pkg_root = repo / "watchdog"
    dst_root = skill_dir / "watchdog"
    copied: list[str] = []
    py_copied: list[str] = []
    missing: list[str] = []

    for name in PACKAGE_SUBPACKAGES:
        src_pkg = pkg_root / name
        if not src_pkg.is_dir():
            missing.append(name)
            continue
        for src in sorted(src_pkg.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(pkg_root)
            # 任何一层命中排除名单就跳过（目录级排除 + 文件级排除都覆盖）
            if any(part in PACKAGE_EXCLUDE_DIRS for part in rel.parts[:-1]):
                continue
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(rel.as_posix())
            if src.suffix == ".py":
                py_copied.append(rel.as_posix())

    return {
        "dir": str(dst_root),
        "files": copied,
        "py_files": py_copied,
        "missing_subpackages": missing,
    }


def check_package_layout(pkg: dict, guard_dir: Path) -> dict:
    """包树结构自检（ADR-013 决策 5 的第 1 道：结构）。

    查四件事：
    1. 10 个子包是否齐备（在**仓库侧**判定更准，所以用 ``missing_subpackages``）——
       缺子包只**告警**不失败（并行开发期间可能还没落地）；
    2. 包树里**不许**有护栏副本（``_local_guardrails`` 一个字节都不许进来）；
    3. 包树根**不许**有 ``__init__.py``（保持命名空间包形态，见决策 2）；
    4. 同级护栏目录必须在位（护栏的唯一定位是 ``<skill>/../_local_guardrails``）。

    返回 ``{"ok": bool, "problems": [...], "warnings": [...]}``：
    ``problems`` 非空 → FAIL；``warnings`` 只提示。
    """
    pkg_dir = Path(pkg["package_dir"])
    problems: list[str] = []
    warnings: list[str] = []

    for name in pkg.get("missing_subpackages") or []:
        warnings.append("仓库里缺少子包 watchdog/%s（并行开发中，未落地）" % name)

    # 包树里不能有护栏副本（任何层级都不许）
    if pkg_dir.is_dir():
        for path in pkg_dir.rglob("*"):
            if path.name == "_local_guardrails":
                problems.append("包树里出现了护栏副本：%s" % path)
        # 包树根不许有 __init__.py：watchdog/ 必须是**命名空间包**，
        # 否则 sys.path 里任何同名普通包都会整个盖掉我们（ADR-013 决策 2）。
        init = pkg_dir / "__init__.py"
        if init.exists():
            problems.append("包树根出现了 __init__.py（会破坏命名空间包形态）：%s" % init)

    # 同级护栏必须在位
    if not guard_dir.is_dir():
        problems.append("同级护栏目录不存在：%s" % guard_dir)
    else:
        if not any(guard_dir.glob("*.py")):
            problems.append("同级护栏目录里没有 .py：%s" % guard_dir)

    return {"ok": not problems, "problems": problems, "warnings": warnings}


def check_importable(skill_dir: Path) -> dict:
    """可导入性自检（ADR-013 决策 5 的第 2 道）。

    把**技能目录**塞进 ``sys.path``，然后 ``import watchdog.app.bootstrap`` ——
    这正是部署位上 ``scripts/watchdog_service.py`` 的导入方式（sys.path 根是
    ``<SkillDir>``，包名是 ``watchdog``，因为 ``watchdog/`` 没有 ``__init__.py``
    而走命名空间包机制）。

    ``bootstrap.py`` 还没落地（并行开发中）→ 报 ``SKIPPED_MISSING``，**不算失败**；
    落地了但导入失败 → ``FAIL``。

    另外顺带查一次**同名包遮蔽**：``watchdog`` 这个名字在 PyPI 上是存在的
    （文件系统事件监控库）。如果目标机器装了那个库，它带 ``__init__.py``，
    是**普通包**，按 import 规则会**整个盖掉**我们的命名空间包（实测：
    ``watchdog.__path__`` 只剩 site-packages 那一段，``watchdog.app`` 直接
    ImportError）。所以自检里同时断言 ``watchdog.__path__`` 里有我们
    ``<skill_dir>/watchdog`` 这一段 —— 被遮蔽了就明确报 ``FAIL_SHADOWED``，
    别等到线上才发现。
    """
    module = IMPORT_CHECK_MODULE
    target = skill_dir / "watchdog" / "app" / "bootstrap.py"

    if not target.is_file():
        return {
            "module": module,
            "status": "SKIPPED_MISSING",
            "returncode": None,
            "output": "目标模块还不存在（并行开发中）：%s —— 跳过可导入性自检" % target,
        }

    # 一次性做两件事（顺序有讲究）：
    #   ① 先断言 watchdog.__path__ 里含我们 <skill>/watchdog 那一段 —— 挡住「同名第三方
    #      包遮蔽」（PyPI 上确实有个叫 watchdog 的库，它是普通包，带 __init__.py，
    #      按 import 规则会**整个盖掉**命名空间包）；
    #   ② 再 import 目标模块，证明包树本身可导入。
    # 用 chr(92) 表示反斜杠，避开多层转义；路径用 repr() 注入。
    probe = (
        "import sys\n"
        "sys.path.insert(0, " + repr(str(skill_dir)) + ")\n"
        "import watchdog\n"
        "_want = " + repr(str(skill_dir / "watchdog")) + ".replace(chr(92), '/')\n"
        "_paths = [str(x).replace(chr(92), '/') for x in watchdog.__path__]\n"
        "if not any(p.rstrip('/').endswith(_want.rstrip('/')) for p in _paths):\n"
        "    sys.stderr.write('SHADOWED watchdog.__path__ = ' + repr(_paths) + '\\n')\n"
        "    sys.exit(3)\n"
        "import " + module + "\n"
    )
    proc = subprocess.run(
        # -B：不写 .pyc —— 可导入性自检不该在舞台里留下 __pycache__
        # （舞台要能当「部署位的逐字节镜像」用于哈希对账）。
        [sys.executable, "-B", "-c", probe],
        cwd=str(skill_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode == 0:
        status = "PASS"
    elif proc.returncode == 3:
        status = "FAIL_SHADOWED"
    else:
        status = "FAIL"
    return {
        "module": module,
        "status": status,
        "returncode": proc.returncode,
        "output": out.strip(),
    }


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
    package = _copy_package_tree(repo, skill_dir)

    return {
        "dest": str(dest),
        "skill_name": skill_name,
        "skill_dir": str(skill_dir),
        "guardrails_dir": str(guard_dir),
        "scripts_dir": str(scripts_dst),
        "config_json": str(skill_dir / "config.json"),
        "package_dir": package["dir"],
        "scripts": scripts,
        "guardrails": guards,
        "placeholders": placeholders,
        "package_files": package["files"],
        "package_py_files": package["py_files"],
        "package_missing_subpackages": package["missing_subpackages"],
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

    # ── ADR-013：包树结构自检 + 可导入性自检 ──────────────────────────────
    # 结构自检永远跑（子包齐备 / 护栏没进包树 / 同级护栏在位）；
    # 可导入性自检在包树镜像完之后跑，bootstrap.py 还没落地时跳过而非失败。
    layout_check = check_package_layout(stage, Path(stage["guardrails_dir"]))
    stage["package_layout_check"] = layout_check
    if not layout_check["ok"]:
        exit_code = EXIT_FAIL

    import_check = check_importable(Path(stage["skill_dir"]))
    stage["package_import_check"] = import_check
    if import_check["status"] in ("FAIL", "FAIL_SHADOWED"):
        exit_code = EXIT_FAIL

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
        print("[搭台] V2 包树：%s（%d 个文件，其中 %d 个 .py，%d 个子包）"
              % (stage["package_dir"], len(stage["package_files"]),
                 len(stage.get("package_py_files") or []),
                 len(PACKAGE_SUBPACKAGES) - len(stage["package_missing_subpackages"])))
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
        print("")
        print("[搭台] ── 包树结构自检 → %s" % ("PASS" if layout_check["ok"] else "FAIL"))
        for problem in layout_check["problems"]:
            print("  %s" % problem)
        for warning in layout_check.get("warnings") or []:
            print("  [告警] %s" % warning)
        print("[搭台] ── 可导入性自检 %s → %s"
              % (import_check["module"], import_check["status"]))
        if import_check.get("output"):
            print(import_check["output"])
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
