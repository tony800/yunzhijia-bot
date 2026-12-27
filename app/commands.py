from __future__ import annotations

import json
import re

from app import db
from app.nlp_time import parse_chinese_schedule

HELP_TEXT = """我是研发群【AI 研发秘书】，你可以像对真人秘书一样直接用自然语言和我沟通：

【1. 智能备忘录与分秒级到点提醒】
• 30秒后提醒我检查日志 / 明天15:20:30提醒@张三 核对对账单
• 每周五17:00提醒大家 填写周报 / 记个备忘：对账单需补单测（纯备忘随每日简报带出）
• 备忘列表 / 改期 MEMO-001 明天10点 / 取消提醒 MEMO-001

【2. 公共任务跟踪（所有人可改 · 截止自动联动提醒）】
• 登记任务/需求：<内容> [@负责人] [截止时间] [P0|P1|P2]（也支持自然语言直接描述）
• 认领 REQ-001 / 完成 REQ-001 / 把 REQ-001 负责人改成李四
• 任务列表 / 需求统计 / 今日简报

【3. 共享环境锁 & 会议室 & 群记忆】
• 占用 UAT环境 联调抹零 / 释放 UAT环境 / 环境状态
• 查会议室 / 订明天14:00-15:00 301会议室
• 记住 测试账号：admin / 123456（之后直接问即可）
• 总结刚才的讨论 / 发布公告 <内容> [每日09:30] / 直接提问《智慧记业务架构》知识"""

_CODE_RE = re.compile(r"\b((?:REQ|TASK)-\d+)\b", re.IGNORECASE)
_MEMO_CODE_RE = re.compile(r"\b(MEMO-\d+)\b", re.IGNORECASE)
_DUE_RE = re.compile(r"(?:截止|到期|due)[:：]?\s*(\d{4}-\d{2}-\d{2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)", re.IGNORECASE)
_PRIORITY_RE = re.compile(r"\b(P[012])\b", re.IGNORECASE)
_ASSIGNEE_RE = re.compile(r"(?:负责人[:：]\s*@?([^\s]+)|@([^\s]+))")
_REMIND_TIME_RE = re.compile(r"每日\s*(\d{1,2}:\d{2})")
_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_repeat_rule(rule: str) -> str:
    if not rule:
        return ""
    if rule.startswith("daily:"):
        return f"每天 {rule.split(':', 1)[1]}"
    if rule.startswith("workday:"):
        return f"工作日 {rule.split(':', 1)[1]}"
    if rule.startswith("weekly:"):
        parts = rule.split(":")
        return f"每{_WEEKDAY_NAMES[int(parts[1])]} {parts[2]}:{parts[3]}"
    return rule


def _strip_mentions(text: str) -> str:
    return re.sub(r"^@\S+\s+", "", text.strip()).strip()


def _extract_task_fields(raw: str) -> tuple[str, str, str, str]:
    text = raw
    due_date = ""
    if m := _DUE_RE.search(text):
        due_date = m.group(1).strip()
        text = text[: m.start()] + " " + text[m.end() :]
    else:
        parsed = parse_chinese_schedule(text)
        if parsed.remind_at:
            due_date = parsed.remind_at
            text = parsed.cleaned_text

    priority = "P1"
    if m := _PRIORITY_RE.search(text):
        priority = m.group(1).upper()
        text = text[: m.start()] + " " + text[m.end() :]

    assignee = ""
    if m := _ASSIGNEE_RE.search(text):
        assignee = (m.group(1) or m.group(2) or "").strip()
        text = text[: m.start()] + " " + text[m.end() :]

    title = re.sub(r"(?:前完成|之前|前)$", "", re.sub(r"\s+", " ", text).strip()).strip(" ：:,，。")
    return title, assignee, due_date, priority


