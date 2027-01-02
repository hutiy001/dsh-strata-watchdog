# -*- coding: utf-8 -*-
"""§17.3.3 + §17.4.3 推理租约保护实测：
1) 热改部署位 config：idle_timeout_sec=20、cpu_activity_delta_sec=1e9（CPU 信号失明 →
   推理期间引擎在空闲判定上"看起来"完全闲置）；
2) 起长流式推理（max_tokens=8000，约 80-90s）贯穿 idle 超时窗口；
3) 断言推理全程 running=true（Inference Lease 阻止空闲卸载）；
4) 推理结束后静置 ~35s，断言 running=false（无租约时空闲卸载正常执行）；
5) finally 恢复 config（idle_timeout_sec=300、cpu_activity_delta_sec=0.05）。
输出 docs/audit/s17-lease-test-results.json
"""
import json, os, sys, time, urllib.request, http.client

SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
CFG = os.path.join(SKILL, "config.json")
HB = os.path.join(SKILL, "runtime", "heartbeat.json")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "s17-lease-test-results.json")

def read_hb():
    for _ in range(3):
        try:
            return json.load(open(HB, encoding="utf-8-sig"))
        except Exception:
            time.sleep(1)
    return {}

def wait_healthy(timeout=420):
    t0 = time.time()
    while time.time() - t0 < timeout:
        hb = read_hb()
        if hb.get("running") and hb.get("healthy"):
            return True
        time.sleep(3)
    return False

def patch_cfg(**kw):
    cfg = json.load(open(CFG, encoding="utf-8-sig"))
    old = {k: cfg.get("lifecycle", {}).get(k) for k in kw}
    cfg.setdefault("lifecycle", {}).update(kw)
    tmp = CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG)
    return old

def restore_cfg(old):
    cfg = json.load(open(CFG, encoding="utf-8-sig"))
    cfg["lifecycle"].update({k: v for k, v in old.items() if v is not None})
    tmp = CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG)

def long_stream(max_tokens=8000):
    conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=600)
    body = {"messages": [{"role": "user",
                          "content": "请从盘古开天辟地讲起，把中国神话体系里的大神谱系完整叙述一遍，尽量长。"}],
            "max_tokens": max_tokens, "stream": True}
    conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
    resp = conn.getresponse()
    t0 = time.perf_counter()
    samples = []
    chunks = 0
    while True:
        line = resp.fp.readline()
        if not line:
            break
        if line.startswith(b"data:") and b"[DONE]" not in line:
            chunks += 1
            if chunks % 100 == 0:
                hb = read_hb()
                samples.append({"at_s": round(time.perf_counter() - t0, 1),
                                "running": hb.get("running"),
                                "healthy": hb.get("healthy"),
                                "idle_remaining": hb.get("idle_remaining_sec")})
        if line.strip() == b"data: [DONE]":
            break
    conn.close()
    return {"chunks": chunks, "total_s": round(time.perf_counter() - t0, 1), "samples": samples}

def touch_last_use():
    """BOM-less 写 request.json：action=start（保持期望运行态）+ last_use=now
    （模拟真实客户端请求刷新活动信号；否则 idle 判定从就绪时刻起算）。"""
    req = json.load(open(os.path.join(SKILL, "runtime", "request.json"), encoding="utf-8-sig")) \
        if os.path.exists(os.path.join(SKILL, "runtime", "request.json")) else {}
    req.update({"action": "start", "last_use": time.time()})
    tmp = os.path.join(SKILL, "runtime", "request.json") + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(SKILL, "runtime", "request.json"))

def fsm_unload_events():
    """读 lifecycle_state.json 的 model.history，返回 [(event, at)]。"""
    p = os.path.join(SKILL, "runtime", "lifecycle_state.json")
    st = json.load(open(p, encoding="utf-8-sig"))
    return [(h["event"], h["at"]) for h in st.get("model", {}).get("history", [])]

def main():
    if not wait_healthy():
        print("TIMEOUT waiting healthy; reload via request.json first", flush=True)
        sys.exit(2)
    print("healthy, patching config", flush=True)
    old = patch_cfg(idle_timeout_sec=20, cpu_activity_delta_sec=1e9)
    result = {"old_cfg": old, "idle_timeout_tested": 20}
    try:
        time.sleep(6)  # 等 runner 热加载
        touch_last_use()
        time.sleep(5)  # 等 runner 消费 last_use（activity=now）
        hb = read_hb()
        result["engine_up_before_stream"] = bool(hb.get("running"))
        if not result["engine_up_before_stream"]:
            print("engine down before stream — aborting run", flush=True)
            json.dump(result, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            sys.exit(3)
        hist_before = fsm_unload_events()
        t_stream = time.time()
        r = long_stream()
        hist_after = fsm_unload_events()
        unload_during = [(e, a) for e, a in hist_after[len(hist_before):]
                         if e in ("unload", "unloaded", "unload_request")]
        result["unload_events_during_stream"] = unload_during
        result["stream_window_s"] = round(time.time() - t_stream, 1)
        result["long_stream"] = r
        bad = [s for s in r["samples"] if not s.get("running")]
        result["lease_protection_pass"] = (r["chunks"] > 50 and not bad
                                           and not result.get("unload_events_during_stream"))
        print("long stream done:", r["chunks"], "chunks,", r["total_s"], "s; violation:",
              bad, "unloads:", result.get("unload_events_during_stream"), flush=True)
        # 静置等空闲卸载（idle_timeout=20s）
        t0 = time.time()
        unloaded = False
        while time.time() - t0 < 90:
            time.sleep(3)
            hb = read_hb()
            if not hb.get("running"):
                unloaded = True
                break
        result["idle_unload_after_inference"] = {"unloaded": unloaded,
                                                 "waited_s": round(time.time() - t0, 1)}
        print("idle unload after inference:", unloaded, flush=True)
    finally:
        restore_cfg(old)
        print("config restored", flush=True)
    json.dump(result, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("WROTE", OUT, flush=True)

main()
