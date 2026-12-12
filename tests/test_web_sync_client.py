"""freedeckCY Web 云存档客户端离线单测。

被测模块：``py_modules/web_sync_client.py``。所有 HTTP 交互都由假 aiohttp
对象接管，**不联网**；服务端契约（账号登录/Bearer、Save Vault 上传/列表/
下载/删除、错误 JSON 形状、game_id/save_id 白名单、64MB 上限）按 Web
1.64.0 的 ``app.py`` 实现对齐。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import web_sync_client
from web_sync_client import WebSyncClient, WebSyncError

BASE = web_sync_client.DEFAULT_BASE_URL


# ---------------------------------------------------------------------------
# 假 aiohttp / 假 HTTP 响应
# ---------------------------------------------------------------------------


class _FakeContent:
    """假响应体：支持 aiohttp 风格的 ``iter_chunked``（分块下载）。"""

    def __init__(self, chunks=None) -> None:
        self.chunks = list(chunks or [])
        self.chunk_sizes = []

    async def iter_chunked(self, size):
        self.chunk_sizes.append(size)
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        *,
        status=200,
        payload=None,
        chunks=None,
        headers=None,
        json_error=None,
    ) -> None:
        self.status = status
        self.payload = payload
        self.headers = dict(headers or {})
        self.json_error = json_error
        self.content = _FakeContent(chunks if chunks is not None else [])

    async def json(self, content_type=None):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class _FakeRequestContext:
    def __init__(self, response) -> None:
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeFormField:
    def __init__(self, name, value, filename=None, content_type=None) -> None:
        self.name = name
        # 真实 aiohttp 在发送时读文件对象；这里在读时立即抓取内容供断言。
        self.data = value.read() if hasattr(value, "read") else value
        self.filename = filename
        self.content_type = content_type


class _FakeFormData:
    def __init__(self) -> None:
        self.fields = []

    def add_field(self, name, value, *, filename=None, content_type=None):
        self.fields.append(_FakeFormField(name, value, filename=filename, content_type=content_type))


class _FakeSession:
    def __init__(self, fake, kwargs) -> None:
        self._fake = fake
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def request(self, method, url, **kwargs):
        self._fake.calls.append({"method": method, "url": url, "session_kwargs": self.kwargs, **kwargs})
        if not self._fake.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        item = self._fake.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeRequestContext(item)


class _FakeAiohttp:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls = []
        self.sessions = []

    def ClientTimeout(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def FormData(self):
        return _FakeFormData()

    def ClientSession(self, **kwargs):
        self.sessions.append(kwargs)
        return _FakeSession(self, kwargs)


def _install(monkeypatch, *responses) -> _FakeAiohttp:
    """把模块级 aiohttp 换成假实现，返回可断言的假对象。"""
    fake = _FakeAiohttp(*responses)
    monkeypatch.setattr(web_sync_client, "aiohttp", fake)
    return fake


def _json_response(payload, status=200) -> _FakeResponse:
    return _FakeResponse(status=status, payload=payload)


def _zip_bytes(payload: bytes = b"save-data") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("save.dat", payload)
    return buffer.getvalue()


@pytest.fixture()
def client() -> WebSyncClient:
    return WebSyncClient()


# ---------------------------------------------------------------------------
# 错误类型 / 构造 / 纯函数校验
# ---------------------------------------------------------------------------


def test_error_type_contract():
    exc = WebSyncError("boom", status=413, code=web_sync_client.CODE_TOO_LARGE)
    assert isinstance(exc, RuntimeError)
    assert exc.message == "boom"
    assert str(exc) == "boom"
    assert exc.status == 413
    assert exc.code == "too_large"

    # 空 message 兜底、默认 code/status
    fallback = WebSyncError("")
    assert fallback.message
    assert fallback.status == 0
    assert fallback.code == web_sync_client.CODE_HTTP_ERROR

    assert WebSyncError("x", status=-3).status == 0


def test_constructor_normalizes_and_validates():
    instance = WebSyncClient(
        base_url="http://127.0.0.1:9/",
        device_name="  Steam   Deck  ",
        timeout=5,
    )
    assert instance.base_url == "http://127.0.0.1:9"
    assert instance.device_name == "Steam Deck"
    assert instance.timeout == 5.0
    assert instance.logged_in is False
    assert instance.token == ""
    assert instance.username == ""
    assert instance.user_id == ""
    assert instance.expires_at == 0
    assert "token" not in repr(instance)

    for bad in ("", "ftp://host", "http://", "not-a-url", "http://host:8088/?a=1"):
        with pytest.raises(WebSyncError) as ctx:
            WebSyncClient(base_url=bad)
        assert ctx.value.code == web_sync_client.CODE_INVALID_BASE_URL

    for bad_timeout in (0, -1, "abc", float("inf")):
        with pytest.raises(WebSyncError) as ctx:
            WebSyncClient(timeout=bad_timeout)
        assert ctx.value.code == web_sync_client.CODE_INVALID_ARGUMENT


def test_defaults_and_api_paths():
    assert web_sync_client.DEFAULT_BASE_URL.startswith(("http://", "https://"))
    assert "171.215.30.40" not in Path(web_sync_client.__file__).read_text(encoding="utf-8")
    assert web_sync_client.DEFAULT_TIMEOUT == 30
    assert web_sync_client.DEFAULT_DEVICE_NAME
    assert web_sync_client.MAX_SAVE_BYTES == 64 * 1024 * 1024
    assert web_sync_client.DOWNLOAD_CHUNK_BYTES > 0
    assert web_sync_client.GAME_ID_PATTERN.pattern == r"^[A-Za-z0-9._-]{1,64}$"
    assert web_sync_client.SAVE_ID_PATTERN.pattern == r"^[A-Za-z0-9_-]{8,64}$"
    assert web_sync_client.LOGIN_PATH == "/api/account/login"
    assert web_sync_client.ACCOUNT_ME_PATH == "/api/account/me"
    assert web_sync_client.SAVE_VAULT_LIST_PATH == "/api/save-vault/list"
    assert web_sync_client.SAVE_VAULT_UPLOAD_PATH == "/api/save-vault/upload"


@pytest.mark.parametrize(
    "value",
    ["../evil", "..", ".", "a/b", "a\\b", "g" * 65, "g" * 200, "evil\x00id", "a b", "中文"],
)
def test_normalize_game_id_rejects(value):
    with pytest.raises(WebSyncError) as ctx:
        web_sync_client._normalize_game_id(value)
    assert ctx.value.code == web_sync_client.CODE_INVALID_GAME_ID
    assert ctx.value.status == 0


@pytest.mark.parametrize("value", ["g", "game-1", "A.b_c-9", "g" * 64])
def test_normalize_game_id_accepts(value):
    assert web_sync_client._normalize_game_id(value) == value
    assert web_sync_client._normalize_game_id(f"  {value}  ") == value


@pytest.mark.parametrize(
    "value",
    ["", "short", "..", "../../etc/passwd", "a" * 65, "a b", "a/b", "save.abc123", "\x00abcdefgh"],
)
def test_normalize_save_id_rejects(value):
    with pytest.raises(WebSyncError) as ctx:
        web_sync_client._normalize_save_id(value)
    assert ctx.value.code == web_sync_client.CODE_INVALID_SAVE_ID


@pytest.mark.parametrize("value", ["save-abc123", "abcdefgh", "abc_DEF-123", "x" * 64])
def test_normalize_save_id_accepts(value):
    assert web_sync_client._normalize_save_id(value) == value


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../evil.zip", "evil.zip"),
        ("C:\\Users\\deck\\save.zip", "save.zip"),
        ("/tmp/save.zip", "save.zip"),
        ("..", "save.zip"),
        ("", "save.zip"),
        ("bad name(1).zip", "bad_name_1_.zip"),
    ],
)
def test_safe_upload_filename(raw, expected):
    assert web_sync_client._safe_upload_filename(raw) == expected
    assert expected != "" and "/" not in expected and "\\" not in expected


def test_safe_upload_filename_truncates():
    name = web_sync_client._safe_upload_filename("a" * 200 + ".zip")
    assert len(name) == web_sync_client.MAX_UPLOAD_FILENAME_LENGTH
    assert name.endswith(".zip")


# ---------------------------------------------------------------------------
# 登录 / 会话
# ---------------------------------------------------------------------------


def test_login_success_saves_session(monkeypatch):
    payload = {"ok": True, "token": "tok-abc", "username": "alice", "expires_at": 4102444800}
    fake = _install(monkeypatch, _json_response(payload))
    instance = WebSyncClient()

    result = asyncio.run(instance.login("  alice  ", "pw-secret"))

    assert result == payload
    assert instance.token == "tok-abc"
    assert instance.username == "alice"
    assert instance.expires_at == 4102444800
    assert instance.logged_in is True
    assert "tok-abc" not in repr(instance)

    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{BASE}/api/account/login"
    assert call["json"] == {"username": "alice", "password": "pw-secret"}
    assert "Authorization" not in call["headers"]
    assert "data" not in call
    assert fake.sessions[0]["timeout"].total == web_sync_client.DEFAULT_TIMEOUT


def test_login_failure_maps_auth_failure_and_keeps_old_session(monkeypatch):
    fake = _install(
        monkeypatch,
        _json_response({"ok": False, "message": "用户名或密码错误"}, status=401),
    )
    instance = WebSyncClient()
    instance.set_token("old-token", "old-user")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.login("alice", "bad-password"))

    error = ctx.value
    assert error.status == 401
    assert error.code == web_sync_client.CODE_AUTH_FAILED
    assert "用户名或密码错误" in error.message
    # 失败登录不清掉已有会话
    assert instance.token == "old-token"
    assert instance.username == "old-user"
    assert len(fake.calls) == 1


def test_login_rejects_empty_credentials_without_network(monkeypatch):
    fake = _install(monkeypatch)
    instance = WebSyncClient()

    for username, password in (("", "x"), ("alice", ""), ("   ", "x")):
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(instance.login(username, password))
        assert ctx.value.code == web_sync_client.CODE_INVALID_ARGUMENT
        assert ctx.value.status == 0
    assert fake.calls == []


def test_login_invalid_response_payload(monkeypatch):
    for payload in (["not-a-dict"], {"ok": False}, {"ok": True, "token": ""}):
        _install(monkeypatch, _json_response(payload))
        instance = WebSyncClient()
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(instance.login("alice", "pw"))
        assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE
        assert instance.token == ""


def test_login_invalid_json_maps_invalid_response(monkeypatch):
    _install(monkeypatch, _FakeResponse(status=200, json_error=ValueError("not json")))
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(WebSyncClient().login("alice", "pw"))
    assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE


def test_login_uses_server_username_and_tolerates_missing_expires_at(monkeypatch):
    _install(monkeypatch, _json_response({"ok": True, "token": "tok-1", "username": "Alice"}))
    instance = WebSyncClient()
    asyncio.run(instance.login("alice", "pw"))
    assert instance.username == "Alice"
    assert instance.expires_at == 0


def test_set_token_normalizes_and_clears(monkeypatch):
    fake = _install(monkeypatch)
    instance = WebSyncClient()

    instance.set_token("  Bearer tok-abc  ", " alice ")
    assert instance.token == "tok-abc"
    assert instance.username == "alice"
    assert instance.logged_in is True

    instance.set_token("")
    assert instance.token == ""
    assert instance.username == ""
    assert instance.logged_in is False

    instance.token = "tok-xyz"
    assert instance.token == "tok-xyz"
    # 直接赋值 token 时不保留旧 username（无法确认归属）
    assert instance.username == ""

    for bad in ("has space", "x" * (web_sync_client.MAX_TOKEN_LENGTH + 1)):
        with pytest.raises(WebSyncError) as ctx:
            instance.set_token(bad)
        assert ctx.value.code == web_sync_client.CODE_INVALID_TOKEN
    assert fake.calls == []


def test_logout_clears_session_without_network(monkeypatch):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-abc", "alice")

    result = asyncio.run(instance.logout())

    assert result == {"ok": True, "logged_in": False}
    assert instance.token == ""
    assert instance.username == ""
    assert asyncio.run(instance.status()) is False
    assert fake.calls == []

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN


# ---------------------------------------------------------------------------
# status()
# ---------------------------------------------------------------------------


def test_status_without_token_is_false_and_offline(monkeypatch):
    fake = _install(monkeypatch)
    instance = WebSyncClient()

    assert asyncio.run(instance.status()) is False
    assert asyncio.run(instance.status(verify=False)) is False
    assert fake.calls == []


def test_status_verify_sends_bearer_and_returns_view(monkeypatch):
    fake = _install(monkeypatch, _json_response({"ok": True, "username": "alice", "user_id": "u-1"}))
    instance = WebSyncClient(device_name="Steam Deck OLED")
    instance.set_token("tok-123", "stale-name")

    view = asyncio.run(instance.status())

    assert isinstance(view, dict)
    assert view["ok"] is True
    assert view["logged_in"] is True
    assert view["username"] == "alice"
    assert view["user_id"] == "u-1"
    assert view["device_name"] == "Steam Deck OLED"
    assert view["expires_at"] == 0
    assert "token" not in view
    assert instance.username == "alice"

    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{BASE}/api/account/me"
    assert call["headers"]["Authorization"] == "Bearer tok-123"
    assert call["params"] is None


def test_status_verify_false_returns_cached_view_without_network(monkeypatch):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-abc", "alice")

    view = asyncio.run(instance.status(verify=False))

    assert view["logged_in"] is True
    assert view["username"] == "alice"
    assert fake.calls == []


def test_status_clears_session_on_401(monkeypatch):
    fake = _install(
        monkeypatch,
        _json_response({"detail": "登录已过期或 token 无效"}, status=401),
    )
    instance = WebSyncClient()
    instance.set_token("expired-token", "alice")

    assert asyncio.run(instance.status()) is False
    assert instance.token == ""
    assert instance.logged_in is False

    # token 清掉后不再联网
    assert asyncio.run(instance.status()) is False
    assert len(fake.calls) == 1


def test_status_should_drop_network_error_without_clearing_token(monkeypatch):
    _install(monkeypatch, OSError("network down"))
    instance = WebSyncClient()
    instance.set_token("tok-abc", "alice")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.status())
    assert ctx.value.code == web_sync_client.CODE_NETWORK_ERROR
    assert ctx.value.status == 0
    assert instance.token == "tok-abc"


def test_status_offline_expired_token_is_false_without_network(monkeypatch):
    fake = _install(
        monkeypatch,
        _json_response(
            {
                "ok": True,
                "token": "tok-expired",
                "username": "alice",
                "expires_at": int(time.time()) - 10,
            }
        ),
    )
    instance = WebSyncClient()
    asyncio.run(instance.login("alice", "pw"))

    assert asyncio.run(instance.status()) is False
    assert instance.token == ""
    assert len(fake.calls) == 1


def test_status_invalid_response_raises(monkeypatch):
    _install(monkeypatch, _json_response({"ok": False, "message": "boom"}))
    instance = WebSyncClient()
    instance.set_token("tok-abc")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.status())
    assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE


# ---------------------------------------------------------------------------
# list_saves()
# ---------------------------------------------------------------------------


def _save_entry(save_id="save-abc123", **overrides):
    entry = {
        "id": save_id,
        "game_id": "game-1",
        "platform": "pc",
        "device_name": "Steam Deck",
        "size": 123,
        "sha256": "a" * 64,
        "created_at": 1700000000,
    }
    entry.update(overrides)
    return entry


def test_list_saves_returns_array_with_bearer(monkeypatch):
    entries = [_save_entry("save-new-1"), _save_entry("save-old-2", size=9)]
    fake = _install(monkeypatch, _json_response(entries))
    instance = WebSyncClient()
    instance.set_token("tok-list")

    assert asyncio.run(instance.list_saves("  game-1  ")) == entries

    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{BASE}/api/save-vault/list"
    assert call["params"] == {"game_id": "game-1"}
    assert call["headers"]["Authorization"] == "Bearer tok-list"
    assert "json" not in call


def test_list_saves_invalid_payload(monkeypatch):
    for payload in ({"ok": True}, ["not-a-dict"], 42):
        _install(monkeypatch, _json_response(payload))
        instance = WebSyncClient()
        instance.set_token("tok-list")
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(instance.list_saves("game-1"))
        assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "../evil", "..", ".", "a/b", "a\\b", "g" * 65, "evil\x00id", "a b"],
)
def test_game_id_validation_happens_offline(monkeypatch, bad):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-list")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves(bad))
    assert ctx.value.code == web_sync_client.CODE_INVALID_GAME_ID
    assert ctx.value.status == 0
    assert fake.calls == []


def test_list_saves_requires_login_before_network(monkeypatch):
    fake = _install(monkeypatch)
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(WebSyncClient().list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN
    assert fake.calls == []


# ---------------------------------------------------------------------------
# upload_save()
# ---------------------------------------------------------------------------


def _write_zip(tmp_path, name, data=None):
    data = _zip_bytes() if data is None else data
    target = tmp_path / name
    target.write_bytes(data)
    return target, data


def test_upload_save_builds_multipart_and_returns_metadata(monkeypatch, tmp_path):
    archive, data = _write_zip(tmp_path, "bad name(1).zip")
    expected = {
        "ok": True,
        "id": "abc123def456",
        "game_id": "game-1",
        "platform": "pc",
        "device_name": "Steam Deck OLED",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "created_at": 1700000000,
    }
    fake = _install(monkeypatch, _json_response(expected))
    instance = WebSyncClient(device_name="Steam Deck OLED")
    instance.set_token("tok-upload")

    result = asyncio.run(instance.upload_save("game-1", "pc", str(archive)))

    assert result == expected
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{BASE}/api/save-vault/upload"
    assert call["params"] == {
        "game_id": "game-1",
        "platform": "pc",
        "device_name": "Steam Deck OLED",
    }
    assert call["headers"]["Authorization"] == "Bearer tok-upload"
    assert "json" not in call
    form = call["data"]
    field = form.fields[0]
    assert field.name == "file"
    assert field.filename == "bad_name_1_.zip"
    assert field.content_type == "application/zip"
    assert field.data == data
    assert all(ch in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for ch in field.filename)


def test_upload_save_device_name_resolution(monkeypatch, tmp_path):
    archive, _ = _write_zip(tmp_path, "save.zip")
    payload = {"ok": True, "id": "abc123def456"}

    cases = [
        (WebSyncClient(), "", "Steam Deck"),
        (WebSyncClient(device_name="Steam Deck OLED"), "", "Steam Deck OLED"),
        (WebSyncClient(device_name="Steam Deck OLED"), "  Anbernic   RG35XX  ", "Anbernic RG35XX"),
        (WebSyncClient(), "d" * 200, "d" * web_sync_client.MAX_DEVICE_NAME_LENGTH),
    ]
    for instance, device_arg, expected_device in cases:
        fake = _install(monkeypatch, _json_response(payload))
        instance.set_token("tok-upload")
        asyncio.run(instance.upload_save("game-1", "", str(archive), device_name=device_arg))
        assert fake.calls[0]["params"]["platform"] == "pc"
        assert fake.calls[0]["params"]["device_name"] == expected_device


def test_upload_save_rejects_oversized_file_offline(monkeypatch, tmp_path):
    fake = _install(monkeypatch)
    archive, _ = _write_zip(tmp_path, "big.zip", data=b"x" * 17)
    monkeypatch.setattr(web_sync_client, "MAX_SAVE_BYTES", 16)
    instance = WebSyncClient()
    instance.set_token("tok-upload")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.upload_save("game-1", "pc", str(archive)))
    assert ctx.value.code == web_sync_client.CODE_TOO_LARGE
    assert ctx.value.status == 0
    assert fake.calls == []


def test_upload_save_allows_file_exactly_at_limit(monkeypatch, tmp_path):
    archive, _ = _write_zip(tmp_path, "exact.zip", data=b"x" * 16)
    fake = _install(monkeypatch, _json_response({"ok": True, "id": "abc123def456"}))
    monkeypatch.setattr(web_sync_client, "MAX_SAVE_BYTES", 16)
    instance = WebSyncClient()
    instance.set_token("tok-upload")

    result = asyncio.run(instance.upload_save("game-1", "pc", str(archive)))
    assert result["id"] == "abc123def456"
    assert len(fake.calls) == 1


@pytest.mark.parametrize("kind", ["missing", "empty", "directory"])
def test_upload_save_rejects_bad_local_file(monkeypatch, tmp_path, kind):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-upload")
    if kind == "missing":
        path, code = tmp_path / "nope.zip", web_sync_client.CODE_FILE_NOT_FOUND
    elif kind == "empty":
        path, code = _write_zip(tmp_path, "empty.zip", data=b"")[0], web_sync_client.CODE_EMPTY_FILE
    else:
        path, code = tmp_path, web_sync_client.CODE_INVALID_ARGUMENT

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.upload_save("game-1", "pc", str(path)))
    assert ctx.value.code == code
    assert fake.calls == []


def test_upload_save_rejects_invalid_platform_offline(monkeypatch, tmp_path):
    archive, _ = _write_zip(tmp_path, "save.zip")
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-upload")

    for bad in ("bad platform", "p" * 33, "../x", "中文"):
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(instance.upload_save("game-1", bad, str(archive)))
        assert ctx.value.code == web_sync_client.CODE_INVALID_PLATFORM
    assert fake.calls == []


def test_upload_save_requires_login(monkeypatch, tmp_path):
    fake = _install(monkeypatch)
    archive, _ = _write_zip(tmp_path, "save.zip")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(WebSyncClient().upload_save("game-1", "pc", str(archive)))
    assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN
    assert fake.calls == []


def test_upload_save_413_maps_too_large(monkeypatch, tmp_path):
    archive, _ = _write_zip(tmp_path, "save.zip")
    _install(
        monkeypatch,
        _json_response({"ok": False, "message": "存档文件超过 64MB"}, status=413),
    )
    instance = WebSyncClient()
    instance.set_token("tok-upload")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.upload_save("game-1", "pc", str(archive)))
    assert ctx.value.code == web_sync_client.CODE_TOO_LARGE
    assert ctx.value.status == 413
    assert "64MB" in ctx.value.message


def test_upload_save_invalid_response(monkeypatch, tmp_path):
    archive, _ = _write_zip(tmp_path, "save.zip")
    for payload in ([], {"ok": False}, {"ok": True}):
        _install(monkeypatch, _json_response(payload))
        instance = WebSyncClient()
        instance.set_token("tok-upload")
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(instance.upload_save("game-1", "pc", str(archive)))
        assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE


# ---------------------------------------------------------------------------
# download_save()
# ---------------------------------------------------------------------------


def test_download_save_streams_chunks_and_reports_metadata(monkeypatch, tmp_path):
    chunks = [b"PK\x03\x04first", b"-second", b"-third"]
    expected = b"".join(chunks)
    response = _FakeResponse(
        status=200,
        chunks=chunks,
        headers={"Content-Type": "application/zip"},
    )
    fake = _install(monkeypatch, response)
    instance = WebSyncClient()
    instance.set_token("tok-dl")
    target = tmp_path / "nested" / "save.zip"

    result = asyncio.run(instance.download_save("save-abc123", str(target)))

    assert target.read_bytes() == expected
    assert result["ok"] is True
    assert result["save_id"] == "save-abc123"
    assert result["path"] == os.path.abspath(str(target))
    assert result["size"] == len(expected)
    assert result["sha256"] == hashlib.sha256(expected).hexdigest()
    assert "zip" in result["content_type"]

    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{BASE}/api/save-vault/download/save-abc123"
    assert call["headers"]["Authorization"] == "Bearer tok-dl"
    assert call["headers"]["Accept"] == "application/zip"
    assert response.content.chunk_sizes == [web_sync_client.DOWNLOAD_CHUNK_BYTES]
    # 原子落盘后目录里没有残留的 *.part
    assert list((tmp_path / "nested").iterdir()) == [target]


def test_download_save_404_maps_not_found_and_leaves_no_file(monkeypatch, tmp_path):
    _install(monkeypatch, _json_response({"ok": False, "message": "存档不存在"}, status=404))
    instance = WebSyncClient()
    instance.set_token("tok-dl")
    target = tmp_path / "save.zip"

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", str(target)))
    assert ctx.value.code == web_sync_client.CODE_NOT_FOUND
    assert ctx.value.status == 404
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_download_save_network_break_cleans_partial_file(monkeypatch, tmp_path):
    response = _FakeResponse(
        status=200,
        chunks=[b"PK\x03\x04", OSError("connection reset")],
        headers={"Content-Type": "application/zip"},
    )
    _install(monkeypatch, response)
    instance = WebSyncClient()
    instance.set_token("tok-dl")
    target = tmp_path / "save.zip"

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", str(target)))
    assert ctx.value.code == web_sync_client.CODE_NETWORK_ERROR
    assert ctx.value.status == 0
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_download_save_rejects_bad_target_offline(monkeypatch, tmp_path):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-dl")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", "   "))
    assert ctx.value.code == web_sync_client.CODE_INVALID_ARGUMENT

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", str(tmp_path)))
    assert ctx.value.code == web_sync_client.CODE_INVALID_TARGET
    assert fake.calls == []


@pytest.mark.parametrize(
    "bad",
    ["", "short", "..", "../../etc/passwd", "a" * 65, "a b", "a/b"],
)
def test_download_save_validates_save_id_offline(monkeypatch, tmp_path, bad):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-dl")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save(bad, str(tmp_path / "save.zip")))
    assert ctx.value.code == web_sync_client.CODE_INVALID_SAVE_ID
    assert ctx.value.status == 0
    assert fake.calls == []


def test_download_save_requires_login(monkeypatch, tmp_path):
    fake = _install(monkeypatch)
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(WebSyncClient().download_save("save-abc123", str(tmp_path / "save.zip")))
    assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN
    assert fake.calls == []
    assert list(tmp_path.iterdir()) == []


def test_download_save_write_failure_cleans_temp(monkeypatch, tmp_path):
    _install(
        monkeypatch,
        _FakeResponse(status=200, chunks=[b"PK\x03\x04"], headers={"Content-Type": "application/zip"}),
    )

    def _fail_replace(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(web_sync_client.os, "replace", _fail_replace)
    instance = WebSyncClient()
    instance.set_token("tok-dl")
    target = tmp_path / "save.zip"

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", str(target)))
    assert ctx.value.code == web_sync_client.CODE_WRITE_FAILED
    assert ctx.value.status == 0
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_download_save_invalid_response_without_content(monkeypatch, tmp_path):
    response = _FakeResponse(status=200, payload={})
    response.content = None  # 模拟 aiohttp 响应缺失 content 的异常协议
    _install(monkeypatch, response)
    instance = WebSyncClient()
    instance.set_token("tok-dl")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.download_save("save-abc123", str(tmp_path / "save.zip")))
    assert ctx.value.code == web_sync_client.CODE_INVALID_RESPONSE


# ---------------------------------------------------------------------------
# delete_save()
# ---------------------------------------------------------------------------


def test_delete_save_success(monkeypatch):
    payload = {"ok": True, "id": "save-abc123", "deleted": True}
    fake = _install(monkeypatch, _json_response(payload))
    instance = WebSyncClient()
    instance.set_token("tok-del")

    assert asyncio.run(instance.delete_save("save-abc123")) == payload

    call = fake.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{BASE}/api/save-vault/save-abc123"
    assert call["headers"]["Authorization"] == "Bearer tok-del"
    assert call["params"] is None


def test_delete_save_404_and_requires_login(monkeypatch):
    _install(monkeypatch, _json_response({"ok": False, "message": "存档不存在"}, status=404))
    instance = WebSyncClient()
    instance.set_token("tok-del")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.delete_save("save-abc123"))
    assert ctx.value.code == web_sync_client.CODE_NOT_FOUND

    fake = _install(monkeypatch)
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(WebSyncClient().delete_save("save-abc123"))
    assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN
    assert fake.calls == []


@pytest.mark.parametrize("bad", ["", "short", "../evil", "a" * 65, "a b"])
def test_delete_save_validates_save_id_offline(monkeypatch, bad):
    fake = _install(monkeypatch)
    instance = WebSyncClient()
    instance.set_token("tok-del")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.delete_save(bad))
    assert ctx.value.code == web_sync_client.CODE_INVALID_SAVE_ID
    assert fake.calls == []


# ---------------------------------------------------------------------------
# HTTP / 网络错误码映射
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,code",
    [
        (400, web_sync_client.CODE_BAD_REQUEST),
        (403, web_sync_client.CODE_FORBIDDEN),
        (404, web_sync_client.CODE_NOT_FOUND),
        (413, web_sync_client.CODE_TOO_LARGE),
        (429, web_sync_client.CODE_RATE_LIMITED),
        (500, web_sync_client.CODE_SERVER_ERROR),
        (503, web_sync_client.CODE_SERVER_ERROR),
        (418, web_sync_client.CODE_HTTP_ERROR),
    ],
)
def test_http_status_mapping(monkeypatch, status, code):
    payload = {"ok": False, "message": f"err-{status}"}
    _install(monkeypatch, _json_response(payload, status=status))
    instance = WebSyncClient()
    instance.set_token("tok")

    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    error = ctx.value
    assert error.status == status
    assert error.code == code
    assert f"err-{status}" in error.message


def test_unauthorized_on_protected_call_keeps_token(monkeypatch):
    _install(monkeypatch, _json_response({"detail": "需要登录"}, status=401))
    instance = WebSyncClient()
    instance.set_token("tok")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_UNAUTHORIZED
    assert ctx.value.status == 401
    # list 不像 status() 那样把 401 当会话失效处理
    assert instance.token == "tok"


def test_http_error_without_json_body(monkeypatch):
    _install(monkeypatch, _FakeResponse(status=502, payload=None, json_error=ValueError("html")))
    instance = WebSyncClient()
    instance.set_token("tok")
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_SERVER_ERROR
    assert "HTTP 502" in ctx.value.message


def test_network_and_timeout_error_mapping(monkeypatch):
    instance = WebSyncClient()
    instance.set_token("tok")

    _install(monkeypatch, OSError("connection refused"))
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_NETWORK_ERROR
    assert ctx.value.status == 0
    assert "connection refused" in ctx.value.message

    _install(monkeypatch, asyncio.TimeoutError())
    with pytest.raises(WebSyncError) as ctx:
        asyncio.run(instance.list_saves("game-1"))
    assert ctx.value.code == web_sync_client.CODE_TIMEOUT
    assert ctx.value.status == 0


def test_request_uses_configured_timeout(monkeypatch):
    fake = _install(monkeypatch, _json_response([]))
    instance = WebSyncClient(timeout=7.5)
    instance.set_token("tok")
    asyncio.run(instance.list_saves("game-1"))
    assert fake.sessions[0]["timeout"].total == 7.5
    assert len(fake.calls) == 1


def test_authenticated_operations_require_token_offline(monkeypatch, tmp_path):
    fake = _install(monkeypatch)
    archive, _ = _write_zip(tmp_path, "save.zip")
    instance = WebSyncClient()
    coroutines = [
        instance.list_saves("game-1"),
        instance.upload_save("game-1", "pc", str(archive)),
        instance.download_save("save-abc123", str(tmp_path / "out.zip")),
        instance.delete_save("save-abc123"),
    ]
    for coroutine in coroutines:
        with pytest.raises(WebSyncError) as ctx:
            asyncio.run(coroutine)
        assert ctx.value.code == web_sync_client.CODE_NOT_LOGGED_IN
    assert fake.calls == []
    assert list(tmp_path.iterdir()) == [archive]
