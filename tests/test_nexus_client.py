"""nexus_client 单元测试（全部离线：假 aiohttp session / 假数据，不联网）。

覆盖：

- 请求头（apikey / Application-Name / Application-Version / User-Agent）与
  URL 不含 Key；
- ``validate_api_key``：成功、401、403、429（重试成功 / 重试耗尽）、网络异常；
- 游戏列表缓存（10 分钟 TTL / force / clear）与标题匹配（exact / contains /
  tokens / 中英混合标题 / 无候选回退）；
- ``list_latest`` / ``list_trending``（404 回退 latest）/ ``list_updated``
  （周期校验、排序、条数上限、本地分页数据）；
- ``get_mod`` 详情（HTML/BBCode 清洗、页面 / 图片地址校验）与 ``get_files``；
- ``resolve_download``：指定文件 / 自动挑主文件 / 非 Premium 403 /
  不可信直链拒绝 / 无文件；
- SSRF：API 只允许 api.nexusmods.com，下载直链只允许 *.nexusmods.com 与
  *.nexus-cdn.com；错误消息脱敏，绝不包含 API Key。
"""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest

import nexus_client as nc

KEY = "TEST_NEXUS_API_KEY_1234"
DOMAIN = "skyrimspecialedition"

GAMES_PAYLOAD = [
    {
        "domain_name": "skyrimspecialedition",
        "name": "Skyrim Special Edition",
        "genre": "RPG",
        "file_count": 12345,
        "downloads": 999,
        "icon_url": "https://staticdelivery.nexusmods.com/games/1704/icon.png",
    },
    {
        "domain_name": "hades2",
        "name": "Hades II",
        "genre": "Roguelike",
        "file_count": 10,
        "downloads": 5,
        "icon_url": "https://evil.example.com/icon.png",
    },
    {"domain_name": "bad domain", "name": "Broken"},
]


def _detail_payload(**overrides):
    payload = {
        "mod_id": 12345,
        "name": "Unofficial Patch",
        "summary": "Fixes many bugs",
        "description": "<p>Hello <b>world</b></p>[b]Bold[/b] [img]https://x/y.png[/img]",
        "author": "AuthorName",
        "uploaded_by": "Uploader",
        "version": "1.2.3",
        "updated_time": "2026-12-11T10:00:00+00:00",
        "created_time": "2024-01-01T00:00:00+00:00",
        "adult_content": False,
        "mod_page_url": "https://www.nexusmods.com/skyrimspecialedition/mods/12345",
        "picture_url": "https://staticdelivery.nexusmods.com/images/1704/full.png",
        "mod_downloads": 8888,
        "mod_unique_downloads": 777,
        "mod_endorsements": 66,
        "category_name": "Patches",
        "file_count": 2,
    }
    payload.update(overrides)
    return payload


def _files_payload():
    return {
        "files": [
            {
                "file_id": 1002,
                "file_name": "Patch-1.0.7z",
                "category_name": "OPTIONAL",
                "file_size": 2048,
                "uploaded_time": "2026-12-10T00:00:00+00:00",
                "mod_version": "1.0",
                "is_primary": False,
                "description": "<p>optional</p>",
            },
            {
                "file_id": 1001,
                "file_name": "Patch-1.0.zip",
                "category_name": "MAIN",
                "file_size": 1024,
                "uploaded_time": "2026-12-11T00:00:00+00:00",
                "mod_version": "1.0",
                "is_primary": True,
                "description": "main",
            },
            {
                "file_id": 1003,
                "file_name": "Patch-0.9.zip",
                "category_name": "OLD_VERSION",
                "file_size": 512,
                "uploaded_time": "2025-01-01T00:00:00+00:00",
                "mod_version": "0.9",
                "is_primary": False,
                "description": "",
            },
        ]
    }


DOWNLOAD_URI = (
    "https://cf-files.nexusmods.com/cdn/1704/12345/Patch-1.0.zip"
    "?md5=abc&expires=999&user_id=1"
)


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

    def get(self, url, **kwargs):
        self.requests.append((str(url), dict(kwargs)))
        if not self._responses:
            raise AssertionError(f"意外的 HTTP 请求：{url}")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _as_response(item)