def format_stats_text(stats: dict) -> str:
    by_st = stats["by_status"]
    lines = [
        f"📊 公共事项进度总览（总计 {stats['total']} 项，未闭环 {stats['open_total']} 项）",
        f"• 待认领：{by_st.get('待认领', 0)} | 进行中：{by_st.get('进行中', 0)} | 待验收：{by_st.get('待验收', 0)} | 已阻塞：{by_st.get('已阻塞', 0)} | 已完成：{by_st.get('已完成', 0)}",
    ]
    if stats["overdue"]:
        lines.append(f"• 已超期（{len(stats['overdue'])}）：" + "；".join(f"[{r['code']}] {r['title']}" for r in stats["overdue"][:4]))
    if stats["due_today"]:
        lines.append(f"• 今日到期（{len(stats['due_today'])}）：" + "；".join(f"[{r['code']}] {r['title']}" for r in stats["due_today"][:4]))
    return "\n".join(lines)


def format_daily_reminder(*, only_when_open_tasks: bool = True) -> str | None:
    stats = db.get_task_stats()
    open_items = db.list_tasks(only_open=True, limit=10)
    plain_memos = db.list_plain_memos(limit=10)
    locks = db.list_tracker_items(kind="lock", status="active", limit=10)

    if only_when_open_tasks and not open_items:
        return None
    if not open_items and not plain_memos and not locks:
        return None

    lines = ["📋 【未完成任务提醒】" if only_when_open_tasks else "📋 【当前工作简报】"]
    if open_items:
        lines.append(format_stats_text(stats))
        lines.append("📌 未闭环公共事项：")
        for item in open_items[:8]:
            owner = item["assignee"] or "待认领"
            due = f" | 截止 {item['due_date']}" if item["due_date"] else ""
            lines.append(f"  • [{item['code']}][{item['status']}] {item['title']}（@{owner}{due}）")

    if plain_memos:
        lines.append("\n📝 备忘录随手记（无定时）：")
        for m in plain_memos:
            who = f"（{m['target_users']}）" if m["target_users"] else ""
            lines.append(f"  • [{m['code']}] {m['content']}{who}")

    if locks:
        lines.append("\n🔒 当前环境/资源占用：")
        for lk in locks:
            meta = json.loads(lk["meta_json"] or "{}")
            purpose = f" - {meta['purpose']}" if meta.get("purpose") else ""
            lines.append(f"  • {lk['title']}：@{lk['owner']}{purpose}")

    return "\n".join(lines)


def _clean_memo_content(text: str, targets: list[str]) -> str:
    s = text
    for t in targets:
        s = s.replace(f"@{t}", "")
    s = re.sub(r"^(?:请|帮我|帮忙|麻烦)?(?:记个备忘|记一下|备忘录|备忘|定时提醒|到点提醒|提醒我|提醒大家|提醒)[:：,\s]*", "", s)
    s = re.sub(r"^(?:提醒我|提醒大家|提醒|去|要)\s*", "", s)
    return re.sub(r"\s+", " ", s).strip(" ：:,，。")


