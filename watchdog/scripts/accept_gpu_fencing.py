# -*- coding: utf-8 -*-
"""§17.3.6 / §17.3.7 GPU 机器级租约真机验收（对真实部署位 runtime/gpu 操作）。

§17.3.6 fencing 双核验：
  A. 停机态手写过期租约 + 活假进程 → acquire 必须拒（QUARANTINE），fence.ctr 不动；
  B. 杀掉假进程 → acquire 必须放行（expired_reaped），token = 原值+1。
§17.3.7 协调器不可用：
  C. runtime/gpu 挪走 → healthy()=False，acquire 拒绝新启动（COORDINATOR_UNAVAILABLE）。
全程先备份状态文件，结束时还原；产出逐项 PASS/FAIL JSON 证据。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from watchdog.resources.gpu_coordinator import (  # noqa: E402
    GpuResourceCoordinator, Lease, process_identity)

GROUP = "gpu-group-0"
RESULTS: list[dict] = []


def record(step: str, ok: bool, detail: dict) -> None:
    RESULTS.append({"step": step, "verdict": "PASS" if ok else "FAIL", "detail": detail})
    print("[%s] %s %s" % ("通过" if ok else "FAIL", step, json.dumps(detail, ensure_ascii=False)))


def read_fence(state_dir: str) -> int:
    try:
        with open(os.path.join(state_dir, "fence.ctr"), "r", encoding="utf-8") as f:
            return int(f.read().strip() or "0")
    except (OSError, ValueError):
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill-dir", default=r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot")
    args = ap.parse_args()
    state_dir = os.path.join(args.skill_dir, "runtime", "gpu")

    # 前置：状态目录存在；备份状态文件
    assert os.path.isdir(state_dir), state_dir
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(state_dir, ".accept-backup-" + ts)
    os.makedirs(backup_dir, exist_ok=True)
    backed = []
    for fn in ("lease-%s.json" % GROUP, "queue-%s.json" % GROUP,
               "audit-%s.jsonl.json" % GROUP, "fence.ctr"):
        p = os.path.join(state_dir, fn)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(backup_dir, fn))
            backed.append(fn)
    print("backup ->", backup_dir, backed)

    c0 = read_fence(state_dir)
    now = time.time()

    # 起一个真·活假进程（回收站位：只睡眠，不占 GPU）
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        ident_obj = process_identity(dummy.pid)
        ident = {"pid": int(ident_obj.pid), "creation_time": int(ident_obj.creation_time)}
        assert ident["pid"] == dummy.pid and ident["creation_time"] > 0

        # 手写过期租约（持有人=假进程身份，10s 前过期）
        stale = Lease(
            resource_group=GROUP, owner_id="acceptance-stale-owner", model_key="qwen",
            lease_generation=1, fencing_token=c0, acquired_at=now - 120, heartbeat_at=now - 120,
            expires_at=now - 10, process_identity=dict(ident), state="ACTIVE",
            writer_instance_id="acceptance-stale-inst", updated_at=now - 120)
        with open(os.path.join(state_dir, "lease-%s.json" % GROUP), "w", encoding="utf-8") as f:
            json.dump(stale.to_dict(), f, ensure_ascii=False, indent=2)

        coord = GpuResourceCoordinator(
            group=GROUP, state_dir=state_dir, owner_id="acceptance-probe",
            instance_id="accept-probe-1", peak_reserve_mib=256, lease_ttl_sec=60,
            vram_free_sampler=lambda: 16000)

        # ---- §17.3.6-A：过期 + 活进程 → QUARANTINE，fence 不动
        r_a = coord.acquire("qwen", {"pid": 999001, "creation_time": 1},
                            required_peak_mib=9300, vram_free_mib_override=16000)
        lease_now = json.load(open(os.path.join(state_dir, "lease-%s.json" % GROUP), encoding="utf-8"))
        record("17.3.6-A quarantine",
               r_a.get("granted") is False and r_a.get("reason") == "QUARANTINE"
               and read_fence(state_dir) == c0 and lease_now.get("state") == "QUARANTINE",
               {"result": r_a, "fence": read_fence(state_dir), "expected_fence": c0,
                "lease_state": lease_now.get("state")})

        # ---- §17.3.6-B：杀假进程 → expired_reaped 放行，token = c0+1
        dummy.kill()
        dummy.wait(timeout=15)
        r_b = coord.acquire("qwen", {"pid": 999001, "creation_time": 1},
                            required_peak_mib=9300, vram_free_mib_override=16000)
        tok = int((r_b.get("lease") or {}).get("fencing_token", -1))
        record("17.3.6-B expired_reaped grant",
               r_b.get("granted") is True and tok == c0 + 1
               and (r_b.get("lease") or {}).get("owner_id") == "acceptance-probe"
               and (r_b.get("lease") or {}).get("state") == "ACTIVE",
               {"granted": r_b.get("granted"), "token": tok, "expected_token": c0 + 1,
                "owner": (r_b.get("lease") or {}).get("owner_id")})

        # 释放探针租约
        r_rel = coord.release(tok, owner_id="acceptance-probe")
        record("17.3.6-B2 release", r_rel.get("released") is True, {"result": r_rel})

        # ---- §17.3.7：状态目录挪走 → healthy False + acquire 拒新启动
        off_dir = state_dir + ".accept-off"
        shutil.move(state_dir, off_dir)
        try:
            healthy = coord.healthy()
            denied = None
            try:
                r_c = coord.acquire("qwen", {"pid": 999002, "creation_time": 1},
                                    required_peak_mib=9300, vram_free_mib_override=16000)
                denied = r_c
            except Exception as exc:  # runner 层会把异常映射为 COORDINATOR_UNAVAILABLE 拒绝
                denied = {"raised": type(exc).__name__, "msg": str(exc)[:200]}
            ok_c = (healthy is False) and (
                (isinstance(denied, dict) and denied.get("granted") is False
                 and denied.get("reason") == "COORDINATOR_UNAVAILABLE")
                or (isinstance(denied, dict) and "raised" in denied))
            record("17.3.7 unavailable", ok_c,
                   {"healthy": healthy, "acquire_result": denied})
        finally:
            shutil.move(off_dir, state_dir)
    finally:
        try:
            dummy.kill()
            dummy.wait(timeout=10)
        except Exception:
            pass
        # 还原状态文件（真实守夜人状态不受验收扰动）
        for fn in backed:
            src = os.path.join(backup_dir, fn)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(state_dir, fn))
        print("restored", backed, "from", backup_dir)

    fails = [r for r in RESULTS if r["verdict"] == "FAIL"]
    print("SUMMARY: %d/%d PASS" % (len(RESULTS) - len(fails), len(RESULTS)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
