# tests/test_quark_client.py - 夸克网盘客户端离线单测
#
# 所有用例都不联网：
# - 高层流程 monkeypatch `quark_client._request_json`；
# - 网络层单测 monkeypatch `quark_client._http_json_once`；
# - `_sleep` 被替换为空实现，请求间隔/轮询不会真正等待。

from __future__ import annotations

import asyncio
import importlib
import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pytest


def _load_module():
    return importlib.import_module("quark_client")


def _run(coro):
    return asyncio.run(coro)


def _path(call: Dict[str, Any]) -> str:
    return urlparse(call["url"]).path


def _host(call: Dict[str, Any]) -> str:
    return urlparse(call["url"]).netloc


class _FakeJsonApi:
    """拦截 _request_json 的假网络层。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: List[Dict[str, Any]] = []

    async def __call__(
        self,
        method: str,
        url: str,
        *,
        cookie: str = "",
        params: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        call = {
            "method": str(method or "GET").upper(),
            "url": str(url),
            "cookie": str(cookie or ""),
            "params": dict(params or {}),
            "json": dict(json) if isinstance(json, dict) else json,
            "timeout": timeout,
        }
        self.calls.append(call)
        result = self.handler(call)
        if isinstance(result, BaseException):
            raise result
        return result


@pytest.fixture(autouse=True)
def _fast_quark(monkeypatch):
    """关闭请求间隔与真实 sleep，保证离线测试毫秒级完成。"""
    module = _load_module()
    monkeypatch.setattr(module, "_MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(module, "_last_request_at", 0.0)
    monkeypatch.setattr(module, "_HEALTH_405_COOLDOWN_UNTIL", 0.0)

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(module, "_sleep", _no_sleep)
    return module


def _install_fake_api(monkeypatch, module, handler) -> _FakeJsonApi:
    fake = _FakeJsonApi(handler)
    monkeypatch.setattr(module, "_request_json", fake)
    return fake


def _forbid(call: Dict[str, Any]) -> Any:
    raise AssertionError(f"unexpected quark api call: {_path(call)}")


def _install_http(monkeypatch, module, responses) -> List[Dict[str, Any]]:
    """拦截 _http_json_once，返回 (status, text, cookie_updates) 序列。"""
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


def _file_entry(fid: str, name: str, *, folder: bool = False, size: int = 1024, token: str = "") -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "fid": fid,
        "file_name": name,
        "size": size,
        "dir": folder,
        "share_fid_token": token or f"tok-{fid}",
    }
    if folder:
        entry["file_type"] = "0"
    return entry


def _make_share_ctx(**overrides: Any) -> Dict[str, Any]:
    ctx: Dict[str, Any] = {
        "provider": "quark",
        "pwd_id": "pwd123",
        "passcode": "",
        "stoken": "st-1",
        "save_dir_fid": "",
        "save_dir_name": "freedeckCY",
        "share_url": "https://pan.quark.cn/s/pwd123",
        "files": [
            {
                "fid": "f1",
                "file_name": "Game.7z",
                "size": 2048,
                "is_folder": False,
                "share_fid_token": "tok-f1",
                "pdir_fid": "0",
                "obj_category": "",
                "updated_at": 0,
            }
        ],
        "saved_fids": {},
    }
    ctx.update(overrides)
    return ctx


# ---------------------------------------------------------------------------
# 常量 / headers / 异常
# ---------------------------------------------------------------------------


def test_constants_match_quark_public_api() -> None:
    module = _load_module()
    assert module.QUARK_REFERER == "https://pan.quark.cn/"
    assert "Chrome/" in module.QUARK_UA
    # file/download 按 UA 分档：必须用官方 PC 客户端 UA，网页 UA 会被当游客档（大文件 23018）。
    assert "quark-cloud-drive/" in module.QUARK_UA
    assert "Electron/" in module.QUARK_UA
    assert module.QUARK_HOSTS["drive"] == "https://drive-pc.quark.cn"
    assert module.QUARK_HOSTS["share"] == "https://drive-h.quark.cn"
    assert module.QUARK_HOSTS["web"] == "https://pan.quark.cn"
    assert module.QUARK_SAVE_DIR_PATH == "/freedeckCY"


def test_quark_headers_contains_required_fields() -> None:
    module = _load_module()
    headers = module.quark_headers("__pus=abc; __puus=def")
    assert headers["Cookie"] == "__pus=abc; __puus=def"
    assert headers["Referer"] == "https://pan.quark.cn/"
    assert headers["User-Agent"] == module.QUARK_UA
    assert headers["Accept"].startswith("application/json")


def test_quark_headers_empty_cookie() -> None:
    module = _load_module()
    headers = module.quark_headers("")
    assert headers["Cookie"] == ""
    assert headers["Referer"] == module.QUARK_REFERER


def test_quark_api_error_fields_and_to_dict() -> None:
    module = _load_module()
    exc = module.QuarkApiError(
        "转存失败",
        code=41008,
        stage="save",
        diagnostics={"file_id": "f1"},
    )
    assert isinstance(exc, RuntimeError)
    assert exc.message == "转存失败"
    assert str(exc) == "转存失败"
    assert exc.code == 41008
    assert exc.stage == "save"
    assert exc.diagnostics == {"file_id": "f1", "stage": "save"}
    payload = exc.to_dict()
    assert payload["code"] == 41008
    assert payload["stage"] == "save"

    default = module.QuarkApiError("空诊断")
    assert default.code is None
    assert default.stage == ""
    assert default.diagnostics == {}


def test_is_quark_auth_error() -> None:
    module = _load_module()
    assert module.is_quark_auth_error(module.QuarkApiError("x", code=401, stage="auth")) is True
    assert module.is_quark_auth_error(module.QuarkApiError("登录已失效", stage="http")) is True
    assert module.is_quark_auth_error(module.QuarkApiError("boom", code=41012, stage="share_token")) is False
    assert module.is_quark_auth_error(RuntimeError("x")) is False


# ---------------------------------------------------------------------------
# 分享链接解析
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "share_url,expected",
    [
        ("https://pan.quark.cn/s/abc123def456", ("abc123def456", "")),
        ("https://pan.quark.cn/s/abc123def456?pwd=4f2a", ("abc123def456", "4f2a")),
        ("https://pan.quark.cn/s/abc123def456?pwd=4f2a#/list/share", ("abc123def456", "4f2a")),
        ("https://pan.quark.cn/s/abc123def456#/list/share", ("abc123def456", "")),
        ("https://pan.quark.cn/s/abc123def456#pwd=9a8b", ("abc123def456", "9a8b")),
        ("https://pan.quark.cn/s/abc123def456#/list/share?pwd=7c6d", ("abc123def456", "7c6d")),
        ("pan.quark.cn/s/abc123def456?pwd=zz99", ("abc123def456", "zz99")),
        ("https://www.pan.quark.cn/s/abc123def456?pwd=4f2a", ("abc123def456", "4f2a")),
        ("https://pan.quark.cn/s/abc123def456?pwd=4%66%32a", ("abc123def456", "4f2a")),
        ("  https://pan.quark.cn/s/abc123def456  ", ("abc123def456", "")),
    ],
)
def test_parse_quark_share_url_ok(_fast_quark, share_url: str, expected) -> None:
    module = _fast_quark
    assert module.parse_quark_share_url(share_url) == expected


@pytest.mark.parametrize(
    "share_url",
    [
        "",
        "   ",
        "https://example.com/s/abc123def456",
        "https://pan.quark.cn/",
        "https://pan.quark.cn/s/",
        "https://pan.quark.cn/s/ab",
        "https://pan.quark.cn/abc123def456",
        "https://pan.quark.cn/s/abc123def456?pwd=!",
    ],
)
def test_parse_quark_share_url_invalid(_fast_quark, share_url: str) -> None:
    module = _fast_quark
    with pytest.raises(module.QuarkApiError) as excinfo:
        module.parse_quark_share_url(share_url)
    assert excinfo.value.stage == "parse_share_url"


# ---------------------------------------------------------------------------
# 网络层 _request_json：成功/错误映射/重试/Cookie 轮换
# ---------------------------------------------------------------------------


def test_request_json_success_payload(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    calls = _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"status": 200, "code": 0, "data": {"fid": "dir1"}}), {})],
    )
    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/sort")
    payload = _run(module._request_json("GET", url, cookie="__puus=old", params={"pdir_fid": "0"}))

    assert payload["data"] == {"fid": "dir1"}
    assert "_cookie_updates" not in payload
    assert calls[0]["headers"]["Cookie"] == "__puus=old"
    assert calls[0]["params"]["pr"] == "ucpro"
    assert calls[0]["params"]["fr"] == "pc"
    assert calls[0]["params"]["pdir_fid"] == "0"
    assert "__t" in calls[0]["params"]
    assert calls[0]["url"] == url


def test_request_json_business_code_maps_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"status": 200, "code": 41008, "message": "需要提取码"}), {})],
    )
    url = module._api_url(module.QUARK_SHARE_HOST, "/share/sharepage/token")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("POST", url, cookie="c=1", json={"pwd_id": "abc"}))

    exc = excinfo.value
    assert exc.code == 41008
    assert exc.stage == "share_token"
    assert "需要提取码" in exc.message
    assert "分享需要提取码" in exc.message
    assert exc.diagnostics["status"] == 200
    assert exc.diagnostics["url"] == "/1/clouddrive/share/sharepage/token"
    # 诊断信息不能泄漏 query 中的敏感参数。
    dumped = json.dumps(exc.diagnostics, ensure_ascii=False)
    assert "cookie" not in dumped.lower()
    assert "pwd_id" not in dumped


def test_request_json_status_only_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"status": 500, "message": "internal"}), {})],
    )
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url, params={"task_id": "t1"}))
    assert excinfo.value.code == 500
    assert excinfo.value.stage == "task"


def test_request_json_http_401_maps_auth_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(monkeypatch, module, [(401, '{"message":"login required"}', {})])
    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/sort")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url, cookie="__puus=expired"))

    exc = excinfo.value
    assert exc.code == 401
    assert exc.stage == "auth"
    assert module.is_quark_auth_error(exc) is True


def test_request_json_http_403_maps_auth_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(monkeypatch, module, [(403, "forbidden", {})])
    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/download")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("POST", url, json={"fids": ["x"]}))
    assert excinfo.value.code == 403
    assert excinfo.value.stage == "auth"


def test_request_json_retries_on_5xx_then_success(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    sleeps: List[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(module, "_sleep", fake_sleep)
    calls = _install_http(
        monkeypatch,
        module,
        [
            (503, "busy", {}),
            (200, json.dumps({"status": 200, "code": 0, "data": {}}), {}),
        ],
    )
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    payload = _run(module._request_json("GET", url))
    assert payload["code"] == 0
    assert len(calls) == 2
    assert len(sleeps) == 1


def test_request_json_retries_on_transport_error_then_success(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    calls = _install_http(
        monkeypatch,
        module,
        [
            module.aiohttp.ClientError("conn reset"),
            (200, json.dumps({"status": 200, "code": 0}), {}),
        ],
    )
    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/sort")
    payload = _run(module._request_json("GET", url))
    assert payload["status"] == 200
    assert len(calls) == 2


def test_request_json_network_error_after_retries(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    calls = _install_http(monkeypatch, module, [module.aiohttp.ClientError("down")] * 3)
    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/sort")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url, cookie="__puus=x"))
    assert excinfo.value.code is None
    assert excinfo.value.stage == "network"
    assert len(calls) == module._REQUEST_RETRIES + 1


def test_request_json_empty_body_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(monkeypatch, module, [(200, "   ", {})])
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url))
    assert excinfo.value.stage == "empty_response"


def test_request_json_non_json_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(monkeypatch, module, [(200, "<html>login</html>", {})])
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url))
    assert excinfo.value.stage == "parse"
    assert "<html>" in excinfo.value.diagnostics["body_head"]


def test_request_json_non_object_json_error(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(monkeypatch, module, [(200, "[1, 2, 3]", {})])
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url))
    assert excinfo.value.stage == "parse"
    assert "list" in excinfo.value.message


def test_request_json_captures_rotated_cookie(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _install_http(
        monkeypatch,
        module,
        [(200, json.dumps({"status": 200, "code": 0}), {"__puus": "new-puus"})],
    )
    url = module._api_url(module.QUARK_DRIVE_HOST, "/task")
    payload = _run(module._request_json("GET", url, cookie="__puus=old-puus; a=b"))
    assert payload["_cookie_updates"] == {"__puus": "new-puus"}


class _FakeCookieValue:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakeHttpResponse:
    def __init__(
        self,
        status: int = 200,
        text: str = "",
        cookies: Optional[Dict[str, Any]] = None,
        history: Optional[List[Any]] = None,
    ):
        self.status = status
        self._text = text
        self.cookies = cookies or {}
        self.history = list(history or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self) -> str:
        return self._text


class _FakeSession:
    """假 aiohttp.ClientSession，用于覆盖 _http_json_once 的真实请求构造逻辑。"""

    last_request: Optional[Dict[str, Any]] = None
    response_factory = None

    def __init__(self, *, timeout=None, connector=None, headers=None):
        self.timeout = timeout
        self.connector = connector
        self.headers = headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def request(self, method, url, **kwargs):
        type(self).last_request = {"method": method, "url": url, **kwargs}
        return type(self).response_factory()  # type: ignore[misc]


def test_http_json_once_real_adapter_offline(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _FakeSession.response_factory = lambda: _FakeHttpResponse(
        status=200,
        text=json.dumps({"status": 200, "code": 0, "data": {"ok": True}}),
        cookies={"__puus": _FakeCookieValue("rotated")},
    )
    _FakeSession.last_request = None
    monkeypatch.setattr(module.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(module.aiohttp, "TCPConnector", lambda ssl=None: "connector")
    monkeypatch.setattr(module, "_ssl_context", lambda: None)

    url = module._api_url(module.QUARK_DRIVE_HOST, "/file/sort")
    payload = _run(
        module._request_json(
            "GET",
            url,
            cookie="__puus=old; __pus=pus1",
            params={"pdir_fid": "0"},
            timeout=7,
        )
    )

    assert payload["data"] == {"ok": True}
    assert payload["_cookie_updates"] == {"__puus": "rotated"}
    request = _FakeSession.last_request
    assert request is not None
    assert request["method"] == "GET"
    assert request["url"] == url
    assert request["params"]["pr"] == "ucpro"
    assert request["params"]["pdir_fid"] == "0"
    assert request["json"] is None
    assert request["allow_redirects"] is True
    assert request["headers"]["Cookie"] == "__puus=old; __pus=pus1"
    assert request["headers"]["Referer"] == module.QUARK_REFERER
    assert request["headers"]["User-Agent"] == module.QUARK_UA


def test_extract_cookie_updates_merges_redirect_history():
    """302 上的 Set-Cookie 也必须进入轮换（response.cookies 只含最终响应）。"""
    module = _load_module()
    history = _FakeHttpResponse(
        status=302,
        cookies={"__puus": _FakeCookieValue("from-302"), "__uid": _FakeCookieValue("42")},
    )
    final = _FakeHttpResponse(
        status=200,
        cookies={"__puus": _FakeCookieValue("from-final"), "ctoken": _FakeCookieValue("ctoken-final")},
        history=[history],
    )
    updates = module._extract_cookie_updates(final)
    assert updates == {
        "__puus": "from-final",
        "__uid": "42",
        "ctoken": "ctoken-final",
    }


def test_http_json_once_real_redirect_collects_302_cookie(_fast_quark):
    """真实 aiohttp 302 跟随：history 上的 __puus 必须被 _http_json_once 收下。"""
    import aiohttp.web as web

    module = _fast_quark

    async def scenario():
        async def start(request):
            raise web.HTTPFound(
                "/final", headers={"Set-Cookie": "__puus=from-302; Path=/; HttpOnly"}
            )

        async def final(request):
            return web.json_response(
                {"status": 200, "code": 0},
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
        try:
            return await module._http_json_once(
                "GET",
                f"http://127.0.0.1:{port}/start",
                headers={},
                params=None,
                json_body=None,
                timeout=5,
            )
        finally:
            await runner.cleanup()

    status, _body, updates = _run(scenario())
    assert status == 200
    assert updates.get("__puus") == "from-302"
    assert updates.get("ctoken") == "from-final"


def test_http_json_once_real_adapter_maps_401(_fast_quark, monkeypatch) -> None:
    module = _fast_quark
    _FakeSession.response_factory = lambda: _FakeHttpResponse(status=401, text='{"message":"login"}')
    _FakeSession.last_request = None
    monkeypatch.setattr(module.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(module.aiohttp, "TCPConnector", lambda ssl=None: None)
    monkeypatch.setattr(module, "_ssl_context", lambda: None)

    url = module._api_url(module.QUARK_WEB_HOST, "/member")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module._request_json("GET", url, cookie="__puus=expired"))
    assert excinfo.value.code == 401
    assert excinfo.value.stage == "auth"
    assert excinfo.value.diagnostics["status"] == 401


# ---------------------------------------------------------------------------
# 分享解析 resolve_quark_share
# ---------------------------------------------------------------------------


def _share_handler(
    calls: List[Dict[str, Any]],
    *,
    detail_pages: List[Dict[str, Any]],
    token: Optional[Dict[str, Any]] = None,
):
    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            return token or {"status": 200, "code": 0, "data": {"stoken": "st-1", "title": "Demo Share"}}
        if path.endswith("/share/sharepage/detail"):
            page = int(call["params"].get("_page", "1"))
            if page <= len(detail_pages):
                return detail_pages[page - 1]
            return {"status": 200, "code": 0, "data": {"list": []}}
        raise AssertionError(f"unexpected path: {path}")

    return handler


def test_resolve_quark_share_paginates_detail_and_expands_folders(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    pages = {
        ("0", "1"): {
            "status": 200,
            "code": 0,
            "data": {
                "list": [
                    _file_entry("f1", "Game.7z"),
                    _file_entry("d1", "extras", folder=True, size=0),
                ]
            },
            "metadata": {"_total": 3, "_page": 1},
        },
        ("0", "2"): {
            "status": 200,
            "code": 0,
            "data": {"list": [_file_entry("f2", "readme.txt", size=12)]},
            "metadata": {"_total": 3},
        },
        ("d1", "1"): {
            "status": 200,
            "code": 0,
            "data": {
                "list": [
                    _file_entry("f3", "note.txt", size=5),
                    _file_entry("d2", "inner", folder=True, size=0),
                ]
            },
            "metadata": {"_total": 2},
        },
        ("d2", "1"): {
            "status": 200,
            "code": 0,
            "data": {"list": [_file_entry("f4", "deep.bin", size=7)]},
            "metadata": {"_total": 1},
        },
    }

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            return {"status": 200, "code": 0, "data": {"stoken": "st-1", "title": "Demo Share"}}
        if path.endswith("/share/sharepage/detail"):
            parent = str(call["params"].get("pdir_fid") or "0")
            page = str(call["params"].get("_page") or "1")
            if (parent, page) in pages:
                return pages[(parent, page)]
            return {"status": 200, "code": 0, "data": {"list": []}}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)

    resolved, share_ctx = _run(
        module.resolve_quark_share(
            "https://pan.quark.cn/s/abc123def456?pwd=4f2a",
            "__pus=x",
            page_size=2,
        )
    )

    assert resolved.share_code == "abc123def456"
    assert resolved.share_id == "abc123def456"
    assert resolved.pwd == "4f2a"
    # 根目录分页 + 递归展开：folder 条目保留，后代 file 追加在后。
    assert [item.file_id for item in resolved.files] == ["f1", "d1", "f2", "f3", "d2", "f4"]
    assert [item.is_folder for item in resolved.files] == [False, True, False, False, True, False]
    by_id = {item.file_id: item for item in resolved.files}
    assert by_id["d1"].path == "extras"
    assert by_id["d1"].folder_path == ""
    assert by_id["f3"].name == "note.txt"
    assert by_id["f3"].path == "extras/note.txt"
    assert by_id["f3"].folder_path == "extras/"
    assert by_id["d2"].path == "extras/inner"
    assert by_id["f4"].path == "extras/inner/deep.bin"
    assert by_id["f4"].folder_path == "extras/inner/"
    assert resolved.diagnostics["provider"] == "quark"
    assert resolved.diagnostics["title"] == "Demo Share"
    assert resolved.diagnostics["pages"] == 4
    assert resolved.diagnostics["entries"] == 6
    assert resolved.diagnostics["files"] == 4
    assert resolved.diagnostics["folders"] == 2
    assert resolved.diagnostics["recursive"] is True
    assert resolved.diagnostics["truncated"] is False

    assert share_ctx["provider"] == "quark"
    assert share_ctx["pwd_id"] == "abc123def456"
    assert share_ctx["passcode"] == "4f2a"
    assert share_ctx["stoken"] == "st-1"
    assert share_ctx["save_dir_fid"] == ""
    assert share_ctx["save_dir_name"] == "freedeckCY"
    assert share_ctx["saved_fids"] == {}
    assert share_ctx["files"][0]["share_fid_token"] == "tok-f1"
    assert share_ctx["files"][3]["share_fid_token"] == "tok-f3"
    assert share_ctx["total"] == 6

    # token 请求体、detail query 与分页参数都要正确。
    assert calls[0]["method"] == "POST"
    assert calls[0]["json"] == {"pwd_id": "abc123def456", "passcode": "4f2a", "support_visit_limit_private_share": True}
    detail_calls = [call for call in calls if _path(call).endswith("/share/sharepage/detail")]
    assert len(detail_calls) == 4
    assert detail_calls[0]["params"]["stoken"] == "st-1"
    assert detail_calls[0]["params"]["pdir_fid"] == "0"
    assert detail_calls[0]["params"]["_size"] == "2"
    assert detail_calls[0]["params"]["_page"] == "1"
    assert detail_calls[1]["params"]["_page"] == "2"
    assert [call["params"]["pdir_fid"] for call in detail_calls] == ["0", "0", "d1", "d2"]
    for call in detail_calls:
        assert call["params"]["stoken"] == "st-1"


def test_resolve_quark_share_expands_root_folder_only_share(monkeypatch) -> None:
    """现网大量分享根目录只有一个 folder：必须展开，否则下载前就报「不支持文件夹」。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            return {"status": 200, "code": 0, "data": {"stoken": "st-1", "title": "Sakura Wars"}}
        if path.endswith("/share/sharepage/detail"):
            if str(call["params"].get("pdir_fid") or "0") == "0":
                return {
                    "status": 200,
                    "code": 0,
                    "data": {"list": [_file_entry("root-folder", "Sakura Wars", folder=True, size=0)]},
                    "metadata": {"_total": 1},
                }
            return {
                "status": 200,
                "code": 0,
                "data": {
                    "list": [
                        _file_entry("part1", "Sakura Wars.part01.rar", size=100),
                        _file_entry("part2", "Sakura Wars.part02.rar", size=200),
                    ]
                },
                "metadata": {"_total": 2},
            }
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    resolved, share_ctx = _run(module.resolve_quark_share("https://pan.quark.cn/s/abc123def456", "__pus=x"))

    assert [item.file_id for item in resolved.files] == ["root-folder", "part1", "part2"]
    assert [item.is_folder for item in resolved.files] == [True, False, False]
    files_only = [item for item in resolved.files if not item.is_folder]
    assert [item.name for item in files_only] == ["Sakura Wars.part01.rar", "Sakura Wars.part02.rar"]
    assert files_only[0].path == "Sakura Wars/Sakura Wars.part01.rar"
    assert files_only[0].folder_path == "Sakura Wars/"
    assert share_ctx["files"][1]["fid"] == "part1"
    assert share_ctx["files"][1]["share_fid_token"] == "tok-part1"
    # 子文件 detail 请求使用 root-folder 作为 pdir_fid
    detail_parents = [
        call["params"]["pdir_fid"] for call in calls if _path(call).endswith("/share/sharepage/detail")
    ]
    assert detail_parents == ["0", "root-folder"]


