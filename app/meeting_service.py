from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.nlp_time import parse_chinese_schedule
from app.yunzhijia_meeting import (
    MeetingAPIError,
    MeetingConfigError,
    YunzhijiaMeetingClient,
    default_meeting_client,
)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_EQUIPMENT_ALIAS = {
    "projector": "projector",
    "投影": "projector",
    "投影仪": "projector",
    "tv": "tv",
    "电视": "tv",
    "电视机": "tv",
    "videoconference": "videoConference",
    "视频": "videoConference",
    "视频会议": "videoConference",
    "whiteboard": "whiteBoard",
    "白板": "whiteBoard",
    "other": "other",
    "其他": "other",
}

_EQUIPMENT_LABELS = {
    "projector": "投影仪",
    "tv": "电视机",
    "videoConference": "视频会议",
    "whiteBoard": "白板",
    "other": "其他",
}

_REPEAT_TYPE_MAP = {
    "1": 1, "每天": 1, "每日": 1, "daily": 1,
    "2": 2, "每周": 2, "weekly": 2,
    "3": 3, "每月": 3, "monthly": 3,
    "4": 4, "每年": 4, "yearly": 4,
}


def now_shanghai() -> datetime:
    return datetime.now(SHANGHAI_TZ).replace(tzinfo=None)


def dt_to_ms(dt: datetime) -> int:
    aware = dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt.astimezone(SHANGHAI_TZ)
    return int(aware.timestamp() * 1000)


def format_ms_ts(ms: int | None) -> str:
    if not ms:
        return ""
    dt = datetime.fromtimestamp(ms / 1000, tz=SHANGHAI_TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


def parse_duration_minutes(duration_text: str | int | float | None) -> int | None:
    if duration_text is None or duration_text == "":
        return None
    if isinstance(duration_text, (int, float)):
        mins = int(round(float(duration_text)))
        return mins if mins > 0 else None
    s = str(duration_text).strip()
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:个)?小时", s):
        return max(1, int(round(float(m.group(1)) * 60)))
    if m := re.search(r"(\d+)\s*分钟?", s):
        return max(1, int(m.group(1)))
    if s.isdigit():
        return max(1, int(s))
    return None


def parse_datetime_shanghai(raw: str | None, *, ref: datetime | None = None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=9, minute=0, second=0)
            return dt
        except ValueError:
            continue
    parsed = parse_chinese_schedule(s, now=ref or now_shanghai())
    if parsed.remind_at:
        return datetime.strptime(parsed.remind_at, "%Y-%m-%d %H:%M:%S")
    return None


def parse_time_range(
    *,
    date_str: str | None = None,
    start_time_str: str | None = None,
    end_time_str: str | None = None,
    duration: str | int | float | None = None,
    now_dt: datetime | None = None,
    check_not_past: bool = True,
) -> tuple[int | None, int | None, str | None]:
    """Parse and validate (start_ms, end_ms, error_msg) in Asia/Shanghai."""
    ref = now_dt or now_shanghai()

    start_dt: datetime | None = None
    if start_time_str and date_str and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", start_time_str.strip()):
        base_d = parse_datetime_shanghai(date_str, ref=ref)
        if base_d:
            parts = [int(p) for p in start_time_str.strip().split(":")]
            start_dt = base_d.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0)
    elif start_time_str:
        start_dt = parse_datetime_shanghai(f"{date_str} {start_time_str}".strip() if date_str else start_time_str, ref=ref)
    elif date_str:
        start_dt = parse_datetime_shanghai(date_str, ref=ref)

    if start_dt is None:
        return None, None, "缺少有效的会议开始时间（请提供日期和开始时间，例如：明天14:00）"

    end_dt: datetime | None = None
    dur_mins = parse_duration_minutes(duration)
    if end_time_str:
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", end_time_str.strip()):
            parts = [int(p) for p in end_time_str.strip().split(":")]
            end_dt = start_dt.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0)
        else:
            end_dt = parse_datetime_shanghai(end_time_str, ref=start_dt)
    elif dur_mins is not None:
        end_dt = start_dt + timedelta(minutes=dur_mins)
    else:
        end_dt = start_dt + timedelta(hours=1)

    if end_dt is None:
        return None, None, "无法解析会议结束时间"
    if end_dt <= start_dt:
        return None, None, f"结束时间（{end_dt:%Y-%m-%d %H:%M}）必须晚于开始时间（{start_dt:%Y-%m-%d %H:%M}）"
    if check_not_past and start_dt < ref - timedelta(minutes=5):
        return None, None, f"会议开始时间（{start_dt:%Y-%m-%d %H:%M}）已处于过去时间，请重新确认"

    return dt_to_ms(start_dt), dt_to_ms(end_dt), None


