from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

from app.config import settings

VALID_STATUSES = ("待认领", "进行中", "待验收", "已完成", "已阻塞")
OPEN_STATUSES = ("待认领", "进行中", "待验收", "已阻塞")
VALID_PRIORITIES = ("P0", "P1", "P2")

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.Lock] = {}


def get_session_lock(session_key: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_key)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[session_key] = lock
        return lock


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db(db_path: Path | None = None) -> None:
    target = db_path or settings.bot_db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(target) as conn:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL DEFAULT 'req',
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                creator_openid TEXT NOT NULL DEFAULT '',
                creator_name TEXT NOT NULL DEFAULT '',
                assignee TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '待认领',
                priority TEXT NOT NULL DEFAULT 'P1',
                due_date TEXT NOT NULL DEFAULT '',
                group_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                creator_name TEXT NOT NULL DEFAULT '',
                is_pinned INTEGER NOT NULL DEFAULT 1,
                remind_time TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS processed_msgs (
                msg_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                content TEXT NOT NULL,
                remind_at TEXT NOT NULL DEFAULT '',
                repeat_rule TEXT NOT NULL DEFAULT '',
                target_users TEXT NOT NULL DEFAULT '',
                linked_task_code TEXT NOT NULL DEFAULT '',
                creator_openid TEXT NOT NULL DEFAULT '',
                creator_name TEXT NOT NULL DEFAULT '',
                group_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                last_sent_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- 通用协作台账（环境占用锁 / 群接龙 / 投票 / 会议室本地预约）
            CREATE TABLE IF NOT EXISTS tracker_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                owner TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                group_id TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- 团队共享记忆体（FAQ / 排查结论 / 会议纪要）
            CREATE TABLE IF NOT EXISTS group_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'faq',
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                creator_name TEXT NOT NULL DEFAULT '',
                group_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- 群聊静默旁听滑动窗口
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            -- 多轮对话会话状态
            CREATE TABLE IF NOT EXISTS conversation_sessions (
                session_key TEXT PRIMARY KEY,
                messages_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );

            -- 最近一次查询结果的序号引用映射（支持“打开第2条”等）
            CREATE TABLE IF NOT EXISTS query_refs (
                session_key TEXT PRIMARY KEY,
                refs_json TEXT NOT NULL DEFAULT '[]',
                meta_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            );
            """
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memos)").fetchall()}
        if "linked_task_code" not in cols:
            conn.execute("ALTER TABLE memos ADD COLUMN linked_task_code TEXT NOT NULL DEFAULT ''")


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    target = db_path or settings.bot_db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def mark_msg_if_new(msg_id: str, db_path: Path | None = None) -> bool:
    if not msg_id:
        return True
    with get_conn(db_path) as conn:
        if conn.execute("SELECT 1 FROM processed_msgs WHERE msg_id = ?", (msg_id,)).fetchone():
            return False
        conn.execute("INSERT INTO processed_msgs(msg_id, created_at) VALUES (?, ?)", (msg_id, _now_str()))
        return True


# --- 公共任务 ---
def create_task(
    *,
    kind: str,
    title: str,
    creator_openid: str = "",
    creator_name: str = "",
    assignee: str = "",
    priority: str = "P1",
    due_date: str = "",
    group_id: str = "",
    description: str = "",
    db_path: Path | None = None,
) -> dict:
    prefix = "REQ" if kind == "req" else "TASK"
    status = "进行中" if assignee else "待认领"
    now = _now_str()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks(
                code, kind, title, description, creator_openid, creator_name,
                assignee, status, priority, due_date, group_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "TEMP",
                kind,
                title.strip(),
                description.strip(),
                creator_openid,
                creator_name,
                assignee.strip(),
                status,
                priority if priority in VALID_PRIORITIES else "P1",
                due_date.strip(),
                group_id,
                now,
                now,
            ),
        )
        row_id = cur.lastrowid
        code = f"{prefix}-{row_id:03d}"
        conn.execute("UPDATE tasks SET code = ? WHERE id = ?", (code, row_id))
        row = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (row_id,)).fetchone())
    if row.get("due_date"):
        sync_task_deadline_memo(row, db_path=db_path)
    return row


def update_task(
    code: str,
    *,
    title: str | None = None,
    status: str | None = None,
    assignee: str | None = None,
    due_date: str | None = None,
    priority: str | None = None,
    db_path: Path | None = None,
) -> dict | None:
    norm_code = code.strip().upper()
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE UPPER(code) = ?", (norm_code,)).fetchone()
        if not row:
            return None
        new_title = row["title"] if title is None else title.strip()
        new_status = status if (status in VALID_STATUSES or status == "已删除") else row["status"]
        new_assignee = row["assignee"] if assignee is None else assignee.strip()
        new_due = row["due_date"] if due_date is None else due_date.strip()
        new_priority = priority if priority in VALID_PRIORITIES else row["priority"]
        now = _now_str()
        closed_at = now if new_status == "已完成" else ("" if status and status != "已完成" else row["closed_at"])
        conn.execute(
            """
            UPDATE tasks
            SET title = ?, status = ?, assignee = ?, due_date = ?, priority = ?, updated_at = ?, closed_at = ?
            WHERE id = ?
            """,
            (new_title, new_status, new_assignee, new_due, new_priority, now, closed_at, row["id"]),
        )
        updated = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone())
    if due_date is not None or status is not None or assignee is not None or title is not None:
        sync_task_deadline_memo(updated, db_path=db_path)
    return updated


def list_tasks(
    *,
    only_open: bool = True,
    kind: str | None = None,
    assignee: str | None = None,
    limit: int = 30,
    db_path: Path | None = None,
) -> list[dict]:
    clauses = []
    params: list = []
    if only_open:
        placeholders = ",".join("?" for _ in OPEN_STATUSES)
        clauses.append(f"status IN ({placeholders})")
        params.extend(OPEN_STATUSES)
    if kind in ("req", "task"):
        clauses.append("kind = ?")
        params.append(kind)
    if assignee:
        clauses.append("assignee LIKE ?")
        params.append(f"%{assignee.strip()}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM tasks {where} ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END, id DESC LIMIT ?"
    params.append(limit)
    with get_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_task_stats(db_path: Path | None = None) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    with get_conn(db_path) as conn:
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status != '已删除' ORDER BY id DESC").fetchall()]

    by_status = {s: 0 for s in VALID_STATUSES}
    overdue: list[dict] = []
    due_today: list[dict] = []
    open_reqs = 0
    open_tasks = 0

    for r in all_rows:
        st = r["status"]
        by_status[st] = by_status.get(st, 0) + 1
        if st in OPEN_STATUSES:
            if r["kind"] == "req":
                open_reqs += 1
            else:
                open_tasks += 1
            due_day = (r["due_date"] or "")[:10]
            if due_day:
                if due_day < today:
                    overdue.append(r)
                elif due_day == today:
                    due_today.append(r)

    return {
        "total": len(all_rows),
        "open_total": open_reqs + open_tasks,
        "open_reqs": open_reqs,
        "open_tasks": open_tasks,
        "by_status": by_status,
        "overdue": overdue,
        "due_today": due_today,
    }


# --- 群公告 ---
def create_announcement(
    *,
    content: str,
    title: str = "",
    creator_name: str = "",
    remind_time: str = "",
    db_path: Path | None = None,
) -> dict:
    now = _now_str()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO announcements(title, content, creator_name, is_pinned, remind_time, active, created_at)
            VALUES (?, ?, ?, 1, ?, 1, ?)
            """,
            (title.strip(), content.strip(), creator_name, remind_time.strip(), now),
        )
        return dict(conn.execute("SELECT * FROM announcements WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_announcements(only_active: bool = True, limit: int = 10, db_path: Path | None = None) -> list[dict]:
    where = "WHERE active = 1" if only_active else ""
    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM announcements {where} ORDER BY is_pinned DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def deactivate_announcement(ann_id: int, db_path: Path | None = None) -> bool:
    with get_conn(db_path) as conn:
        cur = conn.execute("UPDATE announcements SET active = 0 WHERE id = ? AND active = 1", (ann_id,))
        return cur.rowcount > 0


def get_announcement_by_id(ann_id: int, db_path: Path | None = None) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM announcements WHERE id = ?", (ann_id,)).fetchone()
        return dict(row) if row else None


def update_announcement(
    ann_id: int,
    *,
    content: str | None = None,
    remind_time: str | None = None,
    db_path: Path | None = None,
) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM announcements WHERE id = ?", (ann_id,)).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE announcements SET content = ?, remind_time = ? WHERE id = ?",
            (
                row["content"] if content is None else content.strip(),
                row["remind_time"] if remind_time is None else remind_time.strip(),
                ann_id,
            ),
        )
        return dict(conn.execute("SELECT * FROM announcements WHERE id = ?", (ann_id,)).fetchone())


# --- 智能备忘录 & 分秒级定时提醒 ---
def create_memo(
    *,
    content: str,
    remind_at: str = "",
    repeat_rule: str = "",
    target_users: str = "",
    linked_task_code: str = "",
    creator_openid: str = "",
    creator_name: str = "",
    group_id: str = "",
    db_path: Path | None = None,
) -> dict:
    now = _now_str()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO memos(
                code, content, remind_at, repeat_rule, target_users, linked_task_code,
                creator_openid, creator_name, group_id, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                "TEMP",
                content.strip(),
                remind_at.strip(),
                repeat_rule.strip(),
                target_users.strip(),
                linked_task_code.strip().upper(),
                creator_openid,
                creator_name,
                group_id,
                now,
                now,
            ),
        )
        row_id = cur.lastrowid
        code = f"MEMO-{row_id:03d}"
        conn.execute("UPDATE memos SET code = ? WHERE id = ?", (code, row_id))
        return dict(conn.execute("SELECT * FROM memos WHERE id = ?", (row_id,)).fetchone())


