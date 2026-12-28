from __future__ import annotations

import json
import logging

from app import db, kb_service, meeting_service, query_service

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
            "name": "query_records",
            "description": "统一只读查询已有备忘录(memo)、待办/公共任务(task)、群公告(announcement)、环境占用锁(lock)、群共享记忆(memory)，支持列表、关键词、日期范围、状态筛选与分页。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity": {"type": "string", "enum": ["memo", "task", "announcement", "lock", "memory"]},
                    "owner_filter": {"type": "string", "description": "按人筛选（如 张三），不传则查全部人"},
                    "keyword": {"type": "string", "description": "关键词"},
                    "status": {"type": "string", "description": "状态过滤"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
                    "page": {"type": "integer", "description": "页码，默认1"},
                },
                "required": ["entity"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_meeting_room",
            "description": "云之家智能会议与会议室管理：查会议室(支持人数/地点/类型/设备/名称筛选)、找候选会议室、查会议室详情/类型、创建单个或批量会议(支持提醒与重复)、查我的会议、查会议详情、编辑或取消(删除)会议。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list_rooms",
                            "room_detail",
                            "room_types",
                            "find_available_rooms",
                            "create_meeting",
                            "create_batch_meetings",
                            "list_meetings",
                            "meeting_detail",
                            "update_meeting",
                            "delete_meeting",
                            "check",
                            "book",
                            "cancel",
                        ],
                    },
                    "meeting_id": {"type": "string", "description": "会议ID（查询详情/编辑/取消时使用）"},
                    "meeting_room_id": {"type": "string", "description": "会议室ID"},
                    "room_name": {"type": "string", "description": "会议室名称或关键词"},
                    "title": {"type": "string", "description": "会议主题"},
                    "new_title": {"type": "string", "description": "编辑后的新主题"},
                    "content": {"type": "string", "description": "会议内容/议程"},
                    "place": {"type": "string", "description": "会议地点"},
                    "date": {"type": "string", "description": "日期，如 2026-12-30 / 今天 / 明天 / 本周"},
                    "start_time": {"type": "string", "description": "开始时间，如 14:00 或 明天下午2点"},
                    "end_time": {"type": "string", "description": "结束时间，如 15:30"},
                    "duration": {"type": "string", "description": "会议时长，如 1小时 / 30分钟 / 1.5小时"},
                    "attendees": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "参会人姓名或oid列表",
                    },
                    "min_seats": {"type": "integer", "description": "最少容纳人数筛选"},
                    "type_name": {"type": "string", "description": "会议室类型名称筛选"},
                    "equipment": {"type": "string", "description": "设备筛选：投影仪/电视机/视频会议/白板"},
                    "only_enabled": {"type": "boolean", "description": "是否仅筛选启用会议室，默认true"},
                    "is_remind": {"type": "integer", "description": "是否提前提醒：1提醒/0不提醒"},
                    "remind_minutes": {"type": "integer", "description": "提前提醒分钟数"},
                    "is_repeat": {"type": "integer", "description": "是否重复会议：1/0"},
                    "repeat_type": {"type": "string", "description": "重复类型：1每天/2每周/3每月/4每年"},
                    "repeat_end_time": {"type": "string", "description": "重复结束日期时间"},
                    "confirmed": {"type": "boolean", "description": "用户已确认编辑或取消"},
                    "meetings": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "批量创建时的会议列表",
                    },
                    "topic": {"type": "string", "description": "兼容字段，等同 title"},
                    "code": {"type": "string", "description": "兼容字段，等同 meeting_id"},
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

    if name == "query_records":
        return query_service.execute_query(
            entity=str(args.get("entity") or "memo"),
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=str(args.get("owner_filter") or ""),
            keyword=str(args.get("keyword") or ""),
            status=str(args.get("status") or "all"),
            date_from=str(args.get("date_from") or ""),
            date_to=str(args.get("date_to") or ""),
            page=int(args.get("page") or 1),
        )

    if name == "manage_meeting_room":
        return meeting_service.handle_meeting_action(
            {**args, "group_id": group_id},
            operator_openid=operator_openid,
            operator_name=operator_name,
        )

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
