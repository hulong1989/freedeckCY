# tests/test_xunlei_client.py - 迅雷网盘客户端离线单测
#
# 所有用例都不联网：
# - 高层流程 monkeypatch `xunlei_client._request_json`；
# - 网络层单测 monkeypatch `xunlei_client._http_json_once`；
# - `_sleep` 被替换为空实现，请求间隔/重试不真正等待。
#
# captcha_sign 固定向量由参考实现 gopeed-extension-xunlei/index.js 的 captchaSign()
# 直接计算（tests 目录外的 .tmp 脚本只用于生成一次），确保 MD5 盐链逐字一致。

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pytest


def _load_module():
    return importlib.import_module("xunlei_client")


@pytest.fixture(autouse=True)
def _reset_xunlei_health_cooldown(monkeypatch):
    module = _load_module()
    monkeypatch.setattr(module, "_HEALTH_405_COOLDOWN_UNTIL", 0.0)


def _run(coro):
    return asyncio.run(coro)


def _path(call: Dict[str, Any]) -> str:
    return urlparse(call["url"]).path


def _call_key(call: Dict[str, Any]) -> str:
    path = _path(call)
    if path.endswith("/shield/captcha/init"):
        return "captcha"
    if path.endswith("/share/detail"):
        return "share_detail"
    if path.endswith("/share/file_info"):
        return "file_info"
    if path.endswith("/share"):
        return "share"
    if path.endswith("/drive/v1/files"):
        return "files"
    return path


