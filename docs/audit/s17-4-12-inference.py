# -*- coding: utf-8 -*-
"""§17.4.1 + §17.4.2 实机验收：普通文本、多轮对话、工具调用、长文本、并发请求；
长时间 SSE（实时 chunk、首 chunk 延迟）、客户端断开与上游清理。
写 start 请求等 healthy → 逐项测 → 不停机（后续 17.4.3 复用）。
输出 docs/audit/s17-4-12-inference-results.json
"""
import json, os, statistics, sys, threading, time
import http.client

RT = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\runtime"
HB = os.path.join(RT, "heartbeat.json")
REQ = os.path.join(RT, "request.json")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "s17-4-12-inference-results.json")
RESULTS = []


def record(name, ok, detail):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%-28s %s %s" % (name, "PASS" if ok else "FAIL",
                           json.dumps(detail, ensure_ascii=False)[:300]), flush=True)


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


def chat(body, port=11500, timeout=180):
    """非流式请求 → (status, dict|None)。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(body),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        try:
            return resp.status, json.loads(data)
        except Exception:
            return resp.status, {"raw": data[:400].decode("utf-8", "replace")}
    finally:
        conn.close()


def content_of(r):
    try:
        return r["choices"][0]["message"].get("content") or ""
    except Exception:
        return ""


def sse_stream(body, port=11500, timeout=300, stop_after_chunks=None):
    """流式请求 → 统计 dict。stop_after_chunks 传入则收满 N chunk 后强断。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t0 = time.perf_counter()
    conn.request("POST", "/v1/chat/completions", json.dumps(body),
                 {"Content-Type": "application/json"})
    resp = conn.getresponse()
    first = None
    chunks = 0
    gaps = []
    prev = None
    finish = None
    text = []
    aborted = False
    while True:
        line = resp.fp.readline()
        if not line:
            break
        s = line.decode("utf-8", "replace").strip()
        now = time.perf_counter()
        if s.startswith("data:") and "[DONE]" not in s:
            if first is None:
                first = now - t0
            chunks += 1
            if prev is not None:
                gaps.append(now - prev)
            prev = now
            try:
                d = json.loads(s[5:].strip())
                ch = d.get("choices", [{}])
                delta = (ch[0].get("delta") or {}).get("content")
                if delta:
                    text.append(delta)
                fr = ch[0].get("finish_reason")
                if fr:
                    finish = fr
            except Exception:
                pass
            if stop_after_chunks is not None and chunks >= stop_after_chunks:
                aborted = True
                break
        if s == "data: [DONE]":
            break
    total = time.perf_counter() - t0
    conn.close()
    return {"ttft_s": round(first, 3) if first is not None else None,
            "chunks": chunks,
            "gap_p50_s": round(statistics.median(gaps), 3) if gaps else None,
            "gap_max_s": round(max(gaps), 3) if gaps else None,
            "finish_reason": finish,
            "total_s": round(total, 2),
            "text_len": len("".join(text)),
            "aborted": aborted}


# ---------------------------------------------------------------- S1 §17.4.1
def s1a_plain():
    st, r = chat({"messages": [{"role": "user", "content":
                   "用一句话说明什么是专利优先审查。"}], "max_tokens": 96})
    txt = content_of(r)
    record("S1a-plain-text", st == 200 and len(txt) > 10,
           {"status": st, "len": len(txt), "head": txt[:60]})


def s1b_multiturn():
    msgs = [{"role": "user", "content": "我叫小明，我最喜欢的数字是 47。请记住。"}]
    st1, _ = chat({"messages": msgs, "max_tokens": 48})
    msgs.append({"role": "assistant", "content": "好的，我记住了。"})
    msgs.append({"role": "user", "content": "我刚才说我叫什么名字？"})
    st2, r2 = chat({"messages": msgs, "max_tokens": 48})
    name_ok = "小明" in content_of(r2)
    msgs.append({"role": "assistant", "content": content_of(r2)})
    msgs.append({"role": "user", "content": "我最喜欢的数字是多少？只回答数字。"})
    st3, r3 = chat({"messages": msgs, "max_tokens": 32})
    num_ok = "47" in content_of(r3)
    record("S1b-multi-turn", st1 == 200 and st2 == 200 and st3 == 200
           and name_ok and num_ok,
           {"status": [st1, st2, st3], "name_ok": name_ok, "num_ok": num_ok,
            "ans2": content_of(r2)[:40], "ans3": content_of(r3)[:40]})


