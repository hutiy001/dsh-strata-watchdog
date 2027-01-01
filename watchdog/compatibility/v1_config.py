# -*- coding: utf-8 -*-
"""watchdog.compatibility.v1_config — V1 配置读 / V2 迁移 / 危险默认值检测（规范 §14）。

**删除条件：验收 G4 双项目全绿后独立 PR 移除（ADR-011）。**

三条硬规则（§14）在本模块的落法：

1. **读时兼容**：V1 配置可读（UTF-8，容忍 BOM），缺 V2 键不报错，只**报告**。
   → ``load_v1_config(path) -> (raw_config, report)``；``report`` 含
   ``warnings`` / ``errors`` / ``unknown_fields``（顶层 + ``proxy.*`` 二级路径）
   / ``missing_optional``（V1 缺、V2 需要、已用默认值补上的键）
   / ``schema_version_added``。
2. **写时输出新键位**：迁移补 ``schema_version`` 与 V2 新键默认值，**只增不改名
   不删**；**全部未知字段保留**并报告（绝不静默丢弃）。
   → ``migrate_to_v2(raw) -> (new_config, report)``；**入参 raw 不被就地修改**。
3. **危险默认值不得静默采用**：迁移若**扩大了网络暴露**或**破坏了数据/持久化
   保护**，必须显式告警。
   → ``is_dangerous_default_change(old, new) -> list[str]``。

已知结构与迁移的**权威实现**是 ``watchdog/infrastructure/config.py``（V2 配置的
唯一真相）；本模块**转发**给它，不复制一份 schema 表（复制即漂移）。仅当该模块
不可导入时，才退回到本文件内的最小兜底表。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "V2_SCHEMA_VERSION",
    "PUBLIC_LISTEN_HOSTS",
    "V2_ADDITIONS",
    "DANGEROUS_RULES",
    "load_v1_config",
    "migrate_to_v2",
    "is_dangerous_default_change",
    "unknown_fields_of",
]

#: V2 配置结构版本（与 ``watchdog.infrastructure.config.SCHEMA_VERSION`` 一致）。
V2_SCHEMA_VERSION = 2

#: 对外暴露的监听地址（§14：只警告，不静默改写）。
PUBLIC_LISTEN_HOSTS = frozenset({"0.0.0.0", "::"})

#: 回环地址集合（从这些地址迁到公网地址 = 扩大暴露）。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: V2 相对 V1 新增的键（迁移时只补默认值，不改名、不删除、不覆盖既有值）。
#: 与 ``watchdog.infrastructure.config._V2_ADDITIONS`` 同口径；导入失败时用这份兜底。
V2_ADDITIONS: Tuple[Tuple[Tuple[str, ...], Any], ...] = (
    (("schema_version",), V2_SCHEMA_VERSION),
    (("proxy", "auto_compact", "trigger_ratio"), 0.9),
    (("proxy", "auto_compact", "summary_gate_enabled"), True),
    (("proxy", "auto_compact", "block_distill_enabled"), True),
    (("proxy", "auto_compact", "cache_summaries"), True),
    (("proxy", "auto_compact", "strict_quality"), True),
    (("proxy", "auto_compact", "fsync_mode"), "strict"),
)

#: 兜底最小已知结构（只在 ``watchdog.infrastructure.config`` 不可导入时使用）。
_FALLBACK_KNOWN_SCHEMA: Dict[str, Any] = {
    "$comment": None,
    "schema_version": None,
    "models": {"default": None, "*": None},
    "server": None,
    "proxy": {
        "enabled": None,
        "listen_host": None,
        "listen_port": None,
        "relay_timeout_sec": None,
        "hotload_on_paths": None,
        "wake_on_models_probe": None,
        "codex_trim_app_tools": None,
        "auto_compact": None,
        "guardrails": None,
        "external_state": None,
    },
    "lifecycle": None,
    "peer_autostop": None,
}


def _infra():
    """取 ``watchdog.infrastructure.config``（不可导入时返回 None）。"""
    try:
        from ..infrastructure import config as infra
        return infra
    except Exception:
        try:
            import watchdog.infrastructure.config as infra   # type: ignore
            return infra
        except Exception:
            return None


def _get_path(node: Any, path: Tuple[str, ...]) -> Tuple[bool, Any]:
    """按路径取值，返回 (是否存在, 值)。"""
    cursor: Any = node
    for part in path:
        if not isinstance(cursor, Mapping) or part not in cursor:
            return False, None
        cursor = cursor[part]
    return True, cursor


def _set_path(node: Dict[str, Any], path: Tuple[str, ...], value: Any) -> bool:
    """按路径写值；父节点缺失时返回 False（不凭空造中间层）。"""
    parent = node
    for part in path[:-1]:
        nxt = parent.get(part)
        if not isinstance(nxt, dict):
            return False
        parent = nxt
    parent[path[-1]] = copy.deepcopy(value)
    return True


def _fallback_unknown_fields(raw: Mapping[str, Any]) -> List[str]:
    """兜底未知字段收集（顶层 + ``proxy.*`` 二级）。"""

    def walk(node: Any, schema: Any, prefix: Tuple[str, ...], out: List[str]) -> None:
        if schema is None or not isinstance(node, Mapping):
            return
        for key in node:
            child = None
            matched = key in schema
            if matched:
                child = schema[key]
            elif isinstance(schema, dict) and "*" in schema:
                child = schema["*"]
                matched = True
            if not matched:
                out.append(".".join(prefix + (str(key),)))
                continue
            walk(node[key], child, prefix + (str(key),), out)

    out: List[str] = []
    walk(raw, _FALLBACK_KNOWN_SCHEMA, (), out)
    return sorted(out)


def unknown_fields_of(raw: Mapping[str, Any]) -> List[str]:
    """未知字段路径列表（点分、已排序）——转发到权威实现，不复制 schema。"""
    infra = _infra()
    if infra is not None:
        try:
            return list(infra.collect_unknown_fields(raw))
        except Exception:
            pass
    return _fallback_unknown_fields(raw)


# --------------------------------------------------------------------- 读

def load_v1_config(path: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """读取 V1 配置（UTF-8，容忍 BOM）→ ``(raw_config, report)``。

    ``report`` 结构::

        {
          "path": str,
          "schema_version": int|None,        # 文件里已有的版本（无 ⇒ 按 V1 对待）
          "schema_version_added": bool,       # 文件里**没有**版本 ⇒ 迁移时会补
          "warnings": [...],
          "errors": [...],                    # 校验错误（读兼容层不抛，只报告）
          "unknown_fields": [...],            # 顶层 + proxy.* 二级未知键路径
          "missing_optional": [...],          # V1 缺、V2 需要、已用默认值补上的键
        }

    **兼容层不抛异常**：读 V1 配置失败时 ``raw_config`` 为空 dict，错误全部落在
    ``report["errors"]`` 里，由调用方决定是否中断（不让兼容层挡路）。
    """
    target = os.fspath(path)
    report: Dict[str, Any] = {
        "path": os.path.abspath(target),
        "schema_version": None,
        "schema_version_added": False,
        "warnings": [],
        "errors": [],
        "unknown_fields": [],
        "missing_optional": [],
    }
    raw: Dict[str, Any] = {}

    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        report["errors"].append("配置文件不可读：%s（%s）" % (target, exc))
        return raw, report

    try:
        text = data.decode("utf-8-sig")            # 容忍 BOM
    except UnicodeDecodeError as exc:
        report["errors"].append("配置文件不是 UTF-8 编码：%s（%s）" % (target, exc))
        return raw, report

    try:
        parsed = json.loads(text)
    except ValueError as exc:
        report["errors"].append("配置 JSON 解析失败：%s（%s）" % (target, exc))
        return raw, report

    if not isinstance(parsed, dict):
        report["errors"].append("配置根不是 JSON 对象（实际 %s）" % type(parsed).__name__)
        return raw, report

    raw = parsed
    version = raw.get("schema_version")
    if isinstance(version, int) and not isinstance(version, bool):
        report["schema_version"] = int(version)
    else:
        report["schema_version_added"] = True
        report["warnings"].append("缺少 schema_version（按 V1 配置兼容读取）")

    infra = _infra()
    if infra is not None:
        try:
            errors, warnings = infra.validate_config(raw)
            report["errors"].extend(errors)
            report["warnings"].extend(warnings)
        except Exception as exc:
            report["warnings"].append("校验器异常（已忽略）：%s" % exc)

    report["unknown_fields"] = unknown_fields_of(raw)
    if report["unknown_fields"]:
        report["warnings"].append("保留未知字段 %d 项（不丢弃）：%s"
                                  % (len(report["unknown_fields"]),
                                     ", ".join(report["unknown_fields"][:8])))

    # 「V1 缺、V2 需要」的键：这里只**列出**（未改文件），迁移时才补默认值。
    missing: List[str] = []
    for path, _default in V2_ADDITIONS:
        found, _value = _get_path(raw, path)
        if not found:
            missing.append(".".join(path))
    report["missing_optional"] = missing
    if missing:
        report["warnings"].append("V2 新键缺失 %d 项（迁移时补默认值）：%s"
                                  % (len(missing), ", ".join(missing)))

    return raw, report


# --------------------------------------------------------------------- 迁移

def migrate_to_v2(raw: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """V1 配置 → V2 形状 → ``(new_config, report)``。

    口径（§14 / §19）：

    - **只增不改名不删**：补 ``schema_version`` 与 V2 新键默认值；既有值原样保留；
    - **全部未知字段保留**（未知字段路径进 ``report["unknown_fields"]``）；
    - **入参 raw 不被就地修改**（先深拷贝）；
    - 迁移若造成**扩大网络暴露 / 破坏数据保护**的默认值变化 → 记入
      ``report["dangerous_default_changes"]``（**报告，不静默采用**）。

    ``report`` 结构::

        {"changed_keys": [...], "unknown_fields": [...], "warnings": [...],
         "schema_version_added": bool, "dangerous_default_changes": [...]}
    """
    if not isinstance(raw, Mapping):
        raise ValueError("配置根不是 JSON 对象（实际 %s）" % type(raw).__name__)

    source = copy.deepcopy(dict(raw))
    migrated = copy.deepcopy(dict(raw))
    changed: List[str] = []
    warnings: List[str] = []

    infra = _infra()
    additions: Tuple[Tuple[Tuple[str, ...], Any], ...] = V2_ADDITIONS
    if infra is not None:
        try:
            additions = tuple(infra._V2_ADDITIONS)   # type: ignore[attr-defined]
        except Exception:
            additions = V2_ADDITIONS

    schema_added = False
    for path, default in additions:
        found, _value = _get_path(migrated, path)
        if found:
            continue                                # 已存在 → 不改（只增不改）
        parent_path = path[:-1]
        if parent_path:
            parent_found, parent = _get_path(migrated, parent_path)
            if not parent_found or not isinstance(parent, dict):
                warnings.append("未补 %s（父节点缺失）" % ".".join(path))
                continue
        else:
            parent = migrated
        parent[path[-1]] = copy.deepcopy(default)
        changed.append("%s=%r" % (".".join(path), default))
        if path == ("schema_version",):
            schema_added = True

    unknown = unknown_fields_of(migrated)
    if unknown:
        warnings.append("保留未知字段 %d 项（不丢弃）：%s"
                        % (len(unknown), ", ".join(unknown[:8])))

    listen_host = migrated.get("proxy", {}).get("listen_host") \
        if isinstance(migrated.get("proxy"), Mapping) else None
    if listen_host in PUBLIC_LISTEN_HOSTS:
        warnings.append("proxy.listen_host=%s 对外暴露（§12 默认回环；只告警，不静默改写）"
                        % listen_host)

    dangerous = is_dangerous_default_change(source, migrated)

    report = {
        "changed_keys": changed,
        "unknown_fields": unknown,
        "warnings": warnings,
        "schema_version_added": schema_added,
        "dangerous_default_changes": dangerous,
    }
    return migrated, report


# --------------------------------------------------------------------- 危险默认值

#: 危险默认值规则表：``(路径, 判定函数, 说明)``。
#: 判定函数签名 ``fn(old, new) -> bool``，True = 该变化属于危险类别。
def _bool_off(old: Any, new: Any) -> bool:
    """true → false（关掉了某个保护）。"""
    return bool(old) is True and bool(new) is False


def _loopback_to_public(old: Any, new: Any) -> bool:
    """回环 → 公网地址（扩大网络暴露）。"""
    return (old in _LOOPBACK_HOSTS) and (new in PUBLIC_LISTEN_HOSTS)


def _strict_to_loose(old: Any, new: Any) -> bool:
    """strict → 非 strict（持久化强度下降 = 掉电可能丢数据）。"""
    return str(old) == "strict" and str(new) != "strict"


#: ``(点分路径, 判定, 告警文本)``
DANGEROUS_RULES: Tuple[Tuple[str, Any, str], ...] = (
    ("proxy.listen_host", _loopback_to_public,
     "扩大网络暴露：监听地址从 %s 迁到 %s（§12/§14 禁止静默扩大暴露）"),
    ("proxy.auto_compact.enabled", _bool_off,
     "破坏数据保护：自动压缩被关闭（%s → %s；压缩块与摘要不再生成，历史数据可能无法召回）"),
    ("proxy.auto_compact.summary_gate_enabled", _bool_off,
     "破坏数据保护：摘要质量门禁被关闭（%s → %s；不合格摘要将被直接采用）"),
    ("proxy.auto_compact.strict_quality", _bool_off,
     "破坏数据保护：压缩质量严格模式被关闭（%s → %s）"),
    ("proxy.auto_compact.fsync_mode", _strict_to_loose,
     "破坏数据持久化：fsync_mode 从 %s 降级到 %s（掉电可能丢压缩事务）"),
    ("proxy.auto_compact.block_distill_enabled", _bool_off,
     "破坏数据保护：块蒸馏被关闭（%s → %s）"),
    ("lifecycle.auto_unload_on_idle", _bool_off,
     "行为变更：空闲自动卸载被关闭（%s → %s；模型常驻显存，占用与成本上升）"),
)


def is_dangerous_default_change(old: Mapping[str, Any],
                                 new: Mapping[str, Any]) -> List[str]:
    """检测迁移/改配是否**扩大了网络暴露或破坏了数据**（§14）。

    返回告警列表（每条一句话）；没有问题返回空列表。

    规则：

    - ``proxy.listen_host`` 回环 → ``0.0.0.0`` / ``::`` ⇒ 扩大网络暴露；
    - ``proxy.auto_compact.enabled`` true → false ⇒ 关闭压缩 = 破坏数据召回；
    - ``proxy.auto_compact.summary_gate_enabled`` / ``strict_quality`` /
      ``block_distill_enabled`` true → false ⇒ 质量与数据保护被削弱；
    - ``proxy.auto_compact.fsync_mode`` ``strict`` → 其它 ⇒ 持久化强度下降；
    - ``lifecycle.auto_unload_on_idle`` true → false ⇒ 行为变更（显存常驻）。
    """
    out: List[str] = []
    old_map = old if isinstance(old, Mapping) else {}
    new_map = new if isinstance(new, Mapping) else {}
    for path, judge, template in DANGEROUS_RULES:
        parts = tuple(path.split("."))
        old_found, old_value = _get_path(old_map, parts)
        new_found, new_value = _get_path(new_map, parts)
        if not (old_found and new_found):
            continue
        try:
            if not judge(old_value, new_value):
                continue
            # 模板里的两个占位符依次是「旧值 → 新值」；模板本身写死 %s 两次，
            # 因此不能只传一个参数（旧实现只传 new_value ⇒ TypeError 被 except
            # 吞掉 ⇒ 规则**静默失效**，这是 §14 最忌讳的那种静默）。
            detail = template % (old_value, new_value)
        except Exception:
            detail = "%s → %s" % (old_value, new_value)
        out.append("%s: %s" % (path, detail))
    return out