class _FakeRequestJson:
    """拦截 _request_json 的假网络层。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: List[Dict[str, Any]] = []

    async def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        call = {
            "method": str(method or "GET").upper(),
            "url": str(url),
            "headers": dict(headers or {}),
            "params": dict(params or {}),
            "json_body": dict(json_body) if isinstance(json_body, dict) else json_body,
            "timeout": timeout,
        }
        self.calls.append(call)
        result = self.handler(call)
        if isinstance(result, BaseException):
            raise result
        return result


@pytest.fixture(autouse=True)
def _fast_xunlei(monkeypatch):
    """关闭请求间隔与真实 sleep，保证离线测试毫秒级完成。"""
    module = _load_module()
    monkeypatch.setattr(module, "_MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(module, "_last_request_at", 0.0)

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(module, "_sleep", _no_sleep)
    return module


def _install_api(monkeypatch, module, handler) -> _FakeRequestJson:
    fake = _FakeRequestJson(handler)
    monkeypatch.setattr(module, "_request_json", fake)
    return fake


def _install_http(monkeypatch, module, responses) -> List[Dict[str, Any]]:
    """拦截 _http_json_once，返回 (status, text) 序列。"""
    calls: List[Dict[str, Any]] = []
    remaining = list(responses)

    async def fake_http(method, url, *, headers, params, json_body, timeout):
        calls.append(
            {
                "method": str(method or "GET").upper(),
                "url": str(url),
                "headers": dict(headers or {}),
                "params": dict(params or {}),
                "json_body": json_body,
                "timeout": timeout,
            }
        )
        item = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(module, "_http_json_once", fake_http)
    return calls


def _captcha_ok(_call: Dict[str, Any]) -> Dict[str, Any]:
    return {"captcha_token": "cap-token-1", "expires_in": 86400, "url": ""}


def _share_item(
    item_id: str,
    name: str,
    *,
    folder: bool = False,
    size: int = 0,
    download_url: str = "",
    links: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "id": item_id,
        "name": name,
        "size": str(size),
        "kind": "drive#folder" if folder else "drive#file",
    }
    if download_url:
        item["web_content_link"] = download_url
    if links is not None:
        item["links"] = links
    return item


def _root_response(items: List[Dict[str, Any]], next_page_token: str = "", title: str = "示例分享") -> Dict[str, Any]:
    return {
        "kind": "drive#fileList",
        "share_status": "OK",
        "share_info": {"name": title, "pass_code_token": "pct-1"},
        "files": items,
        "next_page_token": next_page_token,
    }


def _detail_response(items: List[Dict[str, Any]], next_page_token: str = "") -> Dict[str, Any]:
    return {
        "kind": "drive#fileList",
        "share_status": "OK",
        "files": items,
        "next_page_token": next_page_token,
    }


# ---------------------------------------------------------------------------
# 常量 / headers / 凭据归一化
# ---------------------------------------------------------------------------


def test_constants_match_reference_implementation() -> None:
    module = _load_module()
    assert module.XUNLEI_API_BASE == "https://api-pan.xunlei.com/drive/v1"
    assert module.XUNLEI_CAPTCHA_API == "https://xluser-ssl.xunlei.com/v1/shield/captcha/init"
    assert module.XUNLEI_CLIENT_ID == "Xqp0kJBXWhwaTpB6"
    assert module.XUNLEI_CLIENT_VERSION == "1.92.89"
    assert module.XUNLEI_PACKAGE_NAME == "pan.xunlei.com"
    assert module.XUNLEI_REFERER == "https://pan.xunlei.com/"
    assert "Chrome/" in module.XUNLEI_UA
    assert "xunlei" not in module.XUNLEI_UA.lower()
    assert len(module.XUNLEI_CAPTCHA_SALTS) == 14
    assert module.XUNLEI_CAPTCHA_SALTS[0] == "q1FLg"
    assert module.XUNLEI_CAPTCHA_SALTS[-1] == "tD75Q"
    assert module.SHARE_PAGE_SIZE == 100
    assert module.XUNLEI_SHARE_ACTION == "get:/drive/v1/share"


def test_xunlei_headers_contains_required_fields() -> None:
    module = _load_module()
    headers = module.xunlei_headers(
        captcha_token="cap-1",
        device_id="0123456789abcdef0123456789abcdef",
        authorization="Bearer token-1",
        cookie="a=1; b=2",
    )
    assert headers["X-Client-Id"] == "Xqp0kJBXWhwaTpB6"
    assert headers["X-Client-Version"] == "1.92.89"
    assert headers["X-Device-Id"] == "0123456789abcdef0123456789abcdef"
    assert headers["X-Captcha-Token"] == "cap-1"
    assert headers["Authorization"] == "Bearer token-1"
    assert headers["Cookie"] == "a=1; b=2"
    assert headers["Referer"] == "https://pan.xunlei.com/"
    assert headers["User-Agent"] == module.XUNLEI_UA
    assert headers["Accept"].startswith("application/json")
    assert module.headers is module.xunlei_headers


def test_xunlei_headers_omits_optional_credentials() -> None:
    module = _load_module()
    headers = module.xunlei_headers(device_id="d" * 32)
    assert "Authorization" not in headers
    assert "Cookie" not in headers
    assert "X-Captcha-Token" not in headers


def test_normalize_authorization_variants() -> None:
    module = _load_module()
    assert module.normalize_authorization("") == ""
    assert module.normalize_authorization("raw-token") == "Bearer raw-token"
    assert module.normalize_authorization("Bearer abc") == "Bearer abc"
    assert module.normalize_authorization("  authorization: abc  ") == "Bearer abc"
    assert module.normalize_authorization("Authorization: Bearer abc") == "Bearer abc"
    assert module.normalize_authorization("'abc'") == "Bearer abc"
    assert module.normalize_authorization('{"authorization": "Bearer json-inner"}') == "Bearer json-inner"
    assert module.normalize_authorization('{"Authorization": "Bearer json-token"}') == "Bearer json-token"


def test_normalize_cookie_variants() -> None:
    module = _load_module()
    assert module.normalize_cookie("") == ""
    assert module.normalize_cookie("Cookie: a=1; b=2") == "a=1; b=2"
    assert module.normalize_cookie("cookie:a=1;\nb=2") == "a=1; b=2"
    assert module.normalize_cookie("a=1\nb=2") == "a=1; b=2"
    assert module.normalize_cookie("a=1; a=2") == "a=1; a=2"


def test_device_id_generation_and_normalization() -> None:
    module = _load_module()
    generated = module.generate_device_id()
    assert len(generated) == 32
    assert all(ch in "0123456789abcdef" for ch in generated)
    valid = "0123456789abcdef0123456789abcdef"
    assert module.resolve_device_id(valid) == valid
    assert module.resolve_device_id(valid.upper()) == valid
    regenerated = module.resolve_device_id("bad-device")
    assert regenerated != "bad-device"
    assert len(regenerated) == 32


def test_xunlei_api_error_fields_and_to_dict() -> None:
    module = _load_module()
    error = module.XunleiApiError(
        "分享已失效",
        code=404,
        status=404,
        stage="share",
        diagnostics={"stage": "share", "share_id": "abc"},
    )
    assert error.message == "分享已失效"
    assert error.code == 404
    assert error.status == 404
    assert error.stage == "share"
    data = error.to_dict()
    assert data["code"] == 404
    assert data["stage"] == "share"
    assert data["diagnostics"]["share_id"] == "abc"


def test_is_xunlei_auth_error() -> None:
    module = _load_module()
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", status=401)) is True
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", code=16)) is True
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", code=4122)) is True
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", stage="auth")) is True
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", code=9)) is False
    assert module.is_xunlei_auth_error(module.XunleiApiError("x", code=404)) is False
    assert module.is_xunlei_auth_error(RuntimeError("x")) is False


# ---------------------------------------------------------------------------
# captcha 固定向量 / 请求体
# ---------------------------------------------------------------------------


def test_md5_hex_known_vector() -> None:
    module = _load_module()
    assert module.md5_hex("") == "d41d8cd98f00b204e9800998ecf8427e"
    assert module.md5_hex("abc") == "900150983cd24fb0d6963f7d28e17f72"


@pytest.mark.parametrize(
    ("timestamp", "device_id", "expected"),
    [
        (
            "1700000000000",
            "0123456789abcdef0123456789abcdef",
            "1.fd327b309bcb07d7eaa03618915e9453",
        ),
        (
            "1700000000000",
            "ffffffffffffffffffffffffffffffff",
            "1.75ba020e965696f613e6b68952c7e71e",
        ),
        (
            "1720000000123",
            "deadbeefdeadbeefdeadbeefdeadbeef",
            "1.8c312fbbca19956a0bfb96367d740166",
        ),
    ],
)
def test_captcha_sign_fixed_vectors_from_reference_js(timestamp: str, device_id: str, expected: str) -> None:
    module = _load_module()
    assert module.captcha_sign(timestamp, device_id) == expected


def test_captcha_payload_shape() -> None:
    module = _load_module()
    payload = module.captcha_payload("1700000000000", "0" * 32)
    assert payload["action"] == "get:/drive/v1/share"
    assert payload["captcha_token"] == ""
    assert payload["client_id"] == "Xqp0kJBXWhwaTpB6"
    assert payload["device_id"] == "0" * 32
    meta = payload["meta"]
    assert meta["package_name"] == "pan.xunlei.com"
    assert meta["client_version"] == "1.92.89"
    assert meta["timestamp"] == "1700000000000"
    assert meta["captcha_sign"].startswith("1.")
    assert meta["user_id"] == "0"
    assert meta["username"] == "" and meta["phone_number"] == "" and meta["email"] == ""
    assert module.captcha_payload("1", "1" * 32, action="get:/drive/v1/files")["action"] == "get:/drive/v1/files"


# ---------------------------------------------------------------------------
# 分享链接解析
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("share_url", "expected"),
    [
        ("https://pan.xunlei.com/s/VNabc123", ("VNabc123", "")),
        ("https://pan.xunlei.com/s/VNabc123?pwd=4f2a", ("VNabc123", "4f2a")),
        ("https://pan.xunlei.com/s/VNabc123?pass_code=9a8b", ("VNabc123", "9a8b")),
        ("https://www.pan.xunlei.com/s/VNabc123?pwd=4f2a", ("VNabc123", "4f2a")),
        ("https://pan.xunlei.com/s/VNabc123#pwd=7c6d", ("VNabc123", "7c6d")),
        ("https://pan.xunlei.com/s/VNabc123#/list/share?pwd=7c6d", ("VNabc123", "7c6d")),
        ("pan.xunlei.com/s/VNabc123?pwd=zz99", ("VNabc123", "zz99")),
        ("https://pan.xunlei.com/s/VNabc123?pwd=4%66%32a", ("VNabc123", "4f2a")),
        ("  https://pan.xunlei.com/s/VNabc123  ", ("VNabc123", "")),
    ],
)
def test_parse_xunlei_share_url_ok(share_url: str, expected) -> None:
    module = _load_module()
    assert module.parse_xunlei_share_url(share_url) == expected


@pytest.mark.parametrize(
    "share_url",
    [
        "",
        "   ",
        "https://example.com/s/VNabc123",
        "https://pan.xunlei.com/",
        "https://pan.xunlei.com/s/",
        "https://pan.xunlei.com/VNabc123",
        "https://pan.xunlei.com/s/abc def",
        "https://pan.xunlei.com/s/VNabc123?pwd=!",
    ],
)
def test_parse_xunlei_share_url_invalid(share_url: str) -> None:
    module = _load_module()
    with pytest.raises(module.XunleiApiError) as excinfo:
        module.parse_xunlei_share_url(share_url)
    assert excinfo.value.stage == "parse_share_url"


def test_canonical_share_url() -> None:
    module = _load_module()
    assert module.canonical_share_url("VNabc123") == "https://pan.xunlei.com/s/VNabc123"
    assert module.canonical_share_url("VNabc123", "4f2a") == "https://pan.xunlei.com/s/VNabc123?pwd=4f2a"
    assert module.canonical_share_url("") == ""


# ---------------------------------------------------------------------------
# 网络层错误映射 _request_json
# ---------------------------------------------------------------------------


def test_request_json_success_payload(monkeypatch) -> None:
    module = _load_module()
    calls = _install_http(monkeypatch, module, [(200, json.dumps({"ok": 1}))])
    payload = _run(
        module._request_json(
            "GET",
            "https://api-pan.xunlei.com/drive/v1/share",
            headers={"X-Client-Id": "x"},
            params={"share_id": "abc"},
        )
    )
    assert payload == {"ok": 1}
    assert calls[0]["headers"] == {"X-Client-Id": "x"}
    # query 参数统一转字符串
    assert calls[0]["params"] == {"share_id": "abc"}


def test_request_json_http_401_maps_auth_error(monkeypatch) -> None:
    module = _load_module()
    _install_http(monkeypatch, module, [(401, json.dumps({"error_description": "登录已过期"}))])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(
            module._request_json(
                "GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}
            )
        )
    error = excinfo.value
    assert error.stage == "auth"
    assert error.status == 401
    assert module.is_xunlei_auth_error(error) is True
    assert "Authorization/Cookie" in str(error)


def test_request_json_http_403_maps_auth_error(monkeypatch) -> None:
    module = _load_module()
    _install_http(monkeypatch, module, [(403, "{}")])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert excinfo.value.status == 403
    assert excinfo.value.stage == "auth"


def test_request_json_http_400_business_error_preserves_code(monkeypatch) -> None:
    """refresh 无效现网返回 HTTP 400 + JSON error_code=4126；不能退化成泛化 status=400。"""
    module = _load_module()
    body = {
        "error": "invalid_grant",
        "error_code": 4126,
        "error_description": "invalidate refresh token illegal base64 data",
    }
    _install_http(monkeypatch, module, [(400, json.dumps(body))])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(
            module._request_json(
                "POST", "https://xluser-ssl.xunlei.com/v1/auth/token", headers={}
            )
        )
    error = excinfo.value
    assert error.code == 4126
    assert error.status == 400
    assert "invalidate refresh token" in str(error)
    assert "refresh_token 已失效" in str(error)


def test_request_json_retries_on_5xx_then_success(monkeypatch) -> None:
    module = _load_module()
    calls = _install_http(monkeypatch, module, [(502, "bad gateway"), (200, json.dumps({"files": []}))])
    payload = _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert payload["files"] == []
    assert len(calls) == 2


def test_request_json_network_error_after_retries(monkeypatch) -> None:
    import aiohttp

    module = _load_module()

    async def fake_http(*args, **kwargs):
        raise aiohttp.ClientConnectionError("connection reset")

    monkeypatch.setattr(module, "_http_json_once", fake_http)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert excinfo.value.stage == "network"
    assert not module.is_xunlei_auth_error(excinfo.value)


def test_request_json_non_json_error(monkeypatch) -> None:
    module = _load_module()
    _install_http(monkeypatch, module, [(200, "<html>not json</html>")])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert excinfo.value.stage == "parse"


def test_request_json_empty_body_error(monkeypatch) -> None:
    module = _load_module()
    _install_http(monkeypatch, module, [(200, "")])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert excinfo.value.stage == "empty_response"


def test_request_json_business_error_code_maps_hint(monkeypatch) -> None:
    module = _load_module()
    _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"error_code": 16, "error_description": "token expired"}))],
    )
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share/detail", headers={}))
    error = excinfo.value
    assert error.code == 16
    assert error.stage == "share_detail"
    assert "登录凭证已过期" in str(error)
    assert module.is_xunlei_auth_error(error) is True


def test_request_json_captcha_error_code(monkeypatch) -> None:
    module = _load_module()
    _install_http(monkeypatch, module, [(200, json.dumps({"error_code": 9, "message": "captcha_invalid"}))])
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._request_json("GET", "https://api-pan.xunlei.com/drive/v1/share", headers={}))
    assert excinfo.value.code == 9
    assert module._is_captcha_error(excinfo.value) is True


def test_request_json_accepts_success_style_payload(monkeypatch) -> None:
    module = _load_module()
    _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"error": "success", "error_code": 0, "errno": 0, "captcha_token": "cap"}))],
    )
    payload = _run(
        module._request_json(
            "POST",
            "https://xluser-ssl.xunlei.com/v1/shield/captcha/init",
            headers={"Content-Type": "application/json"},
            json_body={"a": 1},
        )
    )
    assert payload["captcha_token"] == "cap"


def test_request_json_stage_from_url() -> None:
    module = _load_module()
    assert module._stage_from_url("https://xluser-ssl.xunlei.com/v1/shield/captcha/init") == "captcha"
    assert module._stage_from_url("https://api-pan.xunlei.com/drive/v1/share") == "share"
    assert module._stage_from_url("https://api-pan.xunlei.com/drive/v1/share/detail") == "share_detail"
    assert module._stage_from_url("https://api-pan.xunlei.com/drive/v1/share/file_info") == "file_info"
    assert module._stage_from_url("https://api-pan.xunlei.com/drive/v1/files") == "files"
    assert module._stage_from_url("https://api-pan.xunlei.com/drive/v1/other") == "api"


def test_create_captcha_token_sends_sign_and_optional_cookie(monkeypatch) -> None:
    module = _load_module()
    fake = _install_api(
        monkeypatch,
        module,
        lambda call: {"captcha_token": "cap-x", "expires_in": 86400, "url": ""},
    )
    token = _run(
        module._create_captcha_token(
            "0123456789abcdef0123456789abcdef",
            authorization="Bearer auth-1",
            cookie="cookie-1=1",
            timestamp="1700000000000",
        )
    )
    assert token == "cap-x"
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert _path(call) == "/v1/shield/captcha/init"
    assert call["headers"]["Cookie"] == "cookie-1=1"
    # 参考实现的 captcha/init 是匿名接口：只带 Cookie，不带 Authorization。
    assert "Authorization" not in call["headers"]
    assert call["json_body"]["meta"]["captcha_sign"] == module.captcha_sign(
        "1700000000000", "0123456789abcdef0123456789abcdef"
    )
    assert call["json_body"]["device_id"] == "0123456789abcdef0123456789abcdef"


def test_create_captcha_token_empty_token_raises_without_url(monkeypatch) -> None:
    module = _load_module()
    _install_api(monkeypatch, module, lambda call: {"captcha_token": "", "url": ""})
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module._create_captcha_token("0" * 32, timestamp="1"))
    assert excinfo.value.stage == "captcha"


# ---------------------------------------------------------------------------
# 分享解析 resolve_xunlei_share
# ---------------------------------------------------------------------------

SHARE_URL = "https://pan.xunlei.com/s/VNabc123?pwd=4f2a"
DEVICE = "0123456789abcdef0123456789abcdef"


def test_resolve_root_single_file(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([_share_item("f1", "Game.7z", size=2048, download_url="https://dl.example/game.7z")])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))

    assert resolved.share_code == "VNabc123"
    assert resolved.share_id == "VNabc123"
    assert resolved.pwd == "4f2a"
    assert [item.file_id for item in resolved.files] == ["f1"]
    file_item = resolved.files[0]
    assert file_item.name == "Game.7z"
    assert file_item.size == 2048
    assert file_item.is_folder is False
    assert file_item.path == "Game.7z"
    assert resolved.diagnostics["provider"] == "xunlei"
    assert resolved.diagnostics["files"] == 1
    assert resolved.diagnostics["has_authorization"] is False

    assert ctx["provider"] == "xunlei"
    assert ctx["share_id"] == "VNabc123"
    assert ctx["pass_code"] == "4f2a"
    assert ctx["pass_code_token"] == "pct-1"
    assert ctx["device_id"] == DEVICE
    assert ctx["title"] == "示例分享"
    assert ctx["files"][0]["download_url"] == "https://dl.example/game.7z"
    assert ctx["_authorization"] == ""
    assert ctx["_cookie"] == ""

    # captcha 与分享列表各一次；share 请求带齐 headers/params。
    assert [_call_key(call) for call in calls] == ["captcha", "share"]
    share_call = calls[1]
    assert share_call["params"]["share_id"] == "VNabc123"
    assert share_call["params"]["pass_code"] == "4f2a"
    assert share_call["params"]["limit"] == 100
    assert share_call["params"]["space"] == ""
    assert share_call["params"]["thumbnail_size"] == "SIZE_MEDIUM"
    assert share_call["params"]["scene"] == "NORMAL"
    assert share_call["headers"]["X-Captcha-Token"] == "cap-1"
    assert share_call["headers"]["X-Device-Id"] == DEVICE
    assert "Authorization" not in share_call["headers"]
    assert "Cookie" not in share_call["headers"]


def test_resolve_without_pwd_keeps_empty_pass_code(monkeypatch) -> None:
    """无提取码分享：根列表仍带 pass_code 空参数（对齐参考实现 encodeQuery 行为）。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([_share_item("f1", "Game.7z", size=1)])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(
        module.resolve_xunlei_share("https://pan.xunlei.com/s/VNabc123", device_id=DEVICE)
    )
    assert resolved.pwd == ""
    assert ctx["pass_code"] == ""
    share_call = next(call for call in calls if _call_key(call) == "share")
    assert share_call["params"]["pass_code"] == ""


