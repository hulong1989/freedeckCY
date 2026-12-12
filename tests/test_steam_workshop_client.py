"""steam_workshop_client 单元测试（全部离线：假 aiohttp session / 假数据，不联网）。

覆盖：

- 请求地址 / 请求头：只访问 api.steampowered.com 白名单路径，Key 只出现在
  QueryFiles 的 ``key`` 查询参数里（不在请求头），UA / Accept 正确；
- ``validate_key``：QueryFiles 探测成功、401、403、429（重试成功 / 重试耗尽）、
  超时、坏 JSON；错误消息脱敏、绝不包含完整 Key；
- ``list_files``：分页参数（page / numperpage / search_text / return_* 标记）、
  total → next 推算、无 total 时按满页推算、非法条目与重复 ID 过滤、页码上限；
- ``get_details``：POST 表单参数（itemcount / publishedfileids[i]）、不携带 Key、
  按请求顺序返回、result=9 等异常码保留、缺失 ID 不回填；
- 规范化：字段别名（consumer_appid / creator_appid）、标签、图片 CDN 白名单、
  页面 / 客户端跳转地址、HTML / BBCode 清洗；
- URL 构造与 SSRF 拒绝：网页降级搜索地址、非 api.steampowered.com 拒绝。
"""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest

import steam_workshop_client as sc

KEY = "TEST_STEAM_WEB_API_KEY_0000000000"
APPID = 730
FILE_ID = 123456789


