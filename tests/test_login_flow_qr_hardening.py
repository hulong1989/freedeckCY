"""扫码登录集成层加固（离线单测）。

覆盖本轮 UI / login_flow 审计里可复现的后端问题：

1. 天翼二维码图片按字节魔数纠正 Content-Type（远端把 PNG 标成 image/jpeg）；
   同时兼容带 charset 的非法 ``content_type`` 参数，避免 web.Response ValueError。
2. 百度扫码 ``start_baidu_qr_login`` 失败时不再保留旧 ``_baidu_qr_session``；
   ``cancel`` / ``clear_baidu_login`` 立即作废旧会话，在途 poll 返回后不再写 store
   （不等待长轮询锁，取消/退出不会卡住，也不会“取消后又被登录”）。
3. 天翼扫码 ``QR_STATUS_NEED_EXTRA_VERIFY`` 终态关闭二维码上下文（防 aiohttp
   ClientSession 泄漏）。

全部离线：HTTP 用 patched 客户端/假响应，不联网、不碰真实 state 目录、不打印 Cookie。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest

import login_flow
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 24
GIF_BYTES = b"GIF89a" + b"\x00" * 24
WEBP_BYTES = b"RIFF" + b"\x04\x00\x00\x00" + b"WEBP" + b"VP8 " + b"\x00" * 16
UNKNOWN_BYTES = b"not-an-image"


def _service(tmp_path: Path) -> TianyiService:
    """只装配扫码登录相关字段的服务（不初始化插件、不联网）。"""
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(download_dir=str(tmp_path / "dl"), install_dir=str(tmp_path / "in"))
    service._invalidate_panel_cache = lambda **kwargs: None
    service._baidu_qr_lock = asyncio.Lock()
    service._baidu_qr_session = {}
    service._baidu_device_lock = asyncio.Lock()
    service._baidu_device_login = {}
    service._quark_qr_lock = asyncio.Lock()
    service._quark_qr_session = None
    service._xunlei_qr_lock = asyncio.Lock()
    service._xunlei_qr_session = None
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


# ---------------------------------------------------------------------------
# 1) 二维码图片 Content-Type：按魔数纠正 + 归一化带参数的声明值
# ---------------------------------------------------------------------------


class _ImageResponse:
    def __init__(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.status = status
        self.headers = {"Content-Type": content_type} if content_type else {}
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> "_ImageResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


async def _image_result(tmp_path: Path, body: bytes, declared: str):
    service = _service(tmp_path)
    client = aiohttp.ClientSession()
    try:
        client.get = lambda url, **kwargs: _ImageResponse(body, declared)  # type: ignore[method-assign]
        service._qr_login_context = {
            "session_id": "sid-image",
            "client": client,
            "image_remote_url": "https://open.e.189.cn/api/logbox/oauth2/image.do?uuid=u&REQID=r",
            "req_id": "r",
            "lt": "l",
            "login_page_url": "https://open.e.189.cn/login",
        }
        return await service.get_qr_login_image(session_id="sid-image")
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("body", "declared", "expected"),
    [
        (PNG_BYTES, "image/jpeg", "image/png"),
        (PNG_BYTES, "image/png; charset=UTF-8", "image/png"),
        (PNG_BYTES, "", "image/png"),
        (JPEG_BYTES, "image/png", "image/jpeg"),
        (GIF_BYTES, "image/jpeg", "image/gif"),
        (WEBP_BYTES, "image/jpeg", "image/webp"),
        (UNKNOWN_BYTES, "image/png; charset=UTF-8", "image/png"),
        (UNKNOWN_BYTES, "text/html; charset=utf-8", "application/octet-stream"),
        (UNKNOWN_BYTES, "", "application/octet-stream"),
    ],
)
def test_get_qr_login_image_sniffs_magic_and_normalizes_content_type(
    tmp_path: Path, body: bytes, declared: str, expected: str
) -> None:
    returned_body, content_type = asyncio.run(_image_result(tmp_path, body, declared))
    assert returned_body == body
    assert content_type == expected


def test_get_qr_login_image_returns_valid_aiohttp_content_type(tmp_path: Path) -> None:
    """带参数的远端 Content-Type 经纠正后可直接喂给 web.Response（不再 ValueError）。"""
    from aiohttp import web

    body, content_type = asyncio.run(_image_result(tmp_path, PNG_BYTES, "image/jpeg; charset=UTF-8"))
    assert content_type == "image/png"
    response = web.Response(body=body, content_type=content_type)
    assert response.content_type == "image/png"
    assert response.headers["Content-Type"] == "image/png"


def test_sniff_image_content_type_keeps_unknown_declared_image_subtype() -> None:
    assert login_flow._sniff_image_content_type(UNKNOWN_BYTES, "image/x-custom") == "image/x-custom"
    assert login_flow._sniff_image_content_type(UNKNOWN_BYTES, "IMAGE/JPEG") == "image/jpeg"


# ---------------------------------------------------------------------------
# 2) 百度扫码：start 失败清旧会话；cancel/clear 立即作废在途 poll
# ---------------------------------------------------------------------------


def test_start_baidu_qr_failure_drops_previous_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    service._baidu_qr_session = {
        "sign": "stale-sign",
        "imgurl": "https://passport.baidu.com/qr.png",
        "cookies": {},
        "expires_at": int(login_flow._now_wall_ts()) + 180,
    }

    async def _boom():
        raise RuntimeError("network down")

    monkeypatch.setattr(login_flow, "request_qr", _boom)
    with pytest.raises(login_flow.TianyiApiError):
        asyncio.run(service.start_baidu_qr_login())
    assert service._baidu_qr_session == {}, "start 失败后不能继续保留旧 sign 会话"


def test_start_baidu_qr_success_replaces_previous_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    service._baidu_qr_session = {"sign": "old-sign", "expires_at": 1, "cookies": {}}

    async def _fake_qr():
        return {"sign": "new-sign", "imgurl": "https://passport.baidu.com/new.png", "cookies": {"BAIDUID": "x"}}

    async def _fake_image(url):
        return PNG_BYTES

    monkeypatch.setattr(login_flow, "request_qr", _fake_qr)
    monkeypatch.setattr(login_flow, "fetch_qr_image", _fake_image)
    started = asyncio.run(service.start_baidu_qr_login())
    assert started["stage"] == "waiting"
    assert started["qr_data_url"].startswith("data:image/png;base64,")
    assert service._baidu_qr_session["sign"] == "new-sign"


def test_cancel_baidu_qr_interrupts_inflight_poll_and_does_not_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        service._baidu_qr_session = {
            "sign": "sign-cancel",
            "imgurl": "",
            "cookies": {},
            "expires_at": int(login_flow._now_wall_ts()) + 180,
        }
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_poll(sign, timeout=8.0, **kwargs):
            assert sign == "sign-cancel"
            entered.set()
            await release.wait()
            return {"status": "confirmed", "v": "v-secret"}

        async def _complete_login(v, **kwargs):
            raise AssertionError("cancel 后不应再换 Cookie")

        monkeypatch.setattr(login_flow, "poll_qr", _slow_poll)
        monkeypatch.setattr(login_flow, "complete_login", _complete_login)

        poll_task = asyncio.create_task(service.poll_baidu_qr_login())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        # 在途 poll 持锁；cancel 不等待锁，必须立即返回。
        cancelled = await asyncio.wait_for(service.cancel_baidu_qr_login(), timeout=0.5)
        assert cancelled["stage"] == "idle"
        assert service._baidu_qr_session == {}

        release.set()
        result = await asyncio.wait_for(poll_task, timeout=2.0)
        assert result["stage"] == "idle"
        assert service.store.baidu_login.cookie == ""
        assert not service.store.baidu_login.logged_in

    asyncio.run(scenario())


def test_clear_baidu_login_interrupts_inflight_poll_and_keeps_store_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        service.store.baidu_login.cookie = "BDUSS=old-cookie; STOKEN=s"
        service.store.baidu_login.user_account = "OldUser"
        service._baidu_qr_session = {
            "sign": "sign-clear",
            "imgurl": "",
            "cookies": {},
            "expires_at": int(login_flow._now_wall_ts()) + 180,
        }
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_poll(sign, timeout=8.0, **kwargs):
            entered.set()
            await release.wait()
            return {"status": "confirmed", "v": "v-secret"}

        async def _complete_login(v, **kwargs):
            return {"cookie": "BDUSS=new-cookie; STOKEN=s", "user_account": "NewUser"}

        monkeypatch.setattr(login_flow, "poll_qr", _slow_poll)
        monkeypatch.setattr(login_flow, "complete_login", _complete_login)

        poll_task = asyncio.create_task(service.poll_baidu_qr_login())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        cleared = await asyncio.wait_for(service.clear_baidu_login(), timeout=0.5)
        assert cleared["logged_in"] is False
        assert service._baidu_qr_session == {}

        release.set()
        result = await asyncio.wait_for(poll_task, timeout=2.0)
        assert result["stage"] == "idle"
        assert service.store.baidu_login.cookie == ""
        assert not service.store.baidu_login.logged_in
        assert service.store.baidu_login.user_account == ""

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3) 天翼扫码：二次验证终态关闭上下文
# ---------------------------------------------------------------------------


class _QrStateResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._payload = payload

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)

    async def __aenter__(self) -> "_QrStateResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def test_tianyi_qr_need_extra_verify_closes_context(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        client.post = lambda url, **kwargs: _QrStateResponse({"status": -134, "msg": "need verify"})  # type: ignore[method-assign]
        service._qr_login_context = {
            "session_id": "sid-extra",
            "client": client,
            "created_at": login_flow._now_wall_ts(),
            "expires_at": int(login_flow._now_wall_ts()) + 300,
            "poll_count": 0,
            "req_id": "req",
            "lt": "lt",
            "login_page_url": "https://open.e.189.cn/login",
            "image_url": "/api/tianyi/login/qr/image?session_id=sid-extra",
            "image_remote_url": "https://open.e.189.cn/api/logbox/oauth2/image.do?uuid=u",
            "state_payload": {"appId": "app"},
        }
        result = await service.poll_qr_login(session_id="sid-extra")
        assert result["stage"] == "failed"
        assert result["reason"] == "need_extra_verify"
        assert result["session_id"] == "sid-extra"
        assert service._qr_login_context is None, "二次验证终态必须关闭二维码上下文"
        assert client.closed, "aiohttp ClientSession 必须被关闭（不泄漏）"

    asyncio.run(scenario())


def test_tianyi_qr_waiting_keeps_context_open(tmp_path: Path) -> None:
    """回归：普通等待（-106）仍保持上下文供下一次 poll 使用。"""

    async def scenario() -> None:
        service = _service(tmp_path)
        client = aiohttp.ClientSession()
        client.post = lambda url, **kwargs: _QrStateResponse({"status": -106})  # type: ignore[method-assign]
        service._qr_login_context = {
            "session_id": "sid-wait",
            "client": client,
            "created_at": login_flow._now_wall_ts(),
            "expires_at": int(login_flow._now_wall_ts()) + 300,
            "poll_count": 0,
            "req_id": "req",
            "lt": "lt",
            "login_page_url": "https://open.e.189.cn/login",
            "image_url": "/api/tianyi/login/qr/image?session_id=sid-wait",
            "image_remote_url": "https://open.e.189.cn/api/logbox/oauth2/image.do?uuid=u",
            "state_payload": {"appId": "app"},
        }
        try:
            result = await service.poll_qr_login(session_id="sid-wait")
            assert result["stage"] == "running"
            assert result["reason"] == "waiting_scan"
            assert service._qr_login_context is not None
        finally:
            await service._close_qr_login_context_locked()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4) 夸克 / 迅雷：取消在途 poll 时丢弃凭据（不等待 poll 锁）
# ---------------------------------------------------------------------------


class _SlowQrSession:
    def __init__(self, entered: asyncio.Event, release: asyncio.Event, provider: str, credentials: dict) -> None:
        self.started = True
        self.closed = False
        self.entered = entered
        self.release = release
        self.provider = provider
        self.credentials = dict(credentials)

    async def poll(self):
        self.entered.set()
        await self.release.wait()
        self.started = False
        if self.provider == "quark":
            return {
                "provider": "quark",
                "stage": "success",
                "message": "夸克网盘登录成功",
                "qr_svg": "",
                "account": "Alice",
                "expires_at": 0,
                "poll_interval": 1.8,
            }
        return {
            "provider": "xunlei",
            "stage": "success",
            "message": "迅雷网盘登录成功",
            "qr_svg": "",
            "account": "Bob",
            "expires_at": 0,
            "poll_interval": 1.8,
        }

    def take_credentials(self):
        credentials = dict(self.credentials)
        self.credentials = {}
        return credentials

    async def cancel(self):
        self.started = False

    async def close(self):
        self.closed = True
        self.started = False


def test_cancel_quark_qr_discards_inflight_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        fake = _SlowQrSession(entered, release, "quark", {"cookie": "__puus=secret; __pus=x", "user_account": "Alice"})
        monkeypatch.setattr(login_flow, "QuarkQrSession", _SlowQrSession)
        service._quark_qr_session = fake

        poll_task = asyncio.create_task(service.poll_quark_qr_login())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        cancel_task = asyncio.create_task(service.cancel_quark_qr_login())
        # cancel 在等 poll 锁之前就先自增代号。
        await asyncio.sleep(0)
        assert login_flow._provider_qr_generation(service, "quark") == 1

        release.set()
        poll_result = await asyncio.wait_for(poll_task, timeout=2.0)
        cancel_result = await asyncio.wait_for(cancel_task, timeout=2.0)
        assert poll_result["stage"] == "idle"
        assert cancel_result["stage"] == "idle"
        assert service.store.quark_login.cookie == ""
        assert not service.store.quark_login.logged_in
        assert fake.credentials == {}, "取消后 in-flight poll 不能再保留/保存凭据"
        assert fake.closed is True

    asyncio.run(scenario())


def test_cancel_xunlei_qr_discards_inflight_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        service = _service(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        fake = _SlowQrSession(
            entered,
            release,
            "xunlei",
            {"authorization": "Bearer AT-SECRET", "refresh_token": "RT-SECRET", "user_account": "Bob"},
        )
        monkeypatch.setattr(login_flow, "XunleiQrSession", _SlowQrSession)
        service._xunlei_qr_session = fake

        poll_task = asyncio.create_task(service.poll_xunlei_qr_login())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        cancel_task = asyncio.create_task(service.cancel_xunlei_qr_login())
        await asyncio.sleep(0)
        assert login_flow._provider_qr_generation(service, "xunlei") == 1

        release.set()
        poll_result = await asyncio.wait_for(poll_task, timeout=2.0)
        cancel_result = await asyncio.wait_for(cancel_task, timeout=2.0)
        assert poll_result["stage"] == "idle"
        assert cancel_result["stage"] == "idle"
        assert service.store.xunlei_login.authorization == ""
        assert service.store.xunlei_login.refresh_token == ""
        assert not service.store.xunlei_login.logged_in
        assert fake.credentials == {}
        assert fake.closed is True

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5) Cookie / access_token 轮换回写 store（Quark health / Xunlei health + QR）
# ---------------------------------------------------------------------------


def test_quark_health_exposes_rotated_cookie_privately(monkeypatch: pytest.MonkeyPatch) -> None:
    import quark_client

    async def fake_call_api(method, url, *, cookie_state, **kwargs):
        if str(url).endswith("/member"):
            cookie_state.absorb({"_cookie_updates": {"__puus": "rotated-puus"}})
            return {"status": 200, "code": 0, "data": {"member_type": "NORMAL", "total_capacity": 1, "use_capacity": 0}}
        if "account/info" in str(url):
            return {"status": 200, "code": 0, "data": {"nickname": "Alice"}}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(quark_client, "_call_api", fake_call_api)
    result = asyncio.run(quark_client.check_quark_health("__pus=x; __puus=old"))
    assert result["ok"] is True
    assert "rotated-puus" in result["_credentials_updated"]["cookie"]


def test_check_quark_login_health_persists_rotated_cookie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = "__pus=x; __puus=old"
    service.store.quark_login.user_account = "old-name"

    async def fake_health(cookie: str):
        assert cookie == "__pus=x; __puus=old"
        return {
            "ok": True,
            "stage": "ok",
            "message": "夸克网盘登录正常",
            "error": "",
            "user": "Alice",
            "member_type": "NORMAL",
            "total_capacity": 100,
            "use_capacity": 10,
            "_credentials_updated": {"cookie": "__pus=x; __puus=rotated"},
        }

    monkeypatch.setattr(login_flow, "check_quark_health", fake_health)
    health = asyncio.run(service.check_quark_login_health())
    assert health["ok"] is True
    assert health["user"] == "Alice"
    assert "_credentials_updated" not in health, "轮换 Cookie 不能透传给前端"
    assert "__puus=rotated" in service.store.quark_login.cookie
    assert "__puus" not in json.dumps(health, ensure_ascii=False)

    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert "__puus=rotated" in reloaded.quark_login.cookie
    assert reloaded.quark_login.user_account == "Alice"


def test_quark_health_unavailable_keeps_login_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """405/5xx/HTML 等接口故障只报 unavailable，不能清空/误报已保存的夸克登录态。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = "__pus=x; __puus=old"
    service.store.quark_login.user_account = "Alice"

    async def fake_health(cookie: str):
        return {
            "ok": False,
            "stage": "unavailable",
            "message": "夸克网盘接口暂时不可用，登录态已保留，请稍后重试",
            "error": "405",
        }

    monkeypatch.setattr(login_flow, "check_quark_health", fake_health)
    health = asyncio.run(service.check_quark_login_health())
    assert health["ok"] is False
    assert health["stage"] == "unavailable"
    assert "登录态已保留" in health["message"]
    assert health["logged_in"] is True
    assert health["user_account"] == "Alice"
    assert service.store.quark_login.cookie == "__pus=x; __puus=old"