def test_resolve_walks_subfolders(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        key = _call_key(call)
        if key == "captcha":
            return {"captcha_token": "cap-1"}
        if key == "share":
            return _root_response(
                [
                    _share_item("d1", "DLC", folder=True),
                    _share_item("f1", "Game.7z", size=1024, download_url="https://dl.example/game.7z"),
                ]
            )
        assert key == "share_detail"
        assert call["params"]["pass_code_token"] == "pct-1"
        if call["params"]["parent_id"] == "d2":
            return _detail_response([])
        assert call["params"]["parent_id"] == "d1"
        return _detail_response(
            [
                _share_item("f2", "Patch.bin", size=256, download_url="https://dl.example/patch.bin"),
                _share_item("d2", "Inner", folder=True),
            ]
        )

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))

    ids = [item.file_id for item in resolved.files]
    assert ids == ["d1", "f1", "f2", "d2"]
    files_by_id = {entry["file_id"]: entry for entry in ctx["files"]}
    assert files_by_id["d1"]["is_folder"] is True
    assert files_by_id["f1"]["path"] == "Game.7z"
    assert files_by_id["d2"]["path"] == "DLC/Inner"
    assert files_by_id["d2"]["folder_path"] == "DLC/"
    assert files_by_id["f2"]["folder_id"] == "d1"
    assert files_by_id["f2"]["folder_path"] == "DLC/"
    assert resolved.diagnostics["folders"] == 2
    # 子目录 "Inner" 为空目录，detail 只请求一次（根 + DLC），不会无限递归。
    assert [call for call in calls if _call_key(call) == "share_detail"][0]["params"]["limit"] == 100


