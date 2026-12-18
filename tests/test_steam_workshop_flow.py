"""Steam 创意工坊 flow / RPC 集成测试（全部离线，不联网、不写真实设置目录）。

覆盖：

- 服务方法存在性、``TianyiService`` 继承与 ``main.Plugin`` RPC 契约；
- ``get_steam_workshop_status`` / ``set_steam_workshop_key`` /
  ``clear_steam_workshop_key``：未配置、校验成功、401/403 无效、429 网络错误、
  Key 落盘 ``steam_workshop.json``（0600）、响应 / 日志绝不含完整 Key、校验缓存；
- AppID 解析：显式 appid / 目录条目 steam_appid / 安装记录 raw.steam_appid /
  ``steam_app_id`` / 缺失时 ``needs_appid`` + 网页降级搜索地址 + 本地候选；
- ``list_steam_workshop``：有 Key 走客户端、分页 / 关键词透传、无 Key 网页降级、
  客户端错误语义；
- ``get_steam_workshop_item``：详情规范化 + page_url / steam_url，result=9 /
  缺失 / 非法 ID 错误语义；
- 不做安装 RPC / 不做覆盖安装（契约守卫）；
- 网页降级 URL、详情 URL 均在 steamcommunity.com。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import stat
from types import SimpleNamespace

import pytest

import config
import main
import steam_workshop_client as swc
from tianyi_service import TianyiInstalledGame, TianyiService

KEY = "TEST_STEAM_WEB_API_KEY_0000000000"
APPID = 730
FILE_ID = 123456789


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


def _add_installed(service, install_path, *, game_id="game-1", title="Counter-Strike 2"):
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
    """全离线 TianyiService：状态 / 下载目录 / 工坊设置目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    instance.steam_workshop_settings_dir_override = str(
        tmp_path / "steam_workshop_settings"
    )
    yield instance


# ---------------------------------------------------------------------------
# 假 steam_workshop_client 网络函数
# ---------------------------------------------------------------------------


def _raw_item(file_id=FILE_ID, **overrides):
    payload = {
        "publishedfileid": str(file_id),
        "title": "Test Workshop Item",
        "short_description": "Short description",
        "preview_url": "https://steamuserimages-a.akamaihd.net/ugc/123/preview.jpg",
        "file_size": 2048,
        "time_created": 1700000000,
        "time_updated": 1710000000,
        "num_upvotes": 10,
        "num_downvotes": 2,
        "subscriptions": 99,
        "tags": [{"tag": "Gameplay"}],
        "consumer_appid": APPID,
        "creator_appid": APPID,
        "file_type": 0,
        "creator": "76561198000000000",
    }
    payload.update(overrides)
    return payload


def _listing(*, results=None, page=1, page_size=20, total=0, next_page=None):
    return {
        "appid": APPID,
        "query": "",
        "page": page,
        "page_size": page_size,
        "total": total,
        "next": next_page,
        "results": list(results or []),
        "has_more": next_page is not None,
    }


class _Calls:
    def __init__(self):
        self.validate = []
        self.list_files = []
        self.get_details = []


class _SteamStub:
    """可配置的 steam_workshop_client 网络函数替身。"""

    def __init__(self):
        self.calls = _Calls()
        self.validate_result = {"valid": True, "appid": APPID, "error": "", "files": 0}
        self.validate_error = None
        self.list_result = _listing(results=[swc.normalize_workshop_item(_raw_item())])
        self.list_error = None
        self.details_result = [
            swc.normalize_workshop_item(_raw_item(result=1, file_description="Detail text"))
        ]
        self.details_error = None


@pytest.fixture()
def steam(monkeypatch):
    """patch steam_workshop_client 的 3 个网络函数；返回 _SteamStub。"""
    stub = _SteamStub()
    calls = stub.calls

    async def fake_validate(api_key, appid=None):
        calls.validate.append((api_key, appid))
        if stub.validate_error is not None:
            raise stub.validate_error
        return dict(stub.validate_result)

    async def fake_list_files(appid, query="", page=1, key=""):
        calls.list_files.append((appid, query, page, key))
        if stub.list_error is not None:
            raise stub.list_error
        result = dict(stub.list_result)
        result["page"] = page
        return result

    async def fake_get_details(ids):
        calls.get_details.append(list(ids))
        if stub.details_error is not None:
            raise stub.details_error
        return [dict(item) for item in stub.details_result]

    monkeypatch.setattr(swc, "validate_key", fake_validate)
    monkeypatch.setattr(swc, "list_files", fake_list_files)
    monkeypatch.setattr(swc, "get_details", fake_get_details)
    return stub


def _save_key(service, key=KEY, probe_appid=APPID):
    service._save_steam_workshop_config(key, probe_appid)


