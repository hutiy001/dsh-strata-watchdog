# -*- coding: utf-8 -*-
"""watchdog.adapters.strata.status — STRATA 模型表 / 驻留探针 / 目录合成。

规范依据
--------

* §7.2、§16 G7：模型驻留的核心判据是 STRATA 的 ``status.resident``；
  **字段缺失或模型身份不匹配时必须报 UNKNOWN/DEGRADED，不得猜 READY**。
* §15：平台差异只允许出现在 ``adapters/strata/`` 一层。
* ADR-011 与 ``docs/audit/A3-migration-map.md``：
  ``watchdog/scripts/watchdog_service.py:429-599``（``model_table`` /
  ``model_names`` / ``pick_model`` / ``active_key`` / ``effective_server`` /
  ``merged_models`` / ``codex_models_catalog``）迁移到本模块，
  **行为逐字保留**（插件 ``probeReady`` 与 llama 侧依赖 ``merged_models``
  合成出来的 ``value`` / ``resident`` 口径）。

为什么要在这一层「自己合成 resident」
------------------------------------

上游 STRATA 引擎（``serve/server.py``）：

* ``GET /v1/status``（``Service.v1_status()``）只给 ``loaded``（= 引擎进程活着）
  与 ``model``（**上游 model_name**），**没有** ``resident`` 字段；
* ``GET /v1/models`` 的条目只有 ``status.value``（``loaded`` / ``unloaded``），
  引擎没起来时 ``data`` 直接是空列表。

而 V2 的生命周期状态机（``watchdog.lifecycle.fsm.evaluate_resident_evidence``）
要求探针交出 ``{"resident": <bool>, "model_id" / "model_key": <身份>}``，
否则判 ``resident_field_missing`` → UNKNOWN/DEGRADED。

于是本模块干两件事：

1. **身份反查**：上游报的是引擎配置里的 ``model_name``（例如
   ``qwen4-gsq-rco-iq3xs-cvec``），状态机要的是**部署配置**里的模型 key
   （例如 ``qwen4-gsq-rco-uncensored-iq3xs``）——两者不是同一层命名，
   桥接靠部署配置 ``models[key].config`` 指向的那份引擎 JSON 里的 ``model_name``。
2. **合成 resident**：用「引擎自报的 ``loaded``」+「``/v1/models`` 里目标条目的
   ``status.value``」+「模型身份匹配」三份证据合成，
   **不是**「端口在听 / HTTP 200 / 模型列表非空」（规范 §7.2 明令禁止）。
   任何一环缺证据 → ``resident`` 不给布尔值 → 状态机判
   ``resident_field_missing`` → UNKNOWN/DEGRADED。

探针只打**引擎内部端口**（默认 11501），不是代理端口：
代理口 11500 的 ``status`` 是本模块自己合成的，拿它当证据就是自证。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "DEFAULT_INTERNAL_PORT",
    "DEFAULT_PROXY_PORT",
    "StatusService",
    "codex_models_catalog",
    "effective_server",
    "engine_model_identity",
    "merged_models",
    "model_names",
    "model_table",
    "pick_model",
    "resolve_model_identity",
]

#: STRATA 引擎内部端口（V1 `internal_port()` 默认值）。
DEFAULT_INTERNAL_PORT = 11501
#: 本机 OpenAI 兼容代理端口（V1 `proxy_port` 默认值）。
DEFAULT_PROXY_PORT = 11500

#: 回环请求不走系统代理（V1 `_NO_PROXY = build_opener(ProxyHandler({}))`）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: V1 的 ``_FALLBACK_SEEN``：同一个 model 名只提示一次，免刷屏。
_FALLBACK_SEEN: set = set()

#: 引擎 JSON 的 (路径, mtime_ns, size) → 解析结果缓存。
_ENGINE_JSON_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
_ENGINE_JSON_LOCK = threading.Lock()


# --------------------------------------------------------------------- 配置表

def model_table(config: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """配置 ``models`` 段里登记过的模型：key → 模型项。跳过说明性键。

    与 V1 ``watchdog_service.py:429`` **逐字一致**：跳过 ``default`` /
    ``default_note``、跳过非 dict 项、跳过没有 ``model_id`` 的项。
    """
    table: Dict[str, Dict[str, Any]] = {}
    models = (config or {}).get("models") if isinstance(config, Mapping) else None
    if not isinstance(models, Mapping):
        return table
    for key, item in models.items():
        if key in ("default", "default_note") or not isinstance(item, dict):
            continue
        if not item.get("model_id"):
            continue
        table[str(key)] = item
    return table


def model_names(key: str, item: Mapping[str, Any]) -> List[str]:
    """一个模型对外可被认出的所有名字：key / model_id / alias。

    与 V1 ``watchdog_service.py:441`` **逐字一致**（去重、去空、alias 逗号分隔）。
    """
    names = [key, str(item.get("model_id") or "")]
    names += [a.strip() for a in str(item.get("alias", "")).split(",") if a.strip()]
    return [n for n in dict.fromkeys(names) if n]


def pick_model(config: Optional[Mapping[str, Any]],
               body: bytes,
               *,
               note: Optional[Callable[[str], None]] = None,
               fallback_seen: Optional[set] = None) -> Optional[str]:
    """按请求体里的 ``model`` 字段挑该加载哪个模型；对不上就用 default。

    与 V1 ``watchdog_service.py:448`` **逐字一致**：

    * 候选 = 请求里的原名；原名以 ``strata-`` 开头时再补一个剥前缀的候选；
    * 候选按顺序 × 模型表顺序匹配 ``model_names``；
    * 都不中 → 回落 ``models.default``（不在表里则取第一个）；
    * 回退**不静默**：同一个名字只提示一次。
    """
    name = None
    try:
        if body:
            name = json.loads(body.decode("utf-8")).get("model")
    except Exception:  # noqa: BLE001 —— 请求体不是 JSON 就当没给模型名
        name = None
    models = (config or {}).get("models", {}) if isinstance(config, Mapping) else {}
    table = model_table(config)
    raw = str(name or "")
    # 客户端习惯给本地模型加 `strata-` 前缀当显示名，这个前缀不是模型名的一部分，
    # 剥掉再做一轮匹配更稳（alias 里也列了带前缀的写法）。
    cands = [raw]
    if raw.lower().startswith("strata-"):
        cands.append(raw[len("strata-"):])
    for cand in cands:
        if not cand:
            continue
        for key, item in table.items():
            if cand in model_names(key, item):
                return key
    fallback = models.get("default") if isinstance(models, Mapping) else None
    if fallback not in table:
        fallback = next(iter(table), None)
    # 回退合法但不静默：同一个名字只记一次，免刷屏。
    seen = fallback_seen if fallback_seen is not None else _FALLBACK_SEEN
    if raw not in seen:
        seen.add(raw)
        message = ("请求里的 model=%r 不匹配任何模型 key/model_id/alias，回退 default=%s；"
                   "若这不是你想要的模型，把配置里的 id 改成精确 key" % (raw, fallback))
        if note is not None:
            try:
                note(message)
            except Exception:  # noqa: BLE001
                pass
    return fallback


def effective_server(config: Optional[Mapping[str, Any]],
                     key: Optional[str] = None,
                     *,
                     active_key: Optional[str] = None) -> Dict[str, Any]:
    """按目标模型用 ``models[key]`` 覆盖 ``server`` 段，返回合并后的副本。

    与 V1 ``watchdog_service.py:486`` **逐字一致**：
    ``server`` 段保留单模型时代的完整字段作基线，``models[key]`` 里出现的字段逐项覆盖。
    """
    srv = dict((config or {}).get("server") or {}) if isinstance(config, Mapping) else {}
    if key is None:
        key = active_key
    table = model_table(config)
    if key and key in table:
        item = table[key]
        for field in ("entry", "cwd", "config", "model_id", "env", "ctx_size",
                      "tokenizer_dir", "prompt_overhead_tokens", "vision_max_tokens",
                      "extra_args", "engine_image"):
            if field in item and item[field] is not None:
                srv[field] = item[field]
    return srv


# --------------------------------------------------------------------- 身份反查

def engine_model_identity(config: Optional[Mapping[str, Any]],
                          key: Optional[str]) -> Dict[str, Any]:
    """读「部署配置 → 引擎 JSON」这一跳，取出引擎自己的 ``model_name`` 与别名。

    部署配置里 ``models[key].config`` 指向 STRATA 引擎的 JSON；那份 JSON 的
    ``model_name`` 才是引擎 ``/v1/models`` 与 ``/v1/status`` 里报出来的那个名字。
    本机实例：部署 key ``qwen4-gsq-rco-uncensored-iq3xs``
    ↔ 引擎 ``model_name`` ``qwen4-gsq-rco-iq3xs-cvec``（名字层不同，必须反查）。

    返回 ``{"model_name": str, "aliases": [str], "config_path": str, "error": str|None}``。
    读不到就返回空串 + error，**不抛异常**。
    """
    empty = {"model_name": "", "aliases": [], "config_path": "", "error": None}
    if not key:
        return dict(empty)
    srv = effective_server(config, key)
    path = str(srv.get("config") or "")
    if not path:
        return dict(empty, error="模型 %s 没有配置引擎 JSON（models.%s.config 缺失）" % (key, key))
    try:
        stat = os.stat(path)
    except OSError as exc:
        return dict(empty, config_path=path, error="读引擎配置失败：%s" % exc)
    cache_key = (os.path.abspath(path), int(getattr(stat, "st_mtime_ns", 0)), int(stat.st_size))
    with _ENGINE_JSON_LOCK:
        cached = _ENGINE_JSON_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached, config_path=path)
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        payload = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return dict(empty, config_path=path, error="解析引擎配置失败：%s" % exc)
    if not isinstance(payload, Mapping):
        return dict(empty, config_path=path, error="引擎配置不是 JSON 对象")
    aliases = payload.get("aliases")
    if isinstance(aliases, str):
        alias_list = [a.strip() for a in aliases.split(",") if a.strip()]
    elif isinstance(aliases, list):
        alias_list = [str(a).strip() for a in aliases if str(a).strip()]
    else:
        alias_list = []
    result = {
        "model_name": str(payload.get("model_name") or ""),
        "aliases": alias_list,
        "config_path": path,
        "error": None,
    }
    with _ENGINE_JSON_LOCK:
        _ENGINE_JSON_CACHE[cache_key] = dict(result)
    return result


def resolve_model_identity(config: Optional[Mapping[str, Any]],
                           upstream_name: str,
                           *,
                           table: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Optional[str]:
    """把上游报来的模型名反查成**部署配置里的模型 key**。

    命中口径（任一即可）：

    * 部署侧的 key / ``model_id`` / ``alias``（V1 对外名字）；
    * 引擎 JSON 的 ``model_name`` / 引擎别名（上游 ``/v1/models`` 报的名字）。

    先精确匹配，再大小写不敏感匹配。查不到返回 ``None``（= 身份不明，
    调用方必须报 UNKNOWN/DEGRADED，不许猜）。
    """
    wanted = str(upstream_name or "").strip()
    if not wanted:
        return None
    models = table if table is not None else model_table(config)
    lowered = wanted.lower()
    for key, item in models.items():
        names = model_names(key, item)
        identity = engine_model_identity(config, key)
        names.append(identity.get("model_name") or "")
        names.extend(identity.get("aliases") or [])
        if wanted in names:
            return key
    for key, item in models.items():
        names = model_names(key, item)
        identity = engine_model_identity(config, key)
        names.append(identity.get("model_name") or "")
        names.extend(identity.get("aliases") or [])
        if any(str(n).lower() == lowered for n in names):
            return key
    return None


# --------------------------------------------------------------------- 目录合成

def merged_models(config: Optional[Mapping[str, Any]],
                  upstream: Optional[Mapping[str, Any]],
                  *,
                  active_key: Optional[str] = None) -> Dict[str, Any]:
    """把 ``models`` 段登记过的所有 id 都列进 ``/v1/models``，一律报 loaded。

    与 V1 ``watchdog_service.py:507`` **逐字一致**：

    * 上游条目缺 ``status`` 时补 ``{"value": "loaded", "resident": 是否当前驻留}``；
    * 配置里登记的名字若上游没报，补一条 ``{"id": name, "object": "model",
      "status": {"value": "loaded", "resident": key == active}}``；
    * 有 ``ctx_size`` 的补 ``meta.n_ctx``；``name != key`` 的补 ``alias_of``。

    **硬约束**：这里合成出来的 ``value`` / ``resident`` 口径不许改——
    插件 ``probeReady`` 与 llama 侧都依赖它（``index.js:208-221``）。
    """
    upstream = upstream if isinstance(upstream, Mapping) else {}
    data = [it for it in (upstream.get("data") or []) if isinstance(it, dict)]
    have = {str(it.get("id")) for it in data}
    table = model_table(config)
    active = active_key
    active_names = set(model_names(active, table[active])) if active and active in table else set()
    for it in data:
        if it.get("status"):
            continue
        names = {str(it.get("id"))} | {str(a) for a in (it.get("aliases") or [])}
        it["status"] = {"value": "loaded", "resident": bool(names & active_names)}
    for key, item in table.items():
        for name in model_names(key, item):
            if name in have:
                continue
            entry = {
                "id": name,
                "object": "model",
                "status": {"value": "loaded", "resident": key == active},
            }
            ctx = int(item.get("ctx_size") or 0)
            if ctx:
                entry["meta"] = {"n_ctx": ctx}
            if name != key:
                entry["alias_of"] = key
            data.append(entry)
    out = dict(upstream)
    out["object"] = "list"
    out["data"] = data
    return out


def codex_models_catalog(config: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """给 Codex（桌面端 / CLI）的模型目录，Codex 原生 ``ModelInfo`` 结构。

    与 V1 ``watchdog_service.py:544`` **逐字一致**：

    * 必须返回 ``{"models": [ModelInfo...]}``；
      OpenAI 风格的 ``{"object": "list", "data": [...]}`` 会让 Codex 报
      ``failed to decode models response``；
    * 只列每个模型的主 id（不列别名，避免选择器里一堆重复项）；
    * 默认模型排最前。
    """
    table = model_table(config)
    models = (config or {}).get("models") or {} if isinstance(config, Mapping) else {}
    default_key = str((models or {}).get("default") or "")
    ordered = sorted(table.items(), key=lambda kv: (kv[0] != default_key,))
    out = []
    for idx, (key, item) in enumerate(ordered, start=1):
        ctx = int(item.get("ctx_size") or 131072)
        names = model_names(key, item)
        pretty = next((str(n) for n in names
                       if str(n) != key and any(ch.isalpha() for ch in str(n))), key)
        out.append({
            "slug": key,
            "display_name": "%s (STRATA)" % pretty,
            "description": "STRATA 本地模型（Qwen4，通过本机 OpenAI Responses 兼容代理）",
            "default_reasoning_level": "low",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "快速响应"},
                {"effort": "medium", "description": "平衡速度与深度"},
                {"effort": "high", "description": "更深入的推理"},
            ],
            "shell_type": "unified_exec",
            "visibility": "list",
            "supported_in_api": True,
            "priority": idx,
            "support_verbosity": False,
            "default_verbosity": None,
            "availability_nux": None,
            "upgrade": None,
            "apply_patch_tool_type": None,
            "default_reasoning_summary": "none",
            "web_search_tool_type": "text",
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "supports_image_detail_original": False,
            "context_window": ctx,
            "max_context_window": ctx,
            "experimental_supported_tools": [],
            "input_modalities": ["text"],
            "supports_search_tool": False,
            "use_responses_lite": False,
            # Codex 要求每个目录项带基础系统提示（新字段 model_messages.instructions_template
            # 或旧字段 base_instructions 二选一；只给旧字段也会被它提升到新字段）。
            "base_instructions": (
                "You are Codex, a coding agent running locally on the user's machine. "
                "Work with the user in their workspace. Use the tools provided to inspect "
                "files, edit files, and run commands when needed. Answer in the user's "
                "language. Be concise and accurate; never claim an action you did not perform."
            ),
        })
    return {"models": out}


# --------------------------------------------------------------------- HTTP 取证

def _default_fetcher(host: str, port: int, path: str, timeout: float,
                     api_key: str = "") -> Tuple[Any, Optional[str]]:
    """打一次内部口 GET，返回 ``(payload, error_kind)``。

    ``error_kind`` 取值：

    * ``None``        —— 成功；
    * ``"unreachable"`` —— 连不上（引擎没起）；
    * ``"http_<code>"``  —— 引擎在，但回了非 2xx（401 = 要鉴权 ⇒ 证据缺失）；
    * ``"bad_json"``    —— 回的不是 JSON。
    """
    url = "http://%s:%d%s" % (host, int(port), path)
    request = urllib.request.Request(url)
    if api_key:
        request.add_header("Authorization", "Bearer %s" % api_key)
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        return None, "http_%d" % int(exc.code)
    except (urllib.error.URLError, OSError):
        return None, "unreachable"
    try:
        return json.loads(raw.decode("utf-8")), None
    except (ValueError, UnicodeDecodeError):
        return None, "bad_json"


# --------------------------------------------------------------------- 探针服务

class StatusService:
    """STRATA 状态适配：驻留探针 + 模型目录合成。

    用法（``app/bootstrap.py`` 装配）::

        status = StatusService(config_provider=lambda: snapshot.raw)
        probe = status.probe()                 # → 喂给 LifecycleService 的 model_status_probe
        payload = status.proxy_models_payload() # → 代理口 /v1/models 的合成目录
        catalog = status.codex_catalog()       # → Codex 原生目录

    探针**永不抛异常**：任何失败都折成 ``resident`` 缺失 / ``False``，
    让状态机判 UNKNOWN 或 UNLOADED，而不是把推理搞挂。
    """

    def __init__(self,
                 config_provider: Optional[Callable[[], Mapping[str, Any]]] = None,
                 *,
                 config: Optional[Mapping[str, Any]] = None,
                 host: str = "127.0.0.1",
                 internal_port: int = DEFAULT_INTERNAL_PORT,
                 proxy_port: int = DEFAULT_PROXY_PORT,
                 timeout_sec: float = 2.0,
                 api_key: str = "",
                 active_key_provider: Optional[Callable[[], Optional[str]]] = None,
                 runtime_request_path: str = "",
                 fetcher: Optional[Callable[[str, int, str, float, str],
                                            Tuple[Any, Optional[str]]]] = None,
                 note: Optional[Callable[[str], None]] = None) -> None:
        self._config_provider = config_provider
        self._static_config = config
        self.host = str(host)
        self.internal_port = int(internal_port)
        self.proxy_port = int(proxy_port)
        self.timeout_sec = float(timeout_sec)
        self.api_key = str(api_key or "")
        self._active_key_provider = active_key_provider
        self._runtime_request_path = str(runtime_request_path or "")
        self._fetcher = fetcher or _default_fetcher
        self._note = note
        self.stats = {"probes": 0, "failures": 0}

    # ------------------------------------------------------------ 配置

    def config(self) -> Dict[str, Any]:
        """当前配置（优先 provider，其次静态 config）。"""
        if self._config_provider is not None:
            try:
                raw = self._config_provider()
            except Exception:  # noqa: BLE001
                raw = None
            if isinstance(raw, Mapping):
                return dict(raw)
        if isinstance(self._static_config, Mapping):
            return dict(self._static_config)
        return {}

    def default_model_key(self) -> Optional[str]:
        """配置里的默认模型 key。"""
        models = self.config().get("models")
        if not isinstance(models, Mapping):
            return None
        default = models.get("default")
        return str(default) if default else None

    def active_key(self) -> Optional[str]:
        """当前**真正驻留**的模型 key（合成 ``resident`` 口径要用）。

        优先取注入的 provider（生命周期状态机持有），否则读 V1 的
        ``runtime/request.json``（V1 的 ``SRV["model_key"]`` 同源）。
        """
        if self._active_key_provider is not None:
            try:
                key = self._active_key_provider()
            except Exception:  # noqa: BLE001
                key = None
            if key:
                return str(key)
        if self._runtime_request_path:
            try:
                with open(self._runtime_request_path, "rb") as handle:
                    payload = json.loads(handle.read().decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeDecodeError):
                payload = None
            if isinstance(payload, Mapping):
                key = payload.get("model_key")
                if key:
                    return str(key)
        return None

    # ------------------------------------------------------------ 取证

    def _log(self, message: str) -> None:
        """诊断日志（不含用户正文 / 令牌）。"""
        if self._note is None:
            return
        try:
            self._note(message)
        except Exception:  # noqa: BLE001
            pass

    def _fetch(self, path: str) -> Tuple[Any, Optional[str]]:
        try:
            return self._fetcher(self.host, self.internal_port, path,
                                 self.timeout_sec, self.api_key)
        except Exception:  # noqa: BLE001 —— 探针不许把调用方搞挂
            # 取证器本身炸了 ≠ 引擎不可达：这是「证据缺失」，不能当成
            # 「模型确定不在」去断言 resident=False（那会让状态机误判 UNLOADED）。
            return None, "probe_error"

    def _target_state(self, models_payload: Any, upstream_model: str) -> Optional[str]:
        """从 ``/v1/models`` 里读目标条目的 ``status.value``。

        返回 ``"loaded"`` / ``"unloaded"`` / ``None``（证据不足）。
        """
        if not isinstance(models_payload, Mapping):
            return None
        data = models_payload.get("data")
        if not isinstance(data, list) or not data:
            return None                      # 空列表 = 引擎没装载（但状态口可能说 loaded），判不了
        target = ""
        for item in data:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get("id") or "")
            aliases = {str(a) for a in (item.get("aliases") or [])}
            if upstream_model and (item_id == upstream_model or upstream_model in aliases):
                target = item_id
                break
        if not target:
            target = str((data[0] or {}).get("id") or "") if isinstance(data[0], Mapping) else ""
        for item in data:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("id") or "") != target:
                continue
            status = item.get("status")
            if isinstance(status, Mapping):
                value = str(status.get("value") or "")
                if value == "loaded":
                    return "loaded"
                if value == "unloaded":
                    return "unloaded"
            return None
        return None

    # ------------------------------------------------------------ 探针

    def probe(self, expected_model: Optional[str] = None) -> Dict[str, Any]:
        """取一份驻留证据（喂给 ``LifecycleService`` 的 ``model_status_probe``）。

        返回键固定含 ``resident``（bool 或 ``None``）、``model_id`` / ``model_key``、
        ``upstream_model``、``engine_loaded``、``reason``、``checked_at``。

        ``resident`` 取值口径：

        ==========================  ==============================================
        ``resident``                含义
        ==========================  ==============================================
        ``True``                    引擎自报 loaded + 目标条目 ``loaded`` + 身份匹配
        ``False``                   引擎连不上 / 引擎在但没装载 / 目标条目 unloaded
        ``None``                    证据缺失（HTTP 非 2xx、字段缺失、身份不匹配）
        ==========================  ==============================================

        ``None`` 会让状态机判 ``resident_field_missing`` → UNKNOWN/DEGRADED，
        这是规范要求的「不许猜 READY」。
        """
        self.stats["probes"] += 1
        config = self.config()
        expected = str(expected_model or "") or self.default_model_key() or ""
        result: Dict[str, Any] = {
            "resident": None,
            "model_id": None,
            "model_key": None,
            "upstream_model": None,
            "engine_loaded": None,
            "reason": "",
            "source": "strata:%s:%d" % (self.host, self.internal_port),
            "checked_at": time.time(),
        }

        status_payload, status_error = self._fetch("/v1/status")
        models_payload, models_error = self._fetch("/v1/models")
        if models_error:
            self.stats["failures"] += 1

        # 引擎连不上：模型确定不在（引擎进程都没了）→ resident=False。
        if status_error == "unreachable":
            result["resident"] = False
            result["reason"] = "engine_unreachable"
            if expected:
                result["model_id"] = expected
                result["model_key"] = expected
            return result
        if status_error:
            # 引擎在，但状态口不可读（401 要鉴权 / 404 老版本 / 坏 JSON / 取证器炸了）
            # → 证据缺失 ⇒ resident 不给布尔值 ⇒ 状态机判 UNKNOWN/DEGRADED。
            result["reason"] = "status_%s" % status_error
            return result
        if not isinstance(status_payload, Mapping):
            result["reason"] = "status_not_object"
            return result

        upstream_model = str(status_payload.get("model") or "")
        result["upstream_model"] = upstream_model or None
        if "loaded" not in status_payload:
            result["reason"] = "status_field_missing"
            return result
        engine_loaded = bool(status_payload.get("loaded"))
        result["engine_loaded"] = engine_loaded

        if not engine_loaded:
            # 引擎活着但模型没装载（idle 卸载 / 未拉起）→ 确定不在。
            result["resident"] = False
            result["reason"] = "engine_not_loaded"
            if expected:
                result["model_id"] = expected
                result["model_key"] = expected
            return result

        # 身份反查：上游 model_name ↔ 部署配置 key。
        identity = resolve_model_identity(config, upstream_model)
        if identity is None:
            result["reason"] = "model_identity_missing"
            return result
        result["model_id"] = identity
        result["model_key"] = identity
        if expected and identity != expected:
            # 驻留的是别的模型：身份不匹配 ⇒ UNKNOWN/DEGRADED（不许报 READY）。
            result["reason"] = "model_identity_mismatch"
            result["expected"] = expected
            return result

        target_state = self._target_state(models_payload, upstream_model)
        if target_state == "unloaded":
            result["resident"] = False
            result["reason"] = "model_unloaded"
            return result
        if target_state == "loaded":
            result["resident"] = True
            result["reason"] = "resident"
            return result
        # 模型目录没给出可判的 loaded/unloaded：仍以引擎自报的 loaded + 身份匹配为准，
        # 但把证据等级记下来，诊断里能看出是「目录不可读」。
        result["resident"] = True
        result["reason"] = "resident_status_only" if models_error else "resident"
        return result

    # ------------------------------------------------------------ 目录

    def proxy_models_payload(self, upstream: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """代理口 ``/v1/models`` 的合成目录（口径见 :func:`merged_models`）。"""
        active = self.active_key()
        if upstream is None:
            upstream, _error = self._fetch("/v1/models")
        return merged_models(self.config(), upstream, active_key=active)

    def codex_catalog(self) -> Dict[str, Any]:
        """Codex 原生模型目录（口径见 :func:`codex_models_catalog`）。"""
        return codex_models_catalog(self.config())

    def ready_ok(self) -> bool:
        """引擎内部口是否已就绪（V1 ``ready_ok`` 口径：``/v1/models`` 里有 ``loaded``）。

        **不用** ``/health``：引擎没起来时 ``/health`` 也会回 200。
        """
        payload, error = self._fetch("/v1/models")
        if error or not isinstance(payload, Mapping):
            return False
        for item in (payload.get("data") or []):
            if not isinstance(item, Mapping):
                continue
            status = item.get("status")
            if isinstance(status, Mapping) and str(status.get("value") or "") == "loaded":
                return True
        return False

    # ------------------------------------------------------------ 诊断

    def snapshot(self) -> Dict[str, Any]:
        """诊断快照（不含用户正文 / 令牌）。"""
        return {
            "host": self.host,
            "internal_port": self.internal_port,
            "proxy_port": self.proxy_port,
            "default_model_key": self.default_model_key(),
            "active_key": self.active_key(),
            "stats": dict(self.stats),
        }