def test_check_xunlei_health_refreshes_and_persists_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-access"
    state.refresh_token = "RT-old"
    state.user_account = "old-name"
    state.expires_at = 0
    seen: dict = {}

    async def fake_refresh(refresh_token: str, **kwargs):
        seen["refresh_token"] = refresh_token
        return {
            "authorization": "Bearer new-access",
            "refresh_token": "RT-new",
            "expires_at": 1797001234,
            "expires_in": 3600,
            "rotated": True,
        }

    async def fake_health(authorization: str, cookie: str):
        seen["authorization"] = authorization
        seen["cookie"] = cookie
        return {
            "ok": True,
            "stage": "ok",
            "message": "迅雷网盘登录正常",
            "error": "",
            "user": "Bob",
            "has_authorization": True,
            "has_cookie": False,
        }

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", fake_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health)
    health = asyncio.run(service.check_xunlei_login_health())

    assert seen == {"refresh_token": "RT-old", "authorization": "Bearer new-access", "cookie": ""}
    assert health["ok"] is True
    assert health["user"] == "Bob"
    assert health["expires_at"] == 1797001234
    assert state.authorization == "Bearer new-access"
    assert state.refresh_token == "RT-new"
    assert state.expires_at == 1797001234
    assert state.user_account == "Bob"
    dumped = json.dumps(health, ensure_ascii=False)
    assert "new-access" not in dumped and "RT-new" not in dumped

    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.authorization == "Bearer new-access"
    assert reloaded.xunlei_login.refresh_token == "RT-new"
    assert reloaded.xunlei_login.expires_at == 1797001234


