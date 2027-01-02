# -*- coding: utf-8 -*-
"""§18 量化性能实测：TTFT 双路对比（V2 代理 11500 vs 上游直连 11501≈V1 路径）、
SSE 首 chunk/间隔/完整性/中断清理、GPU 采样。等心跳 healthy 后开测，纯 stdlib。
输出 docs/audit/s18-perf-results.json
"""
import json, statistics, subprocess, sys, time, urllib.request, http.client, os

RT = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime"
HB = os.path.join(RT, "heartbeat.json")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "s18-perf-results.json")

def wait_healthy(timeout=600):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            hb = json.load(open(HB, encoding="utf-8"))
            if hb.get("running") and hb.get("healthy"):
                return True
        except Exception:
            pass
        time.sleep(3)
    return False

def gpu_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10)
        used, total = r.stdout.strip().splitlines()[0].split(", ")
        return int(used)
    except Exception:
        return None

def chat(port, body, timeout=120):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t0 = time.perf_counter()
    conn.request("POST", "/v1/chat/completions", json.dumps(body),
                 {"Content-Type": "application/json"})
    resp = conn.getresponse()
    first_tok = None
    if body.get("stream"):
        chunks, intervals = 0, []
        prev = None
        finish = None
        while True:
            line = resp.fp.readline()
            if not line:
                break
            s = line.decode("utf-8", "replace").strip()
            now = time.perf_counter()
            if first_tok is None and s.startswith("data:") and "[DONE]" not in s:
                first_tok = now - t0
            if s.startswith("data:") and "[DONE]" not in s:
                chunks += 1
                if prev is not None:
                    intervals.append(now - prev)
                prev = now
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
        return {"ttft_s": first_tok, "chunks": chunks,
                "chunk_gap_p50_s": statistics.median(intervals) if intervals else None,
                "finish_reason": finish, "total_s": time.perf_counter() - t0}
    else:
        data = resp.read()
        conn.close()
        return {"ttft_s": time.perf_counter() - t0, "status": resp.status,
                "usage": json.loads(data).get("usage")}

PROMPT = {"messages": [{"role": "user", "content": "用一句话介绍 SolidWorks 的装配体干涉检查功能。"}]}

def bench_ttft(port, n=5):
    times = []
    for i in range(n):
        b = dict(PROMPT); b["max_tokens"] = 8; b["stream"] = False
        r = chat(port, b)
        times.append(r["ttft_s"])
        print(f"  port{port} #{i+1}: {r['ttft_s']:.3f}s", flush=True)
        time.sleep(1)
    return {"n": n, "p50_s": round(statistics.median(times), 3),
            "p95_s": round(sorted(times)[int(0.95 * (n - 1))], 3),
            "min_s": round(min(times), 3), "max_s": round(max(times), 3)}

def bench_sse(port):
    b = dict(PROMPT); b["max_tokens"] = 48; b["stream"] = True
    r = chat(port, b)
    print(f"  port{port} SSE: ttft={r['ttft_s']}, chunks={r['chunks']}, finish={r['finish_reason']}", flush=True)
    return r

def sse_abort_recover():
    """客户端中途断开，随后确认服务端可继续服务（上游清理不阻塞新请求）。"""
    conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=60)
    b = dict(PROMPT); b["max_tokens"] = 200; b["stream"] = True
    conn.request("POST", "/v1/chat/completions", json.dumps(b), {"Content-Type": "application/json"})
    resp = conn.getresponse()
    got = 0
    t0 = time.perf_counter()
    while got < 3:
        line = resp.fp.readline()
        if not line:
            break
        if line.startswith(b"data:") and b"[DONE]" not in line:
            got += 1
    conn.close()  # 中途断开
    abort_at = round(time.perf_counter() - t0, 2)
    time.sleep(2)
    b2 = dict(PROMPT); b2["max_tokens"] = 8; b2["stream"] = False
    r = chat(11500, b2, timeout=60)
    return {"abort_after_chunks": got, "abort_at_s": abort_at,
            "next_request_ok": r.get("status") == 200, "next_ttft_s": round(r["ttft_s"], 3)}

if not wait_healthy():
    print("TIMEOUT waiting healthy", flush=True); sys.exit(1)
print("engine healthy, GPU loaded =", gpu_mib(), "MiB", flush=True)
time.sleep(3)
res = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
       "gpu_loaded_mib": gpu_mib(),
       "ttft_v2_proxy_11500": bench_ttft(11500),
       "ttft_direct_11501_v1path": bench_ttft(11501),
       "sse_v2_proxy_11500": bench_sse(11500),
       "sse_direct_11501_v1path": bench_sse(11501),
       "sse_abort_recover": sse_abort_recover(),
       "gpu_after_mib": gpu_mib()}
json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("WROTE", OUT, flush=True)
print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
