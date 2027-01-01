"""基础设施层测试（规范 §14 / §15：配置、持久化、事件日志、诊断、可观测）。

覆盖要点：
  - 配置：V1 兼容读（warning）、未来版本拒绝、越界 trigger_ratio 拒绝、
    listen_host=0.0.0.0 只告警不改写、未知字段保留；
  - 迁移：只增不改名不删、保留未知字段、不就地修改入参；
  - 原子落盘：写后再读内容一致、临时文件失败不破坏原文件；
  - 事件日志：级别过滤、敏感字段脱敏、轮转、保留天数清理、统计；
  - 诊断：字段齐全、脱敏、合并冲突记录；
  - 指标：increment / observe / percentile；
  - 容量保护：空间不足时报 ok=False 且**不删除任何文件**。
"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from watchdog.infrastructure import (  # noqa: E402
    ConfigError,
    ConfigSnapshot,
    Diagnostics,
    EventLog,
    MetricsRegistry,
    atomic_write_json,
    atomic_write_text,
    capacity_guard,
    ensure_dir,
    file_digest,
    free_bytes,
    load_config,
    merge_diagnostics,
    migrate_v1_config,
    read_json,
    read_json_or,
    read_json_safe,
    save_config_atomic,
    save_config_atomic_report,
    validate_config,
)
from watchdog.infrastructure.config import SCHEMA_VERSION  # noqa: E402


# --------------------------------------------------------------- 夹具

def base_config(**overrides):
    """一份最小但合法的 V2 配置。"""
    raw = {
        "schema_version": SCHEMA_VERSION,
        "models": {
            "default": "m1",
            "m1": {"ctx_size": 131072},
        },
        "proxy": {
            "listen_host": "127.0.0.1",
            "auto_compact": {"trigger_ratio": 0.9},
        },
    }
    raw.update(overrides)
    return raw


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2)
    return path


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()


# --------------------------------------------------------------- config

class ConfigValidationTest(TempDirCase):
    def test_v1_file_without_schema_version_loads_with_warning(self):
        """V1 文件没有 schema_version → 成功 + warning（兼容读，不报错）。"""
        raw = base_config()
        raw.pop("schema_version")
        path = write_json(os.path.join(self.tmp, "config.json"), raw)

        snapshot = load_config(path)
        self.assertIsInstance(snapshot, ConfigSnapshot)
        self.assertEqual(snapshot.schema_version, 1)
        self.assertTrue(any("schema_version" in w for w in snapshot.warnings))
        self.assertEqual(snapshot.errors, ())

    def test_future_schema_version_rejected(self):
        """schema_version 过大 → ConfigError（未来版本不得静默采用）。"""
        raw = base_config(schema_version=SCHEMA_VERSION + 1)
        path = write_json(os.path.join(self.tmp, "config.json"), raw)

        with self.assertRaises(ConfigError) as ctx:
            load_config(path)
        self.assertTrue(ctx.exception.errors)

    def test_trigger_ratio_out_of_range_rejected(self):
        """trigger_ratio 越界 → ConfigError（会破坏压缩行为）。"""
        for bad in (0.05, 1.5):
            raw = base_config()
            raw["proxy"]["auto_compact"]["trigger_ratio"] = bad
            path = write_json(os.path.join(self.tmp, "config.json"), raw)
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_missing_models_default_rejected(self):
        """缺 models.default → ConfigError。"""
        raw = base_config()
        raw["models"] = {"m1": {"ctx_size": 131072}}
        path = write_json(os.path.join(self.tmp, "config.json"), raw)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_non_positive_ctx_size_rejected(self):
        """models.<key>.ctx_size 非正整数 → ConfigError。"""
        raw = base_config()
        raw["models"]["m1"]["ctx_size"] = 0
        path = write_json(os.path.join(self.tmp, "config.json"), raw)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_public_listen_host_only_warns_and_is_not_rewritten(self):
        """listen_host=0.0.0.0 → 只 warning，**不得改写配置**。"""
        raw = base_config()
        raw["proxy"]["listen_host"] = "0.0.0.0"
        path = write_json(os.path.join(self.tmp, "config.json"), raw)

        snapshot = load_config(path)
        self.assertTrue(any("listen_host" in w for w in snapshot.warnings))
        self.assertEqual(snapshot.get("proxy.listen_host"), "0.0.0.0")

        with open(path, "r", encoding="utf-8") as handle:
            on_disk = json.load(handle)
        self.assertEqual(on_disk["proxy"]["listen_host"], "0.0.0.0")

    def test_unknown_fields_reported_not_dropped(self):
        """未知字段（顶层 + 二级）→ 记入 unknown_fields 并 warning，不丢弃。"""
        raw = base_config()
        raw["foo"] = 1
        raw["proxy"]["brand_new"] = "x"
        path = write_json(os.path.join(self.tmp, "config.json"), raw)

        snapshot = load_config(path)
        self.assertIn("foo", snapshot.unknown_fields)
        self.assertIn("proxy.brand_new", snapshot.unknown_fields)
        self.assertTrue(any("foo" in w for w in snapshot.warnings))
        # 未知字段仍在快照里（可被后续迁移保留）
        self.assertEqual(snapshot.get("foo"), 1)
        self.assertEqual(snapshot.get("proxy.brand_new"), "x")

    def test_validate_config_does_not_mutate_input(self):
        """validate_config 是只读的。"""
        raw = base_config()
        raw["foo"] = 1
        before = json.dumps(raw, sort_keys=True)
        validate_config(raw)
        self.assertEqual(json.dumps(raw, sort_keys=True), before)

    def test_broken_json_raises_and_never_returns_defaults(self):
        """JSON 损坏 → ConfigError，不采用任何默认值。"""
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ this is not json ")
        with self.assertRaises(ConfigError) as ctx:
            load_config(path)
        self.assertIn(path, str(ctx.exception))

    def test_missing_file_raises_config_error(self):
        """文件不存在 → ConfigError（不是兜底默认）。"""
        with self.assertRaises(ConfigError):
            load_config(os.path.join(self.tmp, "nope.json"))

    def test_snapshot_raw_is_read_only(self):
        """快照 raw 是只读映射（不可变快照）。"""
        raw = base_config()
        path = write_json(os.path.join(self.tmp, "config.json"), raw)
        snapshot = load_config(path)
        with self.assertRaises(TypeError):
            snapshot.raw["models"] = {}


class ConfigMigrationTest(TempDirCase):
    def test_migration_adds_schema_version_and_keeps_unknown_fields(self):
        """迁移：补 schema_version、保留未知字段（顶层 + 二级）、只增不改名不删。"""
        raw = {
            "models": {"default": "m1", "m1": {"ctx_size": 4096}},
            "proxy": {"listen_host": "127.0.0.1", "brand_new": "keep-me"},
            "top_unknown": {"nested": 1},
        }
        original = json.dumps(raw, sort_keys=True)

        migrated, changes, unknown = migrate_v1_config(raw)

        self.assertEqual(migrated["schema_version"], SCHEMA_VERSION)
        self.assertEqual(migrated["proxy"]["brand_new"], "keep-me")
        self.assertEqual(migrated["top_unknown"], {"nested": 1})
        self.assertIn("top_unknown", unknown)
        self.assertIn("proxy.brand_new", unknown)
        self.assertTrue(changes)
        # 入参未被就地修改
        self.assertEqual(json.dumps(raw, sort_keys=True), original)
        self.assertNotIn("schema_version", raw)

    def test_migration_keeps_existing_values(self):
        """迁移不覆盖既有值（只增）。"""
        raw = base_config()
        raw["proxy"]["auto_compact"]["trigger_ratio"] = 0.75
        migrated, _changes, _unknown = migrate_v1_config(raw)
        self.assertEqual(migrated["proxy"]["auto_compact"]["trigger_ratio"], 0.75)


class ConfigAtomicWriteTest(TempDirCase):
    def test_save_then_load_same_content(self):
        """原子写后再 load_config → 内容一致。"""
        raw = base_config()
        path = os.path.join(self.tmp, "config.json")
        digest = save_config_atomic(path, raw)

        snapshot = load_config(path)
        self.assertEqual(snapshot.get("proxy.auto_compact.trigger_ratio"), 0.9)
        self.assertEqual(snapshot.digest, digest)

    def test_save_accepts_frozen_snapshot_view(self):
        """不可变快照的只读视图也能原子写回（内部先解冻再序列化）。"""
        raw = base_config()
        path = write_json(os.path.join(self.tmp, "config.json"), raw)
        snapshot = load_config(path)

        out = os.path.join(self.tmp, "config2.json")
        digest = save_config_atomic(out, snapshot.raw)
        self.assertEqual(digest, snapshot.digest)
        self.assertEqual(load_config(out).get("models.default"), "m1")

    def test_save_refuses_invalid_config(self):
        """校验不通过时拒绝落盘（损坏配置不写进磁盘）。"""
        path = os.path.join(self.tmp, "config.json")
        bad = base_config()
        bad["proxy"]["auto_compact"]["trigger_ratio"] = 5.0
        with self.assertRaises(ConfigError):
            save_config_atomic(path, bad)
        self.assertFalse(os.path.exists(path))

    def test_write_failure_does_not_damage_original(self):
        """临时文件写入失败 → 原文件保持原样。"""
        path = os.path.join(self.tmp, "config.json")
        raw = base_config()
        save_config_atomic(path, raw)
        with open(path, "rb") as handle:
            original_bytes = handle.read()

        import watchdog.infrastructure.config as cfg_mod

        real_replace = os.replace

        def boom(src, dst, *args, **kwargs):
            raise OSError("模拟磁盘故障")

        os.replace = boom
        try:
            with self.assertRaises(OSError):
                save_config_atomic(path, base_config())
        finally:
            os.replace = real_replace

        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), original_bytes)
        # 临时文件已清理
        leftovers = [n for n in os.listdir(self.tmp) if n.startswith(".tmp-")]
        self.assertEqual(leftovers, [])

    def test_report_flags_dir_fsync_degradation(self):
        """父目录 fsync 失败 → 报告里体现降级（Windows 上常见）。"""
        path = os.path.join(self.tmp, "config.json")
        report = save_config_atomic_report(path, base_config())
        self.assertIn("dir_fsync_ok", report)
        self.assertTrue(report["digest"])


# --------------------------------------------------------------- persistence

class PersistenceTest(TempDirCase):
    def test_atomic_write_json_roundtrip(self):
        path = os.path.join(self.tmp, "sub", "state.json")
        atomic_write_json(path, {"a": 1, "中文": "值"})
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
        self.assertIn("中文", raw)
        self.assertEqual(read_json(path), {"a": 1, "中文": "值"})

    def test_atomic_write_text(self):
        path = os.path.join(self.tmp, "x.txt")
        atomic_write_text(path, "hello")
        with open(path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello")

    def test_read_json_strict_raises_on_broken(self):
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{oops")
        with self.assertRaises(ValueError) as ctx:
            read_json(path)
        self.assertIn(path, str(ctx.exception))

    def test_read_json_or_returns_default_on_broken(self):
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{oops")
        self.assertEqual(read_json_or(path, {"fallback": True}), {"fallback": True})

    def test_read_json_safe_reports_error(self):
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{oops")
        value, error = read_json_safe(path)
        self.assertIsNone(value)
        self.assertTrue(error)

    def test_ensure_dir_and_digest(self):
        target = ensure_dir(os.path.join(self.tmp, "a", "b"))
        self.assertTrue(os.path.isdir(target))
        path = os.path.join(target, "f.bin")
        with open(path, "wb") as handle:
            handle.write(b"abc")
        self.assertEqual(len(file_digest(path)), 64)
        self.assertEqual(file_digest(path), file_digest(path))
        self.assertGreater(free_bytes(target), 0)

    def test_capacity_guard_reports_shortfall_without_deleting(self):
        """空间不足 → ok=False + 缺口报告；**不删除任何文件**。"""
        protected = os.path.join(self.tmp, "state.json")
        atomic_write_json(protected, {"keep": True})
        archive = os.path.join(self.tmp, "archive.json")
        atomic_write_json(archive, {"keep": True})

        before = sorted(os.listdir(self.tmp))

        report = capacity_guard(self.tmp, required_bytes=free_bytes(self.tmp) + (1024 * 1024 * 1024),
                                protect_paths=[protected, archive])

        self.assertFalse(report["ok"])
        self.assertGreater(report["shortfall_bytes"], 0)
        self.assertEqual(sorted(report["protected"]), sorted([protected, archive]))
        self.assertEqual(report["free_bytes"], free_bytes(self.tmp))
        # 关键：一个文件都没删
        self.assertEqual(sorted(os.listdir(self.tmp)), before)
        self.assertTrue(os.path.exists(protected))
        self.assertTrue(os.path.exists(archive))

    def test_capacity_guard_ok_when_enough_space(self):
        report = capacity_guard(self.tmp, required_bytes=1)
        self.assertTrue(report["ok"])
        self.assertEqual(report["shortfall_bytes"], 0)


# --------------------------------------------------------------- event log

class EventLogTest(TempDirCase):
    def test_level_filtering(self):
        """级别低于阈值不落盘（debug 不落盘）。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="info")
        self.assertFalse(log.log("dbg", level="debug", x=1))
        self.assertTrue(log.log("inf", level="info", x=1))
        self.assertTrue(log.log("err", level="error", x=1))
        self.assertEqual(log.stats()["events"], 2)

    def test_sensitive_fields_redacted(self):
        """敏感字段名 → 值替换为 ***（含嵌套）。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug")
        log.log("auth", api_key="sk-abcdef123456", password="pw",
               nested={"access_token": "tok"}, safe="keep")
        events = log.read_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["api_key"], "***")
        self.assertEqual(events[0]["password"], "***")
        self.assertEqual(events[0]["nested"]["access_token"], "***")
        self.assertEqual(events[0]["safe"], "keep")

    def test_rotation_triggered_by_max_bytes(self):
        """超过 max_bytes → 轮转。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug", max_bytes=400, max_total_bytes=10 ** 9)
        for index in range(40):
            log.log("evt-%03d" % index, level="info", payload="x" * 40)

        stats = log.stats()
        self.assertGreater(stats["rotated_files"], 0)
        self.assertGreater(stats["events"], 0)
        # 轮转文件存在
        rotated = [n for n in os.listdir(self.tmp) if n.startswith("events.jsonl.")]
        self.assertTrue(rotated)

    def test_total_bytes_limit_deletes_oldest(self):
        """总量超限 → 删最旧的轮转文件（保留最新的）。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug", max_bytes=300, max_total_bytes=1200)
        for index in range(60):
            log.log("evt-%03d" % index, level="info", payload="y" * 30)

        stats = log.stats()
        self.assertLessEqual(stats["total_bytes"], 1200 + 300)

    def test_retention_days_cleanup(self):
        """超过保留天数的轮转文件被清理。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug", max_bytes=200, max_total_bytes=10 ** 9)
        log.log("a", level="info", payload="z" * 300)
        log.log("b", level="info", payload="z" * 300)

        rotated = [n for n in os.listdir(self.tmp) if n.startswith("events.jsonl.")]
        self.assertTrue(rotated)

        # 把轮转文件的时间戳改老（超保留天数）
        old = time.time() - 40 * 86400
        for name in rotated:
            os.utime(os.path.join(self.tmp, name), (old, old))

        fresh = EventLog(path, level="debug", max_bytes=200, max_total_bytes=10 ** 9,
                         retention_days=14)
        remaining = [n for n in os.listdir(self.tmp) if n.startswith("events.jsonl.")]
        self.assertEqual(remaining, [])

    def test_counts_survive_rotation(self):
        """轮转不清零计数（事件流语义：计数连续，当前文件字节另算）。"""
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug", max_bytes=400, max_total_bytes=10 ** 9)
        for index in range(40):
            log.log("evt-%03d" % index, level="info", payload="x" * 40)

        stats = log.stats()
        self.assertGreater(stats["rotated_files"], 0)
        self.assertEqual(stats["counts"].get("info"), 40)
        self.assertEqual(stats["events"], 40)

    def test_stats_shape(self):
        path = os.path.join(self.tmp, "events.jsonl")
        log = EventLog(path, level="debug")
        log.log("a", level="info")
        log.log("b", level="warning")
        stats = log.stats()
        for key in ("current_bytes", "rotated_files", "total_bytes", "counts"):
            self.assertIn(key, stats)
        self.assertEqual(stats["counts"].get("info"), 1)
        self.assertEqual(stats["counts"].get("warning"), 1)