def test_xunlei_health_persists_rotated_refresh_even_if_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-access"
    state.refresh_token = "RT-old"

    async def fake_refresh(refresh_token: str, **kwargs):
        return {"authorization": "Bearer new-access", "refresh_token": "RT-new", "expires_at": 1797005678}

    async def fake_health(authorization: str, cookie: str):
        return {"ok": False, "stage": "login_invalid", "message": "迅雷 Authorization/Cookie 无效或已过期", "error": "401"}

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", fake_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is False
    assert state.authorization == "Bearer new-access"
    assert state.refresh_token == "RT-new"
    assert state.expires_at == 1797005678


def test_xunlei_health_refresh_failure_falls_back_to_old_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-access"
    state.refresh_token = "RT-old"

    async def fake_refresh(refresh_token: str, **kwargs):
        raise RuntimeError("刷新接口暂时不可用")

    seen: dict = {}

    async def fake_health(authorization: str, cookie: str):
        seen["authorization"] = authorization
        return {"ok": True, "stage": "ok", "message": "迅雷网盘登录正常", "error": "", "user": ""}

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", fake_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is True
    assert seen["authorization"] == "Bearer old-access"
    assert state.refresh_token == "RT-old", "刷新失败不能清掉/改动旧 refresh_token"

    async def fake_health_fail(authorization: str, cookie: str):
        return {"ok": False, "stage": "login_invalid", "message": "迅雷 Authorization/Cookie 无效或已过期", "error": "401"}

    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health_fail)
    failed = asyncio.run(service.check_xunlei_login_health())
    assert failed["ok"] is False
    assert "刷新失败" in failed["message"] or "刷新失败" in failed["error"]


