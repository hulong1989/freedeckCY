"""离线单测：py_modules/tianyi_cloud_upload.py（P1.4 纯 Python 云上传/列版本/下载实现）。

覆盖目标（对齐 py_modules/node_fallback/tianyi_cloud_upload.js）：
  * requestOpenApi / requestApiSigned 的 MD5 签名头、URL 查询串、POST 表单体；
  * generateRsaKey 双链路、uploadRequest 的 AES 参数 / HMAC-SHA1 签名 / RSA 加密头；
  * 10MB 分片上传：分片迭代、part md5(base64/大写 hex)、fileMd5、sliceMd5、commit 字段；
  * 下载：四级直链回退、流式落盘、错误 payload；
  * runUpload / runListVersions / runDownloadFile / run_action 的结果字段与校验顺序；
  * 集成入口 upload_archive / list_archives / download_archive。

所有用例完全离线：HTTP 用 FakeSession/FakeResponse 鸭子类型替身，不创建真实连接。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest

import cloud_crypto
import tianyi_cloud_upload as cu

# ---------------------------------------------------------------------------
# 测试替身：aiohttp ClientSession / response
# ---------------------------------------------------------------------------


class _FakeContent:
    """aiohttp StreamReader 的最小替身（只实现 iter_chunked）。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def iter_chunked(self, size):
        for chunk in self._chunks:
            yield chunk


class FakeResponse:
    def __init__(self, status=200, *, json_body=None, text="", chunks=None, with_content=True):
        self.status = status
        self._text = text if json_body is None else json.dumps(json_body, ensure_ascii=False)
        self.content = None
        if with_content:
            payload_chunks = chunks if chunks is not None else [self._text.encode("utf-8")]
            self.content = _FakeContent(payload_chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self):
        return self._text


