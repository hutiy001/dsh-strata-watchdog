# -*- coding: utf-8 -*-
"""§17.4.1/4.2 实机验收：真实模型窗口下的推理矩阵与长 SSE。

4.1 普通文本 / 多轮对话 / 工具调用 / 长文本 / 并发请求
4.2 长时间 SSE（TTFT、chunk 间隔、finish）、客户端断开与上游清理

用法：python docs/audit/s17-4-1-4-2-real-model.py
输出：docs/audit/s17-4-1-4-2-results.json（exit 0 = 全 PASS）
"""
import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "s17-4-1-4-2-results.json")
SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
HB = os.path.join(SKILL, "runtime", "heartbeat.json")
REQ = os.path.join(SKILL, "runtime", "request.json")
WD = os.path.join(SKILL, "scripts", "watchdog_service.py")
ADMIN_TOKEN_FILE = os.path.join(SKILL, "runtime", "admin_token")
DETACHED = 0x00000008

RESULTS = []


def record(name, ok, **detail):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%-42s %s %s" % (name, "PASS" if ok else "FAIL",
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


def chat(body, timeout=300):
    """非流式 /v1/chat/completions，返回 (status, dict, dur)。"""
    conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=timeout)
    t0 = time.perf_counter()
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(body),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        dur = time.perf_counter() - t0
        try:
            data = json.loads(raw)
        except Exception:
            data = {"_raw": raw[:200]}
        return resp.status, data, dur
    finally:
        conn.close()