class _SessionSpy:
    """记录 ClientSession 构造参数（断言请求头 / UA）。"""

    def __init__(self, responses):
        self.session = _FakeSession(responses)
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(dict(kwargs))
        return self.session


@pytest.fixture(autouse=True)
def _isolate_cache():
    nc.clear_cache()
    yield
    nc.clear_cache()


@pytest.fixture()
def patch_http(monkeypatch):
    """替换 aiohttp.ClientSession；返回 (session, spy)。"""

    def _patch(*responses):
        spy = _SessionSpy(list(responses))
        monkeypatch.setattr(nc.aiohttp, "ClientSession", spy)
        monkeypatch.setattr(nc, "RETRY_BASE_DELAY_SECONDS", 0)
        monkeypatch.setattr(nc, "RETRY_AFTER_MAX_SECONDS", 0)
        return spy.session, spy

    return _patch


# ---------------------------------------------------------------------------
# 请求头 / 参数校验
# ---------------------------------------------------------------------------


def test_request_headers_and_url_never_contain_key(patch_http):
    session, spy = patch_http(GAMES_PAYLOAD)
    asyncio.run(nc.fetch_games(KEY))
    headers = spy.calls[0].get("headers") or {}
    assert headers["apikey"] == KEY
    assert headers["Application-Name"] == "freedeckCY"
    assert headers["Application-Version"] == nc.APP_VERSION
    assert headers["User-Agent"].startswith("freedeckCY/")
    assert headers["Accept"] == "application/json"
    assert KEY not in session.requests[0][0]


@pytest.mark.parametrize(
    "value",
    ["", "   ", "short", "bad key with space", "bad\nkey12345", "x" * 513],
)
def test_normalize_api_key_rejects_invalid(value):
    with pytest.raises(nc.NexusError):
        nc.normalize_api_key(value)


def test_normalize_api_key_accepts_valid_and_never_echoes_key():
    assert nc.normalize_api_key("  " + KEY + "  ") == KEY
    try:
        nc.normalize_api_key("bad key with space")
    except nc.NexusError as exc:
        assert "bad key with space" not in str(exc)


@pytest.mark.parametrize(
    "value",
    ["", "../evil", "Skyrim Special Edition", "a" * 65, "bad/domain", "-bad"],
)
def test_normalize_game_domain_rejects_invalid(value):
    with pytest.raises(nc.NexusError):
        nc.normalize_game_domain(value)


def test_normalize_game_domain_lowercases_and_strips():
    assert nc.normalize_game_domain(" SkyrimSpecialEdition/ ") == DOMAIN


@pytest.mark.parametrize("value", ["", "abc", "-1", "0", "1.5", "99999999999999"])
def test_normalize_mod_id_rejects_invalid(value):
    with pytest.raises(nc.NexusError):
        nc.normalize_mod_id(value)


def test_normalize_page_and_query():
    assert nc.normalize_page(0) == 1
    assert nc.normalize_page("3") == 3
    with pytest.raises(nc.NexusError):
        nc.normalize_page(101)
    assert nc.normalize_query("  a  b  ") == "a b"
    assert len(nc.normalize_query("x" * 500)) == nc.MAX_QUERY_LENGTH


# ---------------------------------------------------------------------------
# validate_api_key
# ---------------------------------------------------------------------------


def test_validate_api_key_success_returns_user_without_email(patch_http):
    patch_http(
        {
            "user_id": 42,
            "name": "tester",
            "is_premium": True,
            "is_supporter": True,
            "email": "secret@example.com",
            "profile_url": "https://www.nexusmods.com/users/42",
        }
    )
    result = asyncio.run(nc.validate_api_key(KEY))
    assert result["valid"] is True
    assert result["error"] == ""
    assert result["user"]["user_id"] == 42
    assert result["user"]["name"] == "tester"
    assert result["user"]["is_premium"] is True
    assert "email" not in result["user"]
    assert KEY not in json.dumps(result, ensure_ascii=False)