def _try_handle_memo(text: str, *, operator_openid: str, operator_name: str, group_id: str) -> str | None:
    if text in {"备忘列表", "我的备忘", "提醒列表", "定时列表", "查看备忘", "查看提醒", "备忘录"}:
        rows = db.list_memos(only_pending=True, limit=15)
        if not rows:
            return "当前没有待提醒的备忘录。"
        lines = ["📝 当前待处理备忘录："]
        for r in rows:
            when = format_repeat_rule(r["repeat_rule"]) or r["remind_at"] or "无定时（随每日简报带出）"
            who = f"（提醒：{r['target_users']}）" if r["target_users"] else ""
            lines.append(f"• [{r['code']}] {r['content']} | ⏰ {when}{who}")
        return "\n".join(lines)

    if any(text.startswith(p) for p in ("取消提醒", "删除提醒", "取消备忘", "删除备忘", "完成备忘", "关闭提醒")):
        m = _MEMO_CODE_RE.search(text)
        if not m:
            return "请指定备忘编号，例如：取消提醒 MEMO-001"
        target_status = "done" if text.startswith("完成") else "cancelled"
        row = db.update_memo(m.group(1), status=target_status)
        if not row:
            return f"未找到备忘 {m.group(1).upper()}"
        return f"🗑️ [{row['code']}] {row['content']} — {'已完成' if target_status == 'done' else '已取消'}。"

    if text.startswith(("改期", "修改提醒", "修改备忘", "调整提醒")) and (m := _MEMO_CODE_RE.search(text)):
        code = m.group(1)
        rest = (text[: m.start()] + " " + text[m.end() :]).strip()
        parsed = parse_chinese_schedule(rest)
        if not parsed.remind_at and not parsed.repeat_rule:
            return "请提供新的提醒时间，例如：改期 MEMO-001 明天上午10点"
        row = db.update_memo(code, remind_at=parsed.remind_at, repeat_rule=parsed.repeat_rule, status="pending")
        if not row:
            return f"未找到备忘 {code.upper()}"
        when = format_repeat_rule(row["repeat_rule"]) or row["remind_at"]
        return f"⏰ 已更新 [{row['code']}] 的提醒时间为：{when}"

    if not any(k in text for k in ("提醒", "备忘", "记一下", "记个", "闹钟", "定时")):
        return None
    if any(q in text for q in ("怎么", "如何", "为什么", "原理", "报错", "文档", "表结构")):
        return None

    parsed = parse_chinese_schedule(text)
    content = _clean_memo_content(parsed.cleaned_text, parsed.targets)
    if not content:
        return "请补充提醒或备忘内容，例如：明天15:20:30提醒我 核对对账单"

    targets = parsed.targets[:]
    if not targets and "我" in text and operator_name:
        targets = [operator_name]
    target_str = " ".join(f"@{t}" for t in targets)

    row = db.create_memo(
        content=content,
        remind_at=parsed.remind_at,
        repeat_rule=parsed.repeat_rule,
        target_users=target_str,
        creator_openid=operator_openid,
        creator_name=operator_name,
        group_id=group_id,
    )
    when = format_repeat_rule(row["repeat_rule"]) or row["remind_at"] or "无定时（将随每日简报带出）"
    who_msg = f"\n提醒对象：{row['target_users']}" if row["target_users"] else ""
    return f"📝 已记录备忘 [{row['code']}]\n内容：{row['content']}\n⏰ 提醒时间：{when}{who_msg}"


def _try_natural_task_update(text: str) -> str | None:
    m = _CODE_RE.search(text)
    if not m or not any(k in text for k in ("改", "设", "指派", "转给", "调", "更新")):
        return None
    code = m.group(1)
    new_status = next((st for st in db.VALID_STATUSES if st in text), None)
    parsed = parse_chinese_schedule(text)
    new_due = parsed.remind_at if parsed.remind_at else None

    new_assignee = None
    if am := re.search(r"(?:负责人(?:改[成到为]|设为)?|指派给|转给)\s*@?([^\s,，。]+)", text):
        new_assignee = am.group(1).strip()
    elif parsed.targets:
        new_assignee = parsed.targets[0]

    new_priority = None
    if pm := _PRIORITY_RE.search(text):
        new_priority = pm.group(1).upper()

    if not any((new_status, new_due, new_assignee, new_priority)):
        return None

    row = db.update_task(code, status=new_status, assignee=new_assignee, due_date=new_due, priority=new_priority)
    if not row:
        return f"未找到编号 {code.upper()}"
    return (
        f"🔄 已更新 [{row['code']}] {row['title']}\n"
        f"状态：{row['status']} | 负责人：{row['assignee'] or '待认领'} | 优先级：{row['priority']}"
        + (f" | 截止：{row['due_date']}" if row["due_date"] else "")
    )


