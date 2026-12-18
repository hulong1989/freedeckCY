"""Thunderstore 一键安装依赖：依赖解析 / 排序 / 批量安装 / RPC 契约测试（全离线）。

覆盖：

- ``thunderstore_dependencies`` 纯函数：依赖标识解析、版本满足判断、稳定拓扑
  排序、循环依赖检测；
- ``thunderstore_client``：``get_mod_version``（experimental 版本接口）归一化、
  ``resolve_install`` 的 latest 依赖字段与指定版本依赖未知语义、组件校验；
- ``ThunderstoreFlowMixin`` / ``TianyiService``：无依赖、单层、多层、去重、
  循环、深度/节点上限、部分失败停止、已安装跳过、版本不一致覆盖安装、
  ``include_dependencies=False``、``dependency_policy=skip``、指定版本依赖、
  安装顺序、进度事件；
- ``resolve_thunderstore_dependencies`` 只解析预览；
- ``main.Plugin`` RPC 参数透传与 ``{status,message,data}`` 外壳。

测试全部使用 mock Thunderstore 客户端与 mock Mod 安装链路，不联网、不落真实
Mod 文件。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Dict, List

import pytest

import config
import main
import thunderstore_client as tc
import thunderstore_dependencies as deps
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


# ---------------------------------------------------------------------------
# 假 Thunderstore 客户端 + 假 Mod 安装链路
# ---------------------------------------------------------------------------


def _download_url(namespace: str, name: str, version: str) -> str:
    return (
        "https://thunderstore.io/package/download/"
        f"{namespace}/{name}/{version}/"
    )


def _url_package_key(url: Any) -> str:
    """从下载直链反推 ``namespace-name``（小写）。"""
    text = str(url or "")
    marker = "/package/download/"
    if marker in text:
        parts = text.split(marker, 1)[1].strip("/").split("/")
        if len(parts) >= 2:
            return f"{parts[0]}-{parts[1]}".casefold()
    return ""


def _full_name(namespace: str, name: str, version: str = "") -> str:
    base = f"{namespace}-{name}"
    return f"{base}-{version}" if version else base


class _Env:
    """测试环境：包目录 / 已安装 Mod / 失败注入 / 调用与事件记录。"""

    def __init__(self) -> None:
        self.packages: Dict[str, Dict[str, Any]] = {}
        self.calls: Dict[str, Any] = {
            "resolve": [],
            "get_mod_version": [],
            "install": [],
            "list_game_mods": 0,
        }
        self.installed: List[Dict[str, Any]] = []
        self.fail_packages: set = set()
        self.emit: List[tuple] = []

    def add_package(
        self,
        namespace: str,
        name: str,
        *,
        latest: str = "1.0.0",
        latest_dependencies: Any = (),
        versions: Any = None,
    ) -> Dict[str, Any]:
        package = {
            "namespace": namespace,
            "name": name,
            "latest_version": latest,
            "latest_dependencies": list(latest_dependencies or []),
            "versions": {latest: {"dependencies": list(latest_dependencies or [])}},
            "page_url": f"https://thunderstore.io/package/{namespace}/{name}/",
        }
        for version, version_dependencies in (versions or {}).items():
            package["versions"][version] = {
                "dependencies": list(version_dependencies or [])
            }
        self.packages[f"{namespace}-{name}".casefold()] = package
        return package

    def add_installed(
        self,
        namespace: str,
        name: str,
        version: str,
        *,
        enabled: bool = True,
        record_version: str = "",
    ) -> None:
        self.installed.append(
            {
                "id": f"{namespace}-{name}".casefold(),
                "name": name,
                "version": record_version or version,
                "enabled": enabled,
                "source": {
                    "kind": "thunderstore",
                    "namespace": namespace,
                    "name": name,
                    "version": version,
                },
            }
        )


@pytest.fixture()
def env(monkeypatch):
    """patch Thunderstore 客户端网络函数 / Mod 安装 / 已安装列表 / 进度事件。"""
    tc.clear_cache()
    record = _Env()

    async def fake_resolve(namespace, name, version=""):
        record.calls["resolve"].append((namespace, name, version))
        package = record.packages.get(f"{namespace}-{name}".casefold())
        if package is None:
            raise tc.ThunderstoreError(f"没有找到 {namespace}-{name}")
        version_text = str(version or "").strip()
        if version_text:
            version_info = package["versions"].get(version_text)
            if version_info is None:
                raise tc.ThunderstoreError(
                    f"没有找到 {namespace}-{name} 的版本 {version_text}"
                )
            resolved_version = version_text
            dependencies = None
            dependencies_known = False
        else:
            resolved_version = package["latest_version"]
            dependencies = list(
                package["versions"]
                .get(resolved_version, {})
                .get("dependencies", package["latest_dependencies"])
            )
            dependencies_known = True
        return {
            "namespace": namespace,
            "name": name,
            "version": resolved_version,
            "download_url": _download_url(namespace, name, resolved_version),
            "filename": f"{namespace}-{name}-{resolved_version}.zip",
            "page_url": package["page_url"],
            "community": "riskofrain2",
            "source": "thunderstore",
            "dependencies": dependencies,
            "dependencies_known": dependencies_known,
            "latest_version": package["latest_version"],
            "latest_dependencies": list(package["latest_dependencies"]),
        }

    async def fake_get_mod_version(namespace, name, version):
        record.calls["get_mod_version"].append((namespace, name, version))
        package = record.packages.get(f"{namespace}-{name}".casefold())
        if package is None:
            raise tc.ThunderstoreError(f"没有找到 {namespace}-{name}")
        version_text = str(version or "").strip() or package["latest_version"]
        version_info = package["versions"].get(version_text)
        if version_info is None:
            raise tc.ThunderstoreError(
                f"没有找到 {namespace}-{name} 的版本 {version_text}"
            )
        return {
            "namespace": namespace,
            "name": name,
            "version": version_text,
            "download_url": _download_url(namespace, name, version_text),
            "dependencies": list(version_info.get("dependencies") or []),
            "page_url": package["page_url"],
            "community": "riskofrain2",
        }

    async def fake_install(self, game_id, url, *, priority=100):
        record.calls["install"].append((game_id, url, priority))
        key = _url_package_key(url)
        if key in record.fail_packages:
            raise ValueError(f"下载失败：{key}")
        return {
            "mod": {"id": key, "name": key.split("-", 1)[-1]},
            "message": f"已从 thunderstore.io 下载并安装 Mod「{key}」",
            "source": {"kind": "thunderstore"},
            "game_root": "/tmp/game",
        }

    async def fake_list_game_mods(self, game_id):
        record.calls["list_game_mods"] += 1
        return {
            "items": [dict(item) for item in record.installed],
            "message": "",
            "game_root": "/tmp/game",
        }

    async def fake_emit(event, payload):
        record.emit.append((str(event), dict(payload or {})))

    monkeypatch.setattr(tc, "resolve_install", fake_resolve)
    monkeypatch.setattr(tc, "get_mod_version", fake_get_mod_version)
    monkeypatch.setattr(
        TianyiService, "install_game_mod_from_url", fake_install
    )
    monkeypatch.setattr(TianyiService, "list_game_mods", fake_list_game_mods)
    monkeypatch.setattr(thunderstore_flow.decky, "emit", fake_emit)
    yield record
    tc.clear_cache()


# ---------------------------------------------------------------------------
# 1) 纯依赖图模块
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "namespace", "name", "version"),
    [
        ("BepInEx-BepInExPack-5.4.2100", "BepInEx", "BepInExPack", "5.4.2100"),
        ("Author-Mod", "Author", "Mod", ""),
        ("Author-My-Mod-1.0.0", "Author", "My-Mod", "1.0.0"),
        ({"namespace": "A", "name": "B", "version_number": "1.2.3"}, "A", "B", "1.2.3"),
        ({"namespace": "A", "name": "B", "version": "2.0.0"}, "A", "B", "2.0.0"),
    ],
)
def test_parse_dependency_formats(value, namespace, name, version):
    parsed = deps.parse_dependency(value)
    assert parsed is not None
    assert parsed["namespace"] == namespace
    assert parsed["name"] == name
    assert parsed["version"] == version
    assert parsed["key"] == f"{namespace}-{name}".casefold()
    assert parsed["full_name"] == _full_name(namespace, name, version)


@pytest.mark.parametrize("value", ["", "   ", None, "Single", {"namespace": "", "name": "B"}])
def test_parse_dependency_invalid_returns_none(value):
    assert deps.parse_dependency(value) is None


def test_version_is_satisfied():
    assert deps.version_is_satisfied("1.0.0", "1.0.0") is True
    assert deps.version_is_satisfied("1.2.3", "1.2.3") is True
    assert deps.version_is_satisfied("1.0.0", "") is True
    assert deps.version_is_satisfied("", "") is False
    assert deps.version_is_satisfied("1.0.1", "1.0.0") is False


def test_dependency_limits_are_configurable_constants():
    assert deps.MAX_DEPENDENCY_DEPTH == 32
    assert deps.MAX_DEPENDENCY_NODES == 200


def test_topological_order_dependencies_first_and_stable():
    edges = {
        "root-pkg": ["author-a", "author-b"],
        "author-a": ["author-c"],
        "author-b": ["author-c"],
        "author-c": [],
    }
    result = deps.topological_order(
        "root-pkg", edges, ["root-pkg", "author-a", "author-b", "author-c"]
    )
    order = result["order"]
    assert order[-1] == "root-pkg"
    assert order.index("author-c") < order.index("author-a") < order.index("root-pkg")
    assert order.index("author-a") < order.index("author-b")  # 同层按发现顺序稳定排序
    assert result["cycles"] == []
    assert result["warnings"] == []


def test_topological_order_detects_cycle_without_dead_loop():
    edges = {
        "author-a": ["author-b"],
        "author-b": ["author-a"],
    }
    result = deps.topological_order("author-a", edges, ["author-a", "author-b"])
    assert set(result["order"]) == {"author-a", "author-b"}
    assert result["cycles"], "应当检测到循环依赖"
    assert any("循环依赖" in item for item in result["warnings"])


# ---------------------------------------------------------------------------
# 2) Thunderstore 客户端（版本接口 / 依赖字段）
# ---------------------------------------------------------------------------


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
        "community_listings": [{"community": "riskofrain2"}],
        "latest": {
            "version_number": "5.4.2305",
            "description": "Pack",
            "icon": "",
            "dependencies": ["BepInEx-BepInExPack-5.4.2100"],
            "download_url": (
                "https://thunderstore.io/package/download/"
                "BepInEx/BepInExPack/5.4.2305/"
            ),
            "website_url": "https://github.com/BepInEx/BepInEx",
            "downloads": 100,
            "date_created": "2026-03-17T05:05:21Z",
        },
    }
    payload.update(overrides)
    return payload


def _versions_raw():
    return [
        {
            "version_number": "5.4.2305",
            "datetime_created": "2026-01-01T00:00:00Z",
            "download_url": (
                "https://thunderstore.io/package/download/"
                "BepInEx/BepInExPack/5.4.2305/"
            ),
        },
        {
            "version_number": "5.4.2100",
            "datetime_created": "2023-01-01T00:00:00Z",
            "download_url": (
                "https://thunderstore.io/package/download/"
                "BepInEx/BepInExPack/5.4.2100/"
            ),
        },
    ]


def _version_detail_raw(**overrides):
    payload = {
        "namespace": "BepInEx",
        "name": "BepInExPack",
        "version_number": "5.4.2100",
        "full_name": "BepInEx-BepInExPack-5.4.2100",
        "description": "old version",
        "dependencies": ["Author-Dep-1.0.0"],
        "download_url": (
            "https://thunderstore.io/package/download/"
            "BepInEx/BepInExPack/5.4.2100/"
        ),
        "downloads": 5,
        "date_created": "2023-01-01T00:00:00Z",
        "website_url": "",
        "is_active": True,
    }
    payload.update(overrides)
    return payload


def test_client_resolve_install_latest_exposes_dependencies(monkeypatch):
    requested: List[str] = []

    async def fake_request(url, *, allow_404=False):
        requested.append(str(url))
        return _detail_raw()

    monkeypatch.setattr(tc, "_request_json", fake_request)
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack"))
    assert resolved["dependencies"] == ["BepInEx-BepInExPack-5.4.2100"]
    assert resolved["dependencies_known"] is True
    assert resolved["latest_version"] == "5.4.2305"
    assert len(requested) == 1


def test_client_resolve_install_specific_version_defers_version_dependencies(monkeypatch):
    async def fake_request(url, *, allow_404=False):
        if "/versions/" in str(url):
            return _versions_raw()
        return _detail_raw()

    monkeypatch.setattr(tc, "_request_json", fake_request)
    resolved = asyncio.run(tc.resolve_install("BepInEx", "BepInExPack", "5.4.2100"))
    assert resolved["version"] == "5.4.2100"
    assert resolved["download_url"].endswith("/5.4.2100/")
    # 指定版本的依赖需要调用 experimental 版本接口，避免这里多发请求。
    assert resolved["dependencies"] is None
    assert resolved["dependencies_known"] is False
    assert resolved["latest_version"] == "5.4.2305"
    assert resolved["latest_dependencies"] == ["BepInEx-BepInExPack-5.4.2100"]


def test_client_get_mod_version_uses_experimental_version_endpoint(monkeypatch):
    requested: List[str] = []

    async def fake_request(url, *, allow_404=False):
        requested.append(str(url))
        return _version_detail_raw()

    monkeypatch.setattr(tc, "_request_json", fake_request)
    detail = asyncio.run(tc.get_mod_version("BepInEx", "BepInExPack", "5.4.2100"))
    assert requested == [
        "https://thunderstore.io/api/experimental/package/"
        "BepInEx/BepInExPack/5.4.2100/"
    ]
    assert detail["version"] == "5.4.2100"
    assert detail["full_name"] == "BepInEx-BepInExPack-5.4.2100"
    assert detail["dependencies"] == ["Author-Dep-1.0.0"]
    assert detail["download_url"].endswith("/5.4.2100/")


def test_client_get_mod_version_drops_untrusted_download_url(monkeypatch):
    async def fake_request(url, *, allow_404=False):
        return _version_detail_raw(
            download_url="https://evil.example.com/malware.zip"
        )

    monkeypatch.setattr(tc, "_request_json", fake_request)
    detail = asyncio.run(tc.get_mod_version("BepInEx", "BepInExPack", "5.4.2100"))
    assert detail["download_url"] == ""


def test_client_get_mod_version_rejects_invalid_components():
    with pytest.raises(tc.ThunderstoreError):
        asyncio.run(tc.get_mod_version("../evil", "Mod", "1.0.0"))
    with pytest.raises(tc.ThunderstoreError):
        asyncio.run(tc.get_mod_version("Author", "Mod", "../../1.0.0"))


# ---------------------------------------------------------------------------
# 3) Flow：解析 / 排序 / 分步安装
# ---------------------------------------------------------------------------


def test_service_exposes_dependency_methods():
    assert issubclass(TianyiService, thunderstore_flow.ThunderstoreFlowMixin)
    for name in ("install_thunderstore_mod", "resolve_thunderstore_dependencies"):
        method = getattr(TianyiService, name, None)
        assert callable(method)
        assert inspect.iscoroutinefunction(method)


def test_install_without_dependencies(service, installed, env):
    env.add_package("RootAuthor", "RootMod", latest="2.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert [item["full_name"] for item in result["installed"]] == ["RootAuthor-RootMod-2.0.0"]
    assert result["skipped"] == []
    assert result["failed"] == []
    assert result["order"] == ["RootAuthor-RootMod-2.0.0"]
    assert result["root"]["status"] == "installed"
    assert result["include_dependencies"] is True
    assert result["dependency_policy"] == "install"
    assert len(env.calls["install"]) == 1
    # 兼容既有 URL 安装结果字段
    assert result["source"]["source"] == "thunderstore"
    assert result["thunderstore"]["namespace"] == "RootAuthor"
    assert result["thunderstore"]["version"] == "2.0.0"
    assert result["mod"]["id"] == "rootauthor-rootmod"
    # 无依赖时不应请求版本接口
    assert env.calls["get_mod_version"] == []


def test_install_single_dependency_order(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="2.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert result["order"] == ["DepAuthor-DepMod-1.0.0", "RootAuthor-RootMod-2.0.0"]
    assert [item["full_name"] for item in result["installed"]] == result["order"]
    install_urls = [url for (_game, url, _priority) in env.calls["install"]]
    assert install_urls == [
        _download_url("DepAuthor", "DepMod", "1.0.0"),
        _download_url("RootAuthor", "RootMod", "2.0.0"),
    ]
    # 依赖带版本时按指定版本解析，根包按 latest 解析
    assert env.calls["resolve"] == [
        ("RootAuthor", "RootMod", ""),
        ("DepAuthor", "DepMod", "1.0.0"),
    ]


def test_install_multi_layer_and_deduplicate(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["AuthorA-A-1.0.0", "AuthorB-B-1.0.0"],
    )
    env.add_package(
        "AuthorA", "A", latest="1.0.0", latest_dependencies=["AuthorC-C-1.0.0"]
    )
    env.add_package(
        "AuthorB", "B", latest="1.0.0", latest_dependencies=["AuthorC-C-1.0.0"]
    )
    env.add_package("AuthorC", "C", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    # C 只解析 / 安装一次（去重），且被依赖项先安装：C -> A -> B -> Root
    assert result["order"] == [
        "AuthorC-C-1.0.0",
        "AuthorA-A-1.0.0",
        "AuthorB-B-1.0.0",
        "RootAuthor-RootMod-1.0.0",
    ]
    assert len(env.calls["install"]) == 4
    assert env.calls["resolve"].count(("AuthorC", "C", "1.0.0")) == 1


def test_install_cycle_does_not_hang(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["AuthorA-A-1.0.0"],
    )
    env.add_package(
        "AuthorA", "A", latest="1.0.0", latest_dependencies=["AuthorB-B-1.0.0"]
    )
    env.add_package(
        "AuthorB", "B", latest="1.0.0", latest_dependencies=["AuthorA-A-1.0.0"]
    )

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert len(result["installed"]) == 3
    assert result["cycles"], "应当返回循环依赖信息"
    assert any("循环依赖" in item for item in result["warnings"])
    assert len(env.calls["install"]) == 3


def test_install_depth_limit(service, installed, env, monkeypatch):
    monkeypatch.setattr(deps, "MAX_DEPENDENCY_DEPTH", 3)
    env.add_package(
        "RootAuthor", "RootMod", latest="1.0.0", latest_dependencies=["D1-D1-1.0.0"]
    )
    for index in range(1, 6):
        env.add_package(
            f"D{index}",
            f"D{index}",
            latest="1.0.0",
            latest_dependencies=[f"D{index + 1}-D{index + 1}-1.0.0"],
        )

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert len(result["installed"]) <= 4  # 根 + 3 层
    assert env.calls["resolve"].count(("D5", "D5", "1.0.0")) == 0
    assert any("依赖层级超过上限" in item for item in result["warnings"])


def test_install_node_limit(service, installed, env, monkeypatch):
    monkeypatch.setattr(deps, "MAX_DEPENDENCY_NODES", 5)
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=[f"Leaf{i}-Leaf{i}-1.0.0" for i in range(10)],
    )
    for index in range(10):
        env.add_package(f"Leaf{index}", f"Leaf{index}", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert len(result["installed"]) == 5  # 根 + 4 个依赖（上限 5 个节点）
    assert any("依赖数量超过上限" in item for item in result["warnings"])


def test_install_partial_failure_stops_and_reports(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["AuthorA-A-1.0.0", "AuthorB-B-1.0.0"],
    )
    env.add_package("AuthorA", "A", latest="1.0.0")
    env.add_package("AuthorB", "B", latest="1.0.0")
    env.fail_packages.add("authora-a")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is False
    assert result["installed"] == []
    assert [item["full_name"] for item in result["failed"]] == ["AuthorA-A-1.0.0"]
    assert "下载失败" in result["failed"][0]["error"]
    skipped_names = [item["full_name"] for item in result["skipped"]]
    assert "AuthorB-B-1.0.0" in skipped_names
    assert "RootAuthor-RootMod-1.0.0" in skipped_names
    assert all("停止" in item["reason"] for item in result["skipped"])
    assert result["root"]["status"] == "skipped"
    # 失败后停止：只尝试安装 A，不再安装 B 与根包
    assert len(env.calls["install"]) == 1


def test_install_skips_satisfied_installed_dependency(service, installed, env):
    env.add_installed("DepAuthor", "DepMod", "1.0.0", record_version="9.9.9")
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert [item["full_name"] for item in result["installed"]] == [
        "RootAuthor-RootMod-1.0.0"
    ]
    skipped = result["skipped"]
    assert len(skipped) == 1
    assert skipped[0]["full_name"] == "DepAuthor-DepMod-1.0.0"
    assert "已安装" in skipped[0]["reason"]
    # 已满足的依赖不再重复下载
    assert len(env.calls["install"]) == 1


def test_install_version_mismatch_overwrites_with_warning(service, installed, env):
    env.add_installed("DepAuthor", "DepMod", "0.9.0")
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert [item["full_name"] for item in result["installed"]] == [
        "DepAuthor-DepMod-1.0.0",
        "RootAuthor-RootMod-1.0.0",
    ]
    assert result["skipped"] == []
    assert any("覆盖安装" in item for item in result["warnings"])
    assert len(env.calls["install"]) == 2


def test_install_include_dependencies_false(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1",
            namespace="RootAuthor",
            name="RootMod",
            include_dependencies=False,
        )
    )

    assert result["ok"] is True
    assert result["include_dependencies"] is False
    assert [item["full_name"] for item in result["installed"]] == [
        "RootAuthor-RootMod-1.0.0"
    ]
    assert result["order"] == ["RootAuthor-RootMod-1.0.0"]
    assert env.calls["resolve"] == [("RootAuthor", "RootMod", "")]
    assert len(env.calls["install"]) == 1
    # 关闭依赖安装时不应读取已安装 Mod 列表
    assert env.calls["list_game_mods"] == 0


def test_install_dependency_policy_skip(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1",
            namespace="RootAuthor",
            name="RootMod",
            dependency_policy="skip",
        )
    )

    assert result["ok"] is True
    assert result["dependency_policy"] == "skip"
    assert [item["full_name"] for item in result["installed"]] == [
        "RootAuthor-RootMod-1.0.0"
    ]
    assert [item["full_name"] for item in result["skipped"]] == [
        "DepAuthor-DepMod-1.0.0"
    ]
    assert "dependency_policy=skip" in result["skipped"][0]["reason"]
    assert len(env.calls["install"]) == 1


def test_install_unknown_policy_falls_back_to_install(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1",
            namespace="RootAuthor",
            name="RootMod",
            dependency_policy="bogus",
        )
    )

    assert result["dependency_policy"] == "install"
    assert len(env.calls["install"]) == 2


def test_install_specific_version_uses_version_dependency_data(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="3.0.0",
        latest_dependencies=["Latest-Dep-3.0.0"],
        versions={
            "2.0.0": ["Old-Dep-1.0.0"],
        },
    )
    env.add_package("Old", "Dep", latest="1.0.0")
    env.add_package("Latest", "Dep", latest="3.0.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1",
            namespace="RootAuthor",
            name="RootMod",
            version="2.0.0",
        )
    )

    assert env.calls["resolve"][0] == ("RootAuthor", "RootMod", "2.0.0")
    assert ("RootAuthor", "RootMod", "2.0.0") in env.calls["get_mod_version"]
    assert result["ok"] is True
    assert result["order"] == ["Old-Dep-1.0.0", "RootAuthor-RootMod-2.0.0"]
    assert "Latest-Dep-3.0.0" not in result["order"]
    install_urls = [url for (_game, url, _priority) in env.calls["install"]]
    assert install_urls[0] == _download_url("Old", "Dep", "1.0.0")


def test_install_emits_progress_events(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert env.emit, "应当广播安装进度事件"
    event_names = {name for (name, _payload) in env.emit}
    assert event_names == {"thunderstore_install_progress"}
    phases = [payload.get("phase") for (_name, payload) in env.emit]
    assert "resolve" in phases
    assert "install" in phases
    assert "done" in phases
    install_events = [
        payload for (_name, payload) in env.emit if payload.get("phase") == "install"
    ]
    assert [event.get("index") for event in install_events] == [1, 2]
    assert [event.get("total") for event in install_events] == [2, 2]
    done = [payload for (_name, payload) in env.emit if payload.get("phase") == "done"][0]
    assert done["ok"] is True
    assert done["installed"] == 2
    # 事件负载不含下载地址 / 凭据
    for _name, payload in env.emit:
        assert "download_url" not in payload
        assert "token" not in payload
        assert "cookie" not in payload


def test_install_dependency_without_version_uses_latest(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.5.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert env.calls["resolve"] == [
        ("RootAuthor", "RootMod", ""),
        ("DepAuthor", "DepMod", ""),
    ]
    assert result["order"] == ["DepAuthor-DepMod-1.5.0", "RootAuthor-RootMod-1.0.0"]


def test_install_installed_dependency_without_version_is_satisfied(service, installed, env):
    env.add_installed("DepAuthor", "DepMod", "0.9.0")
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.5.0")

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert [item["full_name"] for item in result["skipped"]] == ["DepAuthor-DepMod-1.5.0"]
    assert len(env.calls["install"]) == 1


def test_install_dependency_version_conflict_keeps_first(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["AuthorA-A-1.0.0", "AuthorB-B-1.0.0"],
    )
    env.add_package(
        "AuthorA", "A", latest="1.0.0", latest_dependencies=["Dep-D-1.0.0"]
    )
    env.add_package(
        "AuthorB", "B", latest="1.0.0", latest_dependencies=["Dep-D-2.0.0"]
    )
    env.add_package("Dep", "D", latest="2.0.0", versions={"1.0.0": []})

    result = asyncio.run(
        service.install_thunderstore_mod(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert result["ok"] is True
    assert any("依赖版本冲突" in item for item in result["warnings"])
    # 去重后只安装一份，版本为先解析到的 1.0.0
    assert result["order"].count("Dep-D-1.0.0") == 1
    assert "Dep-D-2.0.0" not in result["order"]
    assert len(env.calls["install"]) == 4


def test_install_requires_download_url_still_raises(service, installed, env, monkeypatch):
    async def empty_resolve(namespace, name, version=""):
        return {
            "namespace": namespace,
            "name": name,
            "version": "1.0.0",
            "download_url": "",
            "dependencies": [],
            "dependencies_known": True,
        }

    monkeypatch.setattr(tc, "resolve_install", empty_resolve)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_thunderstore_mod(
                game_id="game-1", namespace="A", name="B"
            )
        )
    assert "下载地址" in str(excinfo.value)


def test_install_resolve_error_raises(service, installed, env):
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.install_thunderstore_mod(
                game_id="game-1", namespace="NoSuch", name="Mod"
            )
        )
    assert "没有找到" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4) resolve_thunderstore_dependencies（只解析不安装）
# ---------------------------------------------------------------------------


def test_resolve_dependencies_preview_without_install(service, installed, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")
    env.add_installed("DepAuthor", "DepMod", "1.0.0")

    data = asyncio.run(
        service.resolve_thunderstore_dependencies(
            game_id="game-1", namespace="RootAuthor", name="RootMod"
        )
    )

    assert data["ok"] is True
    assert data["total"] == 2
    assert data["order"] == ["DepAuthor-DepMod-1.0.0", "RootAuthor-RootMod-1.0.0"]
    assert data["install_count"] == 1
    assert data["skip_count"] == 1
    items = {item["full_name"]: item for item in data["items"]}
    assert items["DepAuthor-DepMod-1.0.0"]["installed"] is True
    assert items["DepAuthor-DepMod-1.0.0"]["action"] == "skip"
    assert items["RootAuthor-RootMod-1.0.0"]["action"] == "install"
    assert items["RootAuthor-RootMod-1.0.0"]["is_root"] is True
    # 只解析不安装
    assert env.calls["install"] == []


def test_resolve_dependencies_without_game_id(service, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["DepAuthor-DepMod-1.0.0"],
    )
    env.add_package("DepAuthor", "DepMod", latest="1.0.0")

    data = asyncio.run(
        service.resolve_thunderstore_dependencies(
            namespace="RootAuthor", name="RootMod"
        )
    )

    assert data["game_id"] == ""
    assert data["ok"] is True
    assert data["skip_count"] == 0
    assert data["install_count"] == 2
    assert env.calls["list_game_mods"] == 0
    assert env.calls["install"] == []


def test_resolve_dependencies_reports_cycles(service, env):
    env.add_package(
        "RootAuthor",
        "RootMod",
        latest="1.0.0",
        latest_dependencies=["AuthorA-A-1.0.0"],
    )
    env.add_package(
        "AuthorA", "A", latest="1.0.0", latest_dependencies=["AuthorB-B-1.0.0"]
    )
    env.add_package(
        "AuthorB", "B", latest="1.0.0", latest_dependencies=["AuthorA-A-1.0.0"]
    )

    data = asyncio.run(
        service.resolve_thunderstore_dependencies(
            namespace="RootAuthor", name="RootMod"
        )
    )

    assert data["cycles"], "应当返回循环依赖"
    assert any("循环依赖" in item for item in data["warnings"])
    assert data["total"] == 3


def test_resolve_dependencies_root_error_raises(service, env):
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(
            service.resolve_thunderstore_dependencies(namespace="NoSuch", name="Mod")
        )
    assert "没有找到" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 5) main.Plugin RPC 契约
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


def test_plugin_exposes_dependency_rpc():
    for rpc in ("install_thunderstore_mod", "resolve_thunderstore_dependencies"):
        method = getattr(main.Plugin, rpc, None)
        assert callable(method)
        assert inspect.iscoroutinefunction(method)


def test_plugin_install_passes_dependency_params():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.install_thunderstore_mod(
            payload={
                "game_id": "game-1",
                "namespace": "RootAuthor",
                "name": "RootMod",
                "version": "1.0.0",
                "include_dependencies": False,
                "dependency_policy": "skip",
            }
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "install_thunderstore_mod"
    assert kwargs == {
        "game_id": "game-1",
        "namespace": "RootAuthor",
        "name": "RootMod",
        "version": "1.0.0",
        "include_dependencies": False,
        "dependency_policy": "skip",
    }


def test_plugin_install_defaults_to_install_dependencies():
    service = _RecordingService()
    plugin = _plugin_with(service)
    asyncio.run(
        plugin.install_thunderstore_mod(
            payload={"game_id": "game-1", "namespace": "A", "name": "B"}
        )
    )
    _name, _args, kwargs = service.calls[-1]
    assert kwargs["include_dependencies"] is True
    assert kwargs["dependency_policy"] == "install"


def test_plugin_install_string_bool_normalized():
    service = _RecordingService()
    plugin = _plugin_with(service)
    asyncio.run(
        plugin.install_thunderstore_mod(
            payload={
                "game_id": "game-1",
                "namespace": "A",
                "name": "B",
                "include_dependencies": "false",
            }
        )
    )
    _name, _args, kwargs = service.calls[-1]
    assert kwargs["include_dependencies"] is False


def test_plugin_resolve_dependencies_payload():
    service = _RecordingService()
    plugin = _plugin_with(service)
    response = asyncio.run(
        plugin.resolve_thunderstore_dependencies(
            payload={
                "game_id": "game-1",
                "namespace": "RootAuthor",
                "name": "RootMod",
                "version": "1.0.0",
            }
        )
    )
    assert response["status"] == "success"
    name, _args, kwargs = service.calls[-1]
    assert name == "resolve_thunderstore_dependencies"
    assert kwargs == {
        "game_id": "game-1",
        "namespace": "RootAuthor",
        "name": "RootMod",
        "version": "1.0.0",
    }


def test_plugin_resolve_dependencies_error_shell():
    plugin = _plugin_with(_FailingService("Thunderstore 资源不存在（404）"))
    response = asyncio.run(
        plugin.resolve_thunderstore_dependencies(
            payload={"namespace": "A", "name": "B"}
        )
    )
    assert response["status"] == "error"
    assert "404" in response["message"]
    assert response["data"] == {}


def test_plugin_install_error_shell():
    plugin = _plugin_with(_FailingService("Thunderstore 未返回可用的下载地址"))
    response = asyncio.run(
        plugin.install_thunderstore_mod(
            payload={"game_id": "game-1", "namespace": "A", "name": "B"}
        )
    )
    assert response["status"] == "error"
    assert "下载地址" in response["message"]
    assert response["data"] == {}
