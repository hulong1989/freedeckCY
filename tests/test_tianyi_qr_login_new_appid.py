"""天翼云盘扫码登录：官方 PC 新 appId=9317140619 全链路离线回归。

覆盖：登录入口/appConf/getUUID 新参数与指纹；轮询 payload/date；成功后
``redirectUrl → getSessionForPC → ssoLogin.action → COOKIE_LOGIN_USER`` 换票与校验；
换票失败绝不假成功；以及 ``tianyi_client`` 新 appId 的 sessionKey 回退档案。
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest
from yarl import URL

import login_capture_flow as lcf
import login_flow
import tianyi_client
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore

RETURN_URL = lcf.TIANYI_QR_RETURN_URL
FINAL_LOGIN_URL = (
    "https://open.e.189.cn/api/logbox/separate/web/index.html"
    "?appId=9317140619&lt=LT-VALUE&reqId=REQ-VALUE&encryptUrl=ENC-VALUE"
)
QR_UUID = "https://open.e.189.cn/api/account/qrClinentLogin.do?paras=new_uuid%3Dabc%7C9317140619"
REDIRECT_URL = (
    "https://cloud.189.cn/api/portal/callbackUnify.action?ticket=TICKET-SECRET&state=x"
)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\d{2}:\d{2}:\d{2}\.\d{3}$")


def _service(tmp_path: Path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "dl"), install_dir=str(tmp_path / "in")
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    service._qr_login_lock = asyncio.Lock()
    service._qr_login_context = None
    service._qr_login_state = {
        "session_id": "",
        "stage": "idle",
        "message": "未开始",
        "reason": "",
        "next_action": "",
        "user_account": "",
        "image_url": "",
        "expires_at": 0,
        "updated_at": 0,
        "diagnostics": {},
    }
    return service


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        text: str = "",
        url: str = "",
        headers: Dict[str, str] | None = None,
        jar: aiohttp.CookieJar | None = None,
        cookies: Dict[str, str] | None = None,
        cookie_url: str = "https://cloud.189.cn/",
    ) -> None:
        self.status = status
        self._text = text
        self.url = URL(url) if url else ""
        self.headers = dict(headers or {})
        self._jar = jar
        self._cookies = dict(cookies or {})
        self._cookie_url = URL(cookie_url)

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._text.encode("utf-8")

    async def __aenter__(self) -> "_FakeResponse":
        if self._jar is not None and self._cookies:
            self._jar.update_cookies(self._cookies, self._cookie_url)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _qr_context(client: aiohttp.ClientSession, *, user_finger: str = "1234567890") -> Dict[str, Any]:
    now = login_flow._now_wall_ts()
    return {
        "session_id": "sid",
        "client": client,
        "created_at": now,
        "expires_at": now + 300,
        "poll_count": 0,
        "app_id": "9317140619",
        "user_finger": user_finger,
        "lt": "LT-VALUE",
        "req_id": "REQ-VALUE",
        "login_page_url": FINAL_LOGIN_URL,
        "image_url": "/api/tianyi/login/qr/image?session_id=sid",
        "image_remote_url": "https://open.e.189.cn/api/logbox/oauth2/image.do?uuid=ENCODE-UUID&REQID=REQ-VALUE",
        "state_payload": {
            "appId": "9317140619",
            "clientType": "1",
            "returnUrl": RETURN_URL,
            "paramId": "PARAM-ID",
            "uuid": QR_UUID,
            "encryuuid": "ENCRY-UUID",
            "cb_SaveName": "3",
            "isOauth2": "false",
            "state": "",
            "date": "2000-01-0100:00:00.000",
            "timeStamp": "0",
        },
    }


def test_bootstrap_uses_official_pc_appid_and_qr_payload(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        get_calls: List[Dict[str, Any]] = []
        post_calls: List[Dict[str, Any]] = []

        def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            get_calls.append({"url": str(url), **kwargs})
            return _FakeResponse(url=FINAL_LOGIN_URL, text="<html>separate login</html>")

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            post_calls.append({"url": str(url), **kwargs})
            if "appConf.do" in str(url):
                return _FakeResponse(
                    text=json.dumps(
                        {
                            "result": 0,
                            "msg": "操作成功",
                            "data": {
                                "paramId": "PARAM-ID",
                                "clientType": 10020,
                                "defaultSaveName": "3",
                                "isOauth2": False,
                                "returnUrl": RETURN_URL,
                            },
                        }
                    )
                )
            if "getUUID.do" in str(url):
                return _FakeResponse(
                    text=json.dumps(
                        {
                            "result": 0,
                            "msg": "操作成功",
                            "uuid": QR_UUID,
                            "encryuuid": "ENCRY-UUID",
                            "encodeuuid": "ENCODE-UUID",
                        }
                    )
                )
            raise AssertionError(f"unexpected POST {url}")

        client.get = fake_get  # type: ignore[method-assign]
        client.post = fake_post  # type: ignore[method-assign]
        try:
            boot = await service._bootstrap_qr_login_context({"client": client})
        finally:
            await client.close()

        assert len(get_calls) == 1
        entry = get_calls[0]
        assert entry["url"].startswith(lcf.TIANYI_QR_LOGIN_URL + "?")
        entry_query = parse_qs(urlparse(entry["url"]).query)
        assert entry_query["appId"] == ["9317140619"]
        assert entry_query["clientType"] == ["10020"]
        assert entry_query["returnURL"] == [RETURN_URL]
        assert entry_query["timeStamp"][0].isdigit()
        assert entry["allow_redirects"] is True

        assert [call["url"] for call in post_calls] == [
            lcf.TIANYI_QR_APP_CONF_URL,
            lcf.TIANYI_QR_UUID_URL,
        ]
        app_conf_call, uuid_call = post_calls
        assert app_conf_call["data"] == {"version": "2.0", "appKey": "9317140619"}
        assert uuid_call["data"] == {"appId": "9317140619"}
        fingerprint = boot["user_finger"]
        assert re.fullmatch(r"\d{10}", fingerprint)
        for call in post_calls:
            headers = call["headers"]
            assert headers["REQID"] == "REQ-VALUE"
            assert headers["lt"] == "LT-VALUE"
            assert headers["user-finger"] == fingerprint
            assert headers["Referer"] == FINAL_LOGIN_URL

        state = boot["state_payload"]
        assert state["appId"] == "9317140619"
        assert state["clientType"] == "1"
        assert state["returnUrl"] == RETURN_URL
        assert state["paramId"] == "PARAM-ID"
        assert state["uuid"] == QR_UUID  # 必须是 getUUID 返回的完整 URL 原串
        assert state["encryuuid"] == "ENCRY-UUID"
        assert state["cb_SaveName"] == "3"
        assert state["isOauth2"] == "false"
        assert state["state"] == ""
        assert DATE_RE.match(state["date"])
        assert state["timeStamp"].isdigit() and len(state["timeStamp"]) == 13
        assert boot["image_remote_url"].endswith("uuid=ENCODE-UUID&REQID=REQ-VALUE")
        assert boot["bootstrap_diag"]["flow"] == "official_pc_qr"
        assert boot["bootstrap_diag"]["app_id"] == "9317140619"
        assert boot["bootstrap_diag"]["fingerprint_set"] is True
        assert "PARAM-ID" not in json.dumps(boot["bootstrap_diag"], ensure_ascii=False)
        assert QR_UUID not in json.dumps(boot["bootstrap_diag"], ensure_ascii=False)

        finger_path = tmp_path / lcf.TIANYI_USER_FINGER_FILE
        assert finger_path.read_text(encoding="utf-8").strip() == fingerprint
        service._tianyi_user_finger = ""
        assert _service(tmp_path)._get_or_create_user_finger() == fingerprint

    asyncio.run(scenario())


def test_bootstrap_rejects_legacy_cloud_appid(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        legacy_url = (
            "https://open.e.189.cn/api/logbox/oauth2/unifyAccountLogin.do"
            "?appId=cloud&lt=L&lt=1&reqId=R"
        )
        client.get = lambda url, **kwargs: _FakeResponse(url=legacy_url, text="<html></html>")  # type: ignore[method-assign]
        try:
            with pytest.raises(lcf.TianyiApiError, match="appId"):
                await service._bootstrap_qr_login_context({"client": client})
        finally:
            await client.close()

    asyncio.run(scenario())


def test_poll_sends_new_appid_payload_and_refreshes_date(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        calls: List[Dict[str, Any]] = []

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            calls.append({"url": str(url), **kwargs})
            return _FakeResponse(text=json.dumps({"status": -106}))

        client.post = fake_post  # type: ignore[method-assign]
        service._qr_login_context = _qr_context(client)
        try:
            result = await service.poll_qr_login("sid")
        finally:
            await service._close_qr_login_context_locked()

        assert result["stage"] == "running"
        assert result["reason"] == "waiting_scan"
        assert len(calls) == 1
        call = calls[0]
        assert call["url"] == lcf.TIANYI_QR_STATE_URL
        data = call["data"]
        assert data["appId"] == "9317140619"
        assert data["clientType"] == "1"
        assert data["cb_SaveName"] == "3"
        assert data["isOauth2"] == "false"
        assert data["state"] == ""
        assert data["returnUrl"] == RETURN_URL
        assert data["paramId"] == "PARAM-ID"
        assert data["uuid"] == QR_UUID
        assert data["encryuuid"] == "ENCRY-UUID"
        assert DATE_RE.match(data["date"])
        assert data["date"] != "2000-01-0100:00:00.000"
        assert data["timeStamp"].isdigit() and data["timeStamp"] != "0"
        headers = call["headers"]
        assert headers["REQID"] == "REQ-VALUE"
        assert headers["lt"] == "LT-VALUE"
        assert headers["user-finger"] == "1234567890"
        assert headers["Referer"] == FINAL_LOGIN_URL

    asyncio.run(scenario())


def test_qr_success_exchanges_session_then_sso_cookie_and_saves(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        post_calls: List[Dict[str, Any]] = []
        get_calls: List[Dict[str, Any]] = []
        verified: List[str] = []

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            post_calls.append({"url": str(url), **kwargs})
            if "qrcodeLoginState.do" in str(url):
                return _FakeResponse(text=json.dumps({"status": 0, "redirectUrl": REDIRECT_URL}))
            if "getSessionForPC.action" in str(url):
                return _FakeResponse(
                    text=json.dumps(
                        {
                            "res_code": 0,
                            "sessionKey": "SK-SECRET",
                            "sessionSecret": "SS-SECRET",
                            "accessToken": "AT-SECRET",
                            "refreshToken": "RT-SECRET",
                            "loginName": "tester",
                        }
                    )
                )
            raise AssertionError(f"unexpected POST {url}")

        def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            get_calls.append({"url": str(url), **kwargs})
            if "/api/portal/ssoLogin.action" in str(url):
                return _FakeResponse(
                    status=302,
                    headers={"Location": lcf.TIANYI_QR_MAIN_URL},
                    jar=client.cookie_jar,
                    cookies={"COOKIE_LOGIN_USER": "COOKIE-SECRET", "JSESSIONID": "JSESSION-SECRET"},
                )
            if str(url) == lcf.TIANYI_QR_MAIN_URL:
                return _FakeResponse(text="<html>main</html>")
            raise AssertionError(f"unexpected GET {url}")

        async def fake_verify(cookie: str) -> tuple[str, str]:
            verified.append(cookie)
            if "COOKIE_LOGIN_USER=COOKIE-SECRET" in cookie:
                return "Tester", ""
            return "", "account_verify_failed"

        client.get = fake_get  # type: ignore[method-assign]
        client.post = fake_post  # type: ignore[method-assign]
        service._verify_cookie_candidate = fake_verify  # type: ignore[method-assign]
        service._qr_login_context = _qr_context(client)
        result = await service.poll_qr_login("sid")

        assert result["stage"] == "completed"
        assert result["user_account"] == "Tester"
        assert result["reason"] == ""
        assert service.store.login.cookie
        assert "COOKIE_LOGIN_USER=COOKIE-SECRET" in service.store.login.cookie
        assert service.store.login.user_account == "Tester"

        assert [call["url"] for call in post_calls] == [
            lcf.TIANYI_QR_STATE_URL,
            lcf.TIANYI_QR_SESSION_URL,
        ]
        session_call = post_calls[1]
        params = session_call["params"]
        assert params["appId"] == "9317140619"
        assert params["clientType"] == "TELEPC"
        assert params["version"] == "7.2.4.0"
        assert params["channelId"] == "web_cloud.189.cn"
        assert params["redirectURL"] == REDIRECT_URL
        assert params["returnType"] == "JSON"
        assert re.fullmatch(r"\d+_\d+", params["rand"])
        assert session_call["headers"]["X-Request-ID"]
        assert session_call["headers"]["X-Request-ID"] != ""

        sso_call = get_calls[0]
        assert sso_call["url"] == lcf.TIANYI_QR_SSO_LOGIN_URL
        assert sso_call["params"]["sessionKey"] == "SK-SECRET"
        assert sso_call["params"]["redirectUrl"] == lcf.TIANYI_QR_MAIN_URL
        assert sso_call["allow_redirects"] is False

        assert verified and "COOKIE_LOGIN_USER=COOKIE-SECRET" in verified[-1]
        diag = result["diagnostics"]
        assert diag["finalize"]["cookie_source"] == "sso_login"
        assert diag["finalize"]["session_exchange"]["ok"] is True
        assert diag["finalize"]["session_exchange"]["has_session_key"] is True
        assert diag["finalize"]["cookie_exchange"]["ok"] is True
        blob = json.dumps(diag, ensure_ascii=False, default=str)
        for secret in ("TICKET-SECRET", "SK-SECRET", "SS-SECRET", "AT-SECRET", "RT-SECRET", "COOKIE-SECRET"):
            assert secret not in blob, f"diagnostics 泄漏敏感值：{secret}"
        assert diag["redirect"]["host"] == "cloud.189.cn"
        assert "ticket" in diag["redirect"]["query_keys"]
        assert client.closed

    asyncio.run(scenario())


def test_qr_success_without_cookie_is_not_saved(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        post_calls: List[Dict[str, Any]] = []
        get_calls: List[Dict[str, Any]] = []

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            post_calls.append({"url": str(url), **kwargs})
            if "qrcodeLoginState.do" in str(url):
                return _FakeResponse(text=json.dumps({"status": 0, "redirectUrl": REDIRECT_URL}))
            if "getSessionForPC.action" in str(url):
                return _FakeResponse(text=json.dumps({"res_code": 0, "sessionKey": "SK-SECRET"}))
            raise AssertionError(f"unexpected POST {url}")

        def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            get_calls.append({"url": str(url), **kwargs})
            return _FakeResponse(
                status=400,
                text=json.dumps(
                    {"errorCode": "InvalidSessionKey", "errorMsg": "cookieUserSession is null or invalid"}
                ),
            )

        client.post = fake_post  # type: ignore[method-assign]
        client.get = fake_get  # type: ignore[method-assign]
        service._qr_login_context = _qr_context(client)
        result = await service.poll_qr_login("sid")

        assert result["stage"] == "failed"
        assert result["reason"] == "qr_cookie_verify_failed"
        assert service.store.login.cookie == ""
        assert service.store.login.user_account == ""
        assert post_calls[1]["params"]["appId"] == "9317140619"
        assert any("ssoLogin.action" in call["url"] for call in get_calls)
        diag = result["diagnostics"]
        assert diag["verify_reason"] == "qr_cookie_exchange_failed"
        assert diag["finalize"]["session_exchange"]["ok"] is True
        assert diag["finalize"]["cookie_exchange"]["error"] == "sso_cookie_not_obtained"
        assert "SK-SECRET" not in json.dumps(diag, ensure_ascii=False, default=str)

    asyncio.run(scenario())


def test_qr_success_falls_back_to_redirect_cookie_when_session_exchange_fails(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        get_calls: List[Dict[str, Any]] = []
        session_params: List[Dict[str, Any]] = []
        verified: List[str] = []

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            if "qrcodeLoginState.do" in str(url):
                return _FakeResponse(text=json.dumps({"status": 0, "redirectUrl": REDIRECT_URL}))
            if "getSessionForPC.action" in str(url):
                session_params.append(dict(kwargs.get("params") or {}))
                return _FakeResponse(
                    status=400,
                    text=json.dumps(
                        {
                            "res_message": "analysis redirectURL abnormal",
                            "res_code": "AnalysisRedirectURLAbnormal",
                        }
                    ),
                )
            raise AssertionError(f"unexpected POST {url}")

        def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            get_calls.append({"url": str(url), **kwargs})
            if str(url) == REDIRECT_URL:
                return _FakeResponse(
                    status=302,
                    headers={"Location": "https://cloud.189.cn/web/main.action"},
                    jar=client.cookie_jar,
                    cookies={"COOKIE_LOGIN_USER": "REDIRECT-COOKIE"},
                )
            return _FakeResponse(text="<html>main</html>")

        async def fake_verify(cookie: str) -> tuple[str, str]:
            verified.append(cookie)
            if "COOKIE_LOGIN_USER=REDIRECT-COOKIE" in cookie:
                return "RedirectUser", ""
            return "", "account_verify_failed"

        client.post = fake_post  # type: ignore[method-assign]
        client.get = fake_get  # type: ignore[method-assign]
        service._verify_cookie_candidate = fake_verify  # type: ignore[method-assign]
        service._qr_login_context = _qr_context(client)
        result = await service.poll_qr_login("sid")

        assert result["stage"] == "completed"
        assert result["user_account"] == "RedirectUser"
        assert "COOKIE_LOGIN_USER=REDIRECT-COOKIE" in service.store.login.cookie
        # 先换票失败，再兜底 GET redirect URL；不会因换票失败就假成功/丢掉旧式 Cookie。
        assert get_calls[0]["url"] == REDIRECT_URL
        diag = result["diagnostics"]
        assert diag["finalize"]["cookie_source"] == "redirect_cookie_jar"
        assert diag["finalize"]["session_exchange"]["status"] == 400
        assert diag["finalize"]["session_exchange"]["res_code"] == "AnalysisRedirectURLAbnormal"
        # 首次带 appId 失败后，会按 OpenList PR 原文（不带 appId）再试一次 getSessionForPC。
        assert len(session_params) == 2
        assert session_params[0]["appId"] == "9317140619"
        assert "appId" not in session_params[1]
        assert session_params[1]["clientType"] == "TELEPC"
        assert diag["finalize"]["session_exchange_no_appid"]["status"] == 400
        assert verified and "REDIRECT-COOKIE" in verified[-1]

    asyncio.run(scenario())


def test_fetch_session_key_fallback_first_profile_is_new_appid(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Dict[str, Any]] = []

    class _TextResp:
        def __init__(self, body: str, status: int = 200) -> None:
            self.status = status
            self._body = body

        async def text(self) -> str:
            return self._body

        async def __aenter__(self) -> "_TextResp":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    class _FakeSession:
        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str, **kwargs: Any) -> _TextResp:
            calls.append({"method": "GET", "url": str(url), **kwargs})
            if "getUserBriefInfo.action" in str(url):
                return _TextResp(json.dumps({"res_code": "0", "sessionKey": ""}))
            if "getSessionForPC.action" in str(url):
                return _TextResp(json.dumps({"res_code": 0, "sessionKey": "SK-NEW"}))
            raise AssertionError(f"unexpected GET {url}")

        def post(self, url: str, **kwargs: Any) -> _TextResp:
            calls.append({"method": "POST", "url": str(url), **kwargs})
            raise AssertionError(f"unexpected POST {url}")

    monkeypatch.setattr(tianyi_client, "_create_session", lambda **kwargs: _FakeSession())
    session_key = asyncio.run(tianyi_client.fetch_session_key("cookie=1", "AT-1"))
    assert session_key == "SK-NEW"
    session_calls = [call for call in calls if "getSessionForPC.action" in call["url"]]
    assert session_calls, "未触发 getSessionForPC 回退"
    first = session_calls[0]
    params = first["params"]
    assert params["appId"] == "9317140619"
    assert params["clientType"] == "TELEPC"
    assert params["version"] == "7.2.4.0"
    assert params["channelId"] == "web_cloud.189.cn"
    assert params["returnType"] == "JSON"
    assert params["accessToken"] == "AT-1"


def test_qr_success_with_unverified_cookie_is_not_saved(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        verified: List[str] = []

        def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
            if "qrcodeLoginState.do" in str(url):
                return _FakeResponse(text=json.dumps({"status": 0, "redirectUrl": REDIRECT_URL}))
            if "getSessionForPC.action" in str(url):
                return _FakeResponse(text=json.dumps({"res_code": 0, "sessionKey": "SK-SECRET"}))
            raise AssertionError(f"unexpected POST {url}")

        def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
            if "/api/portal/ssoLogin.action" in str(url):
                return _FakeResponse(
                    status=302,
                    jar=client.cookie_jar,
                    cookies={"COOKIE_LOGIN_USER": "BAD-COOKIE"},
                )
            return _FakeResponse(text="<html>main</html>")

        async def fake_verify(cookie: str) -> tuple[str, str]:
            verified.append(cookie)
            return "", "account_verify_failed"

        client.post = fake_post  # type: ignore[method-assign]
        client.get = fake_get  # type: ignore[method-assign]
        service._verify_cookie_candidate = fake_verify  # type: ignore[method-assign]
        service._qr_login_context = _qr_context(client)
        result = await service.poll_qr_login("sid")

        assert result["stage"] == "failed"
        assert result["reason"] == "qr_cookie_verify_failed"
        assert result["diagnostics"]["verify_reason"] == "qr_cookie_exchange_failed"
        assert result["diagnostics"]["finalize"]["cookie_verify_reason"] == "account_verify_failed"
        assert service.store.login.cookie == ""
        assert service.store.login.user_account == ""
        assert verified and all("BAD-COOKIE" in item for item in verified)
        assert "BAD-COOKIE" not in json.dumps(result, ensure_ascii=False, default=str)

    asyncio.run(scenario())


def test_get_user_account_uses_portal_user_info_when_brief_info_has_only_session_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[str] = []

    class _Resp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self.status = 200
            self._text = json.dumps(payload, ensure_ascii=False)

        async def text(self) -> str:
            return self._text

        async def __aenter__(self) -> "_Resp":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str, **kwargs: Any) -> _Resp:
            calls.append(str(url))
            if "getUserBriefInfo.action" in str(url):
                return _Resp({"res_code": 0, "sessionKey": "SK-VALID"})
            if "getUserInfoForPortal.action" in str(url):
                return _Resp({"res_code": 0, "loginName": "tester@189.cn", "userExtResp": {"nickName": "Tester"}})
            raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(tianyi_client, "_create_session", lambda **kwargs: _Session())
    assert asyncio.run(tianyi_client.get_user_account("COOKIE_LOGIN_USER=VALID")) == "tester@189.cn"
    assert len(calls) == 2
    assert "getUserBriefInfo.action" in calls[0]
    assert "getUserInfoForPortal.action" in calls[1]


def test_get_user_account_invalid_brief_info_does_not_call_portal_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[str] = []

    class _Resp:
        status = 200
        _text = "{}"

        async def text(self) -> str:
            return self._text

        async def __aenter__(self) -> "_Resp":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str, **kwargs: Any) -> _Resp:
            calls.append(str(url))
            return _Resp()

    monkeypatch.setattr(tianyi_client, "_create_session", lambda **kwargs: _Session())
    assert asyncio.run(tianyi_client.get_user_account("COOKIE_LOGIN_USER=INVALID")) is None
    assert len(calls) == 1
    assert "getUserBriefInfo.action" in calls[0]


# ---------------------------------------------------------------------------
# P1-1 / P1-2 复审回归：瞬态验证不清登录态；finalize/start 有总预算
# ---------------------------------------------------------------------------


def test_get_user_account_portal_5xx_raises_instead_of_none(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []

    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            calls.append(str(url))
            if "getUserBriefInfo.action" in str(url):
                return _FakeResponse(text=json.dumps({"res_code": 0, "sessionKey": "SK-VALID"}))
            if "getUserInfoForPortal.action" in str(url):
                return _FakeResponse(status=503, text="<html>503 Service Unavailable</html>")
            raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(tianyi_client, "_create_session", lambda **kwargs: _Session())
    with pytest.raises(tianyi_client.TianyiApiError):
        asyncio.run(tianyi_client.get_user_account("COOKIE_LOGIN_USER=VALID"))
    assert len(calls) == 2


def test_get_user_account_unknown_portal_fields_raises_instead_of_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            if "getUserBriefInfo.action" in str(url):
                return _FakeResponse(text=json.dumps({"res_code": 0, "sessionKey": "SK-VALID"}))
            return _FakeResponse(text=json.dumps({"res_code": 0, "unknownField": "not-an-account"}))

    monkeypatch.setattr(tianyi_client, "_create_session", lambda **kwargs: _Session())
    with pytest.raises(tianyi_client.TianyiApiError, match="账号字段"):
        asyncio.run(tianyi_client.get_user_account("COOKIE_LOGIN_USER=VALID"))


def test_check_login_state_transient_verify_error_keeps_store_and_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        service.store.set_login("COOKIE_LOGIN_USER=VALID", "Tester")

        async def _portal_timeout(cookie: str) -> str:
            raise tianyi_client.TianyiApiError("portal timeout")

        monkeypatch.setattr(login_flow, "get_user_account", _portal_timeout)
        ok, account, message = await service.check_login_state()
        assert ok is True
        assert account == "Tester"
        assert "暂不可用" in message
        assert service.store.login.cookie == "COOKIE_LOGIN_USER=VALID"
        assert service.store.login.user_account == "Tester"

        import main

        plugin = main.Plugin()
        plugin.tianyi_service = service
        health = await plugin.check_tianyi_login_health({})
        assert health["status"] == "success"
        assert health["data"]["logged_in"] is True
        assert health["data"]["user_account"] == "Tester"
        assert "暂不可用" in health["data"]["message"]
        assert service.store.login.cookie == "COOKIE_LOGIN_USER=VALID"

    asyncio.run(scenario())


def test_check_login_state_explicit_invalid_still_clears_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        service.store.set_login("COOKIE_LOGIN_USER=EXPIRED", "Old")

        async def _invalid(cookie: str) -> None:
            return None

        monkeypatch.setattr(login_flow, "get_user_account", _invalid)
        ok, account, message = await service.check_login_state()
        assert ok is False
        assert account == ""
        assert "失效" in message
        assert service.store.login.cookie == ""
        assert service.store.login.user_account == ""

    asyncio.run(scenario())


def test_finalize_retries_transient_verify_then_succeeds(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        context = _qr_context(client)
        verified: List[str] = []

        async def fake_exchange(client_arg: aiohttp.ClientSession, *, redirect_url: str, include_app_id: bool = True):
            return {"session_key": "SK-RETRY", "diag": {"ok": True}}

        async def fake_cookie(client_arg: aiohttp.ClientSession, *, session_key: str):
            return {"cookie": "COOKIE_LOGIN_USER=RETRY-COOKIE", "diag": {"ok": True}}

        async def fake_verify(cookie: str) -> tuple[str, str]:
            verified.append(cookie)
            if len(verified) == 1:
                return "", "account_verify_exception:portal timeout"
            return "RetriedUser", ""

        service._exchange_qr_redirect_for_session = fake_exchange  # type: ignore[method-assign]
        service._exchange_session_key_for_cookie = fake_cookie  # type: ignore[method-assign]
        service._verify_cookie_candidate = fake_verify  # type: ignore[method-assign]
        try:
            account, cookie, reason = await service._finalize_qr_login_success(
                context=context, redirect_url=REDIRECT_URL
            )
        finally:
            await client.close()

        assert account == "RetriedUser"
        assert "COOKIE_LOGIN_USER=RETRY-COOKIE" in cookie
        assert reason == ""
        assert len(verified) == 2, "瞬态验证失败应重试一次再成功"
        assert context["finalize_diag"]["cookie_source"] == "sso_login"

    asyncio.run(scenario())


def test_finalize_total_budget_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        context = _qr_context(client)

        async def slow_exchange(client_arg: aiohttp.ClientSession, *, redirect_url: str, include_app_id: bool = True):
            await asyncio.sleep(5)
            return {"session_key": "SK", "diag": {"ok": True}}

        service._exchange_qr_redirect_for_session = slow_exchange  # type: ignore[method-assign]
        monkeypatch.setattr(lcf, "QR_LOGIN_FINALIZE_TIMEOUT_SECONDS", 0.05)
        started = time.monotonic()
        try:
            account, cookie, reason = await service._finalize_qr_login_success(
                context=context, redirect_url=REDIRECT_URL
            )
        finally:
            await client.close()
        elapsed = time.monotonic() - started

        assert elapsed < 1.0, f"finalize 超出总预算：{elapsed:.2f}s"
        assert account == "" and cookie == ""
        assert reason == "qr_finalize_timeout"
        assert context["finalize_diag"]["timeout"] is True
        assert context["finalize_diag"]["elapsed_ms"] < 1000

    asyncio.run(scenario())


def test_start_qr_login_budget_times_out_and_cleans_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        captured: Dict[str, Any] = {}

        async def slow_bootstrap(context: Dict[str, Any]) -> Dict[str, Any]:
            captured["client"] = context.get("client")
            await asyncio.sleep(5)
            return {}

        service._bootstrap_qr_login_context = slow_bootstrap  # type: ignore[method-assign]
        monkeypatch.setattr(login_flow, "QR_LOGIN_START_TIMEOUT_SECONDS", 0.05)
        result = await service.start_qr_login()

        assert result["stage"] == "failed"
        assert result["reason"] == "qr_start_timeout"
        assert "超时" in result["message"]
        assert service._qr_login_context is None
        client = captured.get("client")
        assert isinstance(client, aiohttp.ClientSession) and client.closed is True

    asyncio.run(scenario())
