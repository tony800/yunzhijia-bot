from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from app.config import settings

logger = logging.getLogger("yunzhijia_bot")


def compute_yunzhijia_sign(secret: str, payload: dict[str, Any]) -> str:
    """Compute Base64(HMAC_SHA1(secret, comma-joined 7 fields)) matching Yunzhijia spec."""
    parts = [
        str(payload.get("robotId") or ""),
        str(payload.get("robotName") or ""),
        str(payload.get("operatorOpenid") or ""),
        str(payload.get("operatorName") or ""),
        str(payload.get("time") or ""),
        str(payload.get("msgId") or ""),
        str(payload.get("content") or ""),
    ]
    sig_str = ",".join(parts)
    digest = hmac.new(secret.encode("utf-8"), sig_str.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("utf-8")


def verify_sign(
    *,
    sign_header: str,
    secret: str,
    payload: dict[str, Any] | None = None,
) -> bool:
    if not settings.verify_sign:
        return True
    if not sign_header or not secret or not payload:
        return False
    expected = compute_yunzhijia_sign(secret, payload)
    return hmac.compare_digest(expected, sign_header.strip())


def derive_websocket_url(webhook_url: str) -> str:
    """Derive Yunzhijia WebSocket URL from webhook send URL (wss://<host>/xuntong/websocket?yzjtoken=...)."""
    raw = (webhook_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    tokens = qs.get("yzjtoken") or []
    token = tokens[0].strip() if tokens else ""
    if not token or not parsed.netloc:
        return ""
    scheme = "wss" if parsed.scheme.lower() == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, "/xuntong/websocket", "", urlencode({"yzjtoken": token}), ""))


def build_sync_reply(text: str, *, success: bool = True) -> dict[str, Any]:
    return {
        "success": success,
        "type": 2,
        "content": text,
    }


def format_at_reply(operator_name: str, text: str) -> str:
    """Prepend @operator_name once, avoiding duplicate @mentions from LLM output."""
    body = (text or "").lstrip()
    name = (operator_name or "").strip().lstrip("@")
    if not name:
        return body
    prefix = f"@{name}"
    while body.startswith(prefix):
        body = body[len(prefix) :].lstrip(" ：:,，")
    return f"{prefix} {body}".strip()


def push_webhook_message(text: str, *, webhook_url: str | None = None) -> bool:
    """Send message to a Yunzhijia group robot webhook."""
    url = (webhook_url or settings.webhook_url).strip()
    if not url:
        logger.warning("YUNZHIJIA_WEBHOOK_URL 未配置，跳过推送: %s", text[:80])
        return False
    payload = {"content": text}
    try:
        resp = httpx.post(url, json=payload, timeout=10.0)
        if resp.status_code >= 400:
            logger.error("云之家 Webhook 推送失败 HTTP %s: %s", resp.status_code, resp.text[:300])
            return False
        return True
    except Exception as exc:
        logger.exception("云之家 Webhook 推送异常: %s", exc)
        return False
