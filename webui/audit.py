#!/usr/bin/env python3
# coding: utf-8
"""WebUI 审计日志（JSON Lines，0600）。"""
import datetime
import json
import os
import threading

_LOCK = threading.Lock()
_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "audit.log")


def audit_event(action, user="anonymous", ip="", target="", result=""):
    record = {
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "user": user,
        "ip": ip,
        "target": target,
        "result": result,
    }
    try:
        with _LOCK:
            os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
            new_file = not os.path.exists(_LOG_PATH)
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            if new_file:
                os.chmod(_LOG_PATH, 0o600)
    except Exception:
        # 审计失败不阻断业务
        pass
