"""thunderstore_client 单元测试（全部离线：假 aiohttp session，不联网）。

覆盖：

- 社区列表分页（cursor 跟随 / 去重 / 条数上限 / 进程内 TTL 缓存 / force 刷新）；
- find_community：精确匹配、别名、token 兜底、无匹配返回空；
- search_mods：cyberstorm listing 字段归一化、分页 next、page_size、空查询、
  越界页 404 返回空页；
- get_mod / list_versions：详情 + latest、版本列表排序与字段归一化；
- resolve_install：latest / 指定版本 / 版本不存在 / 恶意或非法 download_url
  回退到规范下载地址；
- 错误：404、429 与 5xx 重试、重试耗尽、网络异常、JSON 解析失败、非法组件；
- SSRF：分页 next_link 指向外部域名必须拒绝；下载直链只允许 thunderstore.io 域。
"""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

import thunderstore_client as tc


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
    """把「响应描述 dict」或「JSON 返回体」转成 _FakeResponse。"""
    if isinstance(item, _FakeResponse):
        return item
    if isinstance(item, dict) and (set(item) & {"status", "payload", "json_error"}):
        return _FakeResponse(**item)
    return _FakeResponse(payload=item)


class _FakeSession:
    def __init__(self, responses=(), raise_error=None):
        self._responses = [_as_response(item) for item in responses]
        self._raise_error = raise_error
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.requests.append((str(url), dict(kwargs)))
        if self._raise_error is not None:
            raise self._raise_error
        if not self._responses:
            raise AssertionError(f"意外的 HTTP 请求：{url}")
        return self._responses.pop(0)


class _SessionSpy:
    """记录 ClientSession 构造参数的工厂（用于断言 User-Agent）。"""

    def __init__(self, responses, *, raise_error=None):
        self.session = _FakeSession(responses, raise_error=raise_error)
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(dict(kwargs))
        return self.session


@pytest.fixture(autouse=True)
def _isolate_cache():
    tc.clear_cache()
    yield
    tc.clear_cache()


@pytest.fixture()
def patch_http(monkeypatch):
    """替换 aiohttp.ClientSession；返回 (session, spy)。"""

    def _patch(*responses, raise_error=None):
        spy = _SessionSpy(list(responses), raise_error=raise_error)
        monkeypatch.setattr(tc.aiohttp, "ClientSession", spy)
        monkeypatch.setattr(tc, "RETRY_BASE_DELAY_SECONDS", 0)
        return spy.session, spy

    return _patch


def _community_page(results, next_link=""):
    return {
        "pagination": {"next_link": next_link, "previous_link": None},
        "results": results,
    }


def _listing_page(results, *, count=1, next_url=""):
    return {
        "count": count,
        "next": next_url or None,
        "previous": None,
        "results": results,
    }


def _listing_raw(namespace="llmons", name="bb", **overrides):
    payload = {
        "namespace": namespace,
        "name": name,
        "description": "Better mod",
        "icon_url": "https://ccdn.thunderstore.io/live/repository/icons/x.png",
        "download_count": 58,
        "rating_count": 3,
        "last_updated": "2026-12-11T12:45:18Z",
        "categories": [{"id": "1", "name": "Mods", "slug": "mods"}],
        "is_deprecated": False,
        "is_nsfw": False,
        "community_identifier": "riskofrain2",
        "size": 2048,
        "datetime_created": "2026-12-10T05:02:53Z",
    }
    payload.update(overrides)
    return payload