def test_xunlei_health_refresh_transient_is_unavailable_not_login_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """refresh 遇 405/5xx/429/超时：旧 access_token 即使失效也不能判需重扫。"""
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-access"
    state.refresh_token = "RT-old"

    class _TransientRefreshError(RuntimeError):
        diagnostics = {"stage": "refresh", "transient": True}

    async def fake_refresh(refresh_token: str, **kwargs):
        raise _TransientRefreshError("刷新接口暂时不可用")

    async def fake_health(authorization: str, cookie: str):
        return {
            "ok": False,
            "stage": "login_invalid",
            "message": "迅雷 Authorization/Cookie 无效或已过期",
            "error": "401",
        }

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", fake_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is False
    assert health["stage"] == "unavailable"
    assert "接口暂时不可用" in health["message"]
    assert "登录态已保留" in health["message"]
    assert "刷新失败" in health["message"]
    assert health["logged_in"] is True
    assert state.authorization == "Bearer old-access"
    assert state.refresh_token == "RT-old"


def test_xunlei_health_non_transient_refresh_with_unavailable_is_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非瞬态 refresh 失败 + pan health unavailable：需显示 login_invalid/needs_relogin。"""
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-access"
    state.refresh_token = "RT-old"

    async def fake_refresh(refresh_token: str, **kwargs):
        raise RuntimeError("refresh_token 已失效（4126）")

    async def fake_health(authorization: str, cookie: str):
        return {
            "ok": False,
            "stage": "unavailable",
            "message": "迅雷网盘接口暂时不可用，登录态已保留，请稍后重试",
            "error": "405",
        }

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", fake_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", fake_health)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is False
    assert health["stage"] == "login_invalid"
    assert health["needs_relogin"] is True
    assert "刷新失败" in health["message"]
    assert "登录态已保留" not in health["message"]
    assert state.authorization == "Bearer old-access"
    assert state.refresh_token == "RT-old"


def test_xunlei_qr_poll_persists_token_expires_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeXunleiQrSession:
        def __init__(self) -> None:
            self.started = True
            self.closed = False
            self.credentials = {
                "authorization": "Bearer AT",
                "refresh_token": "RT",
                "user_account": "Bob",
                "expires_at": 1797009999,
            }

        async def poll(self):
            self.started = False
            return {
                "provider": "xunlei",
                "stage": "success",
                "message": "迅雷网盘登录成功",
                "qr_svg": "",
                "account": "Bob",
                "expires_at": 0,
                "poll_interval": 1.8,
            }

        def take_credentials(self):
            creds = dict(self.credentials)
            self.credentials = {}
            return creds

        async def close(self):
            self.closed = True

        async def cancel(self):
            self.started = False

    monkeypatch.setattr(login_flow, "XunleiQrSession", _FakeXunleiQrSession)
    service = _service(tmp_path)
    fake = _FakeXunleiQrSession()
    service._xunlei_qr_session = fake
    result = asyncio.run(service.poll_xunlei_qr_login())
    assert result["stage"] == "success"
    assert service.store.xunlei_login.expires_at == 1797009999
    assert service.store.xunlei_login.authorization == "Bearer AT"
    assert service.store.xunlei_login.refresh_token == "RT"


def test_xunlei_token_parser_carries_expires_in_and_complete_login_sets_expires_at() -> None:
    from qr_login import XunleiQrSession, parse_xunlei_token_payload

    parsed = parse_xunlei_token_payload(
        {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600, "user_name": "Bob"}
    )
    assert parsed["status"] == "success"
    assert parsed["expires_in"] == 3600

    session = XunleiQrSession(http=object())
    credentials = asyncio.run(session._complete_login("AT", "RT", "Bob", expires_in=3600))
    assert credentials["expires_at"] > 0
    assert credentials["authorization"] == "Bearer AT"
