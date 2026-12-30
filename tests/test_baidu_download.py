"""百度网盘下载链路：首页 bdstoken 兜底、重试路径与清理/健康检查。"""

from __future__ import annotations

import asyncio
import json

import pytest

import baidu_client
import baidu_qr


@pytest.fixture(autouse=True)
def _reset_baidu_qr_runtime(monkeypatch):
    """405 冷却/QR 运行态是模块级；每个用例前后清空，避免测试间互相影响。"""
    for name in ("FREEDECK_BAIDU_VERIFY", "FREEDECK_BAIDU_LOGIN_VERIFY", "FREEDECK_BAIDU_HEALTH_DEEP"):
        monkeypatch.delenv(name, raising=False)
    baidu_qr._reset_qr_runtime_state()
    yield
    baidu_qr._reset_qr_runtime_state()


_WAF_FORBIDDEN_HEADERS = {"referer", "origin", "accept-language"}


def _assert_pan_headers_minimal(headers):
    lower = {str(k).strip().lower(): str(v) for k, v in (headers or {}).items()}
    assert not (_WAF_FORBIDDEN_HEADERS & set(lower)), (
        f"pan 请求不应带触发 WAF 的请求头：{sorted(_WAF_FORBIDDEN_HEADERS & set(lower))}"
    )
    assert lower.get("user-agent"), "pan 请求必须保留 User-Agent"


class _Jar:
    def __init__(self, *args, **kwargs):
        self.cookies = {}

    def update_cookies(self, cookies=None, *args, **kwargs):
        for key, value in (cookies or {}).items():
            self.cookies[str(key)] = str(value)


class _Response:
    def __init__(self, *, status=200, body="", payload=None, headers=None, url="https://pan.baidu.com/"):
        self.status = status
        self._body = body
        self._payload = payload
        self.headers = dict(headers or {})
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self, *args, **kwargs):
        return self._body

    async def json(self, *args, **kwargs):
        if self._payload is not None:
            return self._payload
        return json.loads(self._body)

    async def read(self):
        return self._body.encode("utf-8")


class _FakeSession:
    def __init__(self, handler, *args, **kwargs):
        self._handler = handler
        self.headers = dict(kwargs.get("headers") or {})
        self.cookie_jar = kwargs.get("cookie_jar") or _Jar()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def _with_headers(self, kwargs):
        merged = dict(self.headers)
        merged.update(kwargs.get("headers") or {})
        next_kwargs = dict(kwargs)
        next_kwargs["headers"] = merged
        return next_kwargs

    def get(self, url, **kwargs):
        return self._handler("GET", url, self._with_headers(kwargs))

    def post(self, url, **kwargs):
        return self._handler("POST", url, self._with_headers(kwargs))

    def request(self, method, url, **kwargs):
        return self._handler(method, url, self._with_headers(kwargs))


def _install_fake_aiohttp(monkeypatch, handler):
    calls = []

    def _wrapped(method, url, kwargs):
        calls.append({"method": method, "url": url, "kwargs": kwargs})
        return handler(method, url, kwargs)

    monkeypatch.setattr(baidu_client.aiohttp, "ClientSession", lambda *a, **k: _FakeSession(_wrapped, *a, **k))
    monkeypatch.setattr(baidu_client.aiohttp, "CookieJar", _Jar)
    monkeypatch.setattr(baidu_client.aiohttp, "TCPConnector", lambda *a, **k: None)
    monkeypatch.setattr(baidu_client, "_build_ssl_context", lambda: (None, {"mode": "test"}))
    return calls


def test_home_bdstoken_falls_back_to_disk_home_when_disk_main_fails():
    seen = []

    def _handler(method, url, kwargs):
        _assert_pan_headers_minimal(kwargs.get("headers"))
        seen.append(url)
        if url.endswith("/disk/main"):
            return _Response(status=405, body="405 Not Allowed")
        if url.endswith("/disk/home"):
            return _Response(body='<script>var x = {"bdstoken":"tok-home"};</script>')
        raise AssertionError(f"unexpected url {url}")

    calls = []
    session = _FakeSession(lambda m, u, k: (calls.append(u), _handler(m, u, k))[1])
    token = asyncio.run(baidu_client._fetch_bdstoken_from_home_pages(session))
    assert token == "tok-home"
    assert calls == ["https://pan.baidu.com/disk/main", "https://pan.baidu.com/disk/home"]
    assert seen == calls


