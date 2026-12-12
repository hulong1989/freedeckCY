"""已安装 Mod 来源版本检查与一键更新（Thunderstore / GameBanana / Nexus）离线测试。

覆盖：
- ``check_mod_updates``：三来源可更新 / 已最新 / 未知 / 查询失败隔离 / 版本比较 /
  file_id 比较 / 旧记录 URL 回退 / 缓存 5 分钟 / 并发上限 / 返回契约；
- ``update_mod``：按原来源调用现有安装链路（参数透传）、同名旧版本覆盖安装、
  Nexus 非 Premium 结果透传、失败后不残留 busy 状态、成功后清空检查缓存；
- 安装链路来源持久化：GameBanana / Nexus 安装后 metadata sidecar 记录
  ``mod_id`` / ``file_id`` / ``game_domain``，``list_game_mods`` 能读回；
- ``main.Plugin`` 的 ``check_mod_updates`` / ``update_mod`` RPC 契约（参数解析 /
  成功外壳 / 错误外壳 / 缺参兜底）。

全部离线：客户端网络函数与安装链路用假函数替代，不下载真实 Mod。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

import config
import gamebanana_client
import main
import mod_manager
import mod_update_flow
import nexus_client
import thunderstore_client
from tianyi_service import TianyiInstalledGame, TianyiService

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
I18N_EN = REPO_ROOT / "src" / "i18n.en.ts"
DIST_INDEX_JS = REPO_ROOT / "dist" / "index.js"

# ---------------------------------------------------------------------------
# 离线 service / 已安装游戏 / 已安装 Mod 辅助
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


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态 / 下载目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    # 更新检查 / N 网来源查询都按已配置 Key 走；测试里不落盘真实凭据。
    monkeypatch.setattr(instance, "_nexus_api_key", lambda: "test-nexus-key")
    yield instance


@pytest.fixture()
def installed(service, tmp_path):
    """注册一个已安装游戏，返回 (game_id, game_root)。"""
    game_id = "game-1"
    game_root = tmp_path / "Game"
    game_root.mkdir(parents=True, exist_ok=True)
    (game_root / "data.txt").write_text("vanilla", encoding="utf-8")
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": "Test Game",
            "install_path": str(game_root),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
            "steam_app_id": 0,
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return game_id, game_root


def _install_fake_mod(
    service,
    tmp_path,
    installed,
    *,
    name,
    version="",
    source=None,
    enabled=True,
    priority=100,
):
    """用真实 mod_manager 安装一个假 Mod，并按需写入 metadata sidecar 来源。"""
    game_id, game_root = installed
    source_dir = tmp_path / "sources" / f"{name}-{time.time_ns()}"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "data.txt").write_text(f"{name} {version}", encoding="utf-8")
    data = mod_manager.install_from_directory(
        service._mods_root(),
        game_id,
        str(game_root),
        str(source_dir),
        name=name,
        version=version,
        priority=priority,
        enabled=enabled,
    )
    mod_id = str(data["mod"]["id"])
    if source is not None:
        service._write_game_mod_metadata(
            game_id,
            mod_id,
            {"name": name, "version": version, "source": dict(source)},
        )
    return mod_id


def _mods_by_id(service, game_id):
    listed = asyncio.run(service.list_game_mods(game_id))
    return {str(item["id"]): item for item in listed.get("items") or []}


# ---------------------------------------------------------------------------
# 假客户端 / 假安装链路
# ---------------------------------------------------------------------------


class _Calls:
    """记录假客户端调用与并发峰值。"""

    def __init__(self):
        self.thunderstore = []
        self.gamebanana = []
        self.nexus = []
        self.ts_latest = {}
        self.gb_detail = {}
        self.nexus_detail = {}
        self.delay = 0.0
        self.active = 0
        self.max_active = 0

    def _enter(self):
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    def _leave(self):
        self.active -= 1


def _gb_file(file_id, *, clean=True, archived=False, size_bytes=1024, suffix=".zip"):
    """构造 gamebanana_client 规范化后的文件条目。"""
    return {
        "file_id": int(file_id),
        "filename": f"file-{file_id}{suffix}",
        "size_bytes": int(size_bytes),
        "added_at": 0,
        "added": "",
        "downloads": 0,
        "download_url": f"https://gamebanana.com/dl/{file_id}",
        "analysis_clean": bool(clean),
        "archived": bool(archived),
        "supported": True,
        "analysis_state": "done",
        "analysis_result": "ok",
        "av_state": "done",
        "av_result": "clean" if clean else "",
    }


@pytest.fixture()
def calls(monkeypatch):
    """替换三个来源客户端的网络函数；返回调用记录。"""
    record = _Calls()

    async def fake_ts_get_mod(namespace, name):
        record.thunderstore.append((namespace, name))
        record._enter()
        try:
            if record.delay:
                await asyncio.sleep(record.delay)
            value = record.ts_latest.get((namespace, name))
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise AssertionError(f"未配置 Thunderstore 假数据: {namespace}/{name}")
            return {
                "namespace": namespace,
                "name": name,
                "latest": {"version": value},
                "page_url": f"https://thunderstore.io/c/test/p/{namespace}/{name}/",
            }
        finally:
            record._leave()

    async def fake_gb_get_mod(mod_id, *, include_nsfw=False):
        record.gamebanana.append((int(mod_id), bool(include_nsfw)))
        record._enter()
        try:
            if record.delay:
                await asyncio.sleep(record.delay)
            value = record.gb_detail.get(int(mod_id))
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise AssertionError(f"未配置 GameBanana 假数据: {mod_id}")
            return value
        finally:
            record._leave()

    async def fake_nexus_get_mod(api_key, game_domain, mod_id):
        record.nexus.append((api_key, game_domain, int(mod_id)))
        record._enter()
        try:
            if record.delay:
                await asyncio.sleep(record.delay)
            value = record.nexus_detail.get((game_domain, int(mod_id)))
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise AssertionError(f"未配置 Nexus 假数据: {game_domain}/{mod_id}")
            return value
        finally:
            record._leave()

    monkeypatch.setattr(thunderstore_client, "get_mod", fake_ts_get_mod)
    monkeypatch.setattr(gamebanana_client, "get_mod", fake_gb_get_mod)
    monkeypatch.setattr(nexus_client, "get_mod", fake_nexus_get_mod)
    return record


class _InstallCalls:
    """记录 update_mod 触发的安装链路调用。"""

    def __init__(self):
        self.thunderstore = []
        self.gamebanana = []
        self.nexus = []


@pytest.fixture()
def installers(service, installed, tmp_path, monkeypatch):
    """替换三个安装入口：记录参数，并在需要时用真实 mod_manager 建新记录。"""
    calls = _InstallCalls()
    game_id, game_root = installed

    def _create_new_mod(name, version):
        source_dir = tmp_path / "sources" / f"update-{name}-{time.time_ns()}"
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "data.txt").write_text(f"{name} {version}", encoding="utf-8")
        data = mod_manager.install_from_directory(
            service._mods_root(),
            game_id,
            str(game_root),
            str(source_dir),
            name=name,
            version=version,
        )
        return data["mod"]

    async def fake_install_thunderstore(
        game_id="",
        namespace="",
        name="",
        version="",
        include_dependencies=True,
        dependency_policy="install",
    ):
        calls.thunderstore.append(
            {
                "game_id": game_id,
                "namespace": namespace,
                "name": name,
                "version": version,
                "include_dependencies": include_dependencies,
                "dependency_policy": dependency_policy,
            }
        )
        mod = _create_new_mod(name or "thunderstore", version)
        return {"ok": True, "mod": mod, "message": "installed"}

    async def fake_install_gamebanana(game_id="", mod_id="", file_id=""):
        calls.gamebanana.append(
            {"game_id": game_id, "mod_id": mod_id, "file_id": file_id}
        )
        mod = _create_new_mod("gamebanana", str(file_id))
        return {"ok": True, "mod": mod, "message": "installed"}

    async def fake_install_nexus(game_id="", game_domain="", mod_id="", file_id=""):
        calls.nexus.append(
            {
                "game_id": game_id,
                "game_domain": game_domain,
                "mod_id": mod_id,
                "file_id": file_id,
            }
        )
        return {
            "ok": False,
            "needs_premium": True,
            "game_domain": game_domain,
            "mod_id": int(mod_id or 0),
            "page_url": f"https://www.nexusmods.com/{game_domain}/mods/{mod_id}",
            "message": "需要 N 网 Premium 才能获取直链",
        }

    monkeypatch.setattr(service, "install_thunderstore_mod", fake_install_thunderstore)
    monkeypatch.setattr(service, "install_gamebanana_mod", fake_install_gamebanana)
    monkeypatch.setattr(service, "install_nexus_mod", fake_install_nexus)
    return calls


# ---------------------------------------------------------------------------
# 1) check_mod_updates：三来源 + 契约
# ---------------------------------------------------------------------------


def _check(service, game_id="game-1"):
    return asyncio.run(service.check_mod_updates(game_id=game_id))


def test_check_and_update_require_installed_game(service):
    """未安装游戏时 check / update 都抛可读 ValueError（RPC 外壳转 error）。"""
    with pytest.raises(ValueError) as check_error:
        asyncio.run(service.check_mod_updates(game_id="missing"))
    assert "未安装" in str(check_error.value)
    with pytest.raises(ValueError) as update_error:
        asyncio.run(service.update_mod(game_id="missing", key="mod-1"))
    assert "未安装" in str(update_error.value)
    with pytest.raises(ValueError):
        asyncio.run(service.check_mod_updates(game_id=""))


def test_update_mod_requires_key(service, installed):
    with pytest.raises(ValueError) as key_error:
        asyncio.run(service.update_mod(game_id="game-1", key=""))
    assert "key is empty" in str(key_error.value)


def _items_by_name(payload):
    return {item["name"]: item for item in payload["items"]}


def test_check_mod_updates_item_and_summary_contract(service, installed, calls, tmp_path):
    """返回 items / summary 固定字段且 JSON 可序列化。"""
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    payload = _check(service)
    assert payload["game_id"] == "game-1"
    assert payload["cached"] is False
    assert isinstance(payload["summary"]["checked_at"], int)
    assert payload["summary"]["total"] == 1
    item = payload["items"][0]
    for key in (
        "key",
        "name",
        "source",
        "current_version",
        "latest_version",
        "current_file_id",
        "latest_file_id",
        "update_available",
        "unknown",
        "error",
        "page_url",
    ):
        assert key in item, key
    assert item["source"] == "thunderstore"
    assert item["current_version"] == "1.0.0"
    assert item["latest_version"] == "2.0.0"
    assert item["update_available"] is True
    assert item["unknown"] is False
    assert item["error"] == ""
    assert item["page_url"].startswith("https://thunderstore.io/")
    assert payload["summary"]["updatable"] == 1
    assert payload["summary"]["failed"] == 0
    json.dumps(payload)  # 必须 JSON-safe（RPC 直接回传）


def test_thunderstore_latest_version_equal_means_no_update(service, installed, calls, tmp_path):
    calls.ts_latest[("Author", "Cool")] = "v1.0.0"
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    item = _check(service)["items"][0]
    assert item["update_available"] is False
    assert item["unknown"] is False


def test_thunderstore_empty_latest_marks_unknown(service, installed, calls, tmp_path):
    calls.ts_latest[("Author", "Cool")] = ""
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    item = _check(service)["items"][0]
    assert item["unknown"] is True
    assert item["update_available"] is False
    assert item["error"] == ""


def test_gamebanana_newer_file_id_means_update(service, installed, calls, tmp_path):
    calls.gb_detail[753280] = {
        "mod_id": 753280,
        "name": "Shiv",
        "version": "",
        "page_url": "https://gamebanana.com/mods/753280",
        "files": [
            _gb_file(111),
            _gb_file(999, archived=True),  # 归档文件不能被推荐
            _gb_file(222),
        ],
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Shiv",
        version="",
        source={"kind": "gamebanana", "mod_id": 753280, "file_id": 111},
    )
    item = _check(service)["items"][0]
    assert item["source"] == "gamebanana"
    assert item["current_file_id"] == 111
    assert item["latest_file_id"] == 222
    assert item["update_available"] is True
    assert item["page_url"] == "https://gamebanana.com/mods/753280"
    # 请求带上 include_nsfw=True：检查的是已安装 Mod 自身，不应被默认过滤掉。
    assert calls.gamebanana == [(753280, True)]


def test_gamebanana_same_file_id_means_no_update(service, installed, calls, tmp_path):
    calls.gb_detail[753280] = {
        "mod_id": 753280,
        "version": "",
        "page_url": "https://gamebanana.com/mods/753280",
        "files": [_gb_file(111), _gb_file(105, clean=False, archived=True)],
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Shiv",
        source={"kind": "gamebanana", "mod_id": 753280, "file_id": 111},
    )
    item = _check(service)["items"][0]
    assert item["update_available"] is False
    assert item["latest_file_id"] == 111


def test_nexus_version_comparison(service, installed, calls, tmp_path):
    calls.nexus_detail[("deadlock", 111)] = {
        "mod_id": 111,
        "game_domain": "deadlock",
        "version": "1.2.0",
        "updated_time": 1_700_000_500,
        "page_url": "https://www.nexusmods.com/deadlock/mods/111",
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="NexusMod",
        version="1.0.0",
        source={
            "kind": "nexus",
            "game_domain": "deadlock",
            "mod_id": 111,
            "file_id": 1000,
            "version": "1.0.0",
            "downloaded_at": 1_700_000_000,
        },
    )
    item = _check(service)["items"][0]
    assert item["source"] == "nexus"
    assert item["latest_version"] == "1.2.0"
    assert item["update_available"] is True
    assert item["unknown"] is False
    assert calls.nexus == [("test-nexus-key", "deadlock", 111)]


def test_nexus_same_version_means_no_update(service, installed, calls, tmp_path):
    calls.nexus_detail[("deadlock", 111)] = {
        "mod_id": 111,
        "game_domain": "deadlock",
        "version": "v1.0.0",
        "updated_time": 1_700_000_500,
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="NexusMod",
        version="1.0.0",
        source={
            "kind": "nexus",
            "game_domain": "deadlock",
            "mod_id": 111,
            "file_id": 1000,
            "version": "1.0.0",
            "downloaded_at": 1_700_000_000,
        },
    )
    item = _check(service)["items"][0]
    assert item["update_available"] is False
    assert item["unknown"] is False


def test_nexus_missing_version_falls_back_to_updated_time_and_marks_unknown(
    service, installed, calls, tmp_path
):
    """拿不到版本时用 updated_time 与安装时间比较，并标记 unknown。"""
    calls.nexus_detail[("deadlock", 111)] = {
        "mod_id": 111,
        "game_domain": "deadlock",
        "version": "",
        "updated_time": 1_700_000_500,
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="NexusMod",
        version="",
        source={
            "kind": "nexus",
            "game_domain": "deadlock",
            "mod_id": 111,
            "downloaded_at": 1_700_000_000,
        },
    )
    item = _check(service)["items"][0]
    assert item["unknown"] is True
    assert item["update_available"] is True

    # 来源更新时间早于本地安装时间 → unknown 但不判定可更新。
    calls.nexus_detail[("deadlock", 111)] = {
        "mod_id": 111,
        "version": "",
        "updated_time": 1_600_000_000,
    }
    service.clear_mod_update_cache("game-1")
    item = _check(service)["items"][0]
    assert item["unknown"] is True
    assert item["update_available"] is False


def test_source_failure_is_isolated_from_other_items(service, installed, calls, tmp_path):
    """单个来源查询失败只影响该条，其它 Mod 继续检查。"""
    calls.ts_latest[("Author", "Broken")] = RuntimeError("Thunderstore 限流")
    calls.ts_latest[("Author", "Healthy")] = "2.0.0"
    calls.gb_detail[222] = {
        "mod_id": 222,
        "version": "",
        "page_url": "https://gamebanana.com/mods/222",
        "files": [_gb_file(9)],
    }
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Broken",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Broken", "version": "1.0.0"},
    )
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Healthy",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Healthy", "version": "1.0.0"},
    )
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Banana",
        version="",
        source={"kind": "gamebanana", "mod_id": 222, "file_id": 9},
    )
    payload = _check(service)
    by_name = _items_by_name(payload)
    assert "Thunderstore 限流" in by_name["Broken"]["error"]
    assert by_name["Broken"]["update_available"] is False
    assert by_name["Broken"]["unknown"] is False
    assert by_name["Healthy"]["error"] == ""
    assert by_name["Healthy"]["update_available"] is True
    assert by_name["Banana"]["error"] == ""
    assert by_name["Banana"]["update_available"] is False
    assert payload["summary"] == {
        "total": 3,
        "checked": 2,
        "updatable": 1,
        "unknown": 0,
        "failed": 1,
        "cached": False,
        "checked_at": payload["summary"]["checked_at"],
    }


def test_legacy_records_use_url_fallback(service, installed, calls, tmp_path):
    """旧版本没有来源 sidecar：能从来源 URL 还原的继续检查，还原不了的报错隔离。"""
    calls.ts_latest[("Author", "Legacy")] = "1.2.3"
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="LegacyTS",
        version="1.2.3",
        source={
            "kind": "direct",
            "page_url": "https://thunderstore.io/package/Author/Legacy/1.2.3/",
        },
    )
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="LegacyGB",
        version="",
        source={"kind": "direct", "url": "https://gamebanana.com/dl/123"},
    )
    by_name = _items_by_name(_check(service))
    assert by_name["LegacyTS"]["source"] == "thunderstore"
    assert by_name["LegacyTS"]["update_available"] is False
    assert by_name["LegacyTS"]["error"] == ""
    assert by_name["LegacyGB"]["source"] == "gamebanana"
    assert "GameBanana" in by_name["LegacyGB"]["error"]


def test_unrecognized_source_reports_error_without_network(
    service, installed, calls, tmp_path
):
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="LocalOnly",
        version="1.0.0",
        source={"kind": "direct", "url": "https://example.com/files/mod.zip"},
    )
    item = _check(service)["items"][0]
    assert item["error"]
    assert calls.thunderstore == []
    assert calls.gamebanana == []
    assert calls.nexus == []


# ---------------------------------------------------------------------------
# 2) 版本比较 / 缓存 / 并发
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        ("1.0.0", "1.0.0", True),
        ("v1.0.0", "1.0.0", True),
        ("1.0", "1.0.0", True),
        ("1.10.0", "1.9.0", False),
        ("1.0.0", "1.0.0-beta", False),
        ("", "", True),
        ("1.0.0", "", False),
    ],
)
def test_version_compare_helper(left, right, equal):
    assert TianyiService._mod_update_versions_equal(left, right) is equal


def test_nexus_detail_normalizes_latest_file_update():
    """N 网详情归一化保留 latest_file_update（版本缺失时用于时间比较）。"""
    detail = nexus_client._normalize_detail(
        {"mod_id": 111, "latest_file_update": 1_700_000_500}, "deadlock"
    )
    assert detail["latest_file_update"] == 1_700_000_500


def test_check_cache_hits_within_ttl_and_invalidates_on_new_install(
    service, installed, calls, tmp_path
):
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    first = _check(service)
    assert first["cached"] is False
    assert len(calls.thunderstore) == 1

    second = _check(service)
    assert second["cached"] is True
    assert second["summary"]["cached"] is True
    assert len(calls.thunderstore) == 1  # 5 分钟内命中缓存，不再联网

    # 已安装状态变化 → 缓存指纹变化，重新检查。
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool2",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool2", "version": "1.0.0"},
    )
    calls.ts_latest[("Author", "Cool2")] = "1.0.0"
    third = _check(service)
    assert third["cached"] is False
    assert len(calls.thunderstore) == 3

    # TTL 过期后重新联网：改小 TTL 并清一次缓存，让新写入的缓存立即过期。
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mod_update_flow, "MOD_UPDATE_CACHE_TTL_SECONDS", 0.0)
    try:
        service.clear_mod_update_cache("game-1")
        fourth = _check(service)
        assert fourth["cached"] is False
        assert len(calls.thunderstore) == 5
        fifth = _check(service)
        assert fifth["cached"] is False
        assert len(calls.thunderstore) == 7
    finally:
        monkeypatch.undo()


def test_check_cache_can_be_cleared(service, installed, calls, tmp_path):
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    _check(service)
    assert service.clear_mod_update_cache("game-1") is True
    assert _check(service)["cached"] is False
    assert len(calls.thunderstore) == 2
    assert service.clear_mod_update_cache() is True


def test_check_respects_concurrency_limit(service, installed, calls, tmp_path, monkeypatch):
    monkeypatch.setattr(mod_update_flow, "MOD_UPDATE_CHECK_MAX_CONCURRENCY", 1)
    calls.delay = 0.02
    for index in range(3):
        namespace = f"Author{index}"
        calls.ts_latest[(namespace, "Cool")] = "1.0.0"
        _install_fake_mod(
            service,
            tmp_path,
            installed,
            name=f"Cool{index}",
            version="1.0.0",
            source={
                "kind": "thunderstore",
                "namespace": namespace,
                "name": "Cool",
                "version": "1.0.0",
            },
        )
    payload = _check(service)
    assert payload["summary"]["total"] == 3
    assert calls.max_active == 1


# ---------------------------------------------------------------------------
# 3) update_mod：来源参数 / 覆盖安装 / 失败语义
# ---------------------------------------------------------------------------


def test_update_mod_thunderstore_installs_latest_and_replaces_old(
    service, installed, calls, installers, tmp_path
):
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    old_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
        priority=120,
    )
    other_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Other",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Other", "name": "Other", "version": "1.0.0"},
    )
    result = asyncio.run(service.update_mod(game_id="game-1", key=old_id))
    # 按原来源复用安装链路，参数完整透传。
    assert installers.thunderstore == [
        {
            "game_id": "game-1",
            "namespace": "Author",
            "name": "Cool",
            "version": "2.0.0",
            "include_dependencies": True,
            "dependency_policy": "install",
        }
    ]
    # 同名旧版本覆盖安装：旧记录被清理，新记录保留，无关 Mod 不受影响。
    mods = _mods_by_id(service, "game-1")
    assert old_id not in mods
    assert other_id in mods
    new_ids = [mod_id for mod_id in mods if mod_id != other_id]
    assert len(new_ids) == 1
    new_mod = mods[new_ids[0]]
    assert new_mod["version"] == "2.0.0"
    assert new_mod["source"]["kind"] == "thunderstore"
    assert new_mod["source"]["version"] == "2.0.0"
    assert result["ok"] is True
    assert result["replace"]["removed_mod_ids"] == [old_id]
    # 更新成功后清空缓存：再检查一次是新记录（已最新）。
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    calls.ts_latest[("Other", "Other")] = "1.0.0"
    payload = _check(service)
    assert payload["cached"] is False
    refreshed = _items_by_name(payload)["Cool"]
    assert refreshed["update_available"] is False


def test_update_mod_gamebanana_passes_latest_file_id(
    service, installed, calls, installers, tmp_path
):
    calls.gb_detail[753280] = {
        "mod_id": 753280,
        "name": "Shiv",
        "version": "3.0",
        "page_url": "https://gamebanana.com/mods/753280",
        "files": [_gb_file(111), _gb_file(222)],
    }
    old_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Shiv",
        version="",
        source={"kind": "gamebanana", "mod_id": 753280, "file_id": 111},
    )
    result = asyncio.run(service.update_mod(game_id="game-1", key=old_id))
    assert installers.gamebanana == [
        {"game_id": "game-1", "mod_id": "753280", "file_id": "222"}
    ]
    assert result["replace"]["removed_mod_ids"] == [old_id]
    mods = _mods_by_id(service, "game-1")
    assert old_id not in mods
    new_mod = next(iter(mods.values()))
    assert new_mod["source"]["kind"] == "gamebanana"
    assert new_mod["source"]["mod_id"] == 753280
    assert new_mod["source"]["file_id"] == 222


def test_update_mod_nexus_needs_premium_and_keeps_old_record(
    service, installed, calls, installers, tmp_path
):
    calls.nexus_detail[("deadlock", 111)] = {
        "mod_id": 111,
        "version": "1.2.0",
        "page_url": "https://www.nexusmods.com/deadlock/mods/111",
    }
    old_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="NexusMod",
        version="1.0.0",
        source={
            "kind": "nexus",
            "game_domain": "deadlock",
            "mod_id": 111,
            "file_id": 1000,
            "version": "1.0.0",
            "downloaded_at": 1_700_000_000,
        },
    )
    result = asyncio.run(service.update_mod(game_id="game-1", key=old_id))
    assert installers.nexus == [
        {"game_id": "game-1", "game_domain": "deadlock", "mod_id": "111", "file_id": ""}
    ]
    assert result["needs_premium"] is True
    assert result["page_url"] == "https://www.nexusmods.com/deadlock/mods/111"
    # 非 Premium 没有真正安装成功：旧记录必须保留，不能丢存档。
    assert old_id in _mods_by_id(service, "game-1")
    assert "replace" not in result


def test_update_mod_accepts_source_key_and_rejects_unknown(
    service, installed, calls, installers, tmp_path
):
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    old_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )
    with pytest.raises(ValueError) as missing:
        asyncio.run(service.update_mod(game_id="game-1", key="not-exists"))
    assert "未找到" in str(missing.value)
    asyncio.run(
        service.update_mod(game_id="game-1", key="thunderstore:author/cool")
    )
    assert old_id not in _mods_by_id(service, "game-1")


def test_update_mod_failure_clears_busy_state(service, installed, calls, tmp_path):
    """安装链路抛错后 busy 标记必须释放，下一次更新仍可执行。"""
    calls.ts_latest[("Author", "Cool")] = "2.0.0"
    old_id = _install_fake_mod(
        service,
        tmp_path,
        installed,
        name="Cool",
        version="1.0.0",
        source={"kind": "thunderstore", "namespace": "Author", "name": "Cool", "version": "1.0.0"},
    )

    async def failing_install(**kwargs):
        raise ValueError("下载失败")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(service, "install_thunderstore_mod", failing_install)
    try:
        with pytest.raises(ValueError) as excinfo:
            asyncio.run(service.update_mod(game_id="game-1", key=old_id))
        assert "下载失败" in str(excinfo.value)
        assert service._mod_update_busy_keys() == set()
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# 4) 安装链路来源持久化（GameBanana / Nexus）
# ---------------------------------------------------------------------------


def test_gamebanana_install_persists_source_identity(service, installed, monkeypatch):
    game_id, game_root = installed

    async def fake_resolve_download(mod_id, file_id=None):
        return {
            "source": "gamebanana",
            "mod_id": int(mod_id),
            "name": "Shiv",
            "game_id": 20948,
            "game_name": "Deadlock",
            "page_url": "https://gamebanana.com/mods/753280",
            "file_id": 111,
            "filename": "shiv.zip",
            "size_bytes": 1234,
            "download_url": "https://gamebanana.com/dl/111",
            "analysis_clean": True,
            "warnings": [],
        }

    async def fake_install_from_url(game_id, url, *, priority=100):
        return {
            "mod": {"id": "gbmod", "name": "Shiv"},
            "source": {"kind": "direct", "url": url},
            "game_root": str(game_root),
        }

    monkeypatch.setattr(gamebanana_client, "resolve_download", fake_resolve_download)
    monkeypatch.setattr(service, "install_game_mod_from_url", fake_install_from_url)
    result = asyncio.run(
        service.install_gamebanana_mod(game_id=game_id, mod_id="753280")
    )
    assert result["source"]["kind"] == "gamebanana"
    sidecar = service._read_game_mod_metadata(game_id, "gbmod")
    source = sidecar.get("source") or {}
    assert source["kind"] == "gamebanana"
    assert source["mod_id"] == 753280
    assert source["file_id"] == 111
    assert source["page_url"] == "https://gamebanana.com/mods/753280"


def test_nexus_install_persists_source_identity(service, installed, monkeypatch):
    game_id, game_root = installed

    async def fake_resolve_download(api_key, game_domain, mod_id, file_id=None):
        return {
            "source": "nexus",
            "game_domain": game_domain,
            "mod_id": int(mod_id),
            "file_id": 1000,
            "filename": "mod.zip",
            "size_bytes": 2048,
            "download_url": "https://cf-files.nexusmods.com/cdn/mod.zip",
            "page_url": f"https://www.nexusmods.com/{game_domain}/mods/{mod_id}",
            "warnings": [],
        }

    async def fake_install_from_url(game_id, url, *, priority=100):
        return {
            "mod": {"id": "nexusmod", "name": "NexusMod"},
            "source": {"kind": "direct", "url": url},
            "game_root": str(game_root),
        }

    monkeypatch.setattr(nexus_client, "resolve_download", fake_resolve_download)
    monkeypatch.setattr(service, "install_game_mod_from_url", fake_install_from_url)
    result = asyncio.run(
        service.install_nexus_mod(
            game_id=game_id, game_domain="deadlock", mod_id="111"
        )
    )
    assert result["source"]["kind"] == "nexus"
    sidecar = service._read_game_mod_metadata(game_id, "nexusmod")
    source = sidecar.get("source") or {}
    assert source["kind"] == "nexus"
    assert source["game_domain"] == "deadlock"
    assert source["mod_id"] == 111
    assert source["file_id"] == 1000


# ---------------------------------------------------------------------------
# 5) main.Plugin RPC 契约
# ---------------------------------------------------------------------------


class _FakeUpdateService:
    """只暴露 check_mod_updates / update_mod 的假 service。"""

    def __init__(self):
        self.calls = []
        self.fail = None

    async def check_mod_updates(self, game_id=""):
        game_id = str(game_id or "").strip()
        self.calls.append(("check_mod_updates", game_id))
        if self.fail is not None:
            raise self.fail
        return {
            "game_id": game_id,
            "items": [],
            "summary": {
                "total": 0,
                "checked": 0,
                "updatable": 0,
                "unknown": 0,
                "failed": 0,
                "cached": False,
                "checked_at": 0,
            },
            "cached": False,
            "checked_at": 0,
            "message": "",
        }

    async def update_mod(self, game_id="", key=""):
        game_id = str(game_id or "").strip()
        self.calls.append(("update_mod", game_id, key))
        if self.fail is not None:
            raise self.fail
        if not key:
            raise ValueError("key is empty")
        return {"ok": True, "game_id": game_id, "key": key, "mod": {"id": "new"}}


def _make_plugin(service=None):
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


def test_service_and_rpc_contract():
    assert callable(getattr(TianyiService, "check_mod_updates", None))
    assert callable(getattr(TianyiService, "update_mod", None))
    assert callable(getattr(TianyiService, "clear_mod_update_cache", None))
    assert callable(getattr(main.Plugin, "check_mod_updates", None))
    assert callable(getattr(main.Plugin, "update_mod", None))


def test_rpc_check_mod_updates_success_and_game_id_parsing():
    service = _FakeUpdateService()
    plugin = _make_plugin(service)
    result = asyncio.run(plugin.check_mod_updates(payload={"game_id": " g2 "}))
    assert result["status"] == "success"
    assert result["data"]["game_id"] == "g2"
    assert service.calls == [("check_mod_updates", "g2")]

    result = asyncio.run(plugin.check_mod_updates(None, "g3"))
    assert result["status"] == "success"
    assert service.calls[-1] == ("check_mod_updates", "g3")


def test_rpc_check_mod_updates_error_wrapper():
    service = _FakeUpdateService()
    service.fail = RuntimeError("来源不可用")
    plugin = _make_plugin(service)
    result = asyncio.run(plugin.check_mod_updates(None, "g1"))
    assert result["status"] == "error"
    assert "来源不可用" in result["message"]
    assert result["data"] == {}

    plugin = _make_plugin(None)
    result = asyncio.run(plugin.check_mod_updates(None, "g1"))
    assert result["status"] == "error"
    assert "天翼服务未初始化" in result["message"]


def test_rpc_update_mod_payload_and_error():
    service = _FakeUpdateService()
    plugin = _make_plugin(service)
    result = asyncio.run(plugin.update_mod(payload={"game_id": "g1", "key": "mod-1"}))
    assert result["status"] == "success"
    assert result["data"]["key"] == "mod-1"
    assert service.calls[-1] == ("update_mod", "g1", "mod-1")

    # 兼容 payload.mod_id（已安装记录 id）作为 key。
    result = asyncio.run(plugin.update_mod(payload={"game_id": "g1", "mod_id": "mod-2"}))
    assert result["status"] == "success"
    assert service.calls[-1] == ("update_mod", "g1", "mod-2")

    # 缺 key 时 service 抛 ValueError → 统一错误外壳。
    result = asyncio.run(plugin.update_mod(payload={"game_id": "g1"}))
    assert result["status"] == "error"
    assert "key is empty" in result["message"]


# ---------------------------------------------------------------------------
# 6) 前端 / 构建产物接线契约（离线文本断言，不跑 Node）
# ---------------------------------------------------------------------------


def test_frontend_wires_mod_update_controls():
    """已安装 Mod 列表接线：检查更新 / 全部更新 / 单条更新 / 进度 / 失败清单。"""
    source = INDEX_TSX.read_text(encoding="utf-8")
    for fragment in (
        'const checkModUpdates = callable("check_mod_updates");',
        'const updateMod = callable("update_mod");',
        "checkModUpdates({ game_id: gameId })",
        "updateMod({ game_id: gameId, key: key })",
        "updateMod({ game_id: gameId, key: entry.key })",
        '"全部更新"',
        '"检查更新"',
        '"可更新"',
        '"更新中..."',
        "正在更新第 ",
        "失败清单 (",
        "game_mod_update_progress",
        "game_mod_update_failure_title",
    ):
        assert fragment in source, f"src/index.tsx 缺少 Mod 更新接线片段: {fragment}"
    # 单条更新按钮 / 全部更新按钮都必须在同一组件内禁用重复操作。
    assert source.count("modUpdateBusy") >= 3
    assert source.count("modUpdateAllBusy") >= 4


def test_i18n_covers_mod_update_strings():
    """新增 UI 文案在中英词典中有精确词条（i18n 测试零新增缺口）。"""
    text = I18N_EN.read_text(encoding="utf-8")
    for phrase in (
        "全部更新",
        "可更新",
        "更新中...",
        "更新失败",
        "检查失败",
        "正在检查 Mod 更新...",
        "已安装 Mod 均为最新版本",
        "正在更新 Mod 并刷新列表...",
        "检查 Mod 更新失败：",
        "检查 Mod 更新超时",
        "更新 Mod 超时",
        "N 网需要 Premium 才能自动更新",
    ):
        assert f'"{phrase}"' in text, f"i18n 词典缺少 Mod 更新文案: {phrase}"


def test_dist_bundle_includes_mod_update_rpcs():
    """dist/index.js 是 src 的构建产物：必须包含新 RPC callable（避免忘记 rebuild）。"""
    text = DIST_INDEX_JS.read_text(encoding="utf-8")
    assert 'callable("check_mod_updates")' in text
    assert 'callable("update_mod")' in text
    assert '"全部更新": "Update All"' in text
