from __future__ import annotations

import json
import logging
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, meeting_service
from app.yunzhijia_meeting import SHANGHAI_TZ, MeetingConfigError, YunzhijiaMeetingClient


class MockState:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.token_calls = 0
        self.refresh_calls = 0
        self.fail_first_biz_auth = False
        self.create_conflict = False
        self.current_token = "tok_init_1234567890"
        self.refreshed_token = "tok_refreshed_999999"


def make_mock_client(state: MockState, *, eid: str = "eid_001", secret: str = "sec_super_secret") -> YunzhijiaMeetingClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        query_token = request.url.params.get("accessToken", "")
        state.calls.append(
            {
                "method": request.method,
                "path": path,
                "query_token": query_token,
                "content_type": request.headers.get("Content-Type", ""),
                "body": body,
            }
        )

        if path == "/gateway/oauth2/token/getAccessToken":
            state.token_calls += 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {
                        "accessToken": state.current_token,
                        "expireIn": 6400,
                        "refreshToken": "ref_tok_001",
                    },
                },
            )

        if path == "/gateway/oauth2/token/refreshToken":
            state.refresh_calls += 1
            state.current_token = state.refreshed_token
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {
                        "accessToken": state.refreshed_token,
                        "expireIn": 6400,
                        "refreshToken": "ref_tok_002",
                    },
                },
            )

        if state.fail_first_biz_auth and query_token == "tok_init_1234567890":
            state.fail_first_biz_auth = False
            return httpx.Response(401, json={"success": False, "error": "accessToken expired", "errorCode": 401})

        if path == "/gateway/cloudwork/meetingRoom/queryMeetingRoomList":
            page_no = body.get("pageNo", 1)
            if page_no == 1:
                data_list = [
                    {
                        "id": "room_1",
                        "name": "301投影会议室",
                        "eid": eid,
                        "status": 1,
                        "seatNumber": 12,
                        "place": "3楼东区",
                        "typeId": "type_1",
                        "typeName": "中型会议室",
                        "openTime": "08:30-21:00",
                        "equipmentList": [{"id": "eq1", "name": "投影仪", "type": "projector"}],
                    },
                    {
                        "id": "room_2",
                        "name": "302小会议室",
                        "eid": eid,
                        "status": 1,
                        "seatNumber": 6,
                        "place": "3楼西区",
                        "typeId": "type_2",
                        "typeName": "小型会议室",
                        "openTime": "09:00-18:00",
                        "equipmentList": [{"id": "eq2", "name": "白板", "type": "whiteBoard"}],
                    },
                ]
            else:
                data_list = [
                    {
                        "id": "room_3",
                        "name": "501大会议室(停用)",
                        "eid": eid,
                        "status": 0,
                        "seatNumber": 30,
                        "place": "5楼",
                        "typeId": "type_3",
                        "typeName": "大型会议室",
                        "openTime": "09:00-18:00",
                        "equipmentList": [{"id": "eq3", "name": "视频会议", "type": "videoConference"}],
                    }
                ]
            return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"totalCount": 3, "dataList": data_list}})

        if path == "/gateway/cloudwork/meetingRoom/queryMeetingRoomDetail":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {
                        "id": body["id"],
                        "name": "301投影会议室",
                        "eid": eid,
                        "status": 1,
                        "seatNumber": 12,
                        "place": "3楼东区",
                        "typeName": "中型会议室",
                        "openTime": "08:30-21:00",
                        "notice": "使用后请关闭投影仪",
                        "equipmentList": [{"id": "eq1", "name": "投影仪", "type": "projector"}],
                    },
                },
            )

        if path == "/gateway/cloudwork/meetingRoom/queryMeetingRoomTypeList":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {"totalCount": 2, "dataList": [{"id": "type_1", "name": "中型会议室", "eid": eid, "status": 1}]},
                },
            )

        if path == "/gateway/cloudwork/meeting/create":
            if state.create_conflict:
                return httpx.Response(200, json={"success": False, "error": "该会议室在所选时段已被占用", "errorCode": 50012})
            return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"id": "mtg_1001"}})

        if path == "/gateway/cloudwork/meeting/createBatch":
            return httpx.Response(200, json={"success": True, "errorCode": 0, "data": {"ids": ["mtg_b1", "mtg_b2"]}})

        if path == "/gateway/cloudwork/meeting/update":
            return httpx.Response(200, json={"success": True, "errorCode": 0, "data": None})

        if path == "/gateway/cloudwork/meeting/delete":
            return httpx.Response(200, json={"success": True, "errorCode": 0, "data": None})

        if path in ("/gateway/cloudwork/meeting/queryList", "/gateway/cloudwork/meeting/queryByTime"):
            now_ms = int((datetime.now(SHANGHAI_TZ) + timedelta(hours=2)).timestamp() * 1000)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {
                        "totalCount": 1,
                        "dataList": [
                            {
                                "id": "mtg_1001",
                                "title": "抹零方案评审",
                                "startTime": now_ms,
                                "endTime": now_ms + 3600_000,
                                "meetingRoomId": "room_1",
                                "meetingRoomName": "301投影会议室",
                                "openid": "oid_sender",
                                "attendees": ["oid_zhangsan"],
                                "status": 1,
                            }
                        ],
                    },
                },
            )

        if path == "/gateway/cloudwork/meeting/queryDetail":
            now_ms = int((datetime.now(SHANGHAI_TZ) + timedelta(hours=2)).timestamp() * 1000)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errorCode": 0,
                    "data": {
                        "id": body["id"],
                        "title": "抹零方案评审",
                        "content": "确认星火V1.9精度口径",
                        "startTime": now_ms,
                        "endTime": now_ms + 3600_000,
                        "meetingRoomId": "room_1",
                        "meetingRoomName": "301投影会议室",
                        "openid": "oid_sender",
                        "attendees": ["oid_zhangsan"],
                    },
                },
            )

        return httpx.Response(404, json={"success": False, "error": "not found", "errorCode": 404})

    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)
    return YunzhijiaMeetingClient(eid=eid, secret=secret, base_url="https://mock.yunzhijia.local", http_client=http_client)


