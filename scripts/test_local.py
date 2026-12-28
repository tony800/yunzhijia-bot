from __future__ import annotations

import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from app import db, kb_service, scheduler, tools
from app.main import app


def run_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        test_db = Path(tmp) / "test_bot.db"
        db.init_db(test_db)
        import app.config as cfg

        orig_db = cfg.settings.bot_db_path
        object.__setattr__(cfg.settings, "bot_db_path", test_db)

        try:
            client = TestClient(app)

            # 1. 云之家测试探测报文 (< 3s)
            t0 = time.perf_counter()
            resp = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "test-robotId",
                    "robotName": "test-robotName",
                    "operatorOpenid": "test-userId",
                    "operatorName": "test-userName",
                    "time": 1599727083000,
                    "msgId": "test-msgId",
                    "content": "你好，你能做什么呢?",
                },
                headers={"sign": "jy/WTAtltv5UVQVDOb0f4H4JPqw=", "sessionId": "XXXXXX"},
            )
            elapsed = time.perf_counter() - t0
            assert resp.status_code == 200 and elapsed < 3.0
            print(f"[PASS] 1. 云之家探测请求通过 (耗时 {elapsed*1000:.1f} ms)")

            # 2. 自然语言登记公共任务（精确到分秒）+ 自动联动生成提醒
            r_task = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "bot-1",
                    "operatorOpenid": "u1",
                    "operatorName": "张三",
                    "time": 1700000001000,
                    "msgId": "m-task-1",
                    "content": "帮我记个任务 明天下午3点20分15秒前完成对账单导出核对 @李四 P0",
                },
            )
            assert r_task.status_code == 200 and "TASK-001" in r_task.json()["content"], r_task.json()
            assert "15:20:15" in r_task.json()["content"], r_task.json()
            memos = db.list_memos(only_pending=True)
            assert any(m["linked_task_code"] == "TASK-001" and m["remind_at"].endswith("15:20:15") for m in memos)
            print("[PASS] 2. 自然语言任务登记（分秒级截止）并自动生成联动提醒")

            # 3. 群内其他人可直接修改任务（所有人可编辑）
            r_edit = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "bot-1",
                    "operatorOpenid": "u3",
                    "operatorName": "王五",
                    "time": 1700000002000,
                    "msgId": "m-task-2",
                    "content": "把 TASK-001 负责人改成王五",
                },
            )
            assert r_edit.status_code == 200 and "王五" in r_edit.json()["content"]
            print("[PASS] 3. 全员可编辑任务通过")

            # 4. 无定时纯备忘 -> 随每日秘书简报带出
            r_plain = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "bot-1",
                    "operatorOpenid": "u1",
                    "operatorName": "张三",
                    "time": 1700000003000,
                    "msgId": "m-memo-plain",
                    "content": "记个备忘：对账单导出需要补单元测试",
                },
            )
            assert r_plain.status_code == 200 and "随每日简报带出" in r_plain.json()["content"]
            r_brief = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "bot-1",
                    "operatorOpenid": "u1",
                    "operatorName": "张三",
                    "time": 1700000004000,
                    "msgId": "m-brief",
                    "content": "今日简报",
                },
            )
            assert "对账单导出需要补单元测试" in r_brief.json()["content"]
            # 有未完成任务 TASK-001 时，自动提醒会触发（返回内容）；完结 TASK-001 后，即使仍有纯备忘也不自动发
            from app.commands import format_daily_reminder
            assert format_daily_reminder(only_when_open_tasks=True) is not None
            db.update_task("TASK-001", status="已完成")
            assert format_daily_reminder(only_when_open_tasks=True) is None
            print("[PASS] 4. 无未完成任务时不自动发简报；有未完成任务时带出纯备忘")

            # 5. 分秒级备忘到点触发验证
            r_sec = client.post(
                "/yunzhijia/callback",
                json={
                    "type": 2,
                    "robotId": "bot-1",
                    "operatorOpenid": "u1",
                    "operatorName": "张三",
                    "time": 1700000005000,
                    "msgId": "m-memo-sec",
                    "content": "10秒后提醒我 检查测试服日志",
                },
            )
            assert r_sec.status_code == 200 and "MEMO-" in r_sec.json()["content"]
            triggered = scheduler.run_memo_tick(now_dt=datetime.now() + timedelta(seconds=15))
            assert triggered >= 1
            print(f"[PASS] 5. 分秒级到点提醒触发成功（本次触发 {triggered} 条）")

            # 6. 共享环境占用锁 + 冲突拦截 + 释放
            r_lock1 = client.post(
                "/yunzhijia/callback",
                json={"type": 2, "robotId": "bot-1", "operatorOpenid": "u1", "operatorName": "张三", "time": 1, "msgId": "l1", "content": "占用 UAT环境 联调抹零"},
            )
            r_lock2 = client.post(
                "/yunzhijia/callback",
                json={"type": 2, "robotId": "bot-1", "operatorOpenid": "u2", "operatorName": "李四", "time": 2, "msgId": "l2", "content": "占用 UAT环境 回归测试"},
            )
            r_lock3 = client.post(
                "/yunzhijia/callback",
                json={"type": 2, "robotId": "bot-1", "operatorOpenid": "u1", "operatorName": "张三", "time": 3, "msgId": "l3", "content": "释放 UAT环境"},
            )
            assert "已登记占用" in r_lock1.json()["content"]
            assert "正被 @张三 占用" in r_lock2.json()["content"]
            assert "已释放" in r_lock3.json()["content"]
            print("[PASS] 6. 共享环境占用锁与冲突拦截通过")

            # 7. 确认已移除 manage_meeting_room 工具，且会议请求明确回复不支持
            tool_names = {t["function"]["name"] for t in tools.TOOL_SCHEMAS}
            assert "manage_meeting_room" not in tool_names
            mtg_reply = client.post(
                "/yunzhijia/callback",
                json={"type": 2, "robotId": "bot-1", "operatorOpenid": "u1", "operatorName": "张三", "time": 3, "msgId": "mtg_unsup", "content": "帮我订明天下午2点的301会议室"},
            ).json()["content"]
            assert "暂不支持会议" in mtg_reply, mtg_reply
            print("[PASS] 7. 会议工具已移除且明确回复不支持会议功能")

            # 8. 群记忆体写入与检索 + 主知识库检索
            client.post(
                "/yunzhijia/callback",
                json={"type": 2, "robotId": "bot-1", "operatorOpenid": "u1", "operatorName": "张三", "time": 4, "msgId": "faq1", "content": "记住 测试账号：admin / 123456"},
            )
            mem_hits = db.search_group_memories("测试账号是多少")
            kb_hits = kb_service.search_kb("抹零", top_k=3)
            assert len(mem_hits) > 0 and len(kb_hits) > 0
            print(f"[PASS] 8. 群记忆体({len(mem_hits)}条) + 知识库({len(kb_hits)}条)联合检索通过")

            # 9. 云之家精确签名 + WebSocket URL 派生 + WS 帧解析验证
            from app import ws_client, yunzhijia
            sample_payload = {
                "robotId": "test-robotId",
                "robotName": "test-robotName",
                "operatorOpenid": "test-userId",
                "operatorName": "test-userName",
                "time": 1599727083000,
                "msgId": "test-msgId",
                "content": "你好，你能做什么呢?",
            }
            sig = yunzhijia.compute_yunzhijia_sign("test-secret", sample_payload)
            assert len(sig) == 28 and sig.endswith("=")
            object.__setattr__(cfg.settings, "verify_sign", True)
            assert yunzhijia.verify_sign(sign_header=sig, secret="test-secret", payload=sample_payload) is True
            assert yunzhijia.verify_sign(sign_header="bad-sign", secret="test-secret", payload=sample_payload) is False
            object.__setattr__(cfg.settings, "verify_sign", False)
            ws_u = yunzhijia.derive_websocket_url("https://www.yunzhijia.com/gateway/robot/webhook/send?yzjtype=0&yzjtoken=tok123")
            assert ws_u == "wss://www.yunzhijia.com/xuntong/websocket?yzjtoken=tok123", ws_u
            biz, ack = ws_client.parse_ws_frame(
                '{"type":"robotMessage","msg":{"type":2,"robotId":"r1","robotName":"bot","operatorOpenid":"u1","operatorName":"张三","time":1700000000000,"msgId":"m1","content":"需求统计"}}'
            )
            assert biz is not None and biz["content"] == "需求统计" and ack is None
            _, ack2 = ws_client.parse_ws_frame('{"cmd":"directpush","needAck":true,"seq":42}')
            assert ack2 == '{"cmd": "ack", "seq": 42}', ack2
            assert yunzhijia.format_at_reply("王仲欢", "@王仲欢 你好") == "@王仲欢 你好"
            assert yunzhijia.format_at_reply("@王仲欢", "@王仲欢 @王仲欢 收到") == "@王仲欢 收到"
            print("[PASS] 9. 云之家 HMAC-SHA1 精确签名 + WebSocket 地址派生 + 帧解析 + @去重通过")
        finally:
            object.__setattr__(cfg.settings, "bot_db_path", orig_db)


if __name__ == "__main__":
    run_tests()
