"""Thunderstore 市场 flow / RPC 集成测试（全部离线）。

覆盖：

- 服务方法存在性与 ``TianyiService`` 继承（RPC 契约）；
- ``list_thunderstore_communities``：社区列表、搜索过滤、条数上限；
- ``search_thunderstore_mods``：未指定社区时按 game_id 标题自动匹配、匹配不到
  返回 ``needs_community`` + 候选社区、显式社区、分页透传、错误转换；
- ``get_thunderstore_mod``：详情 + 版本列表、community 覆盖 page_url、
  版本列表失败只告警；
- ``install_thunderstore_mod``：resolve 出的下载 URL 交给现有 URL 安装链路、
  返回 source=thunderstore / page_url / version 来源元数据、游戏未安装 /
  resolve 失败 / 缺下载地址的错误语义；
- main.Plugin 的 4 个 Thunderstore RPC：参数解析、统一外壳、错误外壳。
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

import config
import main
import thunderstore_client as tc
import thunderstore_flow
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


def _add_installed(service, install_path, *, game_id="game-1", title="Risk of Rain 2"):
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
    _add_installed(service, game_root, title="Risk of Rain 2")
    return game_root


@pytest.fixture()
def uninstalled_service(service):
    """同一份 service，但没有已安装记录。"""
    return service


# ---------------------------------------------------------------------------
# 假 Thunderstore 客户端（真实 client 模块 + patch 网络函数）
# ---------------------------------------------------------------------------

COMMUNITIES = [
    {"identifier": "riskofrain2", "name": "Risk of Rain 2", "package_count": None},
    {"identifier": "v-rising", "name": "V Rising", "package_count": None},
    {"identifier": "valheim", "name": "Valheim", "package_count": None},
]


def _search_result(community="riskofrain2", *, total=41, page=1, next_page=2):
    return {
        "total": total,
        "page": page,
        "page_size": 20,
        "next": next_page,
        "community": community,
        "query": "",
        "results": [
            {
                "namespace": "llmons",
                "name": "bb",
                "full_name": "llmons-bb",
                "description": "Better mod",
                "icon": "https://ccdn.thunderstore.io/icon.png",
                "url": f"https://thunderstore.io/c/{community}/p/llmons/bb/",
                "downloads": 58,
                "rating": 3,
                "updated": "2026-12-11T12:45:18Z",
                "deprecated": False,
                "nsfw": False,
                "community": community,
                "categories": ["Mods"],
            }
        ],
    }


class _ClientCalls:
    def __init__(self):
        self.list_communities = 0
        self.search = []
        self.get_mod = []
        self.list_versions = []
        self.resolve = []
        self.install = []


@pytest.fixture()
def calls(monkeypatch):
    """patch thunderstore_client 的网络函数；返回调用记录。"""
    tc.clear_cache()
    record = _ClientCalls()

    async def fake_list_communities(*, force=False):
        record.list_communities += 1
        return [dict(item) for item in COMMUNITIES]

    async def fake_search(community, query="", page=1, page_size=20):
        record.search.append((community, query, page))
        return _search_result(community, page=page, next_page=(page + 1 if page < 2 else None))

    async def fake_get_mod(namespace, name):
        record.get_mod.append((namespace, name))
        return {
            "namespace": namespace,
            "name": name,
            "full_name": f"{namespace}-{name}",
            "owner": namespace,
            "page_url": "https://thunderstore.io/package/BepInEx/BepInExPack/",
            "date_created": "2023-01-17T16:24:38Z",
            "date_updated": "2026-03-17T05:05:21Z",
            "downloads": 123,
            "communities": ["riskofrain2"],
            "community": "riskofrain2",
            "latest": {
                "version": "5.4.2305",
                "description": "Pack",
                "icon": "",
                "dependencies": ["BepInEx-BepInExPack-5.4.2100"],
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/",
                "website_url": "https://github.com/BepInEx/BepInEx",
                "downloads": 100,
                "created": "2026-03-17T05:05:21Z",
            },
        }

    async def fake_versions(namespace, name):
        record.list_versions.append((namespace, name))
        return [
            {
                "version": "5.4.2305",
                "created": "2026-03-17T05:05:21Z",
                "downloads": 100,
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/",
            },
            {
                "version": "5.4.2100",
                "created": "2023-01-17T16:24:38Z",
                "downloads": 50,
                "download_url": "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2100/",
            },
        ]

    async def fake_resolve(namespace, name, version=""):
        record.resolve.append((namespace, name, version))
        resolved_version = version or "5.4.2305"
        return {
            "namespace": namespace,
            "name": name,
            "version": resolved_version,
            "download_url": (
                "https://thunderstore.io/package/download/"
                f"{namespace}/{name}/{resolved_version}/"
            ),
            "filename": f"{namespace}-{name}-{resolved_version}.zip",
            "page_url": "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/",
            "community": "riskofrain2",
            "source": "thunderstore",
        }

    monkeypatch.setattr(tc, "list_communities", fake_list_communities)
    monkeypatch.setattr(tc, "search_mods", fake_search)
    monkeypatch.setattr(tc, "get_mod", fake_get_mod)
    monkeypatch.setattr(tc, "list_versions", fake_versions)
    monkeypatch.setattr(tc, "resolve_install", fake_resolve)
    yield record
    tc.clear_cache()


# ---------------------------------------------------------------------------
# 服务方法 / 继承契约
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "list_thunderstore_communities",
        "search_thunderstore_mods",
        "get_thunderstore_mod",
        "install_thunderstore_mod",
    ],
)
def test_service_exposes_thunderstore_methods(name):
    assert issubclass(TianyiService, thunderstore_flow.ThunderstoreFlowMixin)
    method = getattr(TianyiService, name, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


# ---------------------------------------------------------------------------
# list_thunderstore_communities
# ---------------------------------------------------------------------------


def test_list_communities_filters_and_limits(service, calls):
    data = asyncio.run(service.list_thunderstore_communities(query="ris", limit=1))
    assert data["total"] == 2
    assert data["limit"] == 1
    assert data["items"] == [
        {"identifier": "riskofrain2", "name": "Risk of Rain 2", "package_count": None}
    ]
    assert calls.list_communities == 1

    everything = asyncio.run(service.list_thunderstore_communities())
    assert everything["total"] == 3
    assert [item["identifier"] for item in everything["items"]] == [
        "riskofrain2",
        "v-rising",
        "valheim",
    ]


def test_list_communities_maps_client_errors_to_value_error(service, monkeypatch):
    async def _boom(*, force=False):
        raise tc.ThunderstoreError("Thunderstore 请求过于频繁（429），请稍后重试")

    monkeypatch.setattr(tc, "list_communities", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.list_thunderstore_communities())
    assert "429" in str(excinfo.value)


# ---------------------------------------------------------------------------
# search_thunderstore_mods
# ---------------------------------------------------------------------------


def test_search_auto_matches_community_by_game_title(service, installed, calls):
    data = asyncio.run(
        service.search_thunderstore_mods(game_id="game-1", query="better", page=1)
    )
    assert data["needs_community"] is False
    assert data["game_title"] == "Risk of Rain 2"
    assert data["community"]["identifier"] == "riskofrain2"
    assert data["community_auto"] is True
    assert data["total"] == 41
    assert data["page"] == 1
    assert data["next"] == 2
    assert data["results"][0]["full_name"] == "llmons-bb"
    assert calls.search == [("riskofrain2", "better", 1)]


def test_search_explicit_community_skips_auto_match(service, installed, calls, monkeypatch):
    async def _should_not_run(_title):
        raise AssertionError("指定 community 时不应再自动匹配")

    monkeypatch.setattr(tc, "find_community", _should_not_run)
    data = asyncio.run(
        service.search_thunderstore_mods(game_id="game-1", community="valheim")
    )
    assert data["community"]["identifier"] == "valheim"
    assert data["community_auto"] is False
    assert calls.search == [("valheim", "", 1)]


def test_search_pagination_passes_through(service, installed, calls):
    data = asyncio.run(
        service.search_thunderstore_mods(game_id="game-1", query="x", page=2)
    )
    assert data["page"] == 2
    assert data["next"] is None
    assert calls.search == [("riskofrain2", "x", 2)]


def test_search_returns_needs_community_when_no_match(service, installed, calls):
    # 标题匹配不到任何社区
    record = service._find_installed_record(game_id="game-1")
    record.game_title = "Stardew Valley"
    service.store.save()
    data = asyncio.run(service.search_thunderstore_mods(game_id="game-1"))
    assert data["needs_community"] is True
    assert data["community"] is None
    assert data["results"] == []
    assert data["total"] == 0
    assert [item["identifier"] for item in data["communities"]] == [
        "riskofrain2",
        "v-rising",
        "valheim",
    ]
    assert "未自动匹配" in data["message"]
    assert calls.search == []


def test_search_returns_needs_community_when_game_not_installed(uninstalled_service, calls):
    data = asyncio.run(uninstalled_service.search_thunderstore_mods(game_id="missing"))
    assert data["needs_community"] is True
    assert data["game_title"] == ""
    assert data["communities"]
    assert "标题" in data["message"]
    assert calls.search == []


def test_search_invalid_game_id_raises(service, calls):
    with pytest.raises(ValueError):
        asyncio.run(service.search_thunderstore_mods(game_id="../evil"))


def test_search_maps_client_error_to_value_error(service, installed, monkeypatch):
    async def _boom(*args, **kwargs):
        raise tc.ThunderstoreError("Thunderstore 服务暂时不可用（503），请稍后重试")

    monkeypatch.setattr(tc, "search_mods", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.search_thunderstore_mods(game_id="game-1", query="x"))
    assert "503" in str(excinfo.value)


# ---------------------------------------------------------------------------
# get_thunderstore_mod
# ---------------------------------------------------------------------------


def test_get_mod_returns_detail_and_versions(service, calls):
    data = asyncio.run(service.get_thunderstore_mod("BepInEx", "BepInExPack"))
    assert data["namespace"] == "BepInEx"
    assert data["name"] == "BepInExPack"
    assert data["mod"]["latest"]["version"] == "5.4.2305"
    assert [item["version"] for item in data["versions"]] == ["5.4.2305", "5.4.2100"]
    assert data["warnings"] == []
    assert calls.get_mod == [("BepInEx", "BepInExPack")]
    assert calls.list_versions == [("BepInEx", "BepInExPack")]


def test_get_mod_uses_requested_community_page_url(service, calls):
    data = asyncio.run(
        service.get_thunderstore_mod("BepInEx", "BepInExPack", community="riskofrain2")
    )
    assert data["community"] == "riskofrain2"
    assert data["page_url"] == "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/"


def test_get_mod_version_failure_only_warns(service, monkeypatch):
    async def _boom(_namespace, _name):
        raise tc.ThunderstoreError("Thunderstore 资源不存在（404）")

    monkeypatch.setattr(tc, "list_versions", _boom)
    data = asyncio.run(service.get_thunderstore_mod("BepInEx", "BepInExPack"))
    assert data["versions"] == []
    assert data["warnings"] == ["Thunderstore 资源不存在（404）"]
    assert data["mod"]["latest"]["version"] == "5.4.2305"


def test_get_mod_maps_detail_error_to_value_error(service, monkeypatch):
    async def _boom(_namespace, _name):
        raise tc.ThunderstoreError("没有找到该 Mod（404）")

    monkeypatch.setattr(tc, "get_mod", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.get_thunderstore_mod("NoSuch", "Mod"))
    assert "404" in str(excinfo.value)


# ---------------------------------------------------------------------------
# install_thunderstore_mod
# ---------------------------------------------------------------------------


def _patch_install(monkeypatch, calls):
    async def fake_install(self, game_id, url, *, priority=100):
        calls.install.append((game_id, url, priority))
        return {
            "mod": {"id": "bepinexpack", "name": "BepInExPack"},
            "message": "已从 thunderstore.io 下载并安装 Mod「BepInExPack」",
            "source": {
                "kind": "thunderstore",
                "page_url": "https://thunderstore.io/package/BepInEx/BepInExPack/",
                "namespace": "BepInEx",
                "name": "BepInExPack",
                "version": "5.4.2305",
            },
            "game_root": "/tmp/game",
        }

    monkeypatch.setattr(TianyiService, "install_game_mod_from_url", fake_install)


def test_install_resolves_url_and_reuses_url_install_chain(
    service, installed, calls, monkeypatch
):
    _patch_install(monkeypatch, calls)
    result = asyncio.run(
        service.install_thunderstore_mod(game_id="game-1", namespace="BepInEx", name="BepInExPack")
    )

    expected_url = (
        "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2305/"
    )
    assert calls.resolve == [("BepInEx", "BepInExPack", "")]
    assert calls.install == [("game-1", expected_url, 100)]
    assert result["mod"]["name"] == "BepInExPack"
    # 来源元数据：source=thunderstore / page_url / version
    assert result["thunderstore"] == {
        "source": "thunderstore",
        "page_url": "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/",
        "version": "5.4.2305",
        "namespace": "BepInEx",
        "name": "BepInExPack",
        "community": "riskofrain2",
        "download_url": expected_url,
        "filename": "BepInEx-BepInExPack-5.4.2305.zip",
    }
    assert result["source"]["source"] == "thunderstore"
    assert result["source"]["kind"] == "thunderstore"
    assert result["source"]["page_url"] == result["thunderstore"]["page_url"]
    assert result["source"]["version"] == "5.4.2305"


def test_install_specific_version_passes_version(service, installed, calls, monkeypatch):
    _patch_install(monkeypatch, calls)
    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1",
            namespace="BepInEx",
            name="BepInExPack",
            version="5.4.2100",
        )
    )
    assert calls.resolve == [("BepInEx", "BepInExPack", "5.4.2100")]
    assert calls.install[0][1].endswith("/5.4.2100/")
    assert result["thunderstore"]["version"] == "5.4.2100"


def test_install_requires_installed_game(service, calls, monkeypatch):
    _patch_install(monkeypatch, calls)
    with pytest.raises(ValueError):
        asyncio.run(
            service.install_thunderstore_mod(game_id="missing", namespace="A", name="B")
        )
    assert calls.resolve == []
    assert calls.install == []


def test_install_maps_resolve_error(service, installed, calls, monkeypatch):
    async def _boom(_namespace, _name, version=""):
        raise tc.ThunderstoreError("没有找到 A-B 的版本 9.9.9")

    monkeypatch.setattr(tc, "resolve_install", _boom)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_thunderstore_mod(
                game_id="game-1", namespace="A", name="B", version="9.9.9"
            )
        )
    assert "9.9.9" in str(excinfo.value)
    assert calls.install == []


def test_install_requires_download_url(service, installed, calls, monkeypatch):
    async def _empty(_namespace, _name, version=""):
        return {"namespace": "A", "name": "B", "version": "1.0.0", "download_url": ""}

    monkeypatch.setattr(tc, "resolve_install", _empty)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.install_thunderstore_mod(game_id="game-1", namespace="A", name="B"))
    assert "下载地址" in str(excinfo.value)
    assert calls.install == []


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
        "list_thunderstore_communities",
        "search_thunderstore_mods",
        "get_thunderstore_mod",
        "install_thunderstore_mod",
    ],
)
def test_plugin_exposes_thunderstore_rpc(rpc):
    method = getattr(main.Plugin, rpc, None)
    assert callable(method)
    assert inspect.iscoroutinefunction(method)


def test_plugin_list_communities_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.list_thunderstore_communities(payload={"query": "ris", "limit": 5})
    )
    assert response["status"] == "success"
    name, args, kwargs = service.calls[-1]
    assert name == "list_thunderstore_communities"
    assert kwargs == {"query": "ris", "limit": 5}


def test_plugin_search_mods_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.search_thunderstore_mods(
            payload={"game_id": "game-1", "query": "better", "community": "", "page": 2}
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "search_thunderstore_mods"
    assert kwargs == {
        "game_id": "game-1",
        "query": "better",
        "community": "",
        "page": 2,
    }


def test_plugin_get_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.get_thunderstore_mod(
            payload={"namespace": "BepInEx", "name": "BepInExPack", "community": "riskofrain2"}
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "get_thunderstore_mod"
    assert kwargs == {
        "namespace": "BepInEx",
        "name": "BepInExPack",
        "community": "riskofrain2",
    }


def test_plugin_install_mod_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.install_thunderstore_mod(
            payload={
                "game_id": "game-1",
                "namespace": "BepInEx",
                "name": "BepInExPack",
                "version": "5.4.2100",
            }
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "install_thunderstore_mod"
    assert kwargs == {
        "game_id": "game-1",
        "namespace": "BepInEx",
        "name": "BepInExPack",
        "version": "5.4.2100",
        "include_dependencies": True,
        "dependency_policy": "install",
    }


def test_plugin_thunderstore_rpc_error_shell():
    plugin = _plugin_with(_FailingService("Thunderstore 请求过于频繁（429），请稍后重试"))
    response = asyncio.run(
        plugin.search_thunderstore_mods(payload={"game_id": "game-1", "query": "x"})
    )
    assert response["status"] == "error"
    assert "429" in response["message"]
    assert response["data"] == {}
