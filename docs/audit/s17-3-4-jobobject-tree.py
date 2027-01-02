# -*- coding: utf-8 -*-
"""§17.3.4 实机验收：Job Object 管理的进程树、引擎退出、端口释放、GPU 显存。

顺带覆盖 §17.5.1 的「终止 Supervisor / STRATA Server / 引擎」真实进程注入
（识别 + 恢复或安全停止）。

运行：python docs\\audit\\s17-3-4-jobobject-tree.py
前提：V2 守夜人已在跑（heartbeat.json version=v2）、引擎当前停止。

验收点：
  S1 启动：request start → healthy；记录引擎进程树（PID+PPID 链）与 server_pid；
  S2 Job 归属：kernel32.IsProcessInJob(NULL) 逐进程确认引擎树都在某个 Job 对象里；
  S3 显存加载态基线（nvidia-smi）；
  S4 硬杀 strata.exe（引擎）：心跳/FSM 识别异常并恢复（server_pid 更替或重载）；
  S5 硬杀 serve（Supervisor）：Job 对象连带收掉 strata/strata-vision（无孤儿），
     runner 识别并重载恢复；
  S6 收尾 stop：11501 释放、strata/serve/strata-vision 零残留、显存回落。

退出码 0 = 全 PASS；结果写 docs/audit/s17-3-4-jobobject-tree-results.json。
"""

import ctypes
import json
import os
import subprocess
import sys
import time

SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
RT = os.path.join(SKILL, "runtime")
REQ = os.path.join(RT, "request.json")
HB = os.path.join(RT, "heartbeat.json")
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(REPO, "docs", "audit", "s17-3-4-jobobject-tree-results.json")
ENGINE_NAMES = ("strata", "strata-vision", "serve")