def test_resolve_quark_share_respects_max_files_limit(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            return {"status": 200, "code": 0, "data": {"stoken": "st-1"}}
        if str(call["params"].get("pdir_fid") or "0") == "0":
            return {
                "status": 200,
                "code": 0,
                "data": {"list": [_file_entry("d1", "big", folder=True, size=0)]},
                "metadata": {"_total": 1},
            }
        return {
            "status": 200,
            "code": 0,
            "data": {"list": [_file_entry("c1", "a.bin"), _file_entry("c2", "b.bin")]},
            "metadata": {"_total": 2},
        }

    _install_fake_api(monkeypatch, module, handler)
    resolved, share_ctx = _run(
        module.resolve_quark_share("https://pan.quark.cn/s/abc123def456", max_files=2)
    )
    assert [item.file_id for item in resolved.files] == ["d1", "c1"]
    assert resolved.diagnostics["truncated"] is True
    assert share_ctx["truncated"] is True


def test_resolve_quark_share_empty_list_raises(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    _install_fake_api(
        monkeypatch,
        module,
        _share_handler(calls, detail_pages=[{"status": 200, "code": 0, "data": {"list": []}}]),
    )
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.resolve_quark_share("https://pan.quark.cn/s/abc123def456"))
    assert excinfo.value.stage == "share_detail"
    assert "为空" in excinfo.value.message


def test_resolve_quark_share_missing_stoken_raises(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    _install_fake_api(
        monkeypatch,
        module,
        _share_handler(
            calls,
            detail_pages=[],
            token={"status": 200, "code": 0, "data": {"stoken": ""}},
        ),
    )
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.resolve_quark_share("https://pan.quark.cn/s/abc123def456"))
    assert excinfo.value.stage == "share_token"


def test_resolve_quark_share_business_error_propagates_without_host_fallback(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        return module.QuarkApiError("提取码错误", code=41007, stage="share_token")

    _install_fake_api(monkeypatch, module, handler)
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.resolve_quark_share("https://pan.quark.cn/s/abc123def456?pwd=bad1"))
    assert excinfo.value.code == 41007
    assert len(calls) == 1


def test_resolve_quark_share_falls_back_share_host_on_404(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Any:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            if _host(call) == "drive-h.quark.cn":
                return module.QuarkApiError("not found", code=404, stage="http")
            return {"status": 200, "code": 0, "data": {"stoken": "st-fb"}}
        if path.endswith("/share/sharepage/detail"):
            return {"status": 200, "code": 0, "data": {"list": [_file_entry("f1", "a.bin")]}, "metadata": {"_total": 1}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    resolved, share_ctx = _run(module.resolve_quark_share("https://pan.quark.cn/s/abc123def456"))

    assert len(resolved.files) == 1
    assert share_ctx["stoken"] == "st-fb"
    assert _host(calls[0]) == "drive-h.quark.cn"
    assert _host(calls[1]) == "drive.quark.cn"


def test_resolve_quark_share_applies_rotated_cookie(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/token"):
            return {
                "status": 200,
                "code": 0,
                "data": {"stoken": "st-1"},
                "_cookie_updates": {"__puus": "rotated-puus"},
            }
        if path.endswith("/share/sharepage/detail"):
            if "__puus=rotated-puus" not in call["cookie"]:
                raise AssertionError(f"cookie not rotated: {call['cookie']}")
            return {"status": 200, "code": 0, "data": {"list": [_file_entry("f1", "a.bin")]}, "metadata": {"_total": 1}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    resolved, share_ctx = _run(
        module.resolve_quark_share("https://pan.quark.cn/s/abc123def456", "__puus=old-puus")
    )
    assert resolved.share_code == "abc123def456"
    assert len(calls) == 2
    assert "__puus=old-puus" in calls[0]["cookie"]
    # 轮换后的新 Cookie 留在内存 ctx，供同一次安装的 fetch 继续使用（不会落盘）。
    assert "__puus=rotated-puus" in share_ctx["_cookie"]
    assert share_ctx["_credentials_updated"] == {"cookie": share_ctx["_cookie"]}
    assert resolved.diagnostics["cookie_rotated"] is True


def test_fetch_quark_download_url_prefers_rotated_cookie_from_ctx(monkeypatch) -> None:
    """解析阶段轮换的 __puus 必须带进转存/取链，否则 store 里的旧 Cookie 会 401。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/save"):
            assert "__puus=rotated-new" in call["cookie"]
            return {"status": 200, "code": 0, "data": {"task_id": "task-1"}}
        if path.endswith("/task"):
            return {
                "status": 200,
                "code": 0,
                "data": {"status": 2, "save_as": {"save_as_top_fids": ["saved-1"]}},
            }
        if path.endswith("/file/download"):
            assert "__puus=rotated-new" in call["cookie"]
            return {"status": 200, "code": 0, "data": [{"fid": "saved-1", "download_url": "https://dl.example/r"}]}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(save_dir_fid="dir-1")
    share_ctx["_cookie"] = "__pus=seed; __puus=rotated-new"
    url = _run(
        module.fetch_quark_download_url(
            "__pus=seed; __puus=store-old", share_ctx, "f1", "Game.7z"
        )
    )
    assert url == "https://dl.example/r"
    assert calls and all("__puus=rotated-new" in call["cookie"] for call in calls)
    assert share_ctx["saved_fids"] == {"f1": "saved-1"}


def test_fetch_quark_download_url_save_tries_drive_pc_first(monkeypatch) -> None:
    """转存走 drive-pc 优先（quark-auto-save / ym-pan 口径），不再先打 drive-h。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-1"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": ["saved-1"]}}}
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"fid": "saved-1", "download_url": "https://dl.example/d"}]}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)
    url = _run(module.fetch_quark_download_url("cookie-1", _make_share_ctx(), "f1"))
    assert url == "https://dl.example/d"
    save_call = next(call for call in calls if _path(call).endswith("/share/sharepage/save"))
    assert _host(save_call) == "drive-pc.quark.cn"
    # 后续任务轮询/取链也必须留在 drive-pc
    assert _host(next(call for call in calls if _path(call).endswith("/task"))) == "drive-pc.quark.cn"
    assert _host(next(call for call in calls if _path(call).endswith("/file/download"))) == "drive-pc.quark.cn"


