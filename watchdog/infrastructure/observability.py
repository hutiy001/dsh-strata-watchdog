# -*- coding: utf-8 -*-
"""watchdog.infrastructure.observability — 进程内指标登记（规范 §14 可观测性配套）。

只做**计数 / 观测值 / 分位数**三件事，不做后端上报（无第三方依赖，
ADR-012 禁止引入 Prometheus SDK 之类）。

口径：

- `increment(name, value=1, **labels)`：计数器（如「代理请求数」）。
- `observe(name, value, **labels)`：观测值（如「推理耗时秒」），记录
  `count / sum / min / max / last`。
- `snapshot()`：全部指标的可序列化快照（供管理接口/状态文件读取）。
- `percentile(name, q)`：分位数（q ∈ [0,1]，线性插值）。
  每个指标最多保留 `max_samples`（默认 1024）个样本，超出**丢最旧**
  （环形缓冲：内存有界，分位数只反映最近窗口 —— 这是有意的取舍，见类 docstring）。

标签（`**labels`）以「标签名=标签值」的稳定字符串作为系列键，
同名的不同标签组合互不干扰。

只依赖 Python 3.12 标准库（ADR-012）。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "MetricsRegistry",
]


def _series_key(name: str, labels: Dict[str, Any]) -> str:
    """指标系列键：`name` 或 `name{k=v,k2=v2}`（标签按名排序，稳定）。"""
    if not labels:
        return str(name)
    parts = ",".join("%s=%s" % (k, labels[k]) for k in sorted(labels))
    return "%s{%s}" % (name, parts)


class MetricsRegistry:
    """进程内指标登记（线程安全）。"""

    def __init__(self, *, max_samples: int = 1024):
        self.max_samples = max(1, int(max_samples))
        self._lock = threading.Lock()
        self._counters: Dict[str, float] = {}
        self._observations: Dict[str, Dict[str, Any]] = {}
        self._samples: Dict[str, List[float]] = {}

    # ------------------------------------------------------------ 写

    def increment(self, name: str, value: float = 1, **labels: Any) -> float:
        """计数器自增，返回新值。"""
        key = _series_key(name, labels)
        with self._lock:
            current = self._counters.get(key, 0.0) + float(value)
            self._counters[key] = current
        return current

    def observe(self, name: str, value: float, **labels: Any) -> Dict[str, Any]:
        """记录一次观测值，返回该系列的统计（count/sum/min/max/last）。"""
        key = _series_key(name, labels)
        number = float(value)
        with self._lock:
            series = self._observations.get(key)
            if series is None:
                series = {"count": 0, "sum": 0.0, "min": number,
                          "max": number, "last": number}
                self._observations[key] = series
            series["count"] += 1
            series["sum"] += number
            series["min"] = min(series["min"], number)
            series["max"] = max(series["max"], number)
            series["last"] = number

            samples = self._samples.setdefault(key, [])
            samples.append(number)
            if len(samples) > self.max_samples:
                # 丢最旧（保持最近窗口）：内存有界是硬约束。
                del samples[:len(samples) - self.max_samples]
        return dict(series)

    # ------------------------------------------------------------ 读

    def get(self, name: str, **labels: Any) -> Optional[Dict[str, Any]]:
        """取某系列的统计（不存在返回 None）。"""
        key = _series_key(name, labels)
        with self._lock:
            series = self._observations.get(key)
            return dict(series) if series else None

    def counter(self, name: str, **labels: Any) -> float:
        """取某计数器的当前值（不存在为 0.0）。"""
        key = _series_key(name, labels)
        with self._lock:
            return float(self._counters.get(key, 0.0))

    def percentile(self, name: str, q: float, **labels: Any) -> Optional[float]:
        """分位数（线性插值）；无样本返回 None。

        只统计**保留窗口内**的样本（最多 `max_samples` 个），超出丢最旧。
        """
        key = _series_key(name, labels)
        try:
            quantile = float(q)
        except (TypeError, ValueError):
            raise ValueError("分位数 q 必须是数字（实际 %r）" % (q,))
        if not 0.0 <= quantile <= 1.0:
            raise ValueError("分位数 q 必须落在 [0,1]（实际 %r）" % (q,))
        with self._lock:
            samples = list(self._samples.get(key) or [])
        if not samples:
            return None
        samples.sort()
        if len(samples) == 1:
            return samples[0]
        position = quantile * (len(samples) - 1)
        lower = int(position)
        upper = min(lower + 1, len(samples) - 1)
        frac = position - lower
        return samples[lower] + (samples[upper] - samples[lower]) * frac

    def snapshot(self) -> Dict[str, Any]:
        """全部指标快照（可 JSON 序列化）。"""
        with self._lock:
            counters = {k: float(v) for k, v in self._counters.items()}
            observations = {k: dict(v) for k, v in self._observations.items()}
            sample_counts = {k: len(v) for k, v in self._samples.items()}
        return {
            "counters": counters,
            "observations": observations,
            "sample_counts": sample_counts,
            "max_samples": self.max_samples,
        }

    def reset(self) -> None:
        """清空全部指标。"""
        with self._lock:
            self._counters.clear()
            self._observations.clear()
            self._samples.clear()
