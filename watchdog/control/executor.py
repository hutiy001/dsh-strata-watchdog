"""watchdog.control.executor — ADR-006 命令执行器。

把 :class:`CommandDispatcher` 队列里的 ACCEPTED 命令接到引擎执行器
（:class:`watchdog.lifecycle.runner.EngineRunner`），落实 §5.3 执行语义：

- **同域串行**：``next_ready(domain)`` 保证同域无 RUNNING 才出队，
  ``mark_running`` 先占域再执行；
- **状态单调**：终态只落一次（COMPLETED/FAILED），结果写入 ``result``/
  ``error`` 字段；
- **超时语义**：``deadline_at`` 只表示调用方等待超时，操作照常执行
  （超时≠停止），终态记录 ``caller_timed_out``；
- **取消**：RUNNING 命令带 ``cancel_requested`` 时，执行器在底层动作
  完成后用 ``confirm_cancel`` 落 CANCELLED（'已确认停止'）；对 stop 类
  命令，底层动作本身就是停止 → 动作完成即语义满足，仍走 COMPLETED；
- **崩溃恢复**：进程重启后由宿主调 ``dispatcher.recover()`` 把遗留
  RUNNING → UNKNOWN_NEEDS_RECONCILIATION（执行器不碰 UNKNOWN）。

命令映射（§17.3 命令通道口径）：

- ``engine.start`` / ``server.start`` / ``model.load`` / ``model.switch``
  → ``runner.load(target)``（``target=default`` 时用配置默认模型）；
- ``engine.stop`` / ``server.stop`` / ``model.unload``
  → ``runner.shutdown("admin-command:<command>")``；
- 其它命令 → ``BAD_COMMAND`` 失败终态（不静默丢弃）。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional

from ..lifecycle.runner import EngineRunner, EngineRunnerError
from .commands import STATUS_ACCEPTED, CommandDispatcher, CommandError

START_COMMANDS = frozenset({"engine.start", "server.start", "model.load", "model.switch"})
STOP_COMMANDS = frozenset({"engine.stop", "server.stop", "model.unload"})


class CommandExecutor:
    """dispatcher → EngineRunner 的执行循环。"""

    def __init__(self,
                 dispatcher: CommandDispatcher,
                 runner: EngineRunner,
                 *,
                 note: Optional[Callable[[str], None]] = None,
                 poll_sec: float = 0.5,
                 clock: Callable[[], float] = time.time) -> None:
        self.dispatcher = dispatcher
        self.runner = runner
        self._note = note or (lambda msg: print(msg, flush=True))
        self.poll_sec = float(poll_sec)
        self._clock = clock

    # ------------------------------------------------------------ 执行

    def _execute(self, command: str, target: str) -> Dict[str, Any]:
        if command in START_COMMANDS:
            key = None if target in ("", "default") else target
            return self.runner.load(key)
        if command in STOP_COMMANDS:
            return self.runner.shutdown("admin-command:%s" % command)
        raise CommandError("BAD_COMMAND", "unsupported command %r" % command)

    def _finish(self, request_id: str, rec: Dict[str, Any],
                result: Optional[Dict[str, Any]],
                error: Optional[Dict[str, Any]]) -> None:
        """落终态：RUNNING 且 cancel_requested 已被底层满足 → CANCELLED，否则正常终态。"""
        # 重读最新记录：cancel_requested 可能发生在 mark_running 之后（过期快照）
        fresh = self.dispatcher.get(request_id) or rec
        if fresh.get("cancel_requested"):
            try:
                self.dispatcher.confirm_cancel(request_id)
                return
            except CommandError:
                pass  # 状态已被并发迁移（如恢复器落定）→ 走正常终态路径
        if error is not None:
            self.dispatcher.fail(request_id, error)
        else:
            extra_result: Dict[str, Any] = dict(result or {})
            if self.dispatcher.is_caller_timed_out(request_id):
                extra_result["caller_timed_out"] = True
            self.dispatcher.complete(request_id, extra_result)

    def run(self, stop_event: threading.Event, once: bool = False) -> int:
        """执行循环。返回本轮处理的命令数（``once=True`` 时供测试断言）。"""
        handled = 0
        while not stop_event.is_set():
            progressed = False
            try:
                domains = sorted({str(r.get("domain")) for r in self.dispatcher.all_records()
                                  if r.get("status") == STATUS_ACCEPTED})
                for domain in domains:
                    rec = self.dispatcher.next_ready(domain)
                    if rec is None:
                        continue
                    progressed = True
                    handled += 1
                    rid = str(rec["request_id"])
                    try:
                        self.dispatcher.mark_running(rid)
                    except CommandError as exc:
                        self._note("mark_running %s 失败：%s（跳过）" % (rid, exc.code))
                        continue
                    try:
                        result = self._execute(str(rec.get("command")),
                                               str(rec.get("target") or "default"))
                        self._finish(rid, rec, result, None)
                    except (CommandError, EngineRunnerError) as exc:
                        self._finish(rid, rec, None,
                                     {"code": getattr(exc, "code", "COMMAND_ERROR"),
                                      "message": getattr(exc, "message", str(exc))})
                    except Exception as exc:  # noqa: BLE001 — 执行器兜底失败终态
                        self._finish(rid, rec, None,
                                     {"code": "EXECUTOR_ERROR",
                                      "message": "%s: %s" % (type(exc).__name__, exc)})
            except Exception as exc:  # noqa: BLE001 — 扫描阶段异常不退出循环
                self._note("命令执行循环异常：%s: %s" % (type(exc).__name__, exc))
            if once:
                break
            stop_event.wait(0.05 if progressed else self.poll_sec)
        return handled
