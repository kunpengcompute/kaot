#!/usr/bin/env python3
# coding: utf-8
"""WebUI Token 认证与会话配置。"""
import hashlib
import hmac
import os
import secrets


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(token: str, expected_hash: str) -> bool:
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)


def configure_app(app):
    """生成/加载启动 Token 与会话密钥，返回 (启动 Token, 是否来自环境变量)。"""
    app.config["SECRET_KEY"] = (
        os.environ.get("KAOT_WEBUI_SECRET_KEY") or secrets.token_hex(32)
    )
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (
        os.environ.get("KAOT_WEBUI_COOKIE_SECURE", "0") == "1"
    )
    env_token = os.environ.get("KAOT_WEBUI_TOKEN")
    token = env_token or secrets.token_urlsafe(32)
    app.config["AUTH_TOKEN_HASH"] = hash_token(token)
    app.config["AUTH_TOKEN_FROM_ENV"] = bool(env_token)
    return token, bool(env_token)
