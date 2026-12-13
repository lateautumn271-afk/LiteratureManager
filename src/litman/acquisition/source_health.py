"""源级动态熔断（Wave 38A）。

场景是实测出来的：一批 1600 条里，某一条链上的源被限流（HTTP 429）之后，后面每条
都还要再去敲一次同一扇门——每敲一次就多等一轮退避，整批耗时从 40 分钟涨到两小时，
而结果一次也不会成功。传输层故障（连接被重置 / TLS 握手失败）同理。

这个模块只做一件事：**按源记忆"最近是不是被打了"**，并在冷却期内让链路直接跳过它、
在 ``source_attempts`` 里留一行 ``COOLDOWN_SKIPPED``（附剩余秒数）。它不重试、不换
UA、不碰 L1/L2 门控——L2 依然只能在 ``enable_shadow_library_fallback=True`` 且 L1
全量跑完之后才可能被调用，这里对它的影响只是"别在白等的时候继续敲门"。

三档冷却（480 次 429 的实测节奏）：

* 连续 ``>= 3`` 次 429 → 60 秒；
* 冷却到期后放行 1 次探测（half-open），仍 429 → 120 秒；
* 再失败 → 300 秒，并停在 300 秒（上限），不再无限翻倍——源彻底死掉时，任务该做的
  是把它记进 ``source_attempts`` 让人看见，而不是让退避时间失控。

传输故障是另一条线：连续 ``>= 5`` 次 → 60 秒（同样 half-open 探测）。

时钟注入（``clock``）是为了单测：整个模块不 ``sleep``，只比较"现在"和"到期时刻"。
"""

from __future__ import annotations

import threading
import time

#: 429 的三档冷却（秒）。
RATE_LIMIT_LADDER = (60.0, 120.0, 300.0)
#: 连续多少次 429 触发第一档冷却。
RATE_LIMIT_THRESHOLD = 3
#: 传输故障的冷却时长（秒）与阈值。
TRANSPORT_COOLDOWN = 60.0
TRANSPORT_THRESHOLD = 5

#: 会触发熔断的失败码。``RATE_LIMITED`` 之外，``HTTP_429`` 这类由
#: ``HttpTransport`` 直接吐出来的状态码也算（它把 429 记成 ``RATE_LIMITED``，
#: 但注入的测试替身/自定义适配器可能只给状态码）。
_RATE_LIMIT_CODES = frozenset({"RATE_LIMITED", "HTTP_429", "TOO_MANY_REQUESTS"})
_TRANSPORT_CODES = frozenset({"TRANSPORT_ERROR"})