def test_validate_api_key_401_returns_invalid_without_raising(patch_http):
    patch_http({"status": 401})
    result = asyncio.run(nc.validate_api_key(KEY))
    assert result["valid"] is False
    assert result["user"] == {}
    assert "401" in result["error"]
    assert KEY not in result["error"]


def test_validate_api_key_403_returns_invalid(patch_http):
    patch_http({"status": 403})
    result = asyncio.run(nc.validate_api_key(KEY))
    assert result["valid"] is False
    assert "403" in result["error"]


def test_validate_api_key_429_retries_then_succeeds(patch_http):
    session, _spy = patch_http(
        {"status": 429, "headers": {"Retry-After": "0"}},
        {"user_id": 1, "name": "tester"},
    )
    result = asyncio.run(nc.validate_api_key(KEY))
    assert result["valid"] is True
    assert len(session.requests) == 2


def test_request_retries_429_exhausted(patch_http):
    session, _spy = patch_http(
        {"status": 429}, {"status": 429}, {"status": 429}
    )
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.fetch_games(KEY))
    assert "429" in str(excinfo.value)
    assert len(session.requests) == nc.MAX_RETRIES + 1


def test_request_retries_5xx_then_succeeds(patch_http):
    session, _spy = patch_http({"status": 503}, GAMES_PAYLOAD)
    games = asyncio.run(nc.fetch_games(KEY))
    assert games
    assert len(session.requests) == 2


def test_request_network_error_retries_and_redacts_key(patch_http):
    error = aiohttp.ClientError(f"boom apikey={KEY}")
    patch_http(error, error, error)
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.fetch_games(KEY))
    text = str(excinfo.value)
    assert "网络错误" in text
    assert KEY not in text


def test_request_timeout_is_retryable(patch_http):
    patch_http(asyncio.TimeoutError(), GAMES_PAYLOAD)
    games = asyncio.run(nc.fetch_games(KEY))
    assert games


def test_request_malformed_json_raises(patch_http):
    patch_http({"payload": None, "json_error": ValueError("bad json")})
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.fetch_games(KEY))
    assert "无法解析" in str(excinfo.value)


def test_request_404_message(patch_http):
    patch_http({"status": 404})
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.get_mod(KEY, DOMAIN, 1))
    assert "404" in str(excinfo.value)


def test_retry_delay_honors_retry_after(monkeypatch):
    monkeypatch.setattr(nc, "RETRY_BASE_DELAY_SECONDS", 0.5)
    monkeypatch.setattr(nc, "RETRY_MAX_DELAY_SECONDS", 4.0)
    monkeypatch.setattr(nc, "RETRY_AFTER_MAX_SECONDS", 8.0)
    assert nc._retry_delay(0, 3.0) == 3.0
    assert nc._retry_delay(0, 0.0) == 0.5
    assert nc._retry_delay(10, 0.0) == 4.0
    assert nc._retry_delay(0, 99.0) == 8.0


def test_parse_retry_after_header_variants():
    assert nc._parse_retry_after({"Retry-After": "4"}) == 4.0
    assert nc._parse_retry_after({"retry-after": "999"}) == nc.RETRY_AFTER_MAX_SECONDS
    assert nc._parse_retry_after({"Retry-After": "not-a-number"}) == 0.0
    assert nc._parse_retry_after({}) == 0.0


# ---------------------------------------------------------------------------
# 游戏列表 / 匹配
# ---------------------------------------------------------------------------


