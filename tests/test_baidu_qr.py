"""百度二维码轮询响应解析。"""

from __future__ import annotations

import asyncio
import json
import ssl
from types import SimpleNamespace

import aiohttp
import pytest

import baidu_openapi_client as openapi
import baidu_qr
from baidu_qr import parse_qr_poll_payload

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture(autouse=True)
def _reset_baidu_qr_runtime(monkeypatch):
    """clean module runtime (cooldown/gid/last qr_content) between tests."""
    for name in (
        "FREEDECK_BAIDU_VERIFY",
        "FREEDECK_BAIDU_LOGIN_VERIFY",
        "FREEDECK_BAIDU_HEALTH_DEEP",
    ):
        monkeypatch.delenv(name, raising=False)
    baidu_qr._reset_qr_runtime_state()
    yield
    baidu_qr._reset_qr_runtime_state()


def _stub_verify_ok(monkeypatch, *, user="", update=None):
    """complete_login 现会调 verify_pan_login 验活；成功路径单测里 stub 成通过。"""

    async def _verify(cookie, *, stoken_candidates=None, **kwargs):
        cookies = baidu_qr._parse_cookie_map(cookie)
        if update:
            cookies.update(update)
        return {
            "ok": True,
            "stage": "ok",
            "message": "ok",
            "user": user,
            "vip_type": 0,
            "bdstoken_ok": True,
            "stoken_ok": True,
            "list_ok": True,
            "cookie": baidu_qr._join_cookie_map(cookies),
        }

    monkeypatch.setattr(baidu_qr, "verify_pan_login", _verify)


def _capture_warnings(monkeypatch, logger) -> list:
    records = []

    def _fake_warning(message, *args, **kwargs):
        try:
            records.append(str(message) % args if args else str(message))
        except Exception:
            records.append(f"{message} {args}")

    monkeypatch.setattr(logger, "warning", _fake_warning)
    return records


def test_qr_poll_waiting():
    assert parse_qr_poll_payload('{"errno":1}') == {"status": "waiting"}


def test_qr_poll_expired():
    result = parse_qr_poll_payload('{"errno":2,"prompt":"二维码已失效"}')
    assert result["status"] == "expired"
    assert "失效" in result["error"]


def test_qr_poll_scanned():
    payload = {"errno": 0, "channel_v": json.dumps({"status": 1})}
    assert parse_qr_poll_payload(json.dumps(payload))["status"] == "scanned"


def test_qr_poll_confirmed():
    payload = {"errno": 0, "channel_v": json.dumps({"v": "token-123"})}
    result = parse_qr_poll_payload(json.dumps(payload))
    assert result == {"status": "confirmed", "v": "token-123"}


def test_qr_poll_invalid_json():
    assert parse_qr_poll_payload("<html>blocked</html>")["status"] == "error"


# ---- 轮询状态机：过期 vs 临时错误、空响应、超时 ----


def test_qr_poll_unknown_errno_is_error_not_expired():
    result = baidu_qr.parse_qr_poll_payload('{"errno":3,"prompt":"系统繁忙，请稍后再试"}')
    assert result["status"] == "error"
    assert "过期" not in result.get("error", "")


def test_qr_poll_expired_only_for_expiry_markers():
    assert baidu_qr.parse_qr_poll_payload('{"errno":2,"prompt":"二维码已失效"}')["status"] == "expired"
    assert baidu_qr.parse_qr_poll_payload('{"errno":9,"prompt":"二维码已过期"}')["status"] == "expired"


def test_qr_poll_empty_and_error_detail_redacted():
    assert baidu_qr.parse_qr_poll_payload("")["status"] == "error"
    result = baidu_qr.parse_qr_poll_payload("<html>blocked sign=SECRET123&bduss=BDUSSVALUE</html>")
    assert result["status"] == "error"
    assert "SECRET123" not in result["error"]
    assert "BDUSSVALUE" not in result["error"]
    assert "<redacted>" in result["error"]


