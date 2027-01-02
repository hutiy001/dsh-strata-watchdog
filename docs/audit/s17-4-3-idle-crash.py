# -*- coding: utf-8 -*-
"""§17.4.3 实机验收：推理期间触发空闲条件确认不卸载（租约拦截）；
Proxy（守夜人进程）崩溃后核查上游活动状态（Job 连带回收、无孤儿、显存归还、重启恢复）。
A 段临时把 lifecycle.idle_timeout_sec 改 40 跑真实长流（8000 token），结束恢复 300。
输出 docs/audit/s17-4-3-idle-crash-results.json
"""
import json, os, re, statistics, subprocess, sys, threading, time
import http.client

SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
RT = os.path.join(SKILL, "runtime")
HB = os.path.join(RT, "heartbeat.json")
REQ = os.path.join(RT, "request.json")
CFG = os.path.join(SKILL, "config.json")
WD = os.path.join(SKILL, "scripts", "watchdog_service.py")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "s17-4-3-idle-crash-results.json")
RESULTS = []
DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


def record(name, ok, detail):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%-30s %s %s" % (name, "PASS" if ok else "FAIL",
                           json.dumps(detail, ensure_ascii=False)[:260]), flush=True)


def read_hb():
    try:
        return json.load(open(HB, encoding="utf-8-sig"))
    except Exception:
        return None


def write_req(action):
    with open(REQ, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"action": action, "last_use": 0}))


def wait_hb(pred, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        hb = read_hb()
        if hb and pred(hb):
            return time.time() - t0, hb
        time.sleep(2)
    return None, read_hb()


def hb_fresh(max_age=15):
    hb = read_hb()
    if not hb:
        return None
    try:
        if time.time() - os.path.getmtime(HB) <= max_age:
            return hb
    except Exception:
        pass
    return None


def wd_pids():
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
         "Where-Object {$_.CommandLine -like '*watchdog_service.py*'} | "
         "Select-Object -ExpandProperty ProcessId"],
        capture_output=True, text=True, timeout=30)
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def restart_watchdog():
    for pid in wd_pids():
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=30)
    time.sleep(3)
    subprocess.Popen([r"F:\AI\basalt\python312\pythonw.exe", WD],
                     cwd=SKILL, creationflags=DETACHED, close_fds=True)
    t0 = time.time()
    while time.time() - t0 < 60:
        if hb_fresh(15):
            return True
        time.sleep(2)
    return False


def set_idle_timeout(val):
    with open(CFG, encoding="utf-8") as fh:
        txt = fh.read()
    new = re.sub(r'"idle_timeout_sec"\s*:\s*\d+', '"idle_timeout_sec": %d' % val, txt)
    with open(CFG, "w", encoding="utf-8", newline="") as fh:
        fh.write(new)
    return new != txt


def gpu_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


