from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.config as cfg
from app import db, scheduler, secretary_agent, tools
from app.main import app


def _post_cb(client: TestClient, *, msg_id: str, content: str, openid: str = "u1", name: str = "张三", robot_id: str = "grp-smart") -> str:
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


def test_defaults_task_prefix_and_cleanup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        test_db = Path(tmp) / "smart.db"
        db.init_db(test_db)
        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        try:
            client = TestClient(app)

            # 1) 默认查询只展示待提醒备忘 / 未完成待办
            m_pending = db.create_memo(content="待提醒事项A", creator_name="张三", group_id="grp-smart")
            m_sent = db.create_memo(content="已提醒事项B", creator_name="张三", group_id="grp-smart")
            db.mark_memo_sent(m_sent["id"], is_recurring=False, db_path=test_db)

            r_def = _post_cb(client, msg_id="s1", content="查一下备忘录")
            assert m_pending["code"] in r_def and m_sent["code"] not in r_def, r_def
            r_all = _post_cb(client, msg_id="s2", content="查全部备忘录")
            assert m_pending["code"] in r_all and m_sent["code"] in r_all, r_all

            t_open = db.create_task(kind="task", title="未完成待办X", creator_name="张三", group_id="grp-smart")
            t_done = db.create_task(kind="task", title="已完成待办Y", creator_name="张三", group_id="grp-smart")
            db.update_task(t_done["code"], status="已完成", db_path=test_db)

            rt_def = _post_cb(client, msg_id="s3", content="查一下任务")
            assert t_open["code"] in rt_def and t_done["code"] not in rt_def, rt_def
            rt_all = _post_cb(client, msg_id="s4", content="查全部待办")
            assert t_open["code"] in rt_all and t_done["code"] in rt_all, rt_all

            # 2) 待办：与帮我记个待办直建 TASK 而非 MEMO
            rt_create1 = _post_cb(client, msg_id="s5", content="待办：补充对账单接口单测 @李四")
            assert "TASK-" in rt_create1 and "MEMO-" not in rt_create1, rt_create1
            rt_create2 = _post_cb(client, msg_id="s6", content="帮我记个待办 排查线上慢查询")
            assert "TASK-" in rt_create2 and "MEMO-" not in rt_create2, rt_create2

            # 3) 30天历史记录定时清理（保留活跃与近期记录）
            old_ts = (datetime.now() - timedelta(days=35)).strftime("%Y-%m-%d %H:%M:%S")
            old_msg_ts = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
            with db.get_conn(test_db) as conn:
                conn.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (old_ts, m_sent["id"]))
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (old_ts, t_done["id"]))
                conn.execute("UPDATE processed_msgs SET created_at = ? WHERE msg_id = 's1'", (old_msg_ts,))

            cleaned = db.cleanup_old_records(retention_days=30, msg_retention_days=7, db_path=test_db)
            assert cleaned["memos"] == 1 and cleaned["tasks"] == 1 and cleaned["processed_msgs"] == 1, cleaned
            assert db.get_memo_detail(m_pending["code"], db_path=test_db) is not None
            assert db.get_memo_detail(m_sent["code"], db_path=test_db) is None
            assert db.get_task_detail(t_open["code"], db_path=test_db) is not None
            assert db.get_task_detail(t_done["code"], db_path=test_db) is None
            print("[PASS] 1. 默认未提醒/未完成查询 + 待办直建 + 30天自动清理通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


def test_links_duty_checklist_and_mock_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        test_db = Path(tmp) / "tools_smart.db"
        db.init_db(test_db)
        orig_db = cfg.settings.bot_db_path
        orig_key, orig_url, orig_model = cfg.settings.llm_api_key, cfg.settings.llm_base_url, cfg.settings.llm_model
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        object.__setattr__(cfg.settings, "llm_api_key", "mock-key")
        object.__setattr__(cfg.settings, "llm_base_url", "http://mock.local/v1")
        object.__setattr__(cfg.settings, "llm_model", "mock-model")
        try:
            client = TestClient(app)

            # 1) Mock 大模型自主解析多条常用入口并存储 -> 群里直接“常用链接”查出
            tc = SimpleNamespace(
                id="call_links_1",
                function=SimpleNamespace(
                    name="manage_team_links",
                    arguments=json.dumps(
                        {
                            "action": "batch_upsert",
                            "links": [
                                {
                                    "name": "测试环境后台",
                                    "url": "http://10.10.1.20:8080",
                                    "account": "admin",
                                    "password": "Test@1234",
                                    "notes": "需连研发跳板机",
                                },
                                {
                                    "name": "UAT数据库",
                                    "url": "10.10.2.33:3306",
                                    "account": "dev_ro",
                                    "password": "ReadOnly#99",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            r1 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))])
            r2 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="已记住 2 个常用入口：测试环境后台、UAT数据库。", tool_calls=None))])

            class FakeClient:
                def __init__(self, *a, **kw):
                    self.calls = 0
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                def _create(self, **kwargs):
                    self.calls += 1
                    return r1 if self.calls == 1 else r2

            with patch.object(secretary_agent, "OpenAI", FakeClient):
                ans = secretary_agent.handle_with_secretary_agent(
                    "帮我记一下常用入口：测试环境后台 http://10.10.1.20:8080 admin/Test@1234 需跳板机；UAT库 10.10.2.33:3306 dev_ro/ReadOnly#99",
                    operator_openid="u1",
                    operator_name="张三",
                    group_id="grp-smart",
                )
            assert "已记住 2 个常用入口" in ans, ans

            link_list = _post_cb(client, msg_id="l1", content="常用链接")
            assert "测试环境后台" in link_list and "Test@1234" in link_list and "UAT数据库" in link_list, link_list

            # 2) 值班表：建表 + 轮换计算 + 换班 + 定时提醒去重
            res_duty = json.loads(
                tools.execute_tool(
                    "manage_duty_roster",
                    {
                        "action": "create_or_update",
                        "title": "客诉排查值班",
                        "members": ["张三", "李四", "王五"],
                        "cycle": "workday",
                        "start_date": "2026-12-28",
                        "remind_time": "09:30",
                    },
                    operator_name="张三",
                    group_id="grp-smart",
                )
            )
            duty_code = res_duty["roster"]["code"]
            assert res_duty["meta"]["members"] == ["张三", "李四", "王五"]

            # 2026-12-28 周一 -> 张三；2026-12-29 周二 -> 李四
            assert db.compute_duty_person(res_duty["meta"], datetime(2026, 12, 28).date()) == "张三"
            assert db.compute_duty_person(res_duty["meta"], datetime(2026, 12, 29).date()) == "李四"

            # 换班：2026-12-28 换成王五
            tools.execute_tool(
                "manage_duty_roster",
                {"action": "swap", "code": duty_code, "date": "2026-12-28", "target_person": "王五"},
                operator_name="张三",
                group_id="grp-smart",
            )
            pushed: list[str] = []
            with patch.object(scheduler, "push_webhook_message", side_effect=lambda m: pushed.append(m) or True):
                cnt1 = scheduler.run_duty_tick(now_dt=datetime(2026, 12, 28, 9, 30, 0))
                cnt2 = scheduler.run_duty_tick(now_dt=datetime(2026, 12, 28, 9, 30, 10))
            assert cnt1 == 1 and cnt2 == 0, (cnt1, cnt2)
            assert "@王五" in pushed[0] and "客诉排查值班" in pushed[0], pushed

            # 3) 发版 Checklist：建单 + 逐项勾选 + 全部完成 + 重置
            chk = json.loads(
                tools.execute_tool(
                    "manage_checklist",
                    {"action": "create", "title": "发版上线检查", "items": ["主流程回归", "SQL脚本审核", "配置备份"]},
                    operator_name="张三",
                    group_id="grp-smart",
                )
            )
            chk_code = chk["checklist"]["code"]
            step1 = json.loads(
                tools.execute_tool(
                    "manage_checklist",
                    {"action": "check_items", "code": chk_code, "item_keywords": ["SQL"]},
                    operator_name="李四",
                    group_id="grp-smart",
                )
            )
            assert step1["done"] == 1 and not step1["all_done"], step1

            step2 = json.loads(
                tools.execute_tool(
                    "manage_checklist",
                    {"action": "check_items", "code": chk_code, "item_indices": [1, 3]},
                    operator_name="王五",
                    group_id="grp-smart",
                )
            )
            assert step2["done"] == 3 and step2["all_done"] is True, step2

            reset_res = json.loads(
                tools.execute_tool("manage_checklist", {"action": "reset", "code": chk_code}, operator_name="张三", group_id="grp-smart")
            )
            assert reset_res["reset"] is True
            print("[PASS] 2. 常用入口导航(Mock AI) + 轮值值班表(含换班/定时@提醒) + Checklist(勾选/全过/重置)通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)
            object.__setattr__(cfg.settings, "llm_api_key", orig_key)
            object.__setattr__(cfg.settings, "llm_base_url", orig_url)
            object.__setattr__(cfg.settings, "llm_model", orig_model)


if __name__ == "__main__":
    test_defaults_task_prefix_and_cleanup()
    test_links_duty_checklist_and_mock_agent()
    print("\n全部智能新能力与体验优化测试通过！")
