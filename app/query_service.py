from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.nlp_time import format_repeat_rule, parse_chinese_schedule

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_PAGE_SIZE = 5

_MEMO_STATUS_LABEL = {
    "pending": "待提醒",
    "sent": "已提醒",
    "done": "已完成",
    "cancelled": "已取消",
}

_INDEX_REF_RE = re.compile(r"第\s*(\d+)\s*条")
_CODE_MEMO_RE = re.compile(r"(?<![A-Za-z0-9_-])(MEMO-\d+)(?![A-Za-z0-9_-])", re.IGNORECASE)
_CODE_TASK_RE = re.compile(r"(?<![A-Za-z0-9_-])((?:REQ|TASK)-\d+)(?![A-Za-z0-9_-])", re.IGNORECASE)
_CODE_LOCK_RE = re.compile(r"(?<![A-Za-z0-9_-])(LOCK-\d+)(?![A-Za-z0-9_-])", re.IGNORECASE)
_CODE_ANN_RE = re.compile(r"(?:公告\s*#?|#)(\d+)")
_CODE_MEM_RE = re.compile(r"(?:记忆\s*#?)(\d+)")


def _now_shanghai() -> datetime:
    return datetime.now(SHANGHAI_TZ).replace(tzinfo=None)


def _session_key(group_id: str, operator_openid: str, operator_name: str) -> str:
    if group_id:
        return f"grp:{group_id}"
    return f"dm:{operator_openid or operator_name or 'anon'}"


def _norm_short_reply(text: str) -> str:
    s = re.sub(r"[。！!，,\s]+$", "", text.strip())
    s = re.sub(r"^(?:好的|行|嗯|ok|OK)[，,\s]*", "", s)
    return s.strip()


def _is_confirm_text(text: str) -> bool:
    norm = _norm_short_reply(text)
    return norm in {"确认", "确认一下", "确认删除", "确认取消", "确认撤回"} or norm.startswith(
        ("确认删除", "确认取消", "确认撤回")
    )


def _is_cancel_pending_text(text: str) -> bool:
    return _norm_short_reply(text) in {"取消", "不用了", "算了", "不删了", "取消操作"}


def clear_pending_delete_unless_followup(
    text: str,
    *,
    group_id: str = "",
    operator_openid: str = "",
    operator_name: str = "",
    db_path=None,
) -> None:
    """Clear stale pending_delete when a new unrelated command or LLM query arrives."""
    if _is_confirm_text(text) or _is_cancel_pending_text(text):
        return
    if _INDEX_REF_RE.search(text) or text in {"下一页", "下页", "上一页", "上页"}:
        return
    skey = _session_key(group_id, operator_openid, operator_name)
    refs, meta = db.get_query_refs(skey, db_path=db_path)
    if meta.get("pending_delete"):
        meta.pop("pending_delete", None)
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)


def _extract_date_bounds(text: str) -> tuple[str, str, str]:
    ref = _now_shanghai().date()
    if m := re.search(r"(\d{4}-\d{2}-\d{2})", text):
        d = m.group(1)
        return d, d, d
    if any(w in text for w in ("今天", "今日")):
        d = ref.strftime("%Y-%m-%d")
        return d, d, "今天"
    if any(w in text for w in ("明天", "明日")):
        d = (ref + timedelta(days=1)).strftime("%Y-%m-%d")
        return d, d, "明天"
    if "昨天" in text:
        d = (ref - timedelta(days=1)).strftime("%Y-%m-%d")
        return d, d, "昨天"
    if any(w in text for w in ("本周", "这周")):
        start = ref - timedelta(days=ref.weekday())
        end = start + timedelta(days=6)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), "本周"
    if "本月" in text:
        start = ref.replace(day=1)
        next_m = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        end = next_m - timedelta(days=1)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), "本月"
    return "", "", ""


def _extract_owner_filter(text: str, operator_name: str) -> str:
    cleaned = re.sub(r"^(?:请|帮我)?(?:查一下|查下|查询|查看|搜一下|搜索|找一下|列出|看看)\s*", "", text.strip())
    if m := re.search(r"(?:@([^\s，。,?？]+)|([^\s，。,?？]+)的(?:备忘录|备忘|笔记|提醒|待办|任务|需求))", cleaned):
        who = (m.group(1) or m.group(2) or "").strip()
        if who in ("我", "本人", "自己"):
            return operator_name
        if who and who not in ("所有", "全部", "大家", "群里", "关于", "已完成", "未完成", "已逾期", "今天", "明天", "本周", "已取消"):
            return who
    if any(w in text for w in ("我的备忘", "我的提醒", "我的待办", "我的任务", "我的需求", "我有哪些待办")):
        return operator_name
    return ""


def _extract_keyword(text: str, domain_words: tuple[str, ...]) -> str:
    stop_words = (
        "所有人的", "全部人的", "大家的", "我的", "我有哪些", "今天", "明天", "昨天", "本周", "这周", "本月",
        "已完成的", "已完成", "完成了", "未完成", "未闭环", "待提醒", "已提醒",
        "已取消", "已逾期", "逾期", "已阻塞", "待验收", "进行中", "待认领",
        "已撤回", "纯备忘", "无定时", "已", "未",
        *domain_words,
    )
    if m := re.search(r"(?:关于|包含|关键字|关键词)[:：\s]*([^\s，。,?？]+)", text):
        kw = m.group(1)
        for dw in stop_words:
            kw = kw.replace(dw, "")
        return kw.strip(" 的")
    if m := re.search(r"(?:搜一下|搜索|查找|查一下|查询|找一下)\s*([^\s，。,?？]+)", text):
        cand = m.group(1)
        for stop in stop_words:
            cand = cand.replace(stop, "")
        return cand.strip(" 的")
    return ""