def sync_task_deadline_memo(task: dict, *, db_path: Path | None = None) -> dict | None:
    task_code = task["code"]
    due_raw = (task.get("due_date") or "").strip()
    if task.get("status") in ("已完成", "已删除") or not due_raw:
        with get_conn(db_path) as conn:
            conn.execute(
                "UPDATE memos SET status = 'cancelled', updated_at = ? WHERE linked_task_code = ? AND status = 'pending'",
                (_now_str(), task_code),
            )
        return None

    remind_at = due_raw if len(due_raw) >= 19 else (f"{due_raw}:00" if len(due_raw) == 16 else f"{due_raw[:10]} 09:30:00")
    target_users = f"@{task['assignee']}" if task.get("assignee") else ""
    content = f"[{task_code}] {task['title']} 已到截止时间，请及时跟进"
    now = _now_str()

    with get_conn(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM memos WHERE linked_task_code = ? ORDER BY id DESC LIMIT 1",
            (task_code,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE memos
                SET content = ?, remind_at = ?, target_users = ?, status = 'pending', updated_at = ?
                WHERE id = ?
                """,
                (content, remind_at, target_users, now, existing["id"]),
            )
            return dict(conn.execute("SELECT * FROM memos WHERE id = ?", (existing["id"],)).fetchone())

    return create_memo(
        content=content,
        remind_at=remind_at,
        target_users=target_users,
        linked_task_code=task_code,
        creator_openid=task.get("creator_openid", ""),
        creator_name=task.get("creator_name", ""),
        group_id=task.get("group_id", ""),
        db_path=db_path,
    )


def update_memo(
    code: str,
    *,
    content: str | None = None,
    remind_at: str | None = None,
    repeat_rule: str | None = None,
    target_users: str | None = None,
    status: str | None = None,
    db_path: Path | None = None,
) -> dict | None:
    norm_code = code.strip().upper()
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM memos WHERE UPPER(code) = ?", (norm_code,)).fetchone()
        if not row:
            return None
        now = _now_str()
        conn.execute(
            """
            UPDATE memos
            SET content = ?, remind_at = ?, repeat_rule = ?, target_users = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                row["content"] if content is None else content.strip(),
                row["remind_at"] if remind_at is None else remind_at.strip(),
                row["repeat_rule"] if repeat_rule is None else repeat_rule.strip(),
                row["target_users"] if target_users is None else target_users.strip(),
                row["status"] if status is None else status.strip(),
                now,
                row["id"],
            ),
        )
        return dict(conn.execute("SELECT * FROM memos WHERE id = ?", (row["id"],)).fetchone())