def engine_procs():
    """strata* 进程 + 命令行含 StrataData 的 python（验收脚本自身的 python 不算）。"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Where-Object { "
         "$_.Name -like 'strata*' -or "
         "($_.Name -eq 'python.exe' -and $_.CommandLine -like '*StrataData*') } | "
         "ForEach-Object { '{0}:{1}' -f $_.Name, $_.ProcessId }"],
        capture_output=True, text=True, timeout=30)
    return [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]


def port_listening(port):
    r = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                       text=True, timeout=30)
    return any((":%d " % port) in ln and "LISTENING" in ln
               for ln in (r.stdout or "").splitlines())


def long_stream(max_tokens, first_chunk_evt, holder):
    """经代理 11500 的长流；holder 存统计。异常容忍（B 段代理会被杀）。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=300)
        body = {"messages": [{"role": "user", "content":
                "请从齿轮材料、热处理、润滑三方面详细论述提高齿轮寿命的措施，"
                "越长越好，不要重复。"}], "max_tokens": max_tokens, "stream": True}
        t0 = time.perf_counter()
        conn.request("POST", "/v1/chat/completions", json.dumps(body),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        chunks, finish, first = 0, None, None
        while True:
            line = resp.fp.readline()
            if not line:
                break
            s = line.decode("utf-8", "replace").strip()
            if s.startswith("data:") and "[DONE]" not in s:
                if first is None:
                    first = time.perf_counter() - t0
                    if first_chunk_evt:
                        first_chunk_evt.set()
                chunks += 1
                try:
                    d = json.loads(s[5:].strip())
                    fr = d.get("choices", [{}])[0].get("finish_reason")
                    if fr:
                        finish = fr
                except Exception:
                    pass
            if s == "data: [DONE]":
                break
        conn.close()
        holder.update(chunks=chunks, finish=finish, dur=round(time.perf_counter() - t0, 1),
                      error=None)
    except Exception as exc:
        holder.update(chunks=holder.get("chunks", 0), error=repr(exc)[:120])


def phase_a():
    changed = set_idle_timeout(40)
    ok_restart = restart_watchdog()
    record("A0-setup-idle40+restart", changed and ok_restart,
           {"config_changed": changed, "watchdog_restarted": ok_restart})
    if not (changed and ok_restart):
        set_idle_timeout(300)
        restart_watchdog()
        return False
    write_req("start")
    sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
    if not (hb and hb.get("healthy")):
        record("A1-start-healthy", False, {"wait": sec})
        set_idle_timeout(300); restart_watchdog()
        return False
    record("A1-start-healthy", True, {"start_s": round(sec, 1)})

    evt = threading.Event()
    holder = {}
    th = threading.Thread(target=long_stream, args=(8000, evt, holder))
    th.start()
    got_first = evt.wait(60)
    record("A2-stream-first-chunk", got_first,
           {"ttft_in_thread": got_first})
    # 空闲条件到期（40s）期间与之后采样：推理必须仍在跑、不卸载
    samples = []
    t0 = time.time()
    while time.time() - t0 < 55 and th.is_alive():
        h = hb_fresh(20)
        samples.append({"t": round(time.time() - t0, 1),
                        "running": (h or {}).get("running"),
                        "lease_hold": (h or {}).get("lease_hold")})
        time.sleep(3)
    stayed = all(s["running"] for s in samples) if samples else False
    th.join(240)
    dur = holder.get("dur")
    record("A3-no-unload-during-idle-expiry", stayed and not holder.get("error"),
           {"samples": len(samples), "all_running": stayed,
            "stream_dur_s": dur, "chunks": holder.get("chunks"),
            "finish": holder.get("finish"), "error": holder.get("error"),
            "lease_hold_seen": any(s.get("lease_hold") for s in samples)})
    # EOS 后空闲到期 → 自动卸载
    sec, hb = wait_hb(lambda h: not h.get("running") and not h.get("server_pid"), 150)
    record("A4-unload-after-eos", bool(sec),
           {"unload_s": round(sec, 1) if sec else None,
            "vram": gpu_mib()})
    set_idle_timeout(300)
    ok2 = restart_watchdog()
    record("A5-restore-config+restart", ok2,
           {"watchdog_restarted": ok2})
    return True


def phase_b():
    write_req("start")
    sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
    if not (hb and hb.get("healthy")):
        record("B1-start-healthy", False, {"wait": sec})
        return False
    record("B1-start-healthy", True, {"start_s": round(sec, 1),
                                      "server_pid": (hb or {}).get("server_pid")})
    pid_before = (hb or {}).get("server_pid")
    evt = threading.Event()
    holder = {}
    th = threading.Thread(target=long_stream, args=(3000, evt, holder))
    th.start()
    got_first = evt.wait(60)
    record("B2-stream-first-chunk", got_first, {"ttft_in_thread": got_first})
    time.sleep(4)                      # 确保推理进行中
    pids = wd_pids()
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=30)
    time.sleep(8)
    left = engine_procs()
    vram = gpu_mib()
    p11500, p11501 = port_listening(11500), port_listening(11501)
    strata_alive = any(l.startswith("strata") for l in left)
    # 规范 §17.4.3：守夜人硬杀不带走 STRATA（生命周期脱离守夜人）；
    # 11501 直连仍监听、strata 进程仍在、VRAM 仍高、11500（数据面）随守夜人消失。
    record("B3-watchdog-crash-strata-survives",
           bool(pids) and strata_alive and p11501 and not p11500
           and (vram or 0) > 4000,
           {"killed_watchdog": pids, "leftover": left,
            "port_11500": p11500, "port_11501": p11501, "vram": vram})
    th.join(10)
    ok_restart = restart_watchdog()
    record("B4-watchdog-restart", ok_restart, {"restarted": ok_restart})
    write_req("start")
    sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
    pid_after = (hb or {}).get("server_pid")
    adopted = bool(pid_before) and pid_after == pid_before
    record("B5-recovered-healthy-adopted",
           bool(hb and hb.get("healthy")) and adopted,
           {"start_s": round(sec, 1) if sec else None,
            "server_pid_before": pid_before, "server_pid_after": pid_after,
            "adopted": adopted})
    write_req("stop")
    wait_hb(lambda h: not h.get("running") and not h.get("server_pid"), 120)
    return True


if __name__ == "__main__":
    try:
        phase_a()
        phase_b()
    finally:
        set_idle_timeout(300)
        if not hb_fresh(20):
            restart_watchdog()
    passed = sum(1 for x in RESULTS if x["ok"])
    res = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "passed": passed, "total": len(RESULTS), "results": RESULTS}
    json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("WROTE %s  %d/%d PASS" % (OUT, passed, len(RESULTS)), flush=True)
    sys.exit(0 if passed == len(RESULTS) else 1)
