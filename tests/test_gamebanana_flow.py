"""GameBanana 市场 flow / RPC 集成测试（全部离线）。

覆盖：

- 服务方法存在性与 ``TianyiService`` 继承（RPC 契约）；
- ``search_gamebanana_mods``：按 game_id 标题自动匹配游戏、手动指定候选游戏、
  匹配不到返回 ``needs_game`` + 候选游戏、分页透传、错误转换；
- ``get_gamebanana_mod``：详情 + 文件列表、客户端错误转换；
- ``install_gamebanana_mod``：resolve 出的下载 URL 交给现有 URL 安装链路、
  返回 source=gamebanana / page_url / 文件信息、指定文件、游戏未安装 /
  resolve 失败 / 缺下载地址 / 安装失败的错误语义；
- ``mod_source`` 接受 GameBanana ``/dl/<file_id>`` 下载链接（URL 安装链路前提）；
- main.Plugin 的 3 个 GameBanana RPC：参数解析、统一外壳、错误外壳。
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

import config
import gamebanana_client as gb
import gamebanana_flow
import main
import mod_source
from tianyi_service import TianyiInstalledGame, TianyiService


# ---------------------------------------------------------------------------
# 离线 service / 已安装游戏
# ---------------------------------------------------------------------------


class _FakePlugin:
    """只提供 TianyiService 初始化所需的插件属性。"""

    def __init__(self, downloads_dir):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59273

    async def set_download_dir(self, path):
        self.downloads_dir = path
        return {"status": "success", "path": path}


def _add_installed(service, install_path, *, game_id="game-1", title="Deadlock"):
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
    """全离线 TianyiService：状态 / 下载目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    yield instance


@pytest.fixture()
def game_root(tmp_path):
    return tmp_path / "Game"


@pytest.fixture()
def installed(service, game_root):
    _add_installed(service, game_root, title="Deadlock")
    return game_root


# ---------------------------------------------------------------------------
# 假 GameBanana 客户端（真实 client 模块 + patch 网络函数）
# ---------------------------------------------------------------------------

GAME = {
    "id": 20948,
    "name": "Deadlock",
    "abbreviation": "DL",
    "icon": "https://images.gamebanana.com/img/ico/games/6abe8b273abb4.png",
    "cover_url": "https://images.gamebanana.com/img/ico/games/6abe8b273abb4.png",
    "profile_url": "https://gamebanana.com/games/20948",
}


def _mod_entry(**overrides):
    item = {
        "id": 753280,
        "name": "Shiv Full Rage",
        "game_id": 20948,
        "game_name": "Deadlock",
        "page_url": "https://gamebanana.com/mods/753280",
        "category": "Shiv",
        "root_category": "Skins",
        "author": "set7",
        "version": "2.0",
        "description": "",
        "icon": "https://images.gamebanana.com/img/ss/mods/220-90_x.jpg",
        "images": ["https://images.gamebanana.com/img/ss/mods/800-90_x.jpg"],
        "updated_at": 1797052526,
        "updated": "2026-12-12T05:15:26Z",
        "downloads": 0,
        "likes": 15,
        "views": 2900,
        "has_files": True,
        "obsolete": False,
        "nsfw": False,
    }
    item.update(overrides)
    return item


def _search_result(*, page=1, total=178, next_page=2, query=""):
    return {
        "game_id": 20948,
        "query": query,
        "total": total,
        "page": page,
        "page_size": 15,
        "next": next_page,
        "results": [_mod_entry()],
    }


def _detail_payload():
    file_item = {
        "file_id": 1930772,
        "filename": "shiv_full_song.zip",
        "size_bytes": 7390909,
        "added_at": 1797007746,
        "added": "2026-12-11T16:49:06Z",
        "downloads": 194,
        "download_url": "https://gamebanana.com/dl/1930772",
        "md5": "",
        "analysis_state": "done",
        "analysis_result": "ok",
        "av_state": "done",
        "av_result": "clean",
        "analysis_clean": True,
        "archived": False,
        "supported": True,
        "has_contents": True,
    }
    mod = _mod_entry(
        description="Shiv rage music",
        files=[file_item],
        files_count=1,
        game=GAME,
    )
    return {
        "mod_id": 753280,
        "name": "Shiv Full Rage",
        "game": GAME,
        "page_url": "https://gamebanana.com/mods/753280",
        "mod": mod,
        "files": [file_item],
        "warnings": [],
    }