def _detail_raw(**overrides):
    payload = {
        "namespace": "BepInEx",
        "name": "BepInExPack",
        "full_name": "BepInEx-BepInExPack",
        "owner": "BepInEx",
        "package_url": "https://thunderstore.io/package/BepInEx/BepInExPack/",
        "date_created": "2023-01-17T16:24:38Z",
        "date_updated": "2026-03-17T05:05:21Z",
        "total_downloads": 123,
        "is_deprecated": False,
        "is_pinned": True,
        "community_listings": [
            {"community": "riskofrain2", "categories": ["Mods"]},
            {"community": "ultrakill", "categories": ["Mods"]},
        ],
        "latest": {
            "version_number": "5.4.2305",
            "description": "Pack",
            "icon": "https://ccdn.thunderstore.io/live/repository/icons/BepInEx-BepInExPack-5.4.2305.png",
            "dependencies": ["BepInEx-BepInExPack-5.4.2100"],
            "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/",
            "website_url": "https://github.com/BepInEx/BepInEx",
            "downloads": 100,
            "date_created": "2026-03-17T05:05:21Z",
        },
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 社区列表
# ---------------------------------------------------------------------------


def test_list_communities_follows_cursor_pagination_and_normalizes(patch_http):
    next_link = "https://thunderstore.io/api/experimental/community/?cursor=cD0yMDI2LTA4LTA3"
    session, spy = patch_http(
        _community_page([{"identifier": "riskofrain2", "name": "Risk of Rain 2"}], next_link),
        _community_page(
            [
                {"identifier": "valheim", "name": "Valheim"},
                {"identifier": "riskofrain2", "name": "Risk of Rain 2"},
            ]
        ),
    )

    items = asyncio.run(tc.list_communities())

    assert [item["identifier"] for item in items] == ["riskofrain2", "valheim"]
    assert items[0] == {
        "identifier": "riskofrain2",
        "name": "Risk of Rain 2",
        "package_count": None,
    }
    assert len(session.requests) == 2
    assert session.requests[0][0] == "https://thunderstore.io/api/experimental/community/"
    assert session.requests[1][0] == next_link
    headers = spy.calls[0].get("headers") or {}
    assert "freedeckCY" in headers.get("User-Agent", "")
    assert headers.get("Accept") == "application/json"


def test_list_communities_includes_package_count_when_present(patch_http):
    patch_http(_community_page([{"identifier": "a", "name": "A", "package_count": 12}]))
    items = asyncio.run(tc.list_communities())
    assert items[0]["package_count"] == 12


def test_list_communities_uses_ttl_cache_and_force_refresh(patch_http):
    session, _spy = patch_http(
        _community_page([{"identifier": "a", "name": "A"}]),
        _community_page([{"identifier": "a", "name": "A"}]),
    )
    first = asyncio.run(tc.list_communities())
    assert len(first) == 1
    requests_after_first = len(session.requests)

    cached = asyncio.run(tc.list_communities())
    assert cached == first
    assert len(session.requests) == requests_after_first  # 命中缓存，不再发请求

    # TTL 过期后重新拉取。
    tc._COMMUNITY_CACHE["expires_at"] = 0.0
    refreshed = asyncio.run(tc.list_communities())
    assert refreshed == first
    assert len(session.requests) == requests_after_first + 1


def test_list_communities_force_refresh(patch_http):
    session, _spy = patch_http(
        _community_page([{"identifier": "a", "name": "A"}]),
        _community_page([{"identifier": "b", "name": "B"}]),
    )
    asyncio.run(tc.list_communities())
    refreshed = asyncio.run(tc.list_communities(force=True))
    assert [item["identifier"] for item in refreshed] == ["b"]
    assert len(session.requests) == 2


def test_list_communities_caps_pages(monkeypatch, patch_http):
    monkeypatch.setattr(tc, "MAX_COMMUNITY_PAGES", 2)
    link = "https://thunderstore.io/api/experimental/community/?cursor=next"
    session, _ = patch_http(
        _community_page([{"identifier": "a", "name": "A"}], link),
        _community_page([{"identifier": "b", "name": "B"}], link),
        _community_page([{"identifier": "c", "name": "C"}]),
    )
    items = asyncio.run(tc.list_communities())
    assert [item["identifier"] for item in items] == ["a", "b"]
    assert len(session.requests) == 2


def test_list_communities_rejects_external_cursor_link(patch_http):
    patch_http(
        _community_page(
            [{"identifier": "a", "name": "A"}],
            "https://evil.example.com/api/experimental/community/?cursor=x",
        )
    )
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.list_communities())
    assert "不受信任" in str(excinfo.value)


