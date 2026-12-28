from __future__ import annotations

import json
import logging

from app import db, kb_service, query_service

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
    {
        "type": "function",
        "function": {
            "name": "manage_team_links",
            "description": "保存、批量录入、查询或删除团队常用入口导航（测试环境地址、账号、密码、跳板机、常用平台链接等）。当用户发来一段或多条环境地址/账号密码/入口说明时，自动提取并调用本工具存下来。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["upsert", "batch_upsert", "list", "search", "delete"]},
                    "code": {"type": "string", "description": "入口编号，如 LINK-001"},
                    "name": {"type": "string", "description": "入口名称，如 测试环境后台、跳板机"},
                    "url": {"type": "string", "description": "访问地址、IP 或跳板机地址"},
                    "account": {"type": "string", "description": "登录账号"},
                    "password": {"type": "string", "description": "登录密码或口令"},
                    "notes": {"type": "string", "description": "补充说明（如 VPN/跳板机要求）"},
                    "category": {"type": "string", "description": "分类，如 测试环境/发布平台/监控/文档"},
                    "keyword": {"type": "string", "description": "搜索关键词"},
                    "links": {
                        "type": "array",
                        "description": "batch_upsert 时传入多条入口对象",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "url": {"type": "string"},
                                "account": {"type": "string"},
                                "password": {"type": "string"},
                                "notes": {"type": "string"},
                                "category": {"type": "string"},
                            },
                            "required": ["name"],
                        },
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_duty_roster",
            "description": "创建或管理研发轮值/值班表，支持按排班顺序每日/工作日/每周自动轮换提醒、查询今天/指定日期谁值班、临时换班。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create_or_update", "list", "today", "swap", "delete"]},
                    "code": {"type": "string", "description": "值班表编号，如 DUTY-001"},
                    "title": {"type": "string", "description": "值班表名称，如 客诉排查值班"},
                    "members": {"type": "array", "items": {"type": "string"}, "description": "轮值人员顺序名单"},
                    "cycle": {"type": "string", "enum": ["workday", "daily", "weekly"], "description": "轮换周期，默认 workday"},
                    "start_date": {"type": "string", "description": "生效开始日期 YYYY-MM-DD"},
                    "remind_time": {"type": "string", "description": "每日自动提醒时间 HH:MM"},
                    "date": {"type": "string", "description": "查询或换班日期 YYYY-MM-DD，默认今天"},
                    "target_person": {"type": "string", "description": "swap 时指定当天替班/接班人姓名"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_checklist",
            "description": "创建或管理发版/上线标准 Checklist 检查单，支持自然语言逐项勾选完成、查看进度、重置复用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "check_items", "uncheck_items", "list", "detail", "reset", "delete"]},
                    "code": {"type": "string", "description": "检查单编号，如 CHK-001"},
                    "title": {"type": "string", "description": "检查单标题，如 发版上线检查单"},
                    "items": {"type": "array", "items": {"type": "string"}, "description": "create 时的检查项列表"},
                    "item_indices": {"type": "array", "items": {"type": "integer"}, "description": "要勾选/取消勾选的序号列表（从1开始）"},
                    "item_keywords": {"type": "array", "items": {"type": "string"}, "description": "按内容关键词匹配要勾选/取消勾选的检查项"},
                },
                "required": ["action"],
            },
        },
    },
]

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
        ent = str(args.get("entity") or "memo")
        default_st = "pending" if ent == "memo" else ("open" if ent == "task" else "all")
        return query_service.execute_query(
            entity=ent,
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=str(args.get("owner_filter") or ""),
            keyword=str(args.get("keyword") or ""),
            status=str(args.get("status") or default_st),
            date_from=str(args.get("date_from") or ""),
            date_to=str(args.get("date_to") or ""),
            page=int(args.get("page") or 1),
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

    if name == "manage_team_links":
        return _exec_manage_team_links(args, operator_name=operator_name, group_id=group_id)

    if name == "manage_duty_roster":
        return _exec_manage_duty_roster(args, operator_name=operator_name, group_id=group_id)

    if name == "manage_checklist":
        return _exec_manage_checklist(args, operator_name=operator_name, group_id=group_id)

    return json.dumps({"error": f"未知工具 {name}"}, ensure_ascii=False)


def _upsert_single_link(entry: dict, *, operator_name: str, group_id: str) -> dict:
    title = str(entry.get("name") or "").strip()
    existing = next(
        (x for x in db.list_tracker_items(kind="link", status="active", limit=100) if x["title"].lower() == title.lower()),
        None,
    )
    old_meta = json.loads(existing["meta_json"] or "{}") if existing else {}
    meta = {
        "url": str(entry.get("url") if entry.get("url") is not None else old_meta.get("url") or "").strip(),
        "account": str(entry.get("account") if entry.get("account") is not None else old_meta.get("account") or "").strip(),
        "password": str(entry.get("password") if entry.get("password") is not None else old_meta.get("password") or "").strip(),
        "notes": str(entry.get("notes") if entry.get("notes") is not None else old_meta.get("notes") or "").strip(),
        "category": str(entry.get("category") if entry.get("category") is not None else old_meta.get("category") or "").strip(),
    }
    return db.upsert_tracker_item(
        kind="link",
        title=title or "未命名入口",
        status="active",
        owner=operator_name or (existing["owner"] if existing else ""),
        meta=meta,
        group_id=group_id,
        created_by=operator_name,
        code=existing["code"] if existing else None,
    )


def _exec_manage_team_links(args: dict, *, operator_name: str, group_id: str) -> str:
    act = args.get("action")
    if act == "upsert":
        row = _upsert_single_link(args, operator_name=operator_name, group_id=group_id)
        return json.dumps({"saved": row, "meta": json.loads(row["meta_json"] or "{}")}, ensure_ascii=False)
    if act == "batch_upsert":
        saved = [_upsert_single_link(item, operator_name=operator_name, group_id=group_id) for item in (args.get("links") or []) if item.get("name")]
        return json.dumps({"count": len(saved), "codes": [r["code"] for r in saved]}, ensure_ascii=False)
    if act in ("list", "search"):
        kw = str(args.get("keyword") or args.get("name") or "").strip()
        items, total = db.query_tracker_items_filtered(
            kind="link", group_id=group_id, keyword=kw, status="active", page=1, page_size=20
        )
        out = [{"code": x["code"], "name": x["title"], **json.loads(x["meta_json"] or "{}")} for x in items]
        return json.dumps({"total": total, "items": out}, ensure_ascii=False)
    if act == "delete":
        code = str(args.get("code") or "").strip()
        if not code and args.get("name"):
            nm = str(args["name"]).strip().lower()
            hit = next((x for x in db.list_tracker_items(kind="link", status="active", limit=100) if x["title"].lower() == nm), None)
            code = hit["code"] if hit else ""
        row = db.delete_tracker_item(code) if code else None
        return json.dumps(row or {"error": "未找到对应入口"}, ensure_ascii=False)
    return json.dumps({"error": f"不支持的操作: {act}"}, ensure_ascii=False)


def _exec_manage_duty_roster(args: dict, *, operator_name: str, group_id: str) -> str:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    act = args.get("action")

    if act == "create_or_update":
        title = str(args.get("title") or "团队值班表").strip()
        code = str(args.get("code") or "").strip() or None
        existing = db.get_tracker_item_by_code(code) if code else next(
            (x for x in db.list_tracker_items(kind="duty", status="active", limit=50) if x["title"].lower() == title.lower()),
            None,
        )
        old_meta = json.loads(existing["meta_json"] or "{}") if existing else {}
        members = [str(m).strip().lstrip("@") for m in (args.get("members") or old_meta.get("members") or []) if str(m).strip()]
        meta = {
            "members": members,
            "cycle": str(args.get("cycle") or old_meta.get("cycle") or "workday"),
            "start_date": str(args.get("start_date") or old_meta.get("start_date") or today.strftime("%Y-%m-%d")),
            "remind_time": str(args.get("remind_time") if args.get("remind_time") is not None else old_meta.get("remind_time") or ""),
            "overrides": old_meta.get("overrides") or {},
            "last_reminded_date": old_meta.get("last_reminded_date") or "",
        }
        row = db.upsert_tracker_item(
            kind="duty",
            title=title,
            status="active",
            owner=operator_name,
            meta=meta,
            group_id=group_id,
            created_by=operator_name,
            code=existing["code"] if existing else None,
        )
        today_person = db.compute_duty_person(meta, today)
        return json.dumps({"roster": row, "meta": meta, "today_person": today_person}, ensure_ascii=False)

    if act in ("list", "today"):
        target_str = str(args.get("date") or today.strftime("%Y-%m-%d"))[:10]
        target_date = datetime.strptime(target_str, "%Y-%m-%d").date()
        tomorrow_date = target_date + timedelta(days=1)
        items = db.list_tracker_items(kind="duty", status="active", limit=30)
        res = []
        for x in items:
            m = json.loads(x["meta_json"] or "{}")
            res.append(
                {
                    "code": x["code"],
                    "title": x["title"],
                    "members": m.get("members") or [],
                    "cycle": m.get("cycle") or "workday",
                    "remind_time": m.get("remind_time") or "",
                    "duty_on_date": db.compute_duty_person(m, target_date),
                    "duty_next_day": db.compute_duty_person(m, tomorrow_date),
                }
            )
        return json.dumps({"date": target_str, "rosters": res}, ensure_ascii=False)

    if act == "swap":
        target_str = str(args.get("date") or today.strftime("%Y-%m-%d"))[:10]
        person = str(args.get("target_person") or "").strip().lstrip("@")
        if not person:
            return json.dumps({"error": "请指定接班/替班人姓名"}, ensure_ascii=False)
        code = str(args.get("code") or "").strip()
        title = str(args.get("title") or "").strip().lower()
        items = db.list_tracker_items(kind="duty", status="active", limit=30)
        target = next((x for x in items if (code and x["code"].upper() == code.upper()) or (title and title in x["title"].lower())), None)
        if not target and len(items) == 1:
            target = items[0]
        if not target:
            return json.dumps({"error": "未找到对应的活跃值班表，请指定值班表名称或编号"}, ensure_ascii=False)
        m = json.loads(target["meta_json"] or "{}")
        overrides = m.get("overrides") or {}
        overrides[target_str] = person
        m["overrides"] = overrides
        row = db.upsert_tracker_item(
            kind="duty", title=target["title"], status="active", owner=target["owner"], meta=m, code=target["code"]
        )
        return json.dumps({"updated": row["code"], "title": row["title"], "date": target_str, "person": person}, ensure_ascii=False)

    if act == "delete" and args.get("code"):
        row = db.delete_tracker_item(str(args["code"]))
        return json.dumps(row or {"error": "未找到值班表"}, ensure_ascii=False)

    return json.dumps({"error": f"不支持的操作: {act}"}, ensure_ascii=False)


def _exec_manage_checklist(args: dict, *, operator_name: str, group_id: str) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now_str = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    act = args.get("action")

    if act == "create":
        raw_items = [str(x).strip() for x in (args.get("items") or []) if str(x).strip()]
        if not raw_items:
            return json.dumps({"error": "Checklist 至少需要一个检查项"}, ensure_ascii=False)
        items_obj = [{"index": i, "text": txt, "done": False, "by": "", "at": ""} for i, txt in enumerate(raw_items, 1)]
        row = db.upsert_tracker_item(
            kind="checklist",
            title=str(args.get("title") or "发版检查清单").strip(),
            status="active",
            owner=operator_name,
            meta={"items": items_obj},
            group_id=group_id,
            created_by=operator_name,
        )
        return json.dumps({"checklist": row, "items": items_obj}, ensure_ascii=False)

    if act == "list":
        rows = db.list_tracker_items(kind="checklist", status="active", limit=20)
        res = []
        for r in rows:
            its = json.loads(r["meta_json"] or "{}").get("items") or []
            done_cnt = sum(1 for it in its if it.get("done"))
            res.append({"code": r["code"], "title": r["title"], "done": done_cnt, "total": len(its)})
        return json.dumps(res, ensure_ascii=False)

    # 定位单个 checklist
    code = str(args.get("code") or "").strip()
    title = str(args.get("title") or "").strip().lower()
    active_rows = db.list_tracker_items(kind="checklist", status="active", limit=20)
    target = next((x for x in active_rows if (code and x["code"].upper() == code.upper()) or (title and title in x["title"].lower())), None)
    if not target and len(active_rows) == 1:
        target = active_rows[0]
    if not target:
        return json.dumps({"error": "未找到对应的检查单，请指定编号或名称"}, ensure_ascii=False)

    meta = json.loads(target["meta_json"] or "{}")
    its = meta.get("items") or []

    if act == "detail":
        done_cnt = sum(1 for it in its if it.get("done"))
        return json.dumps({"code": target["code"], "title": target["title"], "done": done_cnt, "total": len(its), "items": its}, ensure_ascii=False)

    if act in ("check_items", "uncheck_items"):
        mark_done = act == "check_items"
        indices = set(int(i) for i in (args.get("item_indices") or []))
        kws = [str(k).strip().lower() for k in (args.get("item_keywords") or []) if str(k).strip()]
        changed = []
        for it in its:
            hit = (it["index"] in indices) or any(kw in it["text"].lower() for kw in kws)
            if hit:
                it["done"] = mark_done
                it["by"] = operator_name if mark_done else ""
                it["at"] = now_str if mark_done else ""
                changed.append(it["index"])
        db.upsert_tracker_item(
            kind="checklist", title=target["title"], status="active", owner=target["owner"], meta={"items": its}, code=target["code"]
        )
        done_cnt = sum(1 for it in its if it.get("done"))
        return json.dumps(
            {
                "code": target["code"],
                "title": target["title"],
                "changed_indices": changed,
                "done": done_cnt,
                "total": len(its),
                "all_done": done_cnt == len(its) and len(its) > 0,
                "items": its,
            },
            ensure_ascii=False,
        )

    if act == "reset":
        for it in its:
            it["done"] = False
            it["by"] = ""
            it["at"] = ""
        db.upsert_tracker_item(
            kind="checklist", title=target["title"], status="active", owner=target["owner"], meta={"items": its}, code=target["code"]
        )
        return json.dumps({"code": target["code"], "title": target["title"], "reset": True, "total": len(its)}, ensure_ascii=False)

    if act == "delete":
        row = db.delete_tracker_item(target["code"])
        return json.dumps(row or {"error": "删除失败"}, ensure_ascii=False)

    return json.dumps({"error": f"不支持的操作: {act}"}, ensure_ascii=False)