def try_handle_fast_command(
    raw_content: str,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
) -> str | None:
    text = _strip_mentions(raw_content)
    if not text or text in {"帮助", "help", "/help", "菜单", "你能做什么", "你好，你能做什么呢?", "你好，你能做什么呢？"}:
        return HELP_TEXT

    # 1. 简报 / 统计
    if text in {"今日简报", "每日简报", "工作简报", "简报"}:
        return format_daily_reminder(only_when_open_tasks=False) or "当前暂无未闭环公共事项、纯备忘或环境占用 🎉"
    if text in {"需求统计", "任务统计", "统计", "进度统计"}:
        return format_stats_text(db.get_task_stats())

    # 2. 群常用 FAQ 快速记忆：记住 <标题>：<内容>
    if text.startswith("记住"):
        body = re.sub(r"^记住[:：\s]*", "", text).strip()
        if "：" in body or ":" in body:
            title, content = re.split(r"[:：]", body, maxsplit=1)
        elif "是" in body:
            title, content = body.split("是", 1)
        else:
            parts = body.split(maxsplit=1)
            if len(parts) < 2:
                return "格式：记住 测试账号：admin / 123456"
            title, content = parts[0], parts[1]
        row = db.save_group_memory(title=title.strip(), content=content.strip(), category="faq", creator_name=operator_name, group_id=group_id)
        return f"🧠 已记住「{row['title']}」：{row['content']}"

    # 3. 共享环境 / 资源占用锁
    if text in {"环境状态", "资源状态", "占用列表", "谁在用环境"}:
        locks = db.list_tracker_items(kind="lock", status="active", limit=20)
        if not locks:
            return "当前所有共享环境/资源均空闲 ✅"
        return "🔒 当前占用中的资源：\n" + "\n".join(
            f"• [{lk['code']}] {lk['title']} — @{lk['owner']}（{(json.loads(lk['meta_json'] or '{}')).get('purpose', '未填用途')}）"
            for lk in locks
        )

    if text.startswith("占用"):
        body = text[2:].strip()
        parts = body.split(maxsplit=1)
        if not parts:
            return "请指定资源名称，例如：占用 UAT环境 联调对账"
        res_name = parts[0]
        purpose = parts[1] if len(parts) > 1 else ""
        for lk in db.list_tracker_items(kind="lock", status="active", limit=30):
            if lk["title"].lower() == res_name.lower():
                return f"⚠️ {res_name} 正被 @{lk['owner']} 占用（[{lk['code']}]），请先协调释放。"
        row = db.upsert_tracker_item(
            kind="lock", title=res_name, status="active", owner=operator_name or operator_openid,
            meta={"purpose": purpose}, group_id=group_id, created_by=operator_name,
        )
        return f"🔒 已登记占用 [{row['code']}] {row['title']}（占用人：@{row['owner']}）"

    if text.startswith("释放"):
        res_name = text[2:].strip()
        for lk in db.list_tracker_items(kind="lock", status="active", limit=30):
            if lk["title"].lower() == res_name.lower() or lk["code"].upper() == res_name.upper():
                db.upsert_tracker_item(kind="lock", title=lk["title"], status="released", owner=lk["owner"], code=lk["code"])
                return f"🔓 已释放 {lk['title']}（原占用人：@{lk['owner']}）。"
        return f"未找到占用中的资源「{res_name}」。"

    # 4. 登记公共需求 / 任务（支持自然语言前缀）
    for prefixes, kind, label in (
        (("登记需求", "新建需求", "新增需求", "提需求", "帮我提个需求", "帮我记个需求"), "req", "公共需求"),
        (("登记任务", "新建任务", "新增任务", "帮我记个任务"), "task", "公共任务"),
    ):
        for p in prefixes:
            if text.startswith(p):
                body = text[len(p) :].strip(" ：:,，")
                title, assignee, due_date, priority = _extract_task_fields(body)
                if not title:
                    return f"请填写{label}内容，例如：{p} 优化对账单导出 @张三 明天15:30 P1"
                row = db.create_task(
                    kind=kind, title=title, creator_openid=operator_openid, creator_name=operator_name,
                    assignee=assignee, priority=priority, due_date=due_date, group_id=group_id,
                )
                due_msg = f"\n⏰ 已自动设置截止联动提醒：{row['due_date']}" if row["due_date"] else ""
                return (
                    f"✅ 已登记{label} [{row['code']}]（{row['priority']}）\n"
                    f"内容：{row['title']}\n负责人：{row['assignee'] or '待认领'} | 状态：{row['status']}{due_msg}"
                )

    # 5. 认领 / 完成 / 阻塞 / 更新
    if text.startswith("认领") and (m := _CODE_RE.search(text)):
        row = db.update_task(m.group(1), status="进行中", assignee=operator_name or operator_openid)
        return f"🙋 {operator_name or '你'} 已认领 [{row['code']}] {row['title']}。" if row else f"未找到 {m.group(1).upper()}"

    for verb, target_status in (("完成", "已完成"), ("完结", "已完成"), ("关闭", "已完成"), ("阻塞", "已阻塞"), ("验收", "待验收")):
        if text.startswith(verb) and (m := _CODE_RE.search(text)):
            row = db.update_task(m.group(1), status=target_status)
            return f"✅ [{row['code']}] {row['title']} 已更新为「{row['status']}」。" if row else f"未找到 {m.group(1).upper()}"

    if text.startswith("更新") and (m := _CODE_RE.search(text)):
        code = m.group(1)
        rest = text[m.end() :]
        new_status = next((st for st in db.VALID_STATUSES if st in rest), None)
        _, assignee, due_date, priority = _extract_task_fields(rest)
        row = db.update_task(
            code,
            status=new_status,
            assignee=assignee if _ASSIGNEE_RE.search(rest) else None,
            due_date=due_date if (_DUE_RE.search(rest) or parse_chinese_schedule(rest).remind_at) else None,
            priority=priority if _PRIORITY_RE.search(rest) else None,
        )
        return (
            f"🔄 已更新 [{row['code']}] 状态：{row['status']} | 负责人：{row['assignee'] or '待认领'}"
            + (f" | 截止：{row['due_date']}" if row["due_date"] else "")
            if row else f"未找到 {code.upper()}"
        )

    if nl_task := _try_natural_task_update(text):
        return nl_task

    # 6. 任务列表
    if text in {"需求列表", "公共需求列表", "任务列表", "待办", "群任务列表"}:
        rows = db.list_tasks(only_open=True, limit=15)
        if not rows:
            return "当前没有未闭环的公共事项 🎉"
        return "📋 当前未闭环公共事项：\n" + "\n".join(
            f"• [{r['code']}][{r['priority']}][{r['status']}] {r['title']}（{r['assignee'] or '待认领'}"
            + (f"，截止 {r['due_date']}" if r["due_date"] else "") + "）"
            for r in rows
        )

    # 7. 公告管理
    if text.startswith(("发布公告", "发公告", "新增公告")):
        body = re.sub(r"^(?:发布公告|发公告|新增公告)[：:\s]*", "", text).strip()
        remind_time = ""
        if m := _REMIND_TIME_RE.search(body):
            hh, mm = m.group(1).split(":")
            remind_time = f"{int(hh):02d}:{mm}"
            body = (body[: m.start()] + " " + body[m.end() :]).strip()
        if not body:
            return "请填写公告内容，例如：发布公告 本周四晚8点发版 每日09:30"
        ann = db.create_announcement(content=body, creator_name=operator_name, remind_time=remind_time)
        return f"📢 公告 #{ann['id']} 已发布：\n{ann['content']}" + (f"\n⏰ 每日 {ann['remind_time']} 播报" if ann["remind_time"] else "")

    if text in {"查看公告", "公告", "公告列表"}:
        anns = db.list_announcements(only_active=True, limit=5)
        if not anns:
            return "当前暂无有效群公告。"
        return "📢 当前有效群公告：\n" + "\n".join(f"• [#{a['id']}] {a['content']}" for a in anns)

    if text.startswith(("撤回公告", "删除公告")) and (m := re.search(r"(\d+)", text)):
        ok = db.deactivate_announcement(int(m.group(1)))
        return f"🗑️ 公告 #{m.group(1)} 已撤回。" if ok else f"未找到公告 #{m.group(1)}。"

    # 8. 智能备忘录与分秒级定时提醒
    if memo_reply := _try_handle_memo(text, operator_openid=operator_openid, operator_name=operator_name, group_id=group_id):
        return memo_reply

    return None