def read_hb():
    try:
        with open(HB, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:
        return None


def write_req(action):
    payload = json.dumps({"action": action, "last_use": 0})
    # UTF-8 无 BOM（s17-3-2 教训：PS utf8 带 BOM 曾致 action 被无视）
    with open(REQ, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)


def wait_heart(pred, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        hb = read_hb()
        if hb and pred(hb):
            return time.time() - t0, hb
        time.sleep(2)
    return None, read_hb()


def engine_procs():
    out = []
    r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                       text=True, timeout=30)
    for line in (r.stdout or "").splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower().startswith(ENGINE_NAMES):
            try:
                out.append({"name": parts[0], "pid": int(parts[1])})
            except ValueError:
                pass
    return out


def proc_info(pid):
    """PPID + 名字（wmic 弃用后走 powershell Get-CimInstance）。"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').ParentProcessId" % pid],
        capture_output=True, text=True, timeout=30)
    try:
        ppid = int((r.stdout or "").strip())
    except ValueError:
        ppid = None
    return ppid


def proc_name(pid):
    """进程名（wmic 弃用后走 powershell Get-CimInstance）。"""
    if not pid:
        return None
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').Name" % pid],
        capture_output=True, text=True, timeout=30)
    return (r.stdout or "").strip() or None


def in_any_job(pid):
    """IsProcessInJob(handle, NULL) = 进程是否在任意 Job 对象内（kernel32）。"""
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        result = ctypes.c_int(0)
        if k32.IsProcessInJob(h, None, ctypes.byref(result)):
            return bool(result.value)
        return None
    finally:
        k32.CloseHandle(h)


def vram_mib():
    r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                        "--format=csv,noheader,nounits"],
                       capture_output=True, text=True, timeout=30)
    try:
        return int((r.stdout or "").strip().splitlines()[0])
    except (ValueError, IndexError):
        return None


def port_listening(port):
    r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, timeout=30)
    hits = [l for l in (r.stdout or "").splitlines()
            if ":%d " % port in l and "LISTENING" in l]
    return hits


def kill_pid(pid):
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   capture_output=True, text=True, timeout=30)


def tree_snapshot():
    procs = engine_procs()
    tree = []
    for p in procs:
        tree.append({"name": p["name"], "pid": p["pid"],
                     "ppid": proc_info(p["pid"]),
                     "in_job": in_any_job(p["pid"])})
    return tree


def fsm_state():
    for name in ("lifecycle_state.json", "lifecycle.json"):
        path = os.path.join(RT, name)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as fh:
                    return json.load(fh)
            except Exception:
                pass
    for root, _dirs, files in os.walk(RT):
        if "lifecycle_state.json" in files:
            try:
                with open(os.path.join(root, "lifecycle_state.json"),
                          "r", encoding="utf-8-sig") as fh:
                    return json.load(fh)
            except Exception:
                pass
    return None


results = []
notes = []


def record(rid, ok, detail):
    results.append({"id": rid, "pass": bool(ok), "detail": detail})
    print("%-28s %s %s" % (rid, "PASS" if ok else "FAIL", json.dumps(detail, ensure_ascii=False)))


def main():
    hb0 = read_hb()
    if not hb0 or hb0.get("watchdog_version") != "v2":
        print("ABORT: watchdog v2 not present")
        sys.exit(2)
    vram_idle0 = vram_mib()
    notes.append("vram_idle_before=%s" % vram_idle0)

    # ---- S1 启动
    write_req("start")
    sec, hb = wait_heart(lambda h: h.get("running") and h.get("healthy"), 420)
    tree = tree_snapshot() if sec else []
    record("S1-start-tree", sec is not None and len(tree) >= 2,
           {"start_sec": round(sec, 1) if sec else None,
            "server_pid": hb.get("server_pid") if hb else None,
            "tree": tree, "fsm": fsm_state()})

    # ---- S2 Job 归属
    job_ok = bool(tree) and all(p["in_job"] for p in tree)
    record("S2-all-in-job-object", job_ok,
           {"in_job": {p["name"]: p["in_job"] for p in tree}})

    # ---- S3 加载态显存
    vram_loaded = vram_mib()
    record("S3-vram-loaded", vram_loaded is not None,
           {"vram_loaded_mib": vram_loaded, "vram_idle_before_mib": vram_idle0})

    # ---- S4 硬杀引擎 strata.exe（名字含 .exe；vision 是另一个进程）
    strata = [p for p in tree if p["name"].lower().startswith("strata.")
              or p["name"].lower() == "strata"]
    s4 = {"killed": None, "detected": None, "recover_sec": None,
          "server_pid_after": None}
    if strata:
        kill_pid(strata[0]["pid"])
        s4["killed"] = strata[0]["pid"]
        t0 = time.time()
        detected = False
        while time.time() - t0 < 60:
            time.sleep(2)
            h = read_hb()
            if h and (not h.get("healthy") or not h.get("running")):
                detected = True
                break
        s4["detected"] = detected
        rsec, hb = wait_heart(lambda h: h.get("running") and h.get("healthy"), 300)
        s4["recover_sec"] = round(rsec, 1) if rsec else None
        s4["server_pid_after"] = hb.get("server_pid") if hb else None
    record("S4-kill-engine-detected-recovered",
           bool(s4["killed"]) and bool(s4["detected"]) and s4["recover_sec"],
           s4)

    # ---- S5 硬杀 Supervisor（serve.py 跑在 python.exe，名字不带 serve）：
    #      只杀 Supervisor 本体（不带 /T，真正考验 Job 对象连带收子进程），
    #      runner 随后自动重载。
    hb2 = read_hb() or {}
    sup_pid = hb2.get("server_pid")
    s5 = {"killed": None, "children_died": None, "orphans": None,
          "recover_sec": None, "server_pid_after": None,
          "supervisor_name": proc_name(sup_pid),
          "tree_before": tree_snapshot()}
    if sup_pid and proc_name(sup_pid):
        r = subprocess.run(["taskkill", "/F", "/PID", str(sup_pid)],
                           capture_output=True, text=True, timeout=30)
        s5["killed"] = sup_pid if r.returncode == 0 else None
        time.sleep(5)
        left = engine_procs()
        s5["children_died"] = not left
        s5["orphans"] = ["%s:%d" % (p["name"], p["pid"]) for p in left]
        rsec, hb = wait_heart(lambda h: h.get("running") and h.get("healthy"), 300)
        s5["recover_sec"] = round(rsec, 1) if rsec else None
        s5["server_pid_after"] = hb.get("server_pid") if hb else None
    record("S5-kill-supervisor-job-contains-and-reload",
           bool(s5["killed"]) and bool(s5["children_died"]) and s5["recover_sec"],
           s5)

    # ---- S6 收尾 stop：端口释放 + 零残留 + 显存回落
    write_req("stop")
    sec, hb = wait_heart(lambda h: not h.get("running") and not h.get("server_pid"), 240)
    time.sleep(3)
    left = engine_procs()
    port_ok = not port_listening(11501)
    time.sleep(20)                      # 等显存回落
    vram_after = vram_mib()
    s6 = {"stop_sec": round(sec, 1) if sec else None,
          "leftover": ["%s:%d" % (p["name"], p["pid"]) for p in left],
          "port_11501_listening": bool(port_listening(11501)),
          "vram_after_mib": vram_after, "vram_idle_before_mib": vram_idle0}
    record("S6-stop-ports-vram-clean",
           bool(sec) and not left and port_ok
           and (vram_after is None or vram_idle0 is None
                or vram_after <= vram_idle0 + 400),
           s6)

    all_pass = all(r["pass"] for r in results)
    doc = {"section": "17.3.4 (+17.5.1 real-process part)",
           "ts": time.strftime("%Y%m%d-%H%M%S"),
           "notes": notes, "all_pass": bool(all_pass), "checks": results}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
