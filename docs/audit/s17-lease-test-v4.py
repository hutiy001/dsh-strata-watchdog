# -*- coding: utf-8 -*-
import json, os, sys, time, urllib.request, http.client, threading
SKILL = r'C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot'
CFG = os.path.join(SKILL, 'config.json')
HB = os.path.join(SKILL, 'runtime', 'heartbeat.json')
OUT = os.path.join(r'C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\docs\audit', 's17-lease-test-results.json')
def read_hb():
    try: return json.load(open(HB, encoding='utf-8-sig'))
    except Exception: return {}
def patch_cfg(**kw):
    cfg = json.load(open(CFG, encoding='utf-8-sig'))
    old = {k: cfg.get('lifecycle', {}).get(k) for k in kw}
    cfg.setdefault('lifecycle', {}).update(kw)
    tmp = CFG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG); return old
def restore_cfg(old):
    cfg = json.load(open(CFG, encoding='utf-8-sig'))
    cfg['lifecycle'].update({k: v for k, v in old.items() if v is not None})
    tmp = CFG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG)
def touch_last_use():
    rp = os.path.join(SKILL, 'runtime', 'request.json')
    req = json.load(open(rp, encoding='utf-8-sig')) if os.path.exists(rp) else {}
    req.update({'action': 'start', 'last_use': time.time()})
    tmp = rp + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(req, f, ensure_ascii=False)
    os.replace(tmp, rp)
def admin_leases():
    tok = open(os.path.join(SKILL, 'runtime', 'admin_token'), encoding='utf-8-sig').read().strip()
    r = urllib.request.Request('http://127.0.0.1:11502/admin/v2/status', headers={'Authorization': 'Bearer ' + tok})
    d = json.load(urllib.request.urlopen(r, timeout=10))
    ls = d.get('snapshot', {}).get('data_plane', {}).get('leases', {})
    return {'active_count': ls.get('active_count'), 'blocking': ls.get('blocking_count')}
def fsm_events():
    p = os.path.join(SKILL, 'runtime', 'lifecycle_state.json')
    st = json.load(open(p, encoding='utf-8-sig'))
    return [(h['event'], h['at']) for h in st.get('model', {}).get('history', [])]
def wait_healthy(timeout=420):
    t0 = time.time()
    while time.time() - t0 < timeout:
        hb = read_hb()
        if hb.get('running') and hb.get('healthy'): return True
        time.sleep(3)
    return False
res = {}
if not wait_healthy():
    print('NOT HEALTHY — reload first'); sys.exit(2)
old = patch_cfg(cpu_activity_delta_sec=1e9)
try:
    time.sleep(6)
    touch_last_use(); time.sleep(4)
    hb = read_hb()
    if not hb.get('running'):
        print('engine down after touch — abort'); sys.exit(3)
    hist0 = fsm_events()
    t0 = time.time()
    conn = http.client.HTTPConnection('127.0.0.1', 11500, timeout=700)
    body = {'messages': [{'role': 'user', 'content': '从盘古开天讲起，完整叙述中国神话谱系，越长越好。'}], 'max_tokens': 30000, 'stream': True}
    conn.request('POST', '/v1/chat/completions', json.dumps(body), {'Content-Type': 'application/json'})
    resp = conn.getresponse()
    print('stream status', resp.status, flush=True)
    chunks = 0; samples = []
    while True:
        line = resp.fp.readline()
        if not line: break
        if line.startswith(b'data:') and b'[DONE]' not in line:
            chunks += 1
            if chunks % 500 == 0:
                hb = read_hb()
                samples.append({'at_s': round(time.perf_counter()-t0,1), 'running': hb.get('running'),
                                'idle_remaining': hb.get('idle_remaining_sec'), 'leases': admin_leases()})
                print('chunk', chunks, samples[-1], flush=True)
        if line.strip() == b'data: [DONE]': break
    conn.close()
    dur = round(time.perf_counter()-t0, 1)
    hist1 = fsm_events()
    unloads = [(e,a) for e,a in hist1[len(hist0):] if 'unload' in e]
    res.update({'stream_status': resp.status, 'chunks': chunks, 'duration_s': dur,
                'samples': samples, 'unload_events_during_stream': unloads,
                'crossed_idle_deadline': dur > 295,
                'lease_protection_pass': chunks > 2000 and not unloads and all(s['running'] for s in samples)})
    print('done', chunks, 'chunks', dur, 's; unloads:', unloads, flush=True)
    t1 = time.time(); unloaded = False
    while time.time() - t1 < 420:
        time.sleep(5)
        if not read_hb().get('running'): unloaded = True; break
    res['idle_unload_after'] = {'unloaded': unloaded, 'waited_s': round(time.time()-t1,1)}
finally:
    restore_cfg(old)
    print('config restored', flush=True)
json.dump(res, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
print('WROTE', OUT, flush=True)
