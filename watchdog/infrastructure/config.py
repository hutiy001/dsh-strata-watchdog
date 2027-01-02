# -*- coding: utf-8 -*-
"""watchdog.infrastructure.config — 配置解析 / 校验 / 不可变快照 / 原子落盘（规范 §14）。

本模块只做一件事链：**文件 → 已校验的不可变配置快照 → 原子落盘**。
不含任何业务决策，也不改动 `watchdog/context/policy.py`（压缩策略解析归它管）。

规范口径（§14，落地为本模块的三条硬规则）：

1. **配置带 schema_version，完整解析/校验成功后原子切换不可变配置快照。**
   → `load_config()` 先完整解析 + 校验，只有零错误时才产出 `ConfigSnapshot`；
     `ConfigSnapshot` 是 frozen dataclass + `MappingProxyType` 深冻结的只读视图。
2. **配置损坏不得静默采用会扩大网络暴露或破坏数据的危险默认值。**
   → JSON 解析失败、校验错误、未来版本 `schema_version` 一律抛 `ConfigError`；
     **任何路径都不返回「兜底默认配置」**。
     `proxy.listen_host` 是 `0.0.0.0` / `::` 时只报 warning，**绝不自动改写成
     127.0.0.1**（静默改变暴露面属于「扩大或改变网络暴露」的越权动作），
     改不改由运维显式决定。
3. **未知字段绝不丢弃。**
   → 未知键路径记入 `ConfigSnapshot.unknown_fields` 并产生 warning；
     `migrate_v1_config()` 迁移时保留全部未知字段（§19 配置迁移保留未知字段并报告）。

只依赖 Python 3.12 标准库（ADR-012 禁止第三方依赖）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .persistence import replace_with_retry

__all__ = [
    "SCHEMA_VERSION",
    "ConfigError",
    "ConfigSnapshot",
    "collect_unknown_fields",
    "canonical_digest",
    "load_config",
    "migrate_v1_config",
    "save_config_atomic",
    "save_config_atomic_report",
    "validate_config",
]

#: 当前支持的配置结构版本。V1 文件没有这个键（兼容读，warning）；V2 起显式携带。
SCHEMA_VERSION = 2

_LOG = logging.getLogger("watchdog.infrastructure.config")


# --------------------------------------------------------------------- 已知结构

# 已知键 → 子结构（None 表示叶子，值内容不限；dict 表示可再下钻的节点）。
# 「未知字段」= 不在这张表里的键；路径以点分形式给出（如 ``proxy.auto_compact.foo``）。
_MODEL_ENTRY_SCHEMA: Dict[str, Any] = {
    "alias": None,
    "model_id": None,
    "engine": None,
    "engine_image": None,
    "entry": None,
    "cwd": None,
    "config": None,
    "env": {"*": None},          # 环境变量名由用户自定
    "ctx_size": None,
    "tokenizer_dir": None,
    "prompt_overhead_tokens": None,
    "vision_max_tokens": None,
    "vram_peak_mib": None,
}

_AUTO_COMPACT_SCHEMA: Dict[str, Any] = {
    "enabled": None,
    "trigger_ratio": None,
    "reserve_for_reply": None,
    "keep_recent_messages": None,
    "block_min_tokens": None,
    "summary_max_tokens": None,
    "summary_timeout_sec": None,
    "summary_gate_enabled": None,
    "gate_extractive_max_chars": None,
    "block_distill_enabled": None,
    "block_summary_cap_ratio": None,
    "summary_input_max_tokens": None,
    "cache_summaries": None,
    "max_rounds": None,
    "strict_quality": None,      # V2 新键（质量门禁严格模式）
    "fsync_mode": None,          # V2 新键（压缩事务持久化强度）
    "huge_message": {
        "enabled": None,
        "min_tokens": None,
        "chunk_tokens": None,
        "chunk_summary_tokens": None,
        "max_chunks": None,
        "budget_sec": None,
        "touch_system_only_if_needed": None,
    },
}

_GUARDRAILS_SCHEMA: Dict[str, Any] = {
    "enabled": None,
    "detect_repeat": None,
    "detect_reasoning_flood": None,
    "reinject_goal": None,
    "think_off_on_hit": None,
    "sticky_think_off_turns": None,
}

_EXTERNAL_STATE_SCHEMA: Dict[str, Any] = {
    "enabled": None,
    "state_dir": None,
    "inject_contract": None,
    "inject_progress": None,
    "inject_summary": None,
    "record_turns": None,
    "auto_maintain": None,
    "auto_contract_min_chars": None,
    "auto_summary_items": None,
    "split_head_state": None,
    "loop_break": {
        "enabled": None,
        "similarity": None,
        "min_chars": None,
        "adjacent": None,
        "reinject_contract": None,
        "think_off_on_break": None,
    },
}

_PROXY_SCHEMA: Dict[str, Any] = {
    "enabled": None,
    "listen_host": None,
    "listen_port": None,
    "relay_timeout_sec": None,
    "hotload_on_paths": None,
    "wake_on_models_probe": None,
    "codex_trim_app_tools": {"enabled": None, "prefixes": None},
    "auto_compact": _AUTO_COMPACT_SCHEMA,
    "guardrails": _GUARDRAILS_SCHEMA,
    "external_state": _EXTERNAL_STATE_SCHEMA,
}

_KNOWN_SCHEMA: Dict[str, Any] = {
    "$comment": None,
    "schema_version": None,
    # models 下除 default 外的键都是模型键（动态命名），用通配符 "*" 承接
    "models": {"default": None, "*": _MODEL_ENTRY_SCHEMA},
    "server": {
        "python": None,
        "engine": None,
        "engine_image": None,
        "entry": None,
        "cwd": None,
        "config": None,
        "host": None,
        "port": None,
        "ctx_size": None,
        "vram_peak_mib": None,
    },
    "proxy": _PROXY_SCHEMA,
    "lifecycle": {
        "auto_unload_on_idle": None,
        "idle_timeout_sec": None,
        "service_loop_sec": None,
        "startup_timeout_sec": None,
        "cpu_activity_delta_sec": None,
        "engine_crash_reload_sec": None,
        "engine_image": None,
        "engine_exit_timeout_sec": None,
        "ready_path": None,
        "gpu_group": None,
        "gpu_lease_ttl_sec": None,
        "gpu_peak_reserve_mib": None,
    },
    "peer_autostop": {
        "enabled": None,
        "peer_name": None,
        "peer_dir": None,
        "peer_script": None,
        "peer_internal_port": None,
        "timeout_sec": None,
        "$note": None,
    },
    # §14 容量保护：磁盘保留水位（MiB）与周期检查间隔（秒）
    "disk_reserve_mib": None,
    "capacity_check_sec": None,
}

#: 对外暴露的监听地址（§14：不得静默扩大网络暴露，故只警告不改写）
_PUBLIC_LISTEN_HOSTS = frozenset({"0.0.0.0", "::"})

#: V2 相对 V1 新增的键（迁移时只补默认值，不改名、不删除、不覆盖既有值）
_V2_ADDITIONS: Tuple[Tuple[Tuple[str, ...], Any], ...] = (
    (("schema_version",), SCHEMA_VERSION),
    (("proxy", "auto_compact", "trigger_ratio"), 0.9),
    (("proxy", "auto_compact", "summary_gate_enabled"), True),
    (("proxy", "auto_compact", "block_distill_enabled"), True),
    (("proxy", "auto_compact", "cache_summaries"), True),
    (("proxy", "auto_compact", "strict_quality"), True),
    (("proxy", "auto_compact", "fsync_mode"), "strict"),
)


# --------------------------------------------------------------------- 工具

class ConfigError(Exception):
    """配置读取 / 解析 / 校验失败。

    `errors` 携带逐条错误说明（校验失败时是全部错误项；解析失败时是原因描述）。
    本异常**绝不携带兜底默认值** —— 损坏配置只能让人看见错误，不能悄悄继续。
    """

    def __init__(self, message: str, errors: Optional[Sequence[str]] = None):
        super().__init__(message)
        self.errors: List[str] = list(errors or [])


def _freeze(value: Any) -> Any:
    """深冻结：dict → MappingProxyType，list → tuple（不可变快照用）。"""
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value: Any) -> Any:
    """深解冻：MappingProxyType → dict，tuple → list（用于再序列化）。"""
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return value


def canonical_digest(raw: Mapping[str, Any]) -> str:
    """内容摘要（SHA256 前 16 位），与文件排版无关，便于跨模块关联。

    接受不可变视图（`MappingProxyType`）与普通 dict alike —— 先解冻再摘要。
    """
    payload = json.dumps(_thaw(raw), sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _walk_unknown(node: Any, schema: Any, path: Tuple[str, ...],
                  out: List[str]) -> None:
    """递归收集未知键路径（顶层 + 二级及更深节点）。"""
    if schema is None or not isinstance(node, Mapping):
        return
    for key in node:
        child = None
        matched = False
        if key in schema:
            child = schema[key]
            matched = True
        elif "*" in schema:
            child = schema["*"]
            matched = True
        if not matched:
            out.append(".".join(path + (str(key),)))
            continue
        _walk_unknown(node[key], child, path + (str(key),), out)


def collect_unknown_fields(raw: Mapping[str, Any]) -> List[str]:
    """未知字段路径列表（点分、已排序）。未知字段**永不丢弃**，只报告。"""
    out: List[str] = []
    if not isinstance(raw, Mapping):
        return out
    _walk_unknown(raw, _KNOWN_SCHEMA, (), out)
    return sorted(out)


# --------------------------------------------------------------------- 快照

@dataclass(frozen=True)
class ConfigSnapshot:
    """不可变配置快照（§14「原子切换不可变配置快照」的载体）。

    - `raw` 是深冻结的只读映射（`types.MappingProxyType` + tuple 化 list）；
    - `digest` 是内容 SHA256 前 16 位，与文件排版无关，用于日志关联；
    - `unknown_fields` 是未知键路径（保留而不丢弃）；
    - `warnings` / `errors` 是本次校验的结论（成功快照的 errors 恒为空）。
    """

    schema_version: int
    raw: Mapping[str, Any]
    source_path: str
    loaded_at: float
    digest: str
    unknown_fields: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    errors: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        """解冻成普通 dict（可再序列化）。"""
        return _thaw(self.raw)

    def get(self, path: str, default: Any = None) -> Any:
        """按点分路径取值，如 ``snapshot.get("proxy.auto_compact.trigger_ratio")``。"""
        node: Any = self.raw
        for part in str(path).split("."):
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return node

    def __hash__(self) -> int:      # noqa: D105 — raw 不可哈希，故自定义
        return hash((self.schema_version, self.source_path, self.digest))


# --------------------------------------------------------------------- 校验

def validate_config(raw: dict) -> Tuple[List[str], List[str]]:
    """校验配置，返回 `(errors, warnings)`。

    确定性、只读：**不修改 `raw`**。规则见模块 docstring 与规范 §14：

    - `schema_version` 缺失 → warning（V1 兼容读）；存在且 > `SCHEMA_VERSION` → error；
      存在且 < `SCHEMA_VERSION` → warning（建议迁移）。
    - `proxy.listen_host` ∈ {0.0.0.0, ::} → warning（对外暴露），**不改写**。
    - `proxy.auto_compact.trigger_ratio` 越界（<0.1 或 >0.99）→ error。
    - 缺 `models.default` → error；`models.<key>.ctx_size` 非正整数 → error。
    - 未知键（顶层与二级及更深）→ 记入 `unknown_fields` 并 warning，**绝不丢弃**。
    """
    errors: List[str] = []
    warnings: List[str] = []

    if not isinstance(raw, Mapping):
        errors.append("配置根不是 JSON 对象（实际 %s）" % type(raw).__name__)
        return errors, warnings

    # ---- schema_version
    if "schema_version" not in raw:
        warnings.append("缺少 schema_version（按 V1 配置兼容读取，建议执行 migrate_v1_config）")
    else:
        version = raw["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int):
            errors.append("schema_version 必须是整数（实际 %r）" % (version,))
        elif version > SCHEMA_VERSION:
            errors.append("schema_version=%d 高于当前支持的 %d（未来版本不得静默采用）"
                          % (version, SCHEMA_VERSION))
        elif version < SCHEMA_VERSION:
            warnings.append("schema_version=%d 低于当前版本 %d（建议执行 migrate_v1_config）"
                            % (version, SCHEMA_VERSION))

    # ---- models
    models = raw.get("models")
    if not isinstance(models, Mapping):
        errors.append("缺少 models 节点或 models 不是对象")
    else:
        default_key = models.get("default")
        if not default_key or not isinstance(default_key, str):
            errors.append("models.default 缺失或不是字符串（没有默认模型）")
        elif default_key not in models:
            errors.append("models.default=%s 指向的模型键不存在" % default_key)
        for key, entry in models.items():
            if key == "default":
                continue
            if not isinstance(entry, Mapping):
                errors.append("models.%s 不是对象" % key)
                continue
            if "ctx_size" not in entry:
                warnings.append("models.%s 缺少 ctx_size" % key)
                continue
            ctx = entry["ctx_size"]
            if isinstance(ctx, bool) or not isinstance(ctx, int) or ctx <= 0:
                errors.append("models.%s.ctx_size 必须是正整数（实际 %r）" % (key, ctx))

    # ---- proxy
    proxy = raw.get("proxy")
    if proxy is None:
        warnings.append("缺少 proxy 节点")
    elif not isinstance(proxy, Mapping):
        errors.append("proxy 不是对象")
    else:
        host = proxy.get("listen_host")
        if isinstance(host, str) and host.strip() in _PUBLIC_LISTEN_HOSTS:
            # 只警告：§14 不得静默改变网络暴露面，改写必须由人显式决定。
            warnings.append("proxy.listen_host=%s 对外暴露（不自动改写，请显式确认）" % host.strip())
        auto_compact = proxy.get("auto_compact")
        if auto_compact is None:
            warnings.append("缺少 proxy.auto_compact")
        elif not isinstance(auto_compact, Mapping):
            errors.append("proxy.auto_compact 不是对象")
        else:
            if "trigger_ratio" not in auto_compact:
                warnings.append("proxy.auto_compact.trigger_ratio 未配置（策略默认 0.9）")
            else:
                ratio = auto_compact["trigger_ratio"]
                try:
                    value = float(ratio)
                except (TypeError, ValueError):
                    errors.append("proxy.auto_compact.trigger_ratio 不是数字（实际 %r）" % (ratio,))
                else:
                    if value < 0.1 or value > 0.99:
                        errors.append("proxy.auto_compact.trigger_ratio=%r 越界（允许范围 0.1~0.99）"
                                      % (ratio,))

    # ---- 未知字段（保留 + 报告）
    for path in collect_unknown_fields(raw):
        warnings.append("未知配置字段（已保留）：%s" % path)

    return errors, warnings


# --------------------------------------------------------------------- 读

def load_config(path: str) -> ConfigSnapshot:
    """读取配置 → 校验 → 产出不可变快照。

    - 文件不可读 / 非 UTF-8 / JSON 解析失败 / 校验有 error → 抛 `ConfigError`，
      **不返回任何兜底默认值**（损坏配置不得静默采用）。
    - 校验通过 → 返回 `ConfigSnapshot`（含 warnings 与 unknown_fields）。
    """
    target = os.fspath(path)
    try:
        with open(target, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise ConfigError("配置文件不可读：%s（%s）" % (target, exc), [str(exc)]) from exc

    try:
        text = data.decode("utf-8-sig")          # 容忍 BOM
    except UnicodeDecodeError as exc:
        raise ConfigError("配置文件不是 UTF-8 编码：%s（%s）" % (target, exc),
                          ["not_utf8: %s" % exc]) from exc

    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigError("配置 JSON 解析失败：%s（%s）；不采用任何默认值" % (target, exc),
                          ["json_decode: %s" % exc]) from exc

    if not isinstance(raw, dict):
        raise ConfigError("配置根不是 JSON 对象：%s" % target,
                          ["root_not_object: %s" % type(raw).__name__])

    errors, warnings = validate_config(raw)
    if errors:
        raise ConfigError("配置校验未通过：%s（%d 项错误）" % (target, len(errors)), errors)

    version = raw.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool):
        version = 1                              # 无 schema_version ⇒ 按 V1 对待

    return ConfigSnapshot(
        schema_version=int(version),
        raw=_freeze(raw),
        source_path=os.path.abspath(target),
        loaded_at=time.time(),
        digest=canonical_digest(raw),
        unknown_fields=tuple(collect_unknown_fields(raw)),
        warnings=tuple(warnings),
        errors=(),
    )


# --------------------------------------------------------------------- 迁移

def _get_path(node: Mapping[str, Any], path: Sequence[str]) -> Tuple[bool, Any]:
    """按路径取值，返回 (是否存在, 值)。"""
    cursor: Any = node
    for part in path:
        if not isinstance(cursor, Mapping) or part not in cursor:
            return False, None
        cursor = cursor[part]
    return True, cursor


def migrate_v1_config(raw: dict) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """把 V1 配置升级到 V2 形状。

    口径：**只增不改名不删** —— 补 `schema_version` 与 V2 新键的默认值，
    既有值一律原样保留，**全部未知字段保留**，入参 `raw` 不被就地修改（深拷贝后再改）。

    返回 `(新配置 dict, 变更说明列表, 未知字段路径列表)`。
    """
    if not isinstance(raw, Mapping):
        raise ConfigError("配置根不是 JSON 对象（实际 %s）" % type(raw).__name__)

    migrated: Dict[str, Any] = copy.deepcopy(_thaw(dict(raw)))
    changes: List[str] = []

    for path, default in _V2_ADDITIONS:
        found, _value = _get_path(migrated, path)
        if found:
            continue                               # 已存在 → 不改（只增不改）
        parent_path = path[:-1]
        if parent_path:
            parent_found, parent = _get_path(migrated, parent_path)
            if not parent_found or not isinstance(parent, dict):
                changes.append("未补 %s（父节点缺失）" % ".".join(path))
                continue
        else:
            parent = migrated
        parent[path[-1]] = copy.deepcopy(default)
        changes.append("补 %s：%r" % (".".join(path), default))

    return migrated, changes, collect_unknown_fields(migrated)


# --------------------------------------------------------------------- 写

def save_config_atomic_report(path: str, config: dict, *, fsync: bool = True,
                              validate: bool = True) -> Dict[str, Any]:
    """原子写入配置，返回完整报告（含降级信息）。

    临时文件 → fsync → `os.replace` 原子切换 → 尽力 fsync 父目录。
    Windows 上父目录 fsync 会失败（PermissionError），**捕获并忽略**，
    但降级事实会写进返回报告（`dir_fsync_ok=False`）与日志。
    """
    if not isinstance(config, Mapping):
        raise ConfigError("配置根不是 JSON 对象（实际 %s）" % type(config).__name__)

    warnings: List[str] = []
    if validate:
        errors, warn_list = validate_config(_thaw(dict(config)))
        warnings.extend(warn_list)
        if errors:
            raise ConfigError("拒绝写入非法配置：%s（%d 项错误）" % (path, len(errors)), errors)

    payload = (json.dumps(_thaw(dict(config)), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    target = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)

    fd, tmp = tempfile.mkstemp(prefix=".tmp-config-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        # 原子切换：共享原语吸收 Windows 的独占冲突（PermissionError /
        # WinError 5）—— 目标文件正被另一个 replace 独占时做有限次退避重试，
        # 重试耗尽仍原样抛出（不吞错）。父目录 fsync 的降级语义在下面保持不变。
        replace_with_retry(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    dir_fsync_ok = True
    dir_fsync_reason = ""
    if fsync:
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, AttributeError) as exc:
            dir_fsync_ok = False
            dir_fsync_reason = "%s: %s" % (type(exc).__name__, exc)
            message = "父目录 fsync 不可用，已降级为文件级 fsync：%s（%s）" % (directory, exc)
            warnings.append(message)
            _LOG.warning(message)

    return {
        "path": target,
        "digest": canonical_digest(config),
        "bytes": len(payload),
        "fsync": bool(fsync),
        "dir_fsync_ok": dir_fsync_ok,
        "dir_fsync_reason": dir_fsync_reason,
        "warnings": warnings,
    }


def save_config_atomic(path: str, config: dict, *, fsync: bool = True,
                       validate: bool = True) -> str:
    """原子写入配置，返回最终 digest（内容 SHA256 前 16 位）。

    默认先校验再落盘（`validate=True`）：校验不通过抛 `ConfigError`，
    **不会把损坏配置写进磁盘**。降级细节见 `save_config_atomic_report()`。
    """
    return save_config_atomic_report(path, config, fsync=fsync,
                                     validate=validate)["digest"]
