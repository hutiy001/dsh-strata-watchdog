"""watchdog.lifecycle.runner — 引擎执行器与服务环。

V1 ``scripts/watchdog_service.py`` 引擎管理部分的 V2 对齐实现（ADR-005 分层中
的进程执行层）。分层接线：

- **FSM 与证据门禁**：:class:`watchdog.lifecycle.manager.LifecycleService`
  （构造时注入 ``server_probe`` / ``model_status_probe``）；
- **进程管理**：:class:`watchdog.lifecycle.process.ProcessManager`
  （Job Object 入驻 + 身份登记 + 安全停止），启动时由本模块做 stdout 重定向，
  因此不走 ``ProcessManager.spawn`` 而是复用其 ``attach_or_create_job`` /
  ``assign`` / ``register`` 三步；
- **命令协议**：:class:`watchdog.control.executor.CommandExecutor` 把
  dispatcher 的 ACCEPTED 命令接到 :meth:`EngineRunner.load` / :meth:`EngineRunner.shutdown`；
- **守夜行为**：:meth:`EngineRunner.run_service_loop` 逐条对齐 V1 主循环
  （request.json 动作落实、空闲卸载、孤儿收割、心跳写盘）。

V1 行为基准（逐条对照 ``watchdog_service.py``）：

- 就绪判据 ``ready_ok``：GET /v1/models 里模型 ``status.value == "loaded"``，
  **不用 /health**（引擎未起时 /health 也回 200，见 V1 :602 注释）；
- ``build_cmd``：``[python, entry, --engine <engine>, --config <config>,
  --host <host>, --port <port>] + shlex.split(extra_args, posix=False)``（V1 :699）；
- ``launch`` 顺序：peer 互斥在前 → ``fix_engine_paths`` → spawn（CREATE_NO_WINDOW、
  stdout→logs/server-<ts>.log）→ request.json ``{action:start, model_key, last_use}``（V1 :774）；
- ``shutdown`` 顺序：杀服务端树 → 残留引擎补刀 → 等引擎进程消失
  （``engine_exit_timeout_sec``，默认 90）→ 等端口释放（20s）→ request.json
  ``{action:stopped}``（V1 :814）；
- ``effective_server``：server 段为基线，models[key] 仅覆盖 ``entry/cwd/config/
  model_id/env/ctx_size/tokenizer_dir/prompt_overhead_tokens/vision_max_tokens/
  extra_args/engine_image``（python/host/port 不随模型覆盖，V1 :486）;
- ``fix_engine_paths``：install json 的 exe 失效时按 ``cwd/engine/<exe>`` 等候选
  回写，异常一律吞掉（V1 :715）;
- ``engine_pids``：tasklist 按 ``engine_image`` 名字枚举（模型表并集 +
  ``lifecycle.engine_image`` 默认 ``strata.exe``，V1 :293）;
- 空闲判定三信号取最新：request.json ``last_use``、服务端 CPU 增量、引擎 CPU
  增量（阈值 ``cpu_activity_delta_sec``，默认 0.05）；刚就绪那一刻重置倒计时
  （冷启动 ~100s 不能从"发起加载"起算，V1 :2176-2208）;
- config.json 按 mtime 热重载，读失败保持旧值（V1 :397）。
"""

from __future__ import annotations

import ctypes
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..infrastructure.persistence import replace_with_retry, unique_tmp_path
from .process import IS_WINDOWS, ProcessIdentity, ProcessManager

if IS_WINDOWS:
    CREATE_NO_WINDOW = 0x08000000
    _kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]
else:
    CREATE_NO_WINDOW = 0
    _kernel32 = None
    _FILETIME = None  # type: ignore[assignment,misc]

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_INFERENCE_PREFIXES = ("/v1/chat/completions", "/v1/completions", "/v1/responses",
                       "/v1/messages", "/v1/embeddings")

# models[key] 允许覆盖 server 段的字段（V1 :499-501 逐字对齐）
_MODEL_OVERRIDE_FIELDS = ("entry", "cwd", "config", "model_id", "env", "ctx_size",
                          "tokenizer_dir", "prompt_overhead_tokens", "vision_max_tokens",
                          "extra_args", "engine_image", "vram_peak_mib")

_CFG_RELOAD_FAILED = object()


class EngineRunnerError(Exception):
    """执行器层错误（code 语义与 LifecycleError/CommandError 对齐）。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__("%s: %s" % (code, message) if message else code)
        self.code = code
        self.message = message or code


def _load_json(path: Path, default: Any = None) -> Any:
    try:
        # utf-8-sig：容忍 BOM（PS 5.1 `Set-Content -Encoding utf8` 写 request.json 会带
        # EF BB BF；实机验收 §17.3.2 抓出：纯 utf-8 解析失败 → action 默认 stopped，
        # AI 端的 action=start 被静默无视）。utf-8-sig 对无 BOM 文件行为不变。
        with path.open("r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001 — 读失败回默认值（V1 load_json 口径）
        return default


def _dump_json(path: Path, data: Any) -> None:
    """原子落盘（UTF-8、ensure_ascii=False、临时文件 + replace_with_retry）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_tmp_path(str(path))
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    try:
        replace_with_retry(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _note_default(msg: str) -> None:
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg, flush=True)


