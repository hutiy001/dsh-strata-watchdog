# -*- coding: utf-8 -*-
"""watchdog.compatibility.legacy_paths — `_local_guardrails` 旧路径解析与降级报告。

**删除条件：验收 G4 双项目全绿后独立 PR 移除（ADR-011）。**

冻结面（ADR-011 决策 2）：`_local_guardrails` **保持原位**，解析路径
``SKILL_DIR.parent / "_local_guardrails`` 不变；该目录 4 个文件是 llama / STRATA
同源共享的冻结面，**一个字节都不许改**（仓库 ↔ 线上哈希必须一致）。本模块只
读，不写、不改名、不搬移。

本模块只做三件事：

1. **按 V1 契约解析旧目录**：部署位（``SKILL_DIR.parent/_local_guardrails``）优先；
   不存在时回退到仓库内副本（源码态运行 / 单测需要），并把「用了回退」记下来；
   两者都没有 → 报告 ``missing``。
2. **报告旧目录的真实状态**（``legacy_dir_state``）：缺件或哈希与仓库基准不符 ⇒
   ``degraded=True``。这是 V1「静默降级」的**显式报告口**（A2 R9：旧部署位
   ``.dsh\\skills\\`` 同级没有 ``_local_guardrails`` ⇒ V1 四层能力静默失效）。
3. **白名单导入旧模块**（``import_legacy_module``）：只接受
   ``LEGACY_MODULE_NAMES`` 里的名字，拒绝任意模块名（防路径注入）。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Dict, List, Optional, Tuple

__all__ = [
    "LEGACY_MODULE_NAMES",
    "LEGACY_DIR_NAME",
    "default_skill_dir",
    "resolve_legacy_dir",
    "legacy_dir_state",
    "import_legacy_module",
    "import_legacy_module_from_dir",
    "try_import_legacy_module",
    "try_import_legacy_module_from_dir",
    "legacy_digest_report",
    "last_resolution",
    "set_repo_fallback_dir",
    "repo_fallback_dir",
]

#: 共享冻结面的 4 个旧模块（顺序即 ADR-011 列举顺序）。
LEGACY_MODULE_NAMES = ("guardrails", "external_state", "compact_blocks", "compact_archive")

#: V1 契约里的旧目录名（``SKILL_DIR.parent / "_local_guardrails"``）。
LEGACY_DIR_NAME = "_local_guardrails"

#: 上一次解析结果（``resolve_legacy_dir`` 每次都会刷新；"用了回退"就记在这里）。
_LAST_RESOLUTION: Dict[str, object] = {}

#: 仓库内副本的覆盖槽（None = 自动推导 ``<repo>/watchdog/_local_guardrails``）。
_REPO_FALLBACK_DIR: Optional[str] = None


# --------------------------------------------------------------------- 路径推导

def default_skill_dir() -> str:
    """源码态下的默认「技能目录」：``DSH_SKILL_DIR`` 环境变量优先，
    否则取本包的上级目录（``<repo>/watchdog``，等价于部署态的 SKILL_DIR）。
    """
    env = os.environ.get("DSH_SKILL_DIR")
    if env:
        return os.path.abspath(env)
    return str(Path(__file__).resolve().parent.parent)


def repo_fallback_dir() -> str:
    """仓库内 `_local_guardrails` 副本目录（源码态 / 单测的兜底来源）。"""
    if _REPO_FALLBACK_DIR:
        return _REPO_FALLBACK_DIR
    return str(Path(__file__).resolve().parent.parent / LEGACY_DIR_NAME)


def set_repo_fallback_dir(path: Optional[str]) -> None:
    """覆盖仓库兜底目录（部署/测试用；传 None 恢复自动推导）。

    为什么要留这个口子：兜底目录是**部署事实**而不是代码常量——把它做成可覆盖项，
    单测才能构造出「部署位和仓库副本都不存在」的真·missing 场景。
    """
    global _REPO_FALLBACK_DIR
    _REPO_FALLBACK_DIR = os.path.abspath(path) if path else None


def _deployed_dir(skill_dir: Optional[str]) -> str:
    """V1 契约的部署位：``SKILL_DIR.parent / "_local_guardrails"``。"""
    base = os.path.abspath(skill_dir) if skill_dir else default_skill_dir()
    return os.path.join(os.path.dirname(base), LEGACY_DIR_NAME)


def _record(source: str, path: str, deployed_path: str) -> None:
    _LAST_RESOLUTION.clear()
    _LAST_RESOLUTION.update({
        "path": path,
        "source": source,
        "used_fallback": source != "deployed",
        "deployed_path": deployed_path,
        "resolved_at": time.time(),
    })


def last_resolution() -> Dict[str, object]:
    """上一次 ``resolve_legacy_dir`` 的结果副本（含「用了回退」标记）。"""
    return dict(_LAST_RESOLUTION)


def resolve_legacy_dir(skill_dir: Optional[str] = None) -> str:
    """解析旧护栏目录（ADR-011 决策 2：路径不变，只补回退）。

    判定顺序：

    1. 部署位 ``SKILL_DIR.parent/_local_guardrails`` 存在 → 用它（source=deployed）；
    2. 否则仓库内副本存在 → 用它（source=repo_fallback，**"用了回退"已记录**）；
    3. 否则返回部署位路径（source=missing，调用方据此显式报告降级）。
    """
    deployed = _deployed_dir(skill_dir)
    if os.path.isdir(deployed):
        _record("deployed", deployed, deployed)
        return deployed
    fallback = repo_fallback_dir()
    if os.path.isdir(fallback):
        _record("repo_fallback", fallback, deployed)
        return fallback
    _record("missing", deployed, deployed)
    return deployed


# --------------------------------------------------------------------- 哈希与状态

def _sha256_file(path: str) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _baseline_digests() -> Dict[str, str]:
    """仓库内副本的哈希基准（部署态应当与它逐字节一致）。"""
    base = repo_fallback_dir()
    out: Dict[str, str] = {}
    for name in LEGACY_MODULE_NAMES:
        path = os.path.join(base, name + ".py")
        if os.path.isfile(path):
            digest = _sha256_file(path)
            if digest:
                out[name] = digest
    return out


def legacy_dir_state(skill_dir: Optional[str] = None, *,
                    directory: Optional[str] = None) -> Dict[str, object]:
    """旧护栏目录的真实状态报告（**显式降级报告口**）。

    返回::

        {
          "path": str,                       # 实际采用的目录
          "exists": bool,                    # 目录是否存在
          "source": "deployed"|"repo_fallback"|"missing",
          "modules": {name: {"exists": bool, "path": str,
                             "sha256": str|None, "size": int}},
          "missing_modules": [...],          # 缺件名单
          "mismatched_modules": [...],       # 与仓库基准哈希不符的文件
          "degraded": bool,                  # 缺件 / 缺目录 / 哈希不符 ⇒ True
          "deployed_path": str,              # V1 契约的部署位（便于运维核对）
        }

    ``degraded=True`` 的含义：**V1 四层能力（护栏 / 外置状态 / 块折叠 / 召回）
    有静默失效的风险**，必须显式报告，不能悄悄继续。

    ``directory``：显式指定要检查的目录（跳过「部署位 → 仓库回退」的解析）。
    智能层用它来报告**自己实际加载的那个目录**（服务可以显式指定旧护栏目录），
    免得报出的是另一个目录的状态。
    """
    deployed = _deployed_dir(skill_dir)
    if directory is not None:
        path = os.path.abspath(directory)
        source = "deployed" if os.path.isdir(path) else "missing"
    else:
        path = resolve_legacy_dir(skill_dir)
        source = str(_LAST_RESOLUTION.get("source") or "missing")
    exists = os.path.isdir(path)

    modules: Dict[str, Dict[str, object]] = {}
    missing: List[str] = []
    for name in LEGACY_MODULE_NAMES:
        file_path = os.path.join(path, name + ".py")
        ok = os.path.isfile(file_path)
        digest = _sha256_file(file_path) if ok else None
        try:
            size = os.path.getsize(file_path) if ok else 0
        except OSError:
            size = 0
        modules[name] = {"exists": ok, "path": file_path,
                         "sha256": digest, "size": size}
        if not ok:
            missing.append(name)

    baseline = _baseline_digests()
    mismatched: List[str] = []
    if source == "deployed":
        for name, info in modules.items():
            want = baseline.get(name)
            if want and info.get("sha256") and info["sha256"] != want:
                mismatched.append(name)

    degraded = (not exists) or bool(missing) or bool(mismatched)
    return {
        "path": path,
        "exists": exists,
        "source": source,
        "modules": modules,
        "missing_modules": missing,
        "mismatched_modules": mismatched,
        "degraded": degraded,
        "deployed_path": deployed,
    }


def legacy_digest_report(skill_dir: Optional[str] = None,
                          expected: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """4 个旧模块的 SHA256 与期望值对比（哈希闸的 Python 侧口径）。

    ``expected`` 缺省用**仓库内副本的哈希**作基准（部署态必须与它一致）。
    返回::

        {"path","source","expected","actual","missing","mismatched","ok"}
    """
    state = legacy_dir_state(skill_dir)
    baseline = _baseline_digests()
    want = dict(expected) if expected else dict(baseline)
    actual = {name: str(info.get("sha256") or "") or None
              for name, info in state["modules"].items()}   # type: ignore[union-attr]
    missing = [name for name, info in state["modules"].items()  # type: ignore[union-attr]
               if not info.get("exists")]
    mismatched = [name for name, digest in want.items()
                  if digest and actual.get(name) and actual[name] != digest]
    unknown_expected = [name for name in want if name not in LEGACY_MODULE_NAMES]
    return {
        "path": state["path"],
        "source": state["source"],
        "expected": want,
        "actual": actual,
        "missing": missing,
        "mismatched": mismatched,
        "unknown_expected": unknown_expected,
        "ok": (not missing) and (not mismatched) and (not unknown_expected),
    }


# --------------------------------------------------------------------- 导入

def import_legacy_module_from_dir(name: str, directory: str) -> ModuleType:
    """从**指定目录**导入旧模块（白名单校验后按文件路径加载）。

    与 V1 的 ``sys.path.insert(0, guard_dir)`` + ``from guardrails import ...``
    同名单例：模块注册在 ``sys.modules[name]`` 下，llama / STRATA 两个守夜人
    共享同一份模块状态（例如粘性关思考计数器）。
    """
    if name not in LEGACY_MODULE_NAMES:
        raise ValueError("非法旧模块名：%r（白名单：%s）"
                         % (name, ", ".join(LEGACY_MODULE_NAMES)))
    directory = os.path.abspath(directory)
    file_path = os.path.join(directory, name + ".py")
    if not os.path.isfile(file_path):
        raise ImportError("旧模块文件不存在：%s" % file_path)
    if directory not in sys.path:
        sys.path.insert(0, directory)

    cached = sys.modules.get(name)
    cached_file = getattr(cached, "__file__", None) if cached is not None else None
    if cached_file:
        try:
            if os.path.samefile(cached_file, file_path):
                return cached
        except OSError:
            pass

    spec = importlib.util.spec_from_file_location(name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError("旧模块加载失败：%s" % file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def import_legacy_module(name: str, skill_dir: Optional[str] = None) -> ModuleType:
    """按 V1 契约解析目录后导入旧模块（``skill_dir`` 传 None 用默认技能目录）。"""
    if name not in LEGACY_MODULE_NAMES:
        raise ValueError("非法旧模块名：%r（白名单：%s）"
                         % (name, ", ".join(LEGACY_MODULE_NAMES)))
    return import_legacy_module_from_dir(name, resolve_legacy_dir(skill_dir))


def try_import_legacy_module(name: str, skill_dir: Optional[str] = None
                             ) -> Tuple[Optional[ModuleType], Optional[str]]:
    """导入旧模块，**失败不抛**：返回 ``(module, error)``（成功时 error=None）。

    智能层用它做「降级不挡路」：旧模块缺失 / 语法错误 / 目录不存在时返回
    ``(None, 原因)``，由调用方**显式报告**降级，而不是让异常冒泡挡住正常请求。
    """
    if name not in LEGACY_MODULE_NAMES:
        return None, "非法旧模块名：%r（白名单：%s）" % (name, ", ".join(LEGACY_MODULE_NAMES))
    try:
        return import_legacy_module(name, skill_dir), None
    except Exception as exc:                                   # noqa: BLE001
        return None, "%s: %s" % (type(exc).__name__, exc)


def try_import_legacy_module_from_dir(name: str, directory: str
                                      ) -> Tuple[Optional[ModuleType], Optional[str]]:
    """从**指定目录**导入旧模块，**失败不抛**：返回 ``(module, error)``。"""
    if name not in LEGACY_MODULE_NAMES:
        return None, "非法旧模块名：%r（白名单：%s）" % (name, ", ".join(LEGACY_MODULE_NAMES))
    try:
        return import_legacy_module_from_dir(name, directory), None
    except Exception as exc:                                   # noqa: BLE001
        return None, "%s: %s" % (type(exc).__name__, exc)