def test_resolve_follows_pagination(monkeypatch) -> None:
    module = _load_module()
    page_params: List[Dict[str, Any]] = []

    def handler(call):
        key = _call_key(call)
        if key == "captcha":
            return {"captcha_token": "cap-1"}
        page_params.append(dict(call["params"]))
        if not call["params"].get("page_token"):
            return _root_response([_share_item("f1", "a.7z", size=1)], next_page_token="page-2")
        assert call["params"]["page_token"] == "page-2"
        return _root_response([_share_item("f2", "b.7z", size=2)], next_page_token="")

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert [item.file_id for item in resolved.files] == ["f1", "f2"]
    assert ctx["pages"] == 2
    assert len(page_params) == 2


def test_resolve_inline_link_from_links_object(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response(
            [
                _share_item("f1", "Game.7z", size=10, links={"download": {"url": "https://dl.example/a"}}),
                _share_item("f2", "Game2.7z", size=20, links={"web_content_link": "https://dl.example/b"}),
            ]
        )

    _install_api(monkeypatch, module, handler)
    _resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    files_by_id = {entry["file_id"]: entry for entry in ctx["files"]}
    assert files_by_id["f1"]["download_url"] == "https://dl.example/a"
    assert files_by_id["f2"]["download_url"] == "https://dl.example/b"


def test_resolve_with_authorization_and_cookie(monkeypatch) -> None:
    module = _load_module()
    seen_headers: List[Dict[str, str]] = []

    def handler(call):
        seen_headers.append(dict(call["headers"]))
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([_share_item("f1", "Game.7z", size=1)])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(
        module.resolve_xunlei_share(
            SHARE_URL,
            "authorization: Bearer demo-auth",
            "Cookie: xlly=demo-cookie; other=1",
            device_id=DEVICE,
        )
    )
    # 原始粘贴格式会被归一化，请求头带上；ctx 存私有键供取直链复用。
    assert ctx["_authorization"] == "Bearer demo-auth"
    assert ctx["_cookie"] == "xlly=demo-cookie; other=1"
    # captcha/init 只带 Cookie（匿名接口）；分享列表请求才带 Authorization。
    assert seen_headers[0]["Cookie"] == "xlly=demo-cookie; other=1"
    assert "Authorization" not in seen_headers[0]
    assert seen_headers[1]["Authorization"] == "Bearer demo-auth"
    assert seen_headers[1]["Cookie"] == "xlly=demo-cookie; other=1"
    assert resolved.diagnostics["has_authorization"] is True
    assert resolved.diagnostics["has_cookie"] is True
    # diagnostics / ResolvedShare 里不能出现凭据明文。
    dumped = json.dumps(resolved.to_dict(), ensure_ascii=False)
    assert "demo-auth" not in dumped
    assert "demo-cookie" not in dumped


def test_resolve_public_share_without_login(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([_share_item("f1", "Game.7z", size=1)])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert resolved.files and ctx["provider"] == "xunlei"


def test_resolve_empty_share_raises(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([])

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert excinfo.value.stage == "share"
    assert "没有找到可下载文件" in str(excinfo.value)


def test_resolve_captcha_error_retries_once(monkeypatch) -> None:
    module = _load_module()
    captcha_count = 0
    share_count = 0

    def handler(call):
        nonlocal captcha_count, share_count
        key = _call_key(call)
        if key == "captcha":
            captcha_count += 1
            return {"captcha_token": f"cap-{captcha_count}"}
        share_count += 1
        if share_count == 1:
            raise module.XunleiApiError("captcha_invalid", code=9, stage="share")
        return _root_response([_share_item("f1", "Game.7z", size=1)])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert resolved.files
    assert captcha_count == 2
    assert ctx["provider"] == "xunlei"


def test_resolve_non_captcha_error_propagates_without_retry(monkeypatch) -> None:
    module = _load_module()
    captcha_count = 0

    def handler(call):
        nonlocal captcha_count
        key = _call_key(call)
        if key == "captcha":
            captcha_count += 1
            return {"captcha_token": "cap-1"}
        raise module.XunleiApiError("分享已失效", code=404, stage="share")

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert excinfo.value.code == 404
    assert captcha_count == 1


def test_resolve_error_diagnostics_do_not_leak_credentials(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        raise module.XunleiApiError(
            "分享访问被拒绝",
            code=403,
            status=403,
            stage="auth",
            diagnostics={"stage": "auth", "url": "/drive/v1/share"},
        )

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(
            module.resolve_xunlei_share(
                SHARE_URL,
                "Bearer secret-auth",
                "xlly=secret-cookie",
                device_id=DEVICE,
            )
        )
    dumped = json.dumps(excinfo.value.to_dict(), ensure_ascii=False)
    assert "secret-auth" not in dumped
    assert "secret-cookie" not in dumped
    assert module.is_xunlei_auth_error(excinfo.value) is True


def test_resolve_auth_error_falls_back_to_anonymous(monkeypatch) -> None:
    """配置的凭据过期时，公开分享应自动降级为匿名解析而不是直接失败。"""
    module = _load_module()
    share_headers: List[Dict[str, str]] = []

    def handler(call):
        key = _call_key(call)
        if key == "captcha":
            return {"captcha_token": "cap-1"}
        share_headers.append(dict(call["headers"]))
        if call["headers"].get("Authorization"):
            raise module.XunleiApiError("denied", code=403, status=403, stage="auth")
        return _root_response([_share_item("f1", "Game.7z", size=1, download_url="https://dl.example/a")])

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(
        module.resolve_xunlei_share(SHARE_URL, "Bearer stale-auth", "xlly=stale-cookie", device_id=DEVICE)
    )
    assert resolved.files[0].file_id == "f1"
    assert resolved.diagnostics["auth_fallback_anonymous"] is True
    # 降级成功后不再保留可能失效的凭据，取直链继续走匿名。
    assert ctx["_authorization"] == ""
    assert ctx["_cookie"] == ""
    assert "Authorization" not in share_headers[-1]
    assert "Cookie" not in share_headers[-1]


def test_resolve_auth_error_without_credentials_still_raises(monkeypatch) -> None:
    module = _load_module()
    retried: List[int] = []

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        retried.append(1)
        raise module.XunleiApiError("denied", code=403, status=403, stage="auth")

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert module.is_xunlei_auth_error(excinfo.value) is True
    # 无凭据时没有可降级的空间，直接失败（不额外重试分享请求）。
    assert retried == [1]


def test_resolve_respects_page_limit(monkeypatch) -> None:
    module = _load_module()
    count = 0

    def handler(call):
        nonlocal count
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        count += 1
        return _root_response([_share_item(f"f{count}", f"{count}.7z", size=1)], next_page_token="more")

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE, max_pages=1))
    assert count == 1
    assert ctx["pages"] == 1
    assert len(resolved.files) == 1


def test_resolve_file_count_limit(monkeypatch) -> None:
    module = _load_module()
    monkeypatch.setattr(module, "SHARE_MAX_FILES", 1)

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response(
            [
                _share_item("f1", "a.7z", size=1),
                _share_item("f2", "b.7z", size=2),
            ]
        )

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert "超过" in str(excinfo.value)


def test_resolve_accepts_data_wrapper(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return {
            "data": {
                "files": [_share_item("f1", "Game.7z", size=3)],
                "next_page_token": "",
                "share_info": {"name": "包裹分享", "pass_code_token": "pct-wrapped"},
            }
        }

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert resolved.files[0].name == "Game.7z"
    assert ctx["title"] == "包裹分享"
    assert ctx["pass_code_token"] == "pct-wrapped"


def test_resolve_does_not_log_credentials(monkeypatch, caplog) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-1"}
        return _root_response([_share_item("f1", "Game.7z", size=1)])

    _install_api(monkeypatch, module, handler)
    with caplog.at_level(logging.INFO, logger="freedeckcy"):
        _run(
            module.resolve_xunlei_share(
                SHARE_URL,
                "Bearer log-secret-auth",
                "xlly=log-secret-cookie",
                device_id=DEVICE,
            )
        )
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "log-secret-auth" not in joined
    assert "log-secret-cookie" not in joined


# ---------------------------------------------------------------------------
# 直链 fetch_xunlei_download_url
# ---------------------------------------------------------------------------


def _make_ctx(**overrides: Any) -> Dict[str, Any]:
    ctx: Dict[str, Any] = {
        "provider": "xunlei",
        "share_id": "VNabc123",
        "pass_code": "4f2a",
        "pass_code_token": "pct-1",
        "device_id": DEVICE,
        "files": [
            {
                "file_id": "f1",
                "name": "Game.7z",
                "size": 10,
                "is_folder": False,
                "folder_id": "d0",
                "folder_path": "",
                "path": "Game.7z",
            }
        ],
        "_authorization": "",
        "_cookie": "",
    }
    ctx.update(overrides)
    return ctx


def test_fetch_uses_cached_inline_url(monkeypatch) -> None:
    module = _load_module()
    monkeypatch.setattr(
        module,
        "_request_json",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不应发起网络请求")),
    )
    ctx = _make_ctx()
    ctx["files"][0]["download_url"] = "https://dl.example/cached"
    assert _run(module.fetch_xunlei_download_url(ctx, "f1")) == "https://dl.example/cached"


def test_fetch_file_info_flow(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        if _call_key(call) == "captcha":
            assert call["headers"].get("Cookie") == "xlly=1"
            assert "Authorization" not in call["headers"]
            return {"captcha_token": "cap-file"}
        assert _call_key(call) == "file_info"
        return {"file_info": {"id": "f1", "name": "Game.7z", "size": "99", "web_content_link": "https://dl.example/f1"}}

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer auth-1", _cookie="xlly=1")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/f1"
    file_info_call = [call for call in calls if _call_key(call) == "file_info"][0]
    params = file_info_call["params"]
    assert params["share_id"] == "VNabc123"
    assert params["file_id"] == "f1"
    assert params["pass_code"] == "4f2a"
    assert params["pass_code_token"] == "pct-1"
    assert params["folder_id"] == "d0"
    assert params["space"] == ""
    assert params["scene"] == "NORMAL"
    assert file_info_call["headers"]["X-Captcha-Token"] == "cap-file"
    assert file_info_call["headers"]["Authorization"] == "Bearer auth-1"
    # 取到后缓存进 ctx，后续不再重复请求。
    assert ctx["files"][0]["download_url"] == "https://dl.example/f1"
    assert ctx["files"][0]["size"] == 99
    calls.clear()
    assert _run(module.fetch_xunlei_download_url(ctx, "f1")) == "https://dl.example/f1"
    assert calls == []


def test_fetch_file_info_extracts_links_url(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-file"}
        return {"data": {"file_info": {"links": {"download": {"url": "https://dl.example/nested"}}}}}

    _install_api(monkeypatch, module, handler)
    url = _run(module.fetch_xunlei_download_url(_make_ctx(), "f1"))
    assert url == "https://dl.example/nested"


def test_fetch_unknown_file_raises(monkeypatch) -> None:
    module = _load_module()
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(_make_ctx(), "missing"))
    assert excinfo.value.stage == "download"
    assert "未找到文件" in str(excinfo.value)


def test_fetch_folder_raises(monkeypatch) -> None:
    module = _load_module()
    ctx = _make_ctx(
        files=[
            {
                "file_id": "d1",
                "name": "Folder",
                "size": 0,
                "is_folder": True,
                "folder_id": "",
                "folder_path": "",
                "path": "Folder",
            }
        ]
    )
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(ctx, "d1"))
    assert "文件夹" in str(excinfo.value)


@pytest.mark.parametrize("ctx", [None, "bad", [], {"provider": "xunlei"}])
def test_fetch_invalid_context(ctx) -> None:
    module = _load_module()
    with pytest.raises(module.XunleiApiError):
        _run(module.fetch_xunlei_download_url(ctx, "f1"))


def test_fetch_provider_mismatch() -> None:
    module = _load_module()
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(_make_ctx(provider="quark"), "f1"))
    assert "provider" in str(excinfo.value)


def test_fetch_missing_download_url_hints_credentials(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-file"}
        return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(_make_ctx(), "f1"))
    assert excinfo.value.stage == "download"
    assert "Authorization/Cookie" in str(excinfo.value)


def test_fetch_auth_error_falls_back_to_anonymous(monkeypatch) -> None:
    """凭据过期但分享公开时，file_info 自动降级匿名重试一次。"""
    module = _load_module()
    file_info_headers: List[Dict[str, str]] = []

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-file"}
        file_info_headers.append(dict(call["headers"]))
        if call["headers"].get("Authorization"):
            raise module.XunleiApiError("denied", code=403, status=403, stage="auth")
        return {"file_info": {"web_content_link": "https://dl.example/anonymous"}}

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer stale-auth", _cookie="xlly=stale")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1"))
    assert url == "https://dl.example/anonymous"
    assert len(file_info_headers) == 2
    assert file_info_headers[0]["Authorization"] == "Bearer stale-auth"
    assert "Authorization" not in file_info_headers[-1]
    assert "Cookie" not in file_info_headers[-1]