def test_fetch_download_url_uses_disk_main_bdstoken_when_template_empty(monkeypatch):
    transfer_calls = []
    filemetas_calls = []

    def _handler(method, url, kwargs):
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": []})
        if url.endswith("/disk/main"):
            return _Response(body='<script>window.x = {"bdstoken":"tok-main"};</script>')
        if url.endswith("/disk/home"):
            raise AssertionError("disk/main 已成功，不应再请求 /disk/home")
        if "/api/create" in url:
            return _Response(payload={"errno": 0})
        if "/share/transfer" in url:
            transfer_calls.append(kwargs)
            return _Response(payload={
                "errno": 0,
                "extra": {"list": [{"to": "/FreedeckTmp/Demo.7z", "to_fs_id": 99}]},
            })
        if "/api/filemetas" in url:
            filemetas_calls.append(kwargs)
            return _Response(payload={
                "errno": 0,
                "info": [{"dlink": "http://d.pcs.baidu.com/file/demo"}],
            })
        if url.startswith("http://d.pcs.baidu.com/") or url.startswith("https://d.pcs.baidu.com/"):
            return _Response(status=302, headers={"Location": "https://nd.baidupcs.com/file/demo?x=1"})
        raise AssertionError(f"unexpected {method} {url}")

    calls = _install_fake_aiohttp(monkeypatch, _handler)
    ctx = {
        "provider": "baidu",
        "share_url": "https://pan.baidu.com/s/1demo",
        "share_id": 123,
        "uk": 456,
        "sekey": "se-key",
    }
    result = asyncio.run(
        baidu_client.fetch_baidu_download_url("BDUSS=OK", ctx, "789", file_name="Demo.7z")
    )
    assert result == "https://nd.baidupcs.com/file/demo?x=1"
    assert transfer_calls and transfer_calls[0].get("params", {}).get("bdstoken") == "tok-main"
    assert filemetas_calls
    urls = [item["url"] for item in calls]
    assert urls.index("https://pan.baidu.com/disk/main") < urls.index("https://pan.baidu.com/share/transfer")
    assert not any(url.endswith("/disk/home") for url in urls)
    # 2026-12 根因：pan 请求头只留最小安全集（不得带 Referer/Accept-Language/Origin）。
    for item in calls:
        _assert_pan_headers_minimal(item["kwargs"].get("headers"))


def test_fetch_download_url_retry_uses_cached_transfer_path_without_file_name(monkeypatch):
    filemetas_targets = []

    def _handler(method, url, kwargs):
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": {"bdstoken": "tok"}})
        if "/api/create" in url:
            return _Response(payload={"errno": 0})
        if "/share/transfer" in url:
            # 异步 transfer：有 to_fs_id 但不返回 to（首次建任务时靠 file_name 兜底，
            # 重试路径没有 file_name，必须用 ctx 里持久化的转存路径）。
            return _Response(payload={
                "errno": 0,
                "extra": {"list": [{"to_fs_id": 99}]},
            })
        if "/api/filemetas" in url:
            filemetas_targets.append(kwargs.get("params", {}).get("target"))
            return _Response(payload={
                "errno": 0,
                "info": [{"dlink": "https://d.pcs.baidu.com/file/demo"}],
            })
        if url.startswith("https://d.pcs.baidu.com/"):
            return _Response(status=302, headers={"Location": "https://nd.baidupcs.com/file/demo"})
        raise AssertionError(f"unexpected {method} {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    ctx = {
        "provider": "baidu",
        "share_url": "https://pan.baidu.com/s/1demo",
        "share_id": 123,
        "uk": 456,
        "sekey": "se-key",
        "baidu_transfer_path": "/FreedeckTmp/Demo.7z",
    }
    result = asyncio.run(baidu_client.fetch_baidu_download_url("BDUSS=OK", ctx, "789"))
    assert result == "https://nd.baidupcs.com/file/demo"
    assert filemetas_targets == [json.dumps(["/FreedeckTmp/Demo.7z"], ensure_ascii=False)]
    assert ctx["baidu_transfer_path"] == "/FreedeckTmp/Demo.7z"