def test_fetch_games_normalizes_and_caches(patch_http):
    session, _spy = patch_http(GAMES_PAYLOAD, GAMES_PAYLOAD)
    first = asyncio.run(nc.fetch_games(KEY))
    assert [item["domain_name"] for item in first] == ["hades2", "skyrimspecialedition"]
    assert first[1]["file_count"] == 12345
    assert first[1]["icon"].startswith("https://staticdelivery.nexusmods.com/")
    # 非法图片域名被丢弃
    assert first[0]["icon"] == ""
    assert nc.cached_games_count() == 2
    assert nc.cached_game(DOMAIN)["name"] == "Skyrim Special Edition"

    # 10 分钟 TTL 内命中缓存，不再发请求。
    second = asyncio.run(nc.fetch_games(KEY))
    assert second == first
    assert len(session.requests) == 1

    # 缓存过期后重新拉取。
    nc._GAMES_CACHE["expires_at"] = 0
    asyncio.run(nc.fetch_games(KEY))
    assert len(session.requests) == 2


def test_fetch_games_force_refresh(patch_http):
    session, _spy = patch_http(GAMES_PAYLOAD, [])
    asyncio.run(nc.fetch_games(KEY))
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.fetch_games(KEY, force=True))
    assert len(session.requests) == 2


def test_fetch_games_rejects_non_list_payload(patch_http):
    patch_http({"unexpected": True})
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.fetch_games(KEY))


GAMES = [
    {"domain_name": "skyrimspecialedition", "name": "Skyrim Special Edition"},
    {"domain_name": "hades2", "name": "Hades II"},
    {"domain_name": "baldursgate3", "name": "Baldur's Gate 3"},
    {"domain_name": "thewitcher3", "name": "The Witcher 3 Wild Hunt"},
]


def _match(title):
    return nc.match_games(title, GAMES)


def test_match_exact():
    result = _match("Skyrim Special Edition")
    assert result["match"]["domain_name"] == "skyrimspecialedition"
    assert result["candidates"][0]["score"] == 100


def test_match_contains():
    result = _match("The Elder Scrolls V: Skyrim Special Edition")
    assert result["match"]["domain_name"] == "skyrimspecialedition"
    assert result["candidates"][0]["match_type"] == "contains"


def test_match_title_inside_game_name():
    result = _match("Hades II")
    assert result["match"]["domain_name"] == "hades2"


def test_match_tokens_fallback():
    result = _match("Wild Hunt: The Witcher 3")
    assert result["match"]["domain_name"] == "thewitcher3"
    assert result["candidates"][0]["match_type"] in {"tokens", "contains"}


def test_match_splits_chinese_english_title():
    result = nc.match_games("博德之门3/Baldur's Gate 3", GAMES)
    assert result["match"]["domain_name"] == "baldursgate3"


def test_match_no_candidates_returns_name_sorted_fallback():
    games = [
        {"domain_name": "zeta", "name": "Zeta Game"},
        {"domain_name": "alpha", "name": "Alpha Game"},
    ]
    result = nc.match_games("Totally Different", games)
    assert result["match"] == {}
    assert result["fallback_all"] is True
    assert [item["domain_name"] for item in result["candidates"]] == ["alpha", "zeta"]


def test_match_empty_games():
    result = nc.match_games("Skyrim", [])
    assert result["match"] == {}
    assert result["candidates"] == []


def test_search_games_returns_match_candidates_and_search_url(patch_http):
    patch_http(GAMES_PAYLOAD)
    result = asyncio.run(nc.search_games("Skyrim Special Edition", KEY))
    assert result["match"]["domain_name"] == DOMAIN
    assert result["games_count"] == 2
    assert result["candidates"]
    assert "gsearch=Skyrim" in result["search_url"]
    assert result["search_url"].startswith("https://www.nexusmods.com/search/")


def test_search_games_requires_title():
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.search_games("   ", KEY))


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def _list_entry(**overrides):
    payload = {
        "mod_id": 111,
        "name": "Some Mod",
        "summary": "Does things",
        "author": "Author",
        "version": "1.0",
        "picture_url": "https://staticdelivery.nexusmods.com/images/1704/thumb.png",
        "mod_page_url": "https://www.nexusmods.com/skyrimspecialedition/mods/111",
        "mod_downloads": 123,
        "updated_time": "2026-12-11T00:00:00+00:00",
        "adult_content": False,
    }
    payload.update(overrides)
    return payload


