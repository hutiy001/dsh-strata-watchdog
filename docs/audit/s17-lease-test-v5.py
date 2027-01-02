# -*- coding: utf-8 -*-
"""§17.4.3 推理租约保护 v5：idle_timeout=40s，期限真正落在长推理中途。
预期：租约 blocking → runner 推迟卸载（心跳 lease_hold=true），推理完整完成；
推理结束后租约释放 → 引擎正常自动卸载（FSM + VRAM 归还）。
"""
import json, shutil, subprocess, time, http.client, urllib.request

SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
RT = SKILL + r"\runtime"
CFG = SKILL + r"\config.json"
OUT = r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit\s17-lease-test-v5-results.json"
req = RT + r"\request.json"
hb_f = RT + r"\heartbeat.json"
res = {}

def write_req(o):
    with open(req, "wb") as f:
        f.write(json.dumps(o).encode("utf-8"))

def read_hb():
    try:
        with open(hb_f, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}

def wait_hb(pred, sec):
    t0 = time.time()
    while time.time() - t0 < sec:
        time.sleep(3)
        hb = read_hb()
        if hb and pred(hb):
            return True
    return False

def vram():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15)
        return int(out.stdout.strip().splitlines()[0])
    except Exception:
        return None

def leases():
    try:
        with urllib.request.urlopen("http://127.0.0.1:11502/leases", timeout=5) as r:
            return json.load(r)
    except Exception:
        return {}

# --- 1. 备份并压短 idle_timeout（CPU 致盲沿用 v4：最坏情形，仅租约能救）---
cfg = json.load(open(CFG, encoding="utf-8-sig"))
bak = CFG + ".bak-v5"
shutil.copyfile(CFG, bak)
cfg.setdefault("lifecycle", {})["idle_timeout_sec"] = 40
cfg["lifecycle"]["cpu_activity_delta_sec"] = 1e9
tmp = CFG + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
shutil.move(tmp, CFG)
res["idle_timeout"] = 40

try:
    # --- 2. 冷加载 ---
    write_req({"action": "start", "last_use": 0,
               "model_key": "qwen4-gsq-rco-uncensored-iq3xs"})
    res["loaded"] = wait_hb(lambda h: h.get("running") and h.get("healthy"), 420)
    if not res["loaded"]:
        raise SystemExit("load failed")
    res["vram_loaded"] = vram()

    # --- 3. 长推理（8000 token，约 60-100s > 40s 期限）---
    conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=300)
    body = json.dumps({"messages": [{"role": "user", "content": "写一篇关于分布式系统一致性的超长技术文章，尽量详尽，不要提前结束。"}],
                       "max_tokens": 8000, "stream": True, "temperature": 0.7})
    lease_hold_seen = False
    unload_during = False
    chunks = 0
    t0 = time.time()
    conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
    resp = conn.getresponse()
    for line in resp:
        if line.startswith(b"data:") and b"[DONE]" not in line:
            chunks += 1
        hb = read_hb()
        ls = leases()
        lp = ls.get("leases") if isinstance(ls.get("leases"), dict) else {}
        hold = bool(hb.get("lease_hold")) and hb.get("running")
        blk = lp.get("blocking_count")
        if hold:
            lease_hold_seen = True
        if hold and blk:
            res.setdefault("hold_evidence", []).append(
                {"t": round(time.time() - t0, 1), "blocking": blk,
                 "idle_sec": hb.get("idle_sec"), "running": hb.get("running")})
        if not hb.get("running"):
            unload_during = True
    res["stream_sec"] = round(time.time() - t0, 1)
    res["chunks"] = chunks
    res["lease_hold_seen"] = lease_hold_seen
    res["lease_hold_samples"] = len(res.get("hold_evidence", []))
    res["unload_during_inference"] = unload_during

    # --- 4. 推理结束后：租约释放 → 自动卸载应发生 ---
    res["unloaded_after"] = wait_hb(lambda h: not h.get("running"), 180)
    res["vram_after_unload"] = vram()
    try:
        with open(RT + r"\lifecycle_state.json", encoding="utf-8-sig") as f:
            st = json.load(f)
        hist = (st.get("model") or {}).get("history") or []
        res["fsm_tail"] = [x.get("event") or x.get("to") or str(x) for x in hist[-6:]]
    except Exception as exc:
        res["fsm_tail_err"] = str(exc)
finally:
    # --- 5. 恢复配置 ---
    shutil.copyfile(bak, CFG)

json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("WROTE", OUT, flush=True)
print(json.dumps(res, ensure_ascii=False)[:1200], flush=True)