def _resolved_download(**overrides):
    payload = {
        "source": "gamebanana",
        "mod_id": 753280,
        "name": "Shiv Full Rage",
        "game_id": 20948,
        "game_name": "Deadlock",
        "page_url": "https://gamebanana.com/mods/753280",
        "description": "Shiv rage music",
        "icon": "https://images.gamebanana.com/img/ss/mods/220-90_x.jpg",
        "images": [],
        "author": "set7",
        "category": "Shiv",
        "downloads": 9409,
        "updated": "2026-12-12T05:15:26Z",
        "file_id": 1930772,
        "filename": "shiv_full_song.zip",
        "size_bytes": 7390909,
        "download_url": "https://gamebanana.com/dl/1930772",
        "analysis_state": "done",
        "analysis_clean": True,
        "archived": False,
        "files_count": 1,
        "files": [],
        "warnings": [],
    }
    payload.update(overrides)
    return payload


class _ClientCalls:
    def __init__(self):
        self.search_games = []
        self.match_game = []
        self.list_mods = []
        self.get_mod = []
        self.resolve = []
        self.install = []


@pytest.fixture()
def calls(monkeypatch):
    """patch gamebanana_client 的网络函数；返回调用记录。"""
    gb.clear_cache()
    record = _ClientCalls()

    async def fake_search_games(query, page=1):
        record.search_games.append((query, page))
        return {
            "total": 1,
            "page": 1,
            "page_size": 15,
            "next": None,
            "results": [dict(GAME)],
            "query": query,
        }

    async def fake_match_game(title):
        record.match_game.append(title)
        return dict(GAME)

    async def fake_list_mods(game_id, page=1, query="", include_nsfw=False):
        record.list_mods.append((game_id, page, query))
        return _search_result(page=page, query=query)

    async def fake_get_mod(mod_id, *, include_nsfw=False):
        record.get_mod.append((mod_id, include_nsfw))
        return _detail_payload()["mod"]

    async def fake_resolve(mod_id, file_id=None):
        record.resolve.append((mod_id, file_id))
        return _resolved_download()

    monkeypatch.setattr(gb, "search_games", fake_search_games)
    monkeypatch.setattr(gb, "match_game", fake_match_game)
    monkeypatch.setattr(gb, "list_mods", fake_list_mods)
    monkeypatch.setattr(gb, "get_mod", fake_get_mod)
    monkeypatch.setattr(gb, "resolve_download", fake_resolve)
    yield record
    gb.clear_cache()