# ---------------------------------------------------------------------------
# Key 管理
# ---------------------------------------------------------------------------


def test_status_unconfigured_never_calls_network(service, steam):
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is False
    assert data["valid"] is False
    assert data["key_tail"] == ""
    assert steam.calls.validate == []
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_set_key_validates_saves_and_returns_only_tail(service, steam, caplog):
    with caplog.at_level(logging.DEBUG):
        data = asyncio.run(service.set_steam_workshop_key(api_key=KEY, appid=APPID))
    assert data["configured"] is True
    assert data["valid"] is True
    assert data["key_tail"] == "0000"
    assert data["appid"] == APPID
    assert steam.calls.validate == [(KEY, APPID)]
    assert KEY not in json.dumps(data, ensure_ascii=False)
    assert KEY not in caplog.text
    path = service._steam_workshop_config_path()
    assert path.endswith("steam_workshop.json")
    assert os.path.isfile(path)
    with open(path, "r", encoding="utf-8") as handle:
        stored = json.load(handle)
    assert stored["api_key"] == KEY
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_set_key_invalid_is_rejected_and_not_saved(service, steam):
    steam.validate_result = {
        "valid": False,
        "appid": APPID,
        "error": "Steam Web API Key 无效或已过期（401），请重新填写",
        "files": 0,
    }
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.set_steam_workshop_key(api_key=KEY, appid=APPID))
    assert "401" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert not os.path.exists(service._steam_workshop_config_path())


def test_set_key_network_error_is_wrapped(service, steam):
    steam.validate_error = swc.SteamWorkshopError(
        "Steam 创意工坊请求过于频繁（429），请稍后重试"
    )
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.set_steam_workshop_key(api_key=KEY))
    assert "429" in str(excinfo.value)
    assert KEY not in str(excinfo.value)
    assert not os.path.exists(service._steam_workshop_config_path())


def test_set_key_invalid_format_never_calls_network(service, steam):
    with pytest.raises(ValueError):
        asyncio.run(service.set_steam_workshop_key(api_key="short"))
    assert steam.calls.validate == []
    assert not os.path.exists(service._steam_workshop_config_path())


def test_clear_key_removes_config(service, steam):
    _save_key(service)
    assert os.path.isfile(service._steam_workshop_config_path())
    data = asyncio.run(service.clear_steam_workshop_key())
    assert data["configured"] is False
    assert data["valid"] is False
    assert data["key_tail"] == ""
    assert not os.path.exists(service._steam_workshop_config_path())


def test_status_configured_valid(service, steam):
    _save_key(service)
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is True
    assert data["valid"] is True
    assert data["key_tail"] == "0000"
    assert data["error"] == ""
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_status_configured_invalid(service, steam):
    _save_key(service)
    steam.validate_result = {
        "valid": False,
        "appid": APPID,
        "error": "Steam Web API Key 无效或已过期（401），请重新填写",
        "files": 0,
    }
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is True
    assert data["valid"] is False
    assert "401" in data["error"]
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_status_network_error_does_not_raise(service, steam):
    _save_key(service)
    steam.validate_error = swc.SteamWorkshopError(
        "Steam 创意工坊请求过于频繁（429），请稍后重试"
    )
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is True
    assert data["valid"] is False
    assert "429" in data["error"]


def test_status_uses_validation_cache(service, steam):
    _save_key(service)
    asyncio.run(service.get_steam_workshop_status(appid=APPID))
    asyncio.run(service.get_steam_workshop_status(appid=APPID))
    assert len(steam.calls.validate) == 1


def test_corrupted_config_is_treated_as_unconfigured(service, steam):
    path = service._steam_workshop_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is False
    assert steam.calls.validate == []


@pytest.mark.skipif(os.name == "nt", reason="Windows 创建符号链接需要额外权限")
def test_symlinked_config_is_ignored(service, steam, tmp_path):
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"api_key": KEY}), encoding="utf-8")
    path = service._steam_workshop_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.symlink(str(target), path)
    data = asyncio.run(service.get_steam_workshop_status())
    assert data["configured"] is False
    assert steam.calls.validate == []


# ---------------------------------------------------------------------------
# AppID 解析
# ---------------------------------------------------------------------------


def test_resolve_appid_explicit(service, steam):
    assert service._steam_workshop_resolve_appid(APPID, "") == (APPID, "explicit")
    assert service._steam_workshop_resolve_appid("730", "whatever") == (APPID, "explicit")


def test_resolve_appid_invalid_explicit_raises(service, steam):
    with pytest.raises(ValueError):
        service._steam_workshop_resolve_appid("abc", "")


