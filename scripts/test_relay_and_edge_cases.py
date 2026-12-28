from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, meeting_service, secretary_agent
from app.main import app
from app.yunzhijia_meeting import SHANGHAI_TZ, YunzhijiaMeetingClient


def _post_cb(
    client: TestClient,
    *,
    msg_id: str,
    content: str,
    openid: str = "u1",
    name: str = "张三",
    robot_id: str = "grp-1",
    robot_name: str = "需求助手",
) -> str:
    resp = client.post(
        "/yunzhijia/callback",
        json={
            "type": 2,
            "robotId": robot_id,
            "robotName": robot_name,
            "operatorOpenid": openid,
            "operatorName": name,
            "time": 1700000000000,
            "msgId": msg_id,
            "content": content,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["content"]


def test_1_cross_entry_pending_isolation() -> None:
    """1) 新任务隔离：待确认后发占用环境/登记任务/记住/简报/自然语言问题，再发确认都不应删旧记录。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        test_db = Path(tmp) / "t1.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        try:
            client = TestClient(app)
            m = db.create_memo(content="重要发版备忘", creator_openid="u_zs", creator_name="张三", group_id="grp-1")

            interrupters = [
                "占用 UAT环境 联调",
                "登记任务 补充接口单测 @张三",
                "记住 测试密码：abc123",
                "今日简报",
                "抹零规则是什么原理？",
            ]
            for idx, cmd in enumerate(interrupters, 1):
                ask = _post_cb(client, msg_id=f"i_ask_{idx}", content="删除备忘 重要发版备忘", openid="u_ls", name="李四")
                assert "请确认是否删除" in ask
                _post_cb(client, msg_id=f"i_cmd_{idx}", content=cmd, openid="u_ww", name="王五")
                after = _post_cb(client, msg_id=f"i_conf_{idx}", content="确认", openid="u_ww", name="王五")
                row = db.get_memo_detail(m["code"])
                assert row is not None and row["status"] == "pending", f"指令 '{cmd}' 后发确认误删了备忘! reply={after}"
            print("[PASS] 1. 新任务跨入口隔离（含占用/任务/记住/简报/大模型问答）")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


def test_2_meeting_cross_user_openid_and_retry() -> None:
    """2) 会议跨人确认与打开详情使用原发起人 openid，删除失败保留 pending 可重试。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        test_db = Path(tmp) / "t2.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        try:
            recorded_calls: list[tuple[str, dict]] = []
            fail_delete = {"flag": True}
            now_ms = int((datetime.now(SHANGHAI_TZ) + timedelta(hours=2)).timestamp() * 1000)

            def handler(request: httpx.Request) -> httpx.Response:
                p = request.url.path
                body = json.loads(request.content.decode("utf-8")) if request.content else {}
                recorded_calls.append((p, body))
                if p == "/gateway/oauth2/token/getAccessToken":
                    return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"accessToken": "t1", "expireIn": 6400}})
                if p == "/gateway/cloudwork/meeting/queryList":
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "errorCode": 0,
                            "data": {
                                "totalCount": 1,
                                "dataList": [
                                    {
                                        "id": "mtg_zs_1",
                                        "title": "张三的架构会",
                                        "startTime": now_ms,
                                        "endTime": now_ms + 3600_000,
                                        "meetingRoomName": "301室",
                                        "openid": "oid_zs",
                                        "attendees": ["oid_zs"],
                                    }
                                ],
                            },
                        },
                    )
                if p == "/gateway/cloudwork/meeting/queryDetail":
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "errorCode": 0,
                            "data": {
                                "id": body["id"],
                                "title": "张三的架构会",
                                "startTime": now_ms,
                                "endTime": now_ms + 3600_000,
                                "meetingRoomName": "301室",
                                "openid": body["openid"],
                            },
                        },
                    )
                if p == "/gateway/cloudwork/meeting/delete":
                    if fail_delete["flag"]:
                        return httpx.Response(200, json={"success": False, "error": "网络抖动", "errorCode": 50099})
                    return httpx.Response(200, json={"success": True, "errorCode": 0, "data": None})
                return httpx.Response(404, json={"success": False})

            cli = YunzhijiaMeetingClient(eid="e1", secret="s1", base_url="https://mock.local", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
            with patch("app.meeting_service.default_meeting_client", cli):
                client = TestClient(app)
                # 张三查会议列表 -> 李四打开第1条 -> 断言 detail openid 是 oid_zs
                _post_cb(client, msg_id="m_q1", content="查一下我的会议", openid="oid_zs", name="张三", robot_id="grp-m")
                r_det = _post_cb(client, msg_id="m_d1", content="打开第1条", openid="oid_ls", name="李四", robot_id="grp-m")
                assert "mtg_zs_1" in r_det
                detail_calls = [b for p, b in recorded_calls if p.endswith("/queryDetail")]
                assert detail_calls and detail_calls[-1]["openid"] == "oid_zs", detail_calls

                # 张三定位删除进入待确认 -> 李四确认（首次失败保留 pending -> 重试成功且 openid 为 oid_zs）
                ask_del = meeting_service.handle_meeting_action(
                    {"action": "delete_meeting", "title": "张三的架构会", "group_id": "grp-m"},
                    operator_openid="oid_zs",
                    operator_name="张三",
                    client=cli,
                    db_path=test_db,
                )
                assert "请确认" in ask_del
                r_fail = _post_cb(client, msg_id="m_c1", content="确认", openid="oid_ls", name="李四", robot_id="grp-m")
                assert "50099" in r_fail or "失败" in r_fail, r_fail
                fail_delete["flag"] = False
                r_ok = _post_cb(client, msg_id="m_c2", content="确认", openid="oid_ls", name="李四", robot_id="grp-m")
                assert "mtg_zs_1" in r_ok and "已取消" in r_ok, r_ok
                del_calls = [b for p, b in recorded_calls if p.endswith("/delete")]
                assert del_calls and del_calls[-1]["openid"] == "oid_zs", del_calls
            print("[PASS] 2. 会议跨人确认/详情使用原发起人 openid 且失败保留 pending")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


def test_3_llm_multi_turn_and_concurrency() -> None:
    """3) 大模型多轮 mock 测试（群共享 [姓名] 标签、私聊隔离、工具参数、历史截断、并发安全）。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        test_db = Path(tmp) / "t3.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        orig_url, orig_key, orig_model = cfg.settings.llm_base_url, cfg.settings.llm_api_key, cfg.settings.llm_model
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        object.__setattr__(cfg.settings, "llm_base_url", "https://mock-llm.local/v1")
        object.__setattr__(cfg.settings, "llm_api_key", "sk-mock")
        object.__setattr__(cfg.settings, "llm_model", "mock-model")

        try:
            seen_prompts: list[list[dict]] = []
            seen_tool_calls: list[tuple[str, dict]] = []

            class FakeCompletions:
                def create(self, **kwargs):
                    msgs = kwargs["messages"]
                    seen_prompts.append(msgs)
                    last_user = msgs[-1]["content"]
                    if "TOOL_TEST" in last_user and msgs[-1]["role"] == "user":
                        tc = SimpleNamespace(
                            id="tc_1",
                            function=SimpleNamespace(name="manage_task", arguments='{"action":"list"}'),
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))])
                    if "SLOW_1" in last_user:
                        time.sleep(0.15)
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="回复1", tool_calls=None))])
                    if "SLOW_2" in last_user:
                        time.sleep(0.05)
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="回复2", tool_calls=None))])
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f"收到:{last_user}", tool_calls=None))])

            class FakeOpenAI:
                def __init__(self, **_):
                    self.chat = SimpleNamespace(completions=FakeCompletions())

            orig_exec = secretary_agent.execute_tool

            def spy_exec(name, args, **kw):
                seen_tool_calls.append((name, kw))
                return orig_exec(name, args, **kw)

            with patch("app.secretary_agent.OpenAI", FakeOpenAI), patch("app.secretary_agent.execute_tool", spy_exec):
                # 群内张三、李四接力发言，历史共享且带 [姓名] 标签
                secretary_agent.handle_with_secretary_agent("第一句", operator_openid="u1", operator_name="张三", group_id="g1")
                secretary_agent.handle_with_secretary_agent("TOOL_TEST", operator_openid="u2", operator_name="李四", group_id="g1")
                assert any("[张三]" in m["content"] for m in seen_prompts[1] if m["role"] == "user")
                assert seen_tool_calls and seen_tool_calls[0][1]["group_id"] == "g1" and seen_tool_calls[0][1]["operator_name"] == "李四"

                # 私聊按人隔离
                secretary_agent.handle_with_secretary_agent("私聊测试", operator_openid="u3", operator_name="王五", group_id="")
                assert not any("[张三]" in m["content"] for m in seen_prompts[-1])

                # 历史截断（最多10条）
                for k in range(8):
                    secretary_agent.handle_with_secretary_agent(f"轮次{k}", operator_openid="u1", operator_name="张三", group_id="g_trunc")
                hist = db.get_session_messages("grp:g_trunc")
                assert len(hist) <= 10 and any("轮次7" in h["content"] for h in hist)

                # 并发安全：两条并发调用同一群不互相覆盖
                t1 = threading.Thread(target=secretary_agent.handle_with_secretary_agent, args=("SLOW_1",), kwargs={"operator_openid": "u1", "operator_name": "张三", "group_id": "g_conc"})
                t2 = threading.Thread(target=secretary_agent.handle_with_secretary_agent, args=("SLOW_2",), kwargs={"operator_openid": "u2", "operator_name": "李四", "group_id": "g_conc"})
                t1.start(); t2.start(); t1.join(); t2.join()
                conc_hist = db.get_session_messages("grp:g_conc")
                joined = "\n".join(h["content"] for h in conc_hist)
                assert "SLOW_1" in joined and "SLOW_2" in joined, f"并发覆盖丢失历史: {joined}"
            print("[PASS] 3. 大模型多轮 mock、群共享/私聊隔离、历史截断与并发安全通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)
            object.__setattr__(cfg.settings, "llm_base_url", orig_url)
            object.__setattr__(cfg.settings, "llm_api_key", orig_key)
            object.__setattr__(cfg.settings, "llm_model", orig_model)


def test_4_ttl_isolation_variants_and_mentions() -> None:
    """4) TTL 过期、跨群/私聊隔离、确认/取消/语序变体与 @ 前缀无空格。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        test_db = Path(tmp) / "t4.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)
        try:
            client = TestClient(app)
            m1 = db.create_memo(content="TTL测试备忘", creator_openid="u1", creator_name="张三", group_id="grp-a")
            m2 = db.create_memo(content="变体删除备忘", creator_openid="u1", creator_name="张三", group_id="grp-a")

            # 跨群/私聊隔离：A 群查询，B 群和私聊不能引用 A 群的 refs/pending
            _post_cb(client, msg_id="x1", content="查一下备忘录", robot_id="grp-a")
            r_b = _post_cb(client, msg_id="x2", content="打开第1条", robot_id="grp-b")
            assert "当前没有可引用的查询列表" in r_b
            r_dm = _post_cb(client, msg_id="x3", content="打开第1条", robot_id="")
            assert "当前没有可引用的查询列表" in r_dm

            # TTL 过期：把 updated_at 改到 16 分钟前
            old_ts = (datetime.now() - timedelta(minutes=16)).strftime("%Y-%m-%d %H:%M:%S")
            with db.get_conn(test_db) as conn:
                conn.execute("UPDATE query_refs SET updated_at = ?", (old_ts,))
            r_exp = _post_cb(client, msg_id="x4", content="打开第1条", robot_id="grp-a")
            assert "当前没有可引用的查询列表" in r_exp

            # @ 前缀带空格与不带空格
            r_at1 = _post_cb(client, msg_id="at1", content="@需求助手 查一下备忘录", robot_id="grp-a")
            r_at2 = _post_cb(client, msg_id="at2", content="@需求助手查一下备忘录", robot_id="grp-a")
            assert "变体删除备忘" in r_at1 and "变体删除备忘" in r_at2, (r_at1, r_at2)

            # 语序变体：「第1条删掉」「把第1条删了」应进入删除确认而不是打开详情
            r_ord1 = _post_cb(client, msg_id="v1", content="把第1条删了", robot_id="grp-a")
            assert "请确认是否删除" in r_ord1, r_ord1
            # 取消变体：「不用了」
            r_cancel = _post_cb(client, msg_id="v2", content="不用了", robot_id="grp-a")
            assert "取消" in r_cancel and db.get_memo_detail(m2["code"])["status"] == "pending"

            # 确认变体：「好的，确认」
            _post_cb(client, msg_id="v3", content="第1条删掉", robot_id="grp-a")
            r_conf = _post_cb(client, msg_id="v4", content="好的，确认", robot_id="grp-a")
            assert "已删除备忘" in r_conf and db.get_memo_detail(m2["code"])["status"] == "cancelled"
            assert db.get_memo_detail(m1["code"])["status"] == "pending"
            print("[PASS] 4. TTL过期、跨群隔离、@前缀、语序与确认取消变体通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


if __name__ == "__main__":
    test_1_cross_entry_pending_isolation()
    test_2_meeting_cross_user_openid_and_retry()
    test_3_llm_multi_turn_and_concurrency()
    test_4_ttl_isolation_variants_and_mentions()