def test_list_latest_normalizes_and_paginates(patch_http):
    session, _spy = patch_http([_list_entry()])
    payload = asyncio.run(nc.list_latest(KEY, DOMAIN, page=2, count=1))
    assert payload["mode"] == "latest"
    assert payload["page"] == 2
    assert payload["page_size"] == 1
    assert payload["next"] == 3
    assert payload["results"][0]["mod_id"] == 111
    assert payload["results"][0]["author"] == "Author"
    assert payload["results"][0]["page_url"].startswith("https://www.nexusmods.com/")
    assert payload["results"][0]["needs_detail"] is False
    assert (
        session.requests[0][0]
        == f"https://api.nexusmods.com/v1/games/{DOMAIN}/mods/latest_added.json?count=1&page=2"
    )


def test_list_latest_empty_page_has_no_next(patch_http):
    patch_http([])
    payload = asyncio.run(nc.list_latest(KEY, DOMAIN))
    assert payload["results"] == []
    assert payload["next"] is None


def test_list_latest_rejects_bad_payload(patch_http):
    patch_http({"mods": []})
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.list_latest(KEY, DOMAIN))


def test_list_trending_normalizes(patch_http):
    session, _spy = patch_http([_list_entry(name="Trending")])
    payload = asyncio.run(nc.list_trending(KEY, DOMAIN))
    assert payload["mode"] == "trending"
    assert payload["fallback"] == ""
    assert payload["results"][0]["name"] == "Trending"
    assert "trending.json" in session.requests[0][0]


def test_list_trending_falls_back_to_latest_on_404(patch_http):
    session, _spy = patch_http({"status": 404}, [_list_entry()])
    payload = asyncio.run(nc.list_trending(KEY, DOMAIN))
    assert payload["mode"] == "trending"
    assert payload["fallback"] == "latest"
    assert any("热门" in warning for warning in payload["warnings"])
    assert len(session.requests) == 2
    assert "trending.json" in session.requests[0][0]
    assert "latest_added.json" in session.requests[1][0]


def test_list_trending_401_does_not_fallback(patch_http):
    patch_http({"status": 401})
    with pytest.raises(nc.NexusAuthError):
        asyncio.run(nc.list_trending(KEY, DOMAIN))


def test_list_updated_sorts_and_limits(patch_http):
    session, _spy = patch_http(
        [
            {"mod_id": 1, "latest_file_update": "2026-12-01T00:00:00Z", "latest_mod_activity": "2026-12-01T00:00:00Z"},
            {"mod_id": 2, "latest_file_update": "2026-12-11T00:00:00Z", "latest_mod_activity": "2026-12-11T00:00:00Z"},
            {"mod_id": 0, "latest_file_update": "2026-12-12T00:00:00Z"},
            {"mod_id": 3, "latest_file_update": 1},
        ]
    )
    payload = asyncio.run(nc.list_updated(KEY, DOMAIN, period="1m", limit=2))
    assert payload["mode"] == "updated"
    assert payload["period"] == "1m"
    assert payload["total"] == 2
    assert [item["mod_id"] for item in payload["results"]] == [2, 1]
    assert payload["results"][0]["needs_detail"] is True
    assert f"period=1m" in session.requests[0][0]


def test_list_updated_invalid_period_rejects_without_request(patch_http):
    session, _spy = patch_http()
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.list_updated(KEY, DOMAIN, period="2y"))
    assert session.requests == []


# ---------------------------------------------------------------------------
# 详情 / 文件
# ---------------------------------------------------------------------------


def test_get_mod_normalizes_and_cleans_description(patch_http):
    patch_http(_detail_payload())
    detail = asyncio.run(nc.get_mod(KEY, DOMAIN, 12345))
    assert detail["mod_id"] == 12345
    assert detail["name"] == "Unofficial Patch"
    assert "Hello" in detail["description"]
    assert "<p>" not in detail["description"]
    assert "[b]" not in detail["description"]
    assert "Bold" in detail["description"]
    assert detail["author"] == "AuthorName"
    assert detail["downloads"] == 8888
    assert detail["page_url"] == "https://www.nexusmods.com/skyrimspecialedition/mods/12345"
    assert detail["picture_url"].startswith("https://staticdelivery.nexusmods.com/")


