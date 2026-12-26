"""百度网盘下载链路：首页 bdstoken 兜底、重试路径与清理/健康检查。"""

from __future__ import annotations

import asyncio
import json

import pytest

import baidu_client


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

    def get(self, url, **kwargs):
        return self._handler("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._handler("POST", url, kwargs)

    def request(self, method, url, **kwargs):
        return self._handler(method, url, kwargs)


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

    _install_fake_aiohttp(monkeypatch, _handler)
    ok = asyncio.run(
        baidu_client.delete_baidu_home_file(cookie="BDUSS=OK", path="/FreedeckTmp/Demo.7z")
    )
    assert ok is True
    assert posted and posted[0]["params"]["bdstoken"] == "tok-delete"
    assert posted[0]["data"] == {"filelist": json.dumps(["/FreedeckTmp/Demo.7z"], ensure_ascii=False)}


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
        baidu_client.check_baidu_web_health("BDUSS=OK; STOKEN=PAN-STOKEN")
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