# ---------------------------------------------------------------------------
# 服务方法 / 继承契约
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "search_gamebanana_mods",
        "get_gamebanana_mod",
        "install_gamebanana_mod",
    ],
)
def test_service_exposes_gamebanana_methods(name):
    assert issubclass(TianyiService, gamebanana_flow.GameBananaFlowMixin)
    method = getattr(TianyiService, name, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


# ---------------------------------------------------------------------------
# search_gamebanana_mods
# ---------------------------------------------------------------------------


def test_search_auto_matches_game_by_installed_title(service, installed, calls):
    data = asyncio.run(
        service.search_gamebanana_mods(game_id="game-1", query="shiv", page=1)
    )
    assert data["needs_game"] is False
    assert data["game_title"] == "Deadlock"
    assert data["game"]["id"] == 20948
    assert data["game_auto"] is True
    assert data["total"] == 178
    assert data["page"] == 1
    assert data["next"] == 2
    assert data["results"][0]["id"] == 753280
    assert data["results"][0]["author"] == "set7"
    assert data["nsfw_filtered"] is True
    assert calls.match_game == ["Deadlock"]
    assert calls.list_mods == [(20948, 1, "shiv")]


def test_search_explicit_game_skips_auto_match(
    service, installed, calls, monkeypatch
):
    async def _should_not_run(_title):
        raise AssertionError("指定 GameBanana 游戏时不应再自动匹配")

    monkeypatch.setattr(gb, "match_game", _should_not_run)
    data = asyncio.run(
        service.search_gamebanana_mods(
            game_id="game-1",
            query="",
            gb_game_id="23434",
            gb_game_name="Hades II",
        )
    )
    assert data["needs_game"] is False
    assert data["game_auto"] is False
    assert data["game"]["id"] == 23434
    assert data["game"]["name"] == "Hades II"
    assert calls.list_mods == [(23434, 1, "")]


def test_search_pagination_passes_through(service, installed, calls):
    data = asyncio.run(
        service.search_gamebanana_mods(game_id="game-1", query="shiv", page=2)
    )
    assert data["page"] == 2
    assert calls.list_mods == [(20948, 2, "shiv")]


def test_search_returns_needs_game_with_candidates_when_no_match(
    service, installed, calls, monkeypatch
):
    async def _no_match(_title):
        return {}

    monkeypatch.setattr(gb, "match_game", _no_match)
    data = asyncio.run(service.search_gamebanana_mods(game_id="game-1"))
    assert data["needs_game"] is True
    assert data["game"] is None
    assert data["results"] == []
    assert data["total"] == 0
    assert [game["id"] for game in data["games"]] == [20948]
    assert "未自动匹配" in data["message"]
    assert calls.list_mods == []
    assert calls.search_games == [("Deadlock", 1)]


def test_search_returns_needs_game_when_game_not_installed(service, calls):
    data = asyncio.run(service.search_gamebanana_mods(game_id="missing"))
    assert data["needs_game"] is True
    assert data["game_title"] == ""
    assert data["games"] == []
    assert "标题" in data["message"]
    assert calls.match_game == []
    assert calls.list_mods == []


def test_search_invalid_game_id_raises(service, calls):
    with pytest.raises(ValueError):
        asyncio.run(service.search_gamebanana_mods(game_id="../evil"))


def test_search_maps_match_error_to_value_error(
    service, installed, monkeypatch
):
    async def _boom(_title):
        raise gb.GameBananaError("GameBanana 请求过于频繁（429），请稍后重试")

    monkeypatch.setattr(gb, "match_game", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.search_gamebanana_mods(game_id="game-1"))
    assert "429" in str(excinfo.value)


def test_search_maps_list_error_to_value_error(service, installed, calls, monkeypatch):
    async def _boom(_game_id, page=1, query="", include_nsfw=False):
        raise gb.GameBananaError("GameBanana 服务暂时不可用（503），请稍后重试")

    monkeypatch.setattr(gb, "list_mods", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.search_gamebanana_mods(game_id="game-1"))
    assert "503" in str(excinfo.value)


def test_search_invalid_gb_game_id_raises(service, installed, calls):
    with pytest.raises(ValueError):
        asyncio.run(
            service.search_gamebanana_mods(game_id="game-1", gb_game_id="abc")
        )
    assert calls.list_mods == []


# ---------------------------------------------------------------------------
# get_gamebanana_mod
# ---------------------------------------------------------------------------


def test_get_gamebanana_mod_returns_detail_and_files(service, calls):
    data = asyncio.run(service.get_gamebanana_mod(mod_id="753280"))
    assert data["mod_id"] == 753280
    assert data["name"] == "Shiv Full Rage"
    assert data["page_url"] == "https://gamebanana.com/mods/753280"
    assert data["game"]["id"] == 20948
    assert data["files"][0]["file_id"] == 1930772
    assert data["files"][0]["size_bytes"] == 7390909
    assert data["mod"]["author"] == "set7"
    assert data["warnings"] == []
    assert calls.get_mod == [("753280", False)]


def test_get_gamebanana_mod_maps_error_to_value_error(service, monkeypatch):
    async def _boom(_mod_id, *, include_nsfw=False):
        raise gb.GameBananaError("GameBanana 资源不存在（404）")

    monkeypatch.setattr(gb, "get_mod", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.get_gamebanana_mod(mod_id=1))
    assert "404" in str(excinfo.value)


# ---------------------------------------------------------------------------
# install_gamebanana_mod
# ---------------------------------------------------------------------------


def _patch_install(monkeypatch, calls, *, error=None, message=""):
    async def fake_install(self, game_id, url, *, priority=100):
        calls.install.append((game_id, url, priority))
        if error is not None:
            raise error
        return {
            "mod": {"id": "shivfullrage", "name": "Shiv Full Rage"},
            "message": message,
            "source": {
                "kind": "direct",
                "url": url,
                "page_url": "",
            },
            "game_root": "/tmp/game",
        }

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)