def test_fetch_auth_error_when_anonymous_also_fails(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-file"}
        raise module.XunleiApiError("denied", code=403, status=403, stage="auth")

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(_make_ctx(_authorization="Bearer stale-auth"), "f1"))
    assert module.is_xunlei_auth_error(excinfo.value) is True


def test_fetch_propagates_auth_error(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-file"}
        raise module.XunleiApiError("forbidden", code=403, status=403, stage="auth")

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.fetch_xunlei_download_url(_make_ctx(), "f1"))
    assert module.is_xunlei_auth_error(excinfo.value) is True


# ---------------------------------------------------------------------------
# 扫码后的 refresh_token 刷新 + 登录态转存取链
# ---------------------------------------------------------------------------


def _jwt_authorization(payload: Dict[str, Any]) -> str:
    def _b64(data: Dict[str, Any]) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"Bearer {_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(payload)}.sig"


def test_refresh_xunlei_access_token_uses_account_client_and_rotates(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        assert call["method"] == "POST"
        assert _path(call).endswith("/v1/auth/token")
        assert call["json_body"] == {
            "client_id": "XW5SkOhLDjnOZP7J",
            "grant_type": "refresh_token",
            "refresh_token": "RT-OLD",
        }
        return {
            "data": {
                "access_token": "AT-NEW",
                "refresh_token": "RT-NEW",
                "expires_in": 7200,
                "user_id": "42",
            }
        }

    _install_api(monkeypatch, module, handler)
    before = int(time.time())
    result = _run(module.refresh_xunlei_access_token("RT-OLD", device_id=DEVICE))
    after = int(time.time())
    assert result["authorization"] == "Bearer AT-NEW"
    assert result["refresh_token"] == "RT-NEW"
    assert result["rotated"] is True
    assert result["expires_in"] == 7200
    assert before + 7200 <= result["expires_at"] <= after + 7200
    assert result["user_id"] == "42"
    assert len(calls) == 1
    assert calls[0]["headers"]["Origin"] == "https://pan.xunlei.com"
    assert calls[0]["headers"]["X-Device-Id"] == DEVICE


def test_xunlei_qr_and_refresh_share_the_account_client() -> None:
    """扫码发码与 refresh 必须用同一个账号中心 client；NAS client 只保留常量。"""
    module = _load_module()
    import qr_login

    assert module.XUNLEI_AUTH_CLIENT_ID == qr_login.XUNLEI_QR_CLIENT_ID
    assert module.XUNLEI_AUTH_CLIENT_ID == "XW5SkOhLDjnOZP7J"
    assert module.XUNLEI_NAS_CLIENT_ID == qr_login.XUNLEI_QR_NAS_CLIENT_ID
    assert module.XUNLEI_NAS_CLIENT_ID == "X9ibISwpIp8jQ4Ya"
    # 默认扫码/刷新都不带可选的 NAS client 常量。
    assert module.XUNLEI_AUTH_CLIENT_ID != module.XUNLEI_NAS_CLIENT_ID


def test_refresh_xunlei_access_token_accepts_top_level_fields(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        return {"access_token": "AT-TOP", "expires_in": "3600", "sub": "7"}

    _install_api(monkeypatch, module, handler)
    result = _run(module.refresh_xunlei_access_token("RT-KEEP"))
    assert result["authorization"] == "Bearer AT-TOP"
    assert result["refresh_token"] == "RT-KEEP"
    assert result["rotated"] is False
    assert result["expires_in"] == 3600
    assert result["user_id"] == "7"


def test_refresh_xunlei_access_token_missing_inputs_and_bad_response(monkeypatch) -> None:
    module = _load_module()
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token(""))
    assert excinfo.value.stage == "refresh"

    _install_api(monkeypatch, module, lambda call: {"data": {"refresh_token": "RT-NEW"}})
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token("RT-OLD"))
    assert excinfo.value.stage == "refresh"
    assert "access_token" in str(excinfo.value)