def test_resolve_appid_from_catalog_entry(service, steam):
    service._catalog_entry_for_game = lambda game_id: SimpleNamespace(steam_appid=620)
    assert service._steam_workshop_resolve_appid(None, "game-1") == (620, "catalog")


def test_resolve_appid_from_record_raw_steam_appid(service, steam, tmp_path):
    service._catalog_entry_for_game = lambda game_id: None
    record = _add_installed(service, tmp_path / "Game")
    record.raw = {"steam_appid": 440}
    assert service._steam_workshop_resolve_appid(None, "game-1") == (440, "record_raw")


def test_resolve_appid_from_record_steam_app_id(service, steam, tmp_path):
    service._catalog_entry_for_game = lambda game_id: None
    record = _add_installed(service, tmp_path / "Game")
    record.steam_app_id = 570
    assert service._steam_workshop_resolve_appid(None, "game-1") == (570, "record")


def test_resolve_appid_missing(service, steam):
    service._catalog_entry_for_game = lambda game_id: None
    assert service._steam_workshop_resolve_appid(None, "not-installed") == (0, "missing")
    assert service._steam_workshop_resolve_appid(None, "") == (0, "missing")


# ---------------------------------------------------------------------------
# list_steam_workshop
# ---------------------------------------------------------------------------


def test_list_with_appid_and_key(service, steam):
    _save_key(service)
    data = asyncio.run(
        service.list_steam_workshop(appid=APPID, query="map pack", page=2)
    )
    assert data["needs_appid"] is False
    assert data["needs_key"] is False
    assert data["appid"] == APPID
    assert data["appid_source"] == "explicit"
    assert data["query"] == "map pack"
    assert data["page"] == 2
    assert len(data["results"]) == 1
    assert data["results"][0]["page_url"].startswith(
        "https://steamcommunity.com/sharedfiles/filedetails/?id="
    )
    assert steam.calls.list_files == [(APPID, "map pack", 2, KEY)]
    assert data["search_url"].startswith("https://steamcommunity.com/workshop/browse/?")
    assert f"appid={APPID}" in data["search_url"]
    assert KEY not in json.dumps(data, ensure_ascii=False)


def test_list_needs_appid_returns_web_search_and_candidates(service, steam):
    service.catalog = SimpleNamespace(
        entries=[
            SimpleNamespace(title="Counter-Strike 2", steam_appid=730),
            SimpleNamespace(title="Counter-Strike: Source", steam_appid=240),
            SimpleNamespace(title="Unrelated Game", steam_appid=999),
        ]
    )
    data = asyncio.run(
        service.list_steam_workshop(
            game_id="game-1", game_title="Counter-Strike 2"
        )
    )
    assert data["needs_appid"] is True
    assert data["appid"] == 0
    assert data["appid_source"] == "missing"
    assert data["results"] == []
    assert data["search_url"].startswith("https://steamcommunity.com/workshop/browse/?")
    assert "searchtext=Counter-Strike+2" in data["search_url"]
    assert [item["appid"] for item in data["appid_candidates"]] == [730, 240]
    assert steam.calls.list_files == []


def test_list_uses_catalog_appid_when_not_explicit(service, steam):
    _save_key(service)
    service._catalog_entry_for_game = lambda game_id: SimpleNamespace(steam_appid=APPID)
    data = asyncio.run(service.list_steam_workshop(game_id="game-1"))
    assert data["appid"] == APPID
    assert data["appid_source"] == "catalog"
    assert steam.calls.list_files[0][0] == APPID


def test_list_without_key_returns_needs_key_and_web_url(service, steam):
    data = asyncio.run(service.list_steam_workshop(appid=APPID, game_title="CS2"))
    assert data["needs_key"] is True
    assert data["needs_appid"] is False
    assert data["results"] == []
    assert data["search_url"].startswith("https://steamcommunity.com/workshop/browse/?")
    assert steam.calls.list_files == []


def test_list_wraps_client_error_and_redacts_key(service, steam):
    _save_key(service)
    steam.list_error = swc.SteamWorkshopError("Steam 请求过于频繁（429），请稍后重试")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.list_steam_workshop(appid=APPID))
    assert "429" in str(excinfo.value)
    assert KEY not in str(excinfo.value)


def test_list_rejects_invalid_page(service, steam):
    _save_key(service)
    with pytest.raises(ValueError):
        asyncio.run(service.list_steam_workshop(appid=APPID, page=sc_max_page_plus()))


def sc_max_page_plus():
    return swc.MAX_PAGE + 1


# ---------------------------------------------------------------------------
# get_steam_workshop_item
# ---------------------------------------------------------------------------


