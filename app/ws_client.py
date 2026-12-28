from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

import websockets

from app import db, secretary_agent
from app.commands import try_handle_fast_command
from app.config import settings
from app.yunzhijia import derive_websocket_url, format_at_reply, push_webhook_message

logger = logging.getLogger("yunzhijia_bot")

_RECONNECT_DELAYS = (1, 2, 5, 10, 30, 60)
_stop_event = threading.Event()
_ws_thread: threading.Thread | None = None
_ws_connected = False


def is_ws_connected() -> bool:
    return _ws_connected


def parse_ws_frame(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse an incoming Yunzhijia WebSocket frame.

    Returns (business_msg_dict, ack_json_str_or_none).
    """
    trimmed = (raw_text or "").strip()
    if not trimmed:
        return None, None

    low = trimmed.lower()
    if low in {"ping", "pong", '"ping"', '"pong"'}:
        return None, None

    try:
        data = json.loads(trimmed)
    except json.JSONDecodeError:
        return None, None

    if not isinstance(data, dict):
        return None, None

    ack_str: str | None = None
    cmd = str(data.get("cmd") or "").strip().lower()
    type_val = data.get("type")
    type_str = str(type_val).strip().lower() if isinstance(type_val, str) else ""

    if (cmd == "directpush" or type_str == "msgchg") and data.get("needAck") and "seq" in data:
        ack_str = json.dumps({"cmd": "ack", "seq": data["seq"]})

    # 1. 信封格式：{"type": "robotMessage", "msg": {...}}
    if type_str == "robotmessage" and isinstance(data.get("msg"), dict):
        msg = data["msg"]
        if _is_business_message(msg):
            return msg, ack_str
        return None, ack_str

    # 2. 直接消息格式：{robotId, robotName, operatorOpenid, operatorName, time, msgId, content, type}
    if _is_business_message(data):
        return data, ack_str

    return None, ack_str


def _is_business_message(obj: dict[str, Any]) -> bool:
    required_str = ("robotId", "robotName", "operatorOpenid", "operatorName", "msgId", "content")
    return (
        all(isinstance(obj.get(k), str) for k in required_str)
        and isinstance(obj.get("type"), int)
        and isinstance(obj.get("time"), int)
    )


def _handle_business_message(msg: dict[str, Any]) -> None:
    msg_id = str(msg.get("msgId") or "")
    if not db.mark_msg_if_new(msg_id):
        return

    robot_id = str(msg.get("robotId") or "")
    robot_name = str(msg.get("robotName") or "")
    content = str(msg.get("content") or "").strip()
    operator_openid = str(msg.get("operatorOpenid") or "")
    operator_name = str(msg.get("operatorName") or "")

    db.upsert_user_oid(operator_openid, operator_name)
    db.append_chat_message(group_id=robot_id, sender_name=operator_name or operator_openid, content=content)

    fast_reply = try_handle_fast_command(
        content,
        operator_openid=operator_openid,
        operator_name=operator_name,
        group_id=robot_id,
        robot_name=robot_name,
    )
    if fast_reply is not None:
        skey = f"grp:{robot_id}" if robot_id else f"dm:{operator_openid or operator_name or 'anon'}"
        db.append_session_turn(skey, f"[{operator_name or operator_openid}] {content}", fast_reply[:240])
        push_webhook_message(format_at_reply(operator_name, fast_reply))
        return

    reply = secretary_agent.handle_with_secretary_agent(
        content,
        operator_openid=operator_openid,
        operator_name=operator_name,
        group_id=robot_id,
    )
    push_webhook_message(format_at_reply(operator_name, reply))


async def _run_ws_loop(ws_url: str) -> None:
    global _ws_connected
    attempt = 0
    while not _stop_event.is_set():
        try:
            logger.info("正在连接云之家 WebSocket: %s", ws_url.split("?")[0])
            async with websockets.connect(ws_url, ping_interval=15, ping_timeout=30, close_timeout=5) as ws:
                _ws_connected = True
                attempt = 0
                logger.info("云之家 WebSocket 长连接已建立")
                while not _stop_event.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    if not isinstance(raw, str):
                        continue
                    biz_msg, ack_str = parse_ws_frame(raw)
                    if ack_str:
                        await ws.send(ack_str)
                    if biz_msg:
                        threading.Thread(target=_handle_business_message, args=(biz_msg,), daemon=True).start()
        except Exception as exc:
            _ws_connected = False
            if _stop_event.is_set():
                break
            delay = _RECONNECT_DELAYS[min(attempt, len(_RECONNECT_DELAYS) - 1)]
            attempt += 1
            logger.warning("云之家 WebSocket 断开 (%s)，%s 秒后重连...", exc, delay)
            await asyncio.sleep(delay)
        finally:
            _ws_connected = False


def start_ws_background() -> bool:
    global _ws_thread
    if not settings.ws_enabled:
        logger.info("YUNZHIJIA_WS_ENABLED=false，未启用 WebSocket 长连接")
        return False
    ws_url = derive_websocket_url(settings.webhook_url)
    if not ws_url:
        logger.info("未从 YUNZHIJIA_WEBHOOK_URL 解析出 yzjtoken，跳过 WebSocket 长连接")
        return False
    if _ws_thread is not None and _ws_thread.is_alive():
        return True

    _stop_event.clear()
    _ws_thread = threading.Thread(target=lambda: asyncio.run(_run_ws_loop(ws_url)), daemon=True)
    _ws_thread.start()
    return True


def stop_ws_background() -> None:
    global _ws_connected
    _stop_event.set()
    _ws_connected = False
