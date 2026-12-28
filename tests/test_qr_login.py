"""夸克 / 迅雷原生扫码登录（QAM）离线单测。

覆盖：
- 纯 Python qrcode（vendored，不依赖 Pillow）生成 SVG data URI；
- 夸克协议：token → 二维码内容 → service_ticket 轮询 → account/info 换 Cookie；
- 迅雷协议：device code → 二维码内容 → token 轮询（pending/slow_down/成功/过期/拒绝）；
- 成功保存、过期、失败、取消、网络错误脱敏；
- 对外状态不泄露 token / cookie / authorization / device_code；
- login_flow 的 start/poll/cancel 写 store 契约。

全部离线：HTTP 用内存假对象，不联网、不碰真实 state 目录。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import login_flow
import qr_login
from qr_login import (
    QrLoginError,
    QuarkQrSession,
    XunleiQrSession,
    build_qr_png_data_uri,
    build_qr_svg_data_uri,
    build_quark_qr_content,
    build_xunlei_qr_content,
    build_xunlei_qr_content_for,
    parse_quark_ticket_payload,
    parse_quark_token_payload,
    parse_xunlei_device_code_payload,
    parse_xunlei_token_payload,
)
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore

REPO_ROOT = Path(__file__).resolve().parent.parent
PY_MODULES = REPO_ROOT / "py_modules"


# ---------------------------------------------------------------------------
# 假 HTTP：session 直接注入，完全不联网
# ---------------------------------------------------------------------------


class FakeHttp:
    """按顺序消费 (status, payload, text) 或异常；记录调用供断言。"""

    def __init__(self, responses=None, cookies: str = ""):
        self.responses = list(responses or [])
        self.cookies = cookies
        self.calls: list[dict] = []
        self.closed = False

    async def request_json(self, method, url, *, params=None, payload=None, headers=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": dict(params or {}),
                "payload": dict(payload or {}) if payload is not None else None,
                "headers": dict(headers or {}),
            }
        )
        if not self.responses:
            raise AssertionError(f"FakeHttp 没有预设响应：{method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def cookie_header(self, url):
        self.calls.append({"method": "COOKIE", "url": url})
        return self.cookies

    def quark_cookie_header(self):
        self.calls.append({"method": "QUARK_COOKIE", "url": ""})
        return self.cookies

    async def close(self):
        self.closed = True


def _service(tmp_path) -> TianyiService:
    """只装配扫码登录需要的服务字段（不初始化插件/网络）。"""
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "dl"),
        install_dir=str(tmp_path / "in"),
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    service._quark_qr_lock = asyncio.Lock()
    service._quark_qr_session = None
    service._xunlei_qr_lock = asyncio.Lock()
    service._xunlei_qr_session = None
    return service


# ---------------------------------------------------------------------------
# 二维码生成：SVG data URI + 纯 Python（无 Pillow）
# ---------------------------------------------------------------------------


def test_qr_svg_data_uri_is_valid_svg():
    uri = build_qr_svg_data_uri("https://example.com/login?token=abc")
    assert uri.startswith("data:image/svg+xml;base64,")
    payload = base64.b64decode(uri.split(",", 1)[1])
    assert payload.startswith(b"<?xml")
    assert b"<svg" in payload
    assert b"xmlns" in payload
    # 重复生成应稳定（相同内容 → 相同 data URI）
    assert uri == build_qr_svg_data_uri("https://example.com/login?token=abc")


def test_qr_svg_rejects_empty_content():
    with pytest.raises(QrLoginError):
        build_qr_svg_data_uri("  ")


def _decode_png_data_uri(uri: str):
    """解出 PNG 的基本头/像素（校验签名、CRC、IHDR/IDAT/IEND）。"""
    assert uri.startswith("data:image/png;base64,")
    raw = base64.b64decode(uri.split(",", 1)[1])
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunks = []
    width = height = bit_depth = color_type = 0
    idat = b""
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        tag = raw[pos + 4 : pos + 8]
        data = raw[pos + 8 : pos + 8 + length]
        crc = struct.unpack(">I", raw[pos + 8 + length : pos + 12 + length])[0]
        assert crc == (zlib.crc32(tag + data) & 0xFFFFFFFF)
        chunks.append(tag)
        if tag == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, _inter = struct.unpack(
                ">IIBBBBB", data
            )
        elif tag == b"IDAT":
            idat += data
        pos += 12 + length
    assert chunks[0] == b"IHDR" and chunks[-1] == b"IEND"
    return width, height, bit_depth, color_type, zlib.decompress(idat)


def test_qr_png_data_uri_is_valid_png_and_matches_matrix():
    import qrcode

    content = "https://example.com/login?token=abc"
    uri = build_qr_png_data_uri(content)
    width, height, bit_depth, color_type, raw = _decode_png_data_uri(uri)
    assert (bit_depth, color_type) == (8, 0), "应为 8-bit 灰度 PNG"
    box = qr_login.QR_PNG_BOX_SIZE
    assert width == height and width % box == 0
    assert len(raw) == height * (1 + width)
    rows = []
    for y in range(height):
        start = y * (1 + width)
        assert raw[start] == 0, "每行 filter type 应为 0"
        rows.append(raw[start + 1 : start + 1 + width])

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box,
        border=qr_login.QR_PNG_BORDER,
    )
    qr.add_data(content)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    assert width == len(matrix[0]) * box
    assert height == len(matrix) * box
    for my, module_row in enumerate(matrix):
        for mx, dark in enumerate(module_row):
            for y in (my * box, my * box + box - 1):
                for x in (mx * box, mx * box + box - 1):
                    assert (rows[y][x] == 0) is bool(dark)
    # 相同内容 → 稳定 PNG data URI
    assert uri == build_qr_png_data_uri(content)


def test_qr_png_rejects_empty_content():
    with pytest.raises(QrLoginError):
        build_qr_png_data_uri("  ")


def test_qr_image_builder_keeps_png_when_svg_fails(monkeypatch):
    def _boom(content):
        raise QrLoginError("svg unavailable")

    monkeypatch.setattr(qr_login, "build_qr_svg_data_uri", _boom)
    svg, png = qr_login._build_qr_images("https://example.com/login?token=abc")
    assert svg == ""
    assert png.startswith("data:image/png;base64,")


def test_qr_image_builder_survives_missing_xml_etree(monkeypatch):
    """SteamOS 精简 Python 可缺 xml.etree：SVG 生成失败时必须回退到纯 PNG。"""

    def _missing_xml(content):
        raise ModuleNotFoundError("No module named 'xml.etree'")

    monkeypatch.setattr(qr_login, "build_qr_svg_data_uri", _missing_xml)
    svg, png = qr_login._build_qr_images("https://su.quark.cn/4_eMHBJ?token=no-xml")
    assert svg == ""
    assert png.startswith("data:image/png;base64,")
    assert qr_login.build_qr_png_data_uri("https://su.quark.cn/4_eMHBJ?token=no-xml") == png


def test_vendored_qrcode_is_used_and_has_no_pillow_backend():
    import qrcode

    assert Path(qrcode.__file__).resolve().parent == PY_MODULES / "qrcode"
    # vendored 子集明确不包含 Pillow 图像后端（只保留 SVG/纯 Python 后端）
    assert not (PY_MODULES / "qrcode" / "image" / "pil.py").exists()
    assert not (PY_MODULES / "qrcode" / "image" / "styles" / "moduledrawers" / "pil.py").exists()


def test_qr_http_cookie_header_only_returns_matching_domain():
    """夸克换 Cookie：同一 aiohttp session 的 CookieJar 按 pan.quark.cn 过滤拼 header。"""
    import aiohttp
    from yarl import URL

    async def scenario():
        jar = aiohttp.CookieJar(unsafe=True)
        jar.update_cookies(
            {"__pus": "pus-value", "__puus": "puus-value"},
            response_url=URL("https://pan.quark.cn/"),
        )
        jar.update_cookies({"unrelated": "nope"}, response_url=URL("https://example.com/"))
        http = qr_login.QrHttp(SimpleNamespace(cookie_jar=jar))
        return http.cookie_header("https://pan.quark.cn/")

    header = asyncio.run(scenario())
    assert "__pus=pus-value" in header
    assert "__puus=puus-value" in header
    assert "unrelated" not in header


def test_qr_http_quark_cookie_header_merges_all_quark_domains():
    """扫码登录态分散在 pan / drive-pc / uop 多个域：最终 Cookie 必须合并，缺 __puus 即失败。"""
    import aiohttp
    from http.cookies import SimpleCookie
    from yarl import URL

    async def scenario():
        jar = aiohttp.CookieJar(unsafe=True)
        broad = SimpleCookie()
        broad.load("__puus=broad-puus; Domain=.quark.cn; Path=/")
        broad.load("__uid=42; Domain=.quark.cn; Path=/")
        jar.update_cookies(broad, response_url=URL("https://pan.quark.cn/"))
        jar.update_cookies({"__pus": "pan-pus", "ctoken": "pan-ctoken"}, response_url=URL("https://pan.quark.cn/"))
        jar.update_cookies({"__puus": "drive-puus", "__pus": "drive-pus"}, response_url=URL("https://drive-pc.quark.cn/"))
        jar.update_cookies({"_UP_SESSION": "uop-session"}, response_url=URL("https://uop.quark.cn/"))
        jar.update_cookies({"unrelated": "nope"}, response_url=URL("https://example.com/"))
        http = qr_login.QrHttp(SimpleNamespace(cookie_jar=jar))
        return http.quark_cookie_header()

    header = asyncio.run(scenario())
    assert "__puus=drive-puus" in header
    assert "__pus=drive-pus" in header
    assert "ctoken=pan-ctoken" in header
    assert "__uid=42" in header
    assert "_UP_SESSION=uop-session" in header
    # drive-pc 后合并，同名 cookie 以 drive-pc 为准
    assert "__pus=pan-pus" not in header
    assert "__puus=broad-puus" not in header
    assert "unrelated" not in header


def test_qr_http_follows_redirect_and_collects_set_cookie_from_302():
    """account/info 可能 302 且 Set-Cookie 挂在 302 上：QrHttp 必须逐跳收进 jar。"""
    import aiohttp.web as web

    async def scenario():
        async def start(request):
            raise web.HTTPFound(
                "/final", headers={"Set-Cookie": "__puus=from-302; Path=/; HttpOnly"}
            )

        async def final(request):
            return web.json_response(
                {"status": 2000000},
                headers={"Set-Cookie": "ctoken=from-final; Path=/"},
            )

        app = web.Application()
        app.router.add_get("/start", start)
        app.router.add_get("/final", final)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            http = qr_login.QrHttp.create()
            try:
                status, payload, _text = await http.request_json("GET", f"{base}/start")
                return status, payload, http.cookie_header_for_hosts([f"{base}/"])
            finally:
                await http.close()
        finally:
            await runner.cleanup()

    status, payload, header = asyncio.run(scenario())
    assert status == 200
    assert payload["status"] == 2000000
    assert "__puus=from-302" in header
    assert "ctoken=from-final" in header


def test_quark_auth_cookie_validators_require_non_empty_values():
    assert qr_login._has_quark_puus("__pus=a; __puus=real") is True
    assert qr_login._has_quark_puus("__pus=a; __puus=") is False
    assert qr_login._has_quark_auth_cookie("__pus=; __puus=; ctoken=x") is False
    assert qr_login._has_quark_auth_cookie("__pus=real") is True


# ---------------------------------------------------------------------------
# 夸克：二维码内容 / 响应解析
# ---------------------------------------------------------------------------


def test_build_quark_qr_content_follows_protocol():
    token = "TOKEN/with+special=chars"
    content = build_quark_qr_content(token)
    assert content.startswith("https://su.quark.cn/4_eMHBJ?token=")
    assert "TOKEN%2Fwith%2Bspecial%3Dchars" in content
    assert "client_id=532" in content
    assert "ssb=weblogin" in content
    assert "uc_param_str=" in content
    assert content.endswith(
        "uc_biz_str=S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
    )


def test_build_quark_qr_content_rejects_empty_token():
    with pytest.raises(QrLoginError):
        build_quark_qr_content("")


def test_parse_quark_token_payload_success_and_failure():
    token = parse_quark_token_payload(
        {"status": 2000000, "data": {"members": {"token": "token-1"}}}
    )
    assert token == "token-1"
    with pytest.raises(QrLoginError) as excinfo:
        parse_quark_token_payload({"status": 500000, "message": "token=SECRET"})
    assert "SECRET" not in str(excinfo.value)
    assert "<redacted>" in str(excinfo.value)
    with pytest.raises(QrLoginError):
        parse_quark_token_payload({"status": 2000000, "data": {"members": {}}})


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (50004001, "waiting"),
        (50004003, "waiting"),
        (2000000, "success"),
        (50004002, "failed"),
        (50004004, "failed"),
    ],
)
def test_parse_quark_ticket_payload_statuses(status: int, expected: str):
    payload = {"status": status}
    if status == 2000000:
        payload["data"] = {"members": {"service_ticket": "ticket-1"}}
    result = parse_quark_ticket_payload(payload)
    assert result["status"] == expected
    if expected == "success":
        assert result["service_ticket"] == "ticket-1"
    if expected == "failed":
        assert result["message"]


def test_parse_quark_ticket_scanned_waits_for_phone_confirmation():
    """50004003 = 已扫码待确认（不能当失败/取消；UI 只在 waiting 时继续轮询）。"""
    result = parse_quark_ticket_payload({"status": 50004003, "message": "scanned"})
    assert result["status"] == "waiting"
    assert result["scanned"] is True
    assert "确认" in result["message"]


def test_parse_quark_ticket_50004003_with_explicit_failure_message_fails():
    """状态码语义有分歧时，上游明确写失败/取消就按失败处理，避免白等到过期。"""
    result = parse_quark_ticket_payload({"status": 50004003, "message": "scan login failed"})
    assert result["status"] == "failed"
    assert "失败" in result["message"]
    result_cn = parse_quark_ticket_payload({"status": 50004003, "message": "登录失败"})
    assert result_cn["status"] == "failed"


def test_parse_quark_ticket_success_requires_service_ticket():
    result = parse_quark_ticket_payload({"status": 2000000, "data": {"members": {}}})
    assert result["status"] == "failed"


def test_parse_quark_ticket_unknown_status_is_failed_and_redacted():
    result = parse_quark_ticket_payload({"status": 123, "message": "ServiceTicket=SECRET"})
    assert result["status"] == "failed"
    assert "SECRET" not in result["message"]


# ---------------------------------------------------------------------------
# 夸克：会话状态机
# ---------------------------------------------------------------------------


def _quark_exchange_responses(account: str = "Alice"):
    """换票成功路径：uop 首页 → pan 首页 → account/info → login_method → flush。"""
    return [
        (200, {}, ""),
        (200, {}, ""),
        (200, {"success": True, "code": "OK", "data": {"nickname": account}}, ""),
        (200, {}, ""),
        (200, {"status": 200, "code": 0, "data": {}}, ""),
    ]


def _quark_http(
    *,
    token="token/1",
    ticket_status=50004001,
    ticket="ticket-1",
    account="Alice",
    cookies="__pus=pus-secret; __puus=puus-secret",
):
    responses = [
        (200, {"status": 2000000, "data": {"members": {"token": token}}}, ""),
    ]
    responses.append((200, {"status": ticket_status, "data": {"members": {"service_ticket": ticket}}}, ""))
    responses.extend(_quark_exchange_responses(account))
    return FakeHttp(responses, cookies=cookies)


def test_quark_session_start_returns_svg_and_no_token_leak():
    http = _quark_http()
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    status = asyncio.run(session.start())
    assert status["provider"] == "quark"
    assert status["stage"] == "waiting"
    assert status["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert status["qr_data_url"].startswith("data:image/png;base64,")
    assert status["expires_at"] == 1180
    assert 1.5 <= status["poll_interval"] <= 2.0
    dumped = json.dumps(status, ensure_ascii=False)
    assert "token/1" not in dumped
    # start 请求参数符合协议
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == qr_login.QUARK_TOKEN_URL
    assert call["params"]["client_id"] == "532"
    assert call["params"]["v"] == "1.2"
    assert call["params"]["request_id"]


def test_quark_session_svg_and_png_encode_same_qr_content(monkeypatch):
    captured = {"svg": [], "png": []}

    def fake_svg(content):
        captured["svg"].append(content)
        return "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="

    def fake_png(content):
        captured["png"].append(content)
        return "data:image/png;base64,iVBORw0KGgo="

    monkeypatch.setattr(qr_login, "build_qr_svg_data_uri", fake_svg)
    monkeypatch.setattr(qr_login, "build_qr_png_data_uri", fake_png)
    http = _quark_http()
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    status = asyncio.run(session.start())
    assert status["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert status["qr_data_url"].startswith("data:image/png;base64,")
    expected = build_quark_qr_content("token/1")
    assert captured["svg"] == [expected]
    assert captured["png"] == [expected]


def test_quark_session_waiting_then_success_saves_credentials_once():
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    # 第一次轮询仍在等待（模拟用户还没确认）
    http.responses.insert(0, (200, {"status": 50004001}, ""))
    waiting = asyncio.run(session.poll())
    assert waiting["stage"] == "waiting"
    # 第二次轮询成功，随后用同一 session 换 Cookie
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert success["account"] == "Alice"
    assert "cookie" not in json.dumps(success, ensure_ascii=False)
    credentials = session.take_credentials()
    assert credentials["cookie"] == "__pus=pus-secret; __puus=puus-secret"
    assert credentials["user_account"] == "Alice"
    # 一次性：再次取走为空
    assert session.take_credentials() == {}
    # 换 Cookie 走同一个 aiohttp session（假对象）的夸克全链路 cookie 合并
    assert any(call["method"] == "QUARK_COOKIE" for call in http.calls)
    # 换票成功只依赖 account/info → login_method → drive flush；capability 默认跳过
    urls = [str(call.get("url") or "") for call in http.calls]
    assert qr_login.QUARK_ACCOUNT_URL in urls
    assert qr_login.QUARK_LOGIN_METHOD_URL in urls
    assert qr_login.QUARK_DRIVE_FLUSH_URL in urls
    assert qr_login.QUARK_DRIVE_CONFIG_URL not in urls
    assert qr_login.QUARK_DRIVE_FILE_SORT_URL not in urls
    assert urls.index(qr_login.QUARK_ACCOUNT_URL) < urls.index(qr_login.QUARK_DRIVE_FLUSH_URL)


def test_quark_session_scanned_then_confirmed_keeps_polling():
    """50004003 已扫码待确认仍返回 waiting（UI 只在 waiting 时继续轮询）。"""
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (200, {"status": 50004003, "message": "scanned"}, ""))
    scanned = asyncio.run(session.poll())
    assert scanned["stage"] == "waiting"
    assert "确认" in scanned["message"]
    assert scanned["qr_svg"].startswith("data:image/svg+xml;base64,")
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert session.take_credentials()["cookie"].startswith("__pus=")


def test_quark_session_transient_poll_error_keeps_qr_alive():
    """单次网络抖动/5xx 不能把已显示的二维码判死，下一轮还能成功。"""
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (502, {"message": "bad gateway"}, "bad gateway"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert transient["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert session.started is True
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"


def test_quark_session_non_json_poll_keeps_qr_alive_then_succeeds():
    """网关偶发 200 HTML（非 JSON）不能判二维码失效，下一轮仍能成功。"""
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (200, {}, "<html><body>502 Bad Gateway</body></html>"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert transient["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert session.started is True
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"


def test_quark_session_repeated_non_json_poll_eventually_fails():
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses[:] = [
        (200, {}, "<html>gateway error</html>") for _ in range(qr_login.QR_MAX_TRANSIENT_POLL_FAILURES)
    ]
    results = [asyncio.run(session.poll()) for _ in range(qr_login.QR_MAX_TRANSIENT_POLL_FAILURES)]
    assert [item["stage"] for item in results[:-1]] == ["waiting"] * (
        qr_login.QR_MAX_TRANSIENT_POLL_FAILURES - 1
    )
    assert results[-1]["stage"] == "failed"
    assert session.started is False
    assert http.closed is True


def test_quark_session_json_without_status_keeps_qr_alive():
    """200 JSON 但缺少 status（如网关错误信封）也不能直接判二维码失败。"""
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (200, {"success": False, "message": "gateway error"}, ""))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert session.started is True
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"


@pytest.mark.parametrize("status", [408, 425, 429])
def test_quark_session_retryable_http_status_keeps_qr_alive(status):
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (status, {}, "<html>retry later</html>"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert session.started is True


def test_quark_session_expiry_does_not_poll():
    http = _quark_http()
    clock = {"now": 1000.0}
    session = QuarkQrSession(http=http, clock=lambda: clock["now"])
    asyncio.run(session.start())
    clock["now"] = 1200.0
    result = asyncio.run(session.poll())
    assert result["stage"] == "expired"
    assert "过期" in result["message"]
    # 只发生过取 token 与 cookie 无关的请求：轮询请求数为 1（start）
    assert len([call for call in http.calls if call["method"] == "GET"]) == 1


def test_quark_session_failure_code_redacts_token():
    http = FakeHttp(
        [
            (200, {"status": 2000000, "data": {"members": {"token": "TOKEN-XYZ"}}}, ""),
            (200, {"status": 50004002, "message": "token=TOKEN-XYZ"}, ""),
        ]
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "failed"
    assert "TOKEN-XYZ" not in json.dumps(result, ensure_ascii=False)


def test_quark_session_network_error_is_redacted(caplog):
    http = FakeHttp([RuntimeError("boom token=SECRET-TOKEN cookie=SECRET-COOKIE")])
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    with caplog.at_level(logging.WARNING, logger="freedeckcy"):
        result = asyncio.run(session.start())
    assert result["stage"] == "failed"
    assert "qr_svg" in result and result["qr_svg"] == ""
    message = json.dumps(result, ensure_ascii=False)
    assert "SECRET-TOKEN" not in message
    assert "SECRET-COOKIE" not in message
    assert "SECRET-TOKEN" not in caplog.text
    assert "<redacted>" in result["message"]


def test_quark_session_missing_cookie_retries_flush_once_then_fails():
    http = _quark_http(ticket_status=2000000, cookies="")
    http.responses.append((200, {}, ""))  # 重试 flush 的响应
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "failed"
    assert "Cookie" in result["message"]
    assert session.take_credentials() == {}
    flush_calls = [call for call in http.calls if call["url"] == qr_login.QUARK_DRIVE_FLUSH_URL]
    assert len(flush_calls) == 2


def test_quark_session_invalid_ticket_is_failure_even_with_ctoken_cookie():
    """account/info 现网无效 ticket：HTTP 200 + success=false + ctoken；不能误报成功。"""
    responses = [
        (200, {"status": 2000000, "data": {"members": {"token": "tok"}}}, ""),
        (200, {"status": 2000000, "data": {"members": {"service_ticket": "tk"}}}, ""),
        (200, {}, ""),
        (200, {}, ""),
        (
            200,
            {
                "success": False,
                "data": None,
                "code": "AUTH_ERROR:50051",
                "msg": "Invalid service ticket",
            },
            "",
        ),
    ]
    http = FakeHttp(responses, cookies="ctoken=only-non-login")
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "failed"
    assert "票据" in result["message"]
    assert "Invalid service ticket" in result["message"]
    assert session.take_credentials() == {}
    urls = [str(call.get("url") or "") for call in http.calls]
    assert qr_login.QUARK_DRIVE_CONFIG_URL not in urls
    assert qr_login.QUARK_DRIVE_FILE_SORT_URL not in urls
    assert qr_login.QUARK_DRIVE_FLUSH_URL not in urls


@pytest.mark.parametrize(
    ("account_response", "expected_message"),
    [
        ((200, {}, ""), "为空或不是 JSON"),
        ((200, {}, "{}"), "为空或不是 JSON"),
        (
            (200, {"data": {"nickname": "Alice"}}, '{"data":{"nickname":"Alice"}}'),
            "缺少成功标记",
        ),
        ((200, {}, "<html><body>gateway error</body></html>"), "为空或不是 JSON"),
        (
            (
                200,
                {"success": True, "code": "OK", "data": {"nickname": "Alice"}},
                "<html><body>gateway error</body></html>",
            ),
            "为空或不是 JSON",
        ),
    ],
    ids=["empty-body", "empty-object", "missing-success", "html", "html-with-success-payload"],
)
def test_quark_session_account_info_requires_explicit_success(account_response, expected_message):
    """account/info 空响应/{} /HTML/缺成功标记：不能因已有 __puus 而 fail-open 成 success。"""
    http = FakeHttp(
        [
            (200, {"status": 2000000, "data": {"members": {"token": "token/1"}}}, ""),
            (200, {"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}}, ""),
            (200, {}, ""),  # uop home
            (200, {}, ""),  # pan home
            account_response,
            (200, {}, ""),  # 旧 fail-open 代码会继续走 login_method
            (200, {}, ""),  # 旧 fail-open 代码会继续走 flush
        ],
        cookies="__pus=pus-secret; __puus=puus-secret; ctoken=x",
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "failed"
    assert expected_message in result["message"]
    assert result["qr_svg"] == "" and result["qr_data_url"] == ""
    assert session.take_credentials() == {}
    urls = [str(call.get("url") or "") for call in http.calls]
    assert qr_login.QUARK_LOGIN_METHOD_URL not in urls
    assert qr_login.QUARK_DRIVE_FLUSH_URL not in urls
    assert qr_login.QUARK_DRIVE_CONFIG_URL not in urls


def test_quark_account_failure_requires_non_empty_explicit_success():
    assert qr_login._quark_account_failure({}) != ""
    assert qr_login._quark_account_failure({"data": {"nickname": "Alice"}}) != ""
    assert qr_login._quark_account_failure({"success": False}) != ""
    assert qr_login._quark_account_failure({"status": 500, "code": 0}) != ""
    assert qr_login._quark_account_failure({"status": 200, "code": 31001}) != ""
    assert qr_login._quark_account_failure({"success": True}, "<html>gateway</html>") != ""
    assert qr_login._quark_account_failure({"success": True}) == ""
    assert qr_login._quark_account_failure({"status": 200, "code": 0}) == ""
    assert qr_login._quark_account_failure({"code": "OK", "data": {}}) == ""


def test_quark_session_success_with_empty_account_display_name():
    """account/info 明确成功但无昵称：允许空账号显示名，仍必须拿到非空 __puus。"""
    payload = {"success": True, "code": "OK", "data": {}}
    http = FakeHttp(
        [
            (200, {"status": 2000000, "data": {"members": {"token": "token/1"}}}, ""),
            (200, {"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}}, ""),
            (200, {}, ""),
            (200, {}, ""),
            (200, payload, json.dumps(payload)),
            (200, {}, ""),  # login_method
            (200, {}, ""),  # flush
        ],
        cookies="__pus=pus-secret; __puus=puus-secret",
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    assert result["account"] == ""
    credentials = session.take_credentials()
    assert credentials["user_account"] == ""
    assert "__puus=puus-secret" in credentials["cookie"]


@pytest.mark.parametrize(
    "account_payload",
    [
        {"success": True, "data": {"nickname": "Alice"}},
        {"status": 200, "code": 0, "data": {"nickname": "Alice"}},
        {"code": "OK", "data": {"nickname": "Alice"}},
    ],
    ids=["success-flag", "status-code", "code-ok"],
)
def test_quark_session_account_info_accepts_explicit_success_markers(account_payload):
    http = FakeHttp(
        [
            (200, {"status": 2000000, "data": {"members": {"token": "token/1"}}}, ""),
            (200, {"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}}, ""),
            (200, {}, ""),
            (200, {}, ""),
            (200, account_payload, json.dumps(account_payload)),
            (200, {}, ""),
            (200, {}, ""),
        ],
        cookies="__pus=pus-secret; __puus=puus-secret",
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    assert result["account"] == "Alice"


def test_quark_session_missing_puus_retries_flush_once_then_fails():
    """flush 后仍缺 __puus：只重试一次 flush，仍缺则失败（不存半截 Cookie）。"""
    http = _quark_http(ticket_status=2000000, cookies="__pus=only-pus; ctoken=x")
    http.responses.append((200, {}, ""))  # 重试 flush 的响应
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "failed"
    assert "__puus" in result["message"]
    assert session.take_credentials() == {}
    flush_calls = [call for call in http.calls if call["url"] == qr_login.QUARK_DRIVE_FLUSH_URL]
    assert len(flush_calls) == 2


def test_quark_session_flush_retry_recovers_when_puus_arrives_late():
    class _FlushRetryHttp(FakeHttp):
        def __init__(self, responses, cookies=""):
            super().__init__(responses, cookies=cookies)
            self.flush_calls = 0

        async def request_json(self, method, url, *, params=None, payload=None, headers=None):
            result = await super().request_json(
                method, url, params=params, payload=payload, headers=headers
            )
            if url == qr_login.QUARK_DRIVE_FLUSH_URL:
                self.flush_calls += 1
                if self.flush_calls >= 2:
                    self.cookies = "__pus=pus; __puus=puus-from-retry"
            return result

    http = _FlushRetryHttp(
        [
            (200, {"status": 2000000, "data": {"members": {"token": "token/1"}}}, ""),
            (200, {"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}}, ""),
            *_quark_exchange_responses("Alice"),
            (200, {}, ""),
        ],
        cookies="__pus=only-pus; ctoken=x",
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    assert http.flush_calls == 2
    assert session.take_credentials()["cookie"] == "__pus=pus; __puus=puus-from-retry"


def test_quark_session_capability_failure_is_non_blocking_when_enabled(monkeypatch):
    """可选能力诊断失败只 warning，绝不阻塞已经拿到 __puus 的扫码成功。"""
    warnings = []
    monkeypatch.setattr(
        qr_login._LOGGER,
        "warning",
        lambda msg, *args, **kwargs: warnings.append(str(msg) % args if args else str(msg)),
    )
    monkeypatch.setenv(qr_login.QUARK_QR_CAPABILITY_CHECK_ENV, "1")
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    http.responses.extend(
        [
            (401, {"status": 401, "code": 31001, "message": "require login [guest]"}, "unauthorized"),
            (401, {"status": 401, "code": 31001, "message": "require login [guest]"}, "unauthorized"),
        ]
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    assert any("capability diagnostic failed (ignored)" in item for item in warnings)
    urls = [call.get("url") for call in http.calls]
    assert qr_login.QUARK_DRIVE_CONFIG_URL in urls
    assert qr_login.QUARK_DRIVE_FILE_SORT_URL in urls
    assert urls.index(qr_login.QUARK_DRIVE_CONFIG_URL) < urls.index(
        qr_login.QUARK_DRIVE_FILE_SORT_URL
    )
    assert "__puus=puus-secret" in session.take_credentials()["cookie"]


def test_quark_session_capability_diagnostic_falls_back_to_file_sort(monkeypatch):
    """可选诊断：config 失败时 file/sort 成功即认为能力诊断通过。"""
    monkeypatch.setenv(qr_login.QUARK_QR_CAPABILITY_CHECK_ENV, "1")
    http = _quark_http(ticket_status=2000000, ticket="ticket-1")
    http.responses.extend(
        [
            (401, {"status": 401, "code": 31001, "message": "require login [guest]"}, "unauthorized"),
            (200, {"status": 200, "code": 0, "data": {"list": [], "total": 0}}, ""),
        ]
    )
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    urls = [call.get("url") for call in http.calls]
    assert urls.index(qr_login.QUARK_DRIVE_CONFIG_URL) < urls.index(
        qr_login.QUARK_DRIVE_FILE_SORT_URL
    )
    sort_call = next(call for call in http.calls if call.get("url") == qr_login.QUARK_DRIVE_FILE_SORT_URL)
    assert sort_call["params"]["pdir_fid"] == "0"
    assert sort_call["params"]["_size"] == 1
    credentials = session.take_credentials()
    assert "__puus=puus-secret" in credentials["cookie"]


def test_quark_session_exchange_budget_is_bounded(monkeypatch):
    assert 0 < qr_login.QUARK_QR_EXCHANGE_BUDGET_SECONDS <= 20
    session = QuarkQrSession(http=FakeHttp([]), clock=lambda: 1000.0)

    async def _slow_exchange(ticket):
        await asyncio.sleep(1)
        return {"cookie": "x", "user_account": "x"}

    monkeypatch.setattr(session, "_exchange_login", _slow_exchange)
    monkeypatch.setattr(qr_login, "QUARK_QR_EXCHANGE_BUDGET_SECONDS", 0.05)
    with pytest.raises(QrLoginError) as excinfo:
        asyncio.run(session._complete_login("ticket-1"))
    assert "超时" in str(excinfo.value)


def test_quark_session_cancel_closes_http():
    http = _quark_http()
    session = QuarkQrSession(http=http, clock=lambda: 1000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.cancel())
    assert result["stage"] == "idle"
    assert http.closed is True
    assert session.take_credentials() == {}
    # 取消后可重新扫码
    http.responses.insert(0, (200, {"status": 2000000, "data": {"members": {"token": "tok2"}}}, ""))
    again = asyncio.run(session.start())
    assert again["stage"] == "waiting"


# ---------------------------------------------------------------------------
# 迅雷：二维码内容 / 响应解析
# ---------------------------------------------------------------------------


def test_build_xunlei_qr_content_urlencodes_redirect():
    content = build_xunlei_qr_content("https://pan.xunlei.com/qr?a=1&b=2")
    assert content.startswith("https://xluser-ssl.xunlei.com/xluser.core.login/v3/qrlogin?redirect_uri=")
    assert "https%3A%2F%2Fpan.xunlei.com%2Fqr%3Fa%3D1%26b%3D2" in content
    with pytest.raises(QrLoginError):
        build_xunlei_qr_content("")
    with pytest.raises(QrLoginError):
        build_xunlei_qr_content("javascript:alert(1)")


def test_build_xunlei_qr_content_for_prefers_verification_url_qrcode():
    """最新协议若给 verification_url_qrcode，必须原样编码，不能再套 redirect_uri。"""
    qr_url = "https://qr.xunlei.com/scan?code=abc&x=1"
    content = build_xunlei_qr_content_for(
        {
            "verification_url_qrcode": qr_url,
            "verification_uri_complete": "https://i.xunlei.com/center/account/personal/qrcode-login/?user_code=x",
        }
    )
    assert content == qr_url
    with pytest.raises(QrLoginError):
        build_xunlei_qr_content_for({"verification_url_qrcode": "javascript:alert(1)"})


def test_build_xunlei_qr_content_for_wraps_complete_without_qrcode():
    content = build_xunlei_qr_content_for(
        {"verification_uri_complete": "https://i.xunlei.com/qr?a=1&b=2"}
    )
    assert content.startswith(qr_login.XUNLEI_QR_URL + "?redirect_uri=")
    assert "https%3A%2F%2Fi.xunlei.com%2Fqr%3Fa%3D1%26b%3D2" in content


def test_xunlei_qr_client_constants_keep_account_client_default():
    """默认必须仍是账号中心 XW5…（真扫验证可用）；NAS client 只保留常量。"""
    assert qr_login.XUNLEI_QR_CLIENT_ID == "XW5SkOhLDjnOZP7J"
    assert qr_login.XUNLEI_QR_NAS_CLIENT_ID == "X9ibISwpIp8jQ4Ya"
    assert qr_login.XUNLEI_QR_CLIENT_ID != qr_login.XUNLEI_QR_NAS_CLIENT_ID


def test_parse_xunlei_device_code_payload_and_ttl_bounds():
    info = parse_xunlei_device_code_payload(
        {
            "device_code": "dev-1",
            "verification_uri_complete": "https://pan.xunlei.com/qr?code=1",
            "expires_in": 300,
            "interval": 5,
        }
    )
    assert info["device_code"] == "dev-1"
    assert info["expires_in"] == 300.0
    assert info["interval"] == 5.0
    # 越界 TTL 收敛到 [30, 900]
    assert parse_xunlei_device_code_payload(
        {"device_code": "d", "verification_uri_complete": "u", "expires_in": 1}
    )["expires_in"] == 30.0
    assert parse_xunlei_device_code_payload(
        {"device_code": "d", "verification_uri_complete": "u", "expires_in": 999999}
    )["expires_in"] == 900.0
    with pytest.raises(QrLoginError):
        parse_xunlei_device_code_payload({"verification_uri_complete": "u"})
    with pytest.raises(QrLoginError):
        parse_xunlei_device_code_payload({"device_code": "d"})


def test_parse_xunlei_device_code_payload_supports_qrcode_and_legacy_fields():
    info = parse_xunlei_device_code_payload(
        {
            "device_code": "dev-1",
            "user_code": "uc-1",
            "verification_url": "https://i.xunlei.com/page?client_id=x",
            "verification_uri_complete": "https://i.xunlei.com/page?user_code=uc-1",
            "verification_url_qrcode": "https://qr.xunlei.com/scan/abc",
            "expires_in": 120,
            "interval": 2,
        }
    )
    assert info["verification_url_qrcode"] == "https://qr.xunlei.com/scan/abc"
    assert info["verification_uri_complete"] == "https://i.xunlei.com/page?user_code=uc-1"
    assert info["verification_url"] == "https://i.xunlei.com/page?client_id=x"

    qr_only = parse_xunlei_device_code_payload(
        {"device_code": "dev-2", "verification_url_qrcode": "https://qr.xunlei.com/scan/def"}
    )
    assert qr_only["verification_url_qrcode"] == "https://qr.xunlei.com/scan/def"
    assert qr_only["verification_uri_complete"] == "https://qr.xunlei.com/scan/def"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"error": "authorization_pending"}, "waiting"),
        ({"error": "slow_down"}, "slow_down"),
        ({"error": "expired_token"}, "expired"),
        ({"error": "access_denied"}, "denied"),
        ({"error": "unknown_error"}, "failed"),
        ({}, "failed"),
    ],
)
def test_parse_xunlei_token_payload_statuses(payload: dict, expected: str):
    assert parse_xunlei_token_payload(payload)["status"] == expected


def test_parse_xunlei_token_success_extracts_credentials():
    result = parse_xunlei_token_payload(
        {
            "access_token": "AT-SECRET",
            "refresh_token": "RT-SECRET",
            "user_name": "Bob",
            "expires_in": 3600,
        }
    )
    assert result["status"] == "success"
    assert result["access_token"] == "AT-SECRET"
    assert result["refresh_token"] == "RT-SECRET"
    assert result["user_account"] == "Bob"


# ---------------------------------------------------------------------------
# 迅雷：会话状态机
# ---------------------------------------------------------------------------


def _xunlei_http(*, token_payload=None, extra=None):
    responses = [
        (
            200,
            {
                "device_code": "dev/secret",
                "verification_uri_complete": "https://pan.xunlei.com/qr?code=abc",
                "expires_in": 300,
                "interval": 2,
            },
            "",
        )
    ]
    responses.append((200, token_payload or {"error": "authorization_pending"}, ""))
    responses.extend(extra or [])
    return FakeHttp(responses)


def test_xunlei_session_start_returns_svg_and_no_device_code_leak():
    http = _xunlei_http()
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    status = asyncio.run(session.start())
    assert status["provider"] == "xunlei"
    assert status["stage"] == "waiting"
    assert status["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert status["qr_data_url"].startswith("data:image/png;base64,")
    assert status["expires_at"] == 2300
    assert "dev/secret" not in json.dumps(status, ensure_ascii=False)
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == qr_login.XUNLEI_DEVICE_CODE_URL
    assert call["payload"] == {"client_id": "XW5SkOhLDjnOZP7J"}
    assert call["headers"]["Origin"] == "https://pan.xunlei.com"
    assert call["headers"]["Referer"] == "https://pan.xunlei.com/"


def test_xunlei_session_default_qr_content_uses_v3_wrapper(monkeypatch):
    """旧 client 必须用官方 SDK v3 包装（直接编码裸 URI 会落到 404 死页）。"""
    captured = {}

    def fake_svg(content):
        captured["content"] = content
        return "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="

    def fake_png(content):
        captured["png_content"] = content
        return "data:image/png;base64,iVBORw0KGgo="

    monkeypatch.setattr(qr_login, "build_qr_svg_data_uri", fake_svg)
    monkeypatch.setattr(qr_login, "build_qr_png_data_uri", fake_png)
    http = _xunlei_http()
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    result = asyncio.run(session.start())
    assert result["stage"] == "waiting"
    assert captured["content"].startswith(qr_login.XUNLEI_QR_URL + "?redirect_uri=")
    assert "https%3A%2F%2Fpan.xunlei.com%2Fqr%3Fcode%3Dabc" in captured["content"]
    assert captured["png_content"] == captured["content"]
    assert result["qr_data_url"].startswith("data:image/png;base64,")


def test_xunlei_session_uses_verification_url_qrcode_directly(monkeypatch):
    """上游返回 verification_url_qrcode 时优先直接编码该 URL。"""
    captured = {}

    def fake_svg(content):
        captured["content"] = content
        return "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="

    monkeypatch.setattr(qr_login, "build_qr_svg_data_uri", fake_svg)
    http = FakeHttp(
        [
            (
                200,
                {
                    "device_code": "dev-1",
                    "verification_uri_complete": "https://i.xunlei.com/page?user_code=x",
                    "verification_url_qrcode": "https://qr.xunlei.com/scan/abc",
                    "expires_in": 120,
                    "interval": 2,
                },
                "",
            ),
            (200, {"error": "authorization_pending"}, ""),
        ]
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    result = asyncio.run(session.start())
    assert result["stage"] == "waiting"
    assert captured["content"] == "https://qr.xunlei.com/scan/abc"


def test_xunlei_session_pending_then_success_saves_bearer_and_refresh():
    http = _xunlei_http(
        token_payload={
            "access_token": "AT-1",
            "refresh_token": "RT-1",
            "user_name": "Bob",
            "expires_in": 3600,
        }
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert success["account"] == "Bob"
    dumped = json.dumps(success, ensure_ascii=False)
    assert "AT-1" not in dumped and "RT-1" not in dumped
    credentials = session.take_credentials()
    assert credentials["authorization"] == "Bearer AT-1"
    assert credentials["refresh_token"] == "RT-1"
    assert credentials["user_account"] == "Bob"
    # access_token 过期时间（供 login_flow 写 store.expires_at）
    assert credentials["expires_at"] > 0
    assert session.take_credentials() == {}
    # 轮询请求体符合 device code 协议
    poll_call = http.calls[1]
    assert poll_call["url"] == qr_login.XUNLEI_TOKEN_URL
    assert poll_call["payload"]["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    assert poll_call["payload"]["device_code"] == "dev/secret"


def test_xunlei_session_profile_fallback_for_account():
    http = _xunlei_http(
        token_payload={"access_token": "AT-2", "refresh_token": ""},
        extra=[(200, {"data": {"nickname": "Profile Bob"}}, "")],
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == "success"
    assert result["account"] == "Profile Bob"
    assert session.take_credentials()["authorization"] == "Bearer AT-2"


@pytest.mark.parametrize(
    ("error", "stage"),
    [("expired_token", "expired"), ("access_denied", "denied")],
)
def test_xunlei_session_terminal_errors(error: str, stage: str):
    http = _xunlei_http(token_payload={"error": error})
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    result = asyncio.run(session.poll())
    assert result["stage"] == stage
    assert http.closed is True


def test_xunlei_session_expiry_does_not_poll():
    http = _xunlei_http()
    clock = {"now": 3000.0}
    session = XunleiQrSession(http=http, clock=lambda: clock["now"])
    asyncio.run(session.start())
    clock["now"] = 3400.0
    result = asyncio.run(session.poll())
    assert result["stage"] == "expired"


def test_xunlei_session_transient_poll_error_keeps_qr_alive():
    """网络抖动不杀扫码会话（ym-pan 同样把 poll 抖动当 waiting 处理）。"""
    http = _xunlei_http(
        token_payload={"access_token": "AT-OK", "refresh_token": "RT-OK", "user_name": "Bob"}
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    http.responses.insert(0, asyncio.TimeoutError("network jitter"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert transient["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert session.started is True
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert session.take_credentials()["authorization"] == "Bearer AT-OK"


def test_xunlei_session_non_json_poll_keeps_qr_alive_then_succeeds():
    http = _xunlei_http(
        token_payload={"access_token": "AT-OK", "refresh_token": "RT-OK", "user_name": "Bob"}
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (200, {}, "<html><body>502 Bad Gateway</body></html>"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert transient["qr_svg"].startswith("data:image/svg+xml;base64,")
    assert session.started is True
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert session.take_credentials()["authorization"] == "Bearer AT-OK"


def test_xunlei_session_repeated_non_json_poll_eventually_fails():
    http = _xunlei_http()
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    http.responses[:] = [
        (200, {}, "<html>gateway error</html>") for _ in range(qr_login.QR_MAX_TRANSIENT_POLL_FAILURES)
    ]
    results = [asyncio.run(session.poll()) for _ in range(qr_login.QR_MAX_TRANSIENT_POLL_FAILURES)]
    assert [item["stage"] for item in results[:-1]] == ["waiting"] * (
        qr_login.QR_MAX_TRANSIENT_POLL_FAILURES - 1
    )
    assert results[-1]["stage"] == "failed"
    assert session.started is False
    assert http.closed is True


def test_xunlei_session_unrecognized_json_poll_keeps_qr_alive():
    """200 JSON 但无协议字段（如网关错误信封）同样按瞬时故障保留二维码。"""
    http = _xunlei_http(token_payload={"hello": "gateway"})
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert session.started is True
    http.responses.append(
        (200, {"access_token": "AT-OK", "refresh_token": "RT-OK", "user_name": "Bob"}, "")
    )
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert session.take_credentials()["authorization"] == "Bearer AT-OK"


@pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503])
def test_xunlei_session_retryable_http_status_keeps_qr_alive(status):
    http = _xunlei_http(
        token_payload={"access_token": "AT-OK", "refresh_token": "RT-OK", "user_name": "Bob"}
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    http.responses.insert(0, (status, {}, "<html>retry later</html>"))
    transient = asyncio.run(session.poll())
    assert transient["stage"] == "waiting"
    assert session.started is True


def test_xunlei_session_slow_down_backs_off_before_next_upstream_poll():
    http = _xunlei_http(
        token_payload={"error": "slow_down"},
        extra=[(200, {"access_token": "AT-SLOW", "refresh_token": "RT-SLOW", "user_name": "Bob"}, "")],
    )
    clock = {"now": 2000.0}
    session = XunleiQrSession(http=http, clock=lambda: clock["now"])
    asyncio.run(session.start())
    slow = asyncio.run(session.poll())
    assert slow["stage"] == "waiting"
    calls_after_slow = len(http.calls)
    # 5 秒内再次轮询：本地直接返回 waiting，不消耗上游 token 请求。
    again = asyncio.run(session.poll())
    assert again["stage"] == "waiting"
    assert len(http.calls) == calls_after_slow
    clock["now"] += 5.1
    success = asyncio.run(session.poll())
    assert success["stage"] == "success"
    assert session.take_credentials()["refresh_token"] == "RT-SLOW"


def test_xunlei_session_error_is_redacted(caplog):
    http = FakeHttp(
        [
            RuntimeError("POST failed device_code=DEV-SECRET access_token=AT-SECRET"),
        ]
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    with caplog.at_level(logging.WARNING, logger="freedeckcy"):
        result = asyncio.run(session.start())
    assert result["stage"] == "failed"
    dumped = json.dumps(result, ensure_ascii=False)
    assert "DEV-SECRET" not in dumped and "AT-SECRET" not in dumped
    assert "DEV-SECRET" not in caplog.text
    assert "<redacted>" in result["message"]


def test_xunlei_qr_token_reaches_pan_files_health_probe(monkeypatch):
    """post-login 能力校验：QR 得到的 Bearer 必须原样进入 pan /drive/v1/files 探测。"""
    import xunlei_client

    http = _xunlei_http(
        token_payload={"access_token": "AT-OK", "refresh_token": "RT-OK", "user_name": "Bob"}
    )
    session = XunleiQrSession(http=http, clock=lambda: 2000.0)
    asyncio.run(session.start())
    assert asyncio.run(session.poll())["stage"] == "success"
    credentials = session.take_credentials()

    async def fake_captcha(*args, **kwargs):
        return "cap-health"

    seen: list[dict] = []

    async def fake_request_json(method, url, *, headers=None, params=None, json_body=None, timeout=None):
        seen.append({"method": method, "url": url, "headers": dict(headers or {})})
        if str(url).endswith("/drive/v1/files"):
            return {"files": []}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(xunlei_client, "_create_captcha_token", fake_captcha)
    monkeypatch.setattr(xunlei_client, "_request_json", fake_request_json)
    health = asyncio.run(
        xunlei_client.check_xunlei_health(
            credentials["authorization"], device_id="a" * 32
        )
    )
    assert health["ok"] is True
    files_call = next(call for call in seen if call["url"].endswith("/drive/v1/files"))
    assert files_call["headers"]["Authorization"] == "Bearer AT-OK"
    assert files_call["headers"]["X-Client-Id"] == xunlei_client.XUNLEI_CLIENT_ID
    assert files_call["headers"]["X-Device-Id"] == "a" * 32
    assert files_call["headers"]["X-Captcha-Token"] == "cap-health"


# ---------------------------------------------------------------------------
# login_flow：RPC 方法写 store（用假 session 覆盖网络层）
# ---------------------------------------------------------------------------


def test_login_flow_qr_public_payload_keeps_png_fallback_without_credentials():
    payload = login_flow._qr_public_payload(
        {
            "provider": "quark",
            "stage": "waiting",
            "message": "请扫码",
            "qr_svg": "data:image/svg+xml;base64,AA==",
            "qr_data_url": "data:image/png;base64,AA==",
            "account": "",
            "expires_at": 123,
            "cookie": "SECRET-COOKIE",
            "token": "SECRET-TOKEN",
        }
    )
    assert payload["qr_svg"] == "data:image/svg+xml;base64,AA=="
    assert payload["qr_data_url"] == "data:image/png;base64,AA=="
    assert "cookie" not in payload and "token" not in payload


class _FakeQuarkSession:
    def __init__(self):
        self.started = False
        self.closed = False
        self.cancelled = False
        self.start_result = {
            "provider": "quark",
            "stage": "waiting",
            "message": "请使用手机夸克 App 扫码登录",
            "qr_svg": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
            "account": "",
            "expires_at": 12345,
            "poll_interval": 1.8,
        }
        self.poll_result = dict(self.start_result)
        self.credentials: dict = {}

    async def start(self):
        self.started = True
        return dict(self.start_result)

    async def poll(self):
        return dict(self.poll_result)

    def take_credentials(self):
        credentials = dict(self.credentials)
        self.credentials = {}
        return credentials

    async def cancel(self):
        self.cancelled = True
        self.started = False

    async def close(self):
        self.closed = True
        self.started = False


class _FakeXunleiSession(_FakeQuarkSession):
    def __init__(self):
        super().__init__()
        self.start_result = dict(self.start_result, provider="xunlei")
        self.poll_result = dict(self.start_result)


def test_login_flow_quark_qr_success_saves_store(tmp_path, monkeypatch):
    monkeypatch.setattr(login_flow, "QuarkQrSession", _FakeQuarkSession)
    service = _service(tmp_path)
    started = asyncio.run(service.start_quark_qr_login())
    assert started["stage"] == "waiting"
    assert started["qr_svg"].startswith("data:image/svg+xml;base64,")
    session = service._quark_qr_session
    session.poll_result = dict(session.start_result, stage="success", message="夸克网盘登录成功", account="Alice")
    session.credentials = {"cookie": "__pus=a; __puus=b", "user_account": "Alice"}
    result = asyncio.run(service.poll_quark_qr_login())
    assert result["stage"] == "success"
    assert service.store.quark_login.cookie == "__pus=a; __puus=b"
    assert service.store.quark_login.user_account == "Alice"
    assert session.closed is True
    dumped = json.dumps(result, ensure_ascii=False)
    assert "__puus" not in dumped
    # store 已落盘
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.user_account == "Alice"


def test_login_flow_quark_qr_idle_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(login_flow, "QuarkQrSession", _FakeQuarkSession)
    service = _service(tmp_path)
    idle = asyncio.run(service.poll_quark_qr_login())
    assert idle["stage"] == "idle"
    assert idle["qr_svg"] == ""
    asyncio.run(service.start_quark_qr_login())
    session = service._quark_qr_session
    cancelled = asyncio.run(service.cancel_quark_qr_login())
    assert cancelled["stage"] == "idle"
    assert session.cancelled is True
    # 取消不写 store
    assert service.store.quark_login.cookie == ""


def test_login_flow_xunlei_qr_success_saves_store(tmp_path, monkeypatch):
    monkeypatch.setattr(login_flow, "XunleiQrSession", _FakeXunleiSession)
    service = _service(tmp_path)
    service.store.xunlei_login.cookie = "xlly=stale-old-account-cookie"
    started = asyncio.run(service.start_xunlei_qr_login())
    assert started["provider"] == "xunlei"
    session = service._xunlei_qr_session
    session.poll_result = dict(session.start_result, stage="success", message="迅雷网盘登录成功", account="Bob")
    session.credentials = {
        "authorization": "Bearer AT-SECRET",
        "refresh_token": "RT-SECRET",
        "user_account": "Bob",
    }
    result = asyncio.run(service.poll_xunlei_qr_login())
    assert result["stage"] == "success"
    assert service.store.xunlei_login.authorization == "Bearer AT-SECRET"
    assert service.store.xunlei_login.refresh_token == "RT-SECRET"
    assert service.store.xunlei_login.user_account == "Bob"
    # 旧手动 Cookie 不能残留到新扫码登录态（否则后续请求会同时带新旧账号 Cookie）。
    assert service.store.xunlei_login.cookie == ""
    assert "AT-SECRET" not in json.dumps(result, ensure_ascii=False)
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.refresh_token == "RT-SECRET"


def test_login_flow_xunlei_qr_idle_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(login_flow, "XunleiQrSession", _FakeXunleiSession)
    service = _service(tmp_path)
    idle = asyncio.run(service.poll_xunlei_qr_login())
    assert idle["stage"] == "idle"
    asyncio.run(service.start_xunlei_qr_login())
    session = service._xunlei_qr_session
    cancelled = asyncio.run(service.cancel_xunlei_qr_login())
    assert cancelled["stage"] == "idle"
    assert session.cancelled is True


def test_login_flow_clear_cancels_pending_qr_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(login_flow, "QuarkQrSession", _FakeQuarkSession)
    monkeypatch.setattr(login_flow, "XunleiQrSession", _FakeXunleiSession)
    service = _service(tmp_path)
    asyncio.run(service.start_quark_qr_login())
    asyncio.run(service.start_xunlei_qr_login())
    quark_session = service._quark_qr_session
    xunlei_session = service._xunlei_qr_session
    asyncio.run(service.clear_quark_login())
    asyncio.run(service.clear_xunlei_login())
    assert quark_session.cancelled is True
    assert xunlei_session.cancelled is True
    assert service.store.quark_login.cookie == ""
    assert service.store.xunlei_login.authorization == ""


def test_main_rpc_exposes_qr_login_methods():
    """main.Plugin 上存在 6 个新 RPC（不实例化插件，不联网）。"""
    import main

    for name in (
        "start_quark_qr_login",
        "poll_quark_qr_login",
        "cancel_quark_qr_login",
        "start_xunlei_qr_login",
        "poll_xunlei_qr_login",
        "cancel_xunlei_qr_login",
    ):
        assert callable(getattr(main.Plugin, name, None)), name