def test_parse_login_payload_handles_apostrophe_and_jsonp():
    payload = '{"errInfo":{"msg":"it\'s fine"},"data":{"session":{"bduss":"B1","stoken":"S1"}}}'
    data = baidu_qr._parse_login_payload(payload)
    assert data["data"]["session"]["bduss"] == "B1"

    jsonp = 'tangram_guid_1({"errno":0,"data":{"session":{"bduss":"B2"}}})'
    assert baidu_qr._parse_login_payload(jsonp)["data"]["session"]["bduss"] == "B2"


class _FakeResponse:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self._body

    async def read(self):
        return self._body.encode("utf-8")


def _install_fake_session(monkeypatch, *, attempts):
    """attempts: 依次消费的异常或 (status, body)。"""
    state = {"index": 0}
    ssl_flags = []

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            index = state["index"]
            state["index"] += 1
            item = attempts[min(index, len(attempts) - 1)]
            if isinstance(item, BaseException):
                raise item
            return _FakeResponse(*item)

    class _FakeJar:
        def __init__(self, *args, **kwargs):
            pass

        def __iter__(self):
            return iter(())

        def update_cookies(self, *args, **kwargs):
            return None

    def _fake_connector(*args, **kwargs):
        ssl_flags.append(kwargs.get("ssl", "missing"))
        return None

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", _FakeJar)
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", _fake_connector)
    return ssl_flags


def test_request_qr_cert_failure_does_not_downgrade_by_default(monkeypatch):
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    ssl_flags = _install_fake_session(
        monkeypatch,
        attempts=[
            ssl.SSLCertVerificationError("certificate verify failed"),
        ],
    )

    def _fail_urllib(*args, **kwargs):
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fail_urllib)
    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.request_qr())
    assert "获取百度二维码失败" in str(exc_info.value)
    # 默认只在证书校验模式下尝试一次，绝不自动降级为 ssl=False。
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False


def test_request_qr_unverified_retry_only_with_explicit_env(monkeypatch):
    monkeypatch.setenv("FREEDECK_BAIDU_INSECURE_TLS", "1")
    warnings = _capture_warnings(monkeypatch, baidu_qr._LOGGER)
    ssl_flags = _install_fake_session(
        monkeypatch,
        attempts=[
            ssl.SSLCertVerificationError("certificate verify failed"),
            (200, '{"sign":"sign-1","imgurl":"https://passport.baidu.com/qr"}'),
        ],
    )
    result = asyncio.run(baidu_qr.request_qr())
    assert result["sign"] == "sign-1"
    assert ssl_flags[0] is not False
    assert ssl_flags[1] is False
    assert any("FREEDECK_BAIDU_INSECURE_TLS" in record for record in warnings)


def test_urllib_get_text_requires_env_for_insecure_retry(monkeypatch):
    calls = []

    def _fake_fetch(url, params=None, *, timeout=15.0, insecure=False, cookies=None):
        calls.append((bool(insecure), dict(cookies or {})))
        if insecure:
            return "OK", {}
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(baidu_qr, "_urllib_fetch", _fake_fetch)
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    with pytest.raises(ssl.SSLCertVerificationError):
        baidu_qr._urllib_get_text("https://passport.baidu.com/x")
    assert calls == [(False, {})]

    calls.clear()
    monkeypatch.setenv("FREEDECK_BAIDU_INSECURE_TLS", "1")
    assert baidu_qr._urllib_get_text(
        "https://passport.baidu.com/x", cookies={"BAIDUID": "qr-cookie"}
    ) == ("OK", {})
    assert calls == [(False, {"BAIDUID": "qr-cookie"}), (True, {"BAIDUID": "qr-cookie"})]


def test_fetch_qr_image_does_not_downgrade_by_default(monkeypatch):
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    _install_fake_session(monkeypatch, attempts=[ssl.SSLCertVerificationError("certificate verify failed")])
    called = []

    def _fake_urlopen(*args, **kwargs):
        called.append(kwargs.get("context"))
        raise AssertionError("默认不应降级到不校验 TLS 的 urlopen")

    monkeypatch.setattr(baidu_qr.urllib.request, "urlopen", _fake_urlopen)
    assert asyncio.run(baidu_qr.fetch_qr_image("https://passport.baidu.com/qr.png")) == b""
    assert called == []