def run_all_tests() -> None:
    # 捕获日志确保 secret / accessToken 永不泄露
    log_records: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_records.append(self.format(record))

    cap = _Cap()
    logging.getLogger("yunzhijia_bot").addHandler(cap)

    with tempfile.TemporaryDirectory() as tmp:
        test_db = Path(tmp) / "meeting_test.db"
        db.init_db(test_db)
        db.upsert_user_oid("oid_zhangsan", "张三", db_path=test_db)
        db.upsert_user_oid("oid_wang_1", "王五", db_path=test_db)
        db.upsert_user_oid("oid_wang_2", "王五", db_path=test_db)

        # 1. 配置缺失提示
        empty_cli = YunzhijiaMeetingClient(eid="", secret="")
        try:
            empty_cli.get_access_token()
            raise AssertionError("应抛出 MeetingConfigError")
        except MeetingConfigError as exc:
            assert "时间助手管理" in str(exc) and "资源授权" in str(exc)
        res_missing = meeting_service.handle_meeting_action({"action": "list_rooms"}, operator_openid="oid_sender", client=empty_cli)
        assert "时间助手管理" in res_missing
        print("[PASS] 1. 配置缺失提示清晰")

        # 2. Token 获取、缓存、401 刷新重试一次、以及 10 个接口请求格式
        state = MockState()
        cli = make_mock_client(state)
        t1 = cli.get_access_token()
        t2 = cli.get_access_token()
        assert t1 == t2 == "tok_init_1234567890" and state.token_calls == 1
        token_req = state.calls[0]
        assert token_req["body"]["scope"] == "resGroupSecret"
        assert len(str(token_req["body"]["timestamp"])) == 13

        state.fail_first_biz_auth = True
        types_res = meeting_service.handle_meeting_action({"action": "room_types"}, operator_openid="oid_sender", client=cli)
        assert "中型会议室" in types_res and state.refresh_calls == 1
        print("[PASS] 2. Token 获取/缓存/过期刷新重试一次 & 日志脱敏验证准备")

        # 3. 会议室分页拉全量与筛选（人数/设备/状态）
        rooms_res = meeting_service.handle_meeting_action(
            {"action": "list_rooms", "min_seats": 10, "equipment": "投影仪"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "301投影会议室" in rooms_res and "302小会议室" not in rooms_res and "停用" not in rooms_res
        detail_res = meeting_service.handle_meeting_action(
            {"action": "room_detail", "meeting_room_id": "room_1"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "使用后请关闭投影仪" in detail_res
        print("[PASS] 3. 会议室分页拉全量、筛选与详情查询通过")

        # 4. 找可用会议室（明确说明无空闲接口 + 重叠提示）
        avail_res = meeting_service.handle_meeting_action(
            {"action": "find_available_rooms", "date": "明天", "start_time": "14:00", "duration": "1小时"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "未提供「查询空闲会议室」接口" in avail_res and "抹零方案评审" in avail_res
        print("[PASS] 4. 找可用会议室无空闲接口说明与时段重叠提示通过")

        # 5. 时间解析校验 & 重复会议校验
        _, _, err_order = meeting_service.parse_time_range(date_str="2026-12-30", start_time_str="15:00", end_time_str="14:00")
        assert err_order and "必须晚于" in err_order
        _, _, err_past = meeting_service.parse_time_range(date_str="2020-01-01", start_time_str="10:00", duration="1小时")
        assert err_past and "过去时间" in err_past
        rep_err_msg = meeting_service.handle_meeting_action(
            {"action": "create_meeting", "title": "周会", "date": "明天", "start_time": "10:00", "is_repeat": 1, "repeat_type": "2"},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "重复结束时间" in rep_err_msg
        print("[PASS] 5. 时间解析（Asia/Shanghai）与重复参数校验通过")

        # 6. 参会人重名与查不到
        dup_msg = meeting_service.handle_meeting_action(
            {"action": "create_meeting", "title": "对齐会", "date": "明天", "start_time": "14:00", "attendees": ["王五"]},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "重名" in dup_msg and "oid_wang_1" in dup_msg and "oid_wang_2" in dup_msg
        nf_msg = meeting_service.handle_meeting_action(
            {"action": "create_meeting", "title": "对齐会", "date": "明天", "start_time": "14:00", "attendees": ["赵六"]},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "未找到" in nf_msg and "赵六" in nf_msg
        print("[PASS] 6. 参会人重名候选确认与查不到提示通过")

        # 7. 创建单个会议 & 服务端冲突报错透传（不自动改订）
        ok_create = meeting_service.handle_meeting_action(
            {
                "action": "create_meeting",
                "title": "抹零评审",
                "date": "明天",
                "start_time": "14:00",
                "duration": "1.5小时",
                "room_name": "301投影会议室",
                "attendees": ["张三"],
                "is_remind": 1,
                "remind_minutes": 15,
            },
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "mtg_1001" in ok_create and "会议创建成功" in ok_create

        state.create_conflict = True
        err_create = meeting_service.handle_meeting_action(
            {"action": "create_meeting", "title": "抹零评审", "date": "明天", "start_time": "14:00", "room_name": "301投影会议室"},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        state.create_conflict = False
        assert "50012" in err_create and "已被占用" in err_create and "未自动改订" in err_create
        print("[PASS] 7. 创建会议与服务端错误透传（不自动改订）通过")

        # 8. 批量创建、查我的会议、查详情、改/删确认流程
        batch_res = meeting_service.handle_meeting_action(
            {
                "action": "create_batch_meetings",
                "meetings": [
                    {"title": "晨会1", "date": "明天", "start_time": "09:30", "duration": "30分钟"},
                    {"title": "晨会2", "date": "后天", "start_time": "09:30", "duration": "30分钟"},
                ],
            },
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "mtg_b1" in batch_res and "mtg_b2" in batch_res

        list_res = meeting_service.handle_meeting_action(
            {"action": "list_meetings", "date": "本周"},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "抹零方案评审" in list_res

        detail_mtg = meeting_service.handle_meeting_action(
            {"action": "meeting_detail", "meeting_id": "mtg_1001"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "确认星火V1.9精度口径" in detail_mtg

        # 无 ID 删除先要确认；有 ID 直接执行
        confirm_del = meeting_service.handle_meeting_action(
            {"action": "delete_meeting", "title": "抹零方案评审"},
            operator_openid="oid_sender",
            client=cli,
            db_path=test_db,
        )
        assert "请确认是否取消（删除）" in confirm_del
        exec_del = meeting_service.handle_meeting_action(
            {"action": "delete_meeting", "meeting_id": "mtg_1001"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "已取消并删除会议 [mtg_1001]" in exec_del

        exec_upd = meeting_service.handle_meeting_action(
            {"action": "update_meeting", "meeting_id": "mtg_1001", "new_title": "抹零复盘", "date": "明天", "start_time": "16:00"},
            operator_openid="oid_sender",
            client=cli,
        )
        assert "已更新会议 [mtg_1001]" in exec_upd
        print("[PASS] 8. 批量创建、查会议、详情、改/删确认流程通过")

        # 9. 核验 10 个接口路径全覆盖且全部为 POST + application/json + ?accessToken=xxx，且日志无敏感信息
        hit_paths = {c["path"] for c in state.calls}
        expected_paths = {
            "/gateway/oauth2/token/getAccessToken",
            "/gateway/oauth2/token/refreshToken",
            "/gateway/cloudwork/meeting/create",
            "/gateway/cloudwork/meeting/createBatch",
            "/gateway/cloudwork/meeting/update",
            "/gateway/cloudwork/meeting/delete",
            "/gateway/cloudwork/meeting/queryList",
            "/gateway/cloudwork/meeting/queryDetail",
            "/gateway/cloudwork/meeting/queryByTime",
            "/gateway/cloudwork/meetingRoom/queryMeetingRoomList",
            "/gateway/cloudwork/meetingRoom/queryMeetingRoomDetail",
            "/gateway/cloudwork/meetingRoom/queryMeetingRoomTypeList",
        }
        missing = expected_paths - hit_paths
        assert not missing, f"未覆盖接口: {missing}"
        for c in state.calls:
            assert c["method"] == "POST"
            assert "application/json" in c["content_type"]
            if "/gateway/cloudwork/" in c["path"]:
                assert c["query_token"] != ""

        joined_logs = "\n".join(log_records)
        assert "sec_super_secret" not in joined_logs
        assert "tok_init_1234567890" not in joined_logs
        assert "tok_refreshed_999999" not in joined_logs
        print("[PASS] 9. 全部 10 个业务接口 + 2 个 Token 接口调用格式及日志脱敏验证通过")


if __name__ == "__main__":
    run_all_tests()