def test_install_resolves_url_and_reuses_url_install_chain(
    service, installed, calls, monkeypatch
):
    _patch_install(monkeypatch, calls)
    result = asyncio.run(
        service.install_gamebanana_mod(
            game_id="game-1", mod_id="753280"
        )
    )
    expected_url = "https://gamebanana.com/dl/1930772"
    assert calls.resolve == [("753280", None)]
    assert calls.install == [("game-1", expected_url, 100)]
    assert result["ok"] is True
    assert result["game_id"] == "game-1"
    assert result["mod_id"] == 753280
    # 来源元数据：source=gamebanana / page_url / 文件信息。
    gamebanana = result["gamebanana"]
    assert gamebanana["source"] == "gamebanana"
    assert gamebanana["kind"] == "gamebanana"
    assert gamebanana["page_url"] == "https://gamebanana.com/mods/753280"
    assert gamebanana["mod_name"] == "Shiv Full Rage"
    assert gamebanana["game_name"] == "Deadlock"
    assert gamebanana["file_id"] == 1930772
    assert gamebanana["filename"] == "shiv_full_song.zip"
    assert gamebanana["size_bytes"] == 7390909
    assert result["source"]["kind"] == "gamebanana"
    assert result["source"]["source"] == "gamebanana"
    assert result["source"]["page_url"] == "https://gamebanana.com/mods/753280"
    assert result["file"]["file_id"] == 1930772
    assert result["file"]["download_url"] == expected_url
    assert result["file"]["analysis_clean"] is True
    assert result["message"] == "已从 GameBanana 安装 Mod「Shiv Full Rage」"


def test_install_explicit_file_id_passes_through(
    service, installed, calls, monkeypatch
):
    _patch_install(monkeypatch, calls)
    asyncio.run(
        service.install_gamebanana_mod(
            game_id="game-1", mod_id="753280", file_id="1930000"
        )
    )
    assert calls.resolve == [("753280", "1930000")]
    assert calls.install[0][1] == "https://gamebanana.com/dl/1930772"


def test_install_keeps_result_message_from_url_chain(
    service, installed, calls, monkeypatch
):
    _patch_install(monkeypatch, calls, message="已从 gamebanana.com 下载并安装 Mod「Shiv」")
    result = asyncio.run(
        service.install_gamebanana_mod(game_id="game-1", mod_id="753280")
    )
    assert result["message"] == "已从 gamebanana.com 下载并安装 Mod「Shiv」"


def test_install_requires_installed_game(service, calls, monkeypatch):
    _patch_install(monkeypatch, calls)
    with pytest.raises(ValueError):
        asyncio.run(
            service.install_gamebanana_mod(game_id="missing", mod_id="753280")
        )
    assert calls.resolve == []
    assert calls.install == []


def test_install_maps_resolve_error(service, installed, calls, monkeypatch):
    async def _boom(_mod_id, file_id=None):
        raise gb.GameBananaError("该 Mod 没有可下载的文件")

    monkeypatch.setattr(gb, "resolve_download", _boom)
    _patch_install(monkeypatch, calls)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_gamebanana_mod(game_id="game-1", mod_id="753280")
        )
    assert "可下载的文件" in str(excinfo.value)
    assert calls.install == []


def test_install_requires_download_url(service, installed, calls, monkeypatch):
    async def _empty(_mod_id, file_id=None):
        return _resolved_download(download_url="")

    monkeypatch.setattr(gb, "resolve_download", _empty)
    _patch_install(monkeypatch, calls)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_gamebanana_mod(game_id="game-1", mod_id="753280")
        )
    assert "下载地址" in str(excinfo.value)
    assert calls.install == []