def test_fetch_quark_download_url_save_falls_back_when_drive_pc_404(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/save"):
            if _host(call) == "drive-pc.quark.cn":
                return module.QuarkApiError("not found", code=404, stage="http")
            return {"status": 200, "code": 0, "data": {"task_id": "task-1"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": ["saved-1"]}}}
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"fid": "saved-1", "download_url": "https://dl.example/fb"}]}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)
    url = _run(
        module.fetch_quark_download_url(
            "cookie-1", _make_share_ctx(save_dir_fid="dir-1"), "f1"
        )
    )
    assert url == "https://dl.example/fb"
    save_hosts = [_host(call) for call in calls if _path(call).endswith("/share/sharepage/save")]
    assert save_hosts == ["drive-pc.quark.cn", "drive-h.quark.cn"]


# ---------------------------------------------------------------------------
# 转存 + 任务轮询 + 直链 fetch_quark_download_url
# ---------------------------------------------------------------------------


def test_fetch_quark_download_url_full_flow(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-1"}}
        if path.endswith("/task"):
            retry = int(call["params"].get("retry_index", "0"))
            if retry == 0:
                return {"status": 200, "code": 0, "data": {"status": 1}}
            return {
                "status": 200,
                "code": 0,
                "data": {"status": 2, "save_as": {"save_as_top_fids": ["saved-1"]}},
            }
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"fid": "saved-1", "download_url": "https://dl.example/game"}]}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    url = _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))

    assert url == "https://dl.example/game"
    assert share_ctx["save_dir_fid"] == "dir-1"
    assert share_ctx["saved_fids"] == {"f1": "saved-1"}
    assert share_ctx["save_task_id"] == "task-1"

    paths = [_path(call) for call in calls]
    assert paths[0].endswith("/file/sort")
    assert paths[1].endswith("/1/clouddrive/file")
    assert paths[2].endswith("/share/sharepage/save")
    assert paths[3].endswith("/task")
    assert paths[4].endswith("/task")
    assert paths[5].endswith("/file/download")

    save_call = calls[2]
    assert save_call["json"]["fid_list"] == ["f1"]
    assert save_call["json"]["fid_token_list"] == ["tok-f1"]
    assert save_call["json"]["to_pdir_fid"] == "dir-1"
    assert save_call["json"]["pwd_id"] == "pwd123"
    assert save_call["json"]["stoken"] == "st-1"
    assert save_call["json"]["scene"] == "link"

    download_call = calls[5]
    assert download_call["json"] == {"fids": ["saved-1"]}