def test_delete_uses_home_bdstoken_fallback(monkeypatch):
    posted = []

    def _handler(method, url, kwargs):
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": []})
        if url.endswith("/disk/main"):
            return _Response(body='{"bdstoken":"tok-delete"}')
        if "/api/filemanager" in url:
            posted.append(kwargs)
            return _Response(payload={"errno": 0})
        raise AssertionError(f"unexpected {method} {url}")

    calls = _install_fake_aiohttp(monkeypatch, _handler)
    ok = asyncio.run(
        baidu_client.delete_baidu_home_file(cookie="BDUSS=OK", path="/FreedeckTmp/Demo.7z")
    )
    assert ok is True
    assert posted and posted[0]["params"]["bdstoken"] == "tok-delete"
    assert posted[0]["data"] == {"filelist": json.dumps(["/FreedeckTmp/Demo.7z"], ensure_ascii=False)}
    for item in calls:
        _assert_pan_headers_minimal(item["kwargs"].get("headers"))


def test_health_uses_home_bdstoken_fallback(monkeypatch):
    def _handler(method, url, kwargs):
        if "/rest/2.0/xpan/nas" in url:
            return _Response(payload={"errno": 0, "baidu_name": "tester", "vip_type": 2})
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": []})
        if url.endswith("/disk/main"):
            return _Response(body='{"bdstoken":"tok-health"}')
        if "/api/filemetas" in url:
            return _Response(payload={"errno": 0, "info": []})
        raise AssertionError(f"unexpected {method} {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(
        baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN", deep=True)
    )
    assert result["ok"] is True
    assert result["bdstoken_ok"] is True
    assert result["user"] == "tester"
    token_check = next(c for c in result["checks"] if c["id"] == "bdstoken")
    assert token_check["status"] == "ok"