def _extract_memo_status(text: str) -> str:
    if any(w in text for w in ("已完成", "完成了", "完结")):
        return "done"
    if any(w in text for w in ("已取消", "取消的")):
        return "cancelled"
    if any(w in text for w in ("已提醒", "提醒过")):
        return "sent"
    if any(w in text for w in ("纯备忘", "无定时")):
        return "plain"
    if any(w in text for w in ("逾期", "过期")):
        return "overdue"
    if any(w in text for w in ("全部", "所有", "历史")):
        return "all"
    if any(w in text for w in ("待提醒", "未提醒")):
        return "pending"
    return "pending"


def _extract_task_status(text: str) -> str:
    if any(w in text for w in ("已完成", "完成了", "已完结")):
        return "已完成"
    if any(w in text for w in ("已逾期", "逾期")):
        return "overdue"
    if "已阻塞" in text or "阻塞" in text:
        return "已阻塞"
    if "待验收" in text:
        return "待验收"
    if "进行中" in text:
        return "进行中"
    if "待认领" in text:
        return "待认领"
    if any(w in text for w in ("全部", "所有", "历史")):
        return "all"
    if any(w in text for w in ("未完成", "未闭环", "有哪些待办", "我的待办", "待办")):
        return "open"
    return "open"


def _format_paged_list(
    *,
    header: str,
    lines: list[str],
    total: int,
    page: int,
    page_size: int,
    empty_msg: str,
) -> str:
    if not lines:
        return empty_msg
    start_idx = (page - 1) * page_size + 1
    end_idx = start_idx + len(lines) - 1
    out = [f"{header}（共 {total} 条，当前第 {page} 页 {start_idx}~{end_idx} 条）：", *lines]
    if end_idx < total:
        out.append("可回复「打开第N条」查看详情，或回复「下一页」查看更多。")
    else:
        out.append("可回复「打开第N条」查看详情。")
    return "\n".join(out)


def _format_memo_detail(m: dict[str, Any]) -> str:
    when = format_repeat_rule(m["repeat_rule"]) or m["remind_at"] or "无定时（纯备忘）"
    st = _MEMO_STATUS_LABEL.get(m["status"], m["status"])
    who = m["target_users"] or "无"
    return (
        f"[备忘详情] [{m['code']}]\n"
        f"内容：{m['content']}\n"
        f"时间：{when} | 状态：{st}\n"
        f"提醒对象：{who} | 创建人：{m['creator_name'] or '-'}\n"
        f"创建时间：{m['created_at']}"
    )


def _format_task_detail(t: dict[str, Any]) -> str:
    return (
        f"[待办详情] [{t['code']}]\n"
        f"标题：{t['title']}\n"
        f"状态：{t['status']} | 优先级：{t['priority']} | 负责人：{t['assignee'] or '待认领'}\n"
        f"截止时间：{t['due_date'] or '未设置'} | 创建人：{t['creator_name'] or '-'}\n"
        f"创建时间：{t['created_at']}"
    )


def execute_query(
    *,
    entity: str,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
    owner_filter: str = "",
    keyword: str = "",
    status: str = "all",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    db_path=None,
) -> str:
    skey = _session_key(group_id, operator_openid, operator_name)
    meta = {
        "entity": entity,
        "owner_filter": owner_filter,
        "keyword": keyword,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "page": page,
        "page_size": page_size,
    }

    if entity == "memo":
        items, total = db.query_memos_filtered(
            owner_filter=owner_filter,
            keyword=keyword,
            status=status,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "memo", "code": m["code"]} for i, m in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = []
        for i, m in enumerate(items, 1):
            when = format_repeat_rule(m["repeat_rule"]) or m["remind_at"] or "无定时"
            st = _MEMO_STATUS_LABEL.get(m["status"], m["status"])
            creator = m["creator_name"] or "-"
            preview = m["content"][:40] + ("..." if len(m["content"]) > 40 else "")
            lines.append(f"{i}. [{m['code']}] {preview} | 创建人：{creator} | 时间：{when} | 状态：{st}")
        return _format_paged_list(
            header="备忘录列表",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="没有找到符合条件的备忘录。",
        )

    if entity == "task":
        items, total = db.query_tasks_filtered(
            owner_filter=owner_filter,
            keyword=keyword,
            status=status,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "task", "code": t["code"]} for i, t in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = []
        for i, t in enumerate(items, 1):
            due = t["due_date"] or "无截止"
            owner = t["assignee"] or "待认领"
            creator = t["creator_name"] or "-"
            lines.append(f"{i}. [{t['code']}][{t['priority']}] {t['title']} | 负责人：{owner} | 创建人：{creator} | {due} | {t['status']}")
        return _format_paged_list(
            header="待办事项列表",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="没有找到符合条件的待办事项。",
        )

    if entity == "announcement":
        items, total = db.query_announcements_filtered(
            keyword=keyword,
            status=status if status in ("active", "inactive", "all") else "active",
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "announcement", "code": str(a["id"])} for i, a in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = [
            f"{i}. [#{a['id']}] {a['content'][:45]}{'...' if len(a['content']) > 45 else ''} | 发布：{a['creator_name'] or '-'} | {a['created_at'][:10]} | {'有效' if a['active'] else '已撤回'}"
            for i, a in enumerate(items, 1)
        ]
        return _format_paged_list(
            header="群公告列表",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="没有找到符合条件的群公告。",
        )

    if entity == "lock":
        items, total = db.query_tracker_items_filtered(
            kind="lock",
            group_id=group_id,
            keyword=keyword,
            status=status if status in ("active", "released", "all") else "all",
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "lock", "code": x["code"]} for i, x in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = [
            f"{i}. [{x['code']}] {x['title']} | 占用人：{x['owner'] or '-'} | {'占用中' if x['status'] == 'active' else '已释放'}"
            for i, x in enumerate(items, 1)
        ]
        return _format_paged_list(
            header="环境与资源记录",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="没有找到符合条件的环境占用记录。",
        )

    if entity == "memory":
        items, total = db.query_memories_filtered(
            group_id=group_id,
            keyword=keyword,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "memory", "code": str(x["id"])} for i, x in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = [
            f"{i}. [记忆#{x['id']}] {x['title']}：{x['content'][:40]}{'...' if len(x['content']) > 40 else ''} | {x['updated_at'][:10]}"
            for i, x in enumerate(items, 1)
        ]
        return _format_paged_list(
            header="群共享记忆列表",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="没有找到符合条件的群共享记忆。",
        )

    if entity == "link":
        items, total = db.query_tracker_items_filtered(
            kind="link",
            group_id=group_id,
            keyword=keyword,
            status="active",
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )
        refs = [{"index": i, "kind": "link", "code": x["code"]} for i, x in enumerate(items, 1)]
        db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
        lines = []
        for i, x in enumerate(items, 1):
            m = json.loads(x["meta_json"] or "{}")
            parts = [f"{i}. [{x['code']}] {x['title']}"]
            if m.get("url"):
                parts.append(f"地址：{m['url']}")
            if m.get("account"):
                parts.append(f"账号：{m['account']}")
            if m.get("password"):
                parts.append(f"密码：{m['password']}")
            if m.get("notes"):
                parts.append(f"备注：{m['notes']}")
            lines.append(" | ".join(parts))
        return _format_paged_list(
            header="团队常用入口导航",
            lines=lines,
            total=total,
            page=page,
            page_size=page_size,
            empty_msg="暂未保存常用入口导航，直接把链接/账号发给我即可记住。",
        )

    return "不支持的查询类型。"