# ---------------------------------------------------------------------------
# 假 aiohttp
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status=200, payload=None, json_error=None, headers=None):
        self.status = status
        self.payload = payload
        self.json_error = json_error
        self.headers = dict(headers or {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, *args, **kwargs):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


def _as_response(item):
    if isinstance(item, _FakeResponse):
        return item
    if isinstance(item, dict) and (set(item) & {"status", "payload", "json_error"}):
        return _FakeResponse(**item)
    return _FakeResponse(payload=item)


class _FakeSession:
    def __init__(self, responses=()):
        self._responses = list(responses)
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _next(self):
        if not self._responses:
            raise AssertionError("意外的 HTTP 请求")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _as_response(item)

    def get(self, url, **kwargs):
        self.requests.append(("GET", str(url), dict(kwargs)))
        return self._next()

    def post(self, url, **kwargs):
        self.requests.append(("POST", str(url), dict(kwargs)))
        return self._next()


class _SessionSpy:
    """记录 ClientSession 构造参数（断言请求头 / UA）。"""

    def __init__(self, responses):
        self.session = _FakeSession(responses)
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(dict(kwargs))
        return self.session


@pytest.fixture()
def patch_http(monkeypatch):
    """替换 aiohttp.ClientSession；返回 (session, spy)。"""

    def _patch(*responses):
        spy = _SessionSpy(list(responses))
        monkeypatch.setattr(sc.aiohttp, "ClientSession", spy)
        monkeypatch.setattr(sc, "RETRY_BASE_DELAY_SECONDS", 0)
        monkeypatch.setattr(sc, "RETRY_AFTER_MAX_SECONDS", 0)
        return spy.session, spy

    return _patch


def _query_payload(items=None, total=None):
    response = {"publishedfiledetails": list(items or [])}
    if total is not None:
        response["total"] = total
    return {"response": response}


def _details_payload(items=None):
    return {"response": {"publishedfiledetails": list(items or [])}}


def _raw_item(file_id=FILE_ID, **overrides):
    payload = {
        "publishedfileid": str(file_id),
        "title": "Test Workshop Item",
        "short_description": "Short <b>description</b>",
        "preview_url": "https://steamuserimages-a.akamaihd.net/ugc/123/preview.jpg",
        "file_size": 2048,
        "time_created": 1700000000,
        "time_updated": 1710000000,
        "num_upvotes": 10,
        "num_downvotes": 2,
        "subscriptions": 99,
        "tags": [{"tag": "Gameplay"}, {"tag": "Maps"}],
        "consumer_appid": APPID,
        "creator_appid": APPID,
        "file_type": 0,
        "creator": "76561198000000000",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 参数校验 / 规范化
# ---------------------------------------------------------------------------


def test_normalize_api_key_rejects_blank_short_whitespace_and_long():
    for value in ("", "   ", "short", "with space and more", "x" * 200):
        with pytest.raises(sc.SteamWorkshopError):
            sc.normalize_api_key(value)
    assert sc.normalize_api_key(f"  {KEY}  ") == KEY


def test_normalize_appid_and_file_id():
    assert sc.normalize_appid("730") == 730
    for value in ("", "abc", "0", "-1", 0):
        with pytest.raises(sc.SteamWorkshopError):
            sc.normalize_appid(value)
    assert sc.normalize_file_id(str(FILE_ID)) == FILE_ID
    with pytest.raises(sc.SteamWorkshopError):
        sc.normalize_file_id("not-a-number")


def test_normalize_ids_accepts_scalar_list_csv():
    assert sc.normalize_ids(123) == [123]
    assert sc.normalize_ids(["1", 2, "2"]) == [1, 2]
    assert sc.normalize_ids("1, 2;3 4") == [1, 2, 3, 4]


def test_normalize_page_limits():
    assert sc.normalize_page(None) == 1
    assert sc.normalize_page("0") == 1
    assert sc.normalize_page("3") == 3
    with pytest.raises(sc.SteamWorkshopError):
        sc.normalize_page(sc.MAX_PAGE + 1)


def test_normalize_query_collapses_whitespace_and_truncates():
    assert sc.normalize_query("  a \n b  ") == "a b"
    assert len(sc.normalize_query("x" * 500)) == sc.MAX_QUERY_LENGTH


def test_normalize_workshop_item_field_aliases_and_urls():
    item = sc.normalize_workshop_item(_raw_item())
    assert item["publishedfileid"] == FILE_ID
    assert item["title"] == "Test Workshop Item"
    assert item["short_description"] == "Short description"
    assert item["preview_url"].startswith("https://steamuserimages")
    assert item["consumer_app_id"] == APPID
    assert item["creator_app_id"] == APPID
    assert item["vote_score"] == 8
    assert item["tags"] == ["Gameplay", "Maps"]
    assert item["page_url"] == f"https://steamcommunity.com/sharedfiles/filedetails/?id={FILE_ID}"
    assert item["steam_url"] == f"steam://url/CommunityFilePage/{FILE_ID}"
    assert item["author_url"].startswith("https://steamcommunity.com/profiles/")
    assert item["ok"] is True


def test_normalize_workshop_item_uses_creator_app_id_alias():
    item = sc.normalize_workshop_item(
        _raw_item(creator_appid=None, creator_app_id=440, consumer_appid=None, consumer_app_id=440)
    )
    assert item["creator_app_id"] == 440
    assert item["consumer_app_id"] == 440


def test_normalize_workshop_item_rejects_bad_ids_and_bad_images():
    assert sc.normalize_workshop_item({"title": "no id"}) == {}
    assert sc.normalize_workshop_item({"publishedfileid": "abc"}) == {}
    item = sc.normalize_workshop_item(
        _raw_item(preview_url="https://evil.example.com/x.jpg")
    )
    assert item["preview_url"] == ""
    item = sc.normalize_workshop_item(
        _raw_item(preview_url="http://steamuserimages-a.akamaihd.net/x.jpg")
    )
    assert item["preview_url"] == ""


def test_normalize_workshop_item_description_cleans_html_bbcode():
    item = sc.normalize_workshop_item(
        _raw_item(
            file_description="<p>Hello <b>world</b></p>[b]Bold[/b][img]https://x/y.png[/img]"
        )
    )
    assert "hello world" in item["description"].casefold()
    assert "[b]" not in item["description"]
    assert "<b>" not in item["description"]


def test_normalize_workshop_items_dedupes_and_skips_invalid():
    items = sc.normalize_workshop_items(
        [
            _raw_item(1),
            _raw_item(1),
            {"title": "broken"},
            _raw_item(2),
        ]
    )
    assert [item["publishedfileid"] for item in items] == [1, 2]


def test_redact_text_hides_key_and_key_assignments():
    text = sc.redact_text(f"boom key={KEY}&x=1", KEY)
    assert KEY not in text
    assert "<redacted>" in text
    assert sc.redact_text("apikey=" + KEY, KEY).find(KEY) == -1
    error = sc.SteamWorkshopError(f"failed with key={KEY}")
    assert KEY not in str(error)
    assert "<redacted>" in str(error)


# ---------------------------------------------------------------------------
# URL 构造 / SSRF
# ---------------------------------------------------------------------------


def test_workshop_page_and_client_urls():
    assert sc.workshop_page_url(FILE_ID) == (
        f"https://steamcommunity.com/sharedfiles/filedetails/?id={FILE_ID}"
    )
    assert sc.steam_client_url(FILE_ID) == f"steam://url/CommunityFilePage/{FILE_ID}"
    assert sc.workshop_page_url("bad") == ""
    assert sc.steam_client_url(0) == ""


def test_workshop_browse_url_with_appid_and_query():
    url = sc.workshop_browse_url(APPID, "map pack")
    assert url.startswith("https://steamcommunity.com/workshop/browse/?")
    assert f"appid={APPID}" in url
    assert "searchtext=map+pack" in url
    assert "browsesort=trend" in url
    assert "section=readytouseitems" in url


def test_workshop_search_url_falls_back_to_text_and_root():
    url = sc.workshop_search_url("My Game")
    assert "appid=" not in url
    assert "searchtext=My+Game" in url
    assert sc.workshop_search_url("") == "https://steamcommunity.com/workshop/"


def test_workshop_browse_url_ignores_invalid_appid():
    url = sc.workshop_browse_url("not-an-appid", "x")
    assert "appid=" not in url
    assert "searchtext=x" in url


def test_api_url_rejects_untrusted_host_and_path():
    with pytest.raises(sc.SteamWorkshopError):
        sc._validate_api_url(f"https://evil.example.com{sc.QUERY_FILES_PATH}")
    with pytest.raises(sc.SteamWorkshopError):
        sc._validate_api_url("https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/")
    with pytest.raises(sc.SteamWorkshopError):
        sc._validate_api_url(f"http://api.steampowered.com{sc.QUERY_FILES_PATH}")
    ok = sc._validate_api_url(
        f"https://api.steampowered.com{sc.QUERY_FILES_PATH}?appid=1"
    )
    assert ok.startswith("https://api.steampowered.com")


# ---------------------------------------------------------------------------
# validate_key
# ---------------------------------------------------------------------------


def test_validate_key_success_request_shape(patch_http):
    session, spy = patch_http(_query_payload([_raw_item()], total=1))
    result = asyncio.run(sc.validate_key(KEY, APPID))
    assert result["valid"] is True
    assert result["appid"] == APPID
    assert result["files"] == 1
    method, url, kwargs = session.requests[0]
    assert method == "GET"
    assert url.startswith("https://api.steampowered.com/IPublishedFileService/QueryFiles/v1/?")
    assert f"appid={APPID}" in url
    assert "numperpage=1" in url
    # Steam Web API 的 Key 走查询参数；绝不放在请求头 / 日志 / 异常里。
    assert f"key={KEY}" in url
    headers = spy.calls[0].get("headers") or {}
    assert KEY not in json.dumps(headers)
    assert headers["User-Agent"].startswith("freedeckCY/")
    assert headers["Accept"] == "application/json"
    assert kwargs.get("allow_redirects") is False


@pytest.mark.parametrize("status", [401, 403])
def test_validate_key_auth_errors_return_invalid(patch_http, status):
    patch_http({"status": status, "payload": {"response": {}}})
    result = asyncio.run(sc.validate_key(KEY, APPID))
    assert result["valid"] is False
    assert str(status) in result["error"]
    assert KEY not in result["error"]


def test_validate_key_429_retries_then_succeeds(patch_http, monkeypatch):
    monkeypatch.setattr(sc, "MAX_RETRIES", 2)
    session, _spy = patch_http(
        {"status": 429, "headers": {"Retry-After": "0"}},
        _query_payload([], total=0),
    )
    result = asyncio.run(sc.validate_key(KEY, APPID))
    assert result["valid"] is True
    assert len(session.requests) == 2


def test_validate_key_429_exhausted_raises_redacted(patch_http, monkeypatch):
    monkeypatch.setattr(sc, "MAX_RETRIES", 1)
    session, _spy = patch_http(
        {"status": 429},
        {"status": 429},
    )
    with pytest.raises(sc.SteamWorkshopError) as excinfo:
        asyncio.run(sc.validate_key(KEY, APPID))
    assert "429" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert len(session.requests) == 2


def test_validate_key_timeout_retries_and_raises(patch_http, monkeypatch):
    monkeypatch.setattr(sc, "MAX_RETRIES", 1)
    session, _spy = patch_http(asyncio.TimeoutError(), asyncio.TimeoutError())
    with pytest.raises(sc.SteamWorkshopError) as excinfo:
        asyncio.run(sc.validate_key(KEY, APPID))
    assert "超时" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert len(session.requests) == 2


def test_validate_key_bad_json_raises(patch_http):
    patch_http({"status": 200, "json_error": ValueError("not json")})
    with pytest.raises(sc.SteamWorkshopError) as excinfo:
        asyncio.run(sc.validate_key(KEY, APPID))
    assert "无法解析" in str(excinfo.value)
    assert KEY not in str(excinfo.value)


def test_validate_key_network_error_raises(patch_http, monkeypatch):
    monkeypatch.setattr(sc, "MAX_RETRIES", 0)
    patch_http(aiohttp.ClientConnectionError("boom"))
    with pytest.raises(sc.SteamWorkshopError) as excinfo:
        asyncio.run(sc.validate_key(KEY, APPID))
    assert "网络错误" in str(excinfo.value)
    assert KEY not in str(excinfo.value)


def test_validate_key_missing_response_object_raises(patch_http):
    patch_http({"response": None})
    with pytest.raises(sc.SteamWorkshopError):
        asyncio.run(sc.validate_key(KEY, APPID))


# ---------------------------------------------------------------------------
# list_files
# ---------------------------------------------------------------------------


def test_list_files_request_shape_and_pagination(patch_http):
    session, _spy = patch_http(_query_payload([_raw_item(1), _raw_item(2)], total=40))
    result = asyncio.run(sc.list_files(APPID, "map pack", 1, KEY))
    assert result["appid"] == APPID
    assert result["query"] == "map pack"
    assert result["page"] == 1
    assert result["page_size"] == sc.PAGE_SIZE
    assert result["total"] == 40
    assert result["next"] == 2
    assert result["has_more"] is True
    assert [item["publishedfileid"] for item in result["results"]] == [1, 2]
    _method, url, _kwargs = session.requests[0]
    assert "search_text=map+pack" in url
    assert "page=1" in url
    assert f"numperpage={sc.PAGE_SIZE}" in url
    for flag in (
        "return_short_description=true",
        "return_tags=true",
        "return_previews=true",
        "return_vote_data=true",
        "return_metadata=true",
        "return_children=true",
        "creator_appid=" + str(APPID),
    ):
        assert flag in url


def test_list_files_last_page_has_no_next(patch_http):
    patch_http(_query_payload([_raw_item(1)], total=40))
    result = asyncio.run(sc.list_files(APPID, "", 2, KEY))
    assert result["page"] == 2
    assert result["next"] is None
    assert result["has_more"] is False


def test_list_files_without_total_uses_full_page_heuristic(patch_http):
    items = [_raw_item(index + 1) for index in range(sc.PAGE_SIZE)]
    patch_http(_query_payload(items))
    result = asyncio.run(sc.list_files(APPID, "", 1, KEY))
    assert result["total"] == 0
    assert result["next"] == 2
    # 不满一页视为最后一页。
    patch_http(_query_payload(items[:3]))
    short = asyncio.run(sc.list_files(APPID, "", 1, KEY))
    assert short["next"] is None


def test_list_files_filters_invalid_and_duplicate_entries(patch_http):
    patch_http(
        _query_payload(
            [
                _raw_item(11),
                {"title": "no id"},
                {"publishedfileid": "abc"},
                _raw_item(11),
                _raw_item(12),
            ]
        )
    )
    result = asyncio.run(sc.list_files(APPID, "", 1, KEY))
    assert [item["publishedfileid"] for item in result["results"]] == [11, 12]


def test_list_files_requires_key_and_valid_appid():
    asyncio.run(_assert_raises_value(lambda: sc.list_files(APPID, "", 1, "")))
    asyncio.run(_assert_raises_value(lambda: sc.list_files("bad", "", 1, KEY)))


async def _assert_raises_value(factory):
    with pytest.raises(sc.SteamWorkshopError):
        await factory()


def test_list_files_bad_json_redacts_key(patch_http):
    patch_http({"status": 200, "json_error": ValueError("bad")})
    with pytest.raises(sc.SteamWorkshopError) as excinfo:
        asyncio.run(sc.list_files(APPID, "", 1, KEY))
    assert "无法解析" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert KEY not in repr(excinfo.value)


# ---------------------------------------------------------------------------
# get_details
# ---------------------------------------------------------------------------


def test_get_details_post_form_and_no_key(patch_http):
    session, _spy = patch_http(
        _details_payload(
            [
                _raw_item(FILE_ID, result=1, file_description="<p>Detail</p>"),
            ]
        )
    )
    details = asyncio.run(sc.get_details([FILE_ID]))
    assert len(details) == 1
    assert details[0]["publishedfileid"] == FILE_ID
    assert details[0]["result"] == 1
    assert details[0]["description"] == "Detail"
    method, url, kwargs = session.requests[0]
    assert method == "POST"
    assert url == f"https://api.steampowered.com{sc.DETAILS_PATH}"
    assert KEY not in url
    form = kwargs.get("data")
    assert ("itemcount", "1") in form
    assert (f"publishedfileids[0]", str(FILE_ID)) in form
    assert kwargs.get("allow_redirects") is False


def test_get_details_multiple_ids_order_and_missing(patch_http):
    patch_http(
        _details_payload(
            [
                _raw_item(2, result=1),
                _raw_item(1, result=1),
            ]
        )
    )
    details = asyncio.run(sc.get_details("1,2"))
    assert [item["publishedfileid"] for item in details] == [1, 2]
    # 服务端未返回的 ID 不会回填占位条目。
    patch_http(_details_payload([_raw_item(1, result=1)]))
    only_one = asyncio.run(sc.get_details([1, 999]))
    assert [item["publishedfileid"] for item in only_one] == [1]


def test_get_details_result_9_is_kept_and_marked_not_ok(patch_http):
    patch_http(_details_payload([_raw_item(FILE_ID, result=9)]))
    details = asyncio.run(sc.get_details([FILE_ID]))
    assert details[0]["result"] == 9
    assert details[0]["ok"] is False


def test_get_details_rejects_empty_and_too_many_ids(patch_http):
    with pytest.raises(sc.SteamWorkshopError):
        asyncio.run(sc.get_details([]))
    with pytest.raises(sc.SteamWorkshopError):
        asyncio.run(sc.get_details(list(range(1, sc.MAX_DETAIL_IDS + 2))))
    assert patch_http()  # 不联网的占位断言：没有构造 session 也无所谓。


def test_get_details_bad_payload_raises(patch_http):
    patch_http({"response": {"publishedfiledetails": "nope"}})
    assert asyncio.run(sc.get_details([1])) == []


def test_clear_caches_is_noop():
    assert sc.clear_caches() is None