def list_memos(
    *,
    only_pending: bool = True,
    creator_name: str | None = None,
    limit: int = 20,
    db_path: Path | None = None,
) -> list[dict]:
    clauses = []
    params: list = []
    if only_pending:
        clauses.append("status = 'pending'")
    if creator_name:
        clauses.append("(creator_name LIKE ? OR target_users LIKE ?)")
        params.extend([f"%{creator_name}%", f"%{creator_name}%"])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_conn(db_path) as conn:
        rows = conn.execute(f"SELECT * FROM memos {where} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(r) for r in rows]


def list_plain_memos(limit: int = 10, db_path: Path | None = None) -> list[dict]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM memos
            WHERE status = 'pending' AND remind_at = '' AND repeat_rule = ''
            ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_due_memos(now_dt: datetime | None = None, db_path: Path | None = None) -> list[dict]:
    ref = now_dt or datetime.now()
    now_str = ref.strftime("%Y-%m-%d %H:%M:%S")
    today_str = ref.strftime("%Y-%m-%d")
    now_hm = ref.strftime("%H:%M")
    weekday = ref.weekday()

    due: list[dict] = []
    with get_conn(db_path) as conn:
        for r in conn.execute("SELECT * FROM memos WHERE status = 'pending'").fetchall():
            item = dict(r)
            rep = item["repeat_rule"]
            if rep:
                if item["last_sent_at"].startswith(today_str):
                    continue
                if rep == f"daily:{now_hm}":
                    due.append(item)
                elif rep == f"workday:{now_hm}" and weekday < 5:
                    due.append(item)
                elif rep == f"weekly:{weekday}:{now_hm}":
                    due.append(item)
            elif item["remind_at"]:
                target_at = item["remind_at"] if len(item["remind_at"]) >= 19 else f"{item['remind_at']}:00"
                if target_at <= now_str:
                    due.append(item)
    return due


def mark_memo_sent(memo_id: int, *, is_recurring: bool, db_path: Path | None = None) -> None:
    now = _now_str()
    new_status = "pending" if is_recurring else "sent"
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE memos SET last_sent_at = ?, status = ?, updated_at = ? WHERE id = ?",
            (now, new_status, now, memo_id),
        )