# --------------------------------------------------------------- diagnostics

class DiagnosticsTest(TempDirCase):
    def test_operation_dict_has_required_fields(self):
        """诊断字典字段齐全（§14 末条）。"""
        diag = Diagnostics("proxy").operation(
            "op-1", revision=7, request_id="req-9", reason="额度不足",
            extra_field="x")
        for key in ("component", "operation_id", "revision", "reason",
                    "request_id", "ts"):
            self.assertIn(key, diag)
        self.assertEqual(diag["component"], "proxy")
        self.assertEqual(diag["operation_id"], "op-1")
        self.assertEqual(diag["revision"], 7)
        self.assertEqual(diag["reason"], "额度不足")
        self.assertEqual(diag["request_id"], "req-9")
        self.assertEqual(diag["extra_field"], "x")

    def test_new_operation_id_unique(self):
        diag = Diagnostics("x")
        ids = {diag.new_operation_id() for _ in range(20)}
        self.assertEqual(len(ids), 20)

    def test_child_component(self):
        diag = Diagnostics("root").child("child")
        self.assertEqual(diag.component, "child")

    def test_redaction(self):
        """脱敏：sk-… / Bearer … / 长十六进制串。"""
        diag = Diagnostics("x")
        text = "key=sk-abcdefghijklmnop token=0123456789abcdef0123456789abcdef " \
               "auth=Bearer abcdef123456"
        out = diag.redact(text)
        self.assertNotIn("abcdefghijklmnop", out)
        self.assertNotIn("0123456789abcdef0123456789abcdef", out)
        self.assertNotIn("abcdef123456", out)
        self.assertIn("***", out)

    def test_operation_redacts_extra_values(self):
        diag = Diagnostics("x")
        out = diag.operation("op", reason="sk-abcdefghijklmnop",
                             note="Bearer abcdef123456")
        self.assertNotIn("abcdefghijklmnop", out["reason"])
        self.assertNotIn("abcdef123456", out["note"])

    def test_merge_records_conflicts(self):
        """合并：后者覆盖前者，冲突记入 conflicts。"""
        merged = merge_diagnostics(
            {"component": "a", "revision": 1},
            {"component": "b", "revision": 2},
        )
        self.assertEqual(merged["component"], "b")
        self.assertEqual(merged["revision"], 2)
        self.assertEqual(len(merged["conflicts"]), 2)
        keys = {c["key"] for c in merged["conflicts"]}
        self.assertEqual(keys, {"component", "revision"})


