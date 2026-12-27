"""天翼直链错误分类 / 签名请求 / accessToken 提取的离线回归。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import pytest

import tianyi_client as tc


class _Resp:
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self.body

    async def json(self, content_type=None):
        return json.loads(self.body)


class _Session:
    def __init__(self, resp: _Resp, calls: list):
        self.resp = resp
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, headers=None, allow_redirects=False):
        self.calls.append({"url": url, "headers": dict(headers or {}), "allow_redirects": allow_redirects})
        return self.resp


def _patch(monkeypatch, status: int, body: str):
    calls = []
    resp = _Resp(status, body)
    monkeypatch.setattr(tc, "_create_session", lambda **kwargs: _Session(resp, calls))
    return calls


def test_fetch_download_url_http400_invalid_session_is_login_expired(monkeypatch):
    calls = _patch(
        monkeypatch,
        400,
        '{"errorCode":"InvalidSessionKey","errorMsg":"check ip error - curIp=x, cookiesIp=y"}',
    )
    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.fetch_download_url("cookie=1", "AT", "SID", "FID"))
    err = excinfo.value
    assert "登录状态可能已失效" in str(err)
    assert err.diagnostics["status"] == 400
    assert "InvalidSessionKey" in err.diagnostics["body_preview"]
    assert calls[0]["allow_redirects"] is False


def test_fetch_download_url_http400_legacy_text_is_login_expired(monkeypatch):
    _patch(monkeypatch, 400, "the response status is not successful.status=400")
    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.fetch_download_url("cookie=1", "AT", "SID", "FID"))
    assert "登录状态可能已失效" in str(excinfo.value)


def test_fetch_download_url_http200_business_error_is_classified(monkeypatch):
    _patch(
        monkeypatch,
        200,
        '{"res_code":"InvalidSessionKey","res_message":"sessionKey=null, invalid sessionKey"}',
    )
    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.fetch_download_url("cookie=1", "AT", "SID", "FID"))
    assert "登录状态可能已失效" in str(excinfo.value)


def test_fetch_download_url_other_business_error_keeps_detail(monkeypatch):
    _patch(monkeypatch, 200, '{"res_code":"FileNotFound","res_message":"file not found"}')
    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.fetch_download_url("cookie=1", "AT", "SID", "FID"))
    message = str(excinfo.value)
    assert "未获取到可用直链" in message
    assert "FileNotFound" in message


def test_fetch_download_url_signature_and_query_match_web_protocol(monkeypatch):
    calls = _patch(monkeypatch, 200, '{"res_code":0,"fileDownloadUrl":"https://cdn.example/f.bin"}')
    url = asyncio.run(tc.fetch_download_url("cookie=1", "ACCESS-TOKEN", "SHARE1", "FILE1"))
    assert url == "https://cdn.example/f.bin"

    call = calls[0]
    query = parse_qs(urlparse(call["url"]).query)
    assert query == {"fileId": ["FILE1"], "dt": ["1"], "shareId": ["SHARE1"]}
    headers = call["headers"]
    assert headers["Accesstoken"] == "ACCESS-TOKEN"
    assert headers["Sign-Type"] == "1"
    timestamp = headers["Timestamp"]
    source = f"AccessToken=ACCESS-TOKEN&Timestamp={timestamp}&dt=1&fileId=FILE1&shareId=SHARE1"
    assert headers["Signature"] == hashlib.md5(source.encode("utf-8")).hexdigest()


def test_extract_access_token_handles_query_and_fragment():
    assert tc._extract_access_token("https://x/y?accessToken=abc&next=1") == "abc"
    assert tc._extract_access_token("https://x/y#accessToken=def") == "def"
    assert tc._extract_access_token("https://x/y?foo=1") == ""


def test_is_login_rejected_error_recognizes_json_session_errors():
    assert tc.is_login_rejected_error('{"errorCode":"InvalidSessionKey","errorMsg":"check ip error"}')
    assert tc.is_login_rejected_error('{"res_message":"invalid sessionKey"}')
    assert tc.is_login_rejected_error('{"res_message":"invalid accessToken"}')
    assert not tc.is_login_rejected_error('{"res_code":"FileNotFound","res_message":"file not found"}')


class _TokenResp(_Resp):
    def __init__(self, status: int, body: str = "", *, url: str = "", location: str = ""):
        super().__init__(status, body)
        self.url = url or "https://api.cloud.189.cn/open/oauth2/ssoH5.action"
        self.headers = {"Location": location} if location else {}


class _TokenSession:
    def __init__(self, responses, calls):
        self.responses = list(responses)
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, headers=None, allow_redirects=False):
        self.calls.append({"url": url, "headers": dict(headers or {}), "allow_redirects": allow_redirects})
        return self.responses.pop(0)


def test_fetch_access_token_follows_redirect_location_token(monkeypatch):
    calls = []
    responses = [
        _TokenResp(
            302,
            location="https://cloud.189.cn/api/portal/callback?accessToken=TOK123&x=1",
        )
    ]
    monkeypatch.setattr(tc, "_create_session", lambda **kwargs: _TokenSession(responses, calls))
    assert asyncio.run(tc.fetch_access_token("cookie=1")) == "TOK123"
    assert len(calls) == 1
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["headers"]["Cookie"] == "cookie=1"
    assert calls[0]["headers"]["Referer"] == "https://cloud.189.cn/"


def test_fetch_access_token_login_page_has_no_token_fails_clearly(monkeypatch):
    calls = []
    responses = [
        _TokenResp(302, location="https://open.e.189.cn/api/logbox/separate/wap/index.html?appId=cloud"),
        _TokenResp(200, "<html>login</html>", url="https://open.e.189.cn/api/logbox/separate/wap/index.html?appId=cloud"),
    ]
    monkeypatch.setattr(tc, "_create_session", lambda **kwargs: _TokenSession(responses, calls))
    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.fetch_access_token("cookie=1"))
    assert "获取 accessToken 失败" in str(excinfo.value)
    assert len(calls) == 2
