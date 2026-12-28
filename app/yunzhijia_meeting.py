from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from app.config import settings

logger = logging.getLogger("yunzhijia_bot")

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_TOKEN_PARAM_RE = re.compile(r"(accessToken=)[^&\s]+")
_AUTH_ERROR_CODES = {401, 10001, 10002, 10003, 10004}


class MeetingConfigError(RuntimeError):
    """Raised when YUNZHIJIA_EID or YUNZHIJIA_MEETING_SECRET is missing."""


class MeetingAPIError(RuntimeError):
    """Raised when Yunzhijia meeting API returns success=false or HTTP error."""

    def __init__(self, message: str, *, error_code: int | None = None, raw: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.raw = raw or {}


def _mask_url(url: str) -> str:
    return _TOKEN_PARAM_RE.sub(r"\1***", url)


def _beijing_timestamp_ms() -> int:
    return int(time.time() * 1000)


class YunzhijiaMeetingClient:
    """Thread-safe Yunzhijia cloudwork meeting & meetingRoom API client."""

    def __init__(
        self,
        *,
        eid: str | None = None,
        secret: str | None = None,
        base_url: str | None = None,
        timeout: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._eid_override = eid
        self._secret_override = secret
        self._base_url_override = base_url
        self._timeout = timeout
        self._http_client = http_client

        self._lock = threading.Lock()
        self._access_token: str = ""
        self._refresh_token: str = ""
        self._expires_at: float = 0.0

    @property
    def eid(self) -> str:
        return (self._eid_override if self._eid_override is not None else settings.eid).strip()

    @property
    def secret(self) -> str:
        return (self._secret_override if self._secret_override is not None else settings.meeting_secret).strip()

    @property
    def base_url(self) -> str:
        return (self._base_url_override if self._base_url_override is not None else settings.meeting_base_url).strip().rstrip("/")

    def _ensure_config(self) -> None:
        if not self.eid or not self.secret:
            raise MeetingConfigError(
                "未配置云之家会议授权信息（缺少 YUNZHIJIA_EID 或 YUNZHIJIA_MEETING_SECRET）。"
                "请联系管理员前往「管理中心 - 系统设置 - 系统集成 - 资源授权」获取「时间助手管理」授权码并填入 .env。"
            )

    def _post_json(self, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        headers = {"Content-Type": "application/json"}
        if self._http_client is not None:
            resp = self._http_client.post(url, json=payload, headers=headers, timeout=self._timeout)
        else:
            resp = httpx.post(url, json=payload, headers=headers, timeout=self._timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"success": False, "error": resp.text[:300], "errorCode": resp.status_code}
        return resp.status_code, data

    def _update_token_cache(self, data: dict[str, Any]) -> str:
        token_data = data.get("data") if isinstance(data.get("data"), dict) else {}
        access_token = str(token_data.get("accessToken") or "").strip()
        if not access_token:
            err = data.get("error") or "获取 accessToken 失败（返回空 token）"
            raise MeetingAPIError(str(err), error_code=data.get("errorCode"), raw=data)
        expire_in = int(token_data.get("expireIn") or 6400)
        lead = 300 if expire_in > 300 else max(1, int(expire_in * 0.1))
        self._access_token = access_token
        self._refresh_token = str(token_data.get("refreshToken") or "").strip()
        self._expires_at = time.time() + max(1, expire_in - lead)
        return self._access_token

    def _fetch_new_token(self) -> str:
        self._ensure_config()
        url = f"{self.base_url}/gateway/oauth2/token/getAccessToken"
        payload = {
            "eid": self.eid,
            "secret": self.secret,
            "timestamp": _beijing_timestamp_ms(),
            "scope": "resGroupSecret",
        }
        status_code, data = self._post_json(url, payload)
        if status_code >= 400 or not data.get("success", True):
            logger.warning("获取云之家会议 accessToken 失败: status=%s errorCode=%s", status_code, data.get("errorCode"))
            raise MeetingAPIError(
                str(data.get("error") or f"HTTP {status_code}"),
                error_code=data.get("errorCode"),
                raw=data,
            )
        return self._update_token_cache(data)

    def _refresh_access_token(self) -> str:
        self._ensure_config()
        if not self._refresh_token:
            return self._fetch_new_token()
        url = f"{self.base_url}/gateway/oauth2/token/refreshToken"
        payload = {
            "eid": self.eid,
            "refreshToken": self._refresh_token,
            "timestamp": _beijing_timestamp_ms(),
            "scope": "resGroupSecret",
        }
        status_code, data = self._post_json(url, payload)
        if status_code >= 400 or not data.get("success", True) or not (data.get("data") or {}).get("accessToken"):
            logger.info("刷新云之家会议 token 失败，回退重新获取: errorCode=%s", data.get("errorCode"))
            return self._fetch_new_token()
        return self._update_token_cache(data)

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._access_token and time.time() < self._expires_at:
                return self._access_token
            if force_refresh and self._refresh_token:
                return self._refresh_access_token()
            return self._fetch_new_token()

    @staticmethod
    def _is_auth_failure(status_code: int, data: dict[str, Any]) -> bool:
        if status_code == 401:
            return True
        if data.get("success") is False:
            code = data.get("errorCode")
            err = str(data.get("error") or "").lower()
            if code in _AUTH_ERROR_CODES:
                return True
            if "accesstoken" in err or "token" in err and ("失效" in err or "过期" in err or "invalid" in err or "expired" in err):
                return True
        return False

    def call_api(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._ensure_config()
        token = self.get_access_token(force_refresh=False)
        for attempt in range(2):
            qs = urlencode({"accessToken": token})
            url = f"{self.base_url}{path}?{qs}"
            try:
                status_code, data = self._post_json(url, payload)
            except httpx.TimeoutException as exc:
                logger.warning("云之家会议接口超时 %s: %s", _mask_url(url), exc)
                raise MeetingAPIError("请求云之家会议服务超时，请稍后重试") from exc
            except httpx.HTTPError as exc:
                logger.warning("云之家会议接口网络异常 %s: %s", _mask_url(url), exc)
                raise MeetingAPIError(f"请求云之家会议服务网络异常: {exc}") from exc

            if attempt == 0 and self._is_auth_failure(status_code, data):
                logger.info("云之家会议鉴权失效，刷新 token 后重试一次: %s", _mask_url(url))
                token = self.get_access_token(force_refresh=True)
                continue

            if status_code >= 400 or data.get("success") is False:
                err_msg = str(data.get("error") or f"HTTP {status_code}")
                err_code = data.get("errorCode")
                logger.warning("云之家会议接口返回失败 %s: errorCode=%s error=%s", _mask_url(url), err_code, err_msg)
                raise MeetingAPIError(err_msg, error_code=err_code, raw=data)
            return data

        raise MeetingAPIError("云之家会议鉴权重试失败")

    # --- 10 个云之家会议 & 会议室接口 ---
    def create_meeting(self, *, openid: str, title: str, start_time: int, end_time: int, **optional: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"openid": openid, "title": title, "startTime": start_time, "endTime": end_time}
        for k in ("content", "place", "meetingRoomId", "attendees", "isRemind", "remindTime", "isRepeat", "repeatType", "repeatEndTime"):
            if optional.get(k) is not None:
                payload[k] = optional[k]
        return self.call_api("/gateway/cloudwork/meeting/create", payload)

    def create_batch_meetings(self, *, openid: str, meetings: list[dict[str, Any]]) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meeting/createBatch", {"openid": openid, "meetings": meetings})

    def update_meeting(self, *, meeting_id: str, openid: str, **optional: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": meeting_id, "openid": openid}
        for k in ("title", "content", "startTime", "endTime", "place", "meetingRoomId", "attendees", "isRemind", "remindTime", "isRepeat", "repeatType", "repeatEndTime"):
            if optional.get(k) is not None:
                payload[k] = optional[k]
        return self.call_api("/gateway/cloudwork/meeting/update", payload)

    def delete_meeting(self, *, meeting_id: str, openid: str) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meeting/delete", {"id": meeting_id, "openid": openid})

    def query_meeting_list(
        self,
        *,
        openid: str,
        page_no: int = 1,
        page_size: int = 10,
        start_time: int | None = None,
        end_time: int | None = None,
        status: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"openid": openid, "pageNo": page_no, "pageSize": page_size}
        if start_time is not None:
            payload["startTime"] = start_time
        if end_time is not None:
            payload["endTime"] = end_time
        if status is not None:
            payload["status"] = status
        return self.call_api("/gateway/cloudwork/meeting/queryList", payload)

    def query_meeting_detail(self, *, meeting_id: str, openid: str) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meeting/queryDetail", {"id": meeting_id, "openid": openid})

    def query_meetings_by_time(self, *, openid: str, start_time: int, end_time: int) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meeting/queryByTime", {"openid": openid, "startTime": start_time, "endTime": end_time})

    def query_meeting_room_list(
        self,
        *,
        oid: str,
        page_no: int = 1,
        page_size: int = 20,
        search_condition: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"eid": self.eid, "oid": oid, "pageNo": page_no, "pageSize": page_size}
        if search_condition:
            payload["searchCondition"] = search_condition
        return self.call_api("/gateway/cloudwork/meetingRoom/queryMeetingRoomList", payload)

    def query_meeting_room_detail(self, *, room_id: str, oid: str) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meetingRoom/queryMeetingRoomDetail", {"id": room_id, "eid": self.eid, "oid": oid})

    def query_meeting_room_type_list(self, *, oid: str) -> dict[str, Any]:
        return self.call_api("/gateway/cloudwork/meetingRoom/queryMeetingRoomTypeList", {"eid": self.eid, "oid": oid})

    # --- 分页拉全量辅助 ---
    def list_all_meeting_rooms(self, *, oid: str, search_condition: str | None = None, page_size: int = 50) -> list[dict[str, Any]]:
        rooms: list[dict[str, Any]] = []
        page_no = 1
        while True:
            res = self.query_meeting_room_list(oid=oid, page_no=page_no, page_size=page_size, search_condition=search_condition)
            data = res.get("data") or {}
            batch = data.get("dataList") or []
            total = int(data.get("totalCount") or 0)
            rooms.extend(batch)
            if not batch or len(rooms) >= total or len(batch) < page_size:
                break
            page_no += 1
        return rooms

    def list_all_meetings(
        self,
        *,
        openid: str,
        start_time: int | None = None,
        end_time: int | None = None,
        status: int | None = 1,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_no = 1
        while True:
            res = self.query_meeting_list(
                openid=openid,
                page_no=page_no,
                page_size=page_size,
                start_time=start_time,
                end_time=end_time,
                status=status,
            )
            data = res.get("data") or {}
            batch = data.get("dataList") or []
            total = int(data.get("totalCount") or 0)
            items.extend(batch)
            if not batch or len(items) >= total or len(batch) < page_size:
                break
            page_no += 1
        return items


default_meeting_client = YunzhijiaMeetingClient()