class SourceHealthTracker:
    """线程安全的按源健康状态机。所有方法都不抛、不阻塞、不 sleep。"""

    def __init__(self, *, clock=time.monotonic,
                 rate_limit_threshold: int = RATE_LIMIT_THRESHOLD,
                 transport_threshold: int = TRANSPORT_THRESHOLD,
                 ladder=RATE_LIMIT_LADDER,
                 transport_cooldown: float = TRANSPORT_COOLDOWN) -> None:
        self._clock = clock
        self._rate_limit_threshold = max(1, int(rate_limit_threshold))
        self._transport_threshold = max(1, int(transport_threshold))
        self._ladder = tuple(float(value) for value in ladder) or RATE_LIMIT_LADDER
        self._transport_cooldown = float(transport_cooldown)
        self._lock = threading.Lock()
        self._sources: dict = {}

    # -- 状态读取 ----------------------------------------------------------

    def _entry(self, source: str) -> dict:
        entry = self._sources.get(source)
        if entry is None:
            entry = {"rate_streak": 0, "transport_streak": 0, "level": 0,
                     "until": 0.0, "probing": False, "reason": "",
                     "cooldowns": 0, "last_code": ""}
            self._sources[source] = entry
        return entry

    def admit(self, source: str) -> tuple:
        """``(是否放行, 剩余冷却秒数)``。

        冷却未到期 → ``(False, 剩余)``；到期 → ``(True, 0)`` 并进入半开（放行一次
        探测，结果由随后的 :meth:`record` 决定是"恢复"还是"升级冷却"）。
        """
        name = str(source or "")
        if not name:
            return True, 0.0
        with self._lock:
            entry = self._entry(name)
            now = self._clock()
            until = float(entry.get("until") or 0.0)
            if until and now < until:
                return False, round(until - now, 1)
            if until:
                # 冷却到期：半开，放行这一次探测。
                entry["probing"] = True
                entry["until"] = 0.0
            return True, 0.0

    def is_cooling(self, source: str) -> bool:
        with self._lock:
            entry = self._entry(str(source or ""))
            return float(entry.get("until") or 0.0) > self._clock()

    def remaining(self, source: str) -> float:
        with self._lock:
            entry = self._entry(str(source or ""))
            return max(0.0, round(float(entry.get("until") or 0.0) - self._clock(), 1))

    # -- 结果记账 ----------------------------------------------------------

    def record(self, source: str, *, code: str = "",
               http_status: int | None = None) -> None:
        """记一条结果：429 / 传输故障累计，其余一律视为"这个源还活着"。"""
        name = str(source or "")
        if not name:
            return
        text = str(code or "").upper()
        rate_limited = (http_status == 429) or text in _RATE_LIMIT_CODES
        transport = text in _TRANSPORT_CODES
        with self._lock:
            entry = self._entry(name)
            entry["last_code"] = text
            now = self._clock()
            if rate_limited:
                entry["rate_streak"] = int(entry.get("rate_streak") or 0) + 1
                entry["transport_streak"] = 0
                if entry.get("probing") or entry["rate_streak"] >= self._rate_limit_threshold:
                    self._cool_down(entry, now, self._next_ladder(entry), "RATE_LIMITED")
                return
            if transport:
                entry["transport_streak"] = int(entry.get("transport_streak") or 0) + 1
                entry["rate_streak"] = 0
                if (entry.get("probing")
                        or entry["transport_streak"] >= self._transport_threshold):
                    self._cool_down(entry, now, self._transport_cooldown, "TRANSPORT_ERROR")
                return
            # 非 429、非传输故障：这个源恢复了。探测成功就把档次也归零，
            # 否则一次长任务里"累计三次 429"会让后面每次冷却都从 300 秒起步。
            entry["rate_streak"] = 0
            entry["transport_streak"] = 0
            entry["level"] = 0
            entry["until"] = 0.0
            entry["probing"] = False
            entry["reason"] = ""

    def _next_ladder(self, entry: dict) -> float:
        level = int(entry.get("level") or 0)
        return self._ladder[min(level, len(self._ladder) - 1)]

    def _cool_down(self, entry: dict, now: float, seconds: float, reason: str) -> None:
        entry["until"] = now + float(seconds)
        entry["probing"] = False
        entry["reason"] = reason
        entry["cooldowns"] = int(entry.get("cooldowns") or 0) + 1
        if reason == "RATE_LIMITED":
            entry["level"] = min(int(entry.get("level") or 0) + 1,
                                 len(self._ladder) - 1)

    # -- 诊断 --------------------------------------------------------------

    def snapshot(self) -> dict:
        """给诊断面板看的只读快照（只含源名与计数，不含 URL）。"""
        now = self._clock()
        with self._lock:
            sources = {}
            for name, entry in self._sources.items():
                until = float(entry.get("until") or 0.0)
                sources[name] = {
                    "cooling": bool(until and now < until),
                    "remaining_seconds": round(max(0.0, until - now), 1),
                    "rate_streak": int(entry.get("rate_streak") or 0),
                    "transport_streak": int(entry.get("transport_streak") or 0),
                    "cooldowns": int(entry.get("cooldowns") or 0),
                    "reason": str(entry.get("reason") or ""),
                    "last_code": str(entry.get("last_code") or ""),
                }
        return {"sources": sources}

    def reset(self, source: str | None = None) -> None:
        """清掉一个源（或全部）的健康状态。设置页"重试这个源"用它。"""
        with self._lock:
            if source is None:
                self._sources.clear()
            else:
                self._sources.pop(str(source or ""), None)


__all__ = [
    "RATE_LIMIT_LADDER",
    "RATE_LIMIT_THRESHOLD",
    "TRANSPORT_COOLDOWN",
    "TRANSPORT_THRESHOLD",
    "SourceHealthTracker",
]
