"""tianyi_share_resolver.py 纯 Python 分享解析兜底的离线测试。

覆盖：URL 解析、响应体类型/JSON/JSONP、深层字段提取、shareId 文本提取、
文件列表映射、完整兜底链（含提取码分支）、HTML/最终 URL 兜底、失败诊断、
网络错误映射、JS 兼容信封、TLS 复用与降级、无 Node 依赖。

所有用例都在本地 mock / 假会话上运行，不访问真实天翼服务。
"""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest

import tianyi_share_resolver as resolver

SHARE_URL = "https://cloud.189.cn/t/Share123?pwd=abcd"
NO_PWD_URL = "https://cloud.189.cn/t/NoPwd5678"
SENTINEL_SESSION = object()


def _run(coro):
    return asyncio.run(coro)


def _response(url: str, text: str = "", *, status: int = 200, final_url: str = "") -> dict:
    """构造与 request_text 返回结构一致的假响应。"""
    return {
        "status": status,
        "url": final_url or url,
        "text": text,
        "body_type": resolver.detect_body_type(text),
        "payload": resolver.parse_json_like(text),
    }


class _FakeHttp:
    """替换模块级 request_text 的离线假实现，并记录所有调用。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def __call__(self, url, cookie, extra_headers=None, *, session=None, timeout=None):
        self.calls.append(
            {"url": url, "cookie": cookie, "headers": dict(extra_headers or {}), "session": session}
        )
        return self.handler(url, cookie, extra_headers)


def _install_http(monkeypatch, handler) -> _FakeHttp:
    fake = _FakeHttp(handler)
    monkeypatch.setattr(resolver, "request_text", fake)
    return fake


def _branch_handler(*, check_text=None, info_text="", info_final_url="", list_text="", list_status=200):
    """按路径分派 checkAccessCode / getShareInfoByCodeV2 / listShareDir。"""

    def handler(url, cookie, extra_headers):
        if "checkAccessCode" in url:
            return _response(url, check_text if check_text is not None else '{"shareId":"CHECK1234"}')
        if "getShareInfoByCodeV2" in url:
            return _response(url, info_text, final_url=info_final_url)
        if "listShareDir" in url:
            return _response(url, list_text, status=list_status)
        raise AssertionError(f"unexpected url: {url}")

    return handler


# ---------------------------------------------------------------------------
# 1) URL 解析
# ---------------------------------------------------------------------------


def test_parse_share_url_t_link_with_pwd() -> None:
    link = resolver.parse_share_url(SHARE_URL)
    assert isinstance(link, resolver.ShareLink)
    assert link.share_code == "Share123"
    assert link.pwd == "abcd"
    assert link.host == "cloud.189.cn"
    assert link.to_dict() == {
        "share_url": SHARE_URL,
        "host": "cloud.189.cn",
        "share_code": "Share123",
        "pwd": "abcd",
    }


def test_parse_share_url_www_host_without_pwd() -> None:
    link = resolver.parse_share_url("https://www.cloud.189.cn/t/NoPwd5678")
    assert link.host == "www.cloud.189.cn"
    assert link.share_code == "NoPwd5678"
    assert link.pwd == ""


def test_parse_share_url_supports_web_share_code_format() -> None:
    """网页端 /web/share?code= 格式是 Python 版扩展支持。"""
    link = resolver.parse_share_url("https://cloud.189.cn/web/share?code=WebCode99&pwd=7788")
    assert link.share_code == "WebCode99"
    assert link.pwd == "7788"


@pytest.mark.parametrize(
    ("share_url", "expected_code"),
    [
        ("   ", "share_url_empty"),
        ("not-a-url", "share_url_invalid"),
        ("https://", "share_url_invalid"),
        ("ftp://cloud.189.cn/t/Abc12345", "share_url_invalid"),
        ("https://example.com/t/Abc12345", "share_host_invalid"),
        ("https://cloud.189.cn/abc", "share_path_invalid"),
        ("https://cloud.189.cn/t/", "share_path_invalid"),
        ("https://cloud.189.cn/web/share", "share_path_invalid"),
    ],
)
def test_parse_share_url_rejects_invalid_input(share_url: str, expected_code: str) -> None:
    with pytest.raises(resolver.ShareResolveError) as excinfo:
        resolver.parse_share_url(share_url)
    assert excinfo.value.code == expected_code


# ---------------------------------------------------------------------------
# 2) 响应体类型 / JSON / JSONP / 深层提取
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "empty"),
        ("   \n\t ", "empty"),
        ('{"a": 1}', "json"),
        ("[1, 2]", "json"),
        ('cb({"a": 1});', "jsonp"),
        ("<!DOCTYPE html><html><body>x</body></html>", "html"),
        ("<html>plain</html>", "html"),
        ("<root><a>1</a></root>", "xml"),
        ("plain text", "text"),
    ],
)
def test_detect_body_type(text: str, expected: str) -> None:
    assert resolver.detect_body_type(text) == expected


def test_parse_json_like_handles_json_and_jsonp() -> None:
    assert resolver.parse_json_like('{"shareId": "Sid1234"}') == {"shareId": "Sid1234"}
    assert resolver.parse_json_like('cb({"shareId": "Sid1234"});') == {"shareId": "Sid1234"}
    assert resolver.parse_json_like("not-json") is None
    assert resolver.parse_json_like("") is None
    assert resolver.parse_json_like('cb({"broken": )') is None


def test_get_deep_string_and_array() -> None:
    payload = {
        "result": {"data": {"shareID": "Deep1234", "fileList": [{"id": "F1"}]}},
        "list": [1, 2],
    }
    assert resolver.get_deep_string(payload, ("shareId", "shareID")) == "Deep1234"
    assert resolver.get_deep_array(payload, ("filelist",)) == [{"id": "F1"}]
    assert resolver.get_deep_string(payload, ("missing",)) == ""
    assert resolver.get_deep_array(payload, ("missing",)) == []
    assert resolver.get_deep_string(None, ("shareId",)) == ""
    assert resolver.get_deep_array("text", ("fileList",)) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"shareId":"AbCd1234"}', "AbCd1234"),
        ("var shareId = 'Xyz9876';", "Xyz9876"),
        ("https://cloud.189.cn/x?foo=1&shareId=Qwer5678&bar=2", "Qwer5678"),
        ('<script>window.__DATA__ = {"shareId": "Html12345"}</script>', "Html12345"),
        ("no share id here", ""),
        ('{"shareId":"abc"}', ""),
        ("", ""),
    ],
)
def test_extract_share_id_from_text(text: str, expected: str) -> None:
    assert resolver.extract_share_id_from_text(text) == expected


# ---------------------------------------------------------------------------
# 3) 文件列表映射
# ---------------------------------------------------------------------------


def test_map_files_from_payload_normalizes_rows() -> None:
    payload = {
        "data": {
            "fileList": [
                {"id": "F1", "name": "A.7z", "size": "1024", "isFolder": 0},
                {
                    "fileId": "F2",
                    "fileName": "B.7z",
                    "fileSize": 2048,
                    "isFolder": "true",
                    "downloadUrl": "https://cdn.example/B.7z",
                },
                {"name": "missing-id"},
                "not-a-dict",
            ]
        }
    }
    files = resolver.map_files_from_payload(payload)
    assert len(files) == 2
    assert files[0] == {
        "file_id": "F1",
        "file_name": "A.7z",
        "size": 1024,
        "is_folder": False,
        "direct_url": "",
    }
    assert files[1]["file_id"] == "F2"
    assert files[1]["file_name"] == "B.7z"
    assert files[1]["size"] == 2048
    assert files[1]["is_folder"] is True
    assert files[1]["direct_url"] == "https://cdn.example/B.7z"


def test_map_files_from_payload_empty_and_fallback_name() -> None:
    assert resolver.map_files_from_payload(None) == []
    assert resolver.map_files_from_payload({}) == []
    files = resolver.map_files_from_payload({"fileList": [{"id": "OnlyId"}]})
    assert files[0]["file_name"] == "file-OnlyId"
    assert files[0]["size"] == 0
    assert files[0]["is_folder"] is False


# ---------------------------------------------------------------------------
# 4) 完整兜底链（aiohttp 会话注入 + request_text mock，无网络）
# ---------------------------------------------------------------------------


def test_resolve_share_happy_path_with_pwd(monkeypatch) -> None:
    handler = _branch_handler(
        check_text='{"shareId":"CHECK1234"}',
        info_text=(
            '{"shareId":"SID12345","fileId":"ROOT1234","isFolder":"1","name":"Folder"}'
        ),
        list_text='{"fileList":[{"id":"FILE0001","name":"game.7z","size":"2048","isFolder":"0"}]}',
    )
    fake = _install_http(monkeypatch, handler)

    result = _run(resolver.resolve_share(SHARE_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["ok"] is True
    assert result["share_code"] == "Share123"
    assert result["pwd"] == "abcd"
    assert result["share_id"] == "SID12345"
    assert result["root_file_id"] == "ROOT1234"
    assert result["is_folder"] is True
    assert result["file_id"] == "FILE0001"
    assert result["file_name"] == "game.7z"
    assert result["size"] == 2048
    assert result["direct_url"] == ""
    assert result["files"] == [
        {
            "file_id": "FILE0001",
            "file_name": "game.7z",
            "size": 2048,
            "is_folder": False,
            "direct_url": "",
        }
    ]
    steps = [item["step"] for item in result["diagnostics"]["attempts"]]
    assert steps == ["check_access_code_primary_py", "get_share_info_py", "list_share_dir_py"]
    assert len(fake.calls) == 3
    assert fake.calls[0]["headers"] == {}
    assert fake.calls[2]["headers"] == {"Sign-Type": "1"}
    assert fake.calls[0]["session"] is SENTINEL_SESSION


def test_resolve_share_pwd_missing_skips_check_access_code(monkeypatch) -> None:
    fake = _install_http(
        monkeypatch,
        _branch_handler(
            info_text='{"shareId":"SID12345","fileId":"ROOT1234","isFolder":"false"}',
            list_text='{"fileList":[{"id":"F1","name":"single.7z","size":"9"}]}',
        ),
    )

    result = _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["share_id"] == "SID12345"
    assert result["is_folder"] is False
    assert len(fake.calls) == 2
    first_attempt = result["diagnostics"]["attempts"][0]
    assert first_attempt["ok"] is False
    assert first_attempt["status"] == 0
    assert first_attempt["message"] == "pwd_missing_skip"


def test_resolve_share_uses_check_share_id_when_info_payload_empty(monkeypatch) -> None:
    fake = _install_http(
        monkeypatch,
        _branch_handler(
            check_text='{"shareId":"CHECK1234"}',
            info_text="{}",
            list_text='{"fileList":[{"id":"F1","name":"a.7z"}]}',
        ),
    )

    result = _run(resolver.resolve_share(SHARE_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["share_id"] == "CHECK1234"
    assert result["root_file_id"] == "CHECK1234"
    info_attempt = result["diagnostics"]["attempts"][1]
    assert info_attempt["ok"] is True
    list_call = fake.calls[-1]
    query = parse_qs(urlparse(list_call["url"]).query)
    assert query["shareId"] == ["CHECK1234"]
    assert query["fileId"] == ["CHECK1234"]


def test_resolve_share_extracts_share_id_from_html_body(monkeypatch) -> None:
    _install_http(
        monkeypatch,
        _branch_handler(
            info_text='<html><script>window.__DATA__={"shareId":"Html12345"};</script></html>',
            list_text='{"fileList":[]}',
        ),
    )

    result = _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["share_id"] == "Html12345"
    assert result["diagnostics"]["share_id_source"] == "info_body"
    # 清单为空时按 JS 语义用 rootFileId 兜底单文件，名称回落到 single-file。
    assert result["file_id"] == "Html12345"
    assert result["file_name"] == "single-file"
    assert result["files"][0]["is_folder"] is False


def test_resolve_share_extracts_share_id_from_final_redirect_url(monkeypatch) -> None:
    _install_http(
        monkeypatch,
        _branch_handler(
            info_text="no share id here",
            info_final_url="https://cloud.189.cn/t/NoPwd5678?shareId=Redir1234",
            list_text='{"fileList":[{"id":"F1","name":"redirect.7z","size":"1"}]}',
        ),
    )

    result = _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["share_id"] == "Redir1234"
    assert result["diagnostics"]["share_id_source"] == "final_url"


def test_resolve_share_falls_back_to_single_file_with_direct_url(monkeypatch) -> None:
    _install_http(
        monkeypatch,
        _branch_handler(
            info_text=(
                '{"shareId":"Sid12345","fileId":"Root12345","name":"single.7z",'
                '"size":"77","fileDownloadUrl":"https://cdn.example/single.7z"}'
            ),
            list_text="{}",
        ),
    )

    result = _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["file_id"] == "Root12345"
    assert result["file_name"] == "single.7z"
    assert result["size"] == 77
    assert result["direct_url"] == "https://cdn.example/single.7z"
    assert result["files"][0]["direct_url"] == "https://cdn.example/single.7z"


def test_resolve_share_handles_jsonp_info_payload(monkeypatch) -> None:
    _install_http(
        monkeypatch,
        _branch_handler(
            info_text='callback({"shareId":"Jsonp1234","fileId":"F0"});',
            list_text='{"fileList":[{"id":"F1","name":"jsonp.7z"}]}',
        ),
    )

    result = _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["share_id"] == "Jsonp1234"
    assert result["file_name"] == "jsonp.7z"


@pytest.mark.parametrize(
    ("is_folder_text", "expected"),
    [("true", {"isFolder": "true", "fileId": "ROOT1234", "shareDirFileId": "ROOT1234", "pageSize": "60"}),
     ("false", {"isFolder": "false", "fileId": "ROOT1234", "pageSize": "10"})],
)
def test_resolve_share_list_request_profile(monkeypatch, is_folder_text: str, expected: dict) -> None:
    fake = _install_http(
        monkeypatch,
        _branch_handler(
            info_text=(
                '{"shareId":"SID12345","fileId":"ROOT1234",'
                f'"isFolder":"{is_folder_text}"}}'
            ),
            list_text='{"fileList":[{"id":"F1","name":"a.7z"}]}',
        ),
    )

    _run(resolver.resolve_share(SHARE_URL, "SESSION=1", session=SENTINEL_SESSION))

    list_call = [call for call in fake.calls if "listShareDir" in call["url"]][0]
    query = parse_qs(urlparse(list_call["url"]).query)
    for key, value in expected.items():
        assert query[key] == [value]
    assert query["accessCode"] == ["abcd"]
    assert query["noCache"] != [""]


# ---------------------------------------------------------------------------
# 5) 失败 / 诊断 / 信封
# ---------------------------------------------------------------------------


def test_resolve_share_failure_has_code_and_diagnostics(monkeypatch) -> None:
    fake = _install_http(monkeypatch, _branch_handler(info_text="{}", list_text="{}"))

    with pytest.raises(resolver.ShareResolveError) as excinfo:
        _run(resolver.resolve_share(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    exc = excinfo.value
    assert exc.code == "share_parse_failed_no_share_id"
    assert exc.diagnostics["share_code"] == "NoPwd5678"
    assert exc.diagnostics["share_url"] == NO_PWD_URL
    attempts = exc.diagnostics["attempts"]
    assert [item["step"] for item in attempts] == ["check_access_code_primary_py", "get_share_info_py"]
    # 没有 shareId 时不应继续请求 listShareDir。
    assert len(fake.calls) == 1


def test_resolve_share_network_error_propagates_with_attempts(monkeypatch) -> None:
    def handler(url, cookie, extra_headers):
        raise resolver.ShareResolveError("网络请求失败: boom", code="network_error", diagnostics={"url": url})

    _install_http(monkeypatch, handler)

    with pytest.raises(resolver.ShareResolveError) as excinfo:
        _run(resolver.resolve_share(SHARE_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert excinfo.value.code == "network_error"
    assert excinfo.value.diagnostics["attempts"] == []


def test_resolve_share_validates_inputs_before_network(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(resolver, "request_text", boom)

    with pytest.raises(resolver.ShareResolveError) as url_error:
        _run(resolver.resolve_share("", "SESSION=1", session=SENTINEL_SESSION))
    assert url_error.value.code == "share_url_empty"

    with pytest.raises(resolver.ShareResolveError) as cookie_error:
        _run(resolver.resolve_share(NO_PWD_URL, "  ", session=SENTINEL_SESSION))
    assert cookie_error.value.code == "cookie_empty"


def test_resolve_share_result_success_matches_js_envelope(monkeypatch) -> None:
    _install_http(
        monkeypatch,
        _branch_handler(
            check_text='{"shareId":"CHECK1234"}',
            info_text='{"shareId":"SID12345","fileId":"ROOT1234","isFolder":"1"}',
            list_text='{"fileList":[{"id":"F1","name":"game.7z","size":"10","isFolder":"0"}]}',
        ),
    )

    result = _run(resolver.resolve_share_result(SHARE_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["ok"] is True
    assert set(result["data"].keys()) == {"share_code", "share_id", "pwd", "files"}
    assert result["data"]["share_code"] == "Share123"
    assert result["data"]["share_id"] == "SID12345"
    assert result["data"]["files"] == [
        {"file_id": "F1", "name": "game.7z", "size": 10, "is_folder": False}
    ]
    assert [item["step"] for item in result["diagnostics"]["attempts"]] == [
        "check_access_code_primary_py",
        "get_share_info_py",
        "list_share_dir_py",
    ]


def test_resolve_share_result_failure_does_not_raise(monkeypatch) -> None:
    _install_http(monkeypatch, _branch_handler(info_text="{}", list_text="{}"))

    result = _run(resolver.resolve_share_result(NO_PWD_URL, "SESSION=1", session=SENTINEL_SESSION))

    assert result["ok"] is False
    assert result["error"] == "share_parse_failed_no_share_id"
    assert "shareId" in result["message"]
    assert isinstance(result["diagnostics"], dict)


# ---------------------------------------------------------------------------
# 6) request_text 的 aiohttp 假会话（无网络）
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, text: str, *, status: int = 200, url: str = "https://cloud.189.cn/api/x"):
        self._text = text
        self.status = status
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self) -> str:
        return self._text


class _FakeSession:
    def __init__(self, *, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get(self, url, headers=None, allow_redirects=True):
        self.calls.append({"url": url, "headers": dict(headers or {}), "allow_redirects": allow_redirects})
        if self.error is not None:
            raise self.error
        return self.response


def test_request_text_uses_injected_session_and_parses_payload() -> None:
    response = _FakeResponse(
        '{"shareId": "Sid1234"}', status=200, url="https://cloud.189.cn/final?shareId=Sid1234"
    )
    session = _FakeSession(response=response)

    result = _run(
        resolver.request_text(
            "https://cloud.189.cn/api/open/share/getShareInfoByCodeV2.action?shareCode=x",
            "COOKIE=1",
            {"Sign-Type": "1"},
            session=session,
        )
    )

    assert result["status"] == 200
    assert result["url"] == "https://cloud.189.cn/final?shareId=Sid1234"
    assert result["body_type"] == "json"
    assert result["payload"] == {"shareId": "Sid1234"}
    call = session.calls[0]
    assert call["allow_redirects"] is True
    assert call["headers"]["Cookie"] == "COOKIE=1"
    assert call["headers"]["Accept"] == "application/json;charset=UTF-8"
    assert call["headers"]["User-Agent"] == resolver.USER_AGENT
    assert call["headers"]["Sign-Type"] == "1"


def test_request_text_maps_client_error_to_network_error() -> None:
    session = _FakeSession(error=aiohttp.ClientConnectionError("boom"))
    with pytest.raises(resolver.ShareResolveError) as excinfo:
        _run(resolver.request_text("https://cloud.189.cn/api/x", "COOKIE=1", session=session))
    assert excinfo.value.code == "network_error"
    assert excinfo.value.diagnostics["url"].endswith("/api/x")


def test_request_text_maps_timeout() -> None:
    session = _FakeSession(error=asyncio.TimeoutError())
    with pytest.raises(resolver.ShareResolveError) as excinfo:
        _run(resolver.request_text("https://cloud.189.cn/api/x", "COOKIE=1", session=session))
    assert excinfo.value.code == "timeout"


# ---------------------------------------------------------------------------
# 7) TLS 复用 / 降级 / 无 Node 依赖
# ---------------------------------------------------------------------------


def test_build_tls_context_reuses_tianyi_client_helper(monkeypatch) -> None:
    import tianyi_client

    sentinel = ssl.create_default_context()
    monkeypatch.setattr(tianyi_client, "build_tls_context", lambda: sentinel)
    assert resolver.build_tls_context() is sentinel


def test_build_tls_context_falls_back_to_bundled_ca(monkeypatch) -> None:
    import tianyi_client

    def boom() -> ssl.SSLContext:
        raise RuntimeError("shared tls helper unavailable")

    monkeypatch.setattr(tianyi_client, "build_tls_context", boom)
    context = resolver.build_tls_context()
    assert isinstance(context, ssl.SSLContext)
    assert len(context.get_ca_certs()) >= 50


def test_module_has_no_node_subprocess_dependency() -> None:
    source = Path(resolver.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in source
    assert "create_subprocess" not in source


class _RoutingSession:
    """按 URL 关键字分派假响应的 aiohttp 会话（不 monkeypatch request_text）。"""

    def __init__(self, routes) -> None:
        self.routes = list(routes)
        self.calls = []

    def get(self, url, headers=None, allow_redirects=True):
        self.calls.append({"url": url, "headers": dict(headers or {}), "allow_redirects": allow_redirects})
        for marker, response in self.routes:
            if marker in url:
                return response
        raise AssertionError(f"unexpected url: {url}")


def test_resolve_share_end_to_end_with_fake_aiohttp_session() -> None:
    """不替换 request_text：用假 aiohttp 会话真实走 request_text + 分流解析。"""
    routes = [
        ("checkAccessCode", _FakeResponse('{"shareId":"CHECK1234"}')),
        ("getShareInfoByCodeV2", _FakeResponse('{"shareId":"SID12345","fileId":"ROOT1234","isFolder":"1"}')),
        ("listShareDir", _FakeResponse('{"fileList":[{"id":"F1","name":"e2e.7z","size":"5"}]}')),
    ]
    session = _RoutingSession(routes)

    result = _run(resolver.resolve_share(SHARE_URL, "COOKIE=1", session=session))

    assert result["share_id"] == "SID12345"
    assert result["file_id"] == "F1"
    assert result["file_name"] == "e2e.7z"
    assert result["size"] == 5
    assert len(session.calls) == 3
    assert all(call["allow_redirects"] is True for call in session.calls)
    assert all(call["headers"]["Cookie"] == "COOKIE=1" for call in session.calls)
    assert session.calls[-1]["headers"]["Sign-Type"] == "1"