def test_transfer_security_errno_has_actionable_hint(monkeypatch):
    def _handler(method, url, kwargs):
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": {"bdstoken": "tok"}})
        if "/api/create" in url:
            return _Response(payload={"errno": 0})
        if "/share/transfer" in url:
            return _Response(payload={"errno": -20, "show_msg": "安全验证"})
        raise AssertionError(f"unexpected {method} {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    ctx = {"provider": "baidu", "share_url": "https://pan.baidu.com/s/1demo", "share_id": 1, "uk": 2}
    with pytest.raises(baidu_client.BaiduApiError) as exc_info:
        asyncio.run(baidu_client.fetch_baidu_download_url("BDUSS=OK", ctx, "3", file_name="Demo.7z"))
    message = str(exc_info.value)
    assert "保存到网盘失败" in message
    assert "安全验证" in message
    assert "重新扫码" in message
    assert "errno=-20" in message


def test_filemetas_auth_errno_has_actionable_hint(monkeypatch):
    def _handler(method, url, kwargs):
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": 0, "result": {"bdstoken": "tok"}})
        if "/api/create" in url:
            return _Response(payload={"errno": 0})
        if "/share/transfer" in url:
            return _Response(payload={
                "errno": 0,
                "extra": {"list": [{"to": "/FreedeckTmp/Demo.7z", "to_fs_id": 99}]},
            })
        if "/api/filemetas" in url:
            return _Response(payload={"errno": -6})
        raise AssertionError(f"unexpected {method} {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    ctx = {"provider": "baidu", "share_url": "https://pan.baidu.com/s/1demo", "share_id": 1, "uk": 2}
    with pytest.raises(baidu_client.BaiduApiError) as exc_info:
        asyncio.run(baidu_client.fetch_baidu_download_url("BDUSS=OK", ctx, "3", file_name="Demo.7z"))
    message = str(exc_info.value)
    assert "获取直链失败" in message
    assert "重新扫码" in message
    assert "errno=-6" in message


# ---- 登录健康检查：Cookie 失效 / 风控 / STOKEN 错误分类 ----


def test_health_risk_control_is_classified(monkeypatch):
    calls = []

    def _handler(method, url, kwargs):
        calls.append(url)
        if "/rest/2.0/xpan/nas" in url:
            return _Response(payload={"errno": -20, "show_msg": "安全验证"})
        raise AssertionError(f"uinfo 风控后不应继续请求 {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))

    assert result["ok"] is False
    assert result["stage"] == "risk_control"
    assert "风控" in result["message"] and "安全验证" in result["message"]
    assert len(calls) == 1


def test_health_uinfo_400_errno_minus6_is_login_invalid(monkeypatch):
    def _handler(method, url, kwargs):
        if "/rest/2.0/xpan/nas" in url:
            return _Response(
                status=400,
                body=json.dumps({"errno": -6, "errmsg": "Invalid Bduss"}),
            )
        raise AssertionError(f"uinfo -6 后不应继续请求 {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=BAD; STOKEN=PAN-STOKEN"))

    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert "已失效" in result["message"]
    assert "errno=-6" in result["message"]


def test_health_405_html_is_unavailable_not_login_expired(monkeypatch):
    def _handler(method, url, kwargs):
        if "/rest/2.0/xpan/nas" in url:
            return _Response(status=405, body="<html>405 Not Allowed</html>")
        raise AssertionError(f"405 后不应继续请求 {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))

    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert result.get("transient") is True
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert "登录已失效" not in result["message"]
    assert "限流" in result["message"] and "已保留" in result["message"]
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_health_stoken_invalid_is_distinguished_from_bduss_invalid(monkeypatch):
    def _handler(method, url, kwargs):
        if "/rest/2.0/xpan/nas" in url:
            return _Response(payload={"errno": 0, "baidu_name": "tester", "vip_type": 0})
        if "/api/gettemplatevariable" in url:
            return _Response(payload={"errno": -6, "errmsg": "用户未登录"})
        if url.endswith("/disk/main") or url.endswith("/disk/home"):
            return _Response(status=405, body="405 Not Allowed")
        if "/api/filemetas" in url:
            return _Response(payload={"errno": 0, "info": []})
        raise AssertionError(f"unexpected {method} {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(
        baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PASSPORT-STOKEN", deep=True)
    )

    assert result["ok"] is False
    assert result["stage"] == "stoken_invalid"
    assert "STOKEN" in result["message"] and "errno=-6" in result["message"]
    stoken_check = next(c for c in result["checks"] if c["id"] == "stoken")
    assert stoken_check["status"] == "fail"


def test_health_default_is_shallow_single_uinfo_probe(monkeypatch):
    calls = []

    def _handler(method, url, kwargs):
        calls.append(url)
        if "/rest/2.0/xpan/nas" in url:
            return _Response(payload={"errno": 0, "baidu_name": "tester", "vip_type": 1})
        raise AssertionError(f"默认浅检查不应继续请求 {url}")

    requests_calls = _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))

    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result["user"] == "tester"
    assert result["bdstoken_ok"] is False
    assert result["tmp_folder_ok"] is False
    assert result.get("shallow") is True
    assert [c["id"] for c in result["checks"]] == ["bduss", "stoken", "user"]
    assert len(calls) == 1 and calls[0].endswith("/rest/2.0/xpan/nas")
    assert "未检查 bdstoken" in result["message"]
    _assert_pan_headers_minimal(requests_calls[0]["kwargs"]["headers"])


def test_health_405_cooldown_blocks_followup_requests(monkeypatch):
    calls = []

    def _handler(method, url, kwargs):
        calls.append(url)
        if "/rest/2.0/xpan/nas" in url:
            return _Response(status=405, body="<html>405 Not Allowed</html>")
        raise AssertionError(f"405 后不应继续请求 {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    first = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))
    assert first["stage"] == "unavailable"
    assert first["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert len(calls) == 1
    remaining = baidu_qr._pan_cooldown_remaining()
    assert remaining > 0

    second = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))
    assert second["ok"] is False
    assert second["stage"] == "unavailable"
    assert second.get("transient") is True
    assert second["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert len(calls) == 1, "冷却期内 health 不得再发请求（防雪崩）"
    assert any(c["id"] == "pan_cooldown" for c in second["checks"])


def test_health_cooldown_short_circuits_without_network(monkeypatch):
    def _handler(method, url, kwargs):
        raise AssertionError("冷却期内不应建立/使用 pan 请求")

    _install_fake_aiohttp(monkeypatch, _handler)
    baidu_qr._note_pan_blocked(60)
    result = asyncio.run(baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN"))

    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert result.get("transient") is True
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE


def test_health_deep_template_405_keeps_login_ok_and_stops(monkeypatch):
    calls = []

    def _handler(method, url, kwargs):
        calls.append(url)
        if "/rest/2.0/xpan/nas" in url:
            return _Response(payload={"errno": 0, "baidu_name": "tester", "vip_type": 0})
        if "/api/gettemplatevariable" in url:
            return _Response(status=405, body="<html>405 Not Allowed</html>")
        raise AssertionError(f"template 405 后不应继续请求 {url}")

    _install_fake_aiohttp(monkeypatch, _handler)
    result = asyncio.run(
        baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN", deep=True)
    )

    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result.get("transient") is True
    assert "登录态已保留" in result["message"] and "限流" in result["message"]
    assert result["bdstoken_ok"] is False
    assert len(calls) == 2
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_home_bdstoken_skips_when_pan_cooldown_active():
    """P1-2：405 冷却期 _fetch_bdstoken_from_home_pages 不发任何 pan 首页请求。"""
    calls = []

    class _Session:
        def get(self, *args, **kwargs):
            calls.append(args)
            raise AssertionError("冷却期内不应访问 pan 首页")

    baidu_qr._note_pan_blocked(60)
    token = asyncio.run(baidu_client._fetch_bdstoken_from_home_pages(_Session()))

    assert token == ""
    assert calls == []


def test_home_bdstoken_both_405_records_cooldown():
    calls = []

    class _Resp:
        status = 405

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def text(self):
            return "<html>405 Not Allowed</html>"

    class _Session:
        def get(self, url, **kwargs):
            calls.append(url)
            return _Resp()

    token = asyncio.run(baidu_client._fetch_bdstoken_from_home_pages(_Session()))

    assert token == ""
    assert calls == [
        "https://pan.baidu.com/disk/main",
        "https://pan.baidu.com/disk/home",
    ]
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_share_verify_and_share_list_headers_are_minimal():
    """分享验证/列表请求也不得带 Referer/Origin/Accept-Language（pan WAF 触发头）。"""
    seen = []

    def _handler(method, url, kwargs):
        seen.append(kwargs.get("headers") or {})
        if "/share/verify" in url:
            return _Response(payload={"errno": 0, "randsk": "FAKE-RANDSK"})
        if "/share/list" in url:
            return _Response(payload={"errno": 0, "list": []})
        raise AssertionError(f"unexpected {method} {url}")

    session = _FakeSession(
        _handler,
        headers={"User-Agent": baidu_client._UA, "Accept": "application/json, text/plain, */*"},
    )
    verify = asyncio.run(
        baidu_client._share_verify(
            session, share_url="https://pan.baidu.com/s/1demo", surl="1demo", pwd="1234"
        )
    )
    listing = asyncio.run(
        baidu_client._share_list(
            session, share_url="https://pan.baidu.com/s/1demo", share_id=123, uk=456
        )
    )

    assert verify.get("errno") == 0 and listing.get("errno") == 0
    assert len(seen) == 2
    for headers in seen:
        _assert_pan_headers_minimal(headers)
        assert "x-requested-with" in {str(k).lower() for k in headers}
        assert "referer" not in {str(k).lower() for k in headers}