def test_refresh_xunlei_access_token_error_is_auth_error(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError(
            "invalidate refresh token", code=4126, status=400, stage="api"
        )

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token("RT-BAD"))
    assert excinfo.value.stage == "refresh"
    assert excinfo.value.code == 4126
    assert module.is_xunlei_auth_error(excinfo.value) is True
    assert "刷新失败" in str(excinfo.value)


def test_refresh_xunlei_access_token_transient_502_is_not_auth_error(monkeypatch) -> None:
    """现网 /v1/auth/token 偶发 502 HTML：刷新失败不能提示用户重新扫码。"""
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError(
            "迅雷网盘请求失败 status=502", code=502, status=502, stage="http"
        )

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token("RT-VALID"))
    assert excinfo.value.stage == "refresh"
    assert excinfo.value.status == 502
    assert excinfo.value.diagnostics["transient"] is True
    assert module.is_xunlei_auth_error(excinfo.value) is False
    assert "稍后重试" in str(excinfo.value)


def test_refresh_xunlei_access_token_network_failure_is_not_auth_error(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError("network down", stage="network")

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token("RT-VALID"))
    assert excinfo.value.diagnostics["transient"] is True
    assert module.is_xunlei_auth_error(excinfo.value) is False


def test_refresh_xunlei_access_token_405_is_transient(monkeypatch) -> None:
    """refresh 端点 405（含 JSON error 业务码）也不能提示重新扫码。"""
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError(
            "method not allowed", code=405, status=405, stage="api"
        )

    _install_api(monkeypatch, module, handler)
    with pytest.raises(module.XunleiApiError) as excinfo:
        _run(module.refresh_xunlei_access_token("RT-VALID"))
    assert excinfo.value.diagnostics["transient"] is True
    assert module.is_xunlei_auth_error(excinfo.value) is False
    assert "稍后重试" in str(excinfo.value)


