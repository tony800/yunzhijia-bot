from __future__ import annotations

import json
import logging
from datetime import datetime

from openai import OpenAI

from app import db
from app.commands import format_repeat_rule
from app.config import settings

logger = logging.getLogger("yunzhijia_bot")

_ACTION_HINTS = ("任务", "需求", "提醒", "备忘", "定时", "改期", "指派", "负责人", "截止", "优先级")


def maybe_handle_natural_action(
    text: str,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
) -> str | None:
    """Use company OpenAI-compatible LLM to parse complex natural-language task/memo commands.

    Returns reply text if an action was executed; returns None to fall back to KB Q&A.
    """
    if not any(h in text for h in _ACTION_HINTS):
        return None
    if not (settings.llm_api_key and settings.llm_base_url and settings.llm_model):
        return None

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")
    open_tasks = db.list_tasks(only_open=True, limit=10)
    open_memos = db.list_memos(only_pending=True, limit=10)

    prompt = (
        f"当前时间：{now_str}\n"
        f"操作人：{operator_name or operator_openid}\n"
        f"现有未闭环任务：{json.dumps([{'code': t['code'], 'title': t['title'], 'assignee': t['assignee'], 'status': t['status'], 'due_date': t['due_date']} for t in open_tasks], ensure_ascii=False)}\n"
        f"现有待提醒备忘：{json.dumps([{'code': m['code'], 'content': m['content'], 'remind_at': m['remind_at'], 'repeat_rule': m['repeat_rule']} for m in open_memos], ensure_ascii=False)}\n\n"
        "请判断用户输入是在【控制任务/备忘/定时提醒】，还是在【咨询业务知识】。\n"
        "仅当明确要新增/修改/取消任务或备忘定时时，输出 JSON（不要输出其他文字）：\n"
        '{"action": "none|create_task|update_task|create_memo|update_memo|cancel_memo", '
        '"code": "", "kind": "req|task", "title": "", "assignee": "", "status": "", '
        '"due_date": "YYYY-MM-DD", "priority": "P0|P1|P2", '
        '"content": "", "remind_at": "YYYY-MM-DD HH:MM", "repeat_rule": "daily:HH:MM|workday:HH:MM|weekly:0..6:HH:MM", "target_users": ""}\n'
        "如果是咨询业务知识，请返回 {\"action\": \"none\"}。"
    )

    try:
        client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=15.0)
        resp = client.chat.completions.create(
            model=settings.llm_model,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = json.loads(raw)
    except Exception as exc:
        logger.debug("自然语言意图解析跳过: %s", exc)
        return None

    action = data.get("action", "none")
    if action == "none":
        return None

    if action == "create_task":
        row = db.create_task(
            kind=data.get("kind") or "req",
            title=data.get("title") or text[:60],
            creator_openid=operator_openid,
            creator_name=operator_name,
            assignee=data.get("assignee") or "",
            priority=data.get("priority") or "P1",
            due_date=data.get("due_date") or "",
            group_id=group_id,
        )
        return f"✅ 已登记 [{row['code']}] {row['title']}（负责人：{row['assignee'] or '待认领'}，状态：{row['status']}）"

    if action == "update_task" and data.get("code"):
        row = db.update_task(
            data["code"],
            status=data.get("status") or None,
            assignee=data.get("assignee") or None,
            due_date=data.get("due_date") or None,
            priority=data.get("priority") or None,
        )
        if row:
            return f"🔄 已更新 [{row['code']}] {row['title']}（状态：{row['status']}，负责人：{row['assignee'] or '待认领'}）"

    if action == "create_memo":
        row = db.create_memo(
            content=data.get("content") or text,
            remind_at=data.get("remind_at") or "",
            repeat_rule=data.get("repeat_rule") or "",
            target_users=data.get("target_users") or "",
            creator_openid=operator_openid,
            creator_name=operator_name,
            group_id=group_id,
        )
        when = format_repeat_rule(row["repeat_rule"]) or row["remind_at"] or "无定时"
        return f"📝 已记录备忘 [{row['code']}] {row['content']}（⏰ {when}）"

    if action == "update_memo" and data.get("code"):
        row = db.update_memo(
            data["code"],
            content=data.get("content") or None,
            remind_at=data.get("remind_at") or None,
            repeat_rule=data.get("repeat_rule") or None,
            status="pending",
        )
        if row:
            when = format_repeat_rule(row["repeat_rule"]) or row["remind_at"]
            return f"⏰ 已更新 [{row['code']}] 提醒时间：{when}"

    if action == "cancel_memo" and data.get("code"):
        row = db.update_memo(data["code"], status="cancelled")
        if row:
            return f"🗑️ 已取消备忘 [{row['code']}] {row['content']}"

    return None