# --------------------------------------------------------------- observability

class MetricsRegistryTest(unittest.TestCase):
    def test_increment_and_counter(self):
        reg = MetricsRegistry()
        self.assertEqual(reg.increment("requests"), 1.0)
        reg.increment("requests", 4)
        self.assertEqual(reg.counter("requests"), 5.0)
        self.assertEqual(reg.counter("requests", model="a"), 0.0)

    def test_observe_records_stats(self):
        reg = MetricsRegistry()
        reg.observe("latency", 1.0)
        reg.observe("latency", 3.0)
        stats = reg.get("latency")
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["sum"], 4.0)
        self.assertEqual(stats["min"], 1.0)
        self.assertEqual(stats["max"], 3.0)
        self.assertEqual(stats["last"], 3.0)

    def test_percentile(self):
        reg = MetricsRegistry()
        for value in range(1, 101):
            reg.observe("latency", float(value))
        p50 = reg.percentile("latency", 0.5)
        p95 = reg.percentile("latency", 0.95)
        self.assertAlmostEqual(p50, 50.5, delta=1.5)
        self.assertAlmostEqual(p95, 95.05, delta=1.5)
        self.assertIsNone(reg.percentile("missing", 0.5))
        with self.assertRaises(ValueError):
            reg.percentile("latency", 1.5)

    def test_samples_bounded(self):
        reg = MetricsRegistry(max_samples=4)
        for value in range(10):
            reg.observe("x", float(value))
        snapshot = reg.snapshot()
        self.assertEqual(snapshot["sample_counts"]["x"], 4)
        # 只保留最近窗口
        self.assertEqual(reg.percentile("x", 1.0), 9.0)

    def test_reset_and_snapshot(self):
        reg = MetricsRegistry()
        reg.increment("a")
        reg.observe("b", 1.0)
        snapshot = reg.snapshot()
        self.assertIn("counters", snapshot)
        self.assertIn("observations", snapshot)
        reg.reset()
        self.assertEqual(reg.snapshot()["counters"], {})
        self.assertEqual(reg.snapshot()["observations"], {})


if __name__ == "__main__":
    unittest.main()
