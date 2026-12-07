"""新后端能力接入测试：本地导入 / Save Vault / 备份迁移 / 下载队列 /
模拟器健康 / 游玩统计 / 共享配置评分。

覆盖点：
- 新 callable 的签名与 ``{status, message, data}`` 外壳（成功/错误）；
- 路径默认值：本地导入根目录、Save Vault 索引、下载队列文件、备份输出目录；
- 本地导入：扫描 → 导入 → 去重、压缩包跳过、快捷方式失败不阻断；
- 备份：导出 → inspect → 恢复计划 → dry-run 不落盘；未传计划禁止真恢复；
- 模拟器健康：mock ``check_all`` / ``build_repair_plan``，只读、不落盘；
- 游玩统计：空数据返回 0，没有会话历史仍返回安装记录累计；
- 评分：mock ``rate_profile`` 请求体/URL、400/403 可读错误、列表字段透传。

全部使用 ``tmp_path`` + monkeypatch，不联网、不触碰真实 Decky/Steam/用户目录。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from types import SimpleNamespace

import pytest

import community_client
import config
import download_queue
import main
import profile_share_client
import tianyi_service as svc_module
import playtime_flow
import local_import_flow
from tianyi_service import TianyiInstalledGame, TianyiService

SERVER_BASE = "https://catalog.example.com"


# ---------------------------------------------------------------------------
# 公共夹具
# ---------------------------------------------------------------------------


class _FakePlugin:
    def __init__(self, downloads_dir):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59271

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


class _FakeCatalog:
    def __init__(self, entries=()):
        self.entries = list(entries)

    def get_by_game_id(self, game_id):
        for entry in self.entries:
            if str(getattr(entry, "game_id", "")) == str(game_id):
                return entry
        return None


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态目录、下载目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    instance.catalog = _FakeCatalog([])
    # 不让扫描顺带读真实 Steam 目录，保持测试离线、确定。
    monkeypatch.setattr(
        svc_module,
        "list_tianyi_shortcuts_sync",
        lambda: {"ok": False, "rows": [], "by_token": {}, "by_appid": {}},
    )
    monkeypatch.setattr(
        playtime_flow,
        "list_tianyi_shortcuts_sync",
        lambda: {"ok": False, "rows": [], "by_token": {}, "by_appid": {}},
    )
    monkeypatch.setattr(
        local_import_flow,
        "list_tianyi_shortcuts_sync",
        lambda: {"ok": False, "rows": [], "by_token": {}, "by_appid": {}},
    )
    return instance


@pytest.fixture()
def plugin(service):
    instance = main.Plugin()
    instance.tianyi_service = service
    return instance


def _write(path, data=b"x" * 16):
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(path) else None
    with open(path, "wb") as handle:
        handle.write(data if isinstance(data, bytes) else str(data).encode("utf-8"))
    return path


def _real(path) -> str:
    return os.path.realpath(str(path))


def _add_installed(service: TianyiService, **fields) -> TianyiInstalledGame:
    payload = {
        "game_id": "game-1",
        "game_title": "Demo Game",
        "install_path": "",
        "source_path": "",
        "platform": "pc",
        "status": "installed",
    }
    payload.update(fields)
    record = TianyiInstalledGame.from_dict(payload)
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _patch_local_shortcut(monkeypatch, *, available=True, shortcut_ok=True):
    """把本地导入的模拟器探测 / 快捷方式全部打桩，避免真实 Steam 与模拟器。"""

    def fake_emulator_status(platform, plugin_dir=""):
        return {"available": bool(available), "name": str(platform), "message": ""}

    async def fake_ensure_emulator(platform, plugin_dir="", *, allow_download=True):
        return ["/usr/bin/fake-emulator"]

    def fake_create_wrapper(**kwargs):
        wrapper_path = kwargs.get("wrapper_path", "")
        os.makedirs(os.path.dirname(wrapper_path), exist_ok=True)
        with open(wrapper_path, "w", encoding="utf-8") as handle:
            handle.write("#!/usr/bin/env bash\nexec fake\n")
        return wrapper_path

    async def fake_shortcut(**kwargs):
        if not shortcut_ok:
            return {"ok": False, "message": "未找到 Steam 安装目录"}
        return {"ok": True, "appid_unsigned": 987654}

    monkeypatch.setattr(local_import_flow, "emulator_status", fake_emulator_status)
    monkeypatch.setattr(local_import_flow, "ensure_emulator", fake_ensure_emulator)
    monkeypatch.setattr(local_import_flow, "create_launch_wrapper", fake_create_wrapper)
    monkeypatch.setattr(local_import_flow, "add_or_update_tianyi_shortcut", fake_shortcut)


def _seed_rom(tmp_path, name="Pokemon Emerald (USA).gba", relative="roms/gba"):
    return _write(tmp_path / "Downloads" / relative / name)


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名
# ---------------------------------------------------------------------------

_NEW_CALLABLES = (
    "scan_tianyi_local_games",
    "import_tianyi_local_games",
    "create_tianyi_save_vault_snapshot",
    "list_tianyi_save_vault",
    "delete_tianyi_save_vault_snapshot",
    "build_tianyi_save_vault_restore_plan",
    "export_tianyi_backup",
    "inspect_tianyi_backup",
    "build_tianyi_backup_restore_plan",
    "restore_tianyi_backup",
    "get_tianyi_download_queue",
    "get_tianyi_emulator_health",
    "get_tianyi_emulator_repair_plan",
    "get_tianyi_playtime_stats",
    "rate_tianyi_shared_profile",
)

_CALLABLE_METHODS = {
    "scan_tianyi_local_games": "scan_local_games",
    "import_tianyi_local_games": "import_local_games",
    "create_tianyi_save_vault_snapshot": "create_save_vault_snapshot",
    "list_tianyi_save_vault": "list_save_vault",
    "delete_tianyi_save_vault_snapshot": "delete_save_vault_snapshot",
    "build_tianyi_save_vault_restore_plan": "build_save_vault_restore_plan",
    "export_tianyi_backup": "export_backup",
    "inspect_tianyi_backup": "inspect_backup",
    "build_tianyi_backup_restore_plan": "build_backup_restore_plan",
    "restore_tianyi_backup": "restore_backup",
    "get_tianyi_download_queue": "get_download_queue_stats",
    "get_tianyi_emulator_health": "get_emulator_health",
    "get_tianyi_emulator_repair_plan": "get_emulator_repair_plan",
    "get_tianyi_playtime_stats": "get_playtime_stats",
    "rate_tianyi_shared_profile": "rate_shared_game_profile",
}


def test_new_callables_exist_as_coroutines():
    for name in _NEW_CALLABLES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_new_callable_signatures_and_safe_defaults():
    assert list(inspect.signature(main.Plugin.scan_tianyi_local_games).parameters) == [
        "self",
        "payload",
        "roots",
        "max_depth",
    ]
    assert list(inspect.signature(main.Plugin.import_tianyi_local_games).parameters) == [
        "self",
        "payload",
        "items",
    ]
    assert list(inspect.signature(main.Plugin.restore_tianyi_backup).parameters) == [
        "self",
        "payload",
        "zip_path",
        "target_state_dir",
        "plan",
        "dry_run",
    ]
    restore_params = inspect.signature(main.Plugin.restore_tianyi_backup).parameters
    assert restore_params["dry_run"].default is True  # 默认只做 dry-run，绝不自动恢复
    assert list(inspect.signature(main.Plugin.rate_tianyi_shared_profile).parameters) == [
        "self",
        "payload",
        "profile_id",
        "rating",
    ]
    assert list(inspect.signature(main.Plugin.get_tianyi_playtime_stats).parameters) == [
        "self",
        "payload",
        "period",
        "now",
    ]


def test_callable_success_and_error_outer_shape(plugin, service, monkeypatch):
    """所有新 callable 成功/失败外壳都固定包含 {status, message, data}。"""
    async def ok(*args, **kwargs):
        return {"message": "ok-data", "value": 1}

    async def boom(*args, **kwargs):
        raise ValueError("boom-readable")

    for callable_name, method_name in _CALLABLE_METHODS.items():
        monkeypatch.setattr(service, method_name, ok)
        response = asyncio.run(getattr(plugin, callable_name)(payload={}))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        assert response["message"] == "ok-data", callable_name
        assert response["data"] == {"message": "ok-data", "value": 1}, callable_name

    monkeypatch.setattr(service, "scan_local_games", boom)
    response = asyncio.run(plugin.scan_tianyi_local_games(payload={}))
    assert response == {"status": "error", "message": "boom-readable", "data": {}}


def test_callable_payload_parsing_booleans_and_lists(plugin, service, monkeypatch):
    """payload 中的 bool 字符串 / 列表 / 数字字段要正确归一化后传给 service。"""
    captured: dict = {}

    async def fake_scan(roots=None, max_depth=6):
        captured["scan"] = (roots, max_depth)
        return {"items": [], "totals": {}, "errors": [], "truncated": False}

    async def fake_import(items=None):
        captured["import"] = items
        return {"imported": 0, "items": [], "errors": [], "skipped": [], "total": 0}

    async def fake_export(zip_path="", include_cloud_index=True, include_covers=False):
        captured["export"] = (zip_path, include_cloud_index, include_covers)
        return {"zip_path": "", "message": ""}

    async def fake_restore(zip_path="", target_state_dir="", plan=None, dry_run=True):
        captured["restore"] = (zip_path, target_state_dir, plan, dry_run)
        return {"dry_run": bool(dry_run), "executed": not bool(dry_run), "message": ""}

    async def fake_rate(profile_id="", rating=0):
        captured["rate"] = (profile_id, rating)
        return {"profile_id": profile_id, "rating": rating, "message": ""}

    monkeypatch.setattr(service, "scan_local_games", fake_scan)
    monkeypatch.setattr(service, "import_local_games", fake_import)
    monkeypatch.setattr(service, "export_backup", fake_export)
    monkeypatch.setattr(service, "restore_backup", fake_restore)
    monkeypatch.setattr(service, "rate_shared_game_profile", fake_rate)

    asyncio.run(
        plugin.scan_tianyi_local_games(
            payload={"roots": ["/tmp/a", "/tmp/b"], "max_depth": 3}
        )
    )
    assert captured["scan"] == (["/tmp/a", "/tmp/b"], 3)

    items = [{"path": "/tmp/a.gba", "platform": "gba"}]
    asyncio.run(plugin.import_tianyi_local_games(payload={"items": items}))
    assert captured["import"] == items

    asyncio.run(
        plugin.export_tianyi_backup(
            payload={"zip_path": "/tmp/out.zip", "include_cloud_index": "false", "include_covers": "true"}
        )
    )
    assert captured["export"] == ("/tmp/out.zip", False, True)

    asyncio.run(plugin.restore_tianyi_backup(payload={"dry_run": "false"}))
    assert captured["restore"][3] is False
    asyncio.run(plugin.restore_tianyi_backup(payload={}))
    assert captured["restore"][3] is True

    asyncio.run(
        plugin.rate_tianyi_shared_profile(payload={"profile_id": "p1", "rating": 4})
    )
    assert captured["rate"] == ("p1", 4)


# ---------------------------------------------------------------------------
# 2) 本地导入
# ---------------------------------------------------------------------------


def test_scan_local_games_default_roots_and_dedupe(service, tmp_path):
    rom = _seed_rom(tmp_path)

    plan = asyncio.run(service.scan_local_games())
    downloads = os.path.abspath(str(tmp_path / "Downloads"))
    install_dir = os.path.abspath(str(tmp_path / "Downloads" / "installed"))
    assert plan["roots"] == [downloads, install_dir]
    assert plan["max_depth"] == 6
    assert isinstance(plan["items"], list) and isinstance(plan["totals"], dict)
    assert plan["totals"]["importable"] >= 1
    assert any(str(item["path"]) == _real(rom) for item in plan["items"])
    assert "扫描完成" in plan["message"]

    # 下载目录与安装目录相同时只保留一个根目录。
    service.store.settings.install_dir = str(tmp_path / "Downloads")
    deduped = asyncio.run(service.scan_local_games())
    assert deduped["roots"] == [downloads]

    # 显式 roots：去重且接受 Path。
    explicit = asyncio.run(
        service.scan_local_games([str(tmp_path / "Downloads"), tmp_path / "Downloads"])
    )
    assert explicit["roots"] == [downloads]


def test_import_local_games_dedup_and_archive_planned(service, monkeypatch, tmp_path):
    rom = _seed_rom(tmp_path)
    archive = _write(tmp_path / "Downloads" / "roms" / "gba" / "Pack.zip")
    _patch_local_shortcut(monkeypatch)

    plan = asyncio.run(service.scan_local_games())
    result = asyncio.run(service.import_local_games(plan))

    # 直接 ROM 与压缩包都按 plan_to_install_records 转记录：
    # ROM -> installed（可直接游玩），压缩包 -> planned（等安装层解压）。
    assert result["imported"] == 2
    assert result["total"] >= 2
    assert result["skipped"] == []
    assert {item["reason"] for item in result["errors"]} == {"archive_requires_extract"}

    assert len(service.store.installed_games) == 2
    by_source = {
        _real(record.source_path): record for record in service.store.installed_games
    }
    rom_record = by_source[_real(rom)]
    assert rom_record.status == "installed"
    assert rom_record.install_path == ""  # 不复制文件，保留原始路径
    assert rom_record.rom_path == _real(rom)
    assert rom_record.source_path == _real(rom)
    assert rom_record.steam_app_id == 987654
    assert rom_record.launcher_path.endswith(".sh")
    assert os.path.isfile(rom_record.launcher_path)

    archive_record = by_source[_real(archive)]
    assert archive_record.status == "planned"
    assert archive_record.install_path == ""
    assert archive_record.rom_path == ""
    assert archive_record.launcher_path == ""

    # 已落盘
    with open(service.store.state_file, "r", encoding="utf-8") as handle:
        saved = json.load(handle)
    assert len(saved["installed_games"]) == 2

    # 重复导入：不再写入，按 game_id / 原路径去重。
    again = asyncio.run(service.import_local_games(plan))
    assert again["imported"] == 0
    again_reasons = {item["reason"] for item in again["skipped"]}
    assert again_reasons & {"duplicate_game_id", "duplicate_path"}
    assert len(service.store.installed_games) == 2

    # 显式传单条条目（非计划 dict）也能导入：换个路径。
    other = _write(tmp_path / "Downloads" / "roms" / "gba" / "Another.gba")
    single = asyncio.run(
        service.import_local_games(
            [{"path": other, "title": "Another", "platform": "gba", "supported": True}]
        )
    )
    assert single["imported"] == 1
    assert len(single["items"]) == 1


def test_import_local_games_shortcut_failure_does_not_block(service, monkeypatch, tmp_path):
    _seed_rom(tmp_path)
    _patch_local_shortcut(monkeypatch, available=False)

    plan = asyncio.run(service.scan_local_games())
    result = asyncio.run(service.import_local_games(plan))

    assert result["imported"] == 1  # 快捷方式失败不阻断导入
    assert result["errors"]
    assert result["errors"][0]["reason"] == "emulator_missing"
    assert "安装模拟器" in result["errors"][0]["message"]
    assert len(service.store.installed_games) == 1
    assert service.store.installed_games[0].launcher_path == ""


def test_import_local_games_missing_source_and_unsupported(service, tmp_path):
    items = [
        {
            "path": str(tmp_path / "missing" / "Gone.gba"),
            "title": "Gone",
            "platform": "gba",
            "supported": True,
        },
        {
            "path": str(tmp_path / "wii.rvz"),
            "title": "Wii",
            "platform": "",
            "supported": False,
        },
    ]
    result = asyncio.run(service.import_local_games(items))
    assert result["imported"] == 0
    assert {item["reason"] for item in result["errors"]} == {"source_missing"}
    assert {item["reason"] for item in result["skipped"]} == {"unsupported_platform"}
    assert service.store.installed_games == []

    with pytest.raises(ValueError):
        asyncio.run(service.import_local_games([]))
    with pytest.raises(ValueError):
        asyncio.run(service.import_local_games(None))


# ---------------------------------------------------------------------------
# 3) Save Vault
# ---------------------------------------------------------------------------


def test_save_vault_lifecycle_and_default_index_path(service, monkeypatch, tmp_path):
    saves_dir = tmp_path / "GameInstall" / "saves"
    _write(saves_dir / "slot1.sav", b"save-1")
    _write(saves_dir / "slot2.sav", b"save-2")
    _add_installed(
        service,
        game_id="pc-1",
        game_title="PC Game",
        install_path=str(tmp_path / "GameInstall"),
        source_path=str(tmp_path / "GameInstall"),
    )

    async def _no_cloud_candidates():
        return [], {"candidate_total": 0}

    monkeypatch.setattr(service, "_collect_cloud_save_candidates", _no_cloud_candidates)

    # 默认索引路径：<DECKY_SEND_DIR>/save_vault/save_vault.json
    root = os.path.join(config.DECKY_SEND_DIR, "save_vault")
    assert service._save_vault_root() == root

    data = asyncio.run(service.create_save_vault_snapshot("pc-1", reason="manual"))
    assert data["file_count"] == 2
    assert data["snapshot_id"]
    assert len(data["snapshot"]["files"]) == 2
    assert all(item["sha256"] for item in data["snapshot"]["files"])
    assert os.path.isfile(os.path.join(root, "save_vault.json"))
    assert "不复制" in data["message"]

    listing = asyncio.run(service.list_save_vault("pc-1"))
    assert listing["total"] == 1
    assert listing["items"][0]["file_count"] == 2
    assert listing["items"][0]["reason"] == "manual"

    all_listing = asyncio.run(service.list_save_vault())
    assert all_listing["total"] == 1
    assert all_listing["items"][0]["game_id"] == "pc-1"

    plan = asyncio.run(
        service.build_save_vault_restore_plan("pc-1", data["snapshot_id"])
    )
    assert plan["dry_run"] is True
    assert plan["file_count"] == 2
    assert _real(plan["target_root"]) == _real(saves_dir)
    assert plan["valid"] is True
    assert "不会写入" in plan["message"]

    deleted = asyncio.run(
        service.delete_save_vault_snapshot("pc-1", data["snapshot_id"])
    )
    assert deleted["deleted"] is True
    assert asyncio.run(service.list_save_vault("pc-1"))["total"] == 0
    assert asyncio.run(service.delete_save_vault_snapshot("pc-1", "missing"))["deleted"] is False

    with pytest.raises(ValueError):
        asyncio.run(service.create_save_vault_snapshot(""))
    with pytest.raises(ValueError):
        asyncio.run(service.create_save_vault_snapshot("unknown-game"))


def test_save_vault_empty_snapshot_is_explicit(service, monkeypatch, tmp_path):
    install_dir = tmp_path / "EmptyInstall"
    install_dir.mkdir(parents=True)
    _add_installed(
        service,
        game_id="pc-empty",
        game_title="Empty Game",
        install_path=str(install_dir),
        source_path=str(install_dir),
    )

    async def _no_cloud_candidates():
        return [], {"candidate_total": 0}

    monkeypatch.setattr(service, "_collect_cloud_save_candidates", _no_cloud_candidates)

    data = asyncio.run(service.create_save_vault_snapshot("pc-empty"))
    assert data["file_count"] == 0
    assert data["snapshot_id"]
    assert "空快照" in data["message"]
    assert data["snapshot"]["manifest"]["note"] == "no_save_files"
    assert asyncio.run(service.list_save_vault("pc-empty"))["total"] == 1


# ---------------------------------------------------------------------------
# 4) 备份 / 迁移
# ---------------------------------------------------------------------------


def test_backup_export_inspect_plan_and_dry_run(service, plugin, tmp_path):
    state_dir = tmp_path / "state"
    _write(state_dir / "library_prefs.json", json.dumps({"favorites": ["g1"]}))

    export = asyncio.run(service.export_backup())
    zip_path = export["zip_path"]
    assert os.path.isfile(zip_path)
    assert os.path.basename(zip_path).startswith("freedeckcy-backup-")
    assert os.path.dirname(_real(zip_path)) == _real(tmp_path / "Downloads")
    assert export["file_count"] >= 1
    assert "不含登录凭据" in export["message"]

    info = asyncio.run(service.inspect_backup(zip_path))
    assert info["ok"] is True
    assert info["bundle_version"] == 1
    rel_paths = {item["rel_path"] for item in info["files"]}
    assert "library_prefs.json" in rel_paths
    assert info["message"] == "备份包读取成功"

    target_dir = tmp_path / "restore-target"
    plan = asyncio.run(service.build_backup_restore_plan(zip_path, str(target_dir)))
    assert plan["file_count"] >= 1
    assert plan["new_files"] >= 1
    assert plan["target_state_dir"] == os.path.abspath(str(target_dir))
    assert "不会自动写入" in plan["message"]

    dry = asyncio.run(
        service.restore_backup(zip_path, str(target_dir), plan=plan, dry_run=True)
    )
    assert dry["dry_run"] is True
    assert dry["executed"] is False
    assert dry["would_write_bytes"] >= 1
    assert not target_dir.exists()  # dry-run 不创建目标目录

    # callable 默认 dry_run=True；没有计划时不写盘。
    response = asyncio.run(
        plugin.restore_tianyi_backup(
            payload={"zip_path": zip_path, "target_state_dir": str(target_dir)}
        )
    )
    assert response["status"] == "success"
    assert response["data"]["dry_run"] is True
    assert response["data"]["executed"] is False
    assert not target_dir.exists()

    # 显式 dry_run=false 但没有恢复计划：拒绝执行。
    blocked = asyncio.run(
        plugin.restore_tianyi_backup(
            payload={
                "zip_path": zip_path,
                "target_state_dir": str(target_dir),
                "dry_run": False,
            }
        )
    )
    assert blocked["status"] == "error"
    assert "恢复计划" in blocked["message"]
    assert not target_dir.exists()

    # 显式 false + 计划：真正落盘。
    executed = asyncio.run(
        plugin.restore_tianyi_backup(
            payload={
                "zip_path": zip_path,
                "target_state_dir": str(target_dir),
                "plan": plan,
                "dry_run": False,
            }
        )
    )
    assert executed["status"] == "success"
    assert executed["data"]["executed"] is True
    assert (target_dir / "library_prefs.json").is_file()


def test_backup_invalid_input_readable_errors(service):
    with pytest.raises(ValueError):
        asyncio.run(service.inspect_backup(""))
    with pytest.raises(ValueError):
        asyncio.run(service.inspect_backup("/tmp/definitely-not-a-backup.zip"))
    with pytest.raises(ValueError):
        asyncio.run(service.build_backup_restore_plan("", "/tmp/target"))
    with pytest.raises(ValueError):
        asyncio.run(service.restore_backup("", "/tmp/target"))
    with pytest.raises(ValueError):
        asyncio.run(service.build_backup_restore_plan("/tmp/x.zip", "/tmp/target", path_map="bad"))


# ---------------------------------------------------------------------------
# 5) 模拟器健康（mock 探测）
# ---------------------------------------------------------------------------


def _fake_health_report():
    return {
        "ok": False,
        "items": [
            {
                "platform": "gba",
                "emulator": "mGBA",
                "installed": True,
                "ok": False,
                "issues": [
                    {
                        "code": "bios_missing",
                        "severity": "warning",
                        "message": "缺少 BIOS",
                        "fix": "放入 BIOS 文件",
                    }
                ],
            }
        ],
        "totals": {
            "total": 1,
            "ok": 0,
            "needs_repair": 1,
            "installed": 1,
            "missing": 0,
            "issues": 1,
            "errors": 0,
            "warnings": 1,
            "infos": 0,
        },
    }


def _fake_repair_plan():
    return {
        "platform": "gba",
        "emulator": "mGBA",
        "safe": True,
        "ok": False,
        "actions": [{"type": "open_directory", "safe": True}],
        "manual_steps": ["把 BIOS 放到指定目录"],
        "requires_user_files": True,
        "summary": "发现 1 项检查结果",
    }


def test_emulator_health_and_repair_plan_mocked(service, plugin, monkeypatch):
    calls: list = []
    fake_report = _fake_health_report()

    def fake_check_all(platforms=None):
        calls.append(platforms)
        return fake_report

    def fake_build_repair_plan(report):
        calls.append(("repair", report))
        return _fake_repair_plan()

    monkeypatch.setattr(svc_module.emulator_health, "check_all", fake_check_all)
    monkeypatch.setattr(
        svc_module.emulator_health, "build_repair_plan", fake_build_repair_plan
    )

    data = asyncio.run(service.get_emulator_health(["gba"]))
    assert calls[-1] == ["gba"]
    assert data["totals"]["needs_repair"] == 1
    assert data["items"][0]["platform"] == "gba"
    assert "只读探测" in data["message"]

    plan = asyncio.run(service.get_emulator_repair_plan("gba"))
    assert plan["platform"] == "gba"
    assert plan["safe"] is True
    assert plan["actions"] == [{"type": "open_directory", "safe": True}]
    assert plan["platforms"] == ["gba"]
    assert "不会自动执行" in plan["message"]

    # callable 透传 payload 的 platforms 字段并保持外壳形状。
    response = asyncio.run(plugin.get_tianyi_emulator_health(payload={"platforms": ["pc"]}))
    assert response["status"] == "success"
    assert calls[-1] == ["pc"]
    assert response["data"]["totals"]["total"] == 1

    repair_response = asyncio.run(
        plugin.get_tianyi_emulator_repair_plan(payload={"platform": "gba"})
    )
    assert repair_response["status"] == "success"
    assert repair_response["data"]["platform"] == "gba"

    # 探测失败安全降级：仍返回 success + 可读错误，不抛网络/系统细节。
    def broken_check_all(platforms=None):
        raise OSError("probe crashed")

    monkeypatch.setattr(svc_module.emulator_health, "check_all", broken_check_all)
    degraded = asyncio.run(plugin.get_tianyi_emulator_health(payload={}))
    assert degraded["status"] == "success"
    assert degraded["data"]["ok"] is False
    assert "probe crashed" in degraded["data"]["message"]


# ---------------------------------------------------------------------------
# 6) 游玩统计
# ---------------------------------------------------------------------------


def test_playtime_stats_empty_data_returns_zeros(service):
    now = 1_780_000_000
    data = asyncio.run(service.get_playtime_stats("week", now=now))
    assert data["period"] == "week"
    assert data["totals"]["playtime_seconds"] == 0
    assert data["totals"]["games"] == 0
    assert data["period_seconds"] == 0
    assert data["period_sessions"] == 0
    assert data["sessions_available"] is False
    assert data["report"]["total_seconds"] == 0
    assert "还没有已安装游戏记录" in data["message"]

    with pytest.raises(ValueError):
        asyncio.run(service.get_playtime_stats("day", now=now))
    with pytest.raises(ValueError):
        asyncio.run(service.get_playtime_stats("week", now="not-a-time"))


def test_playtime_stats_uses_records_cumulative_without_sessions(service, plugin):
    now = 1_780_000_000
    _add_installed(
        service,
        game_id="g1",
        game_title="Game One",
        platform="gba",
        playtime_seconds=3600,
        playtime_sessions=2,
        playtime_last_played_at=now - 100,
    )
    _add_installed(service, game_id="g2", game_title="Game Two", platform="pc")

    data = asyncio.run(service.get_playtime_stats("all", now=now))
    assert data["totals"]["playtime_seconds"] == 3600
    assert data["totals"]["sessions"] == 2
    assert data["totals"]["games"] == 2
    assert data["totals"]["played_games"] == 1
    assert data["sessions_available"] is False
    assert "累计" in data["message"]
    assert data["period_seconds"] == 3600

    week = asyncio.run(service.get_playtime_stats("week", now=now))
    assert week["totals"]["playtime_seconds"] == 3600  # records 累计始终返回
    assert week["report"]["period"] == "week"

    response = asyncio.run(
        plugin.get_tianyi_playtime_stats(payload={"period": "month", "now": now})
    )
    assert response["status"] == "success"
    assert response["data"]["period"] == "month"
    assert response["data"]["totals"]["playtime_seconds"] == 3600

    error = asyncio.run(plugin.get_tianyi_playtime_stats(payload={"period": "year"}))
    assert error["status"] == "error"
    assert "week / month / all" in error["message"]


# ---------------------------------------------------------------------------
# 7) 共享配置评分
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status: int = 200, payload=None, error=None):
        self.status = status
        self._payload = payload
        self._error = error

    async def json(self, content_type=None):
        if self._error is not None:
            raise self._error
        return self._payload


class _FakeRequest:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    def __init__(self, fake_aiohttp, **kwargs):
        self._fake = fake_aiohttp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def request(self, method, url, *, params=None, json=None):
        self._fake.calls.append(
            {"method": method, "url": url, "params": params, "json": json}
        )
        if isinstance(self._fake.response, Exception):
            raise self._fake.response
        return _FakeRequest(self._fake.response)


class _FakeAiohttp:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.session_kwargs = []

    def ClientTimeout(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def TCPConnector(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def ClientSession(self, **kwargs):
        self.session_kwargs.append(kwargs)
        return _FakeSession(self, **kwargs)


def _install_fake_aiohttp(monkeypatch, response) -> _FakeAiohttp:
    fake = _FakeAiohttp(response)
    monkeypatch.setattr(profile_share_client, "aiohttp", fake)
    monkeypatch.setattr(profile_share_client, "build_tls_context", lambda: "test-ssl")
    return fake


def test_rate_profile_client_request_body_and_url(monkeypatch):
    fake = _install_fake_aiohttp(
        monkeypatch,
        _FakeResponse(
            payload={
                "ok": True,
                "rating_avg": 4.5,
                "rating_count": 2,
                "my_rating": 5,
                "message": "评分成功",
            }
        ),
    )
    result = asyncio.run(
        profile_share_client.rate_profile(
            "p 1",
            "dev-1",
            5,
            base_url="https://catalog.example.com/catalog.csv",
        )
    )
    assert result["ok"] is True
    assert result["rating_avg"] == 4.5
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{SERVER_BASE}/api/profiles/p%201/rate"
    assert call["json"] == {"device_id": "dev-1", "rating": 5}
    assert call["params"] is None

    # 非法评分：本地校验失败，不发请求。
    fake_invalid = _install_fake_aiohttp(monkeypatch, _FakeResponse(payload={"ok": True}))
    for bad in (0, 6, -1, 4.5, "x", True, None):
        with pytest.raises(profile_share_client.ProfileShareError):
            asyncio.run(profile_share_client.rate_profile("p1", "dev-1", bad))
    assert fake_invalid.calls == []

    # 缺参数直接返回 None。
    assert (
        asyncio.run(profile_share_client.rate_profile("", "dev-1", 5))
        is None
    )
    assert (
        asyncio.run(
            profile_share_client.rate_profile("p1", "", 5, base_url="https://x.example")
        )
        is None
    )


def test_rate_profile_client_400_and_403_are_readable(monkeypatch):
    _install_fake_aiohttp(
        monkeypatch,
        _FakeResponse(status=400, payload={"ok": False, "message": "评分过于频繁"}),
    )
    with pytest.raises(profile_share_client.ProfileShareError) as excinfo:
        asyncio.run(
            profile_share_client.rate_profile(
                "p1", "dev-1", 4, base_url="https://catalog.example.com/catalog.csv"
            )
        )
    assert excinfo.value.status == 400
    assert excinfo.value.message == "评分过于频繁"
    assert "评分过于频繁" in str(excinfo.value)

    _install_fake_aiohttp(
        monkeypatch,
        _FakeResponse(status=403, payload={"ok": False, "message": "该设备已被限制发言"}),
    )
    with pytest.raises(community_client.CommunityBannedError) as banned:
        asyncio.run(
            profile_share_client.rate_profile(
                "p1", "dev-1", 4, base_url="https://catalog.example.com/catalog.csv"
            )
        )
    assert banned.value.status == 403
    assert "限制发言" in str(banned.value)

    # 网络失败：返回 None，不抛异常。
    _install_fake_aiohttp(monkeypatch, OSError("network down"))
    assert (
        asyncio.run(
            profile_share_client.rate_profile(
                "p1", "dev-1", 4, base_url="https://catalog.example.com/catalog.csv"
            )
        )
        is None
    )


def test_rate_shared_game_profile_service_and_callable(service, plugin, monkeypatch):
    async def fake_context():
        return ("https://catalog.example.com", "dev-1")

    monkeypatch.setattr(service, "profile_share_context", fake_context)
    captured: dict = {}

    async def fake_rate(profile_id, device_id, rating, base_url=""):
        captured.update(
            profile_id=profile_id, device_id=device_id, rating=rating, base_url=base_url
        )
        return {
            "ok": True,
            "rating_avg": 4.67,
            "rating_count": 5,
            "my_rating": rating,
            "message": "评分成功",
        }

    monkeypatch.setattr(svc_module.profile_share_client, "rate_profile", fake_rate)

    data = asyncio.run(service.rate_shared_game_profile("p1", 4))
    assert captured == {
        "profile_id": "p1",
        "device_id": "dev-1",
        "rating": 4,
        "base_url": "https://catalog.example.com",
    }
    assert data["rating"] == 4
    assert data["rating_avg"] == 4.67
    assert data["rating_count"] == 5
    assert data["my_rating"] == 4
    assert data["message"] == "评分成功"

    response = asyncio.run(
        plugin.rate_tianyi_shared_profile(payload={"profile_id": "p1", "rating": 5})
    )
    assert response["status"] == "success"
    assert response["data"]["rating"] == 5

    # 403 封禁：callable 返回可读错误。
    async def banned_rate(profile_id, device_id, rating, base_url=""):
        raise community_client.CommunityBannedError("该设备已被限制发言")

    monkeypatch.setattr(svc_module.profile_share_client, "rate_profile", banned_rate)
    banned = asyncio.run(
        plugin.rate_tianyi_shared_profile(payload={"profile_id": "p1", "rating": 3})
    )
    assert banned["status"] == "error"
    assert "限制发言" in banned["message"]

    # 非法评分在服务层拦截。
    invalid = asyncio.run(
        plugin.rate_tianyi_shared_profile(payload={"profile_id": "p1", "rating": 9})
    )
    assert invalid["status"] == "error"
    assert "1-5" in invalid["message"]

    with pytest.raises(ValueError):
        asyncio.run(service.rate_shared_game_profile("", 5))
    with pytest.raises(ValueError):
        asyncio.run(service.rate_shared_game_profile("p1", True))
    with pytest.raises(ValueError):
        asyncio.run(service.rate_shared_game_profile("p1", 4.5))


def test_list_shared_profiles_passes_rating_fields_through(service, plugin, monkeypatch):
    async def fake_context():
        return ("https://catalog.example.com", "dev-1")

    monkeypatch.setattr(service, "profile_share_context", fake_context)

    async def fake_fetch(game_id, base_url="", platform=""):
        return {
            "ok": True,
            "total": 1,
            "items": [
                {
                    "id": "p1",
                    "game_id": "g1",
                    "platform": "pc",
                    "author": "玩家",
                    "launch_args": "--windowed",
                    "emulator_args": "",
                    "env": {},
                    "proton_tool": "none",
                    "notes": "备注",
                    "updated_at": 100,
                    "downloads": 3,
                    "rating_avg": 4.26,
                    "rating_count": 17,
                    "my_rating": 4,
                    "compat_tags": ["steamdeck", "proton"],
                    "tested_app_version": "v1.2.3",
                }
            ],
        }

    monkeypatch.setattr(
        svc_module.profile_share_client, "fetch_game_profiles", fake_fetch
    )
    data = asyncio.run(service.list_shared_game_profiles("g1"))
    item = data["items"][0]
    assert item["rating_avg"] == 4.26
    assert item["rating_count"] == 17
    assert item["my_rating"] == 4
    assert item["compat_tags"] == ["steamdeck", "proton"]
    assert item["tested_app_version"] == "v1.2.3"

    # callable 列表数据同样保留评分字段。
    response = asyncio.run(plugin.list_tianyi_shared_profiles(payload={"game_id": "g1"}))
    assert response["status"] == "success"
    assert response["data"]["items"][0]["rating_avg"] == 4.26
    assert response["data"]["items"][0]["compat_tags"] == ["steamdeck", "proton"]

    # 服务端未返回评分字段时给出稳定默认值（前端不用判空）。
    async def fake_fetch_defaults(game_id, base_url="", platform=""):
        return {"ok": True, "total": 1, "items": [{"id": "p2", "game_id": "g1"}]}

    monkeypatch.setattr(
        svc_module.profile_share_client, "fetch_game_profiles", fake_fetch_defaults
    )
    default_item = asyncio.run(service.list_shared_game_profiles("g1"))["items"][0]
    assert default_item["rating_avg"] == 0.0
    assert default_item["rating_count"] == 0
    assert default_item["my_rating"] == 0
    assert default_item["compat_tags"] == []
    assert default_item["tested_app_version"] == ""


# ---------------------------------------------------------------------------
# 8) 下载队列（只读）
# ---------------------------------------------------------------------------


def test_download_queue_default_path_stats_and_filters(service, plugin):
    default_path = os.path.join(os.path.abspath(config.DECKY_SEND_DIR), "download_queue.json")
    assert service._download_queue_state_path() == default_path

    missing = asyncio.run(service.get_download_queue_stats())
    assert missing["available"] is False
    assert missing["state_path"] == default_path
    assert missing["total"] == 0
    assert missing["items"] == []
    assert set(missing["stats"]["by_status"]) == set(download_queue.ALL_STATUSES)
    assert "不存在" in missing["message"]

    queue = download_queue.DownloadQueue(default_path)
    queue.enqueue(
        game_id="g1",
        title="Game One",
        provider="tianyi",
        source_url="https://cloud.189.cn/t/abc",
    )
    queue.enqueue(
        game_id="g2",
        title="Game Two",
        provider="tianyi",
        source_url="https://cloud.189.cn/t/def",
    )
    queue.mark_complete(queue.list()[0]["id"])

    data = asyncio.run(service.get_download_queue_stats())
    assert data["available"] is True
    assert data["total"] == 2
    assert data["stats"]["total"] == 2
    assert data["stats"]["by_status"]["complete"] == 1
    assert data["stats"]["by_status"]["queued"] == 1
    assert "只读接入" in data["message"]

    queued_only = asyncio.run(service.get_download_queue_stats(status="queued"))
    assert queued_only["total"] == 1
    assert queued_only["items"][0]["game_id"] == "g2"

    response = asyncio.run(
        plugin.get_tianyi_download_queue(payload={"status": "complete"})
    )
    assert response["status"] == "success"
    assert response["data"]["total"] == 1
    assert response["data"]["items"][0]["game_id"] == "g1"


# ---------------------------------------------------------------------------
# 9) 路径默认值汇总
# ---------------------------------------------------------------------------


def test_default_paths_are_under_state_and_download_dirs(service):
    state_root = os.path.dirname(os.path.dirname(os.path.abspath(service.store.state_file)))
    assert service._save_vault_root() == os.path.join(state_root, "save_vault")
    assert service._download_queue_state_path() == os.path.join(
        state_root, "download_queue.json"
    )
    default_zip = service._default_backup_output_path()
    assert os.path.dirname(_real(default_zip)) == _real(service.store.settings.download_dir)
    assert os.path.basename(default_zip).startswith("freedeckcy-backup-")
    assert os.path.isdir(os.path.join(service.store.settings.install_dir))