# ---------------------------------------------------------------------------
# find_community
# ---------------------------------------------------------------------------

COMMUNITIES = [
    {"identifier": "riskofrain2", "name": "Risk of Rain 2", "package_count": None},
    {"identifier": "v-rising", "name": "V Rising", "package_count": None},
    {"identifier": "lethal-company", "name": "Lethal Company", "package_count": None},
    {"identifier": "subnautica", "name": "Subnautica", "package_count": None},
    {
        "identifier": "subnautica-below-zero",
        "name": "Subnautica: Below Zero",
        "package_count": None,
    },
    {"identifier": "risk-of-rain-returns", "name": "Risk of Rain Returns", "package_count": None},
]


def _patch_communities(monkeypatch):
    async def _fake():
        return [dict(item) for item in COMMUNITIES]

    monkeypatch.setattr(tc, "list_communities", _fake)


def test_find_community_exact_and_punctuation(monkeypatch):
    _patch_communities(monkeypatch)
    assert asyncio.run(tc.find_community("Risk of Rain 2"))["identifier"] == "riskofrain2"
    assert asyncio.run(tc.find_community("V Rising"))["identifier"] == "v-rising"
    assert (
        asyncio.run(tc.find_community("Subnautica: Below Zero"))["identifier"]
        == "subnautica-below-zero"
    )


def test_find_community_alias_and_combined_title(monkeypatch):
    _patch_communities(monkeypatch)
    # 中文 / 英文组合标题：英文部分精确匹配
    assert asyncio.run(tc.find_community("雨中冒险2/Risk of Rain 2"))["identifier"] == "riskofrain2"
    # 中文别名
    assert asyncio.run(tc.find_community("致命公司"))["identifier"] == "lethal-company"


def test_find_community_returns_empty_when_no_match(monkeypatch):
    _patch_communities(monkeypatch)
    assert asyncio.run(tc.find_community("Stardew Valley")) == {}
    assert asyncio.run(tc.find_community("")) == {}


def test_find_community_prefers_exact_over_containment(monkeypatch):
    _patch_communities(monkeypatch)
    # "Subnautica" 精确匹配优先于 "Subnautica: Below Zero"
    assert asyncio.run(tc.find_community("Subnautica"))["identifier"] == "subnautica"
    # 更长的标题优先匹配更完整的社区
    assert (
        asyncio.run(tc.find_community("Subnautica Below Zero"))["identifier"]
        == "subnautica-below-zero"
    )


# ---------------------------------------------------------------------------
# search_mods
# ---------------------------------------------------------------------------


def test_search_mods_normalizes_results_and_next_page(patch_http):
    session, _ = patch_http(
        _listing_page(
            [_listing_raw()],
            count=41,
            next_url="https://thunderstore.io/api/cyberstorm/listing/riskofrain2/?page=2",
        )
    )
    result = asyncio.run(tc.search_mods("riskofrain2", " better "))
    assert result["total"] == 41
    assert result["page"] == 1
    assert result["page_size"] == 20
    assert result["next"] == 2
    assert result["query"] == "better"
    item = result["results"][0]
    assert item["namespace"] == "llmons"
    assert item["name"] == "bb"
    assert item["full_name"] == "llmons-bb"
    assert item["description"] == "Better mod"
    assert item["icon"].startswith("https://ccdn.thunderstore.io/")
    assert item["url"] == "https://thunderstore.io/c/riskofrain2/p/llmons/bb/"
    assert item["downloads"] == 58
    assert item["rating"] == 3
    assert item["updated"] == "2026-12-11T12:45:18Z"
    assert item["deprecated"] is False
    assert item["nsfw"] is False
    assert item["categories"] == ["Mods"]
    request_url = session.requests[0][0]
    assert request_url.startswith(
        "https://thunderstore.io/api/cyberstorm/listing/riskofrain2/?"
    )
    assert "page=1" in request_url
    assert "q=better" in request_url