def resolve_attendees(
    names_or_oids: list[str] | str | None,
    *,
    db_path=None,
) -> tuple[list[str], list[str], dict[str, list[dict[str, str]]]]:
    """Resolve attendee names to oids using local user_directory.

    Returns (resolved_oids, not_found_names, ambiguous_candidates_map).
    """
    if not names_or_oids:
        return [], [], {}
    if isinstance(names_or_oids, str):
        items = [x.strip().lstrip("@") for x in re.split(r"[,，、\s]+", names_or_oids) if x.strip()]
    else:
        items = [str(x).strip().lstrip("@") for x in names_or_oids if str(x).strip()]

    oids: list[str] = []
    not_found: list[str] = []
    ambiguous: dict[str, list[dict[str, str]]] = {}

    for item in items:
        # 若调用方直接传入 24~36 位 hex/uuid 类 oid，直接保留
        if re.fullmatch(r"[0-9a-fA-F-]{20,40}", item):
            if item not in oids:
                oids.append(item)
            continue
        matches = db.find_users_by_name(item, db_path=db_path)
        if not matches:
            not_found.append(item)
        elif len(matches) == 1:
            oid = matches[0]["openid"]
            if oid not in oids:
                oids.append(oid)
        else:
            ambiguous[item] = matches

    return oids, not_found, ambiguous


def _normalize_equipment(eq: str | None) -> str | None:
    if not eq:
        return None
    key = eq.strip().lower()
    return _EQUIPMENT_ALIAS.get(key) or _EQUIPMENT_ALIAS.get(eq.strip())


def _format_room_line(room: dict[str, Any]) -> str:
    eqs = [_EQUIPMENT_LABELS.get(e.get("type", ""), e.get("name") or "") for e in (room.get("equipmentList") or [])]
    eq_str = "、".join(x for x in eqs if x) or "无"
    status_str = "启用" if room.get("status", 1) == 1 else "禁用"
    return (
        f"• {room.get('name')}（ID: {room.get('id')} | {status_str}）\n"
        f"  容量：{room.get('seatNumber', '-')}人 | 地点：{room.get('place') or '-'} | "
        f"类型：{room.get('typeName') or '-'} | 开放时间：{room.get('openTime') or '-'} | 设备：{eq_str}"
    )


def _format_meeting_line(m: dict[str, Any]) -> str:
    room = m.get("meetingRoomName") or m.get("place") or "未指定地点"
    attendees = m.get("attendees") or []
    att_str = f"{len(attendees)}人" if attendees else "仅发起人"
    return (
        f"• [{m.get('id')}] {m.get('title')}\n"
        f"  时间：{format_ms_ts(m.get('startTime'))} ~ {format_ms_ts(m.get('endTime'))} | 地点/会议室：{room} | 参会：{att_str}"
    )


def _filter_rooms(rooms: list[dict[str, Any]], args: dict[str, Any]) -> list[dict[str, Any]]:
    only_enabled = args.get("only_enabled", True)
    min_seats = args.get("min_seats")
    place_kw = (args.get("place") or "").strip().lower()
    type_kw = (args.get("type_name") or args.get("type_id") or "").strip().lower()
    name_kw = (args.get("room_name") or args.get("keyword") or "").strip().lower()
    req_eq = _normalize_equipment(args.get("equipment"))

    out: list[dict[str, Any]] = []
    for r in rooms:
        if only_enabled and r.get("status", 1) != 1:
            continue
        if min_seats is not None and int(r.get("seatNumber") or 0) < int(min_seats):
            continue
        if place_kw and place_kw not in str(r.get("place") or "").lower():
            continue
        if type_kw and type_kw not in str(r.get("typeName") or "").lower() and type_kw != str(r.get("typeId") or "").lower():
            continue
        if name_kw and name_kw not in str(r.get("name") or "").lower():
            continue
        if req_eq:
            eq_types = {str(e.get("type") or "") for e in (r.get("equipmentList") or [])}
            if req_eq not in eq_types:
                continue
        out.append(r)
    return out