def test_fetch_quark_download_url_reuses_existing_dir_and_task_saves(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-2"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2, "save_as_top_fids": ["saved-2"]}}
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"download_url": "https://dl.example/2"}]}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(save_dir_fid="dir-existing")
    url = _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1", "Game.7z"))

    assert url == "https://dl.example/2"
    assert share_ctx["saved_fids"] == {"f1": "saved-2"}
    assert all(not _path(call).endswith("/file/sort") for call in calls)
    assert all(not _path(call).endswith("/1/clouddrive/file") for call in calls)


def test_fetch_quark_download_url_existing_root_dir_reused(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/file/sort"):
            return {
                "status": 200,
                "code": 0,
                "data": {"list": [{"fid": "dir-9", "file_name": "freedeckCY", "dir": True}]},
            }
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "t"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": ["s"]}}}
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"download_url": "https://dl.example/3"}]}
        raise AssertionError(f"unexpected path: {path}")

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    url = _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))

    assert url == "https://dl.example/3"
    assert share_ctx["save_dir_fid"] == "dir-9"
    assert all(not _path(call).endswith("/1/clouddrive/file") for call in calls)


def test_fetch_quark_download_url_uses_cached_saved_fid(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        if _path(call).endswith("/file/download"):
            return {
                "status": 200,
                "code": 0,
                "data": [{"fid": "saved-cached", "download_url": "https://dl.example/cached"}],
            }
        raise AssertionError(f"unexpected path: {_path(call)}")

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(save_dir_fid="dir-x", saved_fids={"f1": "saved-cached"})
    url = _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))

    assert url == "https://dl.example/cached"
    assert len(calls) == 1


