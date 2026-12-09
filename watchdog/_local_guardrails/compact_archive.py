# -*- coding: utf-8 -*-
"""compact_archive.py — 被折叠原文的归档 / 召回 / 图片落盘（llama / strata 守夜人共用，2026-11-27）。

对应方案 P1（防丢记忆核心）+ P4（图片归档）。定位：

- compact_blocks.py 负责「把历史折成不可变的摘要块」，本模块负责「被折掉的原文还找得回来」。
  摘要永远是有损视图；归档是原文账本，两者分离——这是 billion-context/ACP 的
  compress + decompress/search_context 在本地代理层的对应物。
- 归档格式：JSONL，每行一条原消息（含 sig / 会话链 key / 块号 Bxx / 序号 / 时间 / 模型）。
  写盘时图片 data URI 落到 images/<sha12>.<ext>，消息里换成占位引用，避免 JSONL 被 base64 撑爆。
- 召回路子：
  1. 宿主脚本 `compact_recall.py --grep 关键词` / `--block B03` / `--list` / `--to-file`；
  2. 模型哨兵【RECALL block=B03】：代理在**下一轮请求**把该块原文以一次性 user 消息注入
     尾部（用完即弃，不进稳定前缀；ledger 去重，防客户端重发旧 assistant 导致重复注入）。

模块不 import 任何一个 watchdog；图片落盘路径 / 日志回调全部由调用方传进来。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time

_LOCK = threading.Lock()
RECALL_RE = re.compile(r"【\s*RECALL\s*[:：]?\s*block\s*=\s*B?(\d{1,3})\s*】", re.IGNORECASE)
IMG_EXT = {"png": "png", "jpeg": "jpg", "jpg": "jpg", "gif": "gif",
           "webp": "webp", "bmp": "bmp"}

# 图片 token 固定计量：与引擎 --image-min/max-tokens 1024 对齐（llama）；
# strata 侧有自己的 vision.max_tokens，调用方传 cost 覆盖即可。
DEFAULT_IMAGE_TOKENS = 1024


def note_noop(_msg: str) -> None:
    pass


# ---------------------------------------------------------------- 图片

def _uri_meta(url: str) -> tuple[str, int, str | None]:
    """返回 (sha12, 字节数, mime子类型)。非 data URI 也能给出稳定 sha12。"""
    if not isinstance(url, str):
        url = str(url or "")
    prefix = "data:"
    if url.lower().startswith(prefix) and "," in url:
        head, payload = url[5:].split(",", 1)
        mime = head.split(";", 1)[0].lower()            # image/png
        sub = mime.split("/", 1)[-1] if "/" in mime else "png"
        try:
            raw = base64.b64decode(payload, validate=False)
        except Exception:
            raw = payload.encode("utf-8", "replace")
        return hashlib.sha1(raw).hexdigest()[:12], len(raw), sub
    raw = url.encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:12], len(raw), None


def image_placeholder(part: dict) -> str:
    """图片 part 的统一占位文本（称量 / 摘要 / 归档视图都用它 ⇒ 链 key 稳定）。"""
    iu = part.get("image_url") if isinstance(part, dict) else None
    url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else part)
    sha, size, _sub = _uri_meta(url)
    return "[图片已归档 img=%s bytes=%d，可用 recall 找回]" % (sha, size)


def is_image_part(p) -> bool:
    return isinstance(p, dict) and (p.get("type") == "image_url" or "image_url" in p)


def count_images(msg: dict) -> int:
    c = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(c, list):
        return 0
    return sum(1 for p in c if is_image_part(p))


def message_view(msg: dict) -> str:
    """消息正文的「归档视图」：图片只留固定占位，绝不把 base64 当文本。"""
    c = msg.get("content")
    if isinstance(c, list):
        parts = []
        for p in c:
            if is_image_part(p):
                parts.append(image_placeholder(p))
            elif isinstance(p, dict):
                t = p.get("text")
                if t:
                    parts.append(str(t))
        return " ".join(x for x in parts if x)
    return str(c or "")


def image_token_cost(cfg: dict | None = None) -> int:
    cost = (cfg or {}).get("image_max_tokens") or (cfg or {}).get("vision_max_tokens") \
        or DEFAULT_IMAGE_TOKENS
    try:
        return max(1, int(cost))
    except Exception:
        return DEFAULT_IMAGE_TOKENS


def approx_msgs_with_images(msgs: list, approx_text, cfg: dict | None = None) -> int:
    """粗估：正文 + 图片固定 token。调用方传自己的 approx_tokens。"""
    cost = image_token_cost(cfg)
    return sum(approx_text(message_view(m)) + 6 + count_images(m) * cost for m in msgs) + 8


def _write_image(part: dict, images_dir: str, note=note_noop) -> str:
    """把 image_url 的 data URI 落盘，返回相对路径；非 data URI 返回空串。"""
    iu = part.get("image_url") if isinstance(part, dict) else None
    url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else part)
    if not isinstance(url, str) or not url.lower().startswith("data:"):
        return ""                                  # http(s) 外链：保留引用，不下载
    sha, _size, sub = _uri_meta(url)
    ext = IMG_EXT.get(sub, "png")
    try:
        payload = url.split(",", 1)[1]
        raw = base64.b64decode(payload, validate=False)
    except Exception as exc:
        note("[archive] 图片解码失败 %s：%s" % (sha, exc))
        return ""
    try:
        os.makedirs(images_dir, exist_ok=True)
        rel = "%s.%s" % (sha, ext)
        path = os.path.join(images_dir, rel)
        if not os.path.exists(path):               # sha 命名天然幂等
            with open(path, "wb") as fh:
                fh.write(raw)
        return "images/%s" % rel
    except Exception as exc:
        note("[archive] 图片落盘失败 %s：%s" % (sha, exc))
        return ""


def scrub_msg(msg: dict, images_dir: str, note=note_noop) -> tuple[dict, list[str]]:
    """归档用的消息副本：data URI 落盘并换成占位引用，返回 (副本, 图片相对路径列表)。"""
    out = dict(msg)
    c = msg.get("content")
    if isinstance(c, list):
        new_parts, paths = [], []
        for p in c:
            if is_image_part(p):
                rel = _write_image(p, images_dir, note)
                if rel:
                    paths.append(rel)
                new_parts.append({"type": "text", "text": image_placeholder(p) +
                                  ((" (file=%s)" % rel) if rel else "")})
            else:
                new_parts.append(p)
        out["content"] = new_parts
        return out, paths
    return out, []


# ---------------------------------------------------------------- 归档

def _load_seen(archive_path: str) -> set:
    seen = set()
    try:
        with open(archive_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    seen.add(json.loads(line).get("sig"))
                except Exception:
                    pass
    except Exception:
        pass
    return seen


_SEEN: dict[str, set] = {}


def archive_segment(archive_path: str, images_dir: str, *, model: str, chain_key: str,
                    bid: int, sigs: list, seg: list, note=note_noop) -> int:
    """把一个折叠段的原消息逐条写进归档。返回本次新增条数。"""
    if not seg:
        return 0
    with _LOCK:
        if archive_path not in _SEEN:
            _SEEN[archive_path] = _load_seen(archive_path)
        seen = _SEEN[archive_path]
        rows = []
        for k, m in enumerate(seg):
            sig = sigs[k] if k < len(sigs) else ""
            if not sig or sig in seen:
                continue
            view, paths = scrub_msg(m, images_dir, note)
            rows.append({
                "v": 1, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "model": model, "chain": chain_key, "block": "B%02d" % int(bid),
                "seq": k, "sig": sig, "role": m.get("role"),
                "images": paths, "msg": view,
            })
            seen.add(sig)
        if not rows:
            return 0
        try:
            parent = os.path.dirname(os.path.abspath(archive_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(archive_path, "a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            note("[archive] 块 B%02d 原文归档 %d 条" % (int(bid), len(rows)))
        except Exception as exc:
            note("[archive] 归档失败：%s %s" % (type(exc).__name__, exc))
            for row in rows:                       # 写失败就撤销内存标记，下轮重试
                seen.discard(row["sig"])
            return 0
        return len(rows)


def iter_records(archive_path: str):
    try:
        with open(archive_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    pass
    except Exception:
        return


def grep(archive_path: str, pattern: str, limit: int = 50, chain: str | None = None) -> list:
    """按关键词在归档原文里搜（对标 search_context：先定位再精确还原）。"""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)
    out = []
    for row in iter_records(archive_path):
        if chain and row.get("chain") != chain:
            continue
        text = json.dumps(row.get("msg"), ensure_ascii=False)
        if rx.search(text):
            out.append(row)
            if len(out) >= limit:
                break
    return out


def _bidnum(x) -> int | None:
    try:
        return int(str(x).lstrip("B"))
    except Exception:
        return None


def blocks(archive_path: str, bid: str | None = None, chain: str | None = None) -> list:
    """列出归档里的块（或取某一块的全部原消息）。B03 / 3 / 003 等价。"""
    want = _bidnum(bid) if bid else None
    out = []
    for row in iter_records(archive_path):
        if chain and row.get("chain") != chain:
            continue
        if want is not None and _bidnum(row.get("block")) != want:
            continue
        out.append(row)
    return out


# ---------------------------------------------------------------- 模型哨兵召回

def _last_assistant_texts(msgs: list, lookback: int = 8) -> str:
    texts = []
    for m in list(msgs)[-lookback:]:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
        texts.append(str(c or ""))
        tc = m.get("tool_calls") or []
        if isinstance(tc, list):
            for call in tc:
                fn = call.get("function") or {}
                texts.append(str(fn.get("arguments") or ""))
    return "\n".join(texts)


def _load_done(ledger_path: str) -> dict:
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_done(ledger_path: str, data: dict) -> None:
    try:
        parent = os.path.dirname(os.path.abspath(ledger_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = ledger_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, ledger_path)
    except Exception:
        pass


def apply_recall(raw: bytes, *, archive_path: str, ledger_path: str,
                 note=note_noop) -> tuple[bytes, dict | None]:
    """扫描请求历史尾部 assistant 的【RECALL block=B..】哨兵，下一轮注入原文。

    注入的消息放在 messages 末尾（当前 user 之后），role=user；前缀不受影响，发散点
    在尾部。ledger 按 (chain,bid) 记录已注入过的哨兵，防止客户端重发旧 assistant 时
    反复注入同一块。返回 (body_bytes, info|None)。
    """
    try:
        body = json.loads(raw)
    except Exception:
        return raw, None
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return raw, None
    hits = RECALL_RE.findall(_last_assistant_texts(msgs))
    if not hits:
        return raw, None
    done = _load_done(ledger_path)
    injected = []
    for bid in hits:
        rows = blocks(archive_path, bid=bid)
        if not rows:
            note("[recall] 哨兵 B%s 在归档里没有原文" % bid)
            continue
        chain = rows[-1].get("chain") or ""
        key = "%s:%s" % (chain, bid)
        if key in done:
            continue
        lines = ["[按你请求找回的历史原文 · B%s · 共 %d 条 · 读完即弃]" % (bid, len(rows))]
        for r in rows:
            msg = r.get("msg")
            text = msg.get("content") if isinstance(msg, dict) else str(msg)
            if isinstance(text, list):
                text = " ".join(str(p.get("text") or image_placeholder(p))
                                for p in text if isinstance(p, dict))
            lines.append("（第 %d 条 · %s）%s" % (r.get("seq", 0) + 1,
                                                 r.get("role") or "?", text))
            for rel in (r.get("images") or []):
                lines.append("  [原图已落盘：%s]" % rel)
        body["messages"] = list(msgs) + [{"role": "user", "content": "\n".join(lines)}]
        msgs = body["messages"]
        done[key] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "n": len(rows)}
        injected.append("B%s" % bid)
    if not injected:
        return raw, None
    _save_done(ledger_path, done)
    note("[recall] 已按模型请求注入原文块：%s" % ",".join(injected))
    return json.dumps(body, ensure_ascii=False).encode("utf-8"), {"injected": injected}
