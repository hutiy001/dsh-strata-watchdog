# -*- coding: utf-8 -*-
"""§17.4.4 实机验收：接近上下文上限的真实会话（压缩/Token 统计/摘要/归档/召回）。

临时把 proxy.auto_compact 触发线降到 ~3.1K token（trigger_ratio=0.1 +
reserve_for_reply=100000），经 11500 代理跑多轮真实会话：
  C1 植入事实 → C2 填充触发压缩 → C3 压缩产物（manifest/archive/summary/WAL）
  → C4 压缩后 Token 统计下降 → C5 召回：事实仍可答对
收尾恢复配置。输出 docs/audit/s17-4-4-context-results.json。
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "s17-4-4-context-results.json")
SKILL = r"C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot"
CFG = os.path.join(SKILL, "config.json")
CTX_ROOT = os.path.join(SKILL, "runtime", "context")
HB = os.path.join(SKILL, "runtime", "heartbeat.json")
REQ = os.path.join(SKILL, "runtime", "request.json")
WD = os.path.join(SKILL, "scripts", "watchdog_service.py")
DETACHED = 0x00000008

RESULTS = []
T0 = time.time()


def record(name, ok, **detail):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print("%-42s %s %s" % (name, "PASS" if ok else "FAIL",
                           json.dumps(detail, ensure_ascii=False)[:280]), flush=True)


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


def set_trigger(cfg_path, ratio=0.1, reserve=100000):
    with open(cfg_path, encoding="utf-8-sig") as fh:
        txt = fh.read()
    new = re.sub(r'"trigger_ratio"\s*:\s*[\d.]+', '"trigger_ratio": %s' % ratio, txt)
    new = re.sub(r'"reserve_for_reply"\s*:\s*\d+', '"reserve_for_reply": %d' % reserve, new)
    changed = (new != txt)
    if changed:
        with open(cfg_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
    return changed


def turn(messages, session, max_tokens=40, timeout=300):
    """非流式请求；返回 (status, data, dur, headers)。"""
    conn = http.client.HTTPConnection("127.0.0.1", 11500, timeout=timeout)
    t0 = time.perf_counter()
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps({"messages": messages,
                      "max_tokens": max_tokens, "stream": False}),
                     {"Content-Type": "application/json", "X-Session-Id": session})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        dur = time.perf_counter() - t0
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            data = json.loads(raw)
        except Exception:
            data = {"_raw": raw[:200]}
        return resp.status, data, round(dur, 2), hdrs
    finally:
        conn.close()


def msg_of(d):
    return ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "")


def usage_of(d):
    u = d.get("usage") or {}
    return {k: u.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")}


def scan_ctx_root():
    """runtime/context 全量文件清单（相对路径 + 大小 + sha256 前 8 位）。"""
    out = []
    for dirpath, _dirs, files in os.walk(CTX_ROOT):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                h = hashlib.sha256(open(p, "rb").read()).hexdigest()[:8]
            except Exception:
                h = "?"
            out.append({"rel": os.path.relpath(p, CTX_ROOT), "size": os.path.getsize(p),
                        "sha8": h, "mtime": round(os.path.getmtime(p) - T0, 1)})
    return sorted(out, key=lambda x: x["rel"])


def find_summary_hits():
    """在 runtime/context 里找包含植入事实关键词的文件（摘要质量证据）。"""
    hits = []
    for dirpath, _dirs, files in os.walk(CTX_ROOT):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            marks = [m for m in ("昆仑", "42") if m in txt]
            if "昆仑" in txt:
                hits.append({"rel": os.path.relpath(p, CTX_ROOT),
                             "size": os.path.getsize(p), "marks": marks,
                             "snippet": txt[max(0, txt.find("昆仑") - 40):
                                            txt.find("昆仑") + 80]})
    return hits


FILLER = ("齿轮箱在变载荷工况下的微观损伤演化包括齿根裂纹萌生、齿面点蚀扩展与胶合失效三种模式。"
          "渗氮工艺的表层残余压应力通常在 600-900 MPa 区间，对疲劳寿命的提升呈非线性关系。"
          "润滑油膜的弹流动力学厚度公式 hmin=1.86*(alpha*E')^0.53*(W)^-0.067*(eta0*V)^0.7*R^0.43，"
          "工程上常用膜厚比 lambda=hmin/sigma 判断润滑状态：lambda>3 为全膜弹流，1-3 为混合润滑，"
          "<1 为边界润滑。箱体振动监测的峭度指标对局部缺陷敏感，包络谱分析可分离啮合频率与故障特征频率。")

SESSION = "s1744-" + time.strftime("%H%M%S")


def main():
    backup = CFG + ".s1744.bak"
    ok_trigger = False
    try:
        shutil.copyfile(CFG, backup)
        ok_trigger = set_trigger(CFG, 0.1, 100000)
        ok_restart = restart_watchdog()
        record("C0-setup-trigger3100+restart", ok_trigger and ok_restart,
               config_changed=ok_trigger, watchdog_restarted=ok_restart)
        if not (ok_trigger and ok_restart):
            return

        write_req("start")
        sec, hb = wait_hb(lambda h: h.get("running") and h.get("healthy"), 600)
        if not (hb and hb.get("healthy")):
            record("C1-start-healthy", False, wait=sec)
            return
        record("C1-start-healthy", True, start_s=round(sec, 1),
               server_pid=hb.get("server_pid"))

        # ── C2 植入事实
        msgs = [{"role": "user",
                 "content": "项目代号：昆仑-9。主轴直径 42 毫米。请记住这两条信息，只回复：收到。"}]
        st, d, dur, hdrs = turn(msgs, SESSION)
        record("C2-plant-facts", st == 200 and "收到" in msg_of(d),
               status=st, dur=dur, usage=usage_of(d), session=SESSION)

        # ── C3 填充至触发线，捕获压缩发生
        compacted_at = None
        compact_hdr = None
        turns_log = []
        for i in range(1, 9):
            msgs.append({"role": "user", "content": FILLER * 9 +
                         "（第 %d 轮填充）请只回复：继续。" % i})
            msgs.append({"role": "assistant", "content": "继续。"})
            st, d, dur, hdrs = turn(msgs, SESSION)
            ptoks = (d.get("usage") or {}).get("prompt_tokens")
            xc = hdrs.get("x-context-compacted")
            turns_log.append({"turn": i, "status": st, "prompt_tokens": ptoks,
                              "x_compacted": xc, "dur": dur})
            if xc:
                compacted_at = i
                compact_hdr = xc
                break
            if st != 200:
                break
        record("C3-compaction-triggered", compacted_at is not None,
               compacted_at_turn=compacted_at, header=compact_hdr, turns=turns_log)

        # ── C4 压缩产物落盘（manifest/archive/summary/WAL）+ 摘要质量
        files = scan_ctx_root()
        hits = find_summary_hits()
        wal_rev = []
        for f in files:
            if f["rel"].startswith("wal") and f["rel"].endswith(".json"):
                try:
                    wal_rev.append(json.load(open(os.path.join(CTX_ROOT, f["rel"]),
                                                  encoding="utf-8-sig")).get("revision"))
                except Exception:
                    pass
        record("C4-artifacts-on-disk",
               bool(files) and any(f["rel"].startswith("manifests") for f in files)
               and any(f["rel"].startswith("archive") for f in files) and bool(hits),
               file_count=len(files),
               by_prefix={p: len([f for f in files if f["rel"].startswith(p)])
                          for p in ("manifests", "archive", "wal", "cache")},
               summary_hit_count=len(hits),
               summary_hits=hits[:2], wal_revisions=sorted({r for r in wal_rev if r}))

        # ── C5 压缩后 Token 统计下降（下一轮 prompt 显著小于触发前）
        msgs.append({"role": "user",
                     "content": "请复述本会话开头设定的项目代号与主轴直径，只回答这两个值。"})
        st, d, dur, hdrs = turn(msgs, SESSION, max_tokens=60)
        ans = msg_of(d)
        post_usage = usage_of(d)
        pre_toks = [t["prompt_tokens"] for t in turns_log if t.get("prompt_tokens")]
        dropped_ok = bool(pre_toks) and (post_usage.get("prompt_tokens") or 0) < max(pre_toks)
        recalled = hdrs.get("x-context-recall")
        answer_ok = ("昆仑" in ans) and ("42" in ans)
        record("C5-post-compact-recall", st == 200 and answer_ok and dropped_ok,
               status=st, answer_head=ans[:80], x_recall=recalled,
               usage=post_usage, prompt_tokens_before_max=max(pre_toks) if pre_toks else None)
    finally:
        try:
            write_req("stop")
            wait_hb(lambda h: not h.get("running") and not h.get("server_pid"), 150)
        except Exception:
            pass
        shutil.copyfile(backup, CFG)
        restart_watchdog()
    passed = sum(1 for x in RESULTS if x["ok"])
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "session": SESSION,
                   "passed": passed, "total": len(RESULTS), "results": RESULTS},
                  fh, ensure_ascii=False, indent=2)
    print("WROTE %s  %d/%d PASS" % (OUT, passed, len(RESULTS)), flush=True)
    sys.exit(0 if passed == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