def _validate_repeat_params(args: dict[str, Any], start_ms: int) -> tuple[dict[str, Any], str | None]:
    is_repeat = 1 if args.get("is_repeat") in (1, True, "1", "true") or args.get("repeat_type") else 0
    if not is_repeat:
        return {}, None
    raw_type = str(args.get("repeat_type") or "").strip().lower()
    rep_type = _REPEAT_TYPE_MAP.get(raw_type)
    if rep_type is None:
        return {}, "重复会议缺少合法的重复类型（支持：1每天 / 2每周 / 3每月 / 4每年）"
    rep_end_raw = args.get("repeat_end_time")
    if not rep_end_raw:
        return {}, "重复会议请提供重复结束时间（repeat_end_time）"
    rep_end_dt = parse_datetime_shanghai(str(rep_end_raw))
    if not rep_end_dt:
        return {}, f"无法解析重复结束时间：{rep_end_raw}"
    rep_end_ms = dt_to_ms(rep_end_dt)
    if rep_end_ms <= start_ms:
        return {}, "重复结束时间必须晚于会议开始时间"
    return {"isRepeat": 1, "repeatType": rep_type, "repeatEndTime": rep_end_ms}, None


def _build_meeting_payload_fields(
    args: dict[str, Any],
    *,
    client: YunzhijiaMeetingClient,
    oid: str,
    start_ms: int,
    end_ms: int,
    db_path=None,
) -> tuple[dict[str, Any], str | None]:
    opt: dict[str, Any] = {}
    if args.get("content"):
        opt["content"] = str(args["content"])
    if args.get("place"):
        opt["place"] = str(args["place"])

    # 会议室 ID 解析（传了 room_name 但没传 meeting_room_id 时尝试从列表匹配）
    room_id = args.get("meeting_room_id")
    room_name = (args.get("room_name") or "").strip()
    if not room_id and room_name:
        rooms = _filter_rooms(client.list_all_meeting_rooms(oid=oid, search_condition=room_name), {"room_name": room_name})
        if not rooms:
            return {}, f"未找到名称匹配「{room_name}」的启用会议室，请先查询会议室列表确认。"
        if len(rooms) > 1:
            exact = [r for r in rooms if str(r.get("name") or "").strip() == room_name]
            if len(exact) == 1:
                rooms = exact
            else:
                cands = "\n".join(_format_room_line(r) for r in rooms[:5])
                return {}, f"匹配到多个会议室，请指定具体会议室名称或 ID：\n{cands}"
        room_id = rooms[0]["id"]
    if room_id:
        opt["meetingRoomId"] = str(room_id)

    # 参会人解析
    if args.get("attendees"):
        oids, not_found, ambiguous = resolve_attendees(args["attendees"], db_path=db_path)
        if ambiguous:
            lines = ["参会人存在重名，请确认具体人员："]
            for uname, cands in ambiguous.items():
                lines.append(f"• {uname}：" + "、".join(f"{c['name']}(oid:{c['openid']})" for c in cands))
            return {}, "\n".join(lines)
        if not_found:
            return {}, f"通讯录中未找到以下参会人：{', '.join(not_found)}（请让他们先在群里发过言或直接提供 oid）。"
        opt["attendees"] = oids

    # 提醒参数
    if args.get("remind_minutes") is not None or args.get("is_remind") is not None:
        is_rem = 1 if args.get("is_remind", 1) in (1, True, "1", "true") else 0
        opt["isRemind"] = is_rem
        if is_rem and args.get("remind_minutes") is not None:
            opt["remindTime"] = int(args["remind_minutes"])

    # 重复参数
    rep_fields, rep_err = _validate_repeat_params(args, start_ms)
    if rep_err:
        return {}, rep_err
    opt.update(rep_fields)
    return opt, None