class EngineRunner:
    """STRATA 服务端进程执行器 + 守夜服务环。"""

    def __init__(self,
                 config_path: Optional[str] = None,
                 *,
                 config: Optional[Dict[str, Any]] = None,
                 skill_dir: Optional[str] = None,
                 lifecycle: Any = None,
                 server_probe: Optional[Callable[[], Dict[str, Any]]] = None,
                 model_status_probe: Optional[Callable[[], Dict[str, Any]]] = None,
                 lease_probe: Optional[Callable[[], Dict[str, Any]]] = None,
                 gpu_coordinator: Optional[Any] = None,
                 note: Optional[Callable[[str], None]] = None,
                 job_name: Optional[str] = None,
                 instance_id: Optional[str] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        from ..app.bootstrap import package_root  # 部署位定位（<SkillDir>/watchdog/...）
        from ..compatibility.legacy_paths import resolve_legacy_dir

        self._clock = clock
        self._sleep = sleep
        self._note = note or _note_default
        self._lifecycle = lifecycle
        self._server_probe = server_probe
        self._model_status_probe = model_status_probe
        self._lease_probe = lease_probe
        self._gpu = gpu_coordinator          # ADR-003 机器级 GPU 协调器（None=禁用）
        self._gpu_token: Optional[int] = None
        self._gpu_last_renew = 0.0
        if skill_dir:
            self._skill_dir = Path(skill_dir)
        else:
            # 无显式技能目录时：显式 config 路径 → 取其父目录（部署位技能根）；
            # 仅内存配置/无路径 → 才走护栏目录兜底（resolve_legacy_dir）。
            # 实机验收教训：误把 _local_guardrails 当技能根会把 heartbeat/request.json
            # 写到错误位置，DSH 侧工具将读不到。
            explicit_cfg = config_path or (config if isinstance(config, (str, Path)) else None)
            self._skill_dir = Path(explicit_cfg).resolve().parent if explicit_cfg else Path(resolve_legacy_dir())
        self._config_path = Path(config_path) if config_path else (
            Path(config) if isinstance(config, (str, Path)) else self._skill_dir / "config.json")
        # 显式传入内存配置（测试）：不落盘、不热重载
        self._static_config = config if isinstance(config, dict) else None
        self._cfg_mtime: Optional[float] = None
        self._cfg_cache: Optional[Dict[str, Any]] = None

        runtime_dir = self._skill_dir / "runtime"
        self.request_path = runtime_dir / "request.json"
        self.heartbeat_path = runtime_dir / "heartbeat.json"
        self.logs_dir = self._skill_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self._pm = ProcessManager(str(runtime_dir), job_name=job_name, instance_id=instance_id)
        self._lock = threading.RLock()
        self._srv: Dict[str, Any] = {"pid": None, "model_key": None, "started_at": 0.0,
                                     "log_path": "", "identity": None}
        self._peer = {"last_fail": 0.0}
        self._last_reap = 0.0

    # ------------------------------------------------------------ config

    def current_cfg(self) -> Dict[str, Any]:
        """按 mtime 热重载 config.json；读失败保持旧值（V1 :397 口径）。"""
        if self._static_config is not None:
            return self._static_config
        try:
            mt = self._config_path.stat().st_mtime
        except OSError:
            return self._cfg_cache if self._cfg_cache is not None else {}
        if mt != self._cfg_mtime or self._cfg_cache is None:
            loaded = _load_json(self._config_path, _CFG_RELOAD_FAILED)
            if loaded is not _CFG_RELOAD_FAILED and isinstance(loaded, dict):
                self._cfg_cache = loaded
                self._cfg_mtime = mt
                self._note("检测到 config.json 变动，已热重载")
        return self._cfg_cache if self._cfg_cache is not None else {}

    def internal_port(self) -> int:
        return int((self.current_cfg().get("server") or {}).get("port") or 11501)

    def proxy_port(self) -> int:
        return int((self.current_cfg().get("proxy") or {}).get("listen_port") or 11500)

    def model_table(self) -> Dict[str, Dict[str, Any]]:
        """config models 段登记过的模型（跳过 default/default_note 与无 model_id 项，V1 :429）。"""
        table: Dict[str, Dict[str, Any]] = {}
        for key, item in (self.current_cfg().get("models") or {}).items():
            if key in ("default", "default_note") or not isinstance(item, dict):
                continue
            if not item.get("model_id"):
                continue
            table[str(key)] = item
        return table

    def model_names(self, key: str, item: Dict[str, Any]) -> List[str]:
        names = [key, str(item.get("model_id") or "")]
        names += [a.strip() for a in str(item.get("alias", "")).split(",") if a.strip()]
        return [n for n in dict.fromkeys(names) if n]

    def pick_model(self, body: Optional[bytes] = None, raw_name: Optional[str] = None) -> str:
        """按请求体 model 字段挑模型；对不上回退 default（V1 :448 口径，剥 strata- 前缀）。"""
        name = raw_name
        if name is None and body:
            try:
                name = json.loads(body.decode("utf-8")).get("model")
            except Exception:  # noqa: BLE001
                name = None
        table = self.model_table()
        raw = str(name or "")
        cands = [raw]
        if raw.lower().startswith("strata-"):
            cands.append(raw[len("strata-"):])
        for cand in cands:
            if not cand:
                continue
            for key, item in table.items():
                if cand in self.model_names(key, item):
                    return key
        models = self.current_cfg().get("models", {}) or {}
        fallback = models.get("default")
        if fallback not in table:
            fallback = next(iter(table), None)
        if not fallback:
            raise EngineRunnerError("NO_MODEL", "config 里没有可用模型")
        return str(fallback)

    def effective_server(self, key: Optional[str] = None) -> Dict[str, Any]:
        """server 段为基线 + models[key] 白名单字段覆盖（V1 :486 口径）。"""
        cfg = self.current_cfg()
        srv = dict(cfg.get("server") or {})
        if key is None:
            key = self._srv.get("model_key")
        table = self.model_table()
        if key and key in table:
            item = table[key]
            for f in _MODEL_OVERRIDE_FIELDS:
                if f in item and item[f] is not None:
                    srv[f] = item[f]
        return srv

    def default_key(self) -> Optional[str]:
        key = self.current_cfg().get("models", {}).get("default")
        table = self.model_table()
        if key in table:
            return str(key)
        return next(iter(table), None)

    def active_key(self) -> Optional[str]:
        key = self._srv.get("model_key")
        return key if key in self.model_table() else None

    def peer_cfg(self) -> Dict[str, Any]:
        return dict(self.current_cfg().get("peer_autostop") or {})

    # ------------------------------------------------------------ 进程原语

    def cpu_seconds(self, pid: Optional[int]) -> Optional[float]:
        """进程累计 CPU 秒数（用户态+内核态，V1 :242 口径）。"""
        if not pid or _kernel32 is None:
            return None
        try:
            h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return None
            try:
                fc, fe, fk, fu = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                if not _kernel32.GetProcessTimes(h, ctypes.byref(fc), ctypes.byref(fe),
                                                 ctypes.byref(fk), ctypes.byref(fu)):
                    return None
                i = lambda ft: ((ft.dwHighDateTime << 32) | ft.dwLowDateTime)  # noqa: E731
                return (i(fk) + i(fu)) / 1e7
            finally:
                _kernel32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return None

    def proc_alive(self, pid: Optional[int]) -> bool:
        if not pid:
            return False
        if _kernel32 is None:
            try:
                os.kill(int(pid), 0)
                return True
            except OSError:
                return False
        h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        _kernel32.CloseHandle(h)
        return True

    def port_busy(self, port: int, timeout: float = 0.8) -> bool:
        with socket.socket() as sock:
            sock.settimeout(timeout)
            return sock.connect_ex(("127.0.0.1", int(port))) == 0

    def kill_tree(self, pid: Optional[int]) -> str:
        if not self.proc_alive(pid):
            return "already-gone"
        try:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=30,
                               creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return "taskkill-ok"
        except Exception as exc:  # noqa: BLE001
            self._note("taskkill 失败：%s" % exc)
        if _kernel32 is None:
            return "kill-failed"
        h = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
        if h:
            ok = bool(_kernel32.TerminateProcess(h, 0))
            _kernel32.CloseHandle(h)
            return "terminate=%s" % ok
        return "kill-failed"

    def engine_pids(self, name: Optional[str] = None) -> List[int]:
        """按 engine_image 名字枚举引擎进程（模型表并集 + lifecycle.engine_image，V1 :293）。"""
        if name:
            names = [name]
        else:
            names = []
            for item in self.model_table().values():
                img = str(item.get("engine_image") or "")
                if img:
                    names.append(img)
            base = str((self.current_cfg().get("lifecycle", {}) or {}).get("engine_image") or "strata.exe")
            names.append(base)
        names = [n for n in dict.fromkeys(names) if n]
        if not IS_WINDOWS:
            return []
        out: List[int] = []
        for nm in names:
            try:
                r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % nm, "/FO", "CSV", "/NH"],
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=20,
                                   creationflags=CREATE_NO_WINDOW)
                for line in (r.stdout or "").splitlines():
                    parts = [p.strip('"') for p in line.split('","')]
                    if len(parts) >= 2 and parts[0].lower() == nm.lower():
                        try:
                            out.append(int(parts[1]))
                        except (TypeError, ValueError):
                            pass
            except Exception as exc:  # noqa: BLE001
                self._note("枚举 %s 失败：%s" % (nm, exc))
        return sorted(set(out))

    def wait_engines_gone(self, timeout: float) -> bool:
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            if not self.engine_pids():
                return True
            self._sleep(1.0)
        return not self.engine_pids()

    def port_owner(self, port: int) -> List[int]:
        """netstat -ano 解析监听该端口的 pid（V1 :341 口径）。"""
        if not IS_WINDOWS:
            return []
        pids: List[int] = []
        try:
            r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=20,
                               creationflags=CREATE_NO_WINDOW)
            for line in (r.stdout or "").splitlines():
                if "LISTENING" not in line.upper():
                    continue
                cols = line.split()
                if len(cols) < 5:
                    continue
                if cols[1].rsplit(":", 1)[-1] == str(port) and cols[-1].isdigit():
                    pids.append(int(cols[-1]))
        except Exception as exc:  # noqa: BLE001
            self._note("解析 netstat 失败：%s" % exc)
        return sorted(set(pids))

    def reap_orphans(self, force: bool = False) -> int:
        """清上一任守夜人遗留的服务端/引擎（60s 节流，V1 :364 口径）。"""
        now = self._clock()
        if not force and now - self._last_reap < 60:
            return 0
        self._last_reap = now
        me = os.getpid()
        port = self.internal_port()
        killed = 0
        for pid in self.port_owner(port):
            if pid == me:
                continue
            self._note("清理上一任遗留的服务端 pid=%s（占着内部端口 %s）" % (pid, port))
            self.kill_tree(pid)
            killed += 1
        leftover = self.engine_pids()
        if leftover:
            self._note("清理遗留引擎 %s" % leftover)
            for pid in leftover:
                self.kill_tree(pid)
                killed += 1
            self.wait_engines_gone(float((self.current_cfg().get("lifecycle", {}) or {})
                                         .get("engine_exit_timeout_sec", 90)))
        return killed

    # ------------------------------------------------------------ 探针

    def ready_ok(self, port: Optional[int] = None, timeout: float = 2.0) -> bool:
        """就绪判据：/v1/models 里模型 status.value == loaded（V1 :602 口径）。"""
        port = int(port if port is not None else self.internal_port())
        try:
            with _NO_PROXY.open("http://127.0.0.1:%d/v1/models" % port, timeout=timeout) as resp:
                if resp.getcode() != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
            for item in data.get("data", []):
                if str((item.get("status") or {}).get("value", "")).lower() == "loaded":
                    return True
            return False
        except Exception:  # noqa: BLE001
            return False

    def inference_probe(self) -> Dict[str, Any]:
        """受控 1-token 推理探针 → LifecycleService.ensure_inference_ready 的证据口径。

        evaluate_probe_evidence 要求 ``{"ok": True, "tokens": >=1}``；用真实
        max_tokens=1 请求证明推理链路活着（§7.2 受控探针）。
        """
        srv = self.effective_server()
        payload = {
            "model": str(srv.get("model_id") or self.active_key() or ""),
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": False,
        }
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/v1/chat/completions" % self.internal_port(),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with _NO_PROXY.open(req, timeout=60) as resp:
                if resp.getcode() == 200:
                    return {"ok": True, "tokens": 1}
                return {"ok": False, "http_status": resp.getcode()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    # ------------------------------------------------------------ peer 互斥

    def _peer_python(self) -> str:
        """python.exe 跑对面管家脚本（pythonw 吞输出，V1 :634 口径）。"""
        exe = sys.executable or ""
        if os.name == "nt" and Path(exe).name.lower().startswith("pythonw"):
            cand = Path(exe).with_name("python.exe")
            if cand.exists():
                return str(cand)
        return exe

    def peer_model_alive(self) -> bool:
        """对面 llama 是否在跑：心跳优先，再探对面内部端口（V1 :644 口径）。"""
        c = self.peer_cfg()
        d = c.get("peer_dir")
        if not d:
            return False
        hb = _load_json(Path(str(d)) / "runtime" / "heartbeat.json", {}) or {}
        if hb.get("running") or hb.get("server_pid"):
            return True
        port = c.get("peer_internal_port")
        return bool(port) and self.port_busy(int(port), timeout=0.3)

    def maybe_evict_peer(self, reason: str) -> None:
        """对面在跑就调它自己的管家脚本关掉（60s 失败退避，V1 :662 口径）。"""
        c = self.peer_cfg()
        if not c.get("enabled", True) or not c.get("peer_dir"):
            return
        if not self.peer_model_alive():
            return
        if self._clock() - self._peer["last_fail"] < 60:
            return
        name = c.get("peer_name", "对面的本地模型")
        script = Path(str(c["peer_dir"])) / c.get("peer_script", "scripts/llama_lifecycle.py")
        if not script.exists():
            self._note("[互斥] 找不到 %s，跳过关闭 %s" % (script, name))
            return
        t0 = self._clock()
        try:
            r = subprocess.run(
                [self._peer_python(), str(script), "stop"],
                capture_output=True, text=True, errors="replace",
                timeout=float(c.get("timeout_sec", 150)),
                creationflags=CREATE_NO_WINDOW,
            )
            cost = self._clock() - t0
            if r.returncode == 0 and not self.peer_model_alive():
                self._note("[互斥] %s → 已关闭 %s（%.1fs）" % (reason, name, cost))
            else:
                self._peer["last_fail"] = self._clock()
                self._note("[互斥] %s → 关 %s 没干净（rc=%s，%.1fs）%s"
                           % (reason, name, r.returncode, cost, (r.stderr or "").strip()[:200]))
        except Exception as exc:  # noqa: BLE001
            self._peer["last_fail"] = self._clock()
            self._note("[互斥] 关 %s 失败：%s: %s" % (name, type(exc).__name__, exc))

    # ------------------------------------------------------------ 引擎路径修复

    def fix_engine_paths(self, key: Optional[str] = None) -> None:
        """install json 的 exe 失效时按 cwd/engine 候选回写；异常一律吞掉（V1 :715 口径）。"""
        cfg_path = Path(str(self.effective_server(key).get("config") or ""))
        if not cfg_path.exists():
            return
        try:
            data = _load_json(cfg_path, None)
            if not isinstance(data, dict):
                return
            exe = str(data.get("exe") or "")
            if not exe:
                return
            exe_p = Path(exe)
            if exe_p.exists():
                return
            cwd = Path(str(data.get("cwd") or cfg_path.parent))
            name = exe_p.name
            cands = [cwd / "engine" / name, cwd / name]
            comp = _load_json(cwd / "engine" / "engine-component.json", None)
            if isinstance(comp, dict) and comp.get("entrypoint"):
                cands.insert(0, cwd / "engine" / str(comp["entrypoint"]))
            for cand in dict.fromkeys(cands):
                if Path(str(cand)).exists():
                    data["exe"] = str(cand)
                    _dump_json(cfg_path, data)
                    self._note("引擎路径已跟随升级：%s -> %s" % (exe, cand))
                    return
            self._note("引擎路径失效且找不到替代，先按原样启动：%s" % exe)
        except Exception as exc:  # noqa: BLE001
            self._note("引擎路径自检跳过：%s: %s" % (type(exc).__name__, exc))

    # ------------------------------------------------------------ 启停

    def build_cmd(self, key: Optional[str] = None):
        """V1 :699 口径：[python, entry, --engine, --config, --host, --port] + extra_args。"""
        srv = self.effective_server(key)
        log_path = self.logs_dir / ("server-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
        cmd = [
            srv.get("python"), srv.get("entry"),
            "--engine", srv.get("engine", "strata"),
            "--config", srv.get("config"),
            "--host", srv.get("host", "127.0.0.1"),
            "--port", str(srv.get("port")),
        ]
        if srv.get("extra_args"):
            cmd += shlex.split(str(srv["extra_args"]), posix=False)
        return cmd, log_path

    def server_up(self) -> bool:
        pid = self._srv.get("pid")
        return bool(pid and self.proc_alive(pid))

    def server_state(self) -> Dict[str, Any]:
        """服务端运行现场（无敏感字段，供 status/心跳/诊断）。"""
        return {
            "pid": self._srv.get("pid"),
            "model_key": self._srv.get("model_key"),
            "started_at": self._srv.get("started_at") or 0.0,
            "log_path": self._srv.get("log_path") or "",
            "running": self.server_up(),
            "ready": self.ready_ok() if self.server_up() else False,
        }

    def _write_request(self, patch: Dict[str, Any]) -> None:
        req = _load_json(self.request_path, {}) or {}
        req.update(patch)
        _dump_json(self.request_path, req)

    def launch(self, key: Optional[str] = None) -> Dict[str, Any]:
        """起服务端进程（peer 互斥在前 → 路径修复 → 入 Job + 身份登记，V1 :774 顺序）。"""
        if key is None:
            key = self.active_key() or self.default_key()
        if not key:
            raise EngineRunnerError("NO_MODEL", "没有可启动的模型 key")
        srv = self.effective_server(key)
        self.maybe_evict_peer("加载 STRATA 前")
        self.fix_engine_paths(key)
        cmd, log_path = self.build_cmd(key)
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (srv.get("env") or {}).items()})
        try:
            fh = open(log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115 — 进程生命周期内持有
        except Exception:  # noqa: BLE001
            fh = subprocess.DEVNULL
        proc = None
        ident = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=srv.get("cwd") or str(self._skill_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
            # 入 Job + 身份登记（复用 ProcessManager 三步；stdout 重定向由本模块负责）
            job = self._pm.attach_or_create_job()
            if IS_WINDOWS and hasattr(proc, "_handle"):
                try:
                    job.assign(int(proc._handle))
                except Exception as exc:  # noqa: BLE001 — 入 Job 失败必须立刻杀，不留孤儿
                    proc.kill()
                    raise EngineRunnerError("JOB_ASSIGN_FAILED", str(exc))
            ident = self._pm.register(proc.pid, " ".join(str(c) for c in cmd))
        finally:
            if fh is not subprocess.DEVNULL:
                fh.close()  # 子进程已继承句柄，父进程侧可关

        # GPU 机器级租约（ADR-003）：进程已落地 → 用引擎身份申请；被拒立即回收新进程。
        # acquire 异常按 COORDINATOR_UNAVAILABLE 处理（§6.3：无故障放行旁路）。
        if self._gpu is not None:
            peak = srv.get("vram_peak_mib")
            try:
                peak_v: Optional[int] = int(peak) if peak is not None else None
            except (TypeError, ValueError):
                peak_v = None
            try:
                gpu_lease = self._gpu.acquire(str(key), ident.to_dict(), required_peak_mib=peak_v)
            except Exception as exc:  # noqa: BLE001
                gpu_lease = {"granted": False, "reason": "COORDINATOR_UNAVAILABLE",
                             "detail": "%s: %s" % (type(exc).__name__, exc)}
            if not gpu_lease.get("granted"):
                self.kill_tree(proc.pid)
                self._srv = {"pid": None, "model_key": None, "started_at": 0.0,
                             "log_path": "", "identity": None}
                deny_reason = str(gpu_lease.get("reason") or "GPU_LEASE_DENIED")
                self._note("GPU 租约申请被拒（%s），已回收刚拉起的引擎进程 pid=%s"
                           % (deny_reason, proc.pid))
                raise EngineRunnerError("GPU_LEASE_DENIED", deny_reason)
            lease_d = gpu_lease.get("lease") or {}
            tok = lease_d.get("fencing_token")
            self._gpu_token = int(tok) if tok is not None else None
            self._gpu_last_renew = self._clock()
        self._srv = {
            "pid": proc.pid,
            "model_key": key,
            "started_at": self._clock(),
            "log_path": str(log_path),
            "identity": ident.to_dict(),
        }
        self._write_request({"action": "start", "model_key": key, "last_use": self._clock()})
        self._note("启动 STRATA model=%s engine=%s pid=%s port=%s 日志=%s"
                   % (key, srv.get("engine_image"), proc.pid,
                      srv.get("port"), log_path.name))
        if self._gpu is not None:
            self._note("GPU 租约持有 token=%s（ttl=%ss）"
                       % (self._gpu_token, getattr(self._gpu, "lease_ttl_sec", "?")))
        return self.server_state()

    def blocking_leases(self) -> int:
        """活动推理租约数（数据面 lease_probe 注入；无探测/异常按 0 处理）。"""
        if self._lease_probe is None:
            return 0
        try:
            snap = self._lease_probe() or {}
            return int(snap.get("blocking_count") or 0)
        except Exception:  # noqa: BLE001 — 租约源不可用时不阻塞生命周期动作
            return 0

    # ------------------------------------------------------------ GPU 机器级租约（ADR-003 / §17.3.6–3.7）

    def _gpu_renew(self) -> None:
        """服务环内续 GPU 租约；失效不杀引擎（已运行推理可继续，§6.3）。"""
        if self._gpu is None or not self._gpu_token:
            return
        try:
            ttl = float(getattr(self._gpu, "lease_ttl_sec", 60.0))
        except Exception:  # noqa: BLE001
            ttl = 60.0
        now = self._clock()
        if now - self._gpu_last_renew < max(5.0, ttl / 3.0):
            return
        self._gpu_last_renew = now
        try:
            self._gpu.renew(int(self._gpu_token))
        except Exception as exc:  # noqa: BLE001
            code = str(getattr(exc, "code", "") or "")
            if code in ("STALE_TOKEN", "LEASE_NOT_ACTIVE"):
                self._gpu_token = None
                self._note("GPU 租约失效（%s），不再续约；已运行推理继续" % code)
            else:
                self._note("GPU 租约续约暂不可用（%s: %s），下轮重试" % (type(exc).__name__, exc))

    def _gpu_release(self, why: str) -> None:
        """释放 GPU 租约（引擎消失后调用）；失败交给 TTL 过期 + 隔离核验兜底。"""
        if self._gpu is None or not self._gpu_token:
            return
        tok = int(self._gpu_token)
        self._gpu_token = None
        try:
            self._gpu.release(tok)
            self._note("GPU 租约已释放（%s，token=%s）" % (why, tok))
        except Exception as exc:  # noqa: BLE001
            self._note("GPU 租约释放失败（%s）：%s: %s" % (why, type(exc).__name__, exc))

    def shutdown(self, reason: str) -> Dict[str, Any]:
        """V1 :814 口径：杀树 → 引擎补刀 → 等引擎消失 → 等端口释放 → request.json stopped。"""
        blocking = self.blocking_leases()
        if reason == "idle-timeout" and blocking > 0:
            # §E：推理租约保护——活动推理未结束时禁止自动卸载（管理面手动 stop 不受限）。
            self._note("idle-timeout 卸载被推理租约阻塞（blocking=%d），本次跳过" % blocking)
            return {"reason": reason, "blocked_by_lease": True, "kill": None,
                    "port_freed": None, "engines_gone": None}
        with self._lock:
            pid = self._srv.get("pid")
            port = self.internal_port()
            exit_wait = float((self.current_cfg().get("lifecycle", {}) or {})
                              .get("engine_exit_timeout_sec", 90))
            out: Dict[str, Any] = {"reason": reason, "kill": None, "port_freed": None,
                                   "engines_gone": None}

            ident_d = self._srv.get("identity")
            stopped = None
            if ident_d and pid:
                try:
                    ident = ProcessIdentity.from_dict(ident_d)
                    stopped = self._pm.stop(ident, grace_sec=10.0)
                    out["kill"] = "job-stop:%s" % stopped.get("reason")
                except Exception as exc:  # noqa: BLE001 — 身份件失效回退 kill_tree
                    self._note("pm.stop 异常回退 kill_tree：%s" % exc)
            if stopped is None or not (stopped or {}).get("stopped"):
                out["kill"] = self.kill_tree(pid)

            leftover = self.engine_pids()
            if leftover:
                self._note("残留引擎进程 %s，补刀" % leftover)
                for ep in leftover:
                    self.kill_tree(ep)
            out["engines_gone"] = self.wait_engines_gone(exit_wait)
            self._gpu_release("shutdown:%s" % reason)

            deadline = self._clock() + 20
            freed = False
            while self._clock() < deadline:
                if not self.port_busy(port):
                    freed = True
                    break
                self._sleep(0.5)
            out["port_freed"] = freed

            self._srv = {"pid": None, "model_key": None, "started_at": 0.0,
                         "log_path": "", "identity": None}
            # FSM 收尾：模型先卸（探针此时应报 resident=False），服务端再置 STOPPED
            if self._lifecycle is not None:
                try:
                    self._lifecycle.unload_model(timeout_sec=30.0)
                except Exception as exc:  # noqa: BLE001 — FSM 已是终态/租约忙不阻塞进程级卸载
                    self._note("FSM unload_model 跳过：%s" % exc)
                try:
                    self._lifecycle.stop_server()
                except Exception as exc:  # noqa: BLE001
                    self._note("FSM stop_server 跳过：%s" % exc)
            self._write_request({"action": "stopped", "last_use": 0, "model_key": None})
            self._note("卸载模型（%s）：%s" % (reason, json.dumps(out, ensure_ascii=False)))
            return out

    # ------------------------------------------------------------ 加载全链路

    def load(self, key: Optional[str] = None,
             start_timeout: Optional[float] = None,
             load_timeout: Optional[float] = None,
             ensure_ready: bool = True) -> Dict[str, Any]:
        """加载全链路（V1 ensure_loaded + V2 FSM 证据门禁）：

        1. 已驻留同模型且就绪 → 直接返回（幂等）；
        2. 换模型 → 先 shutdown（V1 "model-switch"）；
        3. 端口被占 → reap_orphans；仍占 → PORT_OCCUPIED；
        4. 上一任引擎仍在退 → wait_engines_gone；
        5. launch（peer 互斥在最前）→ FSM SERVER_READY（server_probe 证据）；
        6. FSM RESIDENT（model_status_probe 驻留取证）；
        7. 可选受控 1-token 探针 → INFERENCE_READY。
        """
        lc = self.current_cfg().get("lifecycle", {}) or {}
        start_timeout = float(start_timeout if start_timeout is not None
                              else lc.get("engine_start_timeout_sec", 240))
        load_timeout = float(load_timeout if load_timeout is not None
                             else lc.get("model_load_timeout_sec", 180))
        with self._lock:
            key = key or self.active_key() or self.default_key()
            if not key:
                raise EngineRunnerError("NO_MODEL", "没有可加载的模型 key")
            if self.server_up() and self._srv.get("model_key") == key and self.ready_ok():
                return {"already": True, "server": self.server_state()}
            if self.server_up():
                self.shutdown("model-switch")
            if self.port_busy(self.internal_port()):
                self.reap_orphans(force=True)
                if self.port_busy(self.internal_port()):
                    raise EngineRunnerError("PORT_OCCUPIED",
                                            "内部端口 %s 被非托管进程占用" % self.internal_port())
            leftover = self.engine_pids()
            if leftover:
                self._note("上一任引擎 %s 仍在退出，等它走干净再加载" % leftover)
                if not self.wait_engines_gone(float(lc.get("engine_exit_timeout_sec", 90))):
                    raise EngineRunnerError("ENGINE_STILL_EXITING", "残留引擎 %s" % leftover)
            self.launch(key)
            if self._lifecycle is not None:
                self._lifecycle.start_server(timeout_sec=start_timeout)
                self._lifecycle.load_model(str(key), timeout_sec=load_timeout)
                if ensure_ready:
                    self._lifecycle.ensure_inference_ready(self.inference_probe)
            state: Dict[str, Any] = {"already": False, "model_key": str(key),
                                     "server": self.server_state()}
            if self._lifecycle is not None:
                state["fsm"] = {"server": self._lifecycle.m.server.state,
                                "model": self._lifecycle.m.model.state}
            return state

    # ------------------------------------------------------------ 代理门

    def proxy_gate(self, target: str, body: Optional[bytes]) -> None:
        """数据面 request_hook 里的首请求加载门（V1 代理线程 ensure_loaded 语义）。

        仅推理端点生效；已驻留则只刷新 last_use（空闲判定信号），未驻留则同步
        加载后再放行。加载失败抛 :class:`EngineRunnerError`（数据面按 hook 失败
        处理）。非推理端点（/v1/models 等）直接放行。
        """
        t = str(target or "")
        if not t.startswith(_INFERENCE_PREFIXES):
            return
        if self.server_up() and self.ready_ok():
            self._write_request({"last_use": self._clock()})
            return
        key = self.pick_model(body)
        deadline = float((self.current_cfg().get("lifecycle", {}) or {})
                         .get("proxy_load_deadline_sec", 300))
        t0 = self._clock()
        self.load(key)
        if self._clock() - t0 > deadline:
            self._note("proxy_gate：加载耗时 %.0fs 超过 proxy_load_deadline_sec=%s（已加载成功，放行）"
                       % (self._clock() - t0, deadline))
        self._write_request({"last_use": self._clock()})

    # ------------------------------------------------------------ 服务环

    def run_service_loop(self, stop_event: threading.Event, once: bool = False) -> None:
        """守夜服务环（V1 :2130 主循环逐条对齐）：

        - request.json ``action`` 落实：``stopped`` → 停；``start`` → 落实加载
          （V1 注释：AI 端写了 action=start 没人执行，守夜循环必须自己动手）；
        - 空闲卸载：三信号取最新（req last_use / 服务端 CPU 增量 / 引擎 CPU 增量），
          ``auto_unload_on_idle``（默认 true）+ ``idle_timeout_sec``（默认 300）；
        - 引擎崩溃快速恢复：曾就绪后 ``ready_ok`` 连续 ``engine_crash_reload_sec``
          （默认 60s，<=0 关闭）不可达 → 安全停 ``engine-crash-reload``，
          下一轮 ``action=start`` 自动重载（§17.5.1 实机缺口修复）；
        - 刚就绪那一刻重置空闲倒计时（冷启动 ~100s 不从发起加载起算）；
        - 每轮原子写 V1 形状 heartbeat.json（部署位状态面板数据源）。
        """
        last_cpu: Optional[float] = None
        last_engine_cpu: Optional[float] = None
        was_ready = False
        ready_seen = False   # 本服务会话曾就绪过（崩溃恢复的前提）
        crash_since: Optional[float] = None
        activity = self._clock()
        idle = 0.0
        while not stop_event.is_set():
            try:
                cfg = self.current_cfg()
                lc = cfg.get("lifecycle", {}) or {}
                auto_unload = bool(lc.get("auto_unload_on_idle", True))
                timeout = float(lc.get("idle_timeout_sec", 300))
                cpu_thr = float(lc.get("cpu_activity_delta_sec", 0.05))
                # §17.5.1 实机缺口（2027-01-02）：kill 引擎 strata.exe 后 serve
                # 进程仍活 → running=True 但 ready_ok 恒 False，原实现没有任何
                # 恢复路径，只能干等 idle_timeout（≤300s）兜底安全停。现在：
                # 曾就绪过（排除首次加载期）且 ready_ok 连续
                # engine_crash_reload_sec（默认 60，<=0 关闭）不可达 → 视为引擎
                # 崩溃，主动安全停，下一轮 action=start 自动重载。
                crash_reload_sec = float(lc.get("engine_crash_reload_sec", 60))

                req = _load_json(self.request_path, {}) or {}
                action = str(req.get("action", "stopped"))
                req_last_use = float(req.get("last_use", 0) or 0)
                now = self._clock()

                running = self.server_up()
                if action != "start" and running:
                    with self._lock:
                        self.shutdown("request-stopped")
                    running = False
                    last_cpu = last_engine_cpu = None
                    was_ready = False
                    ready_seen = False
                    crash_since = None
                    activity = now

                if action == "start" and not running:
                    with self._lock:
                        if not self.server_up():
                            want = str(req.get("model_key") or "") or self.default_key()
                            if want not in self.model_table():
                                want = self.default_key()
                            if want:
                                try:
                                    self.load(want)
                                except Exception as exc:  # noqa: BLE001 — 单轮失败不退出循环
                                    self._note("服务环加载失败（%s）：%s: %s"
                                               % (want, type(exc).__name__, exc))
                    running = self.server_up()
                    if running:
                        activity = now

                if running:
                    self._gpu_renew()
                    cur_cpu = self.cpu_seconds(self._srv.get("pid"))
                    eps = self.engine_pids()
                    cur_engine = max([self.cpu_seconds(p) or 0.0 for p in eps], default=None)
                    active = False
                    if cur_cpu is not None and last_cpu is not None and (cur_cpu - last_cpu) > cpu_thr:
                        active = True
                    if cur_engine is not None and last_engine_cpu is not None and (cur_engine - last_engine_cpu) > cpu_thr:
                        active = True
                    last_cpu, last_engine_cpu = cur_cpu, cur_engine

                    healthy_now = self.ready_ok()
                    if healthy_now and not was_ready:
                        self._note("模型就绪，空闲倒计时从现在起算")
                        activity = now
                    was_ready = healthy_now

                    crashed = False
                    if healthy_now:
                        ready_seen = True
                        crash_since = None
                    elif ready_seen and crash_reload_sec > 0:
                        if crash_since is None:
                            crash_since = now
                        elif now - crash_since >= crash_reload_sec:
                            self._note("引擎崩溃：ready_ok 连续 %.0fs 不可达，"
                                       "安全停后自动重载" % (now - crash_since))
                            crash_key = self._srv.get("model_key")
                            with self._lock:
                                self.shutdown("engine-crash-reload")
                            running = False
                            last_cpu = last_engine_cpu = None
                            ready_seen = False
                            crash_since = None
                            was_ready = False
                            activity = now
                            idle = 0.0
                            crashed = True
                            # shutdown() 会把 request 写成 stopped（V1 :814 口径），
                            # 崩溃恢复语义要求停机后自动重载 → 恢复 start 意图。
                            self._write_request({"action": "start",
                                                 "model_key": crash_key,
                                                 "last_use": self._clock()})
                    else:
                        crash_since = None  # 首次加载期未就绪不算崩溃

                    if not crashed:
                        activity = max(activity, req_last_use)
                        if active:
                            activity = now
                        idle = now - activity
                        lease_hold = False
                        if auto_unload and idle >= timeout:
                            if self.blocking_leases() > 0:
                                # §E：推理租约活跃 → 推迟卸载，60s 后复查（activity 回拨到
                                # 期限前 60s，避免每 3s 重复触发决策与日志）。
                                lease_hold = True
                                activity = now - timeout + 60
                                idle = timeout - 60
                                self._note("idle 期限已到但推理租约活跃，卸载推迟 60s 复查")
                            else:
                                with self._lock:
                                    self.shutdown("idle-timeout")
                                running = False
                                last_cpu = last_engine_cpu = None
                                ready_seen = False
                                crash_since = None
                                activity = now
                                idle = 0.0
                    else:
                        lease_hold = False
                else:
                    idle = 0.0
                    activity = now

                _dump_json(self.heartbeat_path, {
                    "watchdog_pid": os.getpid(),
                    "watchdog_alive": True,
                    "watchdog_version": "v2",
                    "heartbeat_at": now,
                    "running": running,
                    "healthy": self.ready_ok() if running else False,
                    "server_pid": self._srv.get("pid"),
                    "model_key": self._srv.get("model_key"),
                    "internal_port": self.internal_port(),
                    "proxy_port": self.proxy_port(),
                    "base_url": "http://127.0.0.1:%d/v1" % self.proxy_port(),
                    "uptime_sec": round(now - float(self._srv.get("started_at") or now), 1) if running else 0.0,
                    "idle_sec": round(idle, 1),
                    "idle_remaining_sec": round(max(0.0, timeout - idle), 1) if auto_unload else None,
                    "idle_timeout_sec": timeout,
                    "auto_unload_on_idle": auto_unload,
                    "lease_hold": lease_hold if running else False,
                    "gpu_lease_token": self._gpu_token,
                    "log_path": self._srv.get("log_path"),
                })
            except Exception as exc:  # noqa: BLE001 — 守夜循环异常不退出（V1 :2236 口径）
                self._note("守夜循环异常：%s: %s" % (type(exc).__name__, exc))
            if once:
                break
            stop_event.wait(max(0.1, float((self.current_cfg().get("lifecycle", {}) or {})
                                           .get("service_loop_sec", 3))))
