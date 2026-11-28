#!/usr/bin/env python3
# coding: utf-8
"""WebUI 入口限流与每日任务配额。

默认 10 次/60 秒/IP、每日 100 次/IP，可通过环境变量调整：
- KAOT_RATE_LIMIT_REQUESTS
- KAOT_RATE_LIMIT_WINDOW
- KAOT_DAILY_TASK_QUOTA
"""
import datetime
import os
import threading
import time


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


class RateLimiter:
    def __init__(self, max_requests: int = None, window_seconds: int = None,
                 daily_quota: int = None):
        self.max_requests = max_requests if max_requests is not None else _env_int(
            "KAOT_RATE_LIMIT_REQUESTS", 10)
        self.window_seconds = window_seconds if window_seconds is not None else _env_int(
            "KAOT_RATE_LIMIT_WINDOW", 60)
        self.daily_quota = daily_quota if daily_quota is not None else _env_int(
            "KAOT_DAILY_TASK_QUOTA", 100)
        self._lock = threading.Lock()
        self._events = {}
        self._daily = {}

    def allow(self, key: str, count_as_task: bool = True):
        """返回 (allowed, reason)，reason 为 'rate' 或 'quota'。"""
        now = time.time()
        today = datetime.date.today().isoformat()
        with self._lock:
            events = [t for t in self._events.get(key, []) if now - t < self.window_seconds]
            if len(events) >= self.max_requests:
                self._events[key] = events
                return False, "rate"
            daily_key = (key, today)
            if count_as_task and self._daily.get(daily_key, 0) >= self.daily_quota:
                self._events[key] = events
                return False, "quota"
            events.append(now)
            self._events[key] = events
            if count_as_task:
                self._daily[daily_key] = self._daily.get(daily_key, 0) + 1
            if len(self._daily) > 10000:
                self._daily = {
                    k: v for k, v in self._daily.items() if k[1] == today
                }
        return True, ""