def handle_meeting_action(
    args: dict[str, Any],
    *,
    operator_openid: str = "",
    operator_name: str = "",
    client: YunzhijiaMeetingClient | None = None,
    db_path=None,
) -> str:
    """Unified entry point for all Yunzhijia meeting & meetingRoom intents."""
    cli = client or default_meeting_client
    action = str(args.get("action") or "").strip()
    oid = (args.get("openid") or operator_openid or "").strip()

    # 兼容旧版 action 命名
    alias = {"check": "find_available_rooms", "book": "create_meeting", "cancel": "delete_meeting"}
    action = alias.get(action, action)

    if not oid:
        return "缺少当前操作人身份标识（openid/oid），无法调用云之家会议接口。"

    try:
        # 1. 会议室类型列表
        if action == "room_types":
            res = cli.query_meeting_room_type_list(oid=oid)
            types = (res.get("data") or {}).get("dataList") or []
            if not types:
                return "当前企业下暂无会议室类型。"
            return "会议室类型列表：\n" + "\n".join(
                f"• {t.get('name')}（ID: {t.get('id')} | {'启用' if t.get('status', 1) == 1 else '禁用'}）" for t in types
            )

        # 2. 会议室详情
        if action == "room_detail":
            room_id = str(args.get("meeting_room_id") or "").strip()
            if not room_id and args.get("room_name"):
                rooms = cli.list_all_meeting_rooms(oid=oid, search_condition=str(args["room_name"]))
                if len(rooms) == 1:
                    room_id = rooms[0]["id"]
                elif len(rooms) > 1:
                    return "匹配到多个会议室，请指定具体 ID：\n" + "\n".join(_format_room_line(r) for r in rooms[:5])
            if not room_id:
                return "请提供要查询的会议室 ID 或准确名称。"
            detail = (cli.query_meeting_room_detail(room_id=room_id, oid=oid).get("data")) or {}
            return "会议室详情：\n" + _format_room_line(detail) + (f"\n  公告/须知：{detail['notice']}" if detail.get("notice") else "")

        # 3. 查会议室（分页拉全量 + 筛选）
        if action == "list_rooms":
            rooms = cli.list_all_meeting_rooms(oid=oid, search_condition=args.get("room_name") or args.get("keyword"))
            filtered = _filter_rooms(rooms, args)
            if not filtered:
                return "未找到符合条件的会议室。"
            return f"符合条件的会议室（共 {len(filtered)} 间）：\n" + "\n".join(_format_room_line(r) for r in filtered[:15])

        # 4. 找可用会议室（明确说明无空闲接口，仅给候选 + 检查发起人时段重叠）
        if action == "find_available_rooms":
            rooms = _filter_rooms(cli.list_all_meeting_rooms(oid=oid), args)
            notice = "说明：云之家文档未提供「查询空闲会议室」接口，以下为符合条件的候选会议室，无法保证绝对空闲（最终以创建会议返回结果为准）。"
            overlap_note = ""
            if args.get("date") or args.get("start_time"):
                s_ms, e_ms, err = parse_time_range(
                    date_str=args.get("date"),
                    start_time_str=args.get("start_time"),
                    end_time_str=args.get("end_time"),
                    duration=args.get("duration"),
                    check_not_past=False,
                )
                if not err and s_ms and e_ms:
                    my_res = cli.query_meetings_by_time(openid=oid, start_time=s_ms, end_time=e_ms)
                    my_meetings = (my_res.get("data") or {}).get("dataList") or []
                    if my_meetings:
                        cand_ids = {r.get("id") for r in rooms}
                        overlap_lines = []
                        for mm in my_meetings:
                            tag = "（与候选会议室重叠）" if mm.get("meetingRoomId") in cand_ids else ""
                            overlap_lines.append(f"  - [{mm.get('id')}] {mm.get('title')} {format_ms_ts(mm.get('startTime'))}~{format_ms_ts(mm.get('endTime'))}{tag}")
                        overlap_note = "\n[注意] 你在该时段已有以下会议：\n" + "\n".join(overlap_lines)
            if not rooms:
                return f"{notice}{overlap_note}\n\n当前没有符合筛选条件的启用会议室。"
            return f"{notice}{overlap_note}\n\n候选会议室（{len(rooms)} 间）：\n" + "\n".join(_format_room_line(r) for r in rooms[:10])

        # 5. 创建单个会议
        if action == "create_meeting":
            title = str(args.get("title") or args.get("topic") or "").strip()
            if not title:
                return "请提供会议主题，我再帮你创建会议。"
            s_ms, e_ms, t_err = parse_time_range(
                date_str=args.get("date"),
                start_time_str=args.get("start_time"),
                end_time_str=args.get("end_time"),
                duration=args.get("duration"),
            )
            if t_err or s_ms is None or e_ms is None:
                return t_err or "请提供有效的会议日期和开始时间。"

            opt, p_err = _build_meeting_payload_fields(args, client=cli, oid=oid, start_ms=s_ms, end_ms=e_ms, db_path=db_path)
            if p_err:
                return p_err

            try:
                res = cli.create_meeting(openid=oid, title=title, start_time=s_ms, end_time=e_ms, **opt)
            except MeetingAPIError as exc:
                # 创建失败时原样转述 error/errorCode，并给候选建议，绝不自动改订
                suggestion = ""
                try:
                    cands = _filter_rooms(cli.list_all_meeting_rooms(oid=oid), {"only_enabled": True})
                    other_cands = [r for r in cands if r.get("id") != opt.get("meetingRoomId")][:3]
                    if other_cands:
                        suggestion = "\n其他候选会议室（未自动改订，如需更换请告知）：\n" + "\n".join(
                            f"  • {r['name']}（{r.get('seatNumber', '-')}人，{r.get('place') or '-'}）" for r in other_cands
                        )
                except (MeetingAPIError, MeetingConfigError):
                    pass
                adj_start = format_ms_ts(e_ms)
                return (
                    f"[失败] 创建会议失败：{exc}（errorCode: {exc.error_code}）\n"
                    f"如需改到相邻时段（如 {adj_start} 开始）或更换会议室，请确认后告诉我。{suggestion}"
                )

            mtg_id = (res.get("data") or {}).get("id", "")
            return (
                f"会议创建成功（ID: {mtg_id}）\n"
                f"主题：{title}\n"
                f"时间：{format_ms_ts(s_ms)} ~ {format_ms_ts(e_ms)}\n"
                f"会议室/地点：{args.get('room_name') or opt.get('meetingRoomId') or opt.get('place') or '未指定'}"
            )

        # 6. 批量创建会议
        if action == "create_batch_meetings":
            raw_list = args.get("meetings") or []
            if not raw_list:
                return "请提供要批量创建的会议列表。"
            valid_items: list[dict[str, Any]] = []
            failures: list[str] = []
            for idx, m in enumerate(raw_list, start=1):
                title = str(m.get("title") or m.get("topic") or "").strip()
                if not title:
                    failures.append(f"第 {idx} 场：缺少会议主题")
                    continue
                s_ms, e_ms, t_err = parse_time_range(
                    date_str=m.get("date"),
                    start_time_str=m.get("start_time"),
                    end_time_str=m.get("end_time"),
                    duration=m.get("duration"),
                )
                if t_err or s_ms is None or e_ms is None:
                    failures.append(f"第 {idx} 场（{title}）：{t_err}")
                    continue
                opt, p_err = _build_meeting_payload_fields(m, client=cli, oid=oid, start_ms=s_ms, end_ms=e_ms, db_path=db_path)
                if p_err:
                    failures.append(f"第 {idx} 场（{title}）：{p_err}")
                    continue
                valid_items.append({"title": title, "startTime": s_ms, "endTime": e_ms, **opt})

            if not valid_items:
                return "[失败] 批量创建校验未通过：\n" + "\n".join(f"• {f}" for f in failures)

            res = cli.create_batch_meetings(openid=oid, meetings=valid_items)
            ids = (res.get("data") or {}).get("ids") or []
            msg = f"成功批量创建 {len(ids)} 场会议，ID：{', '.join(str(i) for i in ids)}"
            if failures:
                msg += "\n[注意] 以下场次未提交：\n" + "\n".join(f"• {f}" for f in failures)
            return msg

        # 7. 查我的会议（支持关键词、状态、分页与序号引用）
        if action == "list_meetings":
            s_ms, e_ms = None, None
            if args.get("date") or args.get("start_time") or args.get("end_time"):
                ref = now_shanghai()
                d_raw = str(args.get("date") or "").strip()
                if d_raw in ("今天", "今日"):
                    d0 = ref.replace(hour=0, minute=0, second=0, microsecond=0)
                    s_ms, e_ms = dt_to_ms(d0), dt_to_ms(d0 + timedelta(days=1) - timedelta(seconds=1))
                elif d_raw in ("明天", "明日"):
                    d0 = (ref + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    s_ms, e_ms = dt_to_ms(d0), dt_to_ms(d0 + timedelta(days=1) - timedelta(seconds=1))
                elif d_raw in ("本周", "这周"):
                    d0 = (ref - timedelta(days=ref.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
                    s_ms, e_ms = dt_to_ms(d0), dt_to_ms(d0 + timedelta(days=7) - timedelta(seconds=1))
                else:
                    s_ms, e_ms, _ = parse_time_range(
                        date_str=args.get("date"),
                        start_time_str=args.get("start_time") or "00:00",
                        end_time_str=args.get("end_time") or "23:59",
                        check_not_past=False,
                    )
            req_status = args.get("status", 1)
            if s_ms is not None and e_ms is not None and req_status == 1:
                items = (cli.query_meetings_by_time(openid=oid, start_time=s_ms, end_time=e_ms).get("data") or {}).get("dataList") or []
            else:
                items = cli.list_all_meetings(openid=oid, start_time=s_ms, end_time=e_ms, status=req_status)

            kw = str(args.get("keyword") or "").strip().lower()
            if kw:
                items = [
                    m for m in items
                    if kw in str(m.get("title") or "").lower()
                    or kw in str(m.get("content") or "").lower()
                    or kw in str(m.get("meetingRoomName") or "").lower()
                ]
            if not items:
                return "该条件下暂无你的会议。"

            page = max(1, int(args.get("page") or 1))
            page_size = max(1, int(args.get("page_size") or 5))
            total = len(items)
            start_idx = (page - 1) * page_size
            page_items = items[start_idx : start_idx + page_size]

            group_id = str(args.get("group_id") or "")
            skey = f"grp:{group_id}" if group_id else f"dm:{oid or operator_name or 'anon'}"
            refs = [
                {
                    "index": i,
                    "kind": "meeting",
                    "code": str(m.get("id")),
                    "owner_openid": oid,
                    "owner_name": operator_name or oid,
                }
                for i, m in enumerate(page_items, 1)
            ]
            db.save_query_refs(
                skey,
                refs,
                meta={"entity": "meeting", "date": args.get("date"), "keyword": kw, "page": page, "page_size": page_size},
                db_path=db_path,
            )

            lines = []
            for i, m in enumerate(page_items, 1):
                room = m.get("meetingRoomName") or m.get("place") or "未指定地点"
                attendees = m.get("attendees") or []
                att_str = f"{len(attendees)}人" if attendees else "仅发起人"
                lines.append(
                    f"{i}. [{m.get('id')}] {m.get('title')} | {format_ms_ts(m.get('startTime'))} ~ {format_ms_ts(m.get('endTime'))} | {room} | 参会：{att_str}"
                )
            end_idx = start_idx + len(page_items)
            tail = "可回复「打开第N条」查看详情，或回复「下一页」查看更多。" if end_idx < total else "可回复「打开第N条」查看详情。"
            return f"你的会议列表（共 {total} 场，当前第 {page} 页 {start_idx + 1}~{end_idx} 条）：\n" + "\n".join(lines) + f"\n{tail}"

        # 8. 查会议详情
        if action == "meeting_detail":
            mid = str(args.get("meeting_id") or args.get("code") or "").strip()
            if not mid:
                return "请提供要查询的会议 ID。"
            detail = (cli.query_meeting_detail(meeting_id=mid, openid=oid).get("data")) or {}
            if not detail:
                return f"未找到会议 {mid}。"
            return "会议详情：\n" + _format_meeting_line(detail) + (f"\n  内容：{detail['content']}" if detail.get("content") else "")

        # 9. 编辑 / 取消(删除)会议（有明确 id 直接执行；无 id 先定位并确认）
        if action in ("update_meeting", "delete_meeting"):
            mid = str(args.get("meeting_id") or args.get("code") or "").strip()
            if not mid:
                keyword = str(args.get("title") or args.get("topic") or args.get("keyword") or "").strip().lower()
                all_mtgs = cli.list_all_meetings(openid=oid, status=1)
                matched = [m for m in all_mtgs if not keyword or keyword in str(m.get("title") or "").lower()]
                if not matched:
                    return f"未找到匹配的会议（关键词：{keyword or '无'}），请确认会议主题或直接提供会议 ID。"
                if len(matched) > 1:
                    return "找到多场匹配会议，请指定具体会议 ID 后再操作：\n" + "\n".join(_format_meeting_line(m) for m in matched[:8])
                target = matched[0]
                if not args.get("confirmed"):
                    op_label = "取消（删除）" if action == "delete_meeting" else "修改"
                    if action == "delete_meeting":
                        group_id = str(args.get("group_id") or "")
                        skey = f"grp:{group_id}" if group_id else f"dm:{oid or operator_name or 'anon'}"
                        refs, meta = db.get_query_refs(skey, db_path=db_path)
                        db.save_query_refs(
                            skey,
                            refs,
                            meta={
                                **meta,
                                "pending_delete": {
                                    "kind": "meeting",
                                    "code": str(target["id"]),
                                    "owner_openid": oid,
                                    "owner_name": operator_name or oid,
                                },
                            },
                            db_path=db_path,
                        )
                    return f"请确认是否{op_label}以下会议（回复「确认{op_label} {target['id']}」或「确认」即可执行）：\n" + _format_meeting_line(target)
                mid = str(target["id"])

            if action == "delete_meeting":
                cli.delete_meeting(meeting_id=mid, openid=oid)
                actor = operator_name or operator_openid or "群成员"
                owner_label = args.get("owner_name") or operator_name or oid
                return f"已取消并删除会议 [{mid}]（操作者：{actor} | 原发起人：{owner_label}）。"

            update_opt: dict[str, Any] = {}
            if args.get("new_title") or args.get("title") or args.get("topic"):
                update_opt["title"] = str(args.get("new_title") or args.get("title") or args.get("topic"))
            if args.get("content"):
                update_opt["content"] = str(args["content"])
            if args.get("place"):
                update_opt["place"] = str(args["place"])
            if args.get("date") or args.get("start_time") or args.get("end_time") or args.get("duration"):
                s_ms, e_ms, t_err = parse_time_range(
                    date_str=args.get("date"),
                    start_time_str=args.get("start_time"),
                    end_time_str=args.get("end_time"),
                    duration=args.get("duration"),
                )
                if t_err or s_ms is None or e_ms is None:
                    return t_err or "请提供有效的修改时间。"
                update_opt["startTime"] = s_ms
                update_opt["endTime"] = e_ms

            extra_opt, p_err = _build_meeting_payload_fields(
                args,
                client=cli,
                oid=oid,
                start_ms=update_opt.get("startTime") or dt_to_ms(now_shanghai() + timedelta(hours=1)),
                end_ms=update_opt.get("endTime") or dt_to_ms(now_shanghai() + timedelta(hours=2)),
                db_path=db_path,
            )
            if p_err:
                return p_err
            update_opt.update(extra_opt)
            cli.update_meeting(meeting_id=mid, openid=oid, **update_opt)
            return f"已更新会议 [{mid}]。"

        return f"不支持的会议操作：{action}"

    except MeetingConfigError as exc:
        return f"[配置缺失] {exc}"
    except MeetingAPIError as exc:
        return f"[失败] 云之家会议接口返回错误：{exc}（errorCode: {exc.error_code}）"