def sse(body, holder, stop_after_chunks=None, timeout=300):
    """流式请求；holder 存统计。stop_after_chunks=N 时读 N 个 chunk 后硬断。"""
    try:
        s = socket.create_connection(("127.0.0.1", 11500), timeout=timeout)
        payload = json.dumps(body).encode()
        req = ("POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               "Content-Type: application/json\r\n"
               f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload
        t0 = time.perf_counter()
        s.sendall(req)
        buf = b""
        chunks, first, last, intervals, finish = 0, None, None, [], None
        while True:
            piece = s.recv(65536)
            if not piece:
                break
            now = time.perf_counter() - t0
            if first is None:
                first = now
            elif last is not None:
                intervals.append(round(now - last, 4))
            last = now
            buf += piece
            chunks += piece.count(b"data: {")
            if stop_after_chunks is not None and chunks >= stop_after_chunks:
                s.close()          # 硬断（不读完，不发 FIN 前的剩余数据消费）
                holder.update(closed_at_chunk=chunks, ttft=first,
                              dur=round(now, 2), aborted=True)
                return
            if b"data: [DONE]" in piece:
                break
        s.close()
        for line in buf.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if line.startswith("data: ") and line != "data: [DONE]":
                try:
                    d = json.loads(line[6:])
                    fr = (d.get("choices") or [{}])[0].get("finish_reason")
                    if fr:
                        finish = fr
                except Exception:
                    pass
        intervals.sort()
        n = len(intervals)
        holder.update(chunks=chunks, ttft=round(first, 3) if first is not None else None,
                      finish=finish, dur=round(last, 2) if last else None,
                      int_p50=intervals[n // 2] if n else None,
                      int_p95=intervals[int(n * 0.95)] if n else None,
                      aborted=False)
    except Exception as exc:
        holder.update(error=repr(exc)[:160])


def admin_leases():
    try:
        tok = open(ADMIN_TOKEN_FILE, encoding="utf-8-sig").read().strip()
        conn = http.client.HTTPConnection("127.0.0.1", 11502, timeout=5)
        conn.request("GET", "/admin/v2/leases", headers={"Authorization": "Bearer " + tok})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8", "replace"))
        conn.close()
        snap = data.get("leases") if isinstance(data, dict) else None
        if isinstance(snap, dict):
            return snap
    except Exception as exc:
        return {"error": repr(exc)[:120]}
    return {}


def gpu_mib():
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


LONG_TEXT = []
for i in range(1, 13):
    LONG_TEXT.append(
        "第%d段：齿轮传动系统的可靠性取决于材料选择、齿面硬化工艺与润滑管理三者的匹配。"
        "渗碳淬火齿轮心部硬度应控制在 HRC32-40，齿面有效硬化层深度约为模数的 0.15-0.25 倍。"
        "喷油润滑的油温每升高 10 摄氏度，矿物油氧化速度约翻一倍，因此大型减速机普遍将油温"
        "报警阈值设定在 65 摄氏度。第%d段的关键数字是 %d。" % (i, i, 40 + i * 7))


def phase_41():
    # ---- 4.1a 普通文本（非流式 + usage + finish）
    st, d, dur = chat({"messages": [{"role": "user",
                                     "content": "用一句话说明什么是渐开线齿轮。"}],
                       "max_tokens": 120, "stream": False})
    text = ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    usage = d.get("usage") or {}
    record("T41a-plain-text", st == 200 and bool(text) and usage.get("completion_tokens", 0) > 0,
           status=st, dur=round(dur, 2), chars=len(text),
           usage={k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
           head=text[:60])

    # ---- 4.1b 多轮对话（上下文保持）
    st1, d1, _ = chat({"messages": [{"role": "user",
                                     "content": "记住暗号：蓝鲸7号。只回复：收到。"}],
                       "max_tokens": 30})
    st2, d2, _ = chat({"messages": [
        {"role": "user", "content": "记住暗号：蓝鲸7号。只回复：收到。"},
        {"role": "assistant", "content": ((d1.get("choices") or [{}])[0].get("message")
                                          or {}).get("content", "收到")},
        {"role": "user", "content": "暗号是什么？只回答暗号本身，不要多余的话。"}],
        "max_tokens": 40})
    ans = ((d2.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    record("T41b-multi-turn", st1 == 200 and st2 == 200 and "蓝鲸" in ans,
           status=(st1, st2), answer_head=ans[:40])

    # ---- 4.1c 工具调用（OpenAI tools 字段）
    tools = [{"type": "function", "function": {
        "name": "get_weather", "description": "查询城市当前天气",
        "parameters": {"type": "object", "properties": {
            "city": {"type": "string"}}, "required": ["city"]}}}]
    st, d, _ = chat({"messages": [{"role": "user",
                                   "content": "请调用工具查询北京的天气。"}],
                     "max_tokens": 200, "tools": tools, "tool_choice": "auto"})
    msg = (d.get("choices") or [{}])[0].get("message") or {}
    tcs = msg.get("tool_calls")
    emitted = bool(tcs)
    shape_ok = True
    if emitted:
        tc = tcs[0]
        shape_ok = (tc.get("function", {}).get("name") == "get_weather"
                    and "city" in (tc.get("function", {}).get("arguments") or "{}"))
    record("T41c-tool-call", st == 200 and (emitted and shape_ok),
           status=st, emitted=emitted, shape_ok=shape_ok,
           tc_name=(tcs or [{}])[0].get("function", {}).get("name"),
           args=((tcs or [{}])[0].get("function", {}) or {}).get("arguments"),
           content_head=(msg.get("content") or "")[:80])

    # ---- 4.1d 长文本（约 6-7K tokens 提示 + 跨段检索）
    prompt = "\n".join(LONG_TEXT) + "\n\n以上共 12 段。请只回答：第9段的关键数字是多少？"
    st, d, dur = chat({"messages": [{"role": "user", "content": prompt}],
                       "max_tokens": 60})
    ans = ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    ptoks = (d.get("usage") or {}).get("prompt_tokens")
    record("T41d-long-text", st == 200 and "103" in ans,
           status=st, dur=round(dur, 2), prompt_tokens=ptoks, answer_head=ans[:60])

    # ---- 4.1e 并发请求（3 路）
    outs = [None, None, None]

    def one(i, q):
        try:
            st, d, dur = chat({"messages": [{"role": "user", "content": q}],
                               "max_tokens": 80}, timeout=120)
            txt = ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            outs[i] = {"status": st, "dur": round(dur, 2), "chars": len(txt)}
        except Exception as exc:
            outs[i] = {"status": 0, "error": repr(exc)[:120]}

    ths = [threading.Thread(target=one, args=(i, q)) for i, q in enumerate([
        "一句话介绍螺栓预紧力。",
        "一句话介绍轴承游隙。",
        "一句话介绍齿轮模数。"])]
    t0 = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join(150)
    wall = round(time.perf_counter() - t0, 2)
    ok = all(o and o.get("status") == 200 and o.get("chars", 0) > 0 for o in outs)
    record("T41e-concurrent-x3", ok, wall=wall, results=outs)


def phase_42():
    # ---- 4.2a 长时间 SSE
    h = {}
    sse({"messages": [{"role": "user", "content":
                       "请从齿轮材料、热处理、润滑三方面详细论述提高齿轮寿命的措施，越长越好。"}],
         "max_tokens": 3000, "stream": True}, h)
    ok = (not h.get("error") and h.get("finish") in ("stop", "length")
          and (h.get("chunks") or 0) > 500 and h.get("ttft") is not None)
    record("T42a-long-sse", ok, **h)

    # ---- 4.2b 客户端中途断开 → 上游清理不阻塞新请求
    h2 = {}
    sse({"messages": [{"role": "user", "content": "写一篇 2000 字的齿轮失效分析。"}],
         "max_tokens": 3000, "stream": True}, h2, stop_after_chunks=15)
    aborted = h2.get("aborted") is True
    # 断开后立刻发新请求（非流式短问答）
    st, d, dur = chat({"messages": [{"role": "user", "content": "1+1=?只回答数字。"}],
                       "max_tokens": 20}, timeout=60)
    txt = ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    # 租约状态：中途断开应进入保守保护（unknown），但不应阻塞新请求（上面已证）
    time.sleep(2)
    snap = admin_leases()
    leases = snap.get("leases") or []
    unknown = [l for l in leases if isinstance(l, dict)
               and l.get("state") == "ACTIVE" and l.get("upstream_state") == "unknown"]
    record("T42b-mid-stream-abort-cleanup",
           aborted and st == 200 and "2" in txt,
           abort=h2, new_req_status=st, new_req_dur=round(dur, 2),
           unknown_protected=len(unknown), blocking=snap.get("blocking_count"))

    # ---- 4.2c EOS 后客户端关闭（回归 §17.4.3 bug #7：不进 600s 宽限）
    before = {l.get("lease_id") for l in (admin_leases().get("leases") or [])
              if isinstance(l, dict)}
    h3 = {}
    sse({"messages": [{"role": "user", "content": "写一段 100 字的齿轮油选择建议。"}],
         "max_tokens": 300, "stream": True}, h3)   # 读到 [DONE] 后正常关闭
    time.sleep(3)
    snap = admin_leases()
    leases = [l for l in (snap.get("leases") or []) if isinstance(l, dict)]
    new_leased = [l for l in leases if l.get("lease_id") not in before]
    new_unknown = [l for l in new_leased if l.get("state") == "ACTIVE"]
    released = [l for l in new_leased if l.get("state") == "RELEASED"]
    record("T42c-eos-close-no-protection",
           not h3.get("error") and h3.get("finish") == "stop"
           and bool(released) and not new_unknown,
           stream={k: h3.get(k) for k in ("chunks", "ttft", "finish", "dur")},
           new_leases=[{"state": l.get("state"), "upstream": l.get("upstream_state")}
                       for l in new_leased])


def main():
    try:
        write_req("start")
        sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
        if not (hb and hb.get("healthy")):
            record("T40-start-healthy", False, {"wait": sec, "vram": gpu_mib()})
            return
        record("T40-start-healthy", True, start_s=round(sec, 1),
               server_pid=hb.get("server_pid"), vram=gpu_mib())
        phase_41()
        phase_42()
    finally:
        write_req("stop")
        wait_hb(lambda h: not h.get("running") and not h.get("server_pid"), 150)
    passed = sum(1 for x in RESULTS if x["ok"])
    res = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "passed": passed, "total": len(RESULTS), "results": RESULTS}
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=2)
    print("WROTE %s  %d/%d PASS" % (OUT, passed, len(RESULTS)), flush=True)
    sys.exit(0 if passed == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
