"""Nexus（N 网）flow / RPC 集成测试（全部离线，不联网、不写真实设置目录）。

覆盖：

- 服务方法存在性与 ``TianyiService`` 继承（RPC 契约）；
- ``get_nexus_status`` / ``set_nexus_api_key`` / ``clear_nexus_api_key``：
  未配置、校验成功、401/403 无效、429 网络错误、Key 落盘 0600（非 Windows）、
  响应与日志绝不含完整 Key、校验结果 TTL 缓存；
- ``search_nexus_games``：match + candidates + search_url；
- ``list_nexus_mods``：latest / trending（回退告警）/ updated（本地分页 +
  详情补全 + 关键词过滤）、模式别名、非法参数与未配置 Key；
- ``get_nexus_mod``：详情 + 文件列表、文件列表失败降级；
- ``install_nexus_mod``：Premium 直链交给 URL 安装链路、指定文件、非 Premium
  ``needs_premium`` / ``page_url``、未安装游戏 / 解析失败 / 下载失败错误语义；
- ``mod_source`` 接受 N 网 Premium 直链（zip / 7z / rar），拒绝非 N 网域名；
- ``main.Plugin`` 的 7 个 N 网 RPC：参数解析、统一外壳、错误外壳。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import stat

import pytest

import config
import main
import mod_source
import nexus_client as nc
from tianyi_service import TianyiInstalledGame, TianyiService

KEY = "TEST_NEXUS_API_KEY_1234"
DOMAIN = "skyrimspecialedition"


# ---------------------------------------------------------------------------
# 离线 service / 已安装游戏
# ---------------------------------------------------------------------------


class _FakePlugin:
    """只提供 TianyiService 初始化所需的插件属性。"""

    def __init__(self, downloads_dir):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59274

    async def set_download_dir(self, path):
        self.downloads_dir = path
        return {"status": "success", "path": path}


def _add_installed(service, install_path, *, game_id="game-1", title="Skyrim Special Edition"):
    root = install_path
    root.mkdir(parents=True, exist_ok=True)
    (root / "data.txt").write_text("vanilla", encoding="utf-8")
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": title,
            "install_path": str(root),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
            "steam_app_id": 0,
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态 / 下载目录 / N 网设置目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    instance.nexus_settings_dir_override = str(tmp_path / "nexus_settings")
    yield instance


@pytest.fixture()
def game_root(tmp_path):
    return tmp_path / "Game"


@pytest.fixture()
def installed(service, game_root):
    _add_installed(service, game_root)
    return game_root


def _save_key(service, key=KEY):
    service._save_nexus_config(key, {"user_id": 1, "name": "tester", "is_premium": True})


# ---------------------------------------------------------------------------
# 假 nexus_client（真实模块 + patch 网络函数）
# ---------------------------------------------------------------------------


def _listing(mode="latest", *, page=1, page_size=20, results=None, next_page=None, total=None):
    return {
        "mode": mode,
        "game_domain": DOMAIN,
        "page": page,
        "page_size": page_size,
        "results": list(results or []),
        "next": next_page,
        "total": total,
        "warnings": [],
        "fallback": "",
    }


def _entry(mod_id=111, name="Some Mod", **overrides):
    payload = {
        "mod_id": mod_id,
        "name": name,
        "summary": "Does things",
        "author": "Author",
        "version": "1.0",
        "picture_url": "https://staticdelivery.nexusmods.com/images/1/thumb.png",
        "page_url": f"https://www.nexusmods.com/{DOMAIN}/mods/{mod_id}",
        "downloads": 123,
        "updated": "2026-12-11T00:00:00+00:00",
        "adult_content": False,
        "needs_detail": False,
    }
    payload.update(overrides)
    return payload


def _detail_payload(mod_id=111, name="Some Mod", **overrides):
    payload = {
        "mod_id": mod_id,
        "game_domain": DOMAIN,
        "name": name,
        "summary": "Does things",
        "description": "Long description",
        "author": "Author",
        "uploaded_by": "Author",
        "version": "1.0",
        "updated_time": "2026-12-11T00:00:00+00:00",
        "created_time": "2024-01-01T00:00:00+00:00",
        "adult_content": False,
        "page_url": f"https://www.nexusmods.com/{DOMAIN}/mods/{mod_id}",
        "picture_url": "https://staticdelivery.nexusmods.com/images/1/full.png",
        "downloads": 123,
        "unique_downloads": 100,
        "endorsements": 10,
        "category": "Patches",
        "file_count": 1,
    }
    payload.update(overrides)
    return payload


def _files(*, file_id=1001, filename="Patch-1.0.zip"):
    return [
        {
            "file_id": file_id,
            "file_name": filename,
            "category_name": "MAIN",
            "file_size": 1024,
            "uploaded_time": "2026-12-11T00:00:00+00:00",
            "mod_version": "1.0",
            "description": "main",
            "is_primary": True,
            "is_main": True,
            "is_old": False,
            "is_optional": False,
            "archive": True,
        }
    ]


DOWNLOAD_URL = (
    "https://cf-files.nexusmods.com/cdn/1704/111/Patch-1.0.zip"
    "?md5=abc&expires=999&user_id=1"
)


def _resolved(**overrides):
    payload = {
        "source": "nexus",
        "game_domain": DOMAIN,
        "mod_id": 111,
        "page_url": f"https://www.nexusmods.com/{DOMAIN}/mods/111",
        "file_id": 1001,
        "filename": "Patch-1.0.zip",
        "size_bytes": 1024,
        "category_name": "MAIN",
        "uploaded_time": "2026-12-11T00:00:00+00:00",
        "download_url": DOWNLOAD_URL,
        "needs_premium": False,
        "warnings": [],
    }
    payload.update(overrides)
    return payload


class _Calls:
    def __init__(self):
        self.validate = []
        self.search_games = []
        self.latest = []
        self.trending = []
        self.updated = []
        self.get_mod = []
        self.get_files = []
        self.resolve = []


class _NexusStub:
    """可配置的 nexus_client 网络函数替身。"""

    def __init__(self):
        self.calls = _Calls()
        self.validate_result = {
            "valid": True,
            "user": {
                "user_id": 1,
                "name": "tester",
                "profile_url": "https://www.nexusmods.com/users/1",
                "is_premium": True,
                "is_supporter": False,
            },
            "error": "",
        }
        self.validate_error = None
        self.search_result = {
            "title": "Skyrim Special Edition",
            "match": {"domain_name": DOMAIN, "name": "Skyrim Special Edition"},
            "candidates": [
                {"domain_name": DOMAIN, "name": "Skyrim Special Edition"},
            ],
            "fallback_all": False,
            "games_count": 2,
            "search_url": "https://www.nexusmods.com/search/?gsearch=Skyrim",
        }
        self.latest_result = _listing(results=[_entry()])
        self.trending_result = None
        self.trending_error = None
        self.updated_result = {
            "mode": "updated",
            "game_domain": DOMAIN,
            "period": "1w",
            "page_size": 20,
            "results": [],
            "total": 0,
            "warnings": [],
            "fallback": "",
        }
        self.mod_results = {}
        self.files_result = _files()
        self.files_error = None
        self.resolve_result = _resolved()
        self.resolve_error = None


@pytest.fixture()
def nexus(monkeypatch):
    """patch nexus_client 的 8 个网络函数；返回 _NexusStub。"""
    nc.clear_cache()
    stub = _NexusStub()
    calls = stub.calls

    async def fake_validate(api_key):
        calls.validate.append(api_key)
        if stub.validate_error is not None:
            raise stub.validate_error
        return dict(stub.validate_result)

    async def fake_search_games(title, api_key):
        calls.search_games.append((title, api_key))
        return dict(stub.search_result)

    async def fake_latest(api_key, game_domain, *, page=1, count=nc.PAGE_SIZE):
        calls.latest.append((api_key, game_domain, page, count))
        return dict(stub.latest_result)

    async def fake_trending(api_key, game_domain, *, page=1, count=nc.PAGE_SIZE):
        calls.trending.append((api_key, game_domain, page, count))
        if stub.trending_error is not None:
            raise stub.trending_error
        return dict(stub.trending_result or _listing(mode="trending"))

    async def fake_updated(api_key, game_domain, *, period="1w", limit=nc.MAX_UPDATED_ENTRIES):
        calls.updated.append((api_key, game_domain, period, limit))
        return dict(stub.updated_result)

    async def fake_get_mod(api_key, game_domain, mod_id):
        calls.get_mod.append((api_key, game_domain, mod_id))
        value = stub.mod_results.get(int(mod_id))
        if isinstance(value, BaseException):
            raise value
        if value is not None:
            return dict(value)
        return _detail_payload(mod_id=int(mod_id), name=f"Mod {int(mod_id)}")

    async def fake_get_files(api_key, game_domain, mod_id):
        calls.get_files.append((api_key, game_domain, mod_id))
        if stub.files_error is not None:
            raise stub.files_error
        return [dict(item) for item in stub.files_result]

    async def fake_resolve(api_key, game_domain, mod_id, file_id=None):
        calls.resolve.append((api_key, game_domain, mod_id, file_id))
        if stub.resolve_error is not None:
            raise stub.resolve_error
        return dict(stub.resolve_result)

    monkeypatch.setattr(nc, "validate_api_key", fake_validate)
    monkeypatch.setattr(nc, "search_games", fake_search_games)
    monkeypatch.setattr(nc, "list_latest", fake_latest)
    monkeypatch.setattr(nc, "list_trending", fake_trending)
    monkeypatch.setattr(nc, "list_updated", fake_updated)
    monkeypatch.setattr(nc, "get_mod", fake_get_mod)
    monkeypatch.setattr(nc, "get_files", fake_get_files)
    monkeypatch.setattr(nc, "resolve_download", fake_resolve)
    yield stub
    nc.clear_cache()


# ---------------------------------------------------------------------------
# 服务方法 / 继承契约
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "get_nexus_status",
        "set_nexus_api_key",
        "clear_nexus_api_key",
        "search_nexus_games",
        "list_nexus_mods",
        "get_nexus_mod",
        "install_nexus_mod",
    ],
)
def test_service_exposes_nexus_methods(name):
    import nexus_flow

    assert issubclass(TianyiService, nexus_flow.NexusFlowMixin)
    method = getattr(TianyiService, name, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


# ---------------------------------------------------------------------------
# 状态 / Key 管理
# ---------------------------------------------------------------------------


def test_status_not_configured(service, nexus):
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is False
    assert data["valid"] is False
    assert data["user"] == {}
    assert data["key_tail"] == ""
    assert data["games_count"] == 0
    assert nexus.calls.validate == []
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_set_key_validates_saves_and_returns_only_tail(service, nexus, caplog):
    with caplog.at_level(logging.DEBUG):
        data = asyncio.run(service.set_nexus_api_key(api_key=KEY))
    assert data["configured"] is True
    assert data["valid"] is True
    assert data["key_tail"] == "1234"
    assert data["user"]["name"] == "tester"
    assert nexus.calls.validate == [KEY]
    assert KEY not in json.dumps(data, ensure_ascii=False)
    assert KEY not in caplog.text
    # Key 已落盘，但只在插件设置目录的 nexus.json 里。
    path = service._nexus_config_path()
    assert path.endswith("nexus.json")
    assert os.path.isfile(path)
    with open(path, "r", encoding="utf-8") as handle:
        stored = json.load(handle)
    assert stored["api_key"] == KEY
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_set_key_invalid_key_is_rejected_and_not_saved(service, nexus):
    nexus.validate_result = {
        "valid": False,
        "user": {},
        "error": "N 网 API Key 无效或已过期（401），请重新填写",
    }
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.set_nexus_api_key(api_key=KEY))
    assert "401" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert not os.path.exists(service._nexus_config_path())


def test_set_key_network_error_is_wrapped(service, nexus):
    nexus.validate_error = nc.NexusError("N 网请求过于频繁（429），请稍后重试")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.set_nexus_api_key(api_key=KEY))
    assert "429" in str(excinfo.value)
    assert KEY not in str(excinfo.value)


def test_set_key_invalid_format_never_calls_network(service, nexus):
    with pytest.raises(ValueError):
        asyncio.run(service.set_nexus_api_key(api_key="short"))
    assert nexus.calls.validate == []
    assert not os.path.exists(service._nexus_config_path())


def test_clear_key_removes_config(service, nexus):
    _save_key(service)
    assert os.path.isfile(service._nexus_config_path())
    data = asyncio.run(service.clear_nexus_api_key())
    assert data["configured"] is False
    assert data["key_tail"] == ""
    assert not os.path.exists(service._nexus_config_path())
    assert nexus.calls.validate == []


def test_status_configured_valid(service, nexus):
    _save_key(service)
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is True
    assert data["valid"] is True
    assert data["user"]["name"] == "tester"
    assert data["user"]["is_premium"] is True
    assert data["key_tail"] == "1234"
    assert data["error"] == ""
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_status_configured_invalid(service, nexus):
    _save_key(service)
    nexus.validate_result = {
        "valid": False,
        "user": {},
        "error": "N 网 API Key 无效或已过期（401），请重新填写",
    }
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is True
    assert data["valid"] is False
    assert "401" in data["error"]
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_status_network_error_does_not_raise(service, nexus):
    _save_key(service)
    nexus.validate_error = nc.NexusError("N 网请求过于频繁（429），请稍后重试")
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is True
    assert data["valid"] is False
    assert "429" in data["error"]


def test_status_uses_validation_cache(service, nexus):
    _save_key(service)
    asyncio.run(service.get_nexus_status())
    asyncio.run(service.get_nexus_status())
    assert nexus.calls.validate == [KEY]


def test_corrupted_config_is_treated_as_unconfigured(service, nexus):
    path = service._nexus_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is False
    assert nexus.calls.validate == []


@pytest.mark.skipif(os.name == "nt", reason="Windows 创建符号链接需要额外权限")
def test_symlinked_config_is_ignored(service, nexus, tmp_path):
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"api_key": KEY}), encoding="utf-8")
    path = service._nexus_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.symlink(str(target), path)
    data = asyncio.run(service.get_nexus_status())
    assert data["configured"] is False
    assert nexus.calls.validate == []


# ---------------------------------------------------------------------------
# 游戏匹配
# ---------------------------------------------------------------------------


def test_search_nexus_games_returns_match_and_candidates(service, nexus):
    _save_key(service)
    data = asyncio.run(service.search_nexus_games(title="Skyrim Special Edition"))
    assert data["match"]["domain_name"] == DOMAIN
    assert data["candidates"]
    assert "gsearch=" in data["search_url"]
    assert data["games_count"] == 2
    assert nexus.calls.search_games == [("Skyrim Special Edition", KEY)]


def test_search_nexus_games_requires_key(service, nexus):
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.search_nexus_games(title="Skyrim"))
    assert "API Key" in str(excinfo.value)
    assert nexus.calls.search_games == []


def test_search_nexus_games_requires_title(service, nexus):
    _save_key(service)
    with pytest.raises(ValueError):
        asyncio.run(service.search_nexus_games(title="  "))
    assert nexus.calls.search_games == []


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def test_list_latest_payload_and_query_filter(service, nexus, monkeypatch):
    _save_key(service)
    monkeypatch.setattr(
        nc, "cached_game", lambda domain: {"domain_name": domain, "name": "Skyrim Special Edition"}
    )
    nexus.latest_result = _listing(
        mode="latest",
        page=2,
        results=[
            _entry(1, "Alpha Mod", summary="alpha things"),
            _entry(2, "Beta Mod", summary="beta things"),
        ],
        next_page=3,
    )
    data = asyncio.run(
        service.list_nexus_mods(game_domain=DOMAIN, mode="latest", page=2, query="ALPHA")
    )
    assert nexus.calls.latest == [(KEY, DOMAIN, 2, nc.PAGE_SIZE)]
    assert data["mode"] == "latest"
    assert data["page"] == 2
    assert data["next"] == 3
    assert [item["mod_id"] for item in data["results"]] == [1]
    assert data["game"]["name"] == "Skyrim Special Edition"
    assert data["search_url"].startswith(f"https://www.nexusmods.com/{DOMAIN}/search/")
    assert "gsearch=ALPHA" in data["search_url"]
    assert data["filtered"] is True


def test_list_latest_lazy_fills_missing_names_then_filters(service, nexus):
    _save_key(service)
    nexus.latest_result = _listing(
        results=[
            _entry(31, "", needs_detail=True),
            _entry(32, ""),
            _entry(33, "Named Mod"),
        ]
    )
    data = asyncio.run(
        service.list_nexus_mods(game_domain=DOMAIN, mode="latest", query="Mod 32")
    )
    # 缺少名称的条目通过详情补全（按需、最多补全当前页），再按关键词过滤。
    assert [call[2] for call in nexus.calls.get_mod] == [31, 32]
    assert [item["mod_id"] for item in data["results"]] == [32]
    assert data["results"][0]["name"] == "Mod 32"


def test_list_latest_does_not_extra_fetch_when_names_present(service, nexus):
    _save_key(service)
    nexus.latest_result = _listing(results=[_entry(1, "Alpha"), _entry(2, "Beta")])
    asyncio.run(service.list_nexus_mods(game_domain=DOMAIN, mode="latest"))
    assert nexus.calls.get_mod == []


def test_list_query_matches_author(service, nexus):
    _save_key(service)
    nexus.latest_result = _listing(
        results=[_entry(1, "Mod A", author="SpecialAuthor"), _entry(2, "Mod B", author="Other")]
    )
    data = asyncio.run(
        service.list_nexus_mods(game_domain=DOMAIN, mode="latest", query="specialauthor")
    )
    assert [item["mod_id"] for item in data["results"]] == [1]


def test_list_mode_alias_hot_uses_trending(service, nexus):
    _save_key(service)
    nexus.trending_result = _listing(mode="trending", results=[_entry(7, "Hot Mod")])
    data = asyncio.run(service.list_nexus_mods(game_domain=DOMAIN, mode="hot"))
    assert nexus.calls.trending == [(KEY, DOMAIN, 1, nc.PAGE_SIZE)]
    assert data["mode"] == "trending"
    assert data["results"][0]["mod_id"] == 7


def test_list_trending_fallback_warning_propagated(service, nexus):
    _save_key(service)
    fallback = _listing(mode="latest", results=[_entry()])
    fallback["fallback"] = "latest"
    fallback["warnings"] = ["N 网热门接口不可用，已回退到最新发布"]
    nexus.trending_result = fallback
    data = asyncio.run(service.list_nexus_mods(game_domain=DOMAIN, mode="trending"))
    assert data["mode"] == "trending"
    assert data["fallback"] == "latest"
    assert any("回退" in warning for warning in data["warnings"])


def test_list_updated_local_pagination_enriches_details(service, nexus):
    _save_key(service)
    entries = [
        {
            "mod_id": mod_id,
            "game_domain": DOMAIN,
            "latest_file_update": f"2026-12-0{(mod_id % 9) + 1}T00:00:00Z",
            "latest_mod_activity": f"2026-12-0{(mod_id % 9) + 1}T00:00:00Z",
            "updated": f"2026-12-0{(mod_id % 9) + 1}T00:00:00Z",
            "name": "",
            "summary": "",
            "author": "",
            "version": "",
            "picture_url": "",
            "page_url": f"https://www.nexusmods.com/{DOMAIN}/mods/{mod_id}",
            "downloads": 0,
            "adult_content": False,
            "needs_detail": True,
        }
        for mod_id in range(1, 26)
    ]
    nexus.updated_result = {
        "mode": "updated",
        "game_domain": DOMAIN,
        "period": "1w",
        "page_size": 20,
        "results": entries,
        "total": 25,
        "warnings": [],
        "fallback": "",
    }
    data = asyncio.run(
        service.list_nexus_mods(game_domain=DOMAIN, mode="updated", page=2)
    )
    assert nexus.calls.updated == [(KEY, DOMAIN, "1w", nc.MAX_UPDATED_ENTRIES)]
    assert data["page_size"] == 20
    assert data["total"] == 25
    assert data["next"] is None
    assert [item["mod_id"] for item in data["results"]] == [21, 22, 23, 24, 25]
    assert data["results"][0]["name"] == "Mod 21"
    assert [call[2] for call in nexus.calls.get_mod] == [21, 22, 23, 24, 25]


def test_list_updated_first_page_has_next(service, nexus):
    _save_key(service)
    nexus.updated_result = {
        "mode": "updated",
        "results": [
            {
                "mod_id": mod_id,
                "needs_detail": True,
                "name": "",
                "page_url": "",
                "updated": 0,
                "latest_file_update": 0,
                "latest_mod_activity": 0,
                "summary": "",
                "author": "",
                "version": "",
                "picture_url": "",
                "downloads": 0,
                "adult_content": False,
            }
            for mod_id in range(1, 26)
        ],
    }
    data = asyncio.run(service.list_nexus_mods(game_domain=DOMAIN, mode="updated", page=1))
    assert data["next"] == 2
    assert len(data["results"]) == 20


def test_list_updated_query_filter(service, nexus):
    _save_key(service)
    nexus.updated_result = {
        "mode": "updated",
        "results": [
            {
                "mod_id": mod_id,
                "needs_detail": True,
                "name": "",
                "summary": "",
                "author": "",
                "version": "",
                "picture_url": "",
                "page_url": "",
                "downloads": 0,
                "updated": 0,
                "adult_content": False,
            }
            for mod_id in (21, 22, 23)
        ],
    }
    data = asyncio.run(
        service.list_nexus_mods(game_domain=DOMAIN, mode="updated", page=1, query="Mod 22")
    )
    assert [item["mod_id"] for item in data["results"]] == [22]


def test_list_updated_detail_failure_keeps_entry_and_warns(service, nexus):
    _save_key(service)
    nexus.mod_results[22] = nc.NexusError("N 网资源不存在（404）")
    nexus.updated_result = {
        "mode": "updated",
        "results": [
            {
                "mod_id": mod_id,
                "needs_detail": True,
                "name": "",
                "summary": "",
                "author": "",
                "version": "",
                "picture_url": "",
                "page_url": "",
                "downloads": 0,
                "updated": 0,
                "adult_content": False,
            }
            for mod_id in (21, 22)
        ],
    }
    data = asyncio.run(service.list_nexus_mods(game_domain=DOMAIN, mode="updated", page=1))
    assert [item["mod_id"] for item in data["results"]] == [21, 22]
    assert data["results"][0]["name"] == "Mod 21"
    assert data["results"][1]["needs_detail"] is True
    assert any("详情读取失败" in warning for warning in data["warnings"])


def test_list_requires_key(service, nexus):
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.list_nexus_mods(game_domain=DOMAIN))
    assert "API Key" in str(excinfo.value)
    assert nexus.calls.latest == []


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"game_domain": "../evil"}, "域名"),
        ({"mode": "unknown"}, "模式"),
        ({"page": 999}, "页码"),
    ],
)
def test_list_rejects_invalid_params(service, nexus, kwargs, needle):
    _save_key(service)
    payload = {"game_domain": DOMAIN}
    payload.update(kwargs)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.list_nexus_mods(
                game_domain=payload["game_domain"],
                mode=payload.get("mode", "latest"),
                page=payload.get("page", 1),
            )
        )
    assert needle in str(excinfo.value)


def test_list_wraps_client_error(service, nexus, monkeypatch):
    _save_key(service)

    async def _boom(api_key, game_domain, *, page=1, count=nc.PAGE_SIZE):
        raise nc.NexusError("N 网服务暂时不可用（503），请稍后重试")

    monkeypatch.setattr(nc, "list_latest", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.list_nexus_mods(game_domain=DOMAIN))
    assert "503" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 详情
# ---------------------------------------------------------------------------


def test_get_nexus_mod_returns_detail_and_files(service, nexus):
    _save_key(service)
    nexus.mod_results[111] = _detail_payload()
    data = asyncio.run(service.get_nexus_mod(game_domain=DOMAIN, mod_id="111"))
    assert data["mod_id"] == 111
    assert data["name"] == "Some Mod"
    assert data["page_url"].endswith("/mods/111")
    assert data["adult_content"] is False
    assert data["files"][0]["file_id"] == 1001
    assert data["mod"]["author"] == "Author"
    assert data["warnings"] == []
    assert "search_url" in data
    assert nexus.calls.get_mod == [(KEY, DOMAIN, 111)]
    assert nexus.calls.get_files == [(KEY, DOMAIN, 111)]


def test_get_nexus_mod_files_failure_degrades(service, nexus):
    _save_key(service)
    nexus.mod_results[111] = _detail_payload()
    nexus.files_error = nc.NexusError("N 网请求失败（HTTP 500）")
    data = asyncio.run(service.get_nexus_mod(game_domain=DOMAIN, mod_id="111"))
    assert data["files"] == []
    assert data["name"] == "Some Mod"
    assert any("文件列表" in warning for warning in data["warnings"])


def test_get_nexus_mod_maps_error(service, nexus):
    _save_key(service)
    nexus.mod_results[111] = nc.NexusError("N 网资源不存在（404）")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.get_nexus_mod(game_domain=DOMAIN, mod_id="111"))
    assert "404" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def _patch_install(monkeypatch):
    calls = []

    async def fake_install(self, game_id, url, *, priority=100):
        calls.append((game_id, url, priority))
        return {
            "mod": {"id": "patch", "name": "Patch"},
            "message": "",
            "source": {"kind": "direct", "url": url, "page_url": ""},
            "game_root": "/tmp/game",
        }

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)
    return calls


def test_install_premium_resolves_and_reuses_url_install(service, installed, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    result = asyncio.run(
        service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
    )
    assert nexus.calls.resolve == [(KEY, DOMAIN, 111, None)]
    assert install_calls == [("game-1", DOWNLOAD_URL, 100)]
    assert result["ok"] is True
    assert result["needs_premium"] is False
    assert result["game_id"] == "game-1"
    assert result["mod_id"] == 111
    assert result["nexus"]["source"] == "nexus"
    assert result["nexus"]["kind"] == "nexus"
    assert result["nexus"]["game_domain"] == DOMAIN
    assert result["nexus"]["file_id"] == 1001
    assert result["nexus"]["filename"] == "Patch-1.0.zip"
    assert result["source"]["kind"] == "nexus"
    assert result["source"]["page_url"] == f"https://www.nexusmods.com/{DOMAIN}/mods/111"
    assert result["file"]["download_url"] == DOWNLOAD_URL
    assert result["message"]


def test_install_explicit_file_id_passed_through(service, installed, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    asyncio.run(
        service.install_nexus_mod(
            game_id="game-1", game_domain=DOMAIN, mod_id="111", file_id="1002"
        )
    )
    assert nexus.calls.resolve == [(KEY, DOMAIN, 111, 1002)]
    assert install_calls[0][1] == DOWNLOAD_URL


def test_install_non_premium_returns_needs_premium(service, installed, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    nexus.resolve_error = nc.NexusPremiumRequired(
        "该文件需要 N 网 Premium 才能获取直链下载；请打开 N 网页面手动下载",
        page_url=f"https://www.nexusmods.com/{DOMAIN}/mods/111",
    )
    result = asyncio.run(
        service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
    )
    assert result["ok"] is False
    assert result["needs_premium"] is True
    assert result["page_url"] == f"https://www.nexusmods.com/{DOMAIN}/mods/111"
    assert result["mod_id"] == 111
    assert "Premium" in result["message"]
    assert install_calls == []


def test_install_requires_installed_game(service, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(
            service.install_nexus_mod(game_id="missing", game_domain=DOMAIN, mod_id="111")
        )
    assert nexus.calls.resolve == []
    assert install_calls == []


def test_install_requires_key(service, installed, nexus, monkeypatch):
    install_calls = _patch_install(monkeypatch)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
        )
    assert "API Key" in str(excinfo.value)
    assert nexus.calls.resolve == []
    assert install_calls == []


def test_install_maps_resolve_error(service, installed, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    nexus.resolve_error = nc.NexusError("N 网资源不存在（404）")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
        )
    assert "404" in str(excinfo.value)
    assert install_calls == []


def test_install_requires_download_url(service, installed, nexus, monkeypatch):
    _save_key(service)
    install_calls = _patch_install(monkeypatch)
    nexus.resolve_result = _resolved(download_url="")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
        )
    assert "下载地址" in str(excinfo.value)
    assert install_calls == []


def test_install_wraps_url_install_error(service, installed, nexus, monkeypatch):
    _save_key(service)

    async def fake_install(self, game_id, url, *, priority=100):
        raise ValueError("boom")

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
        )
    text = str(excinfo.value)
    assert "N 网" in text
    assert "boom" in text


def test_install_keeps_url_chain_message(service, installed, nexus, monkeypatch):
    _save_key(service)

    async def fake_install(self, game_id, url, *, priority=100):
        return {"message": "已从 cf-files.nexusmods.com 下载并安装 Mod「Patch」"}

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)
    result = asyncio.run(
        service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
    )
    assert "cf-files.nexusmods.com" in result["message"]


def test_install_default_message_uses_filename(service, installed, nexus, monkeypatch):
    _save_key(service)

    async def fake_install(self, game_id, url, *, priority=100):
        return {"message": ""}

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)
    result = asyncio.run(
        service.install_nexus_mod(game_id="game-1", game_domain=DOMAIN, mod_id="111")
    )
    assert "Patch-1.0.zip" in result["message"]


# ---------------------------------------------------------------------------
# mod_source：N 网 Premium 直链（复用 URL 安装链路的前提）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,filename",
    [
        (
            "https://cf-files.nexusmods.com/cdn/1704/1/Mod-1.0.zip?md5=x&expires=1",
            "Mod-1.0.zip",
        ),
        (
            "https://supporter-files.nexus-cdn.com/cdn/1704/1/Mod-1.0.7z?md5=x",
            "Mod-1.0.7z",
        ),
        ("https://cf-files.nexusmods.com/cdn/1704/1/Mod-1.0.rar", "Mod-1.0.rar"),
        ("https://cf-files.nexusmods.com/cdn/1704/1/Mod-1.0.tar.gz", "Mod-1.0.tar.gz"),
    ],
)
def test_mod_source_accepts_nexus_download_links(url, filename):
    parsed = mod_source.parse_source_url(url)
    assert parsed["ok"] is True, parsed["error"]
    assert parsed["kind"] == mod_source.KIND_DIRECT
    assert parsed["download_url"] == url
    assert parsed["filename"] == filename
    assert parsed["host"] in {"cf-files.nexusmods.com", "supporter-files.nexus-cdn.com"}
    assert parsed["warnings"]


def test_mod_source_rejects_nexus_page_and_evil_hosts():
    page = mod_source.parse_source_url(
        "https://www.nexusmods.com/skyrimspecialedition/mods/123"
    )
    assert page["ok"] is False
    assert "N 网" in page["error"]
    evil = mod_source.parse_source_url("https://evil.example.com/mod.7z")
    assert evil["ok"] is False
    http = mod_source.parse_source_url("http://cf-files.nexusmods.com/a.zip")
    assert http["ok"] is False


def test_mod_source_nexus_respects_allow_direct_false():
    parsed = mod_source.parse_source_url(
        "https://cf-files.nexusmods.com/cdn/1704/1/Mod-1.0.7z", allow_direct=False
    )
    assert parsed["ok"] is False
    assert "allow_direct" in parsed["error"]


# ---------------------------------------------------------------------------
# main.Plugin RPC
# ---------------------------------------------------------------------------


class _RecordingService:
    """记录 callable 调用参数的 service 替身。"""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"message": "ok", "method": name}

        return _invoke


class _FailingService:
    def __init__(self, message="boom"):
        self.message = message

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            raise ValueError(self.message)

        return _invoke


def _plugin_with(service):
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


@pytest.mark.parametrize(
    "rpc",
    [
        "get_nexus_status",
        "set_nexus_api_key",
        "clear_nexus_api_key",
        "search_nexus_games",
        "list_nexus_mods",
        "get_nexus_mod",
        "install_nexus_mod",
    ],
)
def test_plugin_exposes_nexus_rpc(rpc):
    method = getattr(main.Plugin, rpc, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


def test_plugin_get_nexus_status():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(plugin.get_nexus_status())
    assert response["status"] == "success"
    assert service.calls[-1][0] == "get_nexus_status"


def test_plugin_set_nexus_api_key_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.set_nexus_api_key(payload={"api_key": KEY})
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "set_nexus_api_key"
    assert kwargs == {"api_key": KEY}
    assert KEY not in json.dumps(response["data"], ensure_ascii=False)


def test_plugin_clear_nexus_api_key():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(plugin.clear_nexus_api_key(payload={}))
    assert response["status"] == "success"
    assert service.calls[-1][0] == "clear_nexus_api_key"


def test_plugin_search_nexus_games_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.search_nexus_games(payload={"title": "Skyrim Special Edition"})
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {"title": "Skyrim Special Edition"}


def test_plugin_list_nexus_mods_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.list_nexus_mods(
            payload={
                "game_domain": DOMAIN,
                "mode": "updated",
                "page": 2,
                "query": "patch",
                "period": "1m",
            }
        )
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {
        "game_domain": DOMAIN,
        "mode": "updated",
        "page": 2,
        "query": "patch",
        "period": "1m",
    }


def test_plugin_get_nexus_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.get_nexus_mod(payload={"game_domain": DOMAIN, "mod_id": 111})
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {"game_domain": DOMAIN, "mod_id": "111"}


def test_plugin_install_nexus_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.install_nexus_mod(
            payload={
                "game_id": "game-1",
                "game_domain": DOMAIN,
                "mod_id": 111,
                "file_id": 1001,
            }
        )
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {
        "game_id": "game-1",
        "game_domain": DOMAIN,
        "mod_id": "111",
        "file_id": "1001",
    }


def test_plugin_nexus_rpc_error_shell():
    plugin = _plugin_with(_FailingService("N 网请求过于频繁（429），请稍后重试"))
    response = asyncio.run(plugin.list_nexus_mods(payload={"game_domain": DOMAIN}))
    assert response["status"] == "error"
    assert "429" in response["message"]
    assert response["data"] == {}