def test_fetch_qr_image_unverified_fallback_with_explicit_env(monkeypatch):
    monkeypatch.setenv("FREEDECK_BAIDU_INSECURE_TLS", "1")
    _install_fake_session(monkeypatch, attempts=[ssl.SSLCertVerificationError("certificate verify failed")])
    contexts = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return PNG_BYTES

    def _fake_urlopen(request, timeout=0, context=None):
        contexts.append(context)
        return _Resp()

    monkeypatch.setattr(baidu_qr.urllib.request, "urlopen", _fake_urlopen)
    assert asyncio.run(baidu_qr.fetch_qr_image("https://passport.baidu.com/qr.png")) == PNG_BYTES
    assert len(contexts) == 1
    assert contexts[0] is not None
    assert contexts[0].verify_mode == ssl.CERT_NONE


def test_poll_qr_cert_failure_does_not_downgrade_by_default(monkeypatch):
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    ssl_flags = _install_fake_session(
        monkeypatch, attempts=[ssl.SSLCertVerificationError("certificate verify failed")]
    )

    def _fail_urllib(*args, **kwargs):
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fail_urllib)
    result = asyncio.run(baidu_qr.poll_qr("sign-1"))
    assert result["status"] == "error"
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False


def test_request_qr_keeps_cookies_from_urllib_fallback(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[OSError("tls stack broken")])

    def _fake_urllib_get_text(url, params=None, *, timeout=15.0, cookies=None):
        return '{"sign":"sign-2","imgurl":"https://passport.baidu.com/qr"}', {"BAIDUID": "cookie-1"}

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib_get_text)
    result = asyncio.run(baidu_qr.request_qr())
    assert result["cookies"] == {"BAIDUID": "cookie-1"}


def test_poll_qr_connection_timeout_is_transient_then_error(monkeypatch):
    baidu_qr._reset_qr_runtime_state()
    _install_fake_session(monkeypatch, attempts=[aiohttp.ConnectionTimeoutError("passport.baidu.com", 443)])
    result = asyncio.run(baidu_qr.poll_qr("sign-timeout"))
    assert result["status"] == "waiting"
    assert result.get("transient") is True
    for _ in range(3):
        assert asyncio.run(baidu_qr.poll_qr("sign-timeout"))["status"] == "waiting"
    result = asyncio.run(baidu_qr.poll_qr("sign-timeout"))
    assert result["status"] == "error"
    assert "超时" in result["error"]
    baidu_qr._reset_qr_runtime_state()


def test_poll_qr_read_timeout_is_waiting(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[asyncio.TimeoutError()])
    assert asyncio.run(baidu_qr.poll_qr("sign-1")) == {"status": "waiting"}


def test_poll_qr_falls_back_to_urllib_without_tls_error(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[OSError("aiohttp unavailable")])
    seen_cookies = []

    def _fake_urllib_get_text(url, params=None, *, timeout=15.0, cookies=None):
        seen_cookies.append(dict(cookies or {}))
        return '{"errno":0,"channel_v":"{\\"v\\":\\"v-token\\"}"}', {}

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib_get_text)
    result = asyncio.run(baidu_qr.poll_qr("sign-1", cookies={"BAIDUID": "qr-cookie"}))
    assert result == {"status": "confirmed", "v": "v-token"}
    assert seen_cookies == [{"BAIDUID": "qr-cookie"}]