def test_get_mod_drops_untrusted_page_and_picture(patch_http):
    patch_http(
        _detail_payload(
            mod_page_url="https://evil.example.com/mod",
            picture_url="http://staticdelivery.nexusmods.com/x.png",
        )
    )
    detail = asyncio.run(nc.get_mod(KEY, DOMAIN, 12345))
    assert detail["page_url"] == "https://www.nexusmods.com/skyrimspecialedition/mods/12345"
    assert detail["picture_url"] == ""


def test_get_mod_uses_requested_id_even_if_payload_differs(patch_http):
    patch_http(_detail_payload(mod_id=999))
    detail = asyncio.run(nc.get_mod(KEY, DOMAIN, 12345))
    assert detail["mod_id"] == 12345


def test_get_mod_rejects_bad_payload(patch_http):
    patch_http([1, 2, 3])
    with pytest.raises(nc.NexusError):
        asyncio.run(nc.get_mod(KEY, DOMAIN, 12345))


def test_get_files_normalizes(patch_http):
    session, _spy = patch_http(_files_payload())
    files = asyncio.run(nc.get_files(KEY, DOMAIN, 12345))
    assert [item["file_id"] for item in files] == [1002, 1001, 1003]
    assert files[0]["archive"] is True
    assert files[1]["is_primary"] is True
    assert files[2]["is_old"] is True
    assert files[0]["description"] == "optional"
    assert (
        session.requests[0][0]
        == f"https://api.nexusmods.com/v1/games/{DOMAIN}/mods/12345/files.json"
    )


def test_get_files_empty(patch_http):
    patch_http({"files": []})
    assert asyncio.run(nc.get_files(KEY, DOMAIN, 1)) == []


# ---------------------------------------------------------------------------
# 下载直链
# ---------------------------------------------------------------------------


def test_resolve_download_explicit_file(patch_http):
    session, _spy = patch_http(
        _files_payload(),
        [{"name": "Patch-1.0.zip", "short_name": "Patch", "URI": DOWNLOAD_URI}],
    )
    resolved = asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345, file_id=1001))
    assert resolved["file_id"] == 1001
    assert resolved["filename"] == "Patch-1.0.zip"
    assert resolved["download_url"] == DOWNLOAD_URI
    assert resolved["size_bytes"] == 1024
    assert resolved["needs_premium"] is False
    assert resolved["page_url"] == "https://www.nexusmods.com/skyrimspecialedition/mods/12345"
    assert len(session.requests) == 2
    assert (
        session.requests[1][0]
        == f"https://api.nexusmods.com/v1/games/{DOMAIN}/mods/12345/files/1001/download_link.json"
    )


def test_resolve_download_auto_selects_primary_archive(patch_http):
    session, _spy = patch_http(
        _files_payload(), [{"name": "Patch-1.0.zip", "URI": DOWNLOAD_URI}]
    )
    resolved = asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345))
    assert resolved["file_id"] == 1001
    assert "/files/1001/download_link.json" in session.requests[1][0]


def test_resolve_download_non_premium_403_raises_needs_premium(patch_http):
    patch_http(_files_payload(), {"status": 403})
    with pytest.raises(nc.NexusPremiumRequired) as excinfo:
        asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345))
    error = excinfo.value
    assert error.needs_premium is True
    assert "Premium" in str(error)
    assert error.page_url == "https://www.nexusmods.com/skyrimspecialedition/mods/12345"
    assert KEY not in str(error)


