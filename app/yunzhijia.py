from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger("yunzhijia_bot")


def verify_sign(
    *,
    sign_header: str,
    secret: str,
    timestamp: int | str = "",
    raw_body: bytes = b"",
) -> bool:
    """Verify Yunzhijia chatbot callback signature.

    NOTE: Enable strict verification via YUNZHIJIA_VERIFY_SIGN=true after confirming
    the exact concatenation rule in your Yunzhijia console.
    """
    if not settings.verify_sign:
        return True
    if not sign_header or not secret:
        return False

    candidates = [
        f"{timestamp}\n{secret}".encode("utf-8"),
        f"{timestamp}{secret}".encode("utf-8"),
        raw_body,
    ]
    for msg in candidates:
        for algo in (hashlib.sha1, hashlib.sha256):
            digest = base64.b64encode(hmac.new(secret.encode("utf-8"), msg, algo).digest()).decode("utf-8")
            if hmac.compare_digest(digest, sign_header.strip()):
                return True
    return False


def build_sync_reply(text: str, *, success: bool = True) -> dict[str, Any]:
    """Build synchronous JSON response for Yunzhijia chatbot callback."""
    return {
        "success": success,
        "type": 2,
        "content": text,
    }


def push_webhook_message(text: str, *, webhook_url: str | None = None) -> bool:
    """Send proactive text message to a Yunzhijia group custom robot webhook."""
    url = (webhook_url or settings.webhook_url).strip()
    if not url:
        logger.warning("YUNZHIJIA_WEBHOOK_URL 未配置，跳过主动推送: %s", text[:80])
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