def test_complete_login_falls_back_to_urllib(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[OSError("tls stack broken")])
    _stub_verify_ok(monkeypatch)
    seen_cookies = []

    async def _auth_hop_returns_pan_stoken(bduss, cookies=None):
        # P1-1 后 session.stoken 的裸值不再采信；由 auth hop 返回网盘 STOKEN。
        return {"STOKEN": "STOKEN-1"}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _auth_hop_returns_pan_stoken)

    def _fake_urllib_get_text(url, params=None, *, timeout=15.0, cookies=None):
        assert params["bduss"] == "v-token"
        seen_cookies.append(dict(cookies or {}))
        return (
            '{"data":{"session":{"bduss":"BDUSS-1","stoken":"STOKEN-1"},"user":{"displayName":"tester"}}}',
            {},
        )

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib_get_text)
    result = asyncio.run(baidu_qr.complete_login("v-token", cookies={"BAIDUID": "qr-cookie"}))
    assert result["cookie"] == "BDUSS=BDUSS-1; STOKEN=STOKEN-1; BAIDUID=qr-cookie"
    assert result["user_account"] == "tester"
    assert seen_cookies == [{"BAIDUID": "qr-cookie"}]


def test_complete_login_urllib_fallback_also_fetches_pan_stoken(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[OSError("aiohttp unavailable")])
    _stub_verify_ok(monkeypatch)
    calls = []

    def _fake_urllib_get_text(url, params=None, *, timeout=15.0, cookies=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {}), "cookies": dict(cookies or {})})
        if "qrbdusslogin" in url:
            return '{"data":{"session":{"bduss":"BDUSS-1"}}}', {}
        if "/v3/login/api/auth/" in url:
            return "text", {"STOKEN": "PAN-STOKEN-1", "PTOKEN": "PAN-PTOKEN-1", "PASSID": "drop-me"}
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib_get_text)
    result = asyncio.run(baidu_qr.complete_login("v-token", cookies={"BAIDUID": "qr-cookie"}))
    assert "STOKEN=PAN-STOKEN-1" in result["cookie"]
    assert "PTOKEN=PAN-PTOKEN-1" in result["cookie"]
    assert "PASSID" not in result["cookie"]
    auth_calls = [call for call in calls if "/v3/login/api/auth/" in call["url"]]
    assert auth_calls and auth_calls[0]["cookies"]["BDUSS"] == "BDUSS-1"
    assert auth_calls[0]["cookies"]["BAIDUID"] == "qr-cookie"


def test_complete_login_error_detail_redacted(monkeypatch):
    _install_fake_session(
        monkeypatch,
        attempts=[(500, "error bduss=SECRET-V&stoken=SECRET-S")],
    )

    def _fail_urllib(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fail_urllib)
    try:
        asyncio.run(baidu_qr.complete_login("v-token"))
    except baidu_qr.BaiduQrError as exc:
        assert "SECRET-V" not in str(exc)
        assert "<redacted>" in str(exc)
    else:
        raise AssertionError("HTTP 500 must raise BaiduQrError")


# ---- 百度 OpenAPI 诊断/secret 脱敏（同属百度登录链路） ----


def test_openapi_mask_secret_does_not_leak_short_secrets():
    assert openapi._mask_secret("") == ""
    assert openapi._mask_secret("abcd1234") == "<redacted>"
    masked = openapi._mask_secret("abcdefghijklmnop")  # 16 位
    assert masked.startswith("ab") and masked.endswith("op") and "cdefghijklmn" not in masked
    assert openapi._mask_secret("tok-1234567890abcdef") == "tok-…cdef"


def test_openapi_diagnostics_sanitizes_nested_tokens_and_urls():
    error = openapi.BaiduOpenApiError(
        "请求 https://pan.baidu.com/rest?access_token=SECRET-TOKEN-VALUE 失败",
        diagnostics={
            "url": "https://pan.baidu.com/rest?access_token=SECRET-TOKEN-VALUE",
            "params": {"access_token": "SECRET-TOKEN-VALUE", "method": "list"},
            "response": {"session_secret": "SECRET-SESSION", "ok": 1},
            "headers": [{"Authorization": "Bearer SECRET-BEARER"}],
        },
    )
    text = str(error)
    assert "SECRET-TOKEN-VALUE" not in text
    assert "<redacted>" in text

    dumped = str(error.diagnostics)
    for secret in ("SECRET-TOKEN-VALUE", "SECRET-SESSION", "SECRET-BEARER"):
        assert secret not in dumped
    assert error.diagnostics["params"]["method"] == "list"


