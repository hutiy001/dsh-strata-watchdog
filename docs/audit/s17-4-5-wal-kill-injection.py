# -*- coding: utf-8 -*-
"""§17.4.5 压缩事务五点位 kill 故障注入（真实 WAL 目录，规范 §10.1/§16.1）。

对真实部署位 runtime/context，用独立测试会话做五点位进程死亡模拟
（KillSim(BaseException) 绕过全部 `except Exception`，等价 kill -9 的写入中断语义）：

    P1  WAL PREPARING 后           → 回滚，无归档，Manifest 留在 source
    P2  archive_planned 后、对象写前 → 保护清单兜住计划 id，回滚
    P3  checksum 复核中断（对象已落盘）→ 原文可从归档找回，回滚
    P4  ARCHIVED 记录后、摘要阶段   → 原文可从归档找回，回滚
    P5a SUMMARY_READY 后、指针切换前 → 回滚 + 归档保护
    P5b 指针已切、COMMITTED 未写    → 确定性补提交（不重跑摘要）

每点验收：Manifest 指针 ∈ {source, target}（绝不指向不完整版本）；
归档原文可读或进保护清单；恢复后干净压缩一次成功。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

DEPLOYED = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
sys.path.insert(0, DEPLOYED)  # watchdog 包根在部署位 skill 目录本身

from watchdog.context.engine import ContextEngine  # noqa: E402
from watchdog.context.policy import CompactPolicy  # noqa: E402

RESULTS: list[dict] = []
ROOT = os.path.join(DEPLOYED, "runtime", "context")
FILLER = ("STRATA 守夜人验收填充段落，用于把请求顶过触发线。" * 30)


class KillSim(BaseException):
    """进程死亡模拟：BaseException 绕过全部 except Exception。"""


def six_section_summary(_transcript: str) -> str:
    return ("【任务目标】完成压缩事务五点位故障注入验收。\n"
            "【未了请求】无未了请求。\n"
            "【硬约束】原文必须可恢复，Manifest 不得指向不完整版本。\n"
            "【已完成】kill 注入已在该点位触发。\n"
            "【当前进度】事务在该点位中断，等待启动恢复。\n"
            "【下一步】recover() 确定性提交或回滚，复核归档原文。")


def make_engine(session_clock=None) -> ContextEngine:
    policy = CompactPolicy(enabled=True, blocks_enabled=False)   # 走滚动摘要路径，点位确定
    return ContextEngine(ROOT, policy=policy,
                         summarize_fn=six_section_summary,
                         clock=session_clock or time.time,
                         instance_id="accept-kill-inject")


def make_body() -> dict:
    msgs = [{"role": "system", "content": "你是守夜人验收助手。"}]
    msgs.append({"role": "user", "content": "总体任务：验证压缩事务崩溃后原文可恢复。"})
    for i in range(10):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": "%s（第 %d 条）%s" % (role, i + 1, FILLER)})
    return {"model": "accept-model", "messages": msgs, "stream": False}


def wal_archives_of(session_id: str, txid: str) -> list:
    wal_dir = os.path.join(ROOT, "wal")
    ids: list = []
    for name in os.listdir(wal_dir):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(wal_dir, name), "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("transaction_id") == txid and rec.get("session_id") == session_id:
                    for aid in (rec.get("detail") or {}).get("archives") or []:
                        if aid and aid not in ids:
                            ids.append(str(aid))
    return ids


def run_crash(point: str, session_id: str) -> dict:
    eng = make_engine()
    body = make_body()
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    source_rev = eng.manifests.current_revision(session_id)

    orig_append = eng.wal.append
    orig_verify = eng.archive.verify

    def wal_append(rec):
        st, detail = rec.state, (rec.detail or {})
        if point == "P1" and st == "PREPARING" and "stage" not in detail:
            orig_append(rec)
            raise KillSim("P1: died after tx PREPARING")
        if point == "P2" and st == "PREPARING" and detail.get("stage") == "archive_planned":
            orig_append(rec)
            raise KillSim("P2: died after archive_planned, before object write")
        if point == "P4" and st == "ARCHIVED" and detail.get("stage") == "archive":
            orig_append(rec)
            raise KillSim("P4: died after ARCHIVED record, during summary stage")
        if point in ("P5a",) and st == "SUMMARY_READY":
            orig_append(rec)
            raise KillSim("P5a: died after SUMMARY_READY, before manifest commit")
        if point == "P5b" and st == "COMMITTED":
            raise KillSim("P5b: died after pointer switch, before COMMITTED record")
        return orig_append(rec)

    eng.wal.append = wal_append
    if point == "P3":
        def verify(sid, aid):
            raise KillSim("P3: died during checksum re-verify (object already written)")
        eng.archive.verify = verify

    crash_info: dict = {}
    try:
        outcome = eng.compact(raw, session_id=session_id, model="accept-model", ctx_size=4000)
        crash_info["unexpected_outcome"] = outcome.to_dict()
    except KillSim as exc:
        crash_info["killed_at"] = str(exc)
    finally:
        eng.wal.append = orig_append
        eng.archive.verify = orig_verify
    return {"engine": eng, "source_rev": source_rev, "crash": crash_info,
            "txid": None}


def verify_recovery(point: str, session_id: str, source_rev: int) -> dict:
    """新实例（等价重启）跑 recover() 并逐项断言。"""
    eng2 = make_engine()
    rec = eng2.recover()
    rev_after = eng2.manifests.current_revision(session_id)
    cur = eng2.manifests.current(session_id)
    detail: dict = {"recover": {k: rec[k] for k in ("scanned", "committed", "rolled_back")},
                    "revision_after": rev_after, "source_rev": source_rev}

    checks: list = []

    # 1) Manifest 指针 ∈ {source, target}，绝不指向不完整版本
    ok_rev = rev_after in (source_rev, source_rev + 1)
    checks.append(("manifest_pointer_ok", ok_rev))

    # 2) 提交态：manifest 完整可读、archive_refs 非空；回滚态：指针回到 source
    if rev_after == source_rev + 1:
        ok_manifest = (cur is not None and cur.revision == rev_after
                       and bool(cur.summary) and bool(cur.archive_refs))
        checks.append(("committed_manifest_complete", ok_manifest))
        detail["mode"] = "deterministic_commit"
    else:
        checks.append(("rolled_back_to_source", rev_after == source_rev))
        detail["mode"] = "rollback"

    # 3) 原文可恢复：WAL 登记过的归档对象可读（含原文），或已进保护清单
    txids = set()
    wal_dir = os.path.join(ROOT, "wal")
    path = os.path.join(wal_dir, "%s.jsonl" % session_id)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                txids.add(r.get("transaction_id"))
    archives: list = []
    for txid in txids:
        archives.extend(wal_archives_of(session_id, str(txid)))
    protected = eng2.load_protected_archives(session_id)
    readable, covered = [], []
    for aid in archives:
        try:
            obj = eng2.archive.read(session_id, aid)
            text = "".join(m.get("content", "") for m in obj.messages if isinstance(m, dict))
            (readable if len(text) > 200 else covered).append(aid)
        except Exception:  # noqa: BLE001
            covered.append(aid) if aid in protected else covered.append(aid)
    detail["archives"] = {"wal_registered": len(archives), "readable_with_text": len(readable),
                          "protected_or_missing": len(covered), "protected_list": len(protected)}
    ok_text = all(aid in readable or aid in protected for aid in archives)
    checks.append(("original_text_recoverable", ok_text))

    # 4) 恢复后引擎健康：干净压缩一次成功
    eng3 = make_engine()
    body = make_body()
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    outcome = eng3.compact(raw, session_id=session_id, model="accept-model", ctx_size=4000)
    detail["post_recovery_compact"] = {"committed": outcome.committed,
                                       "revision": outcome.info.get("revision"),
                                       "method": outcome.info.get("method")}
    checks.append(("post_recovery_compact_ok", bool(outcome.committed)))

    return {"checks": checks, "detail": detail,
            "ok": all(ok for _, ok in checks)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--points", default="P1,P2,P3,P4,P5a,P5b")
    args = ap.parse_args()
    os.makedirs(ROOT, exist_ok=True)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for point in [p.strip() for p in args.points.split(",") if p.strip()]:
        session_id = "accept-kill-%s-%s" % (point.lower(), stamp)
        crash = run_crash(point, session_id)
        if "unexpected_outcome" in crash["crash"]:
            RESULTS.append({"point": point, "ok": False,
                            "detail": {"error": "事务未在该点位死亡", **crash["crash"]}})
            continue
        verdict = verify_recovery(point, session_id, crash["source_rev"])
        RESULTS.append({"point": point, "ok": verdict["ok"],
                        "checks": verdict["checks"], "detail": verdict["detail"],
                        "killed_at": crash["crash"].get("killed_at")})
        print("[%s] %s %s" % ("PASS" if verdict["ok"] else "FAIL", point,
                              json.dumps(verdict["detail"], ensure_ascii=False)))

    fails = [r for r in RESULTS if not r["ok"]]
    print("SUMMARY: %d/%d PASS" % (len(RESULTS) - len(fails), len(RESULTS)))
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "s17-4-5-wal-kill-injection-result.json"), "w", encoding="utf-8") as f:
        json.dump({"results": RESULTS, "root": ROOT, "ts": stamp}, f, ensure_ascii=False, indent=1)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
