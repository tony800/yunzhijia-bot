from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from app import db, kb_service
from app.nlp_time import parse_chinese_schedule

logger = logging.getLogger("yunzhijia_bot")

# 标准 OpenAI Tool Calling Schema 定义
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "联合检索《智慧记业务架构》主知识库与团队群共享记忆体，获取业务规则、接口口径、历史决策或群内沉淀的FAQ/结论。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或问题"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_task",
            "description": "创建、更新或查询群内公共任务（支持截止时间精确到分秒并自动联动生成到点提醒）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "update", "list"]},
                    "code": {"type": "string", "description": "任务编号如 REQ-001，update 时必填"},
                    "title": {"type": "string", "description": "任务标题，create 时必填"},
                    "assignee": {"type": "string", "description": "负责人姓名"},
                    "status": {"type": "string", "enum": ["待认领", "进行中", "待验收", "已完成", "已阻塞"]},
                    "due_date": {"type": "string", "description": "截止时间 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS"},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2"]},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_memo",
            "description": "创建、改期、取消或查询智能备忘录与分秒级/周期定时提醒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "update", "cancel", "list"]},
                    "code": {"type": "string", "description": "备忘编号如 MEMO-001"},
                    "content": {"type": "string", "description": "提醒或备忘内容"},
                    "remind_at": {"type": "string", "description": "一次性提醒时间 YYYY-MM-DD HH:MM:SS，纯备忘传空"},
                    "repeat_rule": {"type": "string", "description": "周期规则如 daily:09:30 / workday:09:30 / weekly:4:17:00"},
                    "target_users": {"type": "string", "description": "@提醒对象，如 @张三"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_meeting_room",
            "description": "查询空闲会议室或预订会议室（预订成功后自动生成会前10分钟提醒）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["check", "book", "cancel"]},
                    "room_name": {"type": "string", "description": "会议室名称，如 301室 / 302室"},
                    "date": {"type": "string", "description": "日期 YYYY-MM-DD"},
                    "start_time": {"type": "string", "description": "开始时间 HH:MM"},
                    "end_time": {"type": "string", "description": "结束时间 HH:MM"},
                    "topic": {"type": "string", "description": "会议主题"},
                    "attendees": {"type": "string", "description": "参会人，如 @张三 @李四"},
                    "code": {"type": "string", "description": "取消时的预约编号如 MTG-001"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_resource_lock",
            "description": "管理共享环境/测试机器占用锁（占用、释放、查询当前占用情况）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["acquire", "release", "list"]},
                    "resource_name": {"type": "string", "description": "资源/环境名，如 UAT环境"},
                    "purpose": {"type": "string", "description": "占用用途"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": "把群内FAQ、常用账号链接、排查结论或会议纪要沉淀到团队共享记忆体。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": ["faq", "conclusion", "meeting_minutes"]},
                    "title": {"type": "string", "description": "简短标题或关键词"},
                    "content": {"type": "string", "description": "完整内容"},
                },
                "required": ["title", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_chat",
            "description": "读取群聊近期静默旁听记录，用于总结讨论结论或提取待办。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "读取条数，默认25"},
                },
            },
        },
    },
]

DEFAULT_ROOMS = ("301会议室", "302会议室", "303会议室")