def test_openapi_error_message_redacts_cookie_and_device_code():
    error = openapi.BaiduOpenApiError(
        "legacy 失败：cookie=BDUSS%3DSECRET&device_code=DEVCODE1234567890&randsk=RANDSK"
    )
    message = str(error)
    for secret in ("SECRET", "DEVCODE1234567890", "RANDSK"):
        assert secret not in message


def test_qr_poll_scanned_with_token_is_confirmed():
    # 2026-12 jaynoz 实测：status=1 也可能直接带确认票据 v，必须立即兑换，不能停在 scanned。
    payload = {"errno": 0, "channel_v": json.dumps({"status": 1, "v": "temporary-token"})}
    assert parse_qr_poll_payload(json.dumps(payload)) == {
        "status": "confirmed",
        "v": "temporary-token",
    }


def test_qr_poll_confirmed_status_zero():
    payload = {"errno": 0, "channel_v": json.dumps({"status": 0, "v": "confirmed-token"})}
    result = parse_qr_poll_payload(json.dumps(payload))
    assert result == {"status": "confirmed", "v": "confirmed-token"}


# ---- 现网 qrbdusslogin 响应：单引号 'data' 键 / 真实过期提示 ----

# 实测 qrbdusslogin 返回的响应结构（用无效 v 复现；已截短敏感字段值）：
# 顶层 errInfo/code/message 是双引号，但 data 键是单引号，因此不是严格 JSON。
_REAL_QR_LOGIN_EXPIRED = """{"errInfo":{ "no": "310005", "msg":"验证信息已过期，请重新验证" }, "code": "310005", "message": "验证信息已过期，请重新验证", 'data': { "u": "", "userName": "", "session": { "bduss": "", "ptoken": "", "stoken": "" }, "user": { "username": "", "displayName": "" } }, "traceid": ""}"""

_REAL_QR_LOGIN_SUCCESS = """{"errInfo":{ "no": "0", "msg":"" }, "code": "0", "message": "", 'data': { "session": { "bduss": "BDUSS-1", "stoken": "STOKEN-1", "ptoken": "PTOKEN-1" }, "user": { "displayName": "tester" } }, "traceid": ""}"""


def test_parse_login_payload_handles_real_single_quoted_data_key():
    expired = baidu_qr._parse_login_payload(_REAL_QR_LOGIN_EXPIRED)
    assert expired["errInfo"]["msg"] == "验证信息已过期，请重新验证"
    assert expired["message"] == "验证信息已过期，请重新验证"
    assert isinstance(expired["data"], dict)
    assert expired["data"]["session"]["bduss"] == ""

    success = baidu_qr._parse_login_payload(_REAL_QR_LOGIN_SUCCESS)
    assert success["data"]["session"] == {
        "bduss": "BDUSS-1",
        "stoken": "STOKEN-1",
        "ptoken": "PTOKEN-1",
    }
    assert success["data"]["user"]["displayName"] == "tester"


def test_parse_login_payload_handles_relaxed_js_keys_and_apostrophe():
    payload = "{errInfo:{msg:\"it's fine\",}, data:{session:{bduss:'B3',},},}"
    data = baidu_qr._parse_login_payload(payload)
    assert data["errInfo"]["msg"] == "it's fine"
    assert data["data"]["session"]["bduss"] == "B3"


def test_parse_login_payload_skips_prefix_arrays_and_balanced_string_braces():
    payload = (
        'var x = []; var y = [1, 2, {"pad": true}]; '
        'cb({"errInfo":{"msg":"a } brace"}, "data":{"session":{"bduss":"B4"}}, "traceid":""});'
    )
    data = baidu_qr._parse_login_payload(payload)
    assert data["data"]["session"]["bduss"] == "B4"
    assert data["errInfo"]["msg"] == "a } brace"
    assert "pad" not in data