def s1c_tools():
    body = {
        "messages": [{"role": "user", "content":
                      "北京今天天气怎么样？请调用工具查询。"}],
        "tools": [{"type": "function", "function": {
            "name": "get_weather",
            "description": "查询城市当前天气",
            "parameters": {"type": "object", "properties": {
                "city": {"type": "string"}},
                "required": ["city"]}}}],
        "max_tokens": 128,
    }
    st, r = chat(body)
    msg = None
    try:
        msg = r["choices"][0]["message"]
    except Exception:
        pass
    calls = (msg or {}).get("tool_calls") or []
    name = calls[0]["function"]["name"] if calls else None
    record("S1c-tool-call", st == 200 and name == "get_weather",
           {"status": st, "tool_calls": len(calls), "name": name,
            "content_head": (content_of(r) or "")[:60]})


def s1d_long_text():
    para = ("SolidWorks 装配体干涉检查用于发现零部件之间的空间冲突，"
            "支持静态干涉、动态干涉与碰撞检测三种模式，"
            "可以在装配前评估配合关系并输出干涉报告。")
    long_text = para * 60          # ~4.4k 字
    body = {"messages": [{"role": "user", "content":
            "以下技术说明重复了多段，请用不超过 30 字概括其核心功能：\n" + long_text}],
            "max_tokens": 96}
    st, r = chat(body, timeout=240)
    txt = content_of(r)
    record("S1d-long-text", st == 200 and 5 < len(txt) < 120,
           {"status": st, "prompt_chars": len(long_text), "ans": txt[:80]})


def s1e_concurrent():
    prompts = ["用一句话介绍齿轮传动。",
               "用一句话介绍轴承的润滑方式。",
               "用一句话介绍螺栓预紧力。",
               "用一句话介绍焊接变形控制。"]
    out = {}

    def worker(i):
        st, r = chat({"messages": [{"role": "user", "content": prompts[i]}],
                      "max_tokens": 64}, timeout=240)
        out[i] = {"status": st, "len": len(content_of(r))}

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    t0 = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join(300)
    wall = round(time.perf_counter() - t0, 1)
    ok = len(out) == 4 and all(v["status"] == 200 and v["len"] > 5
                               for v in out.values())
    record("S1e-concurrent-4", ok, {"wall_s": wall, "results": out})


# ---------------------------------------------------------------- S2 §17.4.2
def s2a_long_sse():
    r = sse_stream({"messages": [{"role": "user", "content":
                    "从热处理工艺、材料选择、结构设计三方面，"
                    "各用两句话说明如何提高机械零件的疲劳寿命。"}],
                    "max_tokens": 300, "stream": True})
    ok = (r["finish_reason"] == "stop" and r["chunks"] > 20
          and r["text_len"] > 100 and r["ttft_s"] is not None
          and r["ttft_s"] < 15)
    record("S2a-long-sse", ok, r)


def s2b_disconnect_cleanup():
    r1 = sse_stream({"messages": [{"role": "user", "content":
                     "写一段 200 字的机械设计守则。"}],
                     "max_tokens": 400, "stream": True},
                    stop_after_chunks=3)
    time.sleep(2)
    # 客户端强断后：上游应清理，同端口下一请求立即可用
    st, r = chat({"messages": [{"role": "user", "content":
                  "回答一个字：好"}], "max_tokens": 16}, timeout=120)
    # 直连上游再确认服务本身健康
    st2, r2 = chat({"messages": [{"role": "user", "content":
                    "回答一个字：好"}], "max_tokens": 16}, port=11501,
                   timeout=120)
    ok = (r1["aborted"] and st == 200 and st2 == 200
          and len(content_of(r)) > 0)
    record("S2b-disconnect-cleanup", ok,
           {"abort": {k: r1[k] for k in ("chunks", "total_s")},
            "proxy_next": st, "direct_next": st2})


def s2c_hb_during():
    hb = read_hb()
    record("S2c-heartbeat-healthy",
           bool(hb and hb.get("running") and hb.get("healthy")),
           {"running": (hb or {}).get("running"),
            "healthy": (hb or {}).get("healthy"),
            "lease_hold": (hb or {}).get("lease_hold")})


if __name__ == "__main__":
    hb = read_hb() or {}
    if not (hb.get("running") and hb.get("healthy")):
        print("engine not healthy, writing start...", flush=True)
        write_req("start")
        sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
        print("start took %ss" % round(sec or -1, 1), flush=True)
        if not (hb and hb.get("healthy")):
            print("ABORT: engine never healthy", flush=True)
            json.dump({"aborted": True, "results": RESULTS},
                      open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            sys.exit(1)
    time.sleep(2)
    s1a_plain(); s1b_multiturn(); s1c_tools(); s1d_long_text(); s1e_concurrent()
    s2a_long_sse(); s2b_disconnect_cleanup(); s2c_hb_during()
    passed = sum(1 for x in RESULTS if x["ok"])
    res = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "passed": passed, "total": len(RESULTS), "results": RESULTS}
    json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("WROTE %s  %d/%d PASS" % (OUT, passed, len(RESULTS)), flush=True)
    sys.exit(0 if passed == len(RESULTS) else 1)