def test_get_item_returns_urls_tags_size(service, steam):
    data = asyncio.run(service.get_steam_workshop_item(item_id=str(FILE_ID)))
    assert data["publishedfileid"] == FILE_ID
    assert data["title"] == "Test Workshop Item"
    assert data["description"] == "Detail text"
    assert data["tags"] == ["Gameplay"]
    assert data["file_size"] == 2048
    assert data["page_url"] == (
        f"https://steamcommunity.com/sharedfiles/filedetails/?id={FILE_ID}"
    )
    assert data["steam_url"] == f"steam://url/CommunityFilePage/{FILE_ID}"
    assert steam.calls.get_details == [[FILE_ID]]


def test_get_item_missing_result_raises(service, steam):
    steam.details_result = [swc.normalize_workshop_item(_raw_item(result=9))]
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.get_steam_workshop_item(item_id=str(FILE_ID)))
    assert "result=9" in str(excinfo.value)


def test_get_item_not_returned_raises(service, steam):
    steam.details_result = []
    with pytest.raises(ValueError):
        asyncio.run(service.get_steam_workshop_item(item_id=str(FILE_ID)))


def test_get_item_invalid_id_raises(service, steam):
    with pytest.raises(ValueError):
        asyncio.run(service.get_steam_workshop_item(item_id="not-an-id"))
    assert steam.calls.get_details == []


def test_get_item_wraps_client_error(service, steam):
    steam.details_error = swc.SteamWorkshopError("Steam 返回了无法解析的数据")
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.get_steam_workshop_item(item_id=str(FILE_ID)))
    assert "无法解析" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 契约守卫：不做安装 RPC / 不覆盖游戏文件
# ---------------------------------------------------------------------------


def test_no_install_rpc_or_client_download_helper():
    for name in dir(main.Plugin):
        assert not name.startswith("install_steam_workshop"), name
    for name in dir(swc):
        assert "download" not in name.casefold(), name


def test_service_methods_exist():
    for name in (
        "get_steam_workshop_status",
        "set_steam_workshop_key",
        "clear_steam_workshop_key",
        "list_steam_workshop",
        "get_steam_workshop_item",
    ):
        assert callable(getattr(TianyiService, name, None)), name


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
        "get_steam_workshop_status",
        "set_steam_workshop_key",
        "clear_steam_workshop_key",
        "list_steam_workshop",
        "get_steam_workshop_item",
    ],
)
def test_plugin_exposes_steam_workshop_rpc(rpc):
    method = getattr(main.Plugin, rpc, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


def test_plugin_get_status_payload_appid():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(plugin.get_steam_workshop_status(payload={"appid": APPID}))
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "get_steam_workshop_status"
    assert kwargs == {"appid": APPID}


def test_plugin_set_key_payload_and_no_leak():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.set_steam_workshop_key(
            payload={"api_key": KEY, "steam_appid": APPID}
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "set_steam_workshop_key"
    assert kwargs == {"api_key": KEY, "appid": APPID}
    assert KEY not in json.dumps(response["data"], ensure_ascii=False)


def test_plugin_set_key_accepts_string_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    asyncio.run(plugin.set_steam_workshop_key(payload=KEY))
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {"api_key": KEY, "appid": None}


def test_plugin_clear_key():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(plugin.clear_steam_workshop_key(payload={}))
    assert response["status"] == "success"
    assert service.calls[-1][0] == "clear_steam_workshop_key"


def test_plugin_list_payload_and_appid_aliases():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.list_steam_workshop(
            payload={
                "steam_appid": APPID,
                "game_id": "game-1",
                "game_title": "Counter-Strike 2",
                "query": "map",
                "page": 3,
            }
        )
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {
        "appid": APPID,
        "game_id": "game-1",
        "game_title": "Counter-Strike 2",
        "query": "map",
        "page": 3,
    }
    assert KEY not in json.dumps(response["data"], ensure_ascii=False)


def test_plugin_list_appid_from_raw_mapping():
    service = _RecordingService()
    plugin = _plugin_with(service)
    asyncio.run(
        plugin.list_steam_workshop(payload={"raw": {"steam_appid": APPID}})
    )
    _name, _args, kwargs = service.calls[-1]
    assert kwargs["appid"] == APPID


def test_plugin_get_item_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.get_steam_workshop_item(payload={"id": FILE_ID})
    )
    assert response["status"] == "success"
    _name, _args, kwargs = service.calls[-1]
    assert kwargs == {"item_id": str(FILE_ID)}


def test_plugin_steam_workshop_rpc_error_shell():
    plugin = _plugin_with(_FailingService("Steam 创意工坊请求过于频繁（429）"))
    response = asyncio.run(plugin.list_steam_workshop(payload={"appid": APPID}))
    assert response["status"] == "error"
    assert "429" in response["message"]
    assert response["data"] == {}