def test_complete_login_reports_real_expired_message(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[(200, _REAL_QR_LOGIN_EXPIRED)])
    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("v-token"))
    assert "验证信息已过期" in str(exc_info.value)
    assert "errno=" not in str(exc_info.value) or "310005" in str(exc_info.value)


def test_complete_login_parses_single_quoted_success_branch(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[(200, _REAL_QR_LOGIN_SUCCESS)])
    _stub_verify_ok(monkeypatch)

    async def _auth_hop_returns_pan_stoken(bduss, cookies=None):
        # P1-1：session.stoken 的裸值不采信，必须由 auth hop 下发网盘 STOKEN。
        return {"STOKEN": "STOKEN-1"}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _auth_hop_returns_pan_stoken)
    result = asyncio.run(baidu_qr.complete_login("v-token"))
    assert result["cookie"] == "BDUSS=BDUSS-1; STOKEN=STOKEN-1; PTOKEN=PTOKEN-1"
    assert result["BDUSS"] == "BDUSS-1"
    assert result["user_account"] == "tester"


def _install_login_cookie_session(
    monkeypatch,
    *,
    body: str,
    login_cookies: dict,
    pan_cookies: dict,
):
    """模拟 qrbdusslogin 的 CookieJar：filter_cookies(pan) 与全量 Cookie 不同。"""
    captured = {"seeds": [], "pan_filter_calls": 0}

    class _Jar:
        def __init__(self, *args, **kwargs):
            self._cookies = {}

        def update_cookies(self, cookies=None, *args, **kwargs):
            for key, value in (cookies or {}).items():
                self._cookies[str(key)] = str(value)

        def __iter__(self):
            return iter(SimpleNamespace(key=k, value=v) for k, v in self._cookies.items())

        def filter_cookies(self, url):
            captured["pan_filter_calls"] += 1
            return {k: SimpleNamespace(value=v) for k, v in pan_cookies.items()}

    class _FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def text(self):
            return body

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            self._jar = kwargs.get("cookie_jar")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            if self._jar is not None:
                for key, value in login_cookies.items():
                    self._jar.update_cookies({key: value})
            return _FakeResponse()

    def _fake_connector(*args, **kwargs):
        return None

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", _Jar)
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", _fake_connector)
    return captured


def test_complete_login_uses_pan_scoped_cookie_and_auth_hop_for_stoken(monkeypatch):
    _stub_verify_ok(monkeypatch)
    login_cookies = {
        "BDUSS": "BDUSS-1",
        "STOKEN": "PASSPORT-STOKEN",
        "PASSID": "passport-only",
        "BAIDUID": "new-baidu",
    }
    pan_cookies = {"BDUSS": "BDUSS-1", "BAIDUID": "new-baidu"}
    captured = _install_login_cookie_session(
        monkeypatch,
        body='{"data":{"session":{"bduss":"BDUSS-1"}}}',
        login_cookies=login_cookies,
        pan_cookies=pan_cookies,
    )
    auth_calls = []

    async def _fake_pan_stoken(bduss, cookies=None):
        auth_calls.append({"bduss": bduss, "cookies": dict(cookies or {})})
        return {"STOKEN": "PAN-STOKEN", "PTOKEN": "PAN-PTOKEN", "BAIDUID": "newest-baidu"}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _fake_pan_stoken)
    result = asyncio.run(
        baidu_qr.complete_login("v-token", cookies={"BAIDUID": "old-baidu", "BAIDUID_BFESS": "old-bfess"})
    )
    # passport 域的 STOKEN 不能直接拿来拼 pan 的 Cookie Header，必须走 auth hop。
    assert auth_calls, "passport-only STOKEN 时仍应执行 auth hop"
    assert "STOKEN" not in auth_calls[0]["cookies"]
    assert auth_calls[0]["cookies"]["BDUSS"] == "BDUSS-1"
    assert auth_calls[0]["cookies"]["BAIDUID"] == "new-baidu"
    cookie = result["cookie"]
    assert "STOKEN=PAN-STOKEN" in cookie
    assert "PTOKEN=PAN-PTOKEN" in cookie
    assert "PASSPORT-STOKEN" not in cookie
    # 登录响应里更新的 BAIDUID 优先于 getqrcode 的旧值；auth hop 的最新值优先。
    assert "BAIDUID=newest-baidu" in cookie
    assert "old-baidu" not in cookie


