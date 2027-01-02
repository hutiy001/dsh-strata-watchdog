# -*- coding: utf-8 -*-
"""§17.3.5 双守夜人双向切换 + 旧租约持有者恢复 fencing（真机）。

阶段 1（守夜人停止态）：跑 watchdog/scripts/accept_gpu_fencing.py ——
  - 过期租约 + 旧持有者进程复活（活进程）→ QUARANTINE，不放行（不双重授权）；
  - 旧持有者死后 → expired_reaped 放行，fencing_token 恰好 +1；
  - Coordinator 不可用（状态目录挪走）→ acquire 拒绝新启动（§17.3.6 同证）。
阶段 2（守夜人运行态）：造一个仿真对端守夜人（fake-llama：同协议 llama_lifecycle.py
  + heartbeat.json），双向验证互斥：
  A. strata start → 主动驱逐 fake-llama（调用其 llama_lifecycle.py stop，rc=0，
     fake 心跳变 stopped）；
  B. fake-llama「要加载」→ 按真实协议调部署位 strata_lifecycle.py stop → strata
     心跳 running=false、显存回落；
  C. 再 strata start → 第二次驱逐 fake-llama（双向可反复切换）。
收尾恢复原配置 + 守夜人重启 + fake 心跳归零，产物 s17-3-5-peer-switch-results.json。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
CFG = os.path.join(SKILL, "config.json")
HB = os.path.join(SKILL, "runtime", "heartbeat.json")
REQ = os.path.join(SKILL, "runtime", "request.json")
WD = os.path.join(SKILL, "scripts", "watchdog_service.py")
STRATA_LIFECYCLE = os.path.join(SKILL, "scripts", "strata_lifecycle.py")
FENCING_SCRIPT = os.path.join(REPO, "watchdog", "scripts", "accept_gpu_fencing.py")
FAKE_ROOT = os.path.join(HERE, "_s1735-fake-peer")
PY = r"F:\AI\basalt\python312\python.exe"
PYW = r"F:\AI\basalt\python312\pythonw.exe"
DETACHED = 0x00000008

RESULTS = []


def record(name, ok, **detail):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%-40s %s %s" % (name, "PASS" if ok else "FAIL",
                           json.dumps(detail, ensure_ascii=False)[:300]), flush=True)


def hb_fresh(max_age=20):
    try:
        if time.time() - os.path.getmtime(HB) <= max_age:
            with open(HB, encoding="utf-8-sig") as fh:
                return json.load(fh)
    except Exception:
        pass
    return None


def write_req(action):
    with open(REQ, "w", encoding="utf-8", newline="") as fh:
        json.dump({"action": action, "last_use": time.time()}, fh)


def wait_hb(pred, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        h = hb_fresh(20)
        if h and pred(h):
            return time.time() - t0, h
        time.sleep(2)
    return None, None


def wd_pids():
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
         "Where-Object {$_.CommandLine -like '*watchdog_service.py*'} | "
         "Select-Object -ExpandProperty ProcessId"],
        capture_output=True, text=True, timeout=30)
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def stop_watchdog():
    pids = wd_pids()
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=30)
    if pids:
        time.sleep(3)
    return pids


def restart_watchdog():
    stop_watchdog()
    subprocess.Popen([PYW, WD], cwd=SKILL, creationflags=DETACHED, close_fds=True)
    t0 = time.time()
    while time.time() - t0 < 60:
        if hb_fresh(15):
            return True
        time.sleep(2)
    return False


def vram_used():
    r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                        "--format=csv,noheader,nounits"],
                       capture_output=True, text=True, timeout=20)
    return int((r.stdout or "0").strip().splitlines()[0])


# ---------------------------------------------------------------- fake peer

FAKE_LIFECYCLE = '''# -*- coding: utf-8 -*-
"""仿真 llama 守夜人生命周期管家：与 llama_lifecycle.py 同协议（stop/status/ping）。"""
import json, os, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
HB = ROOT / "runtime" / "heartbeat.json"
EV = ROOT / "runtime" / "evidence.jsonl"

def load_hb():
    try:
        return json.loads(HB.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}

def save_hb(d):
    HB.parent.mkdir(parents=True, exist_ok=True)
    HB.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

def ev(**kv):
    with EV.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(at=time.time(), **kv), ensure_ascii=False) + "\\n")

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    hb = load_hb()
    if cmd == "stop":
        ev(cmd="stop", by="strata-runner", was_running=bool(hb.get("running")))
        hb.update({"running": False, "server_pid": None, "model_id": None,
                   "stopped_at": time.time()})
        save_hb(hb)
        print("[fake-llama] stopped")
        return 0
    if cmd == "status":
        print(json.dumps(hb, ensure_ascii=False))
        return 0 if hb.get("running") else 9
    return 2

if __name__ == "__main__":
    sys.exit(main())
'''


def fake_hb_write(running):
    d = os.path.join(FAKE_ROOT, "runtime")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "heartbeat.json"), "w", encoding="utf-8") as f:
        json.dump({"running": bool(running),
                   "server_pid": 424242 if running else None,
                   "model_id": "fake-llama-qwen" if running else None,
                   "at": time.time()}, f, indent=2)


def fake_evidence():
    p = os.path.join(FAKE_ROOT, "runtime", "evidence.jsonl")
    out = []
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    return out


def set_peer_cfg(peer_dir):
    with open(CFG, encoding="utf-8-sig") as fh:
        cfg = json.load(fh)
    cfg["peer_autostop"] = {
        "enabled": True,
        "peer_name": "fake-llama",
        "peer_dir": peer_dir.replace("\\", "/"),
        "peer_script": "scripts/llama_lifecycle.py",
        "peer_internal_port": None,
        "timeout_sec": 60,
    }
    with open(CFG, "w", encoding="utf-8", newline="") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def main() -> int:
    cfg_bak = CFG + ".s1735.bak"
    shutil.copyfile(CFG, cfg_bak)
    fake_hb_write(False)
    # 重建 fake peer 脚手架
    if os.path.isdir(FAKE_ROOT):
        shutil.rmtree(FAKE_ROOT)
    os.makedirs(os.path.join(FAKE_ROOT, "scripts"))
    os.makedirs(os.path.join(FAKE_ROOT, "runtime"))
    with open(os.path.join(FAKE_ROOT, "scripts", "llama_lifecycle.py"),
              "w", encoding="utf-8") as f:
        f.write(FAKE_LIFECYCLE)
    fake_hb_write(False)

    ok_all = True
    try:
        # ── 阶段 1：fencing 注入（守夜人停止态，避免 runtime/gpu 被并发写）
        stop_watchdog()
        r = subprocess.run([PY, FENCING_SCRIPT], capture_output=True,
                           text=True, errors="replace", timeout=300)
        out = (r.stdout or "") + (r.stderr or "")
        print(out[-1500:], flush=True)
        m = re.search(r"SUMMARY:\s*(\d+)/(\d+)\s*PASS", out)
        summary = {"rc": r.returncode,
                   "pass": int(m.group(1)) if m else None,
                   "total": int(m.group(2)) if m else None}
        ok_all &= r.returncode == 0 and summary["pass"] == summary["total"]
        record("P1-fencing-stale-holder-revive+coordinator-down", ok_all, **summary)

        # ── 阶段 2：双向切换（fake-llama 仿真对端）
        set_peer_cfg(FAKE_ROOT)
        ok_restart = restart_watchdog()
        record("P2-setup-peer-config+restart", ok_restart, peer_dir=FAKE_ROOT)
        if not ok_restart:
            return 1

        # A. strata start → 驱逐 fake-llama
        fake_hb_write(True)                      # 对端"已加载"
        write_req("start")
        sec, h = wait_hb(lambda x: x.get("running") and x.get("healthy"), 600)
        ev = fake_evidence()
        a_ok = bool(h) and bool(ev) and ev[-1].get("cmd") == "stop" \
            and ev[-1].get("by") == "strata-runner"
        record("A-strata-start-evicts-peer", a_ok, start_s=round(sec, 1) if sec else None,
               peer_evictions=len([e for e in ev if e.get("cmd") == "stop"]),
               last_eviction=ev[-1] if ev else None)

        # B. fake-llama 要加载 → 按真实协议调 strata_lifecycle.py stop
        vram_before = vram_used()
        r = subprocess.run([PY, STRATA_LIFECYCLE, "stop"],
                           capture_output=True, text=True, errors="replace", timeout=200)
        sec2, h2 = wait_hb(lambda x: not x.get("running"), 120)
        vram_after = vram_used()
        b_ok = r.returncode == 0 and bool(h2) and vram_after <= vram_before
        record("B-peer-evicts-strata", b_ok, rc=r.returncode,
               stopped_s=round(sec2, 1) if sec2 else None,
               vram_before=vram_before, vram_after=vram_after,
               tail=(r.stdout or "")[-120:])

        # C. 再切换回来（双向可重复）
        fake_hb_write(True)
        write_req("start")
        sec3, h3 = wait_hb(lambda x: x.get("running") and x.get("healthy"), 600)
        ev3 = fake_evidence()
        c_ok = bool(h3) and len([e for e in ev3 if e.get("cmd") == "stop"]) >= 2
        record("C-strata-start-again-evicts-peer-2nd", c_ok,
               start_s=round(sec3, 1) if sec3 else None,
               peer_evictions=len([e for e in ev3 if e.get("cmd") == "stop"]))
        ok_all = ok_all and a_ok and b_ok and c_ok
    finally:
        # 收尾：停引擎、恢复配置、fake 心跳归零、守夜人重启
        try:
            write_req("stop")
            wait_hb(lambda x: not x.get("running"), 120)
        except Exception:
            pass
        shutil.copyfile(cfg_bak, CFG)
        fake_hb_write(False)
        restart_watchdog()
    fails = [r for r in RESULTS if not r["ok"]]
    out_json = os.path.join(HERE, "s17-3-5-peer-switch-results.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({"results": RESULTS, "pass_count": len(RESULTS) - len(fails),
                   "total": len(RESULTS)}, f, ensure_ascii=False, indent=2)
    print("WROTE", out_json, "%d/%d PASS" % (len(RESULTS) - len(fails), len(RESULTS)),
          flush=True)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
