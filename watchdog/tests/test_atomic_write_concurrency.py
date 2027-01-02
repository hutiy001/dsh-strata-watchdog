# -*- coding: utf-8 -*-
"""阶段 G 测试：全仓库原子写落点的并发回归（Windows WinError 5 独占冲突）。

背景
----
Windows 上两个线程并发对**同一目标路径**执行 `os.replace(tmp, path)` 时，
落败方会抛 `PermissionError: [WinError 5] 拒绝访问`（目标文件正被另一个
replace 独占）。实测：单线程 3000 次零失败；双线程 300 轮命中 146 次。
这是文件系统的既有行为，不是调用方的逻辑错误。

修复口径
--------
所有「临时文件 → fsync → 原子切换」的写路径统一走基础设施层共享原语
`watchdog.infrastructure.persistence.replace_with_retry()`：对
`PermissionError` 做有限次退避重试，重试耗尽**原样抛出**（不吞错）。
临时文件名一律带 pid + 线程 ident，避免两线程写同一个 tmp 文件互相截断。

本文件对**每一个修过的写入点**各写一个并发回归用例：
N 个线程（2~4 个）同时写**同一个目标路径**，断言

1. 不抛任何异常；
2. 最终文件内容合法（能被 `json.load` / 整数解析）。

另有一组「修复前会失败」的确定性证据：把 `os.replace` 换成「前 N 次抛
PermissionError」的替身 —— 修复前的单次 `os.replace` 调用必然抛错，
修复后的写路径靠退避重试把错误吸收掉（对照 `PreFixVsPostFixTest`）。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.compatibility import v1_state  # noqa: E402
from watchdog.context import archive as archive_mod  # noqa: E402
from watchdog.context import manifest as manifest_mod  # noqa: E402
from watchdog.context.archive import ArchiveStore  # noqa: E402
from watchdog.context.blocks import BlockFolder  # noqa: E402
from watchdog.context.engine import ContextEngine  # noqa: E402
from watchdog.context.recall import RecallService  # noqa: E402
from watchdog.control.admin_api import ensure_admin_token  # noqa: E402
from watchdog.control.commands import CommandDispatcher  # noqa: E402
from watchdog.infrastructure import config as config_mod  # noqa: E402
from watchdog.infrastructure.persistence import replace_with_retry, unique_tmp_path  # noqa: E402
from watchdog.lifecycle.fsm import LifecycleMachine  # noqa: E402
from watchdog.lifecycle.process import ProcessManager  # noqa: E402
from watchdog.proxy.inference_lease import (  # noqa: E402
    SOURCE_USER,
    STATE_ACTIVE,
    InferenceLease,
    InferenceLeaseManager,
)


# --------------------------------------------------------------- 夹具

class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wd-atomic-")
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()


def _run_concurrent(writer, *, threads=3, rounds=25, timeout=60.0):
    """并发跑 `writer(idx)`，返回错误列表（空 = 全绿）。"""
    errors = []
    barrier = threading.Barrier(threads)

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=15)
            for _ in range(rounds):
                try:
                    writer(idx)
                except BaseException as exc:  # noqa: BLE001
                    errors.append((idx, type(exc).__name__, str(exc)[:200]))
        except BaseException as exc:  # noqa: BLE001
            errors.append((idx, type(exc).__name__, str(exc)[:200]))

    threads_list = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for t in threads_list:
        t.start()
    for t in threads_list:
        t.join(timeout)
    for t in threads_list:
        if t.is_alive():
            errors.append((-1, "Timeout", "线程未在 %.0fs 内结束" % timeout))
    return errors


def _read_json(path: str):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _minimal_config() -> dict:
    """一份最小但合法的 V2 配置（供 config 写路径使用）。"""
    return {
        "schema_version": config_mod.SCHEMA_VERSION,
        "models": {"default": "m1", "m1": {"ctx_size": 131072}},
        "proxy": {
            "listen_host": "127.0.0.1",
            "auto_compact": {"trigger_ratio": 0.9},
        },
    }


class _FlakyReplace:
    """把 `os.replace` 换成「前 fail_times 次抛 PermissionError」的替身。

    模拟 Windows 的独占冲突（WinError 5）：目标文件正被另一个 replace 独占时，
    落败方拿到的就是这个错。
    """

    def __init__(self, fail_times: int):
        self.fail_times = int(fail_times)
        self.calls = 0
        self._real = os.replace

    def __enter__(self):
        flaky = self

        def _replace(src, dst, *args, **kwargs):
            flaky.calls += 1
            if flaky.calls <= flaky.fail_times:
                raise PermissionError(5, "拒绝访问", str(dst))
            return flaky._real(src, dst, *args, **kwargs)

        self._patched = _replace
        os.replace = _replace
        return self

    def __exit__(self, *exc):
        os.replace = self._real
        return False


# ============================================================ 共享原语本身

class ReplaceWithRetryTest(_TempDirCase):
    """`replace_with_retry()` 的语义锁定。"""

    def test_retries_permission_error_then_succeeds(self):
        src = os.path.join(self.tmp, "src.bin")
        dst = os.path.join(self.tmp, "dst.bin")
        with open(src, "wb") as handle:
            handle.write(b"payload")
        with _FlakyReplace(3) as flaky:
            replace_with_retry(src, dst)
        self.assertGreaterEqual(flaky.calls, 4)
        with open(dst, "rb") as handle:
            self.assertEqual(handle.read(), b"payload")

    def test_exhausted_attempts_raise_original_error(self):
        """重试耗尽 → 原样抛出 PermissionError（**不吞错**）。"""
        src = os.path.join(self.tmp, "src2.bin")
        dst = os.path.join(self.tmp, "dst2.bin")
        with open(src, "wb") as handle:
            handle.write(b"x")
        with _FlakyReplace(99) as flaky:
            with self.assertRaises(PermissionError):
                replace_with_retry(src, dst, attempts=3, backoff_sec=0.0)
        self.assertEqual(flaky.calls, 3)

    def test_other_oserror_is_not_retried(self):
        """磁盘满 / 只读等非 PermissionError → 立即上抛，不做无谓等待。"""
        src = os.path.join(self.tmp, "src3.bin")
        dst = os.path.join(self.tmp, "dst3.bin")
        with open(src, "wb") as handle:
            handle.write(b"x")
        real = os.replace
        calls = {"n": 0}

        def _boom(s, d, *a, **kw):
            calls["n"] += 1
            raise OSError(28, "模拟磁盘故障")

        os.replace = _boom
        try:
            with self.assertRaises(OSError):
                replace_with_retry(src, dst)
        finally:
            os.replace = real
        self.assertEqual(calls["n"], 1)

    def test_unique_tmp_path_is_thread_unique(self):
        """临时文件名带 pid + 进程级序号 ⇒ 同进程内不同线程不共用 tmp。"""
        seen = []

        def _collect() -> None:
            seen.append(unique_tmp_path(os.path.join(self.tmp, "target.json")))

        threads = [threading.Thread(target=_collect) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(seen), 8)
        self.assertEqual(len(set(seen)), 8, "临时文件路径必须线程唯一：%r" % (seen,))
        self.assertTrue(all(".tmp-" in p for p in seen))

    def test_unique_tmp_path_never_reuses_a_sequence(self):
        """序号**永不复用**——线程 ident 会，但本原语的序号不会。

        背景（2027-01-02 实测）：CPython 的 ``threading.get_ident()`` 返回的是
        **可复用**的线程 id：线程退出后该 id 会被后续新线程重新分配。实测连续
        创建 8 个线程时只有 2 个不同 ident，两个存活线程因此共用同一个临时
        文件名 → 互相截断（正是本原语要防的故障）。

        本用例锁死替代方案：进程级单调递增计数器 + 锁 ⇒ 序号单调、永不复用。
        """
        base = os.path.join(self.tmp, "target.json")
        first = unique_tmp_path(base)
        second = unique_tmp_path(base)
        self.assertNotEqual(first, second, "同一目标连续两次取临时名必须不同")

        def _seq_of(path: str) -> int:
            # 命名约定：<目标>.tmp-<pid>-<序号>
            return int(path.rsplit("-", 1)[-1])

        self.assertEqual(_seq_of(second), _seq_of(first) + 1,
                        "序号必须单调递增且相差 1")

    def test_unique_tmp_path_collision_across_thread_churn(self):
        """线程生死churn 之后仍不能撞名（ident 复用场景的回归锁）。"""
        base = os.path.join(self.tmp, "target.json")
        # 先制造大量线程生死（CPython 会回收并复用 ident）
        def _churn() -> None:
            unique_tmp_path(base)

        for _ in range(20):
            t = threading.Thread(target=_churn)
            t.start()
            t.join(10)

        # 然后并发取名，全部必须唯一
        seen = []
        lock = threading.Lock()

        def _collect() -> None:
            p = unique_tmp_path(base)
            with lock:
                seen.append(p)

        threads = [threading.Thread(target=_collect) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(seen), 16)
        self.assertEqual(len(set(seen)), 16,
                         "线程生死 churn 后临时名仍必须唯一：%r" % (seen,))

# ============================================================ 各写入点并发回归

class ManifestAtomicWriteTest(_TempDirCase):
    """watchdog/context/manifest.py — `_atomic_write_json`（Manifest 对象 + current 指针）。"""

    def test_atomic_write_json_concurrent_same_path(self):
        path = os.path.join(self.tmp, "current.json")

        def writer(idx: int) -> None:
            manifest_mod._atomic_write_json(path, {"writer": idx, "revision": idx},
                                            fsync=False)

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发原子写不应抛错：%r" % (errors,))
        data = _read_json(path)
        self.assertIn("writer", data)

    def test_manifest_store_commit_pointer_survives_concurrent(self):
        """ManifestStore 的 current 指针切换（同一会话并发提交）。"""
        store = manifest_mod.ManifestStore(os.path.join(self.tmp, "manifests"))
        session = "sess-1"

        def writer(idx: int) -> None:
            manifest_mod._atomic_write_json(store.current_path(session),
                                            {"manifest": "m-%d.json" % idx}, fsync=False)

        errors = _run_concurrent(writer, threads=3, rounds=20)
        self.assertEqual(errors, [], "current 指针并发切换不应抛错：%r" % (errors,))
        self.assertIn("manifest", _read_json(store.current_path(session)))


class ArchiveAtomicWriteTest(_TempDirCase):
    """watchdog/context/archive.py — `_atomic_write_bytes`（不可变归档对象）。"""

    def test_atomic_write_bytes_concurrent_same_path(self):
        path = os.path.join(self.tmp, "archive.json")

        def writer(idx: int) -> None:
            archive_mod._atomic_write_bytes(path, json.dumps({"i": idx}).encode("utf-8"),
                                            fsync=False)

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发归档写不应抛错：%r" % (errors,))
        self.assertIn("i", _read_json(path))

    def test_archive_store_object_write_concurrent(self):
        store = ArchiveStore(os.path.join(self.tmp, "archive"), fsync=False)
        path = store.object_path("sess", "obj-1")

        def writer(idx: int) -> None:
            archive_mod._atomic_write_bytes(path, json.dumps({"i": idx}).encode("utf-8"),
                                            fsync=False)

        errors = _run_concurrent(writer, threads=3, rounds=20)
        self.assertEqual(errors, [], "并发归档对象写不应抛错：%r" % (errors,))
        self.assertIn("i", _read_json(path))


class BlocksAtomicWriteTest(_TempDirCase):
    """watchdog/context/blocks.py — `BlockFolder._save`（块链状态）。"""

    def test_block_folder_save_concurrent_same_path(self):
        folder = BlockFolder(os.path.join(self.tmp, "blocks"),
                             summarize_fn=lambda text: {"summary": text})

        def writer(idx: int) -> None:
            folder._save("sess-1", {"v": 2, "chains": {"c-%d" % idx: {"ts": idx}}})

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发块链写不应抛错：%r" % (errors,))
        data = _read_json(folder._chain_path("sess-1"))
        self.assertIn("chains", data)


class EngineProtectArchivesTest(_TempDirCase):
    """watchdog/context/engine.py — `protect_archives`（保护清单落盘）。"""

    def test_protect_archives_concurrent_same_path(self):
        engine = ContextEngine(os.path.join(self.tmp, "ctx"))

        def writer(idx: int) -> None:
            engine.protect_archives("sess-1", ["arc-%d" % idx])

        errors = _run_concurrent(writer, threads=3, rounds=20)
        self.assertEqual(errors, [], "并发保护清单写不应抛错：%r" % (errors,))
        data = _read_json(engine._protection_path("sess-1"))
        self.assertIn("archives", data)


class RecallLedgerTest(_TempDirCase):
    """watchdog/context/recall.py — `RecallService._ledger_save`（召回账本）。"""

    def test_recall_ledger_save_concurrent_same_path(self):
        store = ArchiveStore(os.path.join(self.tmp, "archive"), fsync=False)
        ledger_path = os.path.join(self.tmp, "recall", "ledger.json")
        recall = RecallService(store, ledger_path)

        def writer(idx: int) -> None:
            recall._ledger_save({"hits": [{"i": idx}]})

        errors = _run_concurrent(writer, threads=3, rounds=20)
        self.assertEqual(errors, [], "并发召回账本写不应抛错：%r" % (errors,))
        self.assertIn("hits", _read_json(ledger_path))


class CommandsAtomicWriteTest(_TempDirCase):
    """watchdog/control/commands.py — `CommandDispatcher._atomic_write`（命令记录）。"""

    def test_command_record_concurrent_same_path(self):
        disp = CommandDispatcher(os.path.join(self.tmp, "commands"))
        path = disp._path(1, "req-1")

        def writer(idx: int) -> None:
            disp._atomic_write(path, {"sequence": 1, "request_id": "req-1",
                                      "status": "ACCEPTED", "writer": idx})

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发命令记录写不应抛错：%r" % (errors,))
        data = _read_json(path)
        self.assertEqual(data["request_id"], "req-1")

    def test_transition_concurrent_same_record(self):
        """状态流转（`_transition`）并发写同一条记录 —— 队列侧最热路径。"""
        disp = CommandDispatcher(os.path.join(self.tmp, "commands"))
        rec = disp.submit("model.load", "m1")
        path = disp._path_of(rec)

        def writer(idx: int) -> None:
            disp._transition(dict(rec), "RUNNING", extra={"writer": idx})

        errors = _run_concurrent(writer, threads=3, rounds=15)
        self.assertEqual(errors, [], "并发状态流转写不应抛错：%r" % (errors,))
        self.assertEqual(_read_json(path)["request_id"], rec["request_id"])

    def test_tmp_residue_is_filtered_out(self):
        """临时文件残骸不得被当成命令记录（`.tmp-<pid>-<ident>` 会被过滤）。"""
        disp = CommandDispatcher(os.path.join(self.tmp, "commands"))
        disp.submit("model.load", "m1")
        junk = os.path.join(disp.dir, "00000009-req-x.json.tmp-1-2")
        with open(junk, "w", encoding="utf-8") as handle:
            handle.write("{}")
        names = [os.path.basename(p) for p in disp._iter_files()]
        self.assertNotIn(os.path.basename(junk), names)
        self.assertTrue(all(".tmp" not in n for n in names))


class AdminTokenTest(_TempDirCase):
    """watchdog/control/admin_api.py — `ensure_admin_token`（管理面令牌）。"""

    def test_concurrent_first_boot_returns_same_token(self):
        """并发首启：所有调用方拿到的必须是**同一个** token（且与磁盘一致）。"""
        path = os.path.join(self.tmp, "runtime", "admin.token")
        tokens = []
        errors = []
        barrier = threading.Barrier(4)

        def worker() -> None:
            try:
                barrier.wait(timeout=15)
                tokens.append(ensure_admin_token(path))
            except BaseException as exc:  # noqa: BLE001
                errors.append((type(exc).__name__, str(exc)[:200]))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [], "并发首启不应抛错：%r" % (errors,))
        self.assertEqual(len(tokens), 4)
        self.assertEqual(len(set(tokens)), 1, "并发首启必须返回同一个 token：%r" % (tokens,))
        with open(path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), tokens[0])

    def test_token_file_mode_stays_private(self):
        path = os.path.join(self.tmp, "runtime", "admin.token")
        tok = ensure_admin_token(path)
        self.assertRegex(tok, r"^[0-9a-f]{64}$")
        self.assertEqual(ensure_admin_token(path), tok)


class InferenceLeaseWriteTest(_TempDirCase):
    """watchdog/proxy/inference_lease.py — `InferenceLeaseManager._write`（租约文件）。"""

    def test_lease_file_concurrent_same_path(self):
        mgr = InferenceLeaseManager(os.path.join(self.tmp, "leases"))
        lease = InferenceLease(
            lease_id="lease-1", request_id="req-1", model_key="m1",
            model_instance="inst-1", source_class=SOURCE_USER,
            started_at=1000.0, last_activity=1000.0, state=STATE_ACTIVE,
        )

        def writer(idx: int) -> None:
            mgr._write(lease)

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发租约写不应抛错：%r" % (errors,))
        data = _read_json(mgr._path("lease-1"))
        self.assertEqual(data["lease_id"], "lease-1")


class LifecycleSnapshotTest(_TempDirCase):
    """watchdog/lifecycle/fsm.py — `LifecycleMachine._write`（状态快照）。"""

    def test_state_snapshot_concurrent_same_path(self):
        path = os.path.join(self.tmp, "runtime", "lifecycle.json")
        machine = LifecycleMachine(instance_id="lc-test", state_path=path)

        def writer(idx: int) -> None:
            machine._write()

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发状态快照写不应抛错：%r" % (errors,))
        data = _read_json(path)
        self.assertIn("server", data)
        self.assertIn("model", data)

    def test_snapshot_readable_after_concurrent_writes(self):
        """并发写之后快照仍能被状态机自己读回（不能写出半截 JSON）。"""
        path = os.path.join(self.tmp, "runtime", "lifecycle.json")
        machine = LifecycleMachine(instance_id="lc-test", state_path=path)

        def writer(idx: int) -> None:
            machine._write()

        _run_concurrent(writer, threads=4, rounds=30)
        reloaded = LifecycleMachine(instance_id="lc-test2", state_path=path)
        self.assertEqual(reloaded.server.state, machine.server.state)
        self.assertEqual(reloaded.model.state, machine.model.state)


class AdoptRecordTest(_TempDirCase):
    """watchdog/lifecycle/process.py — `ProcessManager._write_adopt`（收养记录）。"""

    def test_adopt_record_concurrent_same_path(self):
        runtime_dir = os.path.join(self.tmp, "runtime")
        mgr = ProcessManager(runtime_dir, job_name="job-test", instance_id="pm-test")

        def writer(idx: int) -> None:
            mgr._write_adopt()

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发收养记录写不应抛错：%r" % (errors,))
        data = _read_json(mgr.adopt_path)
        self.assertIn("writer_instance_id", data)
        self.assertIn("members", data)


class ConfigAtomicWriteTest(_TempDirCase):
    """watchdog/infrastructure/config.py — `save_config_atomic_report`（配置落盘）。"""

    def test_config_atomic_write_concurrent_same_path(self):
        path = os.path.join(self.tmp, "config.json")

        def writer(idx: int) -> None:
            cfg = _minimal_config()
            cfg["proxy"]["auto_compact"]["trigger_ratio"] = 0.5 + (idx % 5) * 0.01
            config_mod.save_config_atomic_report(path, cfg, fsync=False)

        errors = _run_concurrent(writer, threads=3, rounds=15)
        self.assertEqual(errors, [], "并发配置写不应抛错：%r" % (errors,))
        data = _read_json(path)
        self.assertEqual(data["schema_version"], config_mod.SCHEMA_VERSION)

    def test_dir_fsync_semantics_preserved(self):
        """复用共享原语后，父目录 fsync 的降级语义不变。"""
        path = os.path.join(self.tmp, "config.json")
        report = config_mod.save_config_atomic_report(path, _minimal_config())
        self.assertIn("dir_fsync_ok", report)
        self.assertTrue(report["digest"])


class V1HeartbeatTest(_TempDirCase):
    """watchdog/compatibility/v1_state.py — `write_v1_heartbeat`（V1 17 键心跳）。"""

    def test_heartbeat_concurrent_same_path(self):
        path = os.path.join(self.tmp, "runtime", "heartbeat.json")

        def writer(idx: int) -> None:
            v1_state.write_v1_heartbeat(path, {"running": True, "healthy": True},
                                        clock=lambda: 1000.0 + idx)

        errors = _run_concurrent(writer, threads=4, rounds=25)
        self.assertEqual(errors, [], "并发心跳写不应抛错：%r" % (errors,))
        data = _read_json(path)
        self.assertEqual(tuple(data.keys()), v1_state.V1_HEARTBEAT_KEYS)

    def test_no_tmp_residue(self):
        path = os.path.join(self.tmp, "runtime", "heartbeat.json")
        v1_state.write_v1_heartbeat(path, {"running": True})
        leftovers = [n for n in os.listdir(os.path.dirname(path)) if ".tmp" in n]
        self.assertEqual(leftovers, [])


class ScriptsAtomicWriteTest(_TempDirCase):
    """watchdog/scripts/*.py — V1 部署载荷的本地退避封装（散文件部署，不能跨包 import）。"""

    def test_watchdog_service_dump_json_concurrent(self):
        from watchdog.scripts import watchdog_service as ws

        path = os.path.join(self.tmp, "request.json")

        def writer(idx: int) -> None:
            ws.dump_json(pathlib.Path(path), {"i": idx})

        errors = _run_concurrent(writer, threads=4, rounds=20)
        self.assertEqual(errors, [], "并发 dump_json 不应抛错：%r" % (errors,))
        self.assertIn("i", _read_json(path))

    def test_strata_lifecycle_dump_json_concurrent(self):
        from watchdog.scripts import strata_lifecycle as sl

        path = os.path.join(self.tmp, "request.json")

        def writer(idx: int) -> None:
            sl.dump_json(pathlib.Path(path), {"i": idx})

        errors = _run_concurrent(writer, threads=4, rounds=20)
        self.assertEqual(errors, [], "并发 dump_json 不应抛错：%r" % (errors,))
        self.assertIn("i", _read_json(path))

    def test_local_replace_with_retry_absorbs_permission_error(self):
        """部署载荷里的本地退避封装与共享原语同语义。"""
        from watchdog.scripts import strata_lifecycle as sl

        src = os.path.join(self.tmp, "src.txt")
        dst = os.path.join(self.tmp, "dst.txt")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write("42")
        with _FlakyReplace(3):
            sl._replace_with_retry(pathlib.Path(src), pathlib.Path(dst))
        with open(dst, "r", encoding="utf-8") as handle:
            self.assertEqual(int(handle.read().strip()), 42)


# ============================================================ 修复前 vs 修复后

class PreFixVsPostFixTest(_TempDirCase):
    """确定性证据：修复前（单次 `os.replace`）必然失败，修复后靠退避重试吸收。

    手法：把 `os.replace` 换成「前 N 次抛 PermissionError」的替身，模拟 Windows
    的独占冲突（WinError 5）。同一个替身下：

    - **修复前**的行为（裸 `os.replace` 一次）→ 抛 `PermissionError`；
    - **修复后**的行为（走 `replace_with_retry` 的写路径）→ 不抛错、文件内容合法。
    """

    def test_bare_replace_fails_while_fixed_write_path_survives(self):
        path = os.path.join(self.tmp, "current.json")

        # 修复前：一次裸 os.replace —— 独占冲突直接冒泡给调用方。
        src = os.path.join(self.tmp, "pre.tmp")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write("{}")
        with _FlakyReplace(1):
            with self.assertRaises(PermissionError):
                os.replace(src, path)

        # 修复后：同一冲突下走共享原语 —— 重试吸收，内容合法。
        with _FlakyReplace(1):
            manifest_mod._atomic_write_json(path, {"ok": True}, fsync=False)
        self.assertEqual(_read_json(path), {"ok": True})

    def test_fixed_write_paths_all_survive_simulated_conflict(self):
        """把所有修过的写入点放在同一个「前 2 次抛 PermissionError」的替身下跑一遍。"""
        manifest_path = os.path.join(self.tmp, "current.json")
        archive_path = os.path.join(self.tmp, "archive.json")
        cmd_dir = os.path.join(self.tmp, "commands")
        lease_dir = os.path.join(self.tmp, "leases")
        state_path = os.path.join(self.tmp, "runtime", "lifecycle.json")
        adopt_dir = os.path.join(self.tmp, "runtime")
        config_path = os.path.join(self.tmp, "config.json")
        heartbeat_path = os.path.join(self.tmp, "runtime", "heartbeat.json")

        disp = CommandDispatcher(cmd_dir)
        mgr = InferenceLeaseManager(lease_dir)
        machine = LifecycleMachine(instance_id="lc", state_path=state_path)
        proc = ProcessManager(adopt_dir, job_name="j", instance_id="pm")
        lease = InferenceLease(lease_id="l1", request_id="r1", model_key="m1",
                               model_instance="i1", source_class=SOURCE_USER,
                               started_at=1.0, last_activity=1.0, state=STATE_ACTIVE)

        with _FlakyReplace(2):
            manifest_mod._atomic_write_json(manifest_path, {"a": 1}, fsync=False)
            archive_mod._atomic_write_bytes(archive_path, b'{"b": 2}', fsync=False)
            disp._atomic_write(disp._path(1, "r1"), {"sequence": 1, "request_id": "r1"})
            mgr._write(lease)
            machine._write()
            proc._write_adopt()
            config_mod.save_config_atomic_report(config_path, _minimal_config(), fsync=False)
            v1_state.write_v1_heartbeat(heartbeat_path, {"running": True})

        self.assertEqual(_read_json(manifest_path), {"a": 1})
        self.assertEqual(_read_json(archive_path), {"b": 2})
        self.assertEqual(_read_json(disp._path(1, "r1"))["request_id"], "r1")
        self.assertEqual(_read_json(mgr._path("l1"))["lease_id"], "l1")
        self.assertIn("server", _read_json(state_path))
        self.assertIn("members", _read_json(proc.adopt_path))
        self.assertEqual(_read_json(config_path)["schema_version"], config_mod.SCHEMA_VERSION)
        self.assertEqual(tuple(_read_json(heartbeat_path).keys()), v1_state.V1_HEARTBEAT_KEYS)


if __name__ == "__main__":
    unittest.main()
