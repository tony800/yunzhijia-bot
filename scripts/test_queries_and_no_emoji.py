from __future__ import annotations

import json
import re
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import commands, db, meeting_service
from app.main import app
from app.yunzhijia_meeting import YunzhijiaMeetingClient

EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _post_cb(client: TestClient, *, msg_id: str, content: str, openid: str = "u1", name: str = "张三", robot_id: str = "grp-1") -> str:
    resp = client.post(
        "/yunzhijia/callback",
        json={
            "type": 2,
            "robotId": robot_id,
            "robotName": "需求助手",
            "operatorOpenid": openid,
            "operatorName": name,
            "time": 1700000000000,
            "msgId": msg_id,
            "content": content,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["content"]


def test_no_system_emojis() -> None:
    app_dir = ROOT / "app"
    for py_file in sorted(app_dir.glob("*.py")):
        txt = py_file.read_text(encoding="utf-8")
        assert not EMOJI_RE.search(txt), f"发现系统代码中残留 emoji: {py_file.name}"
    assert not EMOJI_RE.search(commands.HELP_TEXT), "HELP_TEXT 中残留 emoji"
    print("[PASS] 1. 全系统源码与 HELP_TEXT 去 emoji 角标检查通过（0 残留）")


def test_queries_edits_and_deletes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        test_db = Path(tmp) / "query_test.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        try:
            client = TestClient(app)

            # 1) 备忘录：全群共享（无权限隔离）+ 按人过滤 + 用户原文 emoji 保留 + 分页 + 序号引用
            today_str = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
            db.create_memo(
                content="🚀 张三备忘：准备述职PPT",
                remind_at=f"{today_str} 18:00:00",
                creator_openid="u_zs",
                creator_name="张三",
                group_id="",
            )
            db.create_memo(
                content="李四备忘：检查证书有效期",
                creator_openid="u_ls",
                creator_name="李四",
                group_id="other-grp",
            )
            # 李四可以查到张三的备忘，结果标明创建人，且保留用户原文 🚀
            r_all = _post_cb(client, msg_id="qm1", content="查一下备忘录", openid="u_ls", name="李四", robot_id="grp-1")
            assert "🚀 张三备忘：准备述职PPT" in r_all and "创建人：张三" in r_all and "李四备忘" in r_all, r_all
            # 按人主动过滤仍可用
            r_zs_only = _post_cb(client, msg_id="qm2", content="查一下张三的备忘录", openid="u_ls", name="李四", robot_id="grp-1")
            assert "准备述职PPT" in r_zs_only and "李四备忘" not in r_zs_only, r_zs_only

            # 写入多条备忘测试分页、多条匹配不误删、按序号改、改别人备忘回执含操作者和原创建人、删除确认与软删除
            for i in range(1, 6):
                db.create_memo(
                    content=f"核对对账单第{i}批",
                    remind_at=f"{today_str} 19:0{i}:00",
                    creator_openid="u_zs",
                    creator_name="张三",
                    group_id="grp-1",
                )
            p1 = _post_cb(client, msg_id="qm3", content="查一下备忘录", openid="u_ls", name="李四", robot_id="grp-1")
            assert "1~5 条" in p1 and "下一页" in p1, p1
            # 李四按序号修改第1条（原创建人是张三）：回执含修改前后 + 操作者：李四 + 原创建人：张三
            edit_m = _post_cb(client, msg_id="qm5", content="修改第1条 内容：对账单第5批复核", openid="u_ls", name="李四", robot_id="grp-1")
            assert "修改前" in edit_m and "修改后" in edit_m and "操作者：李四" in edit_m and "原创建人：张三" in edit_m, edit_m
            p2 = _post_cb(client, msg_id="qm4", content="下一页", openid="u_ls", name="李四", robot_id="grp-1")
            assert "6~" in p2, p2

            # 多条关键词匹配不误删
            multi_del = _post_cb(client, msg_id="qm6", content="删除备忘 核对对账单", openid="u_ls", name="李四", robot_id="grp-1")
            assert "找到" in multi_del and "请指定编号或序号" in multi_del, multi_del

            # 删除前确认 -> 确认后软删除 -> 删后默认查询查不到
            ask_del = _post_cb(client, msg_id="qm7", content="删除备忘 述职PPT", openid="u_ls", name="李四", robot_id="grp-1")
            assert "请确认是否删除" in ask_del and "MEMO-001" in ask_del, ask_del
            do_del = _post_cb(client, msg_id="qm8", content="确认", openid="u_ls", name="李四", robot_id="grp-1")
            assert "已删除备忘 [MEMO-001]" in do_del and "操作者：李四" in do_del and "原创建人：张三" in do_del, do_del
            after_del = _post_cb(client, msg_id="qm9", content="搜一下关于述职PPT的备忘录", openid="u_zs", name="张三", robot_id="grp-1")
            assert "没有找到符合条件的备忘录" in after_del, after_del
            print("[PASS] 2. 备忘录无权限隔离/按人过滤/分页/按序号改他人/多条不误删/删除确认与软删除通过")

            # 2) 待办/公共任务：全群共享 + 按人过滤 + 按关键词改 + 删除确认与软删除
            db.create_task(
                kind="task",
                title="修复抹零精度",
                creator_openid="u_zs",
                creator_name="张三",
                assignee="张三",
                due_date="2020-01-01 10:00:00",
                group_id="grp-1",
            )
            db.create_task(
                kind="task",
                title="补充打印模板单测",
                creator_openid="u_ls",
                creator_name="李四",
                assignee="李四",
                due_date=f"{today_str} 20:00:00",
                group_id="other-grp",
            )
            # 张三也能查到李四的待办
            t_all = _post_cb(client, msg_id="qt1", content="查一下待办", openid="u_zs", name="张三", robot_id="grp-1")
            assert "修复抹零精度" in t_all and "补充打印模板单测" in t_all and "创建人：李四" in t_all, t_all
            # 按人过滤：李四的待办
            t_ls = _post_cb(client, msg_id="qt2", content="李四的待办", openid="u_zs", name="张三", robot_id="grp-1")
            assert "补充打印模板单测" in t_ls and "修复抹零精度" not in t_ls, t_ls

            # 按关键词修改他人待办（王五改张三的抹零精度）
            t_edit = _post_cb(client, msg_id="qt3", content="修改待办 抹零 负责人改成王五", openid="u_ww", name="王五", robot_id="grp-1")
            assert "修改前" in t_edit and "修改后" in t_edit and "王五" in t_edit and "操作者：王五" in t_edit and "原创建人：张三" in t_edit, t_edit

            # 删除待办：先确认 -> 确认删除 -> 默认查询查不到
            t_ask = _post_cb(client, msg_id="qt4", content="删除待办 抹零", openid="u_ww", name="王五", robot_id="grp-1")
            assert "请确认是否删除以下待办" in t_ask and "TASK-001" in t_ask, t_ask
            t_del = _post_cb(client, msg_id="qt5", content="确认删除 TASK-001", openid="u_ww", name="王五", robot_id="grp-1")
            assert "已删除待办 [TASK-001]" in t_del and "操作者：王五" in t_del and "原创建人：张三" in t_del, t_del
            t_after = _post_cb(client, msg_id="qt6", content="搜一下关于抹零的待办", openid="u_zs", name="张三", robot_id="grp-1")
            assert "没有找到符合条件的待办事项" in t_after, t_after
            print("[PASS] 3. 待办无权限隔离/按人过滤/按关键词改他人/删除确认与软删除通过")

            # 3) 公告 & 群共享记忆的修改与确认删除
            ann = db.create_announcement(content="今晚8点发版窗口", creator_name="张三")
            ann_edit = _post_cb(client, msg_id="qa1", content=f"修改公告 #{ann['id']} 今晚9点发版窗口", openid="u_ls", name="李四", robot_id="grp-1")
            assert "修改前：今晚8点发版窗口" in ann_edit and "修改后：今晚9点发版窗口" in ann_edit, ann_edit
            ann_ask = _post_cb(client, msg_id="qa2", content=f"撤回公告 #{ann['id']}", openid="u_ls", name="李四", robot_id="grp-1")
            assert "请确认是否撤回（删除）公告" in ann_ask, ann_ask
            ann_del = _post_cb(client, msg_id="qa3", content="确认", openid="u_ls", name="李四", robot_id="grp-1")
            assert "已撤回（软删除）公告" in ann_del, ann_del

            gm = db.save_group_memory(title="测试环境VPN", content="vpn.old.com", creator_name="张三", group_id="grp-1")
            gm_edit = _post_cb(client, msg_id="qg1", content=f"修改记忆 #{gm['id']} vpn.new.com", openid="u_ls", name="李四", robot_id="grp-1")
            assert "修改前：vpn.old.com" in gm_edit and "修改后：vpn.new.com" in gm_edit, gm_edit
            gm_ask = _post_cb(client, msg_id="qg2", content="删除记忆 VPN", openid="u_ls", name="李四", robot_id="grp-1")
            assert "请确认是否删除群共享记忆" in gm_ask, gm_ask
            gm_del = _post_cb(client, msg_id="qg3", content="确认", openid="u_ls", name="李四", robot_id="grp-1")
            assert "已删除群共享记忆" in gm_del, gm_del
            print("[PASS] 4. 公告与群共享记忆的修改及确认删除通过")

            # 4) 会议查询（维持不变）
            now_ms = int((datetime.now(SHANGHAI_TZ) + timedelta(hours=1)).timestamp() * 1000)
            mock_meetings = [
                {
                    "id": f"m_{i}",
                    "title": f"周会讨论{i}",
                    "content": f"议程内容{i}",
                    "startTime": now_ms + i * 3600_000,
                    "endTime": now_ms + (i + 1) * 3600_000,
                    "meetingRoomName": "301室",
                    "attendees": ["u_zs"],
                    "status": 1,
                }
                for i in range(1, 7)
            ]

            def handler(request: httpx.Request) -> httpx.Response:
                p = request.url.path
                if p == "/gateway/oauth2/token/getAccessToken":
                    return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"accessToken": "t1", "expireIn": 6400}})
                if p in ("/gateway/cloudwork/meeting/queryByTime", "/gateway/cloudwork/meeting/queryList"):
                    return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"totalCount": len(mock_meetings), "dataList": mock_meetings}})
                return httpx.Response(404, json={"success": False, "error": "not found"})

            m_cli = YunzhijiaMeetingClient(eid="e1", secret="s1", base_url="https://mock.local", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
            m_page1 = meeting_service.handle_meeting_action(
                {"action": "list_meetings", "date": "今天", "page": 1, "page_size": 5, "group_id": "grp-1"},
                operator_openid="u_zs",
                operator_name="张三",
                client=m_cli,
                db_path=test_db,
            )
            assert "共 6 场" in m_page1 and "1~5 条" in m_page1 and not EMOJI_RE.search(m_page1), m_page1
            print("[PASS] 5. 会议查询回归通过")

            # 5) 群内跨人接力多轮对话 + 新任务不误触发旧确认
            relay_memo = db.create_memo(content="跨人接力测试备忘", creator_openid="u_zs", creator_name="张三", group_id="grp-relay")
            r_list = _post_cb(client, msg_id="cr1", content="查一下备忘录", openid="u_zs", name="张三", robot_id="grp-relay")
            assert relay_memo["code"] in r_list
            # 李四接着张三的查询结果操作第1条（断言打开的正是目标编号）
            r_open = _post_cb(client, msg_id="cr2", content="打开第1条", openid="u_ls", name="李四", robot_id="grp-relay")
            assert relay_memo["code"] in r_open and "跨人接力测试备忘" in r_open
            r_del_ask = _post_cb(client, msg_id="cr3", content="删除第1条", openid="u_ls", name="李四", robot_id="grp-relay")
            assert "请确认是否删除" in r_del_ask
            # 此时如果王五发起一个新查询任务，旧的 pending_delete 应被清掉，再发“确认”不会误删（同时断言数据库状态未变）
            _post_cb(client, msg_id="cr4", content="查一下待办", openid="u_ww", name="王五", robot_id="grp-relay")
            r_no_del = _post_cb(client, msg_id="cr5", content="确认", openid="u_ww", name="王五", robot_id="grp-relay")
            assert "已删除备忘" not in r_no_del
            assert db.get_memo_detail(relay_memo["code"])["status"] == "pending"
            # 重新由李四发起删除并由王五接力确认
            _post_cb(client, msg_id="cr6", content="删除备忘 跨人接力测试备忘", openid="u_ls", name="李四", robot_id="grp-relay")
            r_ww_confirm = _post_cb(client, msg_id="cr7", content="确认", openid="u_ww", name="王五", robot_id="grp-relay")
            assert "已删除备忘" in r_ww_confirm and "操作者：王五" in r_ww_confirm and "原创建人：张三" in r_ww_confirm, r_ww_confirm
            assert db.get_memo_detail(relay_memo["code"])["status"] == "cancelled"
            print("[PASS] 6. 群内跨人接力多轮对话与新任务隔离通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


if __name__ == "__main__":
    test_no_system_emojis()
    test_queries_edits_and_deletes()