@pytest.mark.parametrize(
    "uri",
    [
        "http://cf-files.nexusmods.com/cdn/1704/1/x.zip",
        "https://evil.example.com/x.zip",
        "https://nexusmods.com.evil.example/x.zip",
        "https://cf-files.nexusmods.com:8443/x.zip",
        "https://user:pass@cf-files.nexusmods.com/x.zip",
    ],
)
def test_resolve_download_rejects_untrusted_link(patch_http, uri):
    patch_http(_files_payload(), [{"name": "x.zip", "URI": uri}])
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345))
    assert "下载直链" in str(excinfo.value)


def test_resolve_download_accepts_nexus_cdn(patch_http):
    uri = "https://supporter-files.nexus-cdn.com/cdn/1704/1/x.rar?md5=1"
    patch_http(_files_payload(), [{"name": "x.rar", "URI": uri}])
    resolved = asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345))
    assert resolved["download_url"] == uri


def test_resolve_download_unknown_file_id(patch_http):
    patch_http(_files_payload())
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345, file_id=999999))
    assert "不存在该文件" in str(excinfo.value)


def test_resolve_download_no_files(patch_http):
    session, _spy = patch_http({"files": []})
    with pytest.raises(nc.NexusError) as excinfo:
        asyncio.run(nc.resolve_download(KEY, DOMAIN, 12345))
    assert "没有可下载的文件" in str(excinfo.value)
    assert len(session.requests) == 1


# ---------------------------------------------------------------------------
# SSRF / URL 校验 / 脱敏
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://api.nexusmods.com/v1/games.json",
        "https://evil.example.com/v1/games.json",
        "https://api.nexusmods.com.evil.example/v1/games.json",
        "https://api.nexusmods.com:8443/v1/games.json",
        "https://user:pass@api.nexusmods.com/v1/games.json",
        "https://api.nexusmods.com/other/games.json",
    ],
)
def test_validate_api_url_rejects_ssrf(url):
    with pytest.raises(nc.NexusError):
        nc._validate_api_url(url)


def test_validate_api_url_accepts_official():
    assert (
        nc._validate_api_url("https://api.nexusmods.com/v1/games.json")
        == "https://api.nexusmods.com/v1/games.json"
    )


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://cf-files.nexusmods.com/cdn/1/a.zip", True),
        ("https://staticdelivery.nexusmods.com/images/a.png", True),
        ("https://supporter-files.nexus-cdn.com/cdn/1/a.7z", True),
        ("https://nexusmods.com/a.zip", True),
        ("http://cf-files.nexusmods.com/cdn/1/a.zip", False),
        ("https://evil.example.com/a.zip", False),
        ("https://nexusmods.com.evil.example/a.zip", False),
        ("https://user:pass@cf-files.nexusmods.com/a.zip", False),
        ("", False),
    ],
)
def test_safe_download_url(url, expected):
    assert bool(nc._safe_download_url(url)) is expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.nexusmods.com/skyrimspecialedition/mods/1", True),
        ("https://nexusmods.com/skyrimspecialedition/mods/1", True),
        ("https://api.nexusmods.com/v1/games.json", False),
        ("http://www.nexusmods.com/x", False),
    ],
)
def test_safe_web_url(url, expected):
    assert bool(nc._safe_web_url(url)) is expected


def test_redact_text_hides_key_and_apikey_patterns():
    text = f"apikey={KEY} and raw {KEY} with API_KEY=secret"
    redacted = nc.redact_text(text, KEY)
    assert KEY not in redacted
    assert "secret" not in redacted
    assert "<redacted>" in redacted


def test_session_errors_never_include_key(patch_http):
    patch_http({"status": 401})
    try:
        asyncio.run(nc.fetch_games(KEY))
    except nc.NexusAuthError as exc:
        assert KEY not in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected NexusAuthError")


def test_page_url_helpers():
    assert bool(nc.nexus_mod_page_url(DOMAIN, 7))
    assert nc.nexus_mod_page_url("../bad", 7) == ""
    assert "gsearch=" in nc.mod_search_url(DOMAIN, "dragon")
    assert nc.game_search_url("") == "https://www.nexusmods.com/search/?gsearch="