# --- 统一修改 & 删除（支持序号 / 编号 / 关键词定位，多条列候选，删除前确认） ---
def _execute_delete(
    kind: str,
    code: str,
    *,
    operator_openid: str,
    operator_name: str,
    group_id: str = "",
    owner_openid: str = "",
    owner_name: str = "",
    db_path=None,
) -> tuple[str, bool]:
    actor = operator_name or operator_openid or "群成员"
    if kind == "memo":
        old = db.get_memo_detail(code, db_path=db_path)
        if not old:
            return f"未找到备忘 [{code}]。", False
        db.update_memo(code, status="cancelled", db_path=db_path)
        return (
            f"已删除备忘 [{old['code']}]（软删除，状态已标为已取消）\n"
            f"内容：{old['content']}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        ), True
    if kind == "task":
        old = db.get_task_detail(code, db_path=db_path)
        if not old:
            return f"未找到待办 [{code}]。", False
        db.update_task(code, status="已删除", db_path=db_path)
        return (
            f"已删除待办 [{old['code']}]（软删除，状态已标为已删除并取消联动提醒）\n"
            f"标题：{old['title']}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        ), True
    if kind == "announcement":
        old = db.get_announcement_by_id(int(code), db_path=db_path)
        if not old:
            return f"未找到公告 #{code}。", False
        db.deactivate_announcement(int(code), db_path=db_path)
        return (
            f"已撤回（软删除）公告 #{code}\n"
            f"内容：{old['content']}\n"
            f"操作者：{actor} | 原发布人：{old['creator_name'] or '-'}"
        ), True
    if kind == "memory":
        old = db.delete_group_memory(int(code), db_path=db_path)
        if not old:
            return f"未找到记忆 #{code}。", False
        return (
            f"已删除群共享记忆 #{code}：{old['title']}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        ), True
    return f"不支持删除类型：{kind}", False


def _prompt_batch_delete_confirm(
    targets: list[tuple[str, str]],
    *,
    skey: str,
    db_path=None,
) -> str:
    if len(targets) == 1:
        return _prompt_delete_confirm(targets[0][0], targets[0][1], skey=skey, db_path=db_path)
    refs, meta = db.get_query_refs(skey, db_path=db_path)
    items_meta = [{"kind": k, "code": c} for k, c in targets]
    meta = {**meta, "pending_delete": {"items": items_meta}}
    db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
    lines = []
    for i, (k, c) in enumerate(targets, 1):
        if k == "memo" and (m := db.get_memo_detail(c, db_path=db_path)):
            lines.append(f"{i}. [{m['code']}] {m['content']}（创建人：{m['creator_name'] or '-'}）")
        elif k == "task" and (t := db.get_task_detail(c, db_path=db_path)):
            lines.append(f"{i}. [{t['code']}] {t['title']}（创建人：{t['creator_name'] or '-'}）")
        else:
            lines.append(f"{i}. [{c}]")
    return f"请确认是否批量删除以下 {len(targets)} 条记录（回复「确认删除」或「确认」即可执行）：\n" + "\n".join(lines)
def _prompt_delete_confirm(
    kind: str,
    code: str,
    *,
    skey: str,
    db_path=None,
) -> str:
    refs, meta = db.get_query_refs(skey, db_path=db_path)
    meta = {**meta, "pending_delete": {"kind": kind, "code": code}}
    db.save_query_refs(skey, refs, meta=meta, db_path=db_path)

    if kind == "memo":
        m = db.get_memo_detail(code, db_path=db_path)
        if not m:
            return f"未找到备忘 [{code}]。"
        return f"请确认是否删除以下备忘（回复「确认删除 {m['code']}」或「确认」即可执行）：\n" + _format_memo_detail(m)
    if kind == "task":
        t = db.get_task_detail(code, db_path=db_path)
        if not t:
            return f"未找到待办 [{code}]。"
        return f"请确认是否删除以下待办（回复「确认删除 {t['code']}」或「确认」即可执行）：\n" + _format_task_detail(t)
    if kind == "announcement":
        a = db.get_announcement_by_id(int(code), db_path=db_path)
        if not a:
            return f"未找到公告 #{code}。"
        return f"请确认是否撤回（删除）公告 #{a['id']}（回复「确认删除公告 {a['id']}」或「确认」即可执行）：\n内容：{a['content']}\n发布人：{a['creator_name'] or '-'}"
    if kind == "memory":
        gm = db.get_group_memory_by_id(int(code), db_path=db_path)
        if not gm:
            return f"未找到记忆 #{code}。"
        return f"请确认是否删除群共享记忆 #{gm['id']}（回复「确认删除记忆 {gm['id']}」或「确认」即可执行）：\n标题：{gm['title']} | 内容：{gm['content']}\n创建人：{gm['creator_name'] or '-'}"
    return "请提供有效编号。"


def _apply_edit_to_target(
    kind: str,
    code: str,
    rest_text: str,
    *,
    operator_openid: str,
    operator_name: str,
    db_path=None,
) -> str:
    actor = operator_name or operator_openid or "群成员"
    if kind == "memo":
        old = db.get_memo_detail(code, db_path=db_path)
        if not old:
            return f"未找到备忘 [{code}]。"
        parsed = parse_chinese_schedule(rest_text)
        new_remind_at = parsed.remind_at if parsed.remind_at else None
        new_repeat = parsed.repeat_rule if parsed.repeat_rule else None
        new_targets = " ".join(f"@{t}" for t in parsed.targets) if parsed.targets else None
        new_status = None
        for kw, st in (("已完成", "done"), ("完成", "done"), ("待提醒", "pending")):
            if kw in rest_text:
                new_status = st
                break
        new_content = None
        if cm := re.search(r"(?:内容|改成|改为|修改为)[:：\s]*([^\s，。]+.*)$", parsed.cleaned_text):
            cand = cm.group(1).strip()
            if cand and cand not in ("已完成", "完成", "待提醒") and not re.fullmatch(r"@\S+", cand):
                new_content = cand

        updated = db.update_memo(
            code,
            content=new_content,
            remind_at=new_remind_at,
            repeat_rule=new_repeat,
            target_users=new_targets,
            status=new_status,
            db_path=db_path,
        )
        assert updated is not None
        old_when = format_repeat_rule(old["repeat_rule"]) or old["remind_at"] or "无定时"
        new_when = format_repeat_rule(updated["repeat_rule"]) or updated["remind_at"] or "无定时"
        return (
            f"已修改备忘 [{updated['code']}]\n"
            f"修改前：内容「{old['content']}」 | 时间：{old_when} | 状态：{_MEMO_STATUS_LABEL.get(old['status'], old['status'])}\n"
            f"修改后：内容「{updated['content']}」 | 时间：{new_when} | 状态：{_MEMO_STATUS_LABEL.get(updated['status'], updated['status'])}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        )

    if kind == "task":
        old = db.get_task_detail(code, db_path=db_path)
        if not old:
            return f"未找到待办 [{code}]。"
        new_status = next((st for st in db.VALID_STATUSES if st in rest_text), None)
        parsed = parse_chinese_schedule(rest_text)
        new_due = parsed.remind_at if parsed.remind_at else None
        new_assignee = None
        if am := re.search(r"(?:负责人(?:改[成到为]|设为)?|指派给|转给)\s*@?([^\s,，。]+)", rest_text):
            new_assignee = am.group(1).strip()
        elif parsed.targets:
            new_assignee = parsed.targets[0]
        new_priority = None
        if pm := re.search(r"\b(P[012])\b", rest_text, re.IGNORECASE):
            new_priority = pm.group(1).upper()
        new_title = None
        if tm := re.search(r"(?:标题|内容)(?:改[成到为]|设为)[:：\s]*([^\n]+)", rest_text):
            new_title = tm.group(1).strip()

        updated = db.update_task(
            code,
            title=new_title,
            status=new_status,
            assignee=new_assignee,
            due_date=new_due,
            priority=new_priority,
            db_path=db_path,
        )
        assert updated is not None
        return (
            f"已修改待办 [{updated['code']}]\n"
            f"修改前：标题「{old['title']}」 | 负责人：{old['assignee'] or '待认领'} | 截止：{old['due_date'] or '未设置'} | 状态：{old['status']} | 优先级：{old['priority']}\n"
            f"修改后：标题「{updated['title']}」 | 负责人：{updated['assignee'] or '待认领'} | 截止：{updated['due_date'] or '未设置'} | 状态：{updated['status']} | 优先级：{updated['priority']}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        )

    if kind == "announcement":
        old = db.get_announcement_by_id(int(code), db_path=db_path)
        if not old:
            return f"未找到公告 #{code}。"
        new_content = re.sub(r"^(?:修改|编辑|更新)?(?:公告)?\s*#?\d+\s*(?:为|改成|改为|内容)?[:：\s]*", "", rest_text).strip()
        if not new_content:
            return "请提供修改后的公告内容。"
        updated = db.update_announcement(int(code), content=new_content, db_path=db_path)
        assert updated is not None
        return (
            f"已修改公告 #{updated['id']}\n"
            f"修改前：{old['content']}\n"
            f"修改后：{updated['content']}\n"
            f"操作者：{actor} | 原发布人：{old['creator_name'] or '-'}"
        )

    if kind == "memory":
        old = db.get_group_memory_by_id(int(code), db_path=db_path)
        if not old:
            return f"未找到记忆 #{code}。"
        new_content = re.sub(r"^(?:修改|编辑|更新)?(?:记忆)?\s*#?\d+\s*(?:为|改成|改为|内容)?[:：\s]*", "", rest_text).strip()
        if not new_content:
            return "请提供修改后的记忆内容。"
        updated = db.update_group_memory(int(code), content=new_content, db_path=db_path)
        assert updated is not None
        return (
            f"已修改群共享记忆 #{updated['id']}（{updated['title']}）\n"
            f"修改前：{old['content']}\n"
            f"修改后：{updated['content']}\n"
            f"操作者：{actor} | 原创建人：{old['creator_name'] or '-'}"
        )

    return f"不支持直接修改类型：{kind}"


def try_handle_edit_or_delete(
    text: str,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
    db_path=None,
) -> str | None:
    skey = _session_key(group_id, operator_openid, operator_name)

    # 0. 取消待确认动作（「取消」「不用了」「算了」）
    if _is_cancel_pending_text(text):
        refs, meta = db.get_query_refs(skey, db_path=db_path)
        if meta.get("pending_delete"):
            meta.pop("pending_delete", None)
            db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
            return "已取消本次删除操作。"
        return "当前没有待取消的操作。"

    # 1. 回复「确认」「确认。」「好的，确认」「确认一下」执行待删除动作（失败时保留 pending 以便重试）
    if _norm_short_reply(text) in {"确认", "确认一下", "确认删除", "确认取消", "确认撤回"}:
        refs, meta = db.get_query_refs(skey, db_path=db_path)
        pending = meta.get("pending_delete")
        if pending:
            pending_items = pending.get("items") or [pending]
            replies: list[str] = []
            all_ok = True
            for pitem in pending_items:
                reply, ok = _execute_delete(
                    pitem["kind"],
                    pitem["code"],
                    operator_openid=operator_openid,
                    operator_name=operator_name,
                    group_id=group_id,
                    owner_openid=str(pitem.get("owner_openid") or ""),
                    owner_name=str(pitem.get("owner_name") or ""),
                    db_path=db_path,
                )
                replies.append(reply)
                if not ok:
                    all_ok = False
            if all_ok:
                meta.pop("pending_delete", None)
                db.save_query_refs(skey, refs, meta=meta, db_path=db_path)
            return "\n---\n".join(replies)
        # 若无 L1 pending_delete 但群内存在活跃多轮上下文（如 L2 大模型刚刚追问确认），放行给 L2 处理
        if db.get_session_messages(skey, db_path=db_path):
            return None
        return "当前没有待确认的操作，请直接说明你需要处理的事项。"

    is_confirmed = _is_confirm_text(text)
    is_delete = is_confirmed or any(k in text for k in ("删除", "删掉", "删了", "取消提醒", "取消备忘", "撤回公告"))
    is_edit = any(k in text for k in ("修改", "编辑", "改期", "改成", "改为", "设为", "指派", "转给")) and not text.startswith(("登记", "新建", "新增", "发布"))

    if not is_delete and not is_edit:
        return None

    # 2. 按序号引用（支持单条或批量“第1条和第2条”）
    idx_matches = list(_INDEX_REF_RE.finditer(text))
    if idx_matches:
        refs, _ = db.get_query_refs(skey, db_path=db_path)
        if not refs:
            return "当前没有可引用的查询列表，请先查询后再按序号操作。"
        targets: list[dict] = []
        for im in idx_matches:
            idx = int(im.group(1))
            t = next((r for r in refs if r["index"] == idx), None)
            if not t:
                return f"序号 {idx} 超出范围（当前列表共 {len(refs)} 条）。"
            if t not in targets:
                targets.append(t)
        if is_delete:
            if is_confirmed:
                outs = []
                for t in targets:
                    r, _ = _execute_delete(
                        t["kind"],
                        t["code"],
                        operator_openid=operator_openid,
                        operator_name=operator_name,
                        group_id=group_id,
                        owner_openid=str(t.get("owner_openid") or ""),
                        owner_name=str(t.get("owner_name") or ""),
                        db_path=db_path,
                    )
                    outs.append(r)
                return "\n---\n".join(outs)
            return _prompt_batch_delete_confirm([(t["kind"], t["code"]) for t in targets], skey=skey, db_path=db_path)
        first_m = idx_matches[0]
        rest = (text[: first_m.start()] + " " + text[first_m.end() :]).strip()
        return _apply_edit_to_target(targets[0]["kind"], targets[0]["code"], rest, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    # 3. 按显式编号（支持单条或批量：MEMO-001和MEMO-003 / REQ-001、REQ-002）
    memo_codes = [c.upper() for c in _CODE_MEMO_RE.findall(text)]
    if memo_codes:
        uniq_codes = list(dict.fromkeys(memo_codes))
        if is_delete:
            if is_confirmed:
                outs = [
                    _execute_delete("memo", c, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)[0]
                    for c in uniq_codes
                ]
                return "\n---\n".join(outs)
            return _prompt_batch_delete_confirm([("memo", c) for c in uniq_codes], skey=skey, db_path=db_path)
        first_m = _CODE_MEMO_RE.search(text)
        assert first_m is not None
        rest = (text[: first_m.start()] + " " + text[first_m.end() :]).strip()
        return _apply_edit_to_target("memo", uniq_codes[0], rest, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    task_codes = [c.upper() for c in _CODE_TASK_RE.findall(text)]
    if task_codes:
        uniq_codes = list(dict.fromkeys(task_codes))
        if is_delete:
            if is_confirmed:
                outs = [
                    _execute_delete("task", c, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)[0]
                    for c in uniq_codes
                ]
                return "\n---\n".join(outs)
            return _prompt_batch_delete_confirm([("task", c) for c in uniq_codes], skey=skey, db_path=db_path)
        first_m = _CODE_TASK_RE.search(text)
        assert first_m is not None
        rest = (text[: first_m.start()] + " " + text[first_m.end() :]).strip()
        return _apply_edit_to_target("task", uniq_codes[0], rest, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    if ("公告" in text) and (m := _CODE_ANN_RE.search(text)):
        code = m.group(1)
        if is_delete:
            if is_confirmed:
                reply, _ = _execute_delete("announcement", code, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)
                return reply
            return _prompt_delete_confirm("announcement", code, skey=skey, db_path=db_path)
        return _apply_edit_to_target("announcement", code, text, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    if ("记忆" in text) and (m := _CODE_MEM_RE.search(text)):
        code = m.group(1)
        if is_delete:
            if is_confirmed:
                reply, _ = _execute_delete("memory", code, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)
                return reply
            return _prompt_delete_confirm("memory", code, skey=skey, db_path=db_path)
        return _apply_edit_to_target("memory", code, text, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    # 3. 按关键词定位（备忘 / 待办 / 公告 / 记忆）
    def _extract_kw_and_rest(pattern: str) -> tuple[str, str]:
        if km := re.search(pattern, text):
            return km.group(1).strip("「」\"' "), (km.group(2) if km.lastindex and km.lastindex >= 2 else "")
        return "", ""

    if any(k in text for k in ("备忘", "提醒")):
        kw, rest = _extract_kw_and_rest(r"(?:备忘录|备忘|提醒)\s*([^\s，,]+)(?:\s*(.*))?")
        if is_delete and not kw:
            kw = re.sub(r"^(?:确认)?(?:删除|删掉|取消)(?:备忘录|备忘|提醒)?[:：\s]*", "", text).strip()
        if kw:
            items, total = db.query_memos_filtered(keyword=kw, page=1, page_size=5, db_path=db_path)
            if total == 0:
                return f"未找到包含「{kw}」的备忘录。"
            if total > 1:
                refs = [{"index": i, "kind": "memo", "code": it["code"]} for i, it in enumerate(items, 1)]
                db.save_query_refs(skey, refs, meta={"entity": "memo", "keyword": kw, "page": 1, "page_size": 5}, db_path=db_path)
                lines = [f"{i}. [{it['code']}] {it['content'][:35]} | 创建人：{it['creator_name'] or '-'}" for i, it in enumerate(items, 1)]
                return f"找到 {total} 条包含「{kw}」的备忘录，请指定编号或序号（如第1条）后再操作：\n" + "\n".join(lines)
            code = items[0]["code"]
            if is_delete:
                if is_confirmed:
                    reply, _ = _execute_delete("memo", code, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)
                    return reply
                return _prompt_delete_confirm("memo", code, skey=skey, db_path=db_path)
            return _apply_edit_to_target("memo", code, rest or text, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    if any(k in text for k in ("待办", "任务", "需求")):
        kw, rest = _extract_kw_and_rest(r"(?:待办事项|待办|任务|需求)\s*([^\s，,]+)(?:\s*(.*))?")
        if is_delete and not kw:
            kw = re.sub(r"^(?:确认)?(?:删除|删掉)(?:待办事项|待办|任务|需求)?[:：\s]*", "", text).strip()
        if kw:
            items, total = db.query_tasks_filtered(keyword=kw, page=1, page_size=5, db_path=db_path)
            if total == 0:
                return f"未找到包含「{kw}」的待办事项。"
            if total > 1:
                refs = [{"index": i, "kind": "task", "code": it["code"]} for i, it in enumerate(items, 1)]
                db.save_query_refs(skey, refs, meta={"entity": "task", "keyword": kw, "page": 1, "page_size": 5}, db_path=db_path)
                lines = [f"{i}. [{it['code']}] {it['title']} | 创建人：{it['creator_name'] or '-'}" for i, it in enumerate(items, 1)]
                return f"找到 {total} 条包含「{kw}」的待办事项，请指定编号或序号（如第1条）后再操作：\n" + "\n".join(lines)
            code = items[0]["code"]
            if is_delete:
                if is_confirmed:
                    reply, _ = _execute_delete("task", code, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)
                    return reply
                return _prompt_delete_confirm("task", code, skey=skey, db_path=db_path)
            return _apply_edit_to_target("task", code, rest or text, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    if "记忆" in text:
        kw, rest = _extract_kw_and_rest(r"记忆\s*([^\s，,]+)(?:\s*(.*))?")
        if kw:
            items, total = db.query_memories_filtered(group_id=group_id, keyword=kw, page=1, page_size=5, db_path=db_path)
            if total == 0:
                return f"未找到包含「{kw}」的群共享记忆。"
            if total > 1:
                refs = [{"index": i, "kind": "memory", "code": str(it["id"])} for i, it in enumerate(items, 1)]
                db.save_query_refs(skey, refs, meta={"entity": "memory", "keyword": kw, "page": 1, "page_size": 5}, db_path=db_path)
                lines = [f"{i}. [记忆#{it['id']}] {it['title']}：{it['content'][:30]}" for i, it in enumerate(items, 1)]
                return f"找到 {total} 条包含「{kw}」的群共享记忆，请指定编号或序号（如第1条）后再操作：\n" + "\n".join(lines)
            code = str(items[0]["id"])
            if is_delete:
                if is_confirmed:
                    reply, _ = _execute_delete("memory", code, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)
                    return reply
                return _prompt_delete_confirm("memory", code, skey=skey, db_path=db_path)
            return _apply_edit_to_target("memory", code, rest or text, operator_openid=operator_openid, operator_name=operator_name, db_path=db_path)

    return None


def _handle_index_reference(
    text: str,
    *,
    operator_openid: str,
    operator_name: str,
    group_id: str,
    db_path=None,
) -> str | None:
    m = _INDEX_REF_RE.search(text)
    if not m:
        return None
    idx = int(m.group(1))
    skey = _session_key(group_id, operator_openid, operator_name)
    refs, _ = db.get_query_refs(skey, db_path=db_path)
    if not refs:
        return "当前没有可引用的查询列表，请先查询备忘录、待办或会议。"
    target = next((r for r in refs if r["index"] == idx), None)
    if not target:
        return f"序号超出范围（当前列表共 {len(refs)} 条）。"

    kind = target["kind"]
    code = target["code"]
    actor = operator_name or operator_openid or "群成员"

    # 标记完成
    if any(w in text for w in ("完成", "完结", "关闭")):
        if kind == "task":
            old = db.get_task_detail(code, db_path=db_path)
            row = db.update_task(code, status="已完成", db_path=db_path)
            if not row or not old:
                return f"未找到 {code}"
            return f"已将 [{row['code']}] {row['title']} 状态由「{old['status']}」标记为「已完成」（操作者：{actor} | 原创建人：{old['creator_name'] or '-'}）。"
        if kind == "memo":
            old = db.get_memo_detail(code, db_path=db_path)
            row = db.update_memo(code, status="done", db_path=db_path)
            if not row or not old:
                return f"未找到 {code}"
            return f"已将备忘 [{row['code']}] {row['content']} 标记为「已完成」（操作者：{actor} | 原创建人：{old['creator_name'] or '-'}）。"
        return f"当前类型（{kind}）不支持直接标记完成。"

    # 打开 / 查看详情
    if kind == "memo":
        row = db.get_memo_detail(code, db_path=db_path)
        return _format_memo_detail(row) if row else f"未找到备忘 [{code}]。"
    if kind == "task":
        row = db.get_task_detail(code, db_path=db_path)
        return _format_task_detail(row) if row else f"未找到待办 [{code}]。"
    if kind == "announcement":
        a = db.get_announcement_by_id(int(code), db_path=db_path)
        return f"[公告详情] [#{a['id']}]\n内容：{a['content']}\n发布人：{a['creator_name'] or '-'} | 时间：{a['created_at']}" if a else f"未找到公告 #{code}。"
    if kind == "lock":
        items, _ = db.query_tracker_items_filtered(kind="lock", status="all", keyword=code, page=1, page_size=5, db_path=db_path)
        for x in items:
            if x["code"] == code:
                meta = json.loads(x["meta_json"] or "{}")
                return f"[资源详情] [{x['code']}]\n名称：{x['title']} | 占用人：{x['owner']} | 用途：{meta.get('purpose') or '无'} | 状态：{'占用中' if x['status']=='active' else '已释放'}"
        return f"未找到资源 [{code}]。"
    if kind == "memory":
        gm = db.get_group_memory_by_id(int(code), db_path=db_path)
        return f"[记忆详情] [记忆#{gm['id']}]\n标题：{gm['title']}\n内容：{gm['content']}\n创建人：{gm['creator_name'] or '-'} | 更新时间：{gm['updated_at']}" if gm else f"未找到记忆 #{code}。"
    return None


def try_handle_query(
    text: str,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
    db_path=None,
) -> str | None:
    # 1. 先检查修改/删除（含序号/编号/关键词/确认）
    if edit_del_reply := try_handle_edit_or_delete(
        text,
        operator_openid=operator_openid,
        operator_name=operator_name,
        group_id=group_id,
        db_path=db_path,
    ):
        return edit_del_reply

    # 2. 序号引用查看详情或标记完成（打开第2条 / 把第1条待办标记完成）
    if _INDEX_REF_RE.search(text) and any(w in text for w in ("打开", "查看", "详情", "第", "完成", "完结", "关闭")):
        if reply := _handle_index_reference(
            text, operator_openid=operator_openid, operator_name=operator_name, group_id=group_id, db_path=db_path
        ):
            return reply

    # 3. 翻页
    if text in {"下一页", "下页", "上一页", "上页"}:
        skey = _session_key(group_id, operator_openid, operator_name)
        _, meta = db.get_query_refs(skey, db_path=db_path)
        if not meta or not meta.get("entity"):
            return "当前没有可翻页的查询记录。"
        cur_page = int(meta.get("page", 1))
        next_page = cur_page + 1 if text in {"下一页", "下页"} else max(1, cur_page - 1)
        return execute_query(
            entity=meta["entity"],
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=str(meta.get("owner_filter") or ""),
            keyword=str(meta.get("keyword") or ""),
            status=str(meta.get("status") or "all"),
            date_from=str(meta.get("date_from") or ""),
            date_to=str(meta.get("date_to") or ""),
            page=next_page,
            page_size=int(meta.get("page_size") or DEFAULT_PAGE_SIZE),
            db_path=db_path,
        )

    # 4. 按单条编号直查详情
    if any(w in text for w in ("查看", "打开", "详情")) or re.fullmatch(r"(?:MEMO|REQ|TASK|LOCK)-\d+", text, re.IGNORECASE):
        if m := _CODE_MEMO_RE.search(text):
            row = db.get_memo_detail(m.group(1), db_path=db_path)
            return _format_memo_detail(row) if row else f"未找到备忘 [{m.group(1).upper()}]。"
        if m := _CODE_TASK_RE.search(text):
            row = db.get_task_detail(m.group(1), db_path=db_path)
            return _format_task_detail(row) if row else f"未找到待办 [{m.group(1).upper()}]。"
        if m := _CODE_LOCK_RE.search(text):
            items, _ = db.query_tracker_items_filtered(kind="lock", keyword=m.group(1).upper(), status="all", page=1, page_size=5, db_path=db_path)
            if items:
                x = items[0]
                meta = json.loads(x["meta_json"] or "{}")
                return f"[资源详情] [{x['code']}]\n名称：{x['title']} | 占用人：{x['owner']} | 用途：{meta.get('purpose') or '无'} | 状态：{'占用中' if x['status']=='active' else '已释放'}"
            return f"未找到资源 [{m.group(1).upper()}]。"

    # 明确拒绝会议及会议室请求（不假装能约会议室）
    if (
        "会议室" in text
        or re.search(r"(?:查|约|订|改|取消|删|有什么|有哪些|本周|今天|明天).{0,6}会议", text)
    ) and not any(q in text for q in ("怎么设计", "为什么", "表结构", "接口口径", "报错原因")):
        return "暂不支持会议及会议室功能（当前支持备忘录、待办、群公告、共享环境锁、群记忆与知识库问答）。"

    is_query_intent = (
        any(w in text for w in ("查一下", "查下", "查询", "查看", "搜", "找一下", "有哪些", "有什么", "列表", "看看", "列出"))
        or bool(re.match(r"^(?:帮我|请)?查(?:全部|所有|历史)?", text))
        or bool(re.search(r"[^\s]+的(?:备忘录|备忘|笔记|提醒|待办事项|待办|任务|需求|公告)$", text))
        or bool(
            re.match(
                r"^(?:已逾期|逾期|已完成|未完成|已阻塞|待验收|待认领|进行中|已撤回|待提醒|已提醒|纯备忘)的?(?:待办|任务|需求|备忘录|备忘|提醒|公告)",
                text,
            )
        )
    )
    if not is_query_intent:
        return None
    if any(q in text for q in ("怎么设计", "为什么", "表结构", "接口口径", "报错原因")):
        return None

    date_from, date_to, date_label = _extract_date_bounds(text)
    owner_filter = _extract_owner_filter(text, operator_name)

    # 5. 组合查询：同时问“定时任务或者待办事项”
    if "定时" in text and any(k in text for k in ("待办", "任务")):
        task_part = execute_query(
            entity="task",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=owner_filter,
            status=_extract_task_status(text),
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )
        memo_part = execute_query(
            entity="memo",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=owner_filter,
            status="pending",
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )
        return f"{task_part}\n\n{memo_part}"

    # 6. 备忘录 / 提醒查询（默认返回全部人，支持按人过滤）
    if any(k in text for k in ("备忘", "笔记", "提醒")):
        kw = _extract_keyword(text, ("备忘录", "备忘", "笔记", "提醒", owner_filter))
        st = _extract_memo_status(text)
        return execute_query(
            entity="memo",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=owner_filter,
            keyword=kw,
            status=st,
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )

    # 6. 待办 / 公共任务查询（默认返回全部人，支持按人过滤）
    if any(k in text for k in ("待办", "任务", "需求")):
        kw = _extract_keyword(text, ("待办事项", "待办", "公共任务", "任务", "公共需求", "需求", owner_filter))
        st = _extract_task_status(text)
        return execute_query(
            entity="task",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            owner_filter=owner_filter,
            keyword=kw,
            status=st,
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )

    # 7. 公告查询
    if "公告" in text:
        kw = _extract_keyword(text, ("群公告", "公告"))
        st = "inactive" if any(w in text for w in ("已撤回", "历史", "下线")) else "active"
        return execute_query(
            entity="announcement",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            keyword=kw,
            status=st,
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )

    # 9. 群共享记忆查询
    if any(k in text for k in ("记忆", "faq", "FAQ")):
        kw = _extract_keyword(text, ("群记忆", "共享记忆", "记忆", "FAQ", "faq"))
        return execute_query(
            entity="memory",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            keyword=kw,
            date_from=date_from,
            date_to=date_to,
            db_path=db_path,
        )

    # 10. 常用入口导航查询
    if any(k in text for k in ("常用链接", "入口导航", "常用入口", "链接列表")):
        kw = _extract_keyword(text, ("常用链接", "入口导航", "常用入口", "链接列表", "链接"))
        return execute_query(
            entity="link",
            operator_openid=operator_openid,
            operator_name=operator_name,
            group_id=group_id,
            keyword=kw,
            db_path=db_path,
        )

    return None
