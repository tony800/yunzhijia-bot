from __future__ import annotations

import logging
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler

from app import db
from app.commands import format_daily_reminder
from app.nlp_time import format_repeat_rule
from app.config import settings
from app.yunzhijia import push_webhook_message

logger = logging.getLogger("yunzhijia_bot")

_scheduler: BackgroundScheduler | None = None


def run_daily_task_reminder() -> bool:
    text = format_daily_reminder(only_when_open_tasks=True)
    if not text:
        logger.info("当前无未完成任务，跳过定时提醒。")
        return False
    return push_webhook_message(text)


def run_announcement_tick() -> None:
    now_hm = datetime.now().strftime("%H:%M")
    for ann in db.list_announcements(only_active=True, limit=20):
        if ann["remind_time"] == now_hm:
            push_webhook_message(f"【定时群公告 #{ann['id']}】\n{ann['content']}")


def run_memo_tick(now_dt: datetime | None = None) -> int:
    """Scan due memos/reminders (precision down to seconds). Returns count triggered."""
    due_items = db.get_due_memos(now_dt=now_dt)
    triggered = 0
    for item in due_items:
        who = item["target_users"] or (f"@{item['creator_name']}" if item["creator_name"] else "")
        when = format_repeat_rule(item["repeat_rule"]) or item["remind_at"]
        msg = f"【到点提醒 [{item['code']}]】{who}\n{item['content']}\n（定时：{when}）"
        push_webhook_message(msg)
        db.mark_memo_sent(item["id"], is_recurring=bool(item["repeat_rule"]))
        triggered += 1
    return triggered


def run_duty_tick(now_dt: datetime | None = None) -> int:
    """Push daily duty roster reminders at configured HH:MM."""
    ref = now_dt or datetime.now()
    today_str = ref.strftime("%Y-%m-%d")
    due_rosters = db.get_due_duty_rosters(now_dt=ref)
    triggered = 0
    for item, person in due_rosters:
        msg = f"【今日值班提醒 [{item['code']}]】{item['title']}\n今日值班：@{person}"
        push_webhook_message(msg)
        db.mark_duty_reminded(item["code"], today_str)
        triggered += 1
    return triggered


def run_cleanup_tick() -> dict[str, int]:
    counts = db.cleanup_old_records(retention_days=30, msg_retention_days=7)
    logger.info("定时清理历史记录完成: %s", counts)
    return counts


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    for hm in settings.daily_remind_times:
        try:
            hh, mm = hm.split(":")
            sched.add_job(
                run_daily_task_reminder,
                "cron",
                hour=int(hh),
                minute=int(mm),
                id=f"daily_remind_{hh}_{mm}",
                replace_existing=True,
            )
        except ValueError:
            logger.warning("忽略无效的 DAILY_REMIND_TIMES 配置: %s", hm)

    sched.add_job(run_announcement_tick, "cron", minute="*", id="announcement_tick", replace_existing=True)
    sched.add_job(run_duty_tick, "cron", minute="*", id="duty_tick", replace_existing=True)
    sched.add_job(run_cleanup_tick, "cron", hour=3, minute=30, id="cleanup_tick", replace_existing=True)
    # 5秒级轮询，支持到具体分秒的精准提醒
    sched.add_job(run_memo_tick, "interval", seconds=5, id="memo_tick", replace_existing=True)
    sched.start()
    _scheduler = sched
    logger.info("AI 秘书调度器已启动（每日简报：%s，分秒级提醒每5秒巡检）", settings.daily_remind_times)
    return sched


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