def test_search_mods_empty_query_omits_q(patch_http):
    session, _ = patch_http(_listing_page([], count=0))
    result = asyncio.run(tc.search_mods("riskofrain2", ""))
    assert result["total"] == 0
    assert result["next"] is None
    assert "q=" not in session.requests[0][0]


def test_search_mods_out_of_range_page_returns_empty(patch_http):
    patch_http({"status": 404, "payload": {"detail": "Invalid page"}})
    result = asyncio.run(tc.search_mods("riskofrain2", "x", page=99))
    assert result["total"] == 0
    assert result["results"] == []
    assert result["next"] is None


def test_search_mods_rejects_invalid_community_and_page(patch_http):
    patch_http()
    with pytest.raises(tc.ThunderstoreError):
        asyncio.run(tc.search_mods("../evil", "x"))
    with pytest.raises(tc.ThunderstoreError):
        asyncio.run(tc.search_mods("riskofrain2", "x", page=tc.MAX_SEARCH_PAGE + 1))


def test_search_mods_retries_5xx_then_succeeds(patch_http):
    session, _ = patch_http(
        {"status": 503, "payload": {}},
        {"status": 500, "payload": {}},
        _listing_page([_listing_raw()], count=1),
    )
    result = asyncio.run(tc.search_mods("riskofrain2", "better"))
    assert result["total"] == 1
    assert len(session.requests) == 3


def test_search_mods_429_exhausts_retries(patch_http):
    session, _ = patch_http(
        {"status": 429, "payload": {}},
        {"status": 429, "payload": {}},
        {"status": 429, "payload": {}},
    )
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.search_mods("riskofrain2", "x"))
    assert excinfo.value.status == 429
    assert "429" in str(excinfo.value)
    assert len(session.requests) == tc.MAX_RETRIES + 1


def test_search_mods_network_error_is_wrapped(patch_http):
    patch_http(raise_error=aiohttp.ClientError("boom"))
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.search_mods("riskofrain2", "x"))
    assert "网络" in str(excinfo.value)


def test_search_mods_invalid_json_raises(patch_http):
    patch_http({"status": 200, "json_error": ValueError("bad json")})
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.search_mods("riskofrain2", "x"))
    assert "无法解析" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 详情 / 版本
# ---------------------------------------------------------------------------


def test_get_mod_normalizes_detail_and_latest(patch_http):
    patch_http(_detail_raw())
    detail = asyncio.run(tc.get_mod("BepInEx", "BepInExPack"))
    assert detail["full_name"] == "BepInEx-BepInExPack"
    assert detail["owner"] == "BepInEx"
    assert detail["communities"] == ["riskofrain2", "ultrakill"]
    assert detail["page_url"] == (
        "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/"
    )
    latest = detail["latest"]
    assert latest["version"] == "5.4.2305"
    assert latest["dependencies"] == ["BepInEx-BepInExPack-5.4.2100"]
    assert latest["download_url"].startswith("https://thunderstore.io/package/download/")
    assert latest["website_url"] == "https://github.com/BepInEx/BepInEx"


def test_get_mod_404_raises(patch_http):
    patch_http({"status": 404, "payload": {"detail": "Not found"}})
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.get_mod("NoSuch", "Mod"))
    assert excinfo.value.status == 404
    assert "404" in str(excinfo.value)


def test_get_mod_rejects_invalid_namespace(patch_http):
    patch_http()
    with pytest.raises(tc.ThunderstoreError):
        asyncio.run(tc.get_mod("../evil", "mod"))