# --- 通用协作台账（环境占用锁 / 群接龙 / 会议室本地预约） ---
def upsert_tracker_item(
    *,
    kind: str,
    title: str,
    status: str = "active",
    owner: str = "",
    meta: dict | None = None,
    group_id: str = "",
    created_by: str = "",
    code: str | None = None,
    db_path: Path | None = None,
) -> dict:
    now = _now_str()
    meta_str = json.dumps(meta or {}, ensure_ascii=False)
    prefix_map = {
        "lock": "LOCK",
        "relay": "RELAY",
        "duty": "DUTY",
        "checklist": "CHK",
        "link": "LINK",
    }
    prefix = prefix_map.get(kind, "ITEM")
    with get_conn(db_path) as conn:
        if code:
            row = conn.execute("SELECT * FROM tracker_items WHERE UPPER(code) = ?", (code.upper(),)).fetchone()
            if row:
                conn.execute(
                    "UPDATE tracker_items SET title = ?, status = ?, owner = ?, meta_json = ?, updated_at = ? WHERE id = ?",
                    (title, status, owner, meta_str, now, row["id"]),
                )
                return dict(conn.execute("SELECT * FROM tracker_items WHERE id = ?", (row["id"],)).fetchone())

        cur = conn.execute(
            """
            INSERT INTO tracker_items(code, kind, title, status, owner, meta_json, group_id, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("TEMP", kind, title.strip(), status, owner.strip(), meta_str, group_id, created_by, now, now),
        )
        row_id = cur.lastrowid
        new_code = f"{prefix}-{row_id:03d}"
        conn.execute("UPDATE tracker_items SET code = ? WHERE id = ?", (new_code, row_id))
        return dict(conn.execute("SELECT * FROM tracker_items WHERE id = ?", (row_id,)).fetchone())


def list_tracker_items(
    *,
    kind: str | None = None,
    status: str | None = "active",
    limit: int = 30,
    db_path: Path | None = None,
) -> list[dict]:
    clauses = []
    params: list = []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_conn(db_path) as conn:
        rows = conn.execute(f"SELECT * FROM tracker_items {where} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(r) for r in rows]


def get_tracker_item_by_code(code: str, *, db_path: Path | None = None) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM tracker_items WHERE UPPER(code) = ?", (code.strip().upper(),)).fetchone()
        return dict(row) if row else None


def delete_tracker_item(code: str, *, db_path: Path | None = None) -> dict | None:
    now = _now_str()
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM tracker_items WHERE UPPER(code) = ?", (code.strip().upper(),)).fetchone()
        if not row:
            return None
        conn.execute("UPDATE tracker_items SET status = 'deleted', updated_at = ? WHERE id = ?", (now, row["id"]))
        return dict(conn.execute("SELECT * FROM tracker_items WHERE id = ?", (row["id"],)).fetchone())


def compute_duty_person(meta: dict, target_date: date) -> str:
    """Compute who is on duty for `target_date` considering overrides and rotation cycle."""
    ds = target_date.strftime("%Y-%m-%d")
    overrides = meta.get("overrides") or {}
    if ds in overrides:
        return str(overrides[ds])
    members = [str(m).strip() for m in (meta.get("members") or []) if str(m).strip()]
    if not members:
        return ""
    cycle = str(meta.get("cycle") or "workday").lower()
    try:
        start = datetime.strptime(str(meta.get("start_date") or ds)[:10], "%Y-%m-%d").date()
    except ValueError:
        start = target_date

    if cycle == "daily":
        delta = (target_date - start).days
        return members[delta % len(members)]
    if cycle == "weekly":
        delta = (target_date - start).days // 7
        return members[delta % len(members)]

    # workday (Mon-Fri)
    if target_date.weekday() >= 5:
        return ""
    step = 1 if target_date >= start else -1
    cur = start
    workdays = 0
    while cur != target_date:
        cur += timedelta(days=step)
        if cur.weekday() < 5:
            workdays += step
    return members[workdays % len(members)]


def get_due_duty_rosters(now_dt: datetime | None = None, db_path: Path | None = None) -> list[tuple[dict, str]]:
    ref = now_dt or datetime.now()
    today_date = ref.date()
    today_str = ref.strftime("%Y-%m-%d")
    now_hm = ref.strftime("%H:%M")
    due: list[tuple[dict, str]] = []
    for item in list_tracker_items(kind="duty", status="active", limit=50, db_path=db_path):
        meta = json.loads(item["meta_json"] or "{}")
        if str(meta.get("remind_time") or "") != now_hm:
            continue
        if str(meta.get("last_reminded_date") or "") == today_str:
            continue
        person = compute_duty_person(meta, today_date)
        if person:
            due.append((item, person))
    return due


def mark_duty_reminded(code: str, date_str: str, db_path: Path | None = None) -> None:
    item = get_tracker_item_by_code(code, db_path=db_path)
    if not item:
        return
    meta = json.loads(item["meta_json"] or "{}")
    meta["last_reminded_date"] = date_str
    upsert_tracker_item(
        kind="duty",
        title=item["title"],
        status=item["status"],
        owner=item["owner"],
        meta=meta,
        code=item["code"],
        db_path=db_path,
    )


def cleanup_old_records(
    *,
    retention_days: int = 30,
    msg_retention_days: int = 7,
    now_dt: datetime | None = None,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Purge historical completed/cancelled memos, closed tasks, and old dedup msg IDs."""
    ref = now_dt or datetime.now()
    cutoff = (ref - timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")
    msg_cutoff = (ref - timedelta(days=msg_retention_days)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn(db_path) as conn:
        c_memos = conn.execute(
            "DELETE FROM memos WHERE status IN ('sent', 'done', 'cancelled') AND updated_at < ?",
            (cutoff,),
        ).rowcount
        c_tasks = conn.execute(
            "DELETE FROM tasks WHERE status IN ('已完成', '已删除') AND updated_at < ?",
            (cutoff,),
        ).rowcount
        c_msgs = conn.execute(
            "DELETE FROM processed_msgs WHERE created_at < ?",
            (msg_cutoff,),
        ).rowcount
    return {"memos": int(c_memos), "tasks": int(c_tasks), "processed_msgs": int(c_msgs)}


# --- 团队共享记忆体（FAQ / 排查结论 / 会议纪要） ---
def save_group_memory(
    *,
    title: str,
    content: str,
    category: str = "faq",
    creator_name: str = "",
    group_id: str = "",
    db_path: Path | None = None,
) -> dict:
    now = _now_str()
    with get_conn(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM group_memories WHERE title = ? AND category = ?",
            (title.strip(), category),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE group_memories SET content = ?, creator_name = ?, updated_at = ? WHERE id = ?",
                (content.strip(), creator_name, now, existing["id"]),
            )
            return dict(conn.execute("SELECT * FROM group_memories WHERE id = ?", (existing["id"],)).fetchone())
        cur = conn.execute(
            """
            INSERT INTO group_memories(category, title, content, creator_name, group_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (category, title.strip(), content.strip(), creator_name, group_id, now, now),
        )
        return dict(conn.execute("SELECT * FROM group_memories WHERE id = ?", (cur.lastrowid,)).fetchone())


def get_group_memory_by_id(mem_id: int, db_path: Path | None = None) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM group_memories WHERE id = ?", (mem_id,)).fetchone()
        return dict(row) if row else None


def update_group_memory(
    mem_id: int,
    *,
    title: str | None = None,
    content: str | None = None,
    db_path: Path | None = None,
) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM group_memories WHERE id = ?", (mem_id,)).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE group_memories SET title = ?, content = ?, updated_at = ? WHERE id = ?",
            (
                row["title"] if title is None else title.strip(),
                row["content"] if content is None else content.strip(),
                _now_str(),
                mem_id,
            ),
        )
        return dict(conn.execute("SELECT * FROM group_memories WHERE id = ?", (mem_id,)).fetchone())


def delete_group_memory(mem_id: int, db_path: Path | None = None) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM group_memories WHERE id = ?", (mem_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM group_memories WHERE id = ?", (mem_id,))
        return dict(row)


def search_group_memories(query: str, *, limit: int = 5, db_path: Path | None = None) -> list[dict]:
    tokens = [t.strip() for t in query.replace("？", " ").replace("?", " ").split() if len(t.strip()) >= 2]
    with get_conn(db_path) as conn:
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM group_memories ORDER BY updated_at DESC LIMIT 100").fetchall()]
    if not tokens:
        return all_rows[:limit]
    scored = []
    for r in all_rows:
        hay = f"{r['title']} {r['content']}".lower()
        score = sum(1 for tok in tokens if tok.lower() in hay)
        if score > 0 or r["title"].lower() in query.lower():
            scored.append((score + (2 if r["title"].lower() in query.lower() else 0), r))
    scored.sort(key=lambda x: -x[0])
    return [item for _, item in scored[:limit]]


# --- 群聊静默旁听窗口 & 多轮会话 ---
def append_chat_message(*, group_id: str, sender_name: str, content: str, db_path: Path | None = None) -> None:
    if not content.strip():
        return
    with get_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO chat_messages(group_id, sender_name, content, created_at) VALUES (?, ?, ?, ?)",
            (group_id, sender_name, content.strip(), _now_str()),
        )
        conn.execute(
            """
            DELETE FROM chat_messages WHERE id NOT IN (
                SELECT id FROM chat_messages ORDER BY id DESC LIMIT 200
            )
            """
        )


def get_recent_chat_messages(group_id: str = "", limit: int = 30, db_path: Path | None = None) -> list[dict]:
    with get_conn(db_path) as conn:
        if group_id:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE group_id = ? ORDER BY id DESC LIMIT ?",
                (group_id, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in reversed(rows)]


def get_session_messages(session_key: str, *, ttl_minutes: int = 15, db_path: Path | None = None) -> list[dict]:
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT messages_json, updated_at FROM conversation_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if not row:
            return []
        try:
            updated = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - updated).total_seconds() > ttl_minutes * 60:
                return []
            return json.loads(row["messages_json"])[-10:]
        except Exception:
            return []


def save_session_messages(session_key: str, messages: list[dict], db_path: Path | None = None) -> None:
    trimmed = messages[-10:]
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO conversation_sessions(session_key, messages_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET messages_json = excluded.messages_json, updated_at = excluded.updated_at
            """,
            (session_key, json.dumps(trimmed, ensure_ascii=False), _now_str()),
        )


def append_session_turn(
    session_key: str,
    user_content: str,
    assistant_content: str,
    *,
    db_path: Path | None = None,
) -> None:
    """Thread-safe append of a single (user, assistant) turn to conversation_sessions."""
    with get_session_lock(session_key):
        history = get_session_messages(session_key, db_path=db_path)
        history.extend(
            [
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": assistant_content},
            ]
        )
        save_session_messages(session_key, history, db_path=db_path)


# --- 序号引用上下文 ---
def save_query_refs(
    session_key: str,
    refs: list[dict],
    *,
    meta: dict | None = None,
    db_path: Path | None = None,
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO query_refs(session_key, refs_json, meta_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                refs_json = excluded.refs_json,
                meta_json = excluded.meta_json,
                updated_at = excluded.updated_at
            """,
            (
                session_key,
                json.dumps(refs, ensure_ascii=False),
                json.dumps(meta or {}, ensure_ascii=False),
                _now_str(),
            ),
        )


def get_query_refs(session_key: str, *, ttl_minutes: int = 15, db_path: Path | None = None) -> tuple[list[dict], dict]:
    try:
        with get_conn(db_path) as conn:
            row = conn.execute(
                "SELECT refs_json, meta_json, updated_at FROM query_refs WHERE session_key = ?",
                (session_key,),
            ).fetchone()
    except sqlite3.OperationalError:
        return [], {}
    if not row:
        return [], {}
    try:
        updated = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S")
        if (datetime.now() - updated).total_seconds() > ttl_minutes * 60:
            return [], {}
        return json.loads(row["refs_json"]), json.loads(row["meta_json"])
    except Exception:
        return [], {}


# --- 全品类只读查询（备忘录与待办默认返回全部人的数据，支持按人主动筛选；公告/资源锁/群记忆维持群范围） ---
def query_memos_filtered(
    *,
    owner_filter: str = "",
    keyword: str = "",
    status: str = "all",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = 5,
    db_path: Path | None = None,
) -> tuple[list[dict], int]:
    clauses: list[str] = []
    params: list = []

    if owner_filter:
        of = owner_filter.strip().lstrip("@")
        clauses.append("(creator_name LIKE ? OR creator_openid = ? OR target_users LIKE ?)")
        params.extend([f"%{of}%", of, f"%{of}%"])

    st = (status or "all").strip().lower()
    if st == "plain":
        clauses.append("status = 'pending' AND remind_at = '' AND repeat_rule = ''")
    elif st == "overdue":
        clauses.append("status = 'pending' AND remind_at != '' AND remind_at < ?")
        params.append(_now_str())
    elif st in ("pending", "sent", "done", "cancelled"):
        clauses.append("status = ?")
        params.append(st)
    else:
        # 默认查询排除已软删除(cancelled)的记录
        clauses.append("status != 'cancelled'")

    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(content LIKE ? OR code LIKE ? OR target_users LIKE ? OR creator_name LIKE ?)")
        params.extend([kw, kw, kw, kw])

    if date_from:
        clauses.append("SUBSTR(CASE WHEN remind_at != '' THEN remind_at ELSE created_at END, 1, 10) >= ?")
        params.append(date_from[:10])
    if date_to:
        clauses.append("SUBSTR(CASE WHEN remind_at != '' THEN remind_at ELSE created_at END, 1, 10) <= ?")
        params.append(date_to[:10])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    offset = max(0, (page - 1) * page_size)
    with get_conn(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM memos {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM memos {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        return [dict(r) for r in rows], total


def get_memo_detail(
    code: str,
    *,
    db_path: Path | None = None,
) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM memos WHERE UPPER(code) = ?", (code.strip().upper(),)).fetchone()
        return dict(row) if row else None


def query_tasks_filtered(
    *,
    owner_filter: str = "",
    keyword: str = "",
    status: str = "all",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = 5,
    db_path: Path | None = None,
) -> tuple[list[dict], int]:
    clauses: list[str] = []
    params: list = []

    if owner_filter:
        of = owner_filter.strip().lstrip("@")
        clauses.append("(creator_name LIKE ? OR creator_openid = ? OR assignee LIKE ?)")
        params.extend([f"%{of}%", of, f"%{of}%"])

    st = (status or "all").strip()
    if st in ("open", "未完成", "未闭环"):
        placeholders = ",".join("?" for _ in OPEN_STATUSES)
        clauses.append(f"status IN ({placeholders})")
        params.extend(OPEN_STATUSES)
    elif st in ("overdue", "已逾期", "逾期"):
        placeholders = ",".join("?" for _ in OPEN_STATUSES)
        clauses.append(f"status IN ({placeholders}) AND due_date != '' AND SUBSTR(due_date, 1, 10) < ?")
        params.extend([*OPEN_STATUSES, datetime.now().strftime("%Y-%m-%d")])
    elif st in (*VALID_STATUSES, "已删除"):
        clauses.append("status = ?")
        params.append(st)
    else:
        # 默认查询排除已软删除的记录
        clauses.append("status != '已删除'")

    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(title LIKE ? OR description LIKE ? OR code LIKE ? OR assignee LIKE ? OR creator_name LIKE ?)")
        params.extend([kw, kw, kw, kw, kw])

    if date_from:
        clauses.append("SUBSTR(CASE WHEN due_date != '' THEN due_date ELSE created_at END, 1, 10) >= ?")
        params.append(date_from[:10])
    if date_to:
        clauses.append("SUBSTR(CASE WHEN due_date != '' THEN due_date ELSE created_at END, 1, 10) <= ?")
        params.append(date_to[:10])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    offset = max(0, (page - 1) * page_size)
    with get_conn(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM tasks {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM tasks {where} ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END, id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        return [dict(r) for r in rows], total


def get_task_detail(
    code: str,
    *,
    db_path: Path | None = None,
) -> dict | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE UPPER(code) = ?", (code.strip().upper(),)).fetchone()
        return dict(row) if row else None


def query_announcements_filtered(
    *,
    keyword: str = "",
    status: str = "active",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = 5,
    db_path: Path | None = None,
) -> tuple[list[dict], int]:
    clauses: list[str] = []
    params: list = []
    if status == "active":
        clauses.append("active = 1")
    elif status == "inactive":
        clauses.append("active = 0")
    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(title LIKE ? OR content LIKE ?)")
        params.extend([kw, kw])
    if date_from:
        clauses.append("SUBSTR(created_at, 1, 10) >= ?")
        params.append(date_from[:10])
    if date_to:
        clauses.append("SUBSTR(created_at, 1, 10) <= ?")
        params.append(date_to[:10])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    offset = max(0, (page - 1) * page_size)
    with get_conn(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM announcements {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM announcements {where} ORDER BY is_pinned DESC, id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        return [dict(r) for r in rows], total


def query_tracker_items_filtered(
    *,
    kind: str = "lock",
    group_id: str = "",
    keyword: str = "",
    status: str = "all",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = 5,
    db_path: Path | None = None,
) -> tuple[list[dict], int]:
    clauses: list[str] = ["kind = ?"]
    params: list = [kind]
    if group_id:
        clauses.append("(group_id = ? OR group_id = '')")
        params.append(group_id)
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(title LIKE ? OR code LIKE ? OR owner LIKE ? OR meta_json LIKE ?)")
        params.extend([kw, kw, kw, kw])
    if date_from:
        clauses.append("SUBSTR(created_at, 1, 10) >= ?")
        params.append(date_from[:10])
    if date_to:
        clauses.append("SUBSTR(created_at, 1, 10) <= ?")
        params.append(date_to[:10])
    where = f"WHERE {' AND '.join(clauses)}"
    offset = max(0, (page - 1) * page_size)
    with get_conn(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM tracker_items {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM tracker_items {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        return [dict(r) for r in rows], total


def query_memories_filtered(
    *,
    group_id: str = "",
    category: str = "",
    keyword: str = "",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    page_size: int = 5,
    db_path: Path | None = None,
) -> tuple[list[dict], int]:
    clauses: list[str] = []
    params: list = []
    if group_id:
        clauses.append("(group_id = ? OR group_id = '')")
        params.append(group_id)
    if category:
        clauses.append("category = ?")
        params.append(category)
    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(title LIKE ? OR content LIKE ?)")
        params.extend([kw, kw])
    if date_from:
        clauses.append("SUBSTR(updated_at, 1, 10) >= ?")
        params.append(date_from[:10])
    if date_to:
        clauses.append("SUBSTR(updated_at, 1, 10) <= ?")
        params.append(date_to[:10])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    offset = max(0, (page - 1) * page_size)
    with get_conn(db_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM group_memories {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM group_memories {where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        return [dict(r) for r in rows], total
