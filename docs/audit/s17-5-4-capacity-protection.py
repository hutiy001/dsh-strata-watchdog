# -*- coding: utf-8 -*-
"""§17.5.4 实机验收：磁盘空间不足与日志目录不可写的容量保护链。

运行方式（在仓库根或任意目录）：
    python docs\\audit\\s17-5-4-capacity-protection.py

验收点（对照规范 §17.5.4 / §14 / ADR-010 第 5 条，全部走**部署位**代码）：
  C1 冻结：模拟磁盘不足（reserve 调到必然不足）→ CapacityMonitor 进入冻结态，
     真实 EventLog 落 CAPACITY_CRITICAL（level=error，含 shortfall_bytes），
     冻结态重复检查事件**不再增加**（停非关键日志）；
  C2 闸门：冻结时 allow_compaction/allow_summary_cache_writes 均 False，
     真实 ContextEngine.compact 返回 skipped=capacity_frozen 且**不开 WAL 事务**；
  C3 恢复：水位恢复 → CAPACITY_RECOVERED 一条 + 解冻，压缩恢复正常事务；
  C4 摘要缓存停写：冻结时 Summarizer 不落盘（内存缓存保留），恢复后恢复落盘；
  C5 日志目录不可写：ACL 拒写（icacls deny，失败则退化为目录移走）后
     状态切换与 note 照常、不抛异常；权限恢复后事件恢复落盘；
  C6 保护清单：capacity 报告列出状态/归档/WAL 受保护路径且这些目录未被删除。

退出码：0 = 全部 PASS；1 = 存在 FAIL（结果 JSON 写 docs/audit/）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

DEPLOYED = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
if os.path.isdir(DEPLOYED):
    sys.path.insert(0, DEPLOYED)          # 部署位包根 = 技能目录本身
else:
    raise SystemExit("DEPLOYED skill dir missing: %s" % DEPLOYED)

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(REPO, "docs", "audit", "s17-5-4-capacity-protection-result.json")

from watchdog.infrastructure import EventLog              # noqa: E402
from watchdog.infrastructure.capacity import CapacityMonitor  # noqa: E402
from watchdog.context.engine import ContextEngine          # noqa: E402
from watchdog.context.policy import CompactPolicy          # noqa: E402
from watchdog.context.summarizer import Summarizer         # noqa: E402


def big_body(n=14, fill=900):
    msgs = [{"role": "system", "content": "你是测试助手。"}]
    msgs.append({"role": "user", "content": "总体任务：容量保护实机验收。"})
    filler = "容量保护填充段。" * (fill // 6)
    for i in range(n - 2):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": "%s（%d）%s" % (role, i + 1, filler)})
    return json.dumps({"model": "m1", "messages": msgs,
                       "stream": False}, ensure_ascii=False).encode("utf-8")


def read_events(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def deny_write(dir_path):
    """把目录置为当前用户不可写；返回还原函数。icacls 失败则移走整个目录。"""
    try:
        r = subprocess.run(["icacls", dir_path, "/deny",
                            "%s:(OI)(CI)W" % os.environ.get("USERNAME", "Administrator")],
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise RuntimeError(r.stderr or r.stdout)
        probe = os.path.join(dir_path, ".__probe")
        try:
            with open(probe, "w") as handle:  # 验证确实不可写
                handle.write("x")
            os.remove(probe)
            raise RuntimeError("deny did not take effect")
        except PermissionError:
            pass
        def restore():
            subprocess.run(["icacls", dir_path, "/remove:d",
                            os.environ.get("USERNAME", "Administrator")],
                           capture_output=True, text=True, timeout=20)
        return restore
    except Exception:
        parent = os.path.dirname(dir_path)
        moved = dir_path + ".moved-away"
        shutil.move(dir_path, moved)
        def restore():
            if os.path.isdir(moved):
                shutil.move(moved, dir_path)
        return restore


def main():
    results = []          # [{id, pass, detail}]
    notes = []
    tmp = tempfile.mkdtemp(prefix="s1754-cap-")
    runtime = os.path.join(tmp, "runtime")
    context_root = os.path.join(runtime, "context")
    os.makedirs(context_root, exist_ok=True)
    protect = [os.path.join(context_root, n) for n in ("wal", "archive", "manifests")]
    for p in protect:
        os.makedirs(p, exist_ok=True)
    with open(os.path.join(protect[2], "manifest.json"), "w", encoding="utf-8") as fh:
        fh.write('{"v":1}')

    events_path = os.path.join(runtime, "events", "events.jsonl")
    os.makedirs(os.path.dirname(events_path), exist_ok=True)
    events = EventLog(events_path, retention_days=0)

    from watchdog.infrastructure import free_bytes
    huge_reserve = (free_bytes(runtime) // (1 << 20)) + 2048   # 必然不足

    monitor = CapacityMonitor([runtime], reserve_mib=huge_reserve,
                              event_log=events, note=notes.append,
                              protect_paths=protect)

    # ---------------- C1 冻结 + CAPACITY_CRITICAL 只打一次
    r1 = monitor.check()
    ev1 = [e for e in read_events(events_path) if e.get("event") == "CAPACITY_CRITICAL"]
    repeated = [monitor.check() for _ in range(3)]
    ev2 = [e for e in read_events(events_path) if e.get("event") == "CAPACITY_CRITICAL"]
    c1 = (r1.get("ok") is False and monitor.frozen is True and len(ev1) == 1
          and len(ev2) == 1 and ev1[0].get("level") == "error"
          and int(ev1[0].get("shortfall_bytes") or 0) > 0
          and all(r.get("event") is None for r in repeated)
          and any("容量保护" in n for n in notes))
    results.append({"id": "C1-frozen-single-critical-event",
                    "pass": bool(c1),
                    "detail": {"ok": r1.get("ok"), "frozen": monitor.frozen,
                               "critical_events": len(ev2),
                               "repeated_quiet": all(r.get("event") is None for r in repeated)}})

    # ---------------- C2 闸门：压缩冻结 + 不开 WAL 事务
    eng = ContextEngine(context_root, policy=CompactPolicy(enabled=True),
                        summarize_fn=lambda _t: ("【任务目标】x。\n【未了请求】无。\n"
                                                 "【硬约束】y。\n【已完成】z。\n"
                                                 "【当前进度】w。\n【下一步】v。"),
                        capacity_gate=monitor.allow_compaction,
                        cache_write_allowed_fn=monitor.allow_summary_cache_writes)
    raw = big_body()
    outcome = eng.compact(raw, session_id="s1754-frozen", model="m1", ctx_size=4000)
    wal_sessions = [n for n in os.listdir(protect[0]) if n.endswith(".jsonl")] \
        if os.path.isdir(protect[0]) else []
    c2 = (outcome.info.get("skipped") == "capacity_frozen"
          and outcome.info.get("normalized") is not False   # 单 system 无需合并，键可缺省
          and not wal_sessions
          and int(eng.stats.get("capacity_frozen") or 0) >= 1
          and monitor.allow_compaction() is False
          and monitor.allow_summary_cache_writes() is False)
    results.append({"id": "C2-frozen-gates-engine",
                    "pass": bool(c2),
                    "detail": {"skipped": outcome.info.get("skipped"),
                               "wal_sessions": wal_sessions,
                               "capacity_frozen_stat": eng.stats.get("capacity_frozen"),
                               "allow_compaction": monitor.allow_compaction(),
                               "allow_cache_writes": monitor.allow_summary_cache_writes()}})

    # ---------------- C4（冻结半段）摘要缓存停写
    cache_path = os.path.join(runtime, "cache", "summaries-m1.jsonl")
    summ = Summarizer(model="m1", summarize_fn=lambda _t: "实机验收摘要文本",
                      cache_path=cache_path,
                      cache_write_allowed_fn=monitor.allow_summary_cache_writes)
    summ.summarize("冻结期输入文本" * 60, use_cache=True)
    frozen_no_disk = not os.path.exists(cache_path)
    mem_hit = summ.summarize("冻结期输入文本" * 60, use_cache=True).method == "cache"
    results.append({"id": "C4a-cache-write-frozen",
                    "pass": bool(frozen_no_disk and mem_hit),
                    "detail": {"cache_file_exists": os.path.exists(cache_path),
                               "mem_hit": mem_hit,
                               "write_frozen_stat": summ.stats.get("cache_write_frozen")}})

    # ---------------- C3 恢复：RECOVERED + 解冻 + 压缩恢复
    monitor.reserve_mib = 1
    r3 = monitor.check()
    evr = [e for e in read_events(events_path) if e.get("event") == "CAPACITY_RECOVERED"]
    outcome2 = eng.compact(big_body(), session_id="s1754-recovered", model="m1",
                           ctx_size=4000)
    wal_after = [n for n in os.listdir(protect[0]) if n.endswith(".jsonl")] \
        if os.path.isdir(protect[0]) else []
    c3 = (r3.get("ok") is True and monitor.frozen is False
          and len(evr) == 1 and r3.get("event") == "CAPACITY_RECOVERED"
          and outcome2.info.get("skipped") != "capacity_frozen")
    results.append({"id": "C3-recovered-unfrozen",
                    "pass": bool(c3),
                    "detail": {"ok": r3.get("ok"), "frozen": monitor.frozen,
                               "recovered_events": len(evr),
                               "second_skipped": outcome2.info.get("skipped"),
                               "wal_sessions_after": wal_after}})

    # ---------------- C4（恢复半段）缓存恢复落盘
    summ.summarize("恢复期新输入文本" * 60, use_cache=True)
    c4b = os.path.exists(cache_path)
    results.append({"id": "C4b-cache-write-resumed",
                    "pass": bool(c4b),
                    "detail": {"cache_file_exists": os.path.exists(cache_path)}})

    # ---------------- C5 日志目录不可写：状态照常切换、不抛异常
    dir2 = os.path.join(tmp, "runtime2", "events")
    os.makedirs(dir2, exist_ok=True)
    ev2_path = os.path.join(dir2, "events.jsonl")
    events2 = EventLog(ev2_path, retention_days=0)
    notes2 = []
    mon2 = CapacityMonitor([runtime], reserve_mib=huge_reserve,
                           event_log=events2, note=notes2.append,
                           protect_paths=protect)
    restore = deny_write(dir2)
    threw = None
    try:
        r5 = mon2.check()
    except Exception as exc:  # noqa: BLE001
        threw = repr(exc)
        r5 = {}
    restore()
    ev5 = read_events(ev2_path)
    # 权限恢复后再触发一次迁移（恢复→冻结），事件应能落盘
    mon2.reserve_mib = 1
    mon2.check()
    mon2.reserve_mib = huge_reserve
    mon2.check()
    ev5b = read_events(ev2_path)
    c5 = (threw is None and r5.get("frozen") is True
          and any("容量保护" in n for n in notes2)
          and len(ev5) == 0 and len(ev5b) >= 1)
    results.append({"id": "C5-logdir-unwritable-degrades",
                    "pass": bool(c5),
                    "detail": {"threw": threw, "frozen": r5.get("frozen"),
                               "notes_fired": any("容量保护" in n for n in notes2),
                               "events_while_denied": len(ev5),
                               "events_after_restore": len(ev5b)}})

    # ---------------- C6 保护清单：报告列出受保护路径且未被删除
    r6 = monitor.check()
    listed = [p for p in (r6.get("protected") or [])
              if any(p.startswith(q) for q in protect)]
    intact = all(os.path.isdir(p) for p in protect) \
        and os.path.isfile(os.path.join(protect[2], "manifest.json"))
    c6 = len(listed) == len(protect) and intact
    results.append({"id": "C6-protect-listed-and-intact",
                    "pass": bool(c6),
                    "detail": {"listed": len(listed), "expected": len(protect),
                               "intact": intact}})

    shutil.rmtree(tmp, ignore_errors=True)
    all_pass = all(r["pass"] for r in results)
    doc = {"section": "17.5.4", "ts": time.strftime("%Y%m%d-%H%M%S"),
           "deployed": DEPLOYED, "all_pass": bool(all_pass), "checks": results}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    print(json.dumps(doc, ensure_ascii=False, indent=2))
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
