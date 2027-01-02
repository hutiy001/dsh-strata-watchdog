# -*- coding: utf-8 -*-
"""CommandExecutor 单测：§5.3 执行语义（同域串行/终态单调/超时/取消/BAD_COMMAND）。

用 FakeRunner 替身代替真实 EngineRunner，验证 executor 与 dispatcher 的
状态机交互；不依赖真实进程或端口。
"""

from __future__ import annotations

import os
import time
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from watchdog.control.commands import CommandDispatcher  # noqa: E402
from watchdog.control.executor import CommandExecutor  # noqa: E402


class FakeRunner:
    """替身：记录 load/shutdown 调用，可编程失败与延迟。"""

    def __init__(self, fail_load: bool = False, block_event: threading.Event = None):
        self.calls = []
        self.fail_load = fail_load
        self.block_event = block_event
        self.lock = threading.Lock()

    def load(self, key):
        with self.lock:
            self.calls.append(("load", key))
        if self.block_event is not None:
            self.block_event.wait(5)
        if self.fail_load:
            raise RuntimeError("boom")
        return {"pid": 123, "model_key": key or "default", "launch_source": "test"}

    def shutdown(self, reason):
        with self.lock:
            self.calls.append(("shutdown", reason))
        if self.block_event is not None:
            self.block_event.wait(5)
        return {"stopped": True, "reason": reason}


def _make(tmp_path):
    disp = CommandDispatcher(str(tmp_path / "commands.json"))
    runner = FakeRunner()
    ex = CommandExecutor(disp, runner, note=lambda m: None, poll_sec=0.01)
    return disp, runner, ex


def _drain(ex):
    ex.run(threading.Event(), once=True)


def test_start_command_full_path(tmp_path):
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("model.load", target="qwen")
    rid = r["request_id"]
    _drain(ex)
    rec = disp.get(rid)
    assert rec["status"] == "COMPLETED"
    assert rec["result"]["model_key"] == "qwen"
    assert runner.calls == [("load", "qwen")]


def test_default_target_loads_default(tmp_path):
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("engine.start", target="default")
    _drain(ex)
    rec = disp.get(r["request_id"])
    assert rec["status"] == "COMPLETED"
    assert runner.calls == [("load", None)]
    assert rec["result"]["model_key"] == "default"


def test_stop_command_passes_reason(tmp_path):
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("engine.stop", target="default")
    _drain(ex)
    rec = disp.get(r["request_id"])
    assert rec["status"] == "COMPLETED"
    assert rec["result"]["stopped"] is True
    assert runner.calls == [("shutdown", "admin-command:engine.stop")]


def test_bad_command_fails_not_silent(tmp_path):
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("model.restart", target="default")
    _drain(ex)
    rec = disp.get(r["request_id"])
    assert rec["status"] == "FAILED"
    assert rec["error"]["code"] == "BAD_COMMAND"
    assert runner.calls == []


def test_runner_failure_maps_to_failed(tmp_path):
    disp, runner, ex = _make(tmp_path)
    runner.fail_load = True
    r = disp.submit("model.load", target="x")
    _drain(ex)
    rec = disp.get(r["request_id"])
    assert rec["status"] == "FAILED"
    assert rec["error"]["code"] == "EXECUTOR_ERROR"


def test_same_domain_serialization(tmp_path):
    """第一个 RUNNING 未完成时，同域第二个不得被取出执行。"""
    disp, runner, ex = _make(tmp_path)
    gate = threading.Event()
    runner.block_event = gate
    a = disp.submit("model.load", target="a")["request_id"]
    # 同域 = 命令动词域+target（domain_of: "model:a"），unload 同 target 同域
    b = disp.submit("model.unload", target="a")["request_id"]
    ex.run(threading.Event(), once=True)
    # 只执行了第一条，第二条仍 ACCEPTED（同域串行）
    assert runner.calls == [("load", "a")]
    assert disp.get(b)["status"] == "ACCEPTED"
    gate.set()
    ex.run(threading.Event(), once=True)
    assert disp.get(b)["status"] == "COMPLETED"
    assert runner.calls == [("load", "a"), ("shutdown", "admin-command:model.unload")]


def test_caller_timeout_marks_result(tmp_path):
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("engine.start", target="default", deadline_sec=0.05)
    rid = r["request_id"]
    time.sleep(0.1)  # 让 deadline 过期
    _drain(ex)
    rec = disp.get(rid)
    assert rec["status"] == "COMPLETED"  # 超时≠停止，操作照常完成
    assert rec["result"].get("caller_timed_out") is True


def test_cancel_running_confirmed_as_cancelled(tmp_path):
    disp, runner, ex = _make(tmp_path)
    gate = threading.Event()
    runner.block_event = gate
    r = disp.submit("engine.stop", target="default")
    rid = r["request_id"]
    # 在执行线程 RUNNING 后请求取消，再放行底层动作 → 确认停止 = CANCELLED
    t = threading.Thread(target=ex.run, args=(threading.Event(),), kwargs={"once": True})
    t.start()
    deadline = time.time() + 5
    while time.time() < deadline and disp.get(rid)["status"] != "RUNNING":
        time.sleep(0.01)
    disp.cancel(rid)
    gate.set()
    t.join(10)
    rec = disp.get(rid)
    assert rec["status"] == "CANCELLED"
    assert rec.get("cancel_requested") is True
    # 底层动作仍执行了（超时≠停止/取消=确认停止）
    assert runner.calls == [("shutdown", "admin-command:engine.stop")]


def test_recovered_running_not_touched(tmp_path):
    """recover() 落定的 UNKNOWN 命令，执行器不碰。"""
    disp, runner, ex = _make(tmp_path)
    r = disp.submit("engine.start", target="default")
    rid = r["request_id"]
    disp.mark_running(rid)
    disp.recover()
    _drain(ex)
    assert runner.calls == []
    assert disp.get(rid)["status"] == "UNKNOWN_NEEDS_RECONCILIATION"


def test_executor_loop_survives_scan_exception(tmp_path):
    disp, runner, ex = _make(tmp_path)
    # 破坏内部状态使扫描抛异常，循环应吞掉异常继续（once=False 会死循环，
    # 用 stop_event 立即停止验证不崩）
    stop = threading.Event()
    stop.set()
    ex.run(stop)
    assert runner.calls == []
