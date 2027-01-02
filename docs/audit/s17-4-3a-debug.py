# -*- coding: utf-8 -*-
"""A4 诊断：EOS 后 idle_timeout(40s) 到期应自动卸载。逐 2s 采样心跳 110s，
记录 idle_sec/idle_remaining/lease_hold/running，定位卸载未发生的原因。
输出 docs/audit/s17-4-3a-debug.json
"""
import json, os, re, subprocess, sys, threading, time
import http.client

SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
RT = os.path.join(SKILL, "runtime")
HB = os.path.join(RT, "heartbeat.json")
REQ = os.path.join(RT, "request.json")
CFG = os.path.join(SKILL, "config.json")
WD = os.path.join(SKILL, "scripts", "watchdog_service.py")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "s17-4-3a-debug.json")
DETACHED = 0x00000008 | 0x00000200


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


def stream_once(max_tokens, holder):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=300)
        body = {"messages": [{"role": "user", "content":
                "请详细论述机械设计中公差配合的选择原则，越具体越好。"}],
                "max_tokens": max_tokens, "stream": True}
        t0 = time.perf_counter()
        conn.request("POST", "/v1/chat/completions", json.dumps(body),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        chunks, finish = 0, None
        while True:
            line = resp.fp.readline()
            if not line:
                break
            s = line.decode("utf-8", "replace").strip()
            if s.startswith("data:") and "[DONE]" not in s:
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
        holder.update(chunks=chunks, finish=finish,
                      dur=round(time.perf_counter() - t0, 1), error=None)
    except Exception as exc:
        holder.update(error=repr(exc)[:150])


def gpu_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


ADMIN_TOKEN_FILE = os.path.join(RT, "admin_token")


def admin_leases():
    """GET /admin/v2/leases（127.0.0.1:11502，Bearer token）。"""
    try:
        tok = open(ADMIN_TOKEN_FILE, encoding="utf-8-sig").read().strip()
        conn = http.client.HTTPConnection("127.0.0.1", 11502, timeout=5)
        conn.request("GET", "/admin/v2/leases", headers={"Authorization": "Bearer " + tok})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8", "replace"))
        conn.close()
        if isinstance(data, dict) and "leases" not in data and "snapshot" in data:
            data = data["snapshot"]
        return data
    except Exception as exc:
        return {"error": repr(exc)[:120]}


def admin_status():
    """GET /admin/v2/status（含数据面 events）。"""
    try:
        tok = open(ADMIN_TOKEN_FILE, encoding="utf-8-sig").read().strip()
        conn = http.client.HTTPConnection("127.0.0.1", 11502, timeout=5)
        conn.request("GET", "/admin/v2/status", headers={"Authorization": "Bearer " + tok})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8", "replace"))
        conn.close()
        return data
    except Exception as exc:
        return {"error": repr(exc)[:120]}


if __name__ == "__main__":
    out = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        out["config_changed"] = set_idle_timeout(40)
        out["restart"] = restart_watchdog()
        write_req("start")
        sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
        out["start_s"] = round(sec, 1) if sec else None
        assert hb and hb.get("healthy"), "engine never healthy"

        holder = {}
        th = threading.Thread(target=stream_once, args=(2000, holder))
        t0 = time.time()
        th.start()
        th.join(180)
        out["stream"] = holder
        eos_at = time.time()
        time.sleep(3)
        st = admin_status()
        dpd = ((st or {}).get("snapshot") or {}).get("data_plane") or {}
        out["dp"] = {"events": dpd.get("events", [])[-20:],
                     "metrics": dpd.get("metrics", {})}

        samples = []
        unloaded = None
        while time.time() - eos_at < 40:
            h = hb_fresh(25)
            s = {"t": round(time.time() - eos_at, 1),
                 "running": (h or {}).get("running"),
                 "idle_sec": (h or {}).get("idle_sec"),
                 "idle_remaining": (h or {}).get("idle_remaining_sec"),
                 "lease_hold": (h or {}).get("lease_hold"),
                 "blocking": (h or {}).get("blocking_leases")}
            if int(s["t"]) % 6 < 2.5:
                ls = admin_leases()
                snap = ls.get("leases") if isinstance(ls, dict) else None
                if isinstance(snap, dict) and not snap.get("error"):
                    leases = snap.get("leases") or []
                    s["admin_blocking_count"] = snap.get("blocking_count",
                                                         len([l for l in leases if isinstance(l, dict) and l.get("state") != "RELEASED"]))
                    s["admin_leases"] = [{"lease_id": (l.get("lease_id") or "?")[-8:],
                                          "state": l.get("state"),
                                          "client": l.get("client_state"),
                                          "upstream": l.get("upstream_state"),
                                          "src": l.get("source_class"),
                                          "rec_prot": l.get("recovery_protected_until")}
                                         for l in leases if isinstance(l, dict)]
                else:
                    s["admin_error"] = repr(snap or ls)[:120]
            if s["running"] is False and unloaded is None:
                unloaded = s["t"]
            samples.append(s)
            if s["running"] is False and time.time() - eos_at > 30:
                break
            time.sleep(2)
        out["unloaded_at_s"] = unloaded
        out["samples"] = samples
        out["vram"] = gpu_mib()
        out["unload_ok"] = unloaded is not None
    finally:
        write_req("stop")
        wait_hb(lambda h: not h.get("running") and not h.get("server_pid"), 120)
        set_idle_timeout(300)
        restart_watchdog()
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("unloaded_at=%s  samples=%d  vram=%s" %
          (out.get("unloaded_at_s"), len(out.get("samples", [])), out.get("vram")), flush=True)
    last = out.get("samples", [])[-3:]
    for s in last:
        print(s, flush=True)