def test_fetch_quark_download_url_folder_rejected(monkeypatch) -> None:
    module = _load_module()
    _install_fake_api(monkeypatch, module, _forbid)
    share_ctx = _make_share_ctx(
        files=[{"fid": "d1", "file_name": "extras", "size": 0, "is_folder": True, "share_fid_token": ""}]
    )
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "d1"))
    assert excinfo.value.stage == "download"
    assert "文件夹" in excinfo.value.message


def test_fetch_quark_download_url_unknown_file(monkeypatch) -> None:
    module = _load_module()
    _install_fake_api(monkeypatch, module, _forbid)
    share_ctx = _make_share_ctx()
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "missing"))
    assert excinfo.value.stage == "download"
    assert "未找到" in excinfo.value.message


def test_fetch_quark_download_url_invalid_context(monkeypatch) -> None:
    module = _load_module()
    _install_fake_api(monkeypatch, module, _forbid)
    share_ctx = _make_share_ctx(stoken="")
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert excinfo.value.stage == "download"
    assert "不完整" in excinfo.value.message


def test_fetch_quark_download_url_missing_share_fid_token(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        if _path(call).endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if _path(call).endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        raise AssertionError(_path(call))

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(
        files=[
            {
                "fid": "f1",
                "file_name": "Game.7z",
                "size": 1,
                "is_folder": False,
                "share_fid_token": "",
            }
        ]
    )
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert excinfo.value.stage == "save"
    assert "share_fid_token" in excinfo.value.message
    assert all(not _path(call).endswith("/share/sharepage/save") for call in calls)


def test_fetch_quark_download_url_save_missing_task_id(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert excinfo.value.stage == "save"
    assert "task_id" in excinfo.value.message


def test_fetch_quark_download_url_task_failure(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-fail"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 3, "message": "容量不足", "code": 23000}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    exc = excinfo.value
    assert exc.stage == "save"
    assert exc.code == 23000
    assert "容量不足" in exc.message
    assert exc.diagnostics["task_id"] == "task-fail"


def test_fetch_quark_download_url_task_poll_timeout(monkeypatch) -> None:
    module = _load_module()
    monkeypatch.setattr(module, "_TASK_MAX_POLLS", 2)

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/file/sort"):
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-slow"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 1}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert "轮询超时" in excinfo.value.message
    assert excinfo.value.diagnostics["polls"] == 2


def test_fetch_quark_download_url_task_without_save_as_falls_back_to_listing(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/file/sort"):
            if call["params"].get("pdir_fid") == "dir-1":
                return {
                    "status": 200,
                    "code": 0,
                    "data": {"list": [{"fid": "saved-fallback", "file_name": "Game.7z", "dir": False}]},
                }
            return {"status": 200, "code": 0, "data": {"list": []}}
        if path.endswith("/file"):
            return {"status": 200, "code": 0, "data": {"fid": "dir-1"}}
        if path.endswith("/share/sharepage/save"):
            return {"status": 200, "code": 0, "data": {"task_id": "task-3"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2}}
        if path.endswith("/file/download"):
            return {
                "status": 200,
                "code": 0,
                "data": [{"fid": "saved-fallback", "download_url": "https://dl.example/fb"}],
            }
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx()
    url = _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert url == "https://dl.example/fb"
    assert share_ctx["saved_fids"] == {"f1": "saved-fallback"}


def test_fetch_quark_download_url_missing_download_url(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        path = _path(call)
        if path.endswith("/file/download"):
            return {"status": 200, "code": 0, "data": []}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(save_dir_fid="dir-x", saved_fids={"f1": "saved-x"})
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert excinfo.value.stage == "download"
    assert "download_url" in excinfo.value.message


def test_fetch_quark_download_url_malformed_download_url(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        if _path(call).endswith("/file/download"):
            return {"status": 200, "code": 0, "data": [{"download_url": "ftp://bad/x"}]}
        raise AssertionError(_path(call))

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(save_dir_fid="dir-x", saved_fids={"f1": "saved-x"})
    with pytest.raises(module.QuarkApiError) as excinfo:
        _run(module.fetch_quark_download_url("cookie-1", share_ctx, "f1"))
    assert excinfo.value.stage == "download"
    assert "格式异常" in excinfo.value.message


# ---------------------------------------------------------------------------
# 清理 cleanup_quark_transfer
# ---------------------------------------------------------------------------


def test_cleanup_quark_transfer_success(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/file/delete"):
            return {"status": 200, "code": 0, "data": {"task_id": "del-task"}}
        if path.endswith("/task"):
            return {"status": 200, "code": 0, "data": {"status": 2}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(saved_fids={"f1": "s1", "f2": "s2"})
    result = _run(module.cleanup_quark_transfer("cookie-1", share_ctx))

    assert result == {"ok": True, "deleted": 2, "error": ""}
    assert share_ctx["saved_fids"] == {}
    assert calls[0]["json"]["action_type"] == 2
    assert calls[0]["json"]["filelist"] == ["s1", "s2"]
    assert calls[0]["json"]["exclude_fids"] == []


def test_cleanup_quark_transfer_no_saved_files(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    _install_fake_api(monkeypatch, module, lambda call: calls.append(call))
    share_ctx = _make_share_ctx(saved_fids={})
    result = _run(module.cleanup_quark_transfer("cookie-1", share_ctx))
    assert result == {"ok": True, "deleted": 0, "error": ""}
    assert calls == []


def test_cleanup_quark_transfer_failure_does_not_raise(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        return module.QuarkApiError("删除失败", code=41010, stage="delete")

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(saved_fids={"f1": "s1"})
    result = _run(module.cleanup_quark_transfer("cookie-1", share_ctx))

    assert result["ok"] is False
    assert result["deleted"] == 0
    assert "删除失败" in result["error"]
    # 失败时保留 saved_fids，便于调用方重试清理。
    assert share_ctx["saved_fids"] == {"f1": "s1"}


def test_cleanup_quark_transfer_accepts_list_shape(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        if _path(call).endswith("/file/delete"):
            return {"status": 200, "code": 0, "data": {}}
        raise AssertionError(_path(call))

    _install_fake_api(monkeypatch, module, handler)
    share_ctx = _make_share_ctx(saved_fids=["s1", "s2", "s1"])
    result = _run(module.cleanup_quark_transfer("cookie-1", share_ctx))
    assert result["ok"] is True
    assert result["deleted"] == 2
    assert calls[0]["json"]["filelist"] == ["s1", "s2"]


# ---------------------------------------------------------------------------
# 健康检查 check_quark_health
# ---------------------------------------------------------------------------


def test_check_quark_health_empty_cookie_offline(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []
    _install_fake_api(monkeypatch, module, lambda call: calls.append(call))
    result = _run(module.check_quark_health(""))
    assert result["ok"] is False
    assert result["stage"] == "login"
    assert result["error"]
    assert calls == []


def test_check_quark_health_member_ok_with_nickname(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Dict[str, Any]:
        calls.append(call)
        path = _path(call)
        if path.endswith("/member"):
            return {
                "status": 200,
                "code": 0,
                "data": {"member_type": "NORMAL", "total_capacity": 100, "use_capacity": 25},
            }
        if path.endswith("/account/info"):
            return {"status": 200, "code": 0, "data": {"nickname": "夸克用户"}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=valid"))
    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result["user"] == "夸克用户"
    assert result["member_type"] == "NORMAL"
    assert result["total_capacity"] == 100
    assert result["use_capacity"] == 25
    assert result["error"] == ""


def test_check_quark_health_member_ok_account_fails(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        if _path(call).endswith("/member"):
            return {"status": 200, "code": 0, "data": {"member_type": "SUPER_VIP"}}
        return RuntimeError("account endpoint down")

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=valid"))
    assert result["ok"] is True
    assert result["user"] == ""


def test_check_quark_health_401_returns_false_without_raising(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        return module.QuarkApiError("登录已失效", code=401, stage="auth")

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=expired"))
    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert "登录" in result["message"]
    assert result["error"]


def test_check_quark_health_member_fails_account_ok(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        path = _path(call)
        if path.endswith("/member"):
            return module.QuarkApiError("member 404", code=404, stage="http")
        if path.endswith("/account/info"):
            return {"status": 200, "code": 0, "data": {"nickname": "备用用户"}}
        raise AssertionError(path)

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=valid"))
    assert result["ok"] is True
    assert result["user"] == "备用用户"


def test_check_quark_health_network_error_returns_false(monkeypatch) -> None:
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        return module.QuarkApiError("网络请求失败", stage="network")

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=valid"))
    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert "接口暂时不可用" in result["message"]
    assert "登录态已保留" in result["message"]
    assert result["error"]


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda module: module.QuarkApiError(
            "method not allowed", code=405, stage="http", diagnostics={"status": 405}
        ),
        lambda module: module.QuarkApiError(
            "bad gateway", code=502, stage="http", diagnostics={"status": 502}
        ),
        lambda module: module.QuarkApiError(
            "too many requests", code=429, stage="http", diagnostics={"status": 429}
        ),
        # 5xx 响应体即使带 login/auth 字样也必须优先判 unavailable
        lambda module: module.QuarkApiError("upstream login gateway error", code=500, stage="auth"),
        lambda module: module.QuarkApiError("夸克网盘响应解析失败（非 JSON）", stage="parse"),
        lambda module: module.QuarkApiError("夸克网盘响应体为空", stage="empty_response"),
    ],
)
def test_check_quark_health_interface_errors_are_unavailable(
    monkeypatch, error_factory
) -> None:
    """405/5xx/429/HTML/网络：判 unavailable，绝不能提示 Cookie 失效。"""
    module = _load_module()

    def handler(call: Dict[str, Any]) -> Any:
        raise error_factory(module)

    _install_fake_api(monkeypatch, module, handler)
    result = _run(module.check_quark_health("__puus=valid"))
    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert "接口暂时不可用" in result["message"]
    assert "登录态已保留" in result["message"]
    assert "过期" not in result["message"] and "失效" not in result["message"]
    assert "__puus" not in json.dumps(result, ensure_ascii=False)


def test_check_quark_health_405_cooldown_skips_repeated_requests(monkeypatch) -> None:
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Any:
        calls.append(call)
        raise module.QuarkApiError(
            "method not allowed", code=405, stage="http", diagnostics={"status": 405}
        )

    _install_fake_api(monkeypatch, module, handler)
    first = _run(module.check_quark_health("__puus=valid"))
    assert first["stage"] == "unavailable"
    assert len(calls) == 2  # /member + /account/info 兜底

    second = _run(module.check_quark_health("__puus=valid"))
    assert second["stage"] == "unavailable"
    assert "登录态已保留" in second["message"]
    assert len(calls) == 2, "405 冷却期内不应再发健康检查请求"


def test_check_quark_health_member_405_fallback_unavailable_sets_cooldown(monkeypatch) -> None:
    """首次 /member 405 + 兜底 5xx：仍要记住 405 并设置冷却（此前会丢）。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Any:
        calls.append(call)
        if _path(call).endswith("/member"):
            raise module.QuarkApiError(
                "method not allowed", code=405, stage="http", diagnostics={"status": 405}
            )
        raise module.QuarkApiError(
            "bad gateway", code=502, stage="http", diagnostics={"status": 502}
        )

    _install_fake_api(monkeypatch, module, handler)
    first = _run(module.check_quark_health("__puus=valid"))
    assert first["stage"] == "unavailable"
    assert len(calls) == 2  # /member 405 + /account/info 502

    second = _run(module.check_quark_health("__puus=valid"))
    assert second["stage"] == "unavailable"
    assert len(calls) == 2, "兜底也失败后应沿用首次 /member 405 的冷却"


def test_check_quark_health_member_405_fallback_login_invalid_not_hidden(monkeypatch) -> None:
    """兜底明确 401 时仍要报 login_invalid，不能被 405 冷却掩盖。"""
    module = _load_module()
    calls: List[Dict[str, Any]] = []

    def handler(call: Dict[str, Any]) -> Any:
        calls.append(call)
        if _path(call).endswith("/member"):
            raise module.QuarkApiError(
                "method not allowed", code=405, stage="http", diagnostics={"status": 405}
            )
        raise module.QuarkApiError("登录已失效", code=401, stage="auth")

    _install_fake_api(monkeypatch, module, handler)
    first = _run(module.check_quark_health("__puus=expired"))
    assert first["stage"] == "login_invalid"
    second = _run(module.check_quark_health("__puus=expired"))
    assert second["stage"] == "login_invalid"
    assert len(calls) == 4, "兜底明确登录失效时不应进入 405 冷却"
