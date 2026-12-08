"""已安装游戏更新检测（catalog_signature）测试。

覆盖：
- 目录条目指纹的确定性 / 字段敏感性 / 缺失条目容错；
- TianyiInstalledGame.catalog_signature 的默认值与 from_dict 向后兼容；
- store.upsert_installed_game 保留/落盘指纹；
- check_installed_updates：旧记录基线、目录变化上报、缺目录条目跳过、基线落盘；
- _installed_record_to_view 的 update_available / catalog_title / latest_size_bytes；
- update_installed_game：委托 reinstall、任务创建成功后刷新指纹、失败不刷新；
- 安装收尾与目录扫描写入指纹。

全部离线：不访问网络、不依赖真实 Steam。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from game_catalog import GameCatalogEntry
from tianyi_service import TianyiService
from tianyi_store import (
    CATALOG_SIGNATURE_FIELDS,
    TianyiInstalledGame,
    TianyiSettings,
    TianyiStateStore,
    TianyiTaskRecord,
    catalog_entry_signature,
)


# ---------------------------------------------------------------------------
# 测试桩
# ---------------------------------------------------------------------------


def _entry(**overrides) -> GameCatalogEntry:
    """构造目录条目（默认字段齐全的 PC 条目）。"""
    payload = {
        "game_id": "g1",
        "title": "Demo Game",
        "category_parent": "5",
        "categories": "动作",
        "down_url": "https://cloud.189.cn/t/abc",
        "pwd": "x",
        "openpath": "Demo Game/game.exe",
        "size_bytes": 1024,
        "size_text": "1 KB",
        "platform": "pc",
        "server": "",
        "steam_appid": 0,
    }
    payload.update(overrides)
    return GameCatalogEntry(**payload)


def _service(tmp_path, entries=None) -> TianyiService:
    """最小可用的 TianyiService 桩（只挂已安装域依赖的属性）。"""
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "downloads"),
        install_dir=str(tmp_path / "games"),
    )
    service.plugin = SimpleNamespace(
        downloads_dir=str(tmp_path), server_running=False, server_port=0
    )
    service.plugin_dir = str(tmp_path)
    catalog_entries = list(entries or [])
    service.catalog = SimpleNamespace(
        entries=catalog_entries,
        get_by_game_id=lambda game_id: next(
            (item for item in catalog_entries if item.game_id == game_id), None
        ),
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    return service


def _record(tmp_path, game_id: str = "g1", *, signature: str = "", **overrides) -> TianyiInstalledGame:
    """构造已安装记录。"""
    payload = {
        "game_id": game_id,
        "game_title": "Demo Game",
        "install_path": str(tmp_path / "games" / "Demo Game"),
        "source_path": "",
        "size_bytes": 512,
        "platform": "pc",
        "catalog_signature": signature,
    }
    payload.update(overrides)
    return TianyiInstalledGame(**payload)


def _reload_store(tmp_path) -> TianyiStateStore:
    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.load()
    return store


# ---------------------------------------------------------------------------
# 指纹 helper
# ---------------------------------------------------------------------------


def test_catalog_entry_signature_is_deterministic() -> None:
    first = catalog_entry_signature(_entry())
    second = catalog_entry_signature(_entry())
    assert first == second
    assert isinstance(first, str) and len(first) == 64
    # 排序 JSON + sha256：同一份数据不同来源（对象 / dict）结果一致
    payload = {name: getattr(_entry(), name) for name in CATALOG_SIGNATURE_FIELDS}
    expected = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert first == expected
    assert catalog_entry_signature(payload) == first


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("game_id", "g2"),
        ("title", "Demo Game Deluxe"),
        ("down_url", "https://cloud.189.cn/t/xyz"),
        ("pwd", "y"),
        ("platform", "gba"),
        ("size_bytes", 2048),
        ("openpath", "Demo Game/other.exe"),
        ("server", "baidu"),
        ("steam_appid", 123456),
    ],
)
def test_catalog_entry_signature_detects_field_changes(field: str, value) -> None:
    assert catalog_entry_signature(_entry()) != catalog_entry_signature(_entry(**{field: value}))


def test_catalog_entry_signature_tolerates_missing_entry() -> None:
    assert catalog_entry_signature(None) == ""
    # 缺字段对象不应抛错
    assert len(catalog_entry_signature(SimpleNamespace(game_id="g1"))) == 64


# ---------------------------------------------------------------------------
# 数据模型 / 存储
# ---------------------------------------------------------------------------


def test_installed_game_catalog_signature_backward_compatible() -> None:
    legacy = TianyiInstalledGame.from_dict(
        {"game_id": "g1", "game_title": "Demo", "install_path": "/games/demo"}
    )
    assert legacy.catalog_signature == ""

    with_signature = TianyiInstalledGame.from_dict(
        {
            "game_id": "g1",
            "game_title": "Demo",
            "install_path": "/games/demo",
            "catalog_signature": "sig-1",
        }
    )
    assert with_signature.catalog_signature == "sig-1"

    # 直接构造（旧调用点只传原有参数）默认空串
    assert (
        TianyiInstalledGame(
            game_id="g2", game_title="T", install_path="/games/t", source_path=""
        ).catalog_signature
        == ""
    )


def test_upsert_installed_game_preserves_and_persists_signature(tmp_path) -> None:
    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.upsert_installed_game(_record(tmp_path, signature="sig-1"))

    # 不带指纹的后续更新（如播放时长/Steam 回填）不能把已有基线清掉
    store.upsert_installed_game(
        TianyiInstalledGame(game_id="g1", game_title="", install_path="", source_path="")
    )
    assert store.installed_games[0].catalog_signature == "sig-1"

    # 新记录显式写入的指纹会落盘
    store.upsert_installed_game(
        _record(
            tmp_path,
            "g2",
            signature="sig-2",
            install_path=str(tmp_path / "games" / "Other Game"),
        )
    )
    reloaded = _reload_store(tmp_path)
    by_id = {record.game_id: record for record in reloaded.installed_games}
    assert by_id["g1"].catalog_signature == "sig-1"
    assert by_id["g2"].catalog_signature == "sig-2"


# ---------------------------------------------------------------------------
# check_installed_updates
# ---------------------------------------------------------------------------


def test_check_installed_updates_baselines_legacy_record(tmp_path) -> None:
    entry = _entry()
    service = _service(tmp_path, [entry])
    record = _record(tmp_path)
    service.store.installed_games = [record]

    result = asyncio.run(service.check_installed_updates())
    assert result["checked"] == 1
    assert result["updates"] == []
    assert result["baselined"] == 1
    assert record.catalog_signature == catalog_entry_signature(entry)
    # 基线必须落盘，否则每次检查都会重复基线
    assert _reload_store(tmp_path).installed_games[0].catalog_signature == catalog_entry_signature(entry)

    second = asyncio.run(service.check_installed_updates())
    assert second["checked"] == 1
    assert second["updates"] == []
    assert second["baselined"] == 0
    assert second["message"] == "已安装游戏均为最新版本"


def test_check_installed_updates_reports_catalog_change(tmp_path) -> None:
    old_entry = _entry(size_bytes=1024)
    service = _service(tmp_path, [old_entry])
    old_signature = catalog_entry_signature(old_entry)
    record = _record(tmp_path, signature=old_signature, size_bytes=900)
    service.store.installed_games = [record]

    assert asyncio.run(service.check_installed_updates())["updates"] == []

    service.catalog.entries[:] = [_entry(size_bytes=2048)]
    result = asyncio.run(service.check_installed_updates())
    assert result["checked"] == 1
    assert result["baselined"] == 0
    assert len(result["updates"]) == 1
    item = result["updates"][0]
    assert item == {
        "game_id": "g1",
        "title": "Demo Game",
        "catalog_title": "Demo Game",
        "platform": "pc",
        "size_bytes": 900,
        "latest_size_bytes": 2048,
        "has_update": True,
    }
    # 上报更新时记录指纹不改写：安装完成后由 update/finalize 刷新
    assert record.catalog_signature == old_signature
    assert "可更新" in result["message"]


def test_check_installed_updates_skips_missing_catalog_entry(tmp_path) -> None:
    service = _service(tmp_path, [])
    record = _record(tmp_path, signature="stale-signature")
    service.store.installed_games = [record]
    result = asyncio.run(service.check_installed_updates())
    assert result["checked"] == 1
    assert result["updates"] == []
    assert result["baselined"] == 0
    assert record.catalog_signature == "stale-signature"


def test_check_installed_updates_empty_store(tmp_path) -> None:
    service = _service(tmp_path, [_entry()])
    result = asyncio.run(service.check_installed_updates())
    assert result["checked"] == 0
    assert result["updates"] == []
    assert result["baselined"] == 0
    assert "没有已安装游戏" in result["message"]


# ---------------------------------------------------------------------------
# 视图字段
# ---------------------------------------------------------------------------


def test_installed_view_exposes_update_fields(tmp_path) -> None:
    old_entry = _entry(size_bytes=1024)
    service = _service(tmp_path, [old_entry])
    record = _record(tmp_path, signature=catalog_entry_signature(old_entry), size_bytes=700)

    view = service._installed_record_to_view(record)
    assert view["update_available"] is False
    assert view["catalog_title"] == "Demo Game"
    assert view["latest_size_bytes"] == 1024

    service.catalog.entries[:] = [_entry(title="Demo Game 2", size_bytes=4096)]
    view = service._installed_record_to_view(record)
    assert view["update_available"] is True
    assert view["catalog_title"] == "Demo Game 2"
    assert view["latest_size_bytes"] == 4096

    # 旧记录没有基线：不误报更新，且视图是只读的（不写 state.json）
    legacy = _record(tmp_path, signature="")
    legacy_view = service._installed_record_to_view(legacy)
    assert legacy_view["update_available"] is False
    assert legacy.catalog_signature == ""

    # 目录里没有该游戏：不报更新
    service.catalog.entries[:] = []
    missing_view = service._installed_record_to_view(record)
    assert missing_view["update_available"] is False
    assert missing_view["catalog_title"] == ""
    assert missing_view["latest_size_bytes"] == 0


def test_installed_view_without_catalog_attribute(tmp_path) -> None:
    """兼容只挂了少量属性的测试桩（无 catalog 时不抛错）。"""
    service = TianyiService.__new__(TianyiService)
    record = _record(tmp_path)
    view = service._installed_record_to_view(record)
    assert view["update_available"] is False
    assert view["catalog_title"] == ""
    assert view["latest_size_bytes"] == 0


# ---------------------------------------------------------------------------
# update_installed_game
# ---------------------------------------------------------------------------


def test_update_installed_game_delegates_and_refreshes_signature(tmp_path, monkeypatch) -> None:
    latest_entry = _entry(size_bytes=2048)
    service = _service(tmp_path, [latest_entry])
    old_signature = catalog_entry_signature(_entry(size_bytes=1024))
    record = _record(tmp_path, signature=old_signature, size_bytes=512)
    service.store.installed_games = [record]
    calls = []

    async def fake_reinstall(game_id: str):
        calls.append(game_id)
        return {
            "game_id": game_id,
            "title": "Demo Game",
            "tasks": [{"task_id": "t-new"}],
            "reused": False,
        }

    monkeypatch.setattr(service, "reinstall_installed_game", fake_reinstall)
    result = asyncio.run(service.update_installed_game("g1"))

    assert calls == ["g1"]
    assert result["game_id"] == "g1"
    assert result["tasks"] == [{"task_id": "t-new"}]
    assert result["reused"] is False
    assert result["has_update"] is False
    assert result["update_available"] is False
    assert result["had_update"] is True
    assert result["catalog_title"] == "Demo Game"
    assert result["size_bytes"] == 512
    assert result["latest_size_bytes"] == 2048
    assert result["catalog_signature"] == catalog_entry_signature(latest_entry)
    assert record.catalog_signature == catalog_entry_signature(latest_entry)
    assert "已开始更新" in result["message"]
    # 指纹刷新落盘
    assert _reload_store(tmp_path).installed_games[0].catalog_signature == catalog_entry_signature(latest_entry)


def test_update_installed_game_accepts_reused_task(tmp_path, monkeypatch) -> None:
    entry = _entry()
    service = _service(tmp_path, [entry])
    record = _record(tmp_path)
    service.store.installed_games = [record]

    async def fake_reinstall(game_id: str):
        return {"game_id": game_id, "tasks": [], "reused": True}

    monkeypatch.setattr(service, "reinstall_installed_game", fake_reinstall)
    result = asyncio.run(service.update_installed_game("g1"))
    assert result["has_update"] is False
    assert record.catalog_signature == catalog_entry_signature(entry)


def test_update_installed_game_keeps_signature_without_task(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path, [_entry()])
    record = _record(tmp_path, signature="stale-signature")
    service.store.installed_games = [record]

    async def fake_reinstall(game_id: str):
        return {"game_id": game_id, "tasks": [], "reused": False}

    monkeypatch.setattr(service, "reinstall_installed_game", fake_reinstall)
    result = asyncio.run(service.update_installed_game("g1"))
    assert result["has_update"] is True
    assert result["update_available"] is True
    assert record.catalog_signature == "stale-signature"
    assert "没有创建更新任务" in result["message"]


def test_update_installed_game_propagates_reinstall_error(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path, [_entry()])
    record = _record(tmp_path, signature="stale-signature")
    service.store.installed_games = [record]

    async def fake_reinstall(game_id: str):
        raise ValueError("目录损坏")

    monkeypatch.setattr(service, "reinstall_installed_game", fake_reinstall)
    with pytest.raises(ValueError):
        asyncio.run(service.update_installed_game("g1"))
    assert record.catalog_signature == "stale-signature"


def test_update_installed_game_missing_record_raises(tmp_path) -> None:
    service = _service(tmp_path, [_entry()])
    with pytest.raises(ValueError):
        asyncio.run(service.update_installed_game("missing"))


# ---------------------------------------------------------------------------
# 安装收尾 / 扫描写入指纹
# ---------------------------------------------------------------------------


def test_finalize_group_install_persists_catalog_signature(tmp_path, monkeypatch) -> None:
    entry = _entry(game_id="g1", title="Demo Game", size_bytes=1024)
    service = _service(tmp_path, [entry])

    async def fake_register(**kwargs):
        return {"ok": False, "message": "test: Steam 不可用"}

    monkeypatch.setattr(service, "_auto_register_task_to_steam", fake_register)

    target_dir = tmp_path / "games" / "Demo Game"
    target_dir.mkdir(parents=True)
    package = tmp_path / "downloads" / "demo.zip"
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_bytes(b"x" * 32)
    lead = TianyiTaskRecord(
        task_id="t1",
        gid="g-1",
        game_id="g1",
        game_title="Demo Game",
        share_code="code",
        share_id="share",
        file_id="file",
        file_name="demo.zip",
        download_dir=str(package.parent),
        local_path=str(package),
        status="complete",
        progress=100.0,
        speed=0,
        openpath="Demo Game",
        file_size=32,
        platform="pc",
        install_status="installing",
    )

    asyncio.run(
        service._finalize_group_install(
            lead=lead, members=[lead], target_dir=str(target_dir)
        )
    )

    assert len(service.store.installed_games) == 1
    stored = service.store.installed_games[0]
    assert stored.game_id == "g1"
    assert stored.catalog_signature == catalog_entry_signature(entry)
    assert _reload_store(tmp_path).installed_games[0].catalog_signature == catalog_entry_signature(entry)


def test_scan_installed_games_persists_catalog_signature(tmp_path, monkeypatch) -> None:
    install_root = tmp_path / "installed"
    game_dir = install_root / "My Game"
    game_dir.mkdir(parents=True)
    (game_dir / "game.bin").write_bytes(b"x")

    entry = _entry(game_id="9001", title="My Game", openpath="My Game/game.bin")
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(install_dir=str(install_root))
    service.plugin = SimpleNamespace(
        downloads_dir=str(tmp_path), server_running=False, server_port=0
    )
    service.plugin_dir = str(tmp_path)
    service.catalog = SimpleNamespace(entries=[entry])
    service._invalidate_panel_cache = lambda **kwargs: None

    monkeypatch.setattr("installed_flow.list_all_shortcuts_sync", lambda: {"rows": []})

    async def fake_shortcut(**kwargs):
        return {"ok": False, "message": "test: Steam 不可用"}

    monkeypatch.setattr("installed_flow.add_or_update_tianyi_shortcut", fake_shortcut)

    result = asyncio.run(service.scan_installed_games())
    assert result["added_count"] == 1
    record = service.store.installed_games[0]
    assert record.game_id == "9001"
    assert record.catalog_signature == catalog_entry_signature(entry)
