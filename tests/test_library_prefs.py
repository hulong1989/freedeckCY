"""收藏 / 隐藏 / 最近游玩偏好与 my_games 货架测试。

全部使用 tmp_path 下的本地文件，不联网、不触碰真实用户目录。
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import stat
from types import SimpleNamespace

import pytest

import config
import library_prefs
import catalog_flow
import library_flow
import tianyi_service as svc_module
import installed_flow
from game_catalog import GameCatalog
from tianyi_service import TianyiService
from tianyi_store import TianyiInstalledGame

FIELDS = [
    "game_id", "title", "category_parent", "categories", "package_name", "server",
    "down_url", "shorturl", "pwd", "openpath", "filesize_z", "list_filesize",
    "platform", "cover_url", "cover_portrait_url", "steam_appid",
]


def _prefs_path(tmp_path) -> str:
    return str(tmp_path / "state" / "library_prefs.json")


def _write_catalog(tmp_path, rows) -> str:
    path = tmp_path / "catalog.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


def _row(
    game_id: str,
    title: str,
    *,
    server: str = "t",
    url: str = "",
    platform: str = "pc",
    size: str = "1024",
) -> dict:
    return {
        "game_id": game_id,
        "title": title,
        "server": server,
        "down_url": url or f"https://cloud.189.cn/t/{game_id}",
        "openpath": "Game/Game.exe",
        "platform": platform,
        "filesize_z": size,
        "list_filesize": "1 KB",
    }


def _build_service(tmp_path, monkeypatch, rows=None) -> TianyiService:
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    # 平台白名单固定，避免不同测试机架构差异影响货架可见性。
    monkeypatch.setattr(svc_module, "available_platforms", lambda: ("switch",))
    monkeypatch.setattr(catalog_flow, "available_platforms", lambda: ("switch",))
    monkeypatch.setattr(library_flow, "available_platforms", lambda: ("switch",))
    service = TianyiService.__new__(TianyiService)
    service.store = SimpleNamespace(
        installed_games=[],
        settings=SimpleNamespace(catalog_url=""),
    )
    catalog = GameCatalog(_write_catalog(tmp_path, rows or []))
    catalog.load()
    service.catalog = catalog
    return service


# ---------------------------------------------------------------------------
# 纯存储层
# ---------------------------------------------------------------------------


def test_favorite_toggle_and_private_permissions(tmp_path):
    path = _prefs_path(tmp_path)
    assert library_prefs.get_library_prefs(path) == {
        "favorites": [],
        "hidden": [],
        "recent": [],
    }

    first = library_prefs.set_game_favorite(path, "g1", True)
    assert first["game_id"] == "g1"
    assert first["favorite"] is True
    assert first["favorites"] == ["g1"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
    payload = json.loads(open(path, encoding="utf-8").read())
    assert payload["games"]["g1"]["favorite"] is True
    assert payload["games"]["g1"]["last_played_at"] == 0
    assert int(payload["games"]["g1"]["updated_at"]) > 0

    second = library_prefs.set_game_favorite(path, "g1", False)
    assert second["favorites"] == []
    # 取消后没有其他状态，条目被清理，文件不会越写越大
    assert json.loads(open(path, encoding="utf-8").read())["games"] == {}


def test_hidden_toggle_and_lists(tmp_path):
    path = _prefs_path(tmp_path)
    library_prefs.set_game_favorite(path, "g1", True)
    library_prefs.set_game_hidden(path, "g1", True)
    hidden = library_prefs.set_game_hidden(path, "g2", True)
    assert hidden["game_id"] == "g2"
    assert hidden["hidden"] is True
    assert set(hidden["hidden_ids"]) == {"g1", "g2"}

    prefs = library_prefs.get_library_prefs(path)
    assert prefs["favorites"] == ["g1"]
    assert set(prefs["hidden"]) == {"g1", "g2"}

    result = library_prefs.set_game_hidden(path, "g2", False)
    assert result["hidden_ids"] == ["g1"]


def test_recent_ordering_and_update(tmp_path):
    path = _prefs_path(tmp_path)
    library_prefs.mark_game_played(path, "g1", timestamp=100)
    library_prefs.mark_game_played(path, "g2", timestamp=300)
    library_prefs.mark_game_played(path, "g3", timestamp=200)

    recent = library_prefs.get_library_prefs(path)["recent"]
    assert [row["game_id"] for row in recent] == ["g2", "g3", "g1"]
    assert recent[0]["last_played_at"] == 300

    # 再次游玩同一游戏只前移，不会被更小时间戳覆盖
    library_prefs.mark_game_played(path, "g1", timestamp=400)
    recent = library_prefs.get_library_prefs(path)["recent"]
    assert [row["game_id"] for row in recent] == ["g1", "g2", "g3"]

    library_prefs.mark_game_played(path, "g1", timestamp=10)
    assert library_prefs.get_library_prefs(path)["recent"][0]["last_played_at"] == 400


def test_corrupt_store_falls_back_to_empty(tmp_path):
    path = tmp_path / "library_prefs.json"
    path.write_text("{not json", encoding="utf-8")
    assert library_prefs.get_library_prefs(str(path)) == {
        "favorites": [],
        "hidden": [],
        "recent": [],
    }
    data = library_prefs.set_game_favorite(str(path), "g1", True)
    assert data["favorites"] == ["g1"]
    # 损坏文件会被合法 JSON 覆盖
    assert json.loads(path.read_text(encoding="utf-8"))["games"]["g1"]["favorite"] is True


def test_empty_game_id_rejected(tmp_path):
    with pytest.raises(ValueError):
        library_prefs.set_game_favorite(_prefs_path(tmp_path), "  ", True)
    with pytest.raises(ValueError):
        library_prefs.set_game_hidden(_prefs_path(tmp_path), "", True)
    with pytest.raises(ValueError):
        library_prefs.mark_game_played(_prefs_path(tmp_path), "")


# ---------------------------------------------------------------------------
# game_catalog.display_items_for_ids
# ---------------------------------------------------------------------------


def test_display_items_for_ids_merges_providers_and_filters_platform(tmp_path):
    catalog = GameCatalog(_write_catalog(tmp_path, [
        _row("t1", "Same Game", server="t", url="https://cloud.189.cn/t/abc123"),
        _row("b1", "Same Game", server="b", url="https://pan.baidu.com/s/1AbCdEf"),
        _row("pc2", "Other PC", server="t"),
        _row("sw1", "Switch Only", server="t", platform="switch"),
    ]))
    catalog.load()

    items = catalog.display_items_for_ids(["pc2", "t1", "t1", "missing"])
    assert [item["game_id"] for item in items] == ["pc2", "t1"]
    merged = items[1]
    assert merged["provider"] == "tianyi"
    assert merged["provider_label"] == "天翼云盘"
    assert [option["game_id"] for option in merged["providers"]] == ["t1", "b1"]

    # 与 list() 的卡片字段完全一致
    list_items = {
        item["game_id"]: item for item in catalog.list(page_size=10)["items"]
    }
    assert merged == list_items["t1"]
    assert items[0] == list_items["pc2"]

    assert catalog.display_items_for_ids(["sw1"], allowed_platforms=["pc"]) == []
    assert catalog.display_items_for_ids(["sw1"], allowed_platforms=["switch"])[0]["game_id"] == "sw1"

    # 收藏的是百度条目也返回合并卡片，主条目与目录列表一致（天翼优先）
    only_baidu = catalog.display_items_for_ids(["b1"])
    assert only_baidu[0]["game_id"] == "t1"
    assert [option["game_id"] for option in only_baidu[0]["providers"]] == ["t1", "b1"]


# ---------------------------------------------------------------------------
# TianyiService 货架
# ---------------------------------------------------------------------------


def test_service_prefs_roundtrip(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, [
        _row("g1", "Favorite Game"),
        _row("g2", "Hidden Game"),
    ])

    favorite = asyncio.run(service.set_game_favorite("g1", True))
    assert favorite == {"game_id": "g1", "favorite": True, "favorites": ["g1"]}
    hidden = asyncio.run(service.set_game_hidden("g2", True))
    assert hidden == {"game_id": "g2", "hidden": True, "hidden_ids": ["g2"]}

    prefs = asyncio.run(service.get_library_prefs())
    assert prefs["favorites"] == ["g1"]
    assert prefs["hidden"] == ["g2"]
    assert prefs["recent"] == []

    asyncio.run(service.mark_game_played("g1"))
    prefs = asyncio.run(service.get_library_prefs())
    assert prefs["recent"][0]["game_id"] == "g1"
    assert prefs["recent"][0]["last_played_at"] > 0

    asyncio.run(service.set_game_favorite("g1", False))
    assert asyncio.run(service.get_library_prefs())["favorites"] == []
    asyncio.run(service.set_game_hidden("g2", False))
    assert asyncio.run(service.get_library_prefs())["hidden"] == []


def test_list_my_games_favorite_and_hidden_cards(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, [
        _row("t1", "Same Game", server="t", url="https://cloud.189.cn/t/abc123"),
        _row("b1", "Same Game", server="b", url="https://pan.baidu.com/s/1AbCdEf"),
        _row("t2", "Hidden Game"),
        _row("t3", "Normal Game"),
    ])
    path = service._library_prefs_path()
    library_prefs.set_game_favorite(path, "t1", True)
    library_prefs.set_game_hidden(path, "t2", True)

    favorite = asyncio.run(service.list_my_games("favorite"))
    assert favorite["kind"] == "favorite"
    assert favorite["total"] == 1
    item = favorite["items"][0]
    assert item["game_id"] == "t1"
    assert item["title"] == "Same Game"
    assert item["provider"] == "tianyi"
    assert item["provider_label"] == "天翼云盘"
    assert [option["game_id"] for option in item["providers"]] == ["t1", "b1"]
    # 与目录卡片字段一致（provider/provider_label/providers 合并）
    list_item = next(
        row for row in service.catalog.list(page_size=10)["items"] if row["game_id"] == "t1"
    )
    assert item == list_item

    hidden = asyncio.run(service.list_my_games("hidden"))
    assert hidden["kind"] == "hidden"
    assert hidden["total"] == 1
    assert hidden["items"][0]["game_id"] == "t2"

    unknown_kind = asyncio.run(service.list_my_games("wat"))
    assert unknown_kind["kind"] == "favorite"
    assert unknown_kind["total"] == 1

    # 前端 chip 使用复数 favorites，后端兼容并归一为 favorite
    plural = asyncio.run(service.list_my_games("favorites"))
    assert plural["kind"] == "favorite"
    assert plural["total"] == 1


def test_list_my_games_recent_combines_prefs_and_installed(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, [
        _row("g1", "Played Before"),
        _row("g2", "Installed Played"),
        _row("g3", "Installed Updated"),
    ])
    path = service._library_prefs_path()
    library_prefs.mark_game_played(path, "g1", timestamp=100)
    service.store.installed_games = [
        TianyiInstalledGame(
            game_id="g2",
            game_title="Installed Played",
            install_path=str(tmp_path / "g2"),
            source_path="",
            playtime_last_played_at=500,
            updated_at=50,
        ),
        TianyiInstalledGame(
            game_id="g3",
            game_title="Installed Updated",
            install_path=str(tmp_path / "g3"),
            source_path="",
            updated_at=300,
        ),
        TianyiInstalledGame(
            game_id="g4",
            game_title="Installed Not In Catalog",
            install_path=str(tmp_path / "g4"),
            source_path="",
            updated_at=999,
        ),
    ]

    result = asyncio.run(service.list_my_games("recent"))
    assert result["kind"] == "recent"
    assert [item["game_id"] for item in result["items"]] == ["g2", "g3", "g1"]
    assert result["total"] == 3


def test_list_my_games_recent_limit_is_60(tmp_path, monkeypatch):
    rows = [_row(f"g{i:02d}", f"Game {i}") for i in range(65)]
    service = _build_service(tmp_path, monkeypatch, rows)
    path = service._library_prefs_path()
    for index in range(65):
        library_prefs.mark_game_played(path, f"g{index:02d}", timestamp=1000 + index)

    result = asyncio.run(service.list_my_games("recent"))
    assert result["total"] == 60
    assert [item["game_id"] for item in result["items"]][:2] == ["g64", "g63"]
    assert "g00" not in {item["game_id"] for item in result["items"]}


def test_launch_records_last_played_without_blocking(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, [_row("g1", "Launch Me")])
    service.store.installed_games = [
        TianyiInstalledGame(
            game_id="g1",
            game_title="Launch Me",
            install_path=str(tmp_path / "g1"),
            source_path="",
            steam_app_id=12345,
        )
    ]
    launched = []
    monkeypatch.setattr(installed_flow, "_launch_external", lambda target: launched.append(target))

    result = asyncio.run(service.launch_installed_game("g1"))
    assert result["launched"] is True
    assert launched == ["steam://rungameid/12345"]
    recent = library_prefs.get_library_prefs(service._library_prefs_path())["recent"]
    assert recent and recent[0]["game_id"] == "g1"
    assert recent[0]["last_played_at"] > 0


def test_launch_failure_does_not_record_recent(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, [_row("g1", "Launch Me")])
    service.store.installed_games = [
        TianyiInstalledGame(
            game_id="g1",
            game_title="Launch Me",
            install_path=str(tmp_path / "g1"),
            source_path="",
            steam_app_id=12345,
        )
    ]

    def _fail(target):
        raise RuntimeError("no opener")

    monkeypatch.setattr(installed_flow, "_launch_external", _fail)
    with pytest.raises(RuntimeError):
        asyncio.run(service.launch_installed_game("g1"))
    assert library_prefs.get_library_prefs(service._library_prefs_path())["recent"] == []


# ---------------------------------------------------------------------------
# main.py callable
# ---------------------------------------------------------------------------


def test_main_library_callables_parse_payload():
    import main

    plugin = main.Plugin.__new__(main.Plugin)
    calls = {}

    class FakeService:
        async def get_library_prefs(self):
            return {"favorites": [], "hidden": [], "recent": []}

        async def set_game_favorite(self, game_id, favorite):
            calls["favorite"] = (game_id, favorite)
            return {"game_id": game_id, "favorite": favorite, "favorites": [game_id]}

        async def set_game_hidden(self, game_id, hidden):
            calls["hidden"] = (game_id, hidden)
            return {"game_id": game_id, "hidden": hidden, "hidden_ids": [game_id]}

        async def list_my_games(self, kind):
            calls["kind"] = kind
            return {"kind": kind, "total": 0, "items": []}

    plugin.tianyi_service = FakeService()

    prefs = asyncio.run(plugin.get_tianyi_library_prefs())
    assert prefs == {
        "status": "success",
        "data": {"favorites": [], "hidden": [], "recent": []},
    }

    favorite = asyncio.run(plugin.set_tianyi_game_favorite(payload={"game_id": "g1", "favorite": True}))
    assert favorite["status"] == "success"
    assert calls["favorite"] == ("g1", True)

    hidden = asyncio.run(plugin.set_tianyi_game_hidden(payload={"game_id": "g2", "hidden": True}))
    assert hidden["data"]["hidden_ids"] == ["g2"]
    assert calls["hidden"] == ("g2", True)

    my_games = asyncio.run(plugin.list_tianyi_my_games(payload={"kind": "recent"}))
    assert my_games["data"]["kind"] == "recent"
    assert calls["kind"] == "recent"


def test_list_catalog_excludes_hidden_games(tmp_path, monkeypatch):
    service = _build_service(
        tmp_path,
        monkeypatch,
        rows=[
            _row("g1", "Hidden Game", platform="switch"),
            _row("g2", "Visible Game", platform="switch"),
        ],
    )
    service.store.settings.page_size = 20
    library_prefs.set_game_hidden(_prefs_path(tmp_path), "g1", True)
    result = asyncio.run(service.list_catalog(query="", page=1, page_size=20))
    ids = [item["game_id"] for item in result["items"]]
    assert ids == ["g2"]
    assert result["total"] == 1


def test_list_catalog_forwards_discover_seed(tmp_path, monkeypatch):
    """服务层把 discover/seed 透传到 GameCatalog.list：同 seed 稳定、换 seed 换一批。"""
    rows = [_row(f"d{i:02d}", f"Discover Game {i:02d}", platform="switch") for i in range(12)]
    service = _build_service(tmp_path, monkeypatch, rows=rows)
    service.store.settings.page_size = 6
    first = asyncio.run(service.list_catalog(query="", page=1, page_size=6, sort="discover", seed="seed-a"))
    again = asyncio.run(service.list_catalog(query="", page=1, page_size=6, sort="discover", seed="seed-a"))
    other = asyncio.run(service.list_catalog(query="", page=1, page_size=6, sort="discover", seed="seed-b"))
    assert first["sort"] == "discover" and first["seed"] == "seed-a"
    assert [x["game_id"] for x in first["items"]] == [x["game_id"] for x in again["items"]]
    assert [x["game_id"] for x in first["items"]] != [x["game_id"] for x in other["items"]]
    # 默认排序仍走原目录顺序（不被随机的 seed 影响）。
    default = asyncio.run(service.list_catalog(query="", page=1, page_size=6))
    assert [x["game_id"] for x in default["items"]] == [f"d{i:02d}" for i in range(6)]