def test_list_versions_sorted_newest_first(patch_http):
    patch_http(
        [
            {
                "version_number": "1.0.0",
                "datetime_created": "2024-01-01T00:00:00Z",
                "download_count": 1,
                "download_url": "https://thunderstore.io/package/download/A/B/1.0.0/",
            },
            {
                "version_number": "2.0.0",
                "datetime_created": "2025-01-01T00:00:00Z",
                "download_count": 2,
                "download_url": "https://thunderstore.io/package/download/A/B/2.0.0/",
            },
        ]
    )
    versions = asyncio.run(tc.list_versions("A", "B"))
    assert [item["version"] for item in versions] == ["2.0.0", "1.0.0"]
    assert versions[0]["downloads"] == 2


# ---------------------------------------------------------------------------
# resolve_install
# ---------------------------------------------------------------------------


def test_resolve_install_latest(patch_http):
    patch_http(_detail_raw())
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack"))
    assert resolved["version"] == "5.4.2305"
    assert resolved["download_url"] == (
        "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/"
    )
    assert resolved["filename"] == "BepInEx-BepInExPack-5.4.2305.zip"
    assert resolved["source"] == "thunderstore"


def test_resolve_install_specific_version(patch_http):
    patch_http(
        _detail_raw(),
        [
            {
                "version_number": "5.4.2305",
                "datetime_created": "2026-01-01T00:00:00Z",
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/",
            },
            {
                "version_number": "5.4.2100",
                "datetime_created": "2023-01-01T00:00:00Z",
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2100/",
            },
        ],
    )
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack", "5.4.2100"))
    assert resolved["version"] == "5.4.2100"
    assert resolved["download_url"].endswith("/5.4.2100/")


def test_resolve_install_unknown_version_raises(patch_http):
    patch_http(
        _detail_raw(),
        [
            {
                "version_number": "5.4.2305",
                "datetime_created": "2026-01-01T00:00:00Z",
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/",
            }
        ],
    )
    with pytest.raises(tc.ThunderstoreError) as excinfo:
        asyncio.run(tc.resolve_install("BepInEx", "BepInExPack", "9.9.9"))
    assert "9.9.9" in str(excinfo.value)


def test_resolve_install_drops_untrusted_download_url(patch_http):
    detail = _detail_raw()
    detail["latest"]["download_url"] = "https://evil.example.com/malware.zip"
    patch_http(detail)
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack"))
    assert resolved["download_url"] == (
        "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/"
    )


def test_resolve_install_accepts_cdn_subdomain_download_url(patch_http):
    detail = _detail_raw()
    detail["latest"]["download_url"] = (
        "https://gcdn.thunderstore.io/live/repository/packages/BepInEx-BepInExPack-5.4.2305.zip"
    )
    patch_http(detail)
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack"))
    assert resolved["download_url"].startswith("https://gcdn.thunderstore.io/")


# ---------------------------------------------------------------------------
# SSRF / URL 安全辅助
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://thunderstore.io/package/download/A/B/1.0.0/",
        "https://evil.example.com/package/download/A/B/1.0.0/",
        "https://thunderstore.io.evil.example.com/x.zip",
        "https://user:pass@thunderstore.io/x.zip",
        "https://thunderstore.io:8443/x.zip",
        "javascript:alert(1)",
        "",
    ],
)
def test_safe_download_url_rejects_untrusted(url):
    assert tc._safe_download_url(url) == ""


def test_safe_download_url_keeps_thunderstore_and_subdomains():
    assert (
        tc._safe_download_url("https://thunderstore.io/package/download/A/B/1.0.0/")
        == "https://thunderstore.io/package/download/A/B/1.0.0/"
    )
    assert (
        tc._safe_download_url("https://gcdn.thunderstore.io/live/x.zip")
        == "https://gcdn.thunderstore.io/live/x.zip"
    )


def test_community_page_url_validates_components():
    assert tc.community_page_url("riskofrain2", "ns", "name") == (
        "https://thunderstore.io/c/riskofrain2/p/ns/name/"
    )
    assert tc.community_page_url("../evil", "ns", "name") == ""


def test_thunderstore_error_message_is_displayable():
    assert str(tc.ThunderstoreError("")) == "Thunderstore 请求失败"
    assert tc.ThunderstoreError("限流", status=429).status == 429