def test_resolve_captures_sharer_id_and_ancestor_chain(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        key = _call_key(call)
        if key == "captcha":
            return {"captcha_token": "cap-1"}
        if key == "share":
            return {
                "share_status": "OK",
                "user_info": {"user_id": "1541272421", "nickname": "sharer"},
                "share_info": {"name": "Ancestor Test", "pass_code_token": "pct-1"},
                "files": [
                    {
                        "id": "d1",
                        "name": "Folder",
                        "kind": "drive#folder",
                        "size": "0",
                        "user_id": "1541272421",
                    }
                ],
            }
        if key == "share_detail":
            assert call["params"]["parent_id"] == "d1"
            return {
                "share_status": "OK",
                "files": [
                    {
                        "id": "f1",
                        "name": "a.7z",
                        "kind": "drive#file",
                        "size": "9",
                        "user_id": "1541272421",
                    }
                ],
            }
        raise AssertionError(key)

    _install_api(monkeypatch, module, handler)
    resolved, ctx = _run(module.resolve_xunlei_share(SHARE_URL, device_id=DEVICE))
    assert ctx["sharer_id"] == "1541272421"
    assert resolved.diagnostics["entries"] == 2
    entries = {entry["file_id"]: entry for entry in ctx["files"]}
    assert entries["d1"]["ancestor_ids"] == []
    assert entries["f1"]["ancestor_ids"] == ["d1"]
    assert entries["f1"]["user_id"] == "1541272421"
    assert entries["f1"]["path"] == "Folder/a.7z"
    assert entries["f1"]["folder_path"] == "Folder/"


def test_resolve_refreshes_token_without_persisting_refresh_secret(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-1"}
        if path.endswith("/v1/auth/token"):
            return {
                "data": {
                    "access_token": "AT-RESOLVE",
                    "refresh_token": "RT-ROTATED",
                    "expires_in": 7200,
                    "user_id": "1541272421",
                }
            }
        if path.endswith("/share"):
            assert call["headers"]["Authorization"] == "Bearer AT-RESOLVE"
            return {
                "share_status": "OK",
                "user_info": {"user_id": "1541272421"},
                "files": [_share_item("f1", "Game.7z", size=1)],
            }
        raise AssertionError(path)

    _install_api(monkeypatch, module, handler)
    _, ctx = _run(
        module.resolve_xunlei_share(
            SHARE_URL,
            "Bearer AT-STALE",
            "",
            device_id=DEVICE,
            refresh_token="RT-OLD",
        )
    )
    assert ctx["expires_at"] > 0
    assert ctx["_refresh_token"] == "RT-ROTATED"
    assert ctx["_credentials_updated"]["authorization"] == "Bearer AT-RESOLVE"
    assert ctx["_credentials_updated"]["refresh_token"] == "RT-ROTATED"
    # 长期凭据 refresh_token 只留在 store/回调，不写任务 share_ctx 的公开键。
    assert "refresh_token" not in ctx
    # 新 authorization 只用于本次请求头，不作为非私有键持久化
    assert "authorization" not in {key for key in ctx if not str(key).startswith("_")}
    assert any(_path(call).endswith("/v1/auth/token") for call in calls)


def test_fetch_refreshes_access_token_before_file_info(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    refreshed: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-refresh"}
        if path.endswith("/v1/auth/token"):
            assert call["json_body"]["refresh_token"] == "RT-1"
            return {
                "data": {
                    "access_token": "AT-2",
                    "refresh_token": "RT-2",
                    "expires_in": 7200,
                    "user_id": "u-2",
                }
            }
        if path.endswith("/share/file_info"):
            assert call["headers"]["Authorization"] == "Bearer AT-2"
            return {"file_info": {"web_content_link": "https://dl.example/fresh"}}
        raise AssertionError(path)

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer AT-OLD", _refresh_token="RT-1")
    url = _run(
        module.fetch_xunlei_download_url(
            ctx,
            "f1",
            on_credentials_refreshed=lambda updated: refreshed.append(updated),
        )
    )
    assert url == "https://dl.example/fresh"
    assert ctx["_authorization"] == "Bearer AT-2"
    assert ctx["_refresh_token"] == "RT-2"
    assert "refresh_token" not in ctx
    assert ctx["expires_at"] > 0
    assert ctx["_credentials_updated"]["refresh_token"] == "RT-2"
    assert refreshed and refreshed[0]["authorization"] == "Bearer AT-2"
    assert refreshed[0]["refresh_token"] == "RT-2"
    assert refreshed[0]["expires_at"] > 0


def test_fetch_keeps_existing_auth_when_refresh_fails(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-refresh"}
        if path.endswith("/v1/auth/token"):
            raise module.XunleiApiError("refresh invalid", code=4126, status=400, stage="api")
        if path.endswith("/share/file_info"):
            assert call["headers"]["Authorization"] == "Bearer AT-OLD"
            return {"file_info": {"web_content_link": "https://dl.example/old-ok"}}
        raise AssertionError(path)

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer AT-OLD", _refresh_token="RT-BAD")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1"))
    assert url == "https://dl.example/old-ok"
    assert ctx["_refresh_failed"] is True
    assert "_credentials_updated" not in ctx


def test_fetch_same_account_uses_own_file_direct_link_without_restore(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    auth = _jwt_authorization({"user_id": "1541272421"})

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-own"}
        if path.endswith("/share/file_info"):
            assert call["headers"]["Authorization"] == auth
            return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}
        if path.endswith("/drive/v1/files/f1"):
            assert call["params"].get("usage") == "CONSUME"
            return {
                "data": {
                    "file_info": {
                        "id": "f1",
                        "name": "Game.7z",
                        "size": "10",
                        "web_content_link": "https://dl.example/own",
                    }
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization=auth, sharer_id="1541272421")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/own"
    paths = [_path(call) for call in calls]
    assert not any("restore" in path for path in paths)
    assert not any("settings" in path for path in paths)
    assert any(path.endswith("/drive/v1/files/f1") for path in paths)


def test_fetch_transfers_shared_file_then_gets_own_link(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-restore"}
        if path.endswith("/share/file_info"):
            return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}
        if path.endswith("/settings"):
            return {"status": 200}
        if path.endswith("/share/restore"):
            body = call["json_body"]
            assert body["share_id"] == "VNabc123"
            assert body["file_ids"] == ["f1"]
            assert body["ancestor_ids"] == ["d0"]
            assert body["specify_parent_id"] is True
            assert body["pass_code_token"] == "pct-1"
            return {
                "restore_status": "RESTORE_COMPLETE",
                "params": {"trace_file_ids": json.dumps({"f1": "own-1"})},
            }
        if path.endswith("/drive/v1/files/own-1"):
            assert call["params"].get("usage") == "CONSUME"
            return {
                "data": {
                    "file_info": {
                        "id": "own-1",
                        "name": "Game.7z",
                        "size": "11",
                        "web_content_link": "https://dl.example/restored",
                    }
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer LOGIN-TOKEN", sharer_id="other-user")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/restored"
    assert ctx["files"][0]["restored_fid"] == "own-1"
    assert ctx["restored_fids"] == {"f1": "own-1"}
    assert ctx["files"][0]["download_url"] == "https://dl.example/restored"
    assert ctx["files"][0]["size"] == 11
    paths = [_path(call) for call in calls]
    assert any(path.endswith("/share/restore") for path in paths)
    assert any(path.endswith("/drive/v1/files/own-1") for path in paths)


def test_fetch_transfer_polls_restore_task_until_complete(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    task_polls = {"n": 0}

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-restore"}
        if path.endswith("/share/file_info"):
            return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}
        if path.endswith("/settings"):
            return {"status": 200}
        if path.endswith("/share/restore"):
            return {
                "data": {
                    "restore_status": "RUNNING",
                    "task_id": "restore-task-1",
                    "params": {"trace_file_ids": "{}"},
                }
            }
        if path.endswith("/tasks/restore-task-1"):
            task_polls["n"] += 1
            if task_polls["n"] == 1:
                return {"data": {"restore_status": "RUNNING", "task_id": "restore-task-1"}}
            return {
                "data": {
                    "restore_status": "RESTORE_COMPLETE",
                    "task_id": "restore-task-1",
                    "params": {"trace_file_ids": json.dumps({"f1": "own-2"})},
                }
            }
        if path.endswith("/drive/v1/files/own-2"):
            return {
                "data": {
                    "file_info": {
                        "id": "own-2",
                        "name": "Game.7z",
                        "size": "10",
                        "web_content_link": "https://dl.example/polled",
                    }
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer LOGIN-TOKEN", sharer_id="other-user")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/polled"
    assert task_polls["n"] == 2
    assert ctx["files"][0]["restored_fid"] == "own-2"


def test_fetch_transfer_renames_archive_when_link_is_blocked(monkeypatch) -> None:
    module = _load_module()
    own_file_gets = {"n": 0}
    patch_calls: List[Dict[str, Any]] = []

    def handler(call):
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-restore"}
        if path.endswith("/share/file_info"):
            return {"file_info": {"id": "f1", "name": "Game.rar", "size": "10"}}
        if path.endswith("/settings"):
            return {"status": 200}
        if path.endswith("/share/restore"):
            return {"restore_status": "RESTORE_COMPLETE", "file_id": "own-arc"}
        if path.endswith("/drive/v1/files/own-arc") and call["method"] == "PATCH":
            patch_calls.append(call)
            return {"file_info": {"id": "own-arc", "name": call["json_body"]["name"]}}
        if path.endswith("/drive/v1/files/own-arc"):
            own_file_gets["n"] += 1
            if own_file_gets["n"] <= 2:
                return {"file_info": {"id": "own-arc", "name": "Game.rar", "size": "10"}}
            return {
                "file_info": {
                    "id": "own-arc",
                    "name": "Game.rar.123",
                    "size": "10",
                    "web_content_link": "https://dl.example/renamed",
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer LOGIN-TOKEN", sharer_id="other-user")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.rar"))
    assert url == "https://dl.example/renamed"
    assert len(patch_calls) == 1
    assert patch_calls[0]["json_body"]["name"].startswith("Game.rar.")
    assert ctx["files"][0]["name"].startswith("Game.rar.")
    assert ctx["files"][0]["restored_fid"] == "own-arc"


def test_fetch_transfer_parses_json_string_params_for_trace_file_ids(monkeypatch) -> None:
    """P1：/share/restore 的 params 可能是 JSON 字符串，trace_file_ids 必须能取到。"""
    module = _load_module()

    def handler(call):
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-restore"}
        if path.endswith("/share/file_info"):
            return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}
        if path.endswith("/settings"):
            return {"status": 200}
        if path.endswith("/share/restore"):
            return {
                "data": {
                    "restore_status": "RESTORE_COMPLETE",
                    "params": json.dumps(
                        {"trace_file_ids": json.dumps({"f1": "own-json"})}
                    ),
                }
            }
        if path.endswith("/drive/v1/files/own-json"):
            return {
                "data": {
                    "file_info": {
                        "id": "own-json",
                        "name": "Game.7z",
                        "size": "10",
                        "web_content_link": "https://dl.example/json-params",
                    }
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer LOGIN-TOKEN", sharer_id="other-user")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/json-params"
    assert ctx["files"][0]["restored_fid"] == "own-json"


def test_fetch_transfer_parses_json_string_task_params(monkeypatch) -> None:
    """P1：/tasks/{id} 的 task_params/result 是 JSON 字符串时也要展开拿到 trace_file_ids。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        path = _path(call)
        if path.endswith("/shield/captcha/init"):
            return {"captcha_token": "cap-restore"}
        if path.endswith("/share/file_info"):
            return {"file_info": {"id": "f1", "name": "Game.7z", "size": "10"}}
        if path.endswith("/settings"):
            return {"status": 200}
        if path.endswith("/share/restore"):
            return {
                "data": {
                    "task_id": "task-json",
                    "restore_status": "RUNNING",
                    "params": json.dumps({"trace_file_ids": "{}"}),
                }
            }
        if path.endswith("/tasks/task-json"):
            return {
                "data": {
                    "task": {
                        "phase_type": "PHASE_TYPE_COMPLETE",
                        "task_params": json.dumps(
                            {"trace_file_ids": {"f1": "own-task"}}
                        ),
                    }
                }
            }
        if path.endswith("/drive/v1/files/own-task"):
            return {
                "data": {
                    "file_info": {
                        "id": "own-task",
                        "name": "Game.7z",
                        "size": "10",
                        "web_content_link": "https://dl.example/json-task",
                    }
                }
            }
        raise AssertionError(f"unexpected path: {path}")

    _install_api(monkeypatch, module, handler)
    ctx = _make_ctx(_authorization="Bearer LOGIN-TOKEN", sharer_id="other-user")
    url = _run(module.fetch_xunlei_download_url(ctx, "f1", file_name="Game.7z"))
    assert url == "https://dl.example/json-task"
    assert ctx["files"][0]["restored_fid"] == "own-task"
    assert any(_path(call).endswith("/tasks/task-json") for call in calls)


def test_iter_mapping_nodes_expands_json_string_containers() -> None:
    module = _load_module()
    payload = {
        "data": {
            "result": json.dumps(
                {"params": json.dumps({"trace_file_ids": {"f1": "own-x"}})}
            )
        }
    }
    nodes = module._iter_mapping_nodes(payload)
    assert any(node.get("trace_file_ids") == {"f1": "own-x"} for node in nodes)


# ---------------------------------------------------------------------------
# 健康检查 check_xunlei_health
# ---------------------------------------------------------------------------


def test_check_xunlei_health_empty_credentials_offline(monkeypatch) -> None:
    module = _load_module()
    monkeypatch.setattr(
        module,
        "_request_json",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不应发起网络请求")),
    )
    result = _run(module.check_xunlei_health("", ""))
    assert result["ok"] is False
    assert result["stage"] == "login"
    assert "公开分享" in result["message"]


def test_check_xunlei_health_ok(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        if _call_key(call) == "captcha":
            assert call["json_body"]["action"] == "get:/drive/v1/files"
            return {"captcha_token": "cap-health"}
        assert _call_key(call) == "files"
        assert call["headers"]["Authorization"] == "Bearer health-auth"
        return {"files": []}

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("health-auth", "xlly=1", device_id=DEVICE))
    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result["has_authorization"] is True
    assert result["has_cookie"] is True
    assert result["user"] == ""
    assert calls and _call_key(calls[-1]) == "files"


def test_check_xunlei_health_invalid_auth(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-health"}
        raise module.XunleiApiError("expired", code=401, status=401, stage="auth")

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer expired", cookie=""))
    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert "无效或已过期" in result["message"]
    assert result["has_authorization"] is True
    assert result["has_cookie"] is False


def test_check_xunlei_health_network_error_does_not_raise(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError("network down", stage="network")

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer x"))
    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert "接口暂时不可用" in result["message"]
    assert "登录态已保留" in result["message"]


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda module: module.XunleiApiError(
            "method not allowed", code=405, status=405, stage="http"
        ),
        lambda module: module.XunleiApiError(
            "bad gateway", code=502, status=502, stage="http"
        ),
        lambda module: module.XunleiApiError(
            "too many requests", code=429, status=429, stage="http"
        ),
        # 5xx 响应体即使带 auth 错误码/阶段也必须优先判 unavailable
        lambda module: module.XunleiApiError(
            "expired upstream gateway", code=16, status=502, stage="auth"
        ),
        lambda module: module.XunleiApiError(
            "迅雷网盘响应解析失败（非 JSON 对象）", stage="parse"
        ),
        lambda module: module.XunleiApiError("网络请求失败", stage="network"),
    ],
)
def test_check_xunlei_health_interface_errors_are_unavailable(
    monkeypatch, error_factory
) -> None:
    """405/5xx/429/HTML/网络：判 unavailable，不能误报登录失效。"""
    module = _load_module()

    def handler(call):
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-health"}
        raise error_factory(module)

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer valid-but-unchecked", cookie=""))
    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert "接口暂时不可用" in result["message"]
    assert "登录态已保留" in result["message"]
    assert "无效或已过期" not in result["message"]
    assert result["has_authorization"] is True


def test_check_xunlei_health_captcha_405_is_unavailable(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError(
            "method not allowed", code=405, status=405, stage="captcha"
        )

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer valid-but-unchecked"))
    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert "登录态已保留" in result["message"]


def test_check_xunlei_health_405_cooldown_skips_repeated_requests(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call):
        calls.append(call)
        if _call_key(call) == "captcha":
            return {"captcha_token": "cap-health"}
        raise module.XunleiApiError(
            "method not allowed", code=405, status=405, stage="http"
        )

    _install_api(monkeypatch, module, handler)
    first = _run(module.check_xunlei_health("Bearer valid-but-unchecked"))
    assert first["stage"] == "unavailable"
    assert len(calls) == 2  # captcha + files

    second = _run(module.check_xunlei_health("Bearer valid-but-unchecked"))
    assert second["stage"] == "unavailable"
    assert "登录态已保留" in second["message"]
    assert len(calls) == 2, "405 冷却期内不应再发健康检查请求"


def test_check_xunlei_health_unexpected_error_does_not_raise(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise RuntimeError("boom")

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer x"))
    assert result["ok"] is False
    assert result["stage"] == "error"


def test_check_xunlei_health_does_not_leak_credentials(monkeypatch) -> None:
    module = _load_module()

    def handler(call):
        raise module.XunleiApiError("denied", status=403, stage="auth")

    _install_api(monkeypatch, module, handler)
    result = _run(module.check_xunlei_health("Bearer secret-auth", "xlly=secret-cookie"))
    dumped = json.dumps(result, ensure_ascii=False)
    assert "secret-auth" not in dumped
    assert "secret-cookie" not in dumped


def test_xunlei_health_with_refresh_transient_overrides_login_invalid() -> None:
    module = _load_module()

    class _TransientRefreshError(RuntimeError):
        diagnostics = {"stage": "refresh", "transient": True}

    stage, message, error, needs_relogin = module.xunlei_health_with_refresh(
        {
            "ok": False,
            "stage": "login_invalid",
            "message": "迅雷 Authorization/Cookie 无效或已过期",
            "error": "401",
        },
        _TransientRefreshError("刷新接口 502"),
    )
    assert stage == "unavailable"
    assert "暂时不可用" in message and "登录态已保留" in message
    assert "刷新失败" in message
    assert error == "401"
    assert needs_relogin is False


def test_xunlei_health_with_refresh_keeps_auth_failure_and_ok_behaviour() -> None:
    module = _load_module()
    auth_failure = {
        "ok": False,
        "stage": "login_invalid",
        "message": "迅雷 Authorization/Cookie 无效或已过期",
        "error": "4126",
    }
    stage, message, error, needs_relogin = module.xunlei_health_with_refresh(
        auth_failure, RuntimeError("refresh_token 已失效")
    )
    assert stage == "login_invalid"
    assert "刷新失败" in message and error == "4126"
    assert needs_relogin is True

    stage, message, error, needs_relogin = module.xunlei_health_with_refresh(
        {"ok": True, "stage": "ok", "message": "迅雷网盘登录正常", "error": ""},
        RuntimeError("刷新接口暂时不可用"),
    )
    assert (stage, message, error, needs_relogin) == ("ok", "迅雷网盘登录正常", "", False)


def test_xunlei_health_non_transient_refresh_with_unavailable_is_visible() -> None:
    """非瞬态 refresh 失败 + health unavailable：转 login_invalid，不能被泛型暂不可用隐藏。"""
    module = _load_module()
    stage, message, error, needs_relogin = module.xunlei_health_with_refresh(
        {
            "ok": False,
            "stage": "unavailable",
            "message": "迅雷网盘接口暂时不可用，登录态已保留，请稍后重试",
            "error": "405",
        },
        RuntimeError("refresh_token 已失效（4126）"),
    )
    assert stage == "login_invalid"
    assert needs_relogin is True
    assert "access_token 刷新失败" in message and "4126" in message
    assert "登录态已保留" not in message
    assert "重新扫码" in message
    assert error == "405"
