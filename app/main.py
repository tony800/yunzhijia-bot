from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request

from app import db, scheduler, secretary_agent, ws_client
from app.commands import HELP_TEXT, try_handle_fast_command
from app.config import settings
from app.yunzhijia import build_sync_reply, format_at_reply, push_webhook_message, verify_sign

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("yunzhijia_bot")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    scheduler.start_scheduler()
    ws_client.start_ws_background()
    yield
    ws_client.stop_ws_background()
    scheduler.stop_scheduler()


app = FastAPI(title="Yunzhijia AI R&D Secretary", version="2.0.0", lifespan=lifespan)


@app.get("/health")
def health():
    return {
        "ok": True,
        "kb_db_exists": settings.kb_engine_db.is_file(),
        "webhook_configured": bool(settings.webhook_url),
        "ws_enabled": settings.ws_enabled,
        "ws_connected": ws_client.is_ws_connected(),
        "llm_configured": bool(settings.llm_api_key and settings.llm_base_url and settings.llm_model),
    }


def _async_secretary_reply(content: str, operator_openid: str, operator_name: str, group_id: str) -> None:
    reply = secretary_agent.handle_with_secretary_agent(
        content,
        operator_openid=operator_openid,
        operator_name=operator_name,
        group_id=group_id,
    )
    push_webhook_message(format_at_reply(operator_name, reply))


@app.post("/yunzhijia/callback")
async def yunzhijia_callback(
    request: Request,
    sign: str = Header(default=""),
    sessionId: str = Header(default=""),
):
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    robot_id = str(payload.get("robotId") or "")
    secret = "test-secret" if robot_id == "test-robotId" else settings.secret

    if not verify_sign(sign_header=sign, secret=secret, payload=payload):
        raise HTTPException(status_code=403, detail="Invalid signature")

    if robot_id == "test-robotId":
        return build_sync_reply(HELP_TEXT, success=True)

    msg_id = str(payload.get("msgId") or "")
    if not db.mark_msg_if_new(msg_id):
        return build_sync_reply("已收到（重复消息已忽略）。", success=True)

    content = str(payload.get("content") or "").strip()
    operator_openid = str(payload.get("operatorOpenid") or "")
    operator_name = str(payload.get("operatorName") or "")
    robot_name = str(payload.get("robotName") or "")

    # 静默旁听记录（用于群聊总结、会议纪要提取）及群成员姓名->oid 映射沉淀
    db.upsert_user_oid(operator_openid, operator_name)
    db.append_chat_message(group_id=robot_id, sender_name=operator_name or operator_openid, content=content)

    # L1 快通道（<50ms 同步返回）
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
        return build_sync_reply(fast_reply, success=True)

    # L2 AI 研发秘书（多轮 + Tool Calling 多步编排 + 知识库联合检索）
    if settings.webhook_url:
        threading.Thread(
            target=_async_secretary_reply,
            args=(content, operator_openid, operator_name, robot_id),
            daemon=True,
        ).start()
        return build_sync_reply("收到，秘书正在处理中，稍后推送到群里…", success=True)

    reply = secretary_agent.handle_with_secretary_agent(
        content,
        operator_openid=operator_openid,
        operator_name=operator_name,
        group_id=robot_id,
    )
    return build_sync_reply(reply, success=True)


@app.get("/api/tasks")
def api_tasks(only_open: bool = True):
    return {"items": db.list_tasks(only_open=only_open, limit=100)}


@app.get("/api/memos")
def api_memos(only_pending: bool = True):
    return {"items": db.list_memos(only_pending=only_pending, limit=100)}


@app.get("/api/tracker")
def api_tracker(kind: str | None = None):
    return {"items": db.list_tracker_items(kind=kind, status=None, limit=100)}


@app.get("/api/memories")
def api_memories(q: str = ""):
    return {"items": db.search_group_memories(q, limit=50)}


@app.post("/api/remind/trigger")
def api_trigger_remind():
    sent = scheduler.run_daily_task_reminder()
    return {"ok": True, "sent": sent}