def test_install_wraps_url_install_error(service, installed, calls, monkeypatch):
    _patch_install(monkeypatch, calls, error=ValueError("boom"))
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_gamebanana_mod(game_id="game-1", mod_id="753280")
        )
    text = str(excinfo.value)
    assert "GameBanana" in text
    assert "boom" in text


def test_install_analysis_warning_is_propagated(service, installed, calls, monkeypatch):
    async def _dirty(_mod_id, file_id=None):
        return _resolved_download(
            analysis_clean=False,
            warnings=["该文件尚未通过 GameBanana 安全分析，请只安装可信来源"],
        )

    monkeypatch.setattr(gb, "resolve_download", _dirty)
    _patch_install(monkeypatch, calls)
    result = asyncio.run(
        service.install_gamebanana_mod(game_id="game-1", mod_id="753280")
    )
    assert any("安全分析" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# mod_source：GameBanana 下载链接（URL 安装链路前提）
# ---------------------------------------------------------------------------


def test_mod_source_accepts_gamebanana_download_link():
    parsed = mod_source.parse_source_url("https://gamebanana.com/dl/1629864")
    assert parsed["ok"] is True, parsed["error"]
    assert parsed["kind"] == mod_source.KIND_DIRECT
    assert parsed["download_url"] == "https://gamebanana.com/dl/1629864"
    assert parsed["filename"] == "gamebanana-1629864.zip"
    assert parsed["host"] == "gamebanana.com"
    assert parsed["page_url"] == ""
    assert parsed["warnings"]


def test_mod_source_normalizes_www_gamebanana_host():
    parsed = mod_source.parse_source_url("https://www.gamebanana.com/dl/42")
    assert parsed["ok"] is True, parsed["error"]
    assert parsed["download_url"] == "https://gamebanana.com/dl/42"


@pytest.mark.parametrize(
    "url",
    [
        "https://gamebanana.com/mods/753280",
        "https://gamebanana.com/dl/",
        "https://gamebanana.com/dl/abc",
        "https://gamebanana.com/dl/1/2",
        "https://gamebanana.com/games/20948",
    ],
)
def test_mod_source_rejects_non_download_gamebanana_pages(url):
    parsed = mod_source.parse_source_url(url)
    assert parsed["ok"] is False
    assert "GameBanana" in parsed["error"] or "无法识别" in parsed["error"]


def test_mod_source_gamebanana_link_respects_allow_direct_false():
    parsed = mod_source.parse_source_url(
        "https://gamebanana.com/dl/42", allow_direct=False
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
        "search_gamebanana_mods",
        "get_gamebanana_mod",
        "install_gamebanana_mod",
    ],
)
def test_plugin_exposes_gamebanana_rpc(rpc):
    method = getattr(main.Plugin, rpc, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


def test_plugin_search_gamebanana_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.search_gamebanana_mods(
            payload={
                "game_id": "game-1",
                "query": "shiv",
                "page": 2,
                "gb_game_id": 20948,
                "gb_game_name": "Deadlock",
            }
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "search_gamebanana_mods"
    assert kwargs == {
        "game_id": "game-1",
        "query": "shiv",
        "page": 2,
        "gb_game_id": "20948",
        "gb_game_name": "Deadlock",
    }


def test_plugin_get_gamebanana_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.get_gamebanana_mod(payload={"mod_id": 753280})
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "get_gamebanana_mod"
    assert kwargs == {"mod_id": "753280"}


def test_plugin_install_gamebanana_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.install_gamebanana_mod(
            payload={"game_id": "game-1", "mod_id": "753280", "file_id": "1930000"}
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "install_gamebanana_mod"
    assert kwargs == {
        "game_id": "game-1",
        "mod_id": "753280",
        "file_id": "1930000",
    }


def test_plugin_gamebanana_rpc_error_shell():
    plugin = _plugin_with(_FailingService("GameBanana 请求过于频繁（429），请稍后重试"))
    response = asyncio.run(
        plugin.search_gamebanana_mods(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "429" in response["message"]
    assert response["data"] == {}
