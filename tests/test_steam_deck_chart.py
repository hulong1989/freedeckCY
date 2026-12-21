"""Steam Deck 周榜排序，全部离线。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

import steam_deck_chart as chart
from game_catalog import GameCatalog, GameCatalogEntry
from tianyi_service import TianyiService


def test_weekly_response_only_accepts_valid_ids_and_ranks():
    rows = [
        {"appid": 10, "rank": 17}, {"appid": 10, "rank": 3},
        {"appid": 20, "rank": 100}, {"appid": 30, "rank": 101},
        {"appid": 40, "rank": 0}, {"appid": -1, "rank": 1},
        {"appid": True, "rank": 1}, {"appid": "50", "rank": 2}, None, {},
    ]
    assert chart.parse_weekly_ranks({"response": {"top_played_period": 1, "ranks": rows}}) == {10: 3, 20: 100}
    assert chart.parse_weekly_ranks({"response": {"top_played_period": 2, "ranks": rows}}) == {}
    assert chart.parse_weekly_ranks({"response": {}}) == {}
    assert chart.parse_weekly_ranks(None) == {}


@pytest.mark.asyncio
async def test_chart_cache_pagination_and_outage(monkeypatch):
    now = 10
    monkeypatch.setattr(chart, "monotonic", lambda: now)
    fetch = AsyncMock(side_effect=[{10: 3}, TimeoutError(), {}, {20: 1}])
    monkeypatch.setattr(chart, "fetch_weekly_ranks", fetch)
    cache = chart.SteamDeckChart()
    assert await asyncio.gather(cache.get(1), cache.get(1)) == [({10: 3}, False)] * 2
    now += chart.REFRESH_SECONDS
    assert await cache.get(2) == ({10: 3}, True)
    fetch.assert_awaited_once()
    assert await cache.get(1) == ({10: 3}, True)
    assert await cache.get(1) == ({10: 3}, True)
    assert fetch.await_count == 2
    now += chart.MAX_AGE_SECONDS
    assert await cache.get(1) == ({}, False)
    now += chart.RETRY_SECONDS
    assert await cache.get(1) == ({20: 1}, False)


def entry(game_id, title="", **kwargs):
    return GameCatalogEntry(game_id, title or game_id, "", "动作", "", "", "", 0, "", **kwargs)


def test_rank_merged_cards_before_paging_without_changing_catalog():
    catalog = GameCatalog("")
    cover = "https://shared.steamstatic.com/store_item_assets/steam/apps/10/header.jpg"
    catalog.entries = [
        entry("original"), entry("primary", "Same", server="t"),
        entry("secondary", "Same", server="b", cover_portrait_url=cover),
        entry("console", platform="switch", steam_appid=10),
        entry("explicit", cover_url=cover, steam_appid=20),
        entry("other", cover_url=cover), entry("hidden", steam_appid=30),
    ]
    catalog._by_id = {e.game_id: e for e in catalog.entries}
    options = dict(sort="popular", weekly_ranks={30: 1, 20: 4, 10: 6}, exclude_game_ids=["hidden"])
    first = catalog.list(page_size=2, **options)
    assert first["total"] == 5 and first["ranked_count"] == 3
    assert [(i["game_id"], i["deck_rank"]) for i in first["items"]] == [("explicit", 4), ("primary", 6)]
    assert len(first["items"][1]["providers"]) == 2
    assert first["items"][1]["steam_appid"] == 0
    remaining = catalog.list(page=2, page_size=2, **options)["items"] + catalog.list(page=3, page_size=2, **options)["items"]
    assert [i["game_id"] for i in remaining] == ["other", "original", "console"]
    assert "deck_rank" not in remaining[-1]
    assert catalog.list(platform="switch", **options)["ranked_count"] == 0
    assert catalog.list(query="Same", **options)["total"] == 1
    assert catalog.list()["items"][0]["game_id"] == "original"


@pytest.mark.asyncio
async def test_service_only_requests_chart_for_popular_sort(tmp_path, monkeypatch):
    service = TianyiService.__new__(TianyiService)
    service._library_prefs_path = lambda: str(tmp_path / "prefs.json")
    service.catalog = GameCatalog("")
    service.catalog.entries = [entry("B"), entry("A", steam_appid=10)]
    service._steam_deck_chart = chart.SteamDeckChart()
    fetch = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(chart, "fetch_weekly_ranks", fetch)
    default = await service.list_catalog("", 1, 10)
    await service.list_catalog("", 1, 10, sort="title")
    fetch.assert_not_awaited()
    result = await service.list_catalog("", 1, 10, sort="popular")
    assert result["items"] == default["items"]
    assert not result["chart_available"]
    fetch.assert_awaited_once()