def test_complete_login_prefers_auth_hop_pan_stoken_over_session_stoken(monkeypatch):
    _stub_verify_ok(monkeypatch)
    captured = _install_login_cookie_session(
        monkeypatch,
        body='{"data":{"session":{"bduss":"BDUSS-1","stoken":"SESSION-STOKEN","ptoken":"SESSION-PTOKEN"}}}',
        login_cookies={"BDUSS": "BDUSS-1", "STOKEN": "SESSION-STOKEN"},
        pan_cookies={"BDUSS": "BDUSS-1"},
    )
    auth_calls = []

    async def _fake_pan_stoken(bduss, cookies=None):
        auth_calls.append({"bduss": bduss, "cookies": dict(cookies or {})})
        return {"STOKEN": "PAN-STOKEN", "PTOKEN": "PAN-PTOKEN"}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _fake_pan_stoken)
    result = asyncio.run(baidu_qr.complete_login("v-token", cookies={"BAIDUID": "qr-cookie"}))
    assert auth_calls, "即使 session.stoken 非空也应走 auth hop 确认 pan 域 STOKEN"
    assert auth_calls[0]["bduss"] == "BDUSS-1"
    cookie = result["cookie"]
    assert "STOKEN=PAN-STOKEN" in cookie
    assert "PTOKEN=PAN-PTOKEN" in cookie
    assert "SESSION-STOKEN" not in cookie
    assert "SESSION-PTOKEN" not in cookie


def test_fetch_pan_stoken_urllib_fallback_keeps_seed_cookies(monkeypatch):
    _install_fake_session(monkeypatch, attempts=[OSError("aiohttp unavailable")])
    seen = []

    def _fake_urllib(url, params=None, *, timeout=15.0, cookies=None, **kwargs):
        seen.append({"url": url, "params": dict(params or {}), "cookies": dict(cookies or {})})
        return "text", {"STOKEN": "PAN-S", "PTOKEN": "PAN-P", "PASSID": "should-drop"}

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib)
    result = asyncio.run(
        baidu_qr._fetch_pan_stoken("BDUSS-1", {"BAIDUID": "qr-cookie"})
    )
    assert result == {"STOKEN": "PAN-S", "PTOKEN": "PAN-P"}
    assert seen and seen[0]["cookies"] == {"BAIDUID": "qr-cookie", "BDUSS": "BDUSS-1"}
    assert seen[0]["url"].endswith("/v3/login/api/auth/")
    assert seen[0]["params"]["return_type"] == "5"


def test_urllib_fetch_sends_seed_cookie_header(monkeypatch):
    captured = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"errno":1}'

    class _Opener:
        def open(self, request, timeout=0):
            captured["request"] = request
            return _Response()

    monkeypatch.setattr(baidu_qr, "_ssl_context", lambda: None)
    monkeypatch.setattr(baidu_qr, "_build_urllib_opener", lambda context, jar: _Opener())
    text, cookies = baidu_qr._urllib_fetch(
        "https://passport.baidu.com/channel/unicast",
        {"channel_id": "s"},
        cookies={"BAIDUID": "qr-cookie"},
    )
    assert text == '{"errno":1}'
    assert cookies == {}
    assert captured["request"].get_header("Cookie") == "BAIDUID=qr-cookie"
    # 2026-12：百度扫码链路统一 pan Referer（tvbox/jaynoz 实现）。
    assert captured["request"].get_header("Referer") == "https://pan.baidu.com/"