def execute_tool(
    name: str,
    args: dict,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
) -> str:
    if name == "search_knowledge":
        q = args.get("query", "")
        mem_hits = db.search_group_memories(q, limit=4)
        kb_hits = kb_service.search_kb(q, top_k=5)
        return json.dumps({"group_memories": mem_hits, "kb_hits": kb_hits}, ensure_ascii=False)

    if name == "manage_task":
        act = args.get("action")
        if act == "list":
            return json.dumps(db.list_tasks(only_open=True, limit=15), ensure_ascii=False)
        if act == "create":
            row = db.create_task(
                kind="req",
                title=args.get("title") or "未命名公共事项",
                creator_openid=operator_openid,
                creator_name=operator_name,
                assignee=args.get("assignee") or "",
                priority=args.get("priority") or "P1",
                due_date=args.get("due_date") or "",
                group_id=group_id,
            )
            return json.dumps(row, ensure_ascii=False)
        if act == "update" and args.get("code"):
            row = db.update_task(
                args["code"],
                status=args.get("status"),
                assignee=args.get("assignee"),
                due_date=args.get("due_date"),
                priority=args.get("priority"),
            )
            return json.dumps(row or {"error": "未找到该编号"}, ensure_ascii=False)

    if name == "manage_memo":
        act = args.get("action")
        if act == "list":
            return json.dumps(db.list_memos(only_pending=True, limit=15), ensure_ascii=False)
        if act == "create":
            row = db.create_memo(
                content=args.get("content") or "",
                remind_at=args.get("remind_at") or "",
                repeat_rule=args.get("repeat_rule") or "",
                target_users=args.get("target_users") or "",
                creator_openid=operator_openid,
                creator_name=operator_name,
                group_id=group_id,
            )
            return json.dumps(row, ensure_ascii=False)
        if act == "update" and args.get("code"):
            row = db.update_memo(
                args["code"],
                content=args.get("content"),
                remind_at=args.get("remind_at"),
                repeat_rule=args.get("repeat_rule"),
                status="pending",
            )
            return json.dumps(row or {"error": "未找到该备忘"}, ensure_ascii=False)
        if act == "cancel" and args.get("code"):
            row = db.update_memo(args["code"], status="cancelled")
            return json.dumps(row or {"error": "未找到该备忘"}, ensure_ascii=False)

    if name == "manage_meeting_room":
        act = args.get("action")
        date_str = args.get("date") or datetime.now().strftime("%Y-%m-%d")
        bookings = db.list_tracker_items(kind="meeting", status="active", limit=50)
        day_bookings = []
        for b in bookings:
            meta = json.loads(b["meta_json"] or "{}")
            if meta.get("date") == date_str:
                day_bookings.append({"code": b["code"], "room": b["title"], "owner": b["owner"], **meta})

        if act == "check":
            return json.dumps({"date": date_str, "available_rooms": list(DEFAULT_ROOMS), "booked": day_bookings}, ensure_ascii=False)

        if act == "book":
            room = args.get("room_name") or DEFAULT_ROOMS[0]
            start_t = args.get("start_time") or "14:00"
            end_t = args.get("end_time") or "15:00"
            for b in day_bookings:
                if b["room"] == room and not (end_t <= b.get("start_time", "") or start_t >= b.get("end_time", "")):
                    return json.dumps({"error": f"{room} 在 {date_str} {b['start_time']}-{b['end_time']} 已被 {b['owner']} 预订"}, ensure_ascii=False)
            topic = args.get("topic") or "团队会议"
            attendees = args.get("attendees") or ""
            item = db.upsert_tracker_item(
                kind="meeting",
                title=room,
                status="active",
                owner=operator_name or operator_openid,
                meta={"date": date_str, "start_time": start_t, "end_time": end_t, "topic": topic, "attendees": attendees},
                group_id=group_id,
                created_by=operator_name,
            )
            # 自动生成会前 10 分钟提醒
            try:
                meet_dt = datetime.strptime(f"{date_str} {start_t}", "%Y-%m-%d %H:%M")
                remind_dt = meet_dt - timedelta(minutes=10)
                db.create_memo(
                    content=f"会议即将开始：{topic}（地点：{room}，{start_t}-{end_t}）",
                    remind_at=remind_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    target_users=attendees or (f"@{operator_name}" if operator_name else ""),
                    creator_openid=operator_openid,
                    creator_name=operator_name,
                    group_id=group_id,
                )
            except ValueError:
                pass
            return json.dumps({"ok": True, "booking": item, "auto_reminder": "已自动设置会前10分钟提醒"}, ensure_ascii=False)

        if act == "cancel" and args.get("code"):
            item = db.upsert_tracker_item(kind="meeting", title="", status="cancelled", code=args["code"])
            return json.dumps(item, ensure_ascii=False)

    if name == "manage_resource_lock":
        act = args.get("action")
        locks = db.list_tracker_items(kind="lock", status="active", limit=30)
        if act == "list":
            return json.dumps(locks, ensure_ascii=False)
        res_name = (args.get("resource_name") or "").strip()
        if act == "acquire":
            for lk in locks:
                if lk["title"].lower() == res_name.lower():
                    return json.dumps({"error": f"{res_name} 当前正被 {lk['owner']} 占用（{lk['code']}）"}, ensure_ascii=False)
            row = db.upsert_tracker_item(
                kind="lock",
                title=res_name,
                status="active",
                owner=operator_name or operator_openid,
                meta={"purpose": args.get("purpose") or ""},
                group_id=group_id,
                created_by=operator_name,
            )
            return json.dumps(row, ensure_ascii=False)
        if act == "release":
            for lk in locks:
                if lk["title"].lower() == res_name.lower() or lk["code"].upper() == res_name.upper():
                    row = db.upsert_tracker_item(kind="lock", title=lk["title"], status="released", owner=lk["owner"], code=lk["code"])
                    return json.dumps(row, ensure_ascii=False)
            return json.dumps({"error": f"未找到占用中的资源 {res_name}"}, ensure_ascii=False)

    if name == "save_memory":
        row = db.save_group_memory(
            category=args.get("category") or "faq",
            title=args.get("title") or "群记忆",
            content=args.get("content") or "",
            creator_name=operator_name,
            group_id=group_id,
        )
        return json.dumps(row, ensure_ascii=False)

    if name == "get_recent_chat":
        limit = int(args.get("limit") or 25)
        msgs = db.get_recent_chat_messages(group_id=group_id, limit=limit)
        return json.dumps(msgs, ensure_ascii=False)

    return json.dumps({"error": f"未知工具 {name}"}, ensure_ascii=False)
