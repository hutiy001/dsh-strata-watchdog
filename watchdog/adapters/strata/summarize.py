# -*- coding: utf-8 -*-
"""watchdog.adapters.strata.summarize — STRATA 摘要模型调用适配（规范 §10.3，ADR-008）。

V1 的摘要调用在 `watchdog_service.summarize_with`（部署态脚本）里，V2 把它下沉到
**适配层**：Context Engine 只认 `summarize_fn(transcript: str) -> str`，
具体怎么调模型由这里决定。

与 V1 逐字一致的关键口径（这几条是踩过坑的，不能改）：

1. **关思考必须用 `chat_template_kwargs.enable_thinking=False`**。
   `reasoning_budget_tokens=0` 语义相反（引擎 `return value if value>0 else None`
   ⇒ 0 = 不设预算 = 照常思考，正文被 reasoning 吃空，实测确认）。
2. **输入过大时砍一半再试一次**，两段超时预算之和不超过总 timeout。
   2026-12-01 与 llama 对齐加固：冷盘首轮 prefill 只有热盘的 1/3，
   57K token 的摘要会撞 180 s 超时后一路降级成硬截断。
3. **正文可能落在 `reasoning_content` 里**（万一把正文写进 thinking），
   取不到 `content` 时回落到 `reasoning_content`。
4. 失败返回**空串**（不是抛异常）：上层 `Summarizer` 会转成确定性骨架兜底，
   让推理继续，不把用户的请求变成 500。

摘要请求打的是**引擎内部端口**（STRATA 的 11501），不是代理端口 ——
否则会自我递归：代理 → 摘要 → 代理 → …
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

__all__ = ["make_summarize_fn", "StrataSummarizer"]

#: 走代理时不要带系统代理（回环请求）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StrataSummarizer:
    """把摘要请求打到 STRATA 引擎内部端口。"""

    def __init__(self,
                 host: str = "127.0.0.1",
                 port: int = 11501,
                 *,
                 model: str = "",
                 max_tokens: int = 1024,
                 timeout_sec: float = 180.0,
                 note: Optional[Callable[[str], None]] = None) -> None:
        self.host = str(host)
        self.port = int(port)
        self.model = str(model or "")
        self.max_tokens = int(max_tokens)
        self.timeout_sec = float(timeout_sec)
        self._note = note
        self._lock = threading.Lock()
        self.stats = {"calls": 0, "failures": 0, "retries": 0}

    # ------------------------------------------------------------ 日志

    def _log(self, message: str) -> None:
        if self._note is None:
            return
        try:
            self._note(message)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 调用

    def _post(self, payload: Dict[str, Any], timeout: float) -> str:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            "http://%s:%d/v1/chat/completions" % (self.host, self.port),
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with _OPENER.open(request, timeout=timeout) as resp:
            data = json.loads(resp.read())
        message = ((data.get("choices") or [{}])[0].get("message") or {})
        text = str(message.get("content") or "").strip()
        if not text:
            # 万一把正文写进 reasoning 里了
            text = str(message.get("reasoning_content") or "").strip()
        return text

    def summarize(self, transcript: str, system_prompt: str,
                  max_tokens: Optional[int] = None,
                  timeout_sec: Optional[float] = None) -> str:
        """拿一段文本换一段摘要；失败返回空串（调用方走确定性兜底）。"""
        from watchdog.context.summarizer import approx_tokens, clip_by_tokens

        limit = int(max_tokens if max_tokens is not None else self.max_tokens)
        budget = float(timeout_sec if timeout_sec is not None else self.timeout_sec)
        attempts = [(transcript, budget)]
        if approx_tokens(transcript) > 8000:
            attempts.append((clip_by_tokens(transcript, max(2000, approx_tokens(transcript) // 2)),
                             max(30.0, budget * 0.5)))
        last = ""
        for index, (chunk, timeout) in enumerate(attempts, 1):
            payload = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": chunk},
                ],
                "max_tokens": limit,
                "temperature": 0.1,
                # 关思考必须用 enable_thinking=false（见模块说明第 1 条）。
                "chat_template_kwargs": {"enable_thinking": False},
            }
            try:
                with self._lock:
                    self.stats["calls"] += 1
                out = self._post(payload, timeout)
                if out:
                    return out
                last = last or "empty_output"
            except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
                last = "%s %s" % (type(exc).__name__, exc)
            except Exception as exc:  # noqa: BLE001 —— 任何失败都不许把推理搞挂
                last = "%s %s" % (type(exc).__name__, exc)
            if index < len(attempts):
                self.stats["retries"] += 1
                self._log("摘要第 %d 次失败（%s），缩短输入重试" % (index, last))
        with self._lock:
            self.stats["failures"] += 1
        self._log("摘要失败，退化为确定性骨架：%s" % last)
        return ""

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.stats)


def make_summarize_fn(summarizer: StrataSummarizer) -> Callable[[str], str]:
    """产出 Context Engine 需要的 `summarize_fn(transcript) -> str`。

    Context Engine 的 `Summarizer` 内部会带自己的 prompt（六段交接文档 / 巨型分段），
    所以这里的回调签名是「一段文本 → 一段文本」，prompt 由 Engine 侧决定；
    但引擎侧目前把 prompt 固定在 `COMPACT_PROMPT` 上（`summarize_transcript`），
    因此这里用「文本进 → 文本出」的最简口径。
    """
    def _fn(transcript: str) -> str:
        return summarizer.summarize(transcript, _default_prompt())
    return _fn


_PROMPT_CACHE: Dict[int, str] = {}


def _default_prompt() -> str:
    """取 Context Engine 的六段压缩提示词（与 V1 逐字一致）。"""
    key = id(_default_prompt)
    cached = _PROMPT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from watchdog.context.summarizer import COMPACT_PROMPT
        text = COMPACT_PROMPT
    except Exception:  # noqa: BLE001
        text = "你是上下文压缩器。请把下面的较早对话压缩成一份能让另一个 agent 照着继续干活的交接文档。"
    _PROMPT_CACHE[key] = text
    return text


def wait_until_ready(host: str = "127.0.0.1", port: int = 11501,
                    timeout_sec: float = 30.0,
                    interval: float = 0.3) -> bool:
    """等引擎内部端口就绪（/v1/models 探活）。"""
    deadline = time.time() + float(timeout_sec)
    while time.time() < deadline:
        try:
            request = urllib.request.Request("http://%s:%d/v1/models" % (host, int(port)))
            with _OPENER.open(request, timeout=2.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return False