class FakeSession:
    """记录请求并按 handler 返回 FakeResponse；不产生任何网络连接。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.closed = False

    def request(self, method, url, **kwargs):
        call = {
            "method": str(method).upper(),
            "url": str(url),
            "headers": dict(kwargs.get("headers") or {}),
            "data": kwargs.get("data"),
            "allow_redirects": kwargs.get("allow_redirects"),
        }
        self.calls.append(call)
        return self.handler(call)

    async def close(self):
        self.closed = True


def run(coro):
    """同步测试内跑协程（与仓库既有测试风格一致，不引入 pytest-asyncio）。"""
    return asyncio.run(coro)


def json_response(payload, status=200):
    return FakeResponse(status, json_body=payload)


def query_of(url):
    return parse_qs(urlsplit(url).query)


def form_of(call):
    """把 application/x-www-form-urlencoded 的 data 还原成 dict（保留首值）。"""
    raw = call["data"]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return {key: values[0] for key, values in parse_qs(str(raw or ""), keep_blank_values=True).items()}


def reference_md5_signature(params):
    """独立实现的 JS localeCompare 兼容签名（本模块用到的键均为字母开头，小写排序即可）。"""
    items = [(str(key), value) for key, value in dict(params).items() if value is not None]
    items.sort(key=lambda item: item[0].lower())
    sign_text = "&".join(f"{key}={value}" for key, value in items)
    return hashlib.md5(sign_text.encode("utf-8")).hexdigest()


def make_upload_request_recorder(*, upload_file_id="UPLOAD-1", commit_payload=None, part_urls=None):
    """替身：记录 upload_request 调用并返回协议需要的 payload 序列。"""
    state = {"calls": [], "upload_file_id": upload_file_id, "commit_payload": commit_payload, "part_urls": part_urls}

    async def _fake(session, *, cookie, access_token, session_key, rsa, uri, form):
        state["calls"].append(
            {
                "uri": uri,
                "form": dict(form),
                "cookie": cookie,
                "access_token": access_token,
                "session_key": session_key,
                "rsa": rsa,
            }
        )
        if uri == "/person/initMultiUpload":
            return {"code": "SUCCESS", "data": {"uploadFileId": state["upload_file_id"]}}
        if uri == "/person/getMultiUploadUrls":
            part = int(str(form["partInfo"]).split("-", 1)[0])
            request_url = f"https://upload.example/part/{part}"
            if state["part_urls"] is not None:
                request_url = state["part_urls"].get(part, request_url)
            return {
                "code": "SUCCESS",
                "uploadUrls": {
                    f"partNumber_{part}": {
                        "requestURL": request_url,
                        "requestHeader": "Content-MD5%3Dabc%3D%3D%26x-amz-date%3D20260101",
                    }
                },
            }
        if uri == "/person/commitMultiUploadFile":
            payload = state["commit_payload"]
            if payload is not None:
                return payload
            return {"code": "SUCCESS", "file": {"userFileId": "USER-FILE-1"}}
        raise AssertionError(f"unexpected upload_request uri={uri}")

    return state, _fake


def make_put_session(*, put_status=200, put_text=""):
    """替身 session：只处理分片 PUT。"""

    def handler(call):
        assert call["method"] == "PUT", call
        return FakeResponse(put_status, text=put_text)

    return FakeSession(handler)


# ---------------------------------------------------------------------------
# 基础工具 / 常量
# ---------------------------------------------------------------------------


def test_constants_match_js_protocol():
    assert cu.WEB_URL == "https://cloud.189.cn"
    assert cu.API_URL == "https://api.cloud.189.cn"
    assert cu.UPLOAD_URL == "https://upload.cloud.189.cn"
    assert cu.APP_KEY == "600100422"
    assert cu.ROOT_FOLDER_ID == "-11"
    assert cu.DEFAULT_SLICE_SIZE == 10 * 1024 * 1024
    assert cu.MIN_SLICE_SIZE == 1024 * 1024
    assert cu.CLOUD_SAVE_ROOT_FOLDER == "freedeckCYCloudSaves"
    assert cu.MAX_FOLDER_PAGES == 20
    assert cu.MAX_FILE_PAGES == 30
    assert "Chrome/126.0.6478.183" in cu.USER_AGENT


def test_now_ms_uses_milliseconds(monkeypatch):
    monkeypatch.setattr(cu.time, "time", lambda: 1700000000.1234)
    assert cu.now_ms() == 1700000000123


def test_short_text_single_line_and_truncation():
    assert cu.short_text("a\nb\rc") == "a\\nb\\rc"
    assert cu.short_text(None) == ""
    long_text = "x" * 400
    result = cu.short_text(long_text)
    assert result == "x" * 320 + "..."
    assert cu.short_text("abcdef", limit=3) == "abc..."


def test_first_string_skips_falsy_values():
    assert cu.first_string(None, 0, False, "", "  ", "  real  ") == "real"
    assert cu.first_string() == ""
    assert cu.first_string(0, 0.0, None) == ""


def test_append_query_merges_replaces_and_skips_empty():
    url = cu.append_query(
        "https://cloud.189.cn/api/x.action?a=1&b=2",
        {"b": "3", "c": "x y", "empty": "", "none": None, "num": 0},
    )
    parsed = query_of(url)
    assert parsed["a"] == ["1"]
    assert parsed["b"] == ["3"]
    assert parsed["c"] == ["x y"]
    assert "empty" not in parsed
    assert "none" not in parsed
    assert parsed["num"] == ["0"]
    assert "c=x+y" in url


def test_parse_json_safe():
    assert cu.parse_json_safe('{"a": 1}') == {"a": 1}
    assert cu.parse_json_safe("not-json") is None
    assert cu.parse_json_safe("") is None
    assert cu.parse_json_safe(None) is None


def test_normalize_folder_name():
    assert cu.normalize_folder_name("  a/b\\c  ") == "a_b_c"
    assert cu.normalize_folder_name("") == ""
    assert cu.normalize_folder_name(None) == ""
    assert cu.normalize_folder_name("plain-name") == "plain-name"


def test_js_encode_uri_component_matches_encodeuricomponent():
    assert cu._js_encode_uri_component("a b/c.7z") == "a%20b%2Fc.7z"
    assert cu._js_encode_uri_component("存档.7z") == "%E5%AD%98%E6%A1%A3.7z"
    assert cu._js_encode_uri_component("!'()*-._~") == "!'()*-._~"


def test_base_headers():
    headers = cu.base_headers("UID=1")
    assert headers["Cookie"] == "UID=1"
    assert headers["Accept"] == "application/json;charset=UTF-8"
    assert headers["Referer"] == "https://cloud.189.cn/web/main/"
    assert "Mozilla/5.0" in headers["User-Agent"]


@pytest.mark.parametrize(
    "payload",
    [
        {"code": "0"},
        {"code": "SUCCESS"},
        {"code": "success"},
        {"res_code": 0},
        {"resCode": "SUCCESS"},
        {"errorCode": "0"},
        {},
    ],
)
def test_ensure_success_payload_accepts_success_variants(payload):
    assert cu.ensure_success_payload(payload, "listFiles") is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"res_code": "1001", "msg": "无权限"}, "listFiles 失败 code=1001 msg=无权限"),
        ({"code": "E1", "res_message": "bad"}, "listFiles 失败 code=E1 msg=bad"),
        ({"errorCode": "E2", "errorMsg": "x"}, "listFiles 失败 code=E2 msg=x"),
        ({"code": "E3"}, "listFiles 失败 code=E3"),
    ],
)
def test_ensure_success_payload_rejects_business_errors(payload, expected):
    with pytest.raises(cu.CloudUploadError) as excinfo:
        cu.ensure_success_payload(payload, "listFiles")
    assert str(excinfo.value) == expected


@pytest.mark.parametrize("payload", [None, [], "text", 3])
def test_ensure_success_payload_rejects_non_dict(payload):
    with pytest.raises(cu.CloudUploadError) as excinfo:
        cu.ensure_success_payload(payload, "listFiles")
    assert str(excinfo.value) == "listFiles 返回格式异常"


def test_signature_reference_matches_cloud_crypto_for_protocol_params():
    # 独立参考实现 vs cloud_crypto 的 JS localeCompare 兼容排序，防止两处排序语义漂移。
    param_sets = [
        {"pageSize": "60", "pageNum": "1", "mediaType": "0", "folderId": "-11",
         "iconOption": "5", "orderBy": "lastOpTime", "descending": "true",
         "Timestamp": "1700000000123", "AppKey": cu.APP_KEY},
        {"fileId": "F1", "dt": "1", "Timestamp": "1700000000123", "AccessToken": "AT"},
        {"folderName": "sub", "parentFolderId": "-11", "Timestamp": "1700000000123", "AppKey": cu.APP_KEY},
    ]
    for params in param_sets:
        assert reference_md5_signature(params) == cloud_crypto.md5_signature(params)


# ---------------------------------------------------------------------------
# requestOpenApi / requestApiSigned / requestJsonGet
# ---------------------------------------------------------------------------


def test_request_open_api_get_signature_and_url(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    session = FakeSession(lambda call: json_response({"code": "0"}))
    payload = run(
        cu.request_open_api(
            session,
            cookie="UID=1",
            session_key="SK-1",
            endpoint="/api/open/file/listFiles.action",
            method="GET",
            query={"pageNum": "1", "folderId": "-11"},
        )
    )
    assert payload == {"code": "0"}
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["method"] == "GET"
    parsed = urlsplit(call["url"])
    assert (parsed.scheme, parsed.netloc, parsed.path) == (
        "https",
        "cloud.189.cn",
        "/api/open/file/listFiles.action",
    )
    assert query_of(call["url"]) == {"pageNum": ["1"], "folderId": ["-11"], "sessionKey": ["SK-1"]}
    expected = reference_md5_signature(
        {"pageNum": "1", "folderId": "-11", "Timestamp": "1700000000123", "AppKey": cu.APP_KEY}
    )
    assert call["headers"]["Signature"] == expected
    assert call["headers"]["Timestamp"] == "1700000000123"
    assert call["headers"]["AppKey"] == cu.APP_KEY
    assert call["headers"]["Sign-Type"] == "1"
    assert call["headers"]["Cookie"] == "UID=1"
    assert "Content-Type" not in call["headers"]
    assert call["data"] is None
    assert call["allow_redirects"] is True


def test_request_open_api_post_form_signature_and_body(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    session = FakeSession(lambda call: json_response({"code": "0"}))
    form = {"folderName": "存档 目录", "parentFolderId": "-11"}
    run(
        cu.request_open_api(
            session,
            cookie="UID=1",
            session_key="SK-1",
            endpoint="/api/open/file/createFolder.action",
            method="POST",
            form=form,
        )
    )
    call = session.calls[0]
    assert call["method"] == "POST"
    parsed = urlsplit(call["url"])
    assert parsed.path == "/api/open/file/createFolder.action"
    assert query_of(call["url"]) == {"sessionKey": ["SK-1"]}  # 表单参数只在 body
    assert form_of(call) == form
    assert call["headers"]["Content-Type"] == "application/x-www-form-urlencoded; charset=UTF-8"
    expected = reference_md5_signature({**form, "Timestamp": "1700000000123", "AppKey": cu.APP_KEY})
    assert call["headers"]["Signature"] == expected


def test_request_open_api_http_error_contains_status_and_body():
    session = FakeSession(lambda call: FakeResponse(500, text="server error"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.request_open_api(
                session, cookie="c", session_key="s", endpoint="/api/open/x.action", method="GET"
            )
        )
    message = str(excinfo.value)
    assert "status=500" in message and "/api/open/x.action" in message and "server error" in message


def test_request_open_api_non_json_error():
    session = FakeSession(lambda call: FakeResponse(200, text="<html>login</html>"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.request_open_api(session, cookie="c", session_key="s", endpoint="/api/open/x.action"))
    assert "响应非 JSON" in str(excinfo.value)


@pytest.mark.parametrize("body", ["null", "false", "0", '""', "not-json"])
def test_request_open_api_rejects_falsy_or_invalid_json(body):
    session = FakeSession(lambda call: FakeResponse(200, text=body))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.request_open_api(session, cookie="c", session_key="s", endpoint="/api/open/x.action"))
    assert "响应非 JSON" in str(excinfo.value)


def test_request_open_api_array_payload_surfaces_format_error():
    """JS 里 requestOpenApi 原样返回数组，ensureSuccessPayload 会报「返回格式异常」。"""
    session = FakeSession(lambda call: FakeResponse(200, text="[]"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.list_folders(session, cookie="c", session_key="s", parent_folder_id="-11"))
    assert str(excinfo.value) == "listFiles 返回格式异常"


def test_request_api_signed_headers_and_url(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    session = FakeSession(lambda call: json_response({"code": "0"}))
    run(
        cu.request_api_signed(
            session,
            cookie="UID=1",
            access_token="AT-1",
            endpoint="/open/file/getFileDownloadUrl.action",
            query={"fileId": "F1", "dt": "1"},
        )
    )
    call = session.calls[0]
    parsed = urlsplit(call["url"])
    assert (parsed.netloc, parsed.path) == ("api.cloud.189.cn", "/open/file/getFileDownloadUrl.action")
    assert query_of(call["url"]) == {"fileId": ["F1"], "dt": ["1"]}
    expected = reference_md5_signature(
        {"fileId": "F1", "dt": "1", "Timestamp": "1700000000123", "AccessToken": "AT-1"}
    )
    assert call["headers"]["Signature"] == expected
    assert call["headers"]["Accesstoken"] == "AT-1"
    assert call["headers"]["Sign-Type"] == "1"
    assert call["headers"]["Timestamp"] == "1700000000123"


def test_request_api_signed_http_error():
    session = FakeSession(lambda call: FakeResponse(403, text="denied"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.request_api_signed(session, cookie="c", access_token="a", endpoint="/open/x.action"))
    assert "status=403" in str(excinfo.value) and "denied" in str(excinfo.value)


def test_request_json_get(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 42)
    session = FakeSession(lambda call: json_response({"pubKey": "P", "pkId": "K"}))
    payload = run(
        cu.request_json_get(
            session, cookie="UID=1", url="https://cloud.189.cn/api/security/generateRsaKey.action?noCache=42"
        )
    )
    assert payload == {"pubKey": "P", "pkId": "K"}
    call = session.calls[0]
    assert call["url"].endswith("generateRsaKey.action?noCache=42")
    assert call["headers"]["Cookie"] == "UID=1"
    assert "Signature" not in call["headers"]


def test_request_json_get_rejects_invalid_payload():
    session = FakeSession(lambda call: FakeResponse(200, text="null"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.request_json_get(session, cookie="c", url="https://cloud.189.cn/x", action="x"))
    assert "x 返回格式异常" in str(excinfo.value)


# ---------------------------------------------------------------------------
# listFolders / listFiles
# ---------------------------------------------------------------------------


def test_list_folders_pagination_and_mapping():
    pages = []

    def handler(call):
        page = query_of(call["url"])["pageNum"][0]
        pages.append(page)
        if page == "1":
            return json_response(
                {
                    "code": "0",
                    "fileListAO": {
                        "count": "120",
                        "folderList": [
                            {"id": "f1", "name": "A"},
                            {"folderId": "f2", "folderName": "B"},
                            {"id": "f3"},  # 缺 name 跳过
                            "bad-item",
                        ],
                    },
                }
            )
        return json_response(
            {"code": "0", "fileListAO": {"count": 120, "folderList": [{"fileId": "f4", "fileName": "D"}]}}
        )

    session = FakeSession(handler)
    folders = run(cu.list_folders(session, cookie="c", session_key="s", parent_folder_id="-11"))
    assert pages == ["1", "2"]
    assert folders == [{"id": "f1", "name": "A"}, {"id": "f2", "name": "B"}, {"id": "f4", "name": "D"}]
    first_query = query_of(session.calls[0]["url"])
    assert first_query["pageSize"] == ["60"]
    assert first_query["mediaType"] == ["0"]
    assert first_query["folderId"] == ["-11"]
    assert first_query["iconOption"] == ["5"]
    assert first_query["orderBy"] == ["lastOpTime"]
    assert first_query["descending"] == ["true"]
    assert first_query["sessionKey"] == ["s"]


def test_list_folders_stops_when_empty_or_zero_count():
    calls = []

    def handler(call):
        calls.append(call)
        return json_response({"code": "0", "fileListAO": {"count": 0, "folderList": []}})

    folders = run(cu.list_folders(FakeSession(handler), cookie="c", session_key="s", parent_folder_id="-11"))
    assert folders == []
    assert len(calls) == 1

    calls.clear()

    def handler_with_items(call):
        calls.append(call)
        return json_response({"code": "0", "fileListAO": {"folderList": [{"id": "x", "name": "y"}]}})

    folders = run(
        cu.list_folders(FakeSession(handler_with_items), cookie="c", session_key="s", parent_folder_id="-11")
    )
    assert folders == [{"id": "x", "name": "y"}]
    assert len(calls) == 1  # count 缺失 -> 0 -> 停止翻页


def test_list_folders_respects_page_cap(monkeypatch):
    monkeypatch.setattr(cu, "MAX_FOLDER_PAGES", 2)
    session = FakeSession(
        lambda call: json_response(
            {"code": "0", "fileListAO": {"count": 1000, "folderList": [{"id": "f", "name": "n"}]}}
        )
    )
    run(cu.list_folders(session, cookie="c", session_key="s", parent_folder_id="-11"))
    assert len(session.calls) == 2


def test_list_files_mapping_and_size_normalization():
    def handler(call):
        return json_response(
            {
                "code": "0",
                "fileListAO": {
                    "count": 0,
                    "fileList": [
                        {"id": "a", "name": "a.7z", "size": "12.9", "lastOpTime": "t1"},
                        {"fileId": "b", "fileName": "b.7z", "fileSize": 2048, "lastUpdateTime": "t2"},
                        {"fileID": "c", "name": "c.7z", "size": "abc", "modifyDate": "t3"},
                        {"id": "d", "name": "d.7z", "size": -5, "createDate": "t4"},
                        {"id": "e"},  # 缺 name 跳过
                        "bad",
                    ],
                },
            }
        )

    files = run(cu.list_files(FakeSession(handler), cookie="c", session_key="s", parent_folder_id="F"))
    assert files == [
        {"file_id": "a", "name": "a.7z", "size": 12, "last_op_time": "t1"},
        {"file_id": "b", "name": "b.7z", "size": 2048, "last_op_time": "t2"},
        {"file_id": "c", "name": "c.7z", "size": 0, "last_op_time": "t3"},
        {"file_id": "d", "name": "d.7z", "size": 0, "last_op_time": "t4"},
    ]


def test_list_files_pagination():
    pages = []

    def handler(call):
        page = query_of(call["url"])["pageNum"][0]
        pages.append(page)
        if page == "1":
            return json_response(
                {"code": "0", "fileListAO": {"count": 120, "fileList": [{"id": "1", "name": "1.7z"}]}}
            )
        return json_response(
            {"code": "0", "fileListAO": {"count": 120, "fileList": [{"id": "2", "name": "2.7z"}]}}
        )

    files = run(cu.list_files(FakeSession(handler), cookie="c", session_key="s", parent_folder_id="F"))
    assert pages == ["1", "2"]
    assert [item["file_id"] for item in files] == ["1", "2"]


def test_list_files_business_error_propagates():
    session = FakeSession(lambda call: json_response({"res_code": "1001", "msg": "权限不足"}))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.list_files(session, cookie="c", session_key="s", parent_folder_id="F"))
    message = str(excinfo.value)
    assert "listFiles 失败 code=1001" in message and "权限不足" in message


# ---------------------------------------------------------------------------
# createFolderCandidates / ensureFolderPath / findFolderPath
# ---------------------------------------------------------------------------


def test_create_folder_candidates_attempts_all_forms():
    session = FakeSession(
        lambda call: json_response(
            {"code": "0"}
            if urlsplit(call["url"]).path == "/api/open/file/createFolder.action"
            else {"code": "BATCH_FAIL", "msg": "batch"}
        )
    )
    attempts = run(
        cu.create_folder_candidates(
            session, cookie="c", session_key="s", parent_folder_id="-11", folder_name="sub"
        )
    )
    assert [item["ok"] for item in attempts] == [True, True, True, False, False]
    assert len(session.calls) == 5
    forms = [form_of(call) for call in session.calls]
    assert forms[0] == {"folderName": "sub", "parentFolderId": "-11"}
    assert forms[1] == {"name": "sub", "parentFolderId": "-11"}
    assert forms[2] == {"folderName": "sub", "folderId": "-11"}
    assert forms[3] == {
        "type": "CREATE_FOLDER",
        "targetFolderId": "-11",
        "taskInfos": '[{"fileName":"sub","isFolder":1}]',
    }
    assert forms[4]["type"] == "MKDIR"
    assert "batch" in str(attempts[3]["error"])
    assert attempts[3]["endpoint"] == "/api/open/batch/createBatchTask.action"


def test_create_folder_candidates_records_http_errors():
    session = FakeSession(lambda call: FakeResponse(500, text="boom"))
    attempts = run(
        cu.create_folder_candidates(
            session, cookie="c", session_key="s", parent_folder_id="P", folder_name="d"
        )
    )
    assert len(attempts) == 5
    assert all(item["ok"] is False for item in attempts)
    assert all("status=500" in str(item["error"]) for item in attempts)


def test_ensure_folder_path_uses_existing_folder():
    session = FakeSession(
        lambda call: json_response(
            {
                "code": "0",
                "fileListAO": {"count": 1, "folderList": [{"id": "F0", "name": cu.CLOUD_SAVE_ROOT_FOLDER}]},
            }
        )
    )
    result = run(
        cu.ensure_folder_path(session, cookie="c", session_key="s", parts=[cu.CLOUD_SAVE_ROOT_FOLDER])
    )
    assert result["folder_id"] == "F0"
    assert result["trace"] == [
        {
            "step": "ensure_folder",
            "parent_folder_id": "-11",
            "folder_name": cu.CLOUD_SAVE_ROOT_FOLDER,
            "created": False,
            "found": True,
        }
    ]
    assert len(session.calls) == 1  # 已存在时不发建目录请求


def test_ensure_folder_path_creates_then_refreshes():
    state = {"list_calls": 0}

    def handler(call):
        path = urlsplit(call["url"]).path
        if path.endswith("/listFiles.action"):
            state["list_calls"] += 1
            if state["list_calls"] == 1:
                return json_response({"code": "0", "fileListAO": {"count": 0, "folderList": []}})
            return json_response(
                {
                    "code": "0",
                    "fileListAO": {
                        "count": 1,
                        "folderList": [{"id": "NEW-ID", "name": cu.CLOUD_SAVE_ROOT_FOLDER}],
                    },
                }
            )
        return json_response({"code": "0"})

    result = run(
        cu.ensure_folder_path(
            FakeSession(handler), cookie="c", session_key="s", parts=[cu.CLOUD_SAVE_ROOT_FOLDER]
        )
    )
    assert result["folder_id"] == "NEW-ID"
    assert result["trace"][0]["created"] is True
    assert len(result["trace"][0]["attempts"]) == 5


def test_ensure_folder_path_raises_when_folder_missing():
    def handler(call):
        if urlsplit(call["url"]).path.endswith("/listFiles.action"):
            return json_response({"code": "0", "fileListAO": {"count": 0, "folderList": []}})
        return json_response({"code": "CREATE_FAIL"})

    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.ensure_folder_path(FakeSession(handler), cookie="c", session_key="s", parts=["missing"]))
    assert "无法创建或定位目录: missing" in str(excinfo.value)


def test_ensure_folder_path_normalizes_nested_parts():
    requested_folder_ids = []

    def handler(call):
        folder_id = query_of(call["url"])["folderId"][0]
        requested_folder_ids.append(folder_id)
        return json_response(
            {"code": "0", "fileListAO": {"count": 1, "folderList": [{"id": f"ID-{folder_id}", "name": "a_b"}]}}
        )

    result = run(cu.ensure_folder_path(FakeSession(handler), cookie="c", session_key="s", parts=["a/b"]))
    assert requested_folder_ids == ["-11"]
    assert result["folder_id"] == "ID--11"
    assert result["trace"][0]["folder_name"] == "a_b"


def test_find_folder_path_success_and_trace():
    calls = []

    def handler(call):
        folder_id = query_of(call["url"])["folderId"][0]
        calls.append(folder_id)
        name = {1: cu.CLOUD_SAVE_ROOT_FOLDER, 2: "games"}[len(calls)]
        return json_response({"code": "0", "fileListAO": {"count": 1, "folderList": [{"id": f"ID-{len(calls)}", "name": name}]}})

    result = run(
        cu.find_folder_path(
            FakeSession(handler),
            cookie="c",
            session_key="s",
            parts=[cu.CLOUD_SAVE_ROOT_FOLDER, "games"],
        )
    )
    assert calls == ["-11", "ID-1"]
    assert result["ok"] is True
    assert result["folder_id"] == "ID-2"
    assert [item["step"] for item in result["trace"]] == ["find_folder", "find_folder"]


def test_find_folder_path_missing():
    session = FakeSession(
        lambda call: json_response({"code": "0", "fileListAO": {"count": 0, "folderList": []}})
    )
    result = run(
        cu.find_folder_path(session, cookie="c", session_key="s", parts=[cu.CLOUD_SAVE_ROOT_FOLDER])
    )
    assert result["ok"] is False
    assert result["folder_id"] == ""
    assert result["reason"] == "folder_not_found"
    assert result["missing_name"] == cu.CLOUD_SAVE_ROOT_FOLDER
    assert len(session.calls) == 1


# ---------------------------------------------------------------------------
# getRsaKey
# ---------------------------------------------------------------------------


def test_get_rsa_key_prefers_cloud_unsigned(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 999)
    session = FakeSession(lambda call: json_response({"code": "0", "pubKey": "PUB", "pkId": "KID"}))
    result = run(cu.get_rsa_key(session, cookie="c", access_token="AT"))
    assert result == {"pub_key": "PUB", "pk_id": "KID"}
    assert len(session.calls) == 1
    call = session.calls[0]
    assert urlsplit(call["url"]).netloc == "cloud.189.cn"
    assert query_of(call["url"])["noCache"] == ["999"]
    assert "Accesstoken" not in call["headers"]


def test_get_rsa_key_falls_back_to_api_signed():
    def handler(call):
        if urlsplit(call["url"]).netloc == "cloud.189.cn":
            return FakeResponse(500, text="web down")
        return json_response({"code": "0", "data": {"pubKey": "PUB2", "pkId": "KID2"}})

    session = FakeSession(handler)
    result = run(cu.get_rsa_key(session, cookie="c", access_token="AT"))
    assert result == {"pub_key": "PUB2", "pk_id": "KID2"}
    assert len(session.calls) == 2
    api_call = session.calls[1]
    assert urlsplit(api_call["url"]).netloc == "api.cloud.189.cn"
    assert api_call["headers"]["Accesstoken"] == "AT"


def test_get_rsa_key_rejects_missing_fields():
    def handler(call):
        if urlsplit(call["url"]).netloc == "cloud.189.cn":
            return json_response({"code": "0"})
        return json_response({"code": "0", "pubKey": "ONLY-PUB"})

    session = FakeSession(handler)
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.get_rsa_key(session, cookie="c", access_token="AT"))
    message = str(excinfo.value)
    assert "RSA 公钥响应缺少 pubKey/pkId attempts=" in message
    assert "响应缺少 pubKey/pkId" in message
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# uploadRequest：AES 参数 + HMAC 签名 + RSA 加密头
# ---------------------------------------------------------------------------


def test_upload_request_builds_aes_hmac_rsa_headers(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    monkeypatch.setattr(cu, "uuid_no_dash", lambda: "0123456789abcdeffedcba9876543210")
    monkeypatch.setattr(cu.random, "randint", lambda a, b: 0)
    recorded = {}

    def fake_aes(data, key):
        recorded["aes"] = (data, key)
        return "cipherhex"

    def fake_hmac(text, key):
        recorded["hmac"] = (text, key)
        return "hmachex"

    def fake_rsa(text, pub_key):
        recorded["rsa"] = (text, pub_key)
        return "rsabase64"

    monkeypatch.setattr(cu, "aes_128_ecb_encrypt_hex", fake_aes)
    monkeypatch.setattr(cu, "hmac_sha1_hex", fake_hmac)
    monkeypatch.setattr(cu, "rsa_encrypt_base64", fake_rsa)
    session = FakeSession(lambda call: json_response({"code": "SUCCESS"}))
    payload = run(
        cu.upload_request(
            session,
            cookie="UID=1",
            access_token="AT",
            session_key="SK",
            rsa={"pub_key": "PUB-KEY", "pk_id": "PK-1"},
            uri="/person/initMultiUpload",
            form={"a": "1", "b": "2"},
        )
    )
    assert payload == {"code": "SUCCESS"}
    # AES 入参顺序与 JS 一致：(明文, aesKey=seed[:16])
    seed = "0123456789abcdef"
    assert recorded["aes"] == ("a=1&b=2", seed)
    assert recorded["hmac"] == (
        "SessionKey=SK&Operate=GET&RequestURI=/person/initMultiUpload"
        "&Date=1700000000123&params=cipherhex",
        seed,
    )
    assert recorded["rsa"] == (seed, "PUB-KEY")

    call = session.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{cu.UPLOAD_URL}/person/initMultiUpload?params=cipherhex"
    headers = call["headers"]
    assert headers["SessionKey"] == "SK"
    assert headers["Signature"] == "hmachex"
    assert headers["X-Request-Date"] == "1700000000123"
    assert headers["EncryptionText"] == "rsabase64"
    assert headers["PkId"] == "PK-1"
    assert str(uuid.UUID(headers["X-Request-ID"])) == headers["X-Request-ID"]  # 合法 UUID
    assert headers["Cookie"] == "UID=1"
    assert headers["Referer"] == "https://cloud.189.cn/web/main/"


def test_upload_request_encrypt_seed_length_follows_js_random(monkeypatch):
    monkeypatch.setattr(cu, "now_ms", lambda: 1)
    monkeypatch.setattr(cu, "uuid_no_dash", lambda: "abcdef" * 6)  # 36 字符
    monkeypatch.setattr(cu.random, "randint", lambda a, b: 15)
    seen = {}

    def fake_aes(data, key):
        seen["aes_key"] = key
        return "h"

    def fake_hmac(text, key):
        seen["hmac_key"] = key
        return "s"

    monkeypatch.setattr(cu, "aes_128_ecb_encrypt_hex", fake_aes)
    monkeypatch.setattr(cu, "hmac_sha1_hex", fake_hmac)
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub: text)
    session = FakeSession(lambda call: json_response({"code": "SUCCESS"}))
    run(
        cu.upload_request(
            session,
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            uri="/person/getMultiUploadUrls",
            form={},
        )
    )
    seed = ("abcdef" * 6)[: 16 + 15]  # JS: uuid_no_dash().slice(0, 16 + rand(0,15))
    assert len(seed) == 31
    assert seen["aes_key"] == seed[:16]
    assert seen["hmac_key"] == seed


def test_upload_request_uses_real_cloud_crypto_for_aes_and_hmac(monkeypatch):
    """不 mock AES/HMAC：验证与真实 cloud_crypto 的入参顺序和输出拼装一致。"""
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    monkeypatch.setattr(cu, "uuid_no_dash", lambda: "0123456789abcdef" * 2)
    monkeypatch.setattr(cu.random, "randint", lambda a, b: 0)
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub_key: f"rsa::{pub_key}")
    session = FakeSession(lambda call: json_response({"code": "SUCCESS"}))
    form = {"parentFolderId": "-11", "fileName": "a.7z"}
    run(
        cu.upload_request(
            session,
            cookie="c",
            access_token="a",
            session_key="SK",
            rsa={"pub_key": "PUB", "pk_id": "K"},
            uri="/person/initMultiUpload",
            form=form,
        )
    )
    seed = "0123456789abcdef"
    expected_hex = cloud_crypto.aes_128_ecb_encrypt_hex(
        "&".join(f"{key}={value}" for key, value in form.items()), seed[:16]
    )
    plaintext = "&".join(f"{key}={value}" for key, value in form.items())
    padded_len = (len(plaintext.encode("utf-8")) // 16 + 1) * 16  # PKCS#7 始终补整块
    assert len(expected_hex) == padded_len * 2
    expected_sign = cloud_crypto.hmac_sha1_hex(
        "SessionKey=SK&Operate=GET&RequestURI=/person/initMultiUpload"
        f"&Date=1700000000123&params={expected_hex}",
        seed,
    )
    call = session.calls[0]
    assert call["url"] == f"{cu.UPLOAD_URL}/person/initMultiUpload?params={expected_hex}"
    assert call["headers"]["Signature"] == expected_sign
    assert call["headers"]["EncryptionText"] == "rsa::PUB"


def test_upload_request_business_failure(monkeypatch):
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub_key: "rsa")
    session = FakeSession(lambda call: json_response({"code": "FAIL", "msg": "quota"}))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_request(
                session,
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                uri="/person/initMultiUpload",
                form={},
            )
        )
    message = str(excinfo.value)
    assert "上传接口业务失败 uri=/person/initMultiUpload" in message and "quota" in message


def test_upload_request_http_failure(monkeypatch):
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub_key: "rsa")
    session = FakeSession(lambda call: FakeResponse(503, text="busy"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_request(
                session,
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                uri="/person/initMultiUpload",
                form={},
            )
        )
    assert "上传接口失败 status=503" in str(excinfo.value)


def test_upload_request_non_json_failure(monkeypatch):
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub_key: "rsa")
    session = FakeSession(lambda call: FakeResponse(200, text="oops"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_request(
                session,
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                uri="/person/initMultiUpload",
                form={},
            )
        )
    assert "上传接口返回非 JSON" in str(excinfo.value)


def test_parse_request_header_pairs():
    raw = "Content-MD5%3Dabc%3D%3D%26x-amz-date%3D20260101%26empty%3D"
    assert cu.parse_request_header_pairs(raw) == {
        "Content-MD5": "abc==",
        "x-amz-date": "20260101",
        "empty": "",
    }
    assert cu.parse_request_header_pairs("") == {}
    assert cu.parse_request_header_pairs(None) == {}
    assert cu.parse_request_header_pairs("noequal") == {}
    assert cu.parse_request_header_pairs("=value") == {}


# ---------------------------------------------------------------------------
# uploadFileSlices：分片迭代 / part md5 / sliceMd5 / commit
# ---------------------------------------------------------------------------


def test_upload_file_slices_multi_chunk_slice_md5(tmp_path, monkeypatch):
    local_file = tmp_path / "backup 存档.7z"
    data = b"0123456789"  # 10 字节
    local_file.write_bytes(data)
    file_size = len(data)
    chunk_size = 4
    monkeypatch.setattr(cu, "MIN_SLICE_SIZE", chunk_size)
    state, fake_upload_request = make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    session = make_put_session()

    result = run(
        cu.upload_file_slices(
            session,
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="-11",
            remote_name="backup 存档.7z",
            slice_size=chunk_size,
        )
    )

    assert result == {
        "user_file_id": "USER-FILE-1",
        "file_size": file_size,
        "chunk_count": 3,
        "upload_file_id": "UPLOAD-1",
    }
    # 调用序列：init -> (getMultiUploadUrls, PUT) * 3 -> commit
    assert [item["uri"] for item in state["calls"]] == [
        "/person/initMultiUpload",
        "/person/getMultiUploadUrls",
        "/person/getMultiUploadUrls",
        "/person/getMultiUploadUrls",
        "/person/commitMultiUploadFile",
    ]
    init_form = state["calls"][0]["form"]
    assert init_form["parentFolderId"] == "-11"
    assert init_form["fileName"] == "backup%20%E5%AD%98%E6%A1%A3.7z"  # encodeURIComponent
    assert init_form["fileSize"] == str(file_size)
    assert init_form["sliceSize"] == str(chunk_size)
    assert init_form["lazyCheck"] == "1"

    chunks = [data[0:4], data[4:8], data[8:10]]
    expected_part_md5_upper = []
    for index, chunk in enumerate(chunks, start=1):
        digest = hashlib.md5(chunk).digest()
        expected_part_md5_upper.append(digest.hex().upper())
        part_form = state["calls"][index]["form"]
        assert part_form["partInfo"] == f"{index}-{base64.b64encode(digest).decode('ascii')}"
        assert part_form["uploadFileId"] == "UPLOAD-1"
        put_call = session.calls[index - 1]
        assert put_call["method"] == "PUT"
        assert put_call["url"] == f"https://upload.example/part/{index}"
        assert put_call["headers"] == {"Content-MD5": "abc==", "x-amz-date": "20260101"}
        assert put_call["data"] == chunk

    expected_slice_md5 = hashlib.md5("\n".join(expected_part_md5_upper).encode("utf-8")).hexdigest()
    expected_file_md5 = hashlib.md5(data).hexdigest()
    commit_form = state["calls"][-1]["form"]
    assert commit_form["uploadFileId"] == "UPLOAD-1"
    assert commit_form["fileMd5"] == expected_file_md5
    assert commit_form["sliceMd5"] == expected_slice_md5
    assert commit_form["lazyCheck"] == "1"
    assert commit_form["opertype"] == "3"


def test_upload_file_slices_single_chunk_slice_md5_equals_file_md5(tmp_path, monkeypatch):
    local_file = tmp_path / "small.7z"
    data = b"single-chunk-data"
    local_file.write_bytes(data)
    state, fake_upload_request = make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    result = run(
        cu.upload_file_slices(
            make_put_session(),
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="F",
        )
    )
    assert result["chunk_count"] == 1
    # 未传 remote_name 时取本地文件名
    assert state["calls"][0]["form"]["fileName"] == "small.7z"
    assert state["calls"][0]["form"]["sliceSize"] == str(cu.DEFAULT_SLICE_SIZE)
    expected_md5 = hashlib.md5(data).hexdigest()
    commit_form = state["calls"][-1]["form"]
    assert commit_form["fileMd5"] == expected_md5
    assert commit_form["sliceMd5"] == expected_md5  # 单分片 sliceMd5 == fileMd5


def test_upload_file_slices_empty_file(tmp_path, monkeypatch):
    local_file = tmp_path / "empty.7z"
    local_file.write_bytes(b"")
    state, fake_upload_request = make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    result = run(
        cu.upload_file_slices(
            make_put_session(),
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="F",
        )
    )
    assert result["chunk_count"] == 1
    assert state["calls"][0]["form"]["fileSize"] == "0"
    assert state["calls"][-1]["form"]["fileMd5"] == hashlib.md5(b"").hexdigest()


def test_upload_file_slices_rejects_invalid_file(tmp_path, monkeypatch):
    state, fake_upload_request = make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_file_slices(
                make_put_session(),
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                local_file_path=str(tmp_path / "missing.7z"),
                parent_folder_id="F",
            )
        )
    assert "待上传文件无效" in str(excinfo.value)
    with pytest.raises(cu.CloudUploadError):
        run(
            cu.upload_file_slices(
                make_put_session(),
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                local_file_path=str(tmp_path),
                parent_folder_id="F",
            )
        )
    assert state["calls"] == []


def test_upload_file_slices_missing_upload_file_id(tmp_path, monkeypatch):
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"x")
    state, fake_upload_request = make_upload_request_recorder(upload_file_id="")
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_file_slices(
                make_put_session(),
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                local_file_path=str(local_file),
                parent_folder_id="F",
            )
        )
    assert "初始化上传缺少 uploadFileId" in str(excinfo.value)


def test_upload_file_slices_missing_part_url(tmp_path, monkeypatch):
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"x")
    state, fake_upload_request = make_upload_request_recorder(part_urls={1: ""})
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_file_slices(
                make_put_session(),
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                local_file_path=str(local_file),
                parent_folder_id="F",
            )
        )
    assert "上传分片 URL 缺失 part=1" in str(excinfo.value)


def test_upload_file_slices_put_failure(tmp_path, monkeypatch):
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"payload")
    state, fake_upload_request = make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.upload_file_slices(
                make_put_session(put_status=500, put_text="denied"),
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                local_file_path=str(local_file),
                parent_folder_id="F",
            )
        )
    message = str(excinfo.value)
    assert "分片上传失败 part=1 status=500" in message and "denied" in message


def test_upload_file_slices_filters_client_managed_put_headers(tmp_path, monkeypatch):
    """requestHeader 里的 Host/Content-Length 会与 aiohttp 自动值冲突，必须剔除（Node fetch 同样会忽略）。"""
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"x")
    raw_header = (
        "Host%3Doss.example%26Content-Length%3D1%26"
        "Content-MD5%3Dabc%3D%3D%26x-amz-date%3D20260101"
    )

    async def fake_upload_request(session, *, cookie, access_token, session_key, rsa, uri, form):
        if uri == "/person/initMultiUpload":
            return {"code": "SUCCESS", "data": {"uploadFileId": "UF"}}
        if uri == "/person/getMultiUploadUrls":
            return {
                "code": "SUCCESS",
                "uploadUrls": {
                    "partNumber_1": {
                        "requestURL": "https://oss.example/part/1",
                        "requestHeader": raw_header,
                    }
                },
            }
        return {"code": "SUCCESS", "file": {"userFileId": "U"}}

    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    session = FakeSession(lambda call: FakeResponse(200, text=""))
    run(
        cu.upload_file_slices(
            session,
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="F",
        )
    )
    put_call = session.calls[0]
    assert put_call["headers"] == {"Content-MD5": "abc==", "x-amz-date": "20260101"}
    assert put_call["data"] == b"x"


# ---------------------------------------------------------------------------
# 下载：extractDownloadUrl / getCloudFileDownloadUrl / downloadUrlToFile
# ---------------------------------------------------------------------------


def test_extract_download_url_variants():
    assert cu.extract_download_url({"fileDownloadUrl": "u1"}) == "u1"
    assert cu.extract_download_url({"downloadUrl": "u2"}) == "u2"
    assert cu.extract_download_url({"url": "u3"}) == "u3"
    assert cu.extract_download_url({"data": {"fileDownloadUrl": "u4"}}) == "u4"
    assert cu.extract_download_url({"data": {"url": "u5"}}) == "u5"
    assert cu.extract_download_url({"data": {}}) == ""
    assert cu.extract_download_url(None) == ""


def test_get_cloud_file_download_url_first_candidate():
    session = FakeSession(lambda call: json_response({"code": "0", "fileDownloadUrl": "https://dl/1"}))
    url = run(
        cu.get_cloud_file_download_url(
            session, cookie="c", access_token="a", session_key="s", file_id="F1"
        )
    )
    assert url == "https://dl/1"
    assert len(session.calls) == 1
    parsed = urlsplit(session.calls[0]["url"])
    assert parsed.netloc == "cloud.189.cn"
    assert query_of(session.calls[0]["url"]) == {"fileId": ["F1"], "dt": ["1"], "sessionKey": ["s"]}


def test_get_cloud_file_download_url_second_candidate_without_dt():
    def handler(call):
        if query_of(call["url"]).get("dt") == ["1"]:
            return json_response({"code": "0"})  # 缺 url
        return json_response({"code": "0", "data": {"downloadUrl": "https://dl/2"}})

    session = FakeSession(handler)
    url = run(
        cu.get_cloud_file_download_url(
            session, cookie="c", access_token="a", session_key="s", file_id="F1"
        )
    )
    assert url == "https://dl/2"
    assert len(session.calls) == 2
    assert "dt" not in query_of(session.calls[1]["url"])


def test_get_cloud_file_download_url_api_signed_fallback():
    def handler(call):
        if urlsplit(call["url"]).netloc == "cloud.189.cn":
            return json_response({"code": "E1", "msg": "no"})
        return json_response({"code": "0", "data": {"fileDownloadUrl": "https://dl/3"}})

    session = FakeSession(handler)
    url = run(
        cu.get_cloud_file_download_url(
            session, cookie="c", access_token="AT", session_key="s", file_id="F1"
        )
    )
    assert url == "https://dl/3"
    assert len(session.calls) == 3
    api_call = session.calls[2]
    assert urlsplit(api_call["url"]).netloc == "api.cloud.189.cn"
    assert api_call["headers"]["Accesstoken"] == "AT"


def test_get_cloud_file_download_url_all_candidates_fail():
    session = FakeSession(lambda call: json_response({"code": "E1", "msg": "no"}))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.get_cloud_file_download_url(
                session, cookie="c", access_token="a", session_key="s", file_id="F1"
            )
        )
    message = str(excinfo.value)
    assert "获取文件下载地址失败 attempts=" in message
    assert "E1" in message
    assert len(session.calls) == 4


def test_download_url_to_file_streams_and_creates_dirs(tmp_path):
    target = tmp_path / "nested" / "deep" / "save.7z"

    def handler(call):
        assert call["method"] == "GET"
        assert call["headers"]["Cookie"] == "UID=1"
        assert call["allow_redirects"] is True
        return FakeResponse(200, chunks=[b"abc", b"", b"def"])

    result = run(
        cu.download_url_to_file(
            FakeSession(handler), cookie="UID=1", download_url="https://dl/x", local_file_path=str(target)
        )
    )
    assert Path(result["local_file_path"]) == target.resolve()
    assert result["file_size"] == 6
    assert target.read_bytes() == b"abcdef"


def test_download_url_to_file_http_error(tmp_path):
    session = FakeSession(lambda call: FakeResponse(404, text="not found"))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.download_url_to_file(
                session,
                cookie="c",
                download_url="https://dl/x",
                local_file_path=str(tmp_path / "x.7z"),
            )
        )
    assert "下载失败 status=404" in str(excinfo.value) and "not found" in str(excinfo.value)


def test_download_url_to_file_missing_body(tmp_path):
    session = FakeSession(lambda call: FakeResponse(200, text="empty-body", with_content=False))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.download_url_to_file(
                session,
                cookie="c",
                download_url="https://dl/x",
                local_file_path=str(tmp_path / "x.7z"),
            )
        )
    assert "下载失败" in str(excinfo.value)


def test_download_url_to_file_rejects_empty_path():
    session = FakeSession(lambda call: FakeResponse(200, chunks=[b"x"]))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(
            cu.download_url_to_file(
                session, cookie="c", download_url="https://dl/x", local_file_path="  "
            )
        )
    assert "本地下载路径无效" in str(excinfo.value)
    assert session.calls == []


# ---------------------------------------------------------------------------
# runUpload / runListVersions / runDownloadFile
# ---------------------------------------------------------------------------


def test_run_upload_returns_node_compatible_payload(tmp_path, monkeypatch):
    local_file = tmp_path / "save backup.7z"
    local_file.write_bytes(b"archive")
    calls = {}

    async def fake_ensure(session, *, cookie, session_key, parts):
        calls["ensure"] = {"session": session, "cookie": cookie, "session_key": session_key, "parts": parts}
        return {"folder_id": "FOLDER-1", "trace": [{"step": "ensure_folder", "folder_name": "x"}]}

    async def fake_rsa(session, *, cookie, access_token):
        calls["rsa"] = {"cookie": cookie, "access_token": access_token}
        return {"pub_key": "PUB", "pk_id": "PK"}

    async def fake_upload(session, **kwargs):
        calls["upload"] = kwargs
        return {"user_file_id": "USER-FILE", "file_size": 7, "chunk_count": 1, "upload_file_id": "UP"}

    monkeypatch.setattr(cu, "ensure_folder_path", fake_ensure)
    monkeypatch.setattr(cu, "get_rsa_key", fake_rsa)
    monkeypatch.setattr(cu, "upload_file_slices", fake_upload)
    session = FakeSession(lambda call: FakeResponse(500, text="should not be called"))
    result = run(
        cu.run_upload(
            {
                "cookie": " C=1 ",
                "access_token": " AT ",
                "session_key": " SK ",
                "local_file_path": str(local_file),
                "remote_folder_parts": ["games", "g1"],
            },
            session=session,
        )
    )
    assert result == {
        "folder_id": "FOLDER-1",
        "cloud_path": "/freedeckCYCloudSaves/games/g1/save backup.7z",
        "remote_name": "save backup.7z",
        "user_file_id": "USER-FILE",
        "file_size": 7,
        "chunk_count": 1,
        "ensure_trace": [{"step": "ensure_folder", "folder_name": "x"}],
    }
    assert calls["ensure"] == {
        "session": session,
        "cookie": "C=1",
        "session_key": "SK",
        "parts": [cu.CLOUD_SAVE_ROOT_FOLDER, "games", "g1"],
    }
    assert calls["rsa"] == {"cookie": "C=1", "access_token": "AT"}
    assert calls["upload"]["parent_folder_id"] == "FOLDER-1"
    assert calls["upload"]["remote_name"] == "save backup.7z"
    assert session.calls == []  # 所有 HTTP 都被替身覆盖


def test_run_upload_without_remote_folder_cloud_path(tmp_path, monkeypatch):
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"x")

    async def fake_ensure(session, *, cookie, session_key, parts):
        return {"folder_id": "F", "trace": []}

    async def fake_rsa(session, *, cookie, access_token):
        return {"pub_key": "P", "pk_id": "K"}

    async def fake_upload(session, **kwargs):
        return {"user_file_id": "U", "file_size": 1, "chunk_count": 1}

    monkeypatch.setattr(cu, "ensure_folder_path", fake_ensure)
    monkeypatch.setattr(cu, "get_rsa_key", fake_rsa)
    monkeypatch.setattr(cu, "upload_file_slices", fake_upload)
    result = run(
        cu.run_upload(
            {"cookie": "c", "access_token": "a", "session_key": "s", "local_file_path": str(local_file)},
            session=FakeSession(lambda call: FakeResponse(500)),
        )
    )
    assert result["cloud_path"] == "/freedeckCYCloudSaves/a.7z"
    assert result["ensure_trace"] == []


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, "缺少 cookie"),
        ({"cookie": "c"}, "缺少 access_token"),
        ({"cookie": "c", "access_token": "a"}, "缺少 session_key"),
        ({"cookie": "c", "access_token": "a", "session_key": "s", "local_file_path": "/nope/x.7z"},
         "待上传文件不存在"),
    ],
)
def test_run_upload_validates_required_fields(payload, expected):
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.run_upload(payload, session=FakeSession(lambda call: FakeResponse(500))))
    assert str(excinfo.value) == expected


def test_run_upload_integration_with_fake_http(tmp_path, monkeypatch):
    """编排 + listFiles HTTP 链路打通，仅替换 RSA 与分片上传两个网络重环节。"""
    local_file = tmp_path / "backup.7z"
    local_file.write_bytes(b"data")
    listed_folder_ids = []

    def handler(call):
        path = urlsplit(call["url"]).path
        if path.endswith("/listFiles.action"):
            folder_id = query_of(call["url"])["folderId"][0]
            listed_folder_ids.append(folder_id)
            if folder_id == "-11":
                return json_response(
                    {"code": "0", "fileListAO": {"count": 1,
                     "folderList": [{"id": "F0", "name": cu.CLOUD_SAVE_ROOT_FOLDER}]}}
                )
            return json_response(
                {"code": "0", "fileListAO": {"count": 1,
                 "folderList": [{"id": "F1", "name": "games"}]}}
            )
        return FakeResponse(500, text="unexpected")

    async def fake_rsa(session, *, cookie, access_token):
        return {"pub_key": "P", "pk_id": "K"}

    upload_kwargs = {}

    async def fake_upload(session, **kwargs):
        upload_kwargs.update(kwargs)
        return {"user_file_id": "U1", "file_size": 4, "chunk_count": 1}

    monkeypatch.setattr(cu, "get_rsa_key", fake_rsa)
    monkeypatch.setattr(cu, "upload_file_slices", fake_upload)
    result = run(
        cu.run_upload(
            {
                "cookie": "c",
                "access_token": "a",
                "session_key": "s",
                "local_file_path": str(local_file),
                "remote_folder_parts": ["games"],
            },
            session=FakeSession(handler),
        )
    )
    assert listed_folder_ids == ["-11", "F0"]
    assert result["folder_id"] == "F1"
    assert result["cloud_path"] == "/freedeckCYCloudSaves/games/backup.7z"
    assert [item["created"] for item in result["ensure_trace"]] == [False, False]
    assert upload_kwargs["parent_folder_id"] == "F1"
    assert upload_kwargs["remote_name"] == "backup.7z"


def test_run_upload_creates_and_closes_own_session(tmp_path, monkeypatch):
    """不注入 session 时必须自建并在结束后关闭（离线：替身覆盖所有 HTTP 环节）。"""
    local_file = tmp_path / "a.7z"
    local_file.write_bytes(b"x")
    created = {}
    real_create_session = cu._create_session

    def tracking_create_session(*, timeout_seconds):
        session = real_create_session(timeout_seconds=timeout_seconds)
        created["session"] = session
        return session

    async def fake_ensure(session, *, cookie, session_key, parts):
        created["used"] = session
        return {"folder_id": "F", "trace": []}

    async def fake_rsa(session, *, cookie, access_token):
        return {"pub_key": "P", "pk_id": "K"}

    async def fake_upload(session, **kwargs):
        return {"user_file_id": "U", "file_size": 1, "chunk_count": 1}

    monkeypatch.setattr(cu, "_create_session", tracking_create_session)
    monkeypatch.setattr(cu, "ensure_folder_path", fake_ensure)
    monkeypatch.setattr(cu, "get_rsa_key", fake_rsa)
    monkeypatch.setattr(cu, "upload_file_slices", fake_upload)
    result = run(
        cu.run_upload(
            {"cookie": "c", "access_token": "a", "session_key": "s", "local_file_path": str(local_file)}
        )
    )
    assert result["folder_id"] == "F"
    assert created["used"] is created["session"]
    assert created["session"].closed is True


def test_run_list_versions_filters_7z(monkeypatch):
    async def fake_find(session, *, cookie, session_key, parts):
        assert parts == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]
        return {"ok": True, "folder_id": "F1", "trace": [{"step": "find_folder"}]}

    async def fake_list(session, *, cookie, session_key, parent_folder_id):
        assert parent_folder_id == "F1"
        return [
            {"file_id": "1", "name": "a.7z", "size": 1, "last_op_time": ""},
            {"file_id": "2", "name": "b.7Z", "size": 2, "last_op_time": ""},
            {"file_id": "3", "name": "c.zip", "size": 3, "last_op_time": ""},
        ]

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    monkeypatch.setattr(cu, "list_files", fake_list)
    result = run(
        cu.run_list_versions(
            {"cookie": "c", "session_key": "s", "remote_folder_parts": ["games"]},
            session=FakeSession(lambda call: FakeResponse(500)),
        )
    )
    assert result["exists"] is True
    assert result["folder_id"] == "F1"
    assert [item["file_id"] for item in result["files"]] == ["1", "2"]
    assert result["trace"] == [{"step": "find_folder"}]


def test_run_list_versions_missing_folder(monkeypatch):
    async def fake_find(session, *, cookie, session_key, parts):
        return {
            "ok": False,
            "folder_id": "",
            "trace": [{"step": "find_folder", "found": False}],
            "reason": "folder_not_found",
            "missing_name": cu.CLOUD_SAVE_ROOT_FOLDER,
        }

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    result = run(
        cu.run_list_versions(
            {"cookie": "c", "session_key": "s", "remote_folder_parts": []},
            session=FakeSession(lambda call: FakeResponse(500)),
        )
    )
    assert result == {
        "exists": False,
        "folder_id": "",
        "files": [],
        "trace": [{"step": "find_folder", "found": False}],
        "reason": "folder_not_found",
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, "缺少 cookie"),
        ({"cookie": "c"}, "缺少 session_key"),
    ],
)
def test_run_list_versions_validates_required_fields(payload, expected):
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.run_list_versions(payload, session=FakeSession(lambda call: FakeResponse(500))))
    assert str(excinfo.value) == expected


def test_run_download_file_merges_results(monkeypatch):
    calls = {}

    async def fake_download_url(session, *, cookie, access_token, session_key, file_id):
        calls["url"] = {"cookie": cookie, "access_token": access_token, "session_key": session_key, "file_id": file_id}
        return "https://dl/real"

    async def fake_download_to_file(session, *, cookie, download_url, local_file_path):
        calls["file"] = {"cookie": cookie, "download_url": download_url, "local_file_path": local_file_path}
        return {"local_file_path": "/resolved/x.7z", "file_size": 5}

    monkeypatch.setattr(cu, "get_cloud_file_download_url", fake_download_url)
    monkeypatch.setattr(cu, "download_url_to_file", fake_download_to_file)
    result = run(
        cu.run_download_file(
            {
                "cookie": "c", "access_token": "a", "session_key": "s",
                "file_id": "F1", "local_file_path": "/tmp/x.7z",
            },
            session=FakeSession(lambda call: FakeResponse(500)),
        )
    )
    assert result == {
        "file_id": "F1",
        "download_url": "https://dl/real",
        "local_file_path": "/resolved/x.7z",
        "file_size": 5,
    }
    assert calls["url"]["file_id"] == "F1"
    assert calls["file"]["download_url"] == "https://dl/real"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, "缺少 cookie"),
        ({"cookie": "c"}, "缺少 access_token"),
        ({"cookie": "c", "access_token": "a"}, "缺少 session_key"),
        ({"cookie": "c", "access_token": "a", "session_key": "s"}, "缺少 file_id"),
        ({"cookie": "c", "access_token": "a", "session_key": "s", "file_id": "F"}, "缺少 local_file_path"),
    ],
)
def test_run_download_file_validates_required_fields(payload, expected):
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.run_download_file(payload, session=FakeSession(lambda call: FakeResponse(500))))
    assert str(excinfo.value) == expected


# ---------------------------------------------------------------------------
# run_action：JS stdin/stdout JSON 信封契约
# ---------------------------------------------------------------------------


def test_run_action_upload_envelope(monkeypatch):
    async def fake_upload(payload, *, session=None, timeout_seconds=360.0, slice_size=cu.DEFAULT_SLICE_SIZE):
        assert payload["action"] == "upload"
        return {"folder_id": "F", "cloud_path": "/x"}

    monkeypatch.setattr(cu, "run_upload", fake_upload)
    envelope = run(cu.run_action({"action": "upload", "cookie": "c"}, session=FakeSession(lambda c: FakeResponse(500))))
    assert envelope == {"ok": True, "data": {"folder_id": "F", "cloud_path": "/x"}}


@pytest.mark.parametrize(
    ("action", "module_name"),
    [("list_versions", "run_list_versions"), ("download_file", "run_download_file")],
)
def test_run_action_dispatches_all_actions(monkeypatch, action, module_name):
    async def fake(payload, *, session=None, timeout_seconds=0.0):
        return {"action": action}

    monkeypatch.setattr(cu, module_name, fake)
    envelope = run(cu.run_action({"action": action}, session=FakeSession(lambda c: FakeResponse(500))))
    assert envelope == {"ok": True, "data": {"action": action}}


def test_run_action_unsupported_action():
    envelope = run(cu.run_action({"action": "bogus"}))
    assert envelope["ok"] is False
    assert envelope["error"] == "不支持的 action: bogus"
    assert envelope["diagnostics"] == {"error_type": "CloudUploadError", "message": "不支持的 action: bogus"}


def test_run_action_serializes_errors(monkeypatch):
    async def fake_upload(payload, *, session=None, timeout_seconds=360.0, slice_size=cu.DEFAULT_SLICE_SIZE):
        raise cu.CloudUploadError("boom\nline2")

    monkeypatch.setattr(cu, "run_upload", fake_upload)
    envelope = run(cu.run_action({"action": "upload"}))
    assert envelope["ok"] is False
    assert envelope["error"] == "boom\\nline2"  # short_text 把换行转义成字面量
    assert envelope["diagnostics"]["error_type"] == "CloudUploadError"


def test_run_action_real_validation_error_envelope():
    envelope = run(cu.run_action({"action": "upload"}))
    assert envelope == {
        "ok": False,
        "error": "缺少 cookie",
        "diagnostics": {"error_type": "CloudUploadError", "message": "缺少 cookie"},
    }


# ---------------------------------------------------------------------------
# 集成入口：upload_archive / list_archives / download_archive
# ---------------------------------------------------------------------------


def test_upload_archive_delegates_normalized_payload(monkeypatch):
    captured = {}

    async def fake_run_upload(payload, *, session=None, timeout_seconds=360.0, slice_size=cu.DEFAULT_SLICE_SIZE):
        captured.update(
            {"payload": payload, "session": session, "timeout": timeout_seconds, "slice_size": slice_size}
        )
        return {"folder_id": "F"}

    monkeypatch.setattr(cu, "run_upload", fake_run_upload)
    fake_session = FakeSession(lambda call: FakeResponse(500))
    result = run(
        cu.upload_archive(
            "C", "AT", "SK", "/tmp/a.7z", "games/g1/", "a.7z",
            timeout=42.0, session=fake_session, slice_size=7,
        )
    )
    assert result == {"folder_id": "F"}
    assert captured["payload"] == {
        "cookie": "C",
        "access_token": "AT",
        "session_key": "SK",
        "local_file_path": "/tmp/a.7z",
        "remote_folder_parts": ["games", "g1"],
        "remote_name": "a.7z",
    }
    assert captured["session"] is fake_session
    assert captured["timeout"] == 42.0
    assert captured["slice_size"] == 7


def test_upload_archive_accepts_list_and_none_remote_folder(monkeypatch):
    payloads = []

    async def fake_run_upload(payload, *, session=None, timeout_seconds=360.0, slice_size=cu.DEFAULT_SLICE_SIZE):
        payloads.append(payload)
        return {}

    monkeypatch.setattr(cu, "run_upload", fake_run_upload)
    session = FakeSession(lambda call: FakeResponse(500))
    run(cu.upload_archive("c", "a", "s", "/tmp/a.7z", ["x", None, " y/z "], None, session=session))
    run(cu.upload_archive("c", "a", "s", "/tmp/a.7z", None, None, session=session))
    assert payloads[0]["remote_folder_parts"] == ["x", "y_z"]
    assert payloads[0]["remote_name"] == ""
    assert payloads[1]["remote_folder_parts"] == []


def test_list_archives_returns_files(monkeypatch):
    calls = {}

    async def fake_find(session, *, cookie, session_key, parts):
        calls["find"] = {"cookie": cookie, "session_key": session_key, "parts": parts}
        return {"ok": True, "folder_id": "F1", "trace": []}

    async def fake_list(session, *, cookie, session_key, parent_folder_id):
        return [
            {"file_id": "1", "name": "a.7z", "size": 1, "last_op_time": ""},
            {"file_id": "2", "name": "b.zip", "size": 2, "last_op_time": ""},
        ]

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    monkeypatch.setattr(cu, "list_files", fake_list)
    files = run(
        cu.list_archives(" C ", "ignored", "games/g1", " SK ", session=FakeSession(lambda c: FakeResponse(500)))
    )
    assert files == [{"file_id": "1", "name": "a.7z", "size": 1, "last_op_time": ""}]
    assert calls["find"] == {
        "cookie": "C",
        "session_key": "SK",
        "parts": [cu.CLOUD_SAVE_ROOT_FOLDER, "games", "g1"],
    }


def test_list_archives_missing_folder_returns_empty(monkeypatch):
    async def fake_find(session, *, cookie, session_key, parts):
        return {"ok": False, "folder_id": "", "trace": [], "reason": "folder_not_found"}

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    files = run(
        cu.list_archives("c", "a", None, session=FakeSession(lambda call: FakeResponse(500)))
    )
    assert files == []


def test_list_archives_requires_cookie():
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.list_archives("  ", "a", ["games"]))
    assert "缺少 cookie" in str(excinfo.value)


def test_download_archive_delegates_without_session_key(monkeypatch):
    calls = {}

    async def fake_download_url(session, *, cookie, access_token, session_key, file_id):
        calls["url"] = {"cookie": cookie, "access_token": access_token, "session_key": session_key, "file_id": file_id}
        return "https://dl/x"

    async def fake_download_to_file(session, *, cookie, download_url, local_file_path):
        calls["file"] = {"customer": cookie, "download_url": download_url, "local_file_path": local_file_path}
        return {"local_file_path": "/resolved/save.7z", "file_size": 9}

    monkeypatch.setattr(cu, "get_cloud_file_download_url", fake_download_url)
    monkeypatch.setattr(cu, "download_url_to_file", fake_download_to_file)
    result = run(
        cu.download_archive(
            "c", "a", "F1", "/tmp/save.7z", session=FakeSession(lambda call: FakeResponse(500))
        )
    )
    assert result == {
        "file_id": "F1",
        "download_url": "https://dl/x",
        "local_file_path": "/resolved/save.7z",
        "file_size": 9,
    }
    assert calls["url"]["session_key"] == ""  # 允许空 session_key（走 cookie / api 回退链路）
    assert calls["file"]["download_url"] == "https://dl/x"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((None, "a", "F", "/tmp/x"), "缺少 cookie"),
        (("c", None, "F", "/tmp/x"), "缺少 access_token"),
        (("c", "a", "F", "/tmp/x"), None),  # 合法：session_key 可空
        (("c", "a", None, "/tmp/x"), "缺少 file_id"),
        (("c", "a", "F", None), "缺少 local_file_path"),
    ],
)
def test_download_archive_validation(monkeypatch, args, expected):
    async def fake_download_url(session, **kwargs):
        return "https://dl/x"

    async def fake_download_to_file(session, **kwargs):
        return {"local_file_path": "/x", "file_size": 0}

    monkeypatch.setattr(cu, "get_cloud_file_download_url", fake_download_url)
    monkeypatch.setattr(cu, "download_url_to_file", fake_download_to_file)
    cookie, access_token, file_id, local_path = args
    if expected is None:
        result = run(
            cu.download_archive(
                cookie, access_token, file_id, local_path,
                session=FakeSession(lambda call: FakeResponse(500)),
            )
        )
        assert result["file_id"] == "F"
        return
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.download_archive(cookie, access_token, file_id, local_path))
    assert str(excinfo.value) == expected
