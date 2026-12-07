"""加载器生命周期后端接线集成测试。

覆盖（全部离线、tmp_path、monkeypatch，不联网、不触碰真实 Decky/Steam/用户目录）：

- 6 个新 callable：存在性 / 协程 / 参数签名 / payload 解析（bool/字符串）/
  ``{status,message,data}`` 外壳 / service 未初始化与异常错误外壳；
- service 层：先校验已安装游戏（未安装给可读错误）；参数为空 / 未知 loader_kind /
  不支持原生启停时的可读错误；
- 真实 ``mod_loader`` core（临时 game_root，只做本地文件操作）：
  - ``.freedeckcy-loader-backup`` 备份列表（空 / 手动构造的备份）与恢复；
  - 原生 Mod 扫描（文件 / 目录 / 禁用状态）；
  - 原生 Mod 启停（BepInEx ``.dll`` ↔ ``.dll.disabled``）、越界路径拒绝；
  - 卸载加载器（默认保留 Mod，remove_mods=True 一并删除）；
  - 打开加载器原生 Mod 目录（只 mock ``_launch_external``，不真的拉起文件管理器）。
"""

from __future__ import annotations

import asyncio
import inspect
import os
from datetime import datetime
from pathlib import Path

import pytest

import config
import main
import mod_loader as mod_loader_module
import tianyi_service as svc_module
import mod_install_flow
from tianyi_service import TianyiInstalledGame, TianyiService


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


class _FakePlugin:
    """只提供 TianyiService 初始化所需的插件属性。"""

    def __init__(self, downloads_dir: Path):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59273

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


class _RecordingService:
    """记录 callable 调用的 service 方法与参数。"""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"message": "ok", "method": name}

        return _invoke


class _FailingService:
    """所有 service 方法都抛 ValueError，用来验证错误外壳。"""

    def __init__(self, message: str = "boom"):
        self.message = message

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            raise ValueError(self.message)

        return _invoke


def _write(path, data) -> Path:
    """写文件（自动建父目录），返回 Path。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(str(data), encoding="utf-8")
    return target


def _real(path) -> str:
    return os.path.realpath(str(path))


def _add_installed(
    service: TianyiService,
    install_path,
    *,
    game_id: str = "game-1",
    title: str = "Demo Game",
    steam_app_id: int = 0,
) -> TianyiInstalledGame:
    """写入一条已安装记录（install_path 需要真实存在）。"""
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": title,
            "install_path": str(install_path),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
            "steam_app_id": steam_app_id,
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _make_unity_game(game_root: Path) -> None:
    """标记成 Unity 游戏，让 detect_loader 推荐 BepInEx。"""
    _write(game_root / "UnityPlayer.dll", b"MZ")
    _write(game_root / "Demo_Data" / "Managed" / "Assembly-CSharp.dll", b"MZ")


def _seed_bepinex(game_root: Path, *, version: str = "5.4.23.2", dll: bytes = b"OLD") -> None:
    """在游戏目录里预置一份旧版 BepInEx（安装后会被备份）。"""
    _write(game_root / "BepInEx" / "core" / "BepInEx.dll", dll)
    _write(game_root / "BepInEx" / "version.txt", version)


def _loader_pack(tmp_path: Path, version: str = "6.0.0", dll: bytes = b"NEW") -> Path:
    """构造一个可安装的 BepInEx 源目录。"""
    root = tmp_path / "BepInExPack"
    _write(root / "BepInEx" / "core" / "BepInEx.dll", dll)
    _write(root / "BepInEx" / "version.txt", version)
    return root


def _install_loader(plugin, game_id: str, source: Path) -> dict:
    """通过 callable 安装加载器，断言成功并返回 data。"""
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": game_id,
                "loader_kind": "beplinex",
                "source_path": str(source),
            }
        )
    )
    assert response["status"] == "success", response
    return response["data"]


def _make_loader_backup(game_root: Path, backup_id: str, files: dict) -> Path:
    """手动构造 ``.freedeckcy-loader-backup/<backup_id>/<rel>`` 备份目录。

    与 ``install_loader`` 的备份布局一致：备份目录内的相对路径就是游戏目录内
    被覆盖文件的相对路径。
    """
    root = game_root / ".freedeckcy-loader-backup" / backup_id
    for relative, data in files.items():
        _write(root.joinpath(*relative.split("/")), data)
    return root


def _backup_item_id(item) -> str:
    """备份条目的 id（契约字段 ``id``；兼容旧命名 ``backup_id``）。"""
    return str(item.get("id") or item.get("backup_id") or "")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态/下载目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    return instance


@pytest.fixture()
def plugin(service):
    instance = main.Plugin()
    instance.tianyi_service = service
    return instance


@pytest.fixture()
def game_root(tmp_path) -> Path:
    """临时游戏根目录，带一个原版游戏文件。"""
    root = tmp_path / "Game"
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "data.txt", "vanilla")
    return root


@pytest.fixture()
def installed(service, game_root):
    """已安装游戏记录（安装目录真实存在）。"""
    _add_installed(service, game_root)
    return game_root


@pytest.fixture()
def launch_recorder(monkeypatch):
    """mock 打开目录 helper，避免测试时真的拉起文件管理器。"""
    opened = []
    monkeypatch.setattr(mod_install_flow, "_launch_external", lambda path: opened.append(path))
    return opened


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名 / 外壳
# ---------------------------------------------------------------------------

_LIFECYCLE_CALLABLES = {
    "list_tianyi_game_mod_loader_backups": ["self", "payload", "game_id"],
    "restore_tianyi_game_mod_loader_backup": [
        "self",
        "payload",
        "game_id",
        "backup_id",
        "loader_kind",
    ],
    "scan_tianyi_game_native_mods": ["self", "payload", "game_id", "loader_kind"],
    "set_tianyi_game_native_mod_enabled": [
        "self",
        "payload",
        "game_id",
        "loader_kind",
        "mod_path",
        "enabled",
    ],
    "uninstall_tianyi_game_mod_loader": [
        "self",
        "payload",
        "game_id",
        "loader_kind",
        "remove_mods",
    ],
    "open_tianyi_game_loader_folder": ["self", "payload", "game_id", "loader_kind"],
}

_LIFECYCLE_SERVICE_METHODS = {
    "list_tianyi_game_mod_loader_backups": "list_game_mod_loader_backups",
    "restore_tianyi_game_mod_loader_backup": "restore_game_mod_loader_backup",
    "scan_tianyi_game_native_mods": "scan_game_native_mods",
    "set_tianyi_game_native_mod_enabled": "set_game_native_mod_enabled",
    "uninstall_tianyi_game_mod_loader": "uninstall_game_mod_loader",
    "open_tianyi_game_loader_folder": "open_game_loader_folder",
}


def test_lifecycle_callables_exist_as_coroutines():
    for name in _LIFECYCLE_CALLABLES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_lifecycle_callable_signatures_and_defaults():
    for name, expected in _LIFECYCLE_CALLABLES.items():
        assert list(inspect.signature(getattr(main.Plugin, name)).parameters) == expected, name

    restore = inspect.signature(main.Plugin.restore_tianyi_game_mod_loader_backup).parameters
    assert restore["payload"].default is None
    assert restore["game_id"].default == ""
    assert restore["backup_id"].default == ""
    assert restore["loader_kind"].default == ""

    scan = inspect.signature(main.Plugin.scan_tianyi_game_native_mods).parameters
    assert scan["loader_kind"].default == ""

    toggle = inspect.signature(main.Plugin.set_tianyi_game_native_mod_enabled).parameters
    assert toggle["loader_kind"].default == ""
    assert toggle["mod_path"].default == ""
    assert toggle["enabled"].default is True

    uninstall = inspect.signature(main.Plugin.uninstall_tianyi_game_mod_loader).parameters
    assert uninstall["remove_mods"].default is False

    open_folder = inspect.signature(main.Plugin.open_tianyi_game_loader_folder).parameters
    assert open_folder["loader_kind"].default == ""


_PAYLOADS = {
    "list_tianyi_game_mod_loader_backups": {"game_id": "game-1"},
    "restore_tianyi_game_mod_loader_backup": {
        "game_id": "game-1",
        "backup_id": "20260101-000000",
        "loader_kind": "beplinex",
    },
    "scan_tianyi_game_native_mods": {"game_id": "game-1", "loader_kind": "beplinex"},
    "set_tianyi_game_native_mod_enabled": {
        "game_id": "game-1",
        "loader_kind": "beplinex",
        "mod_path": "BepInEx/plugins/MyMod.dll",
        "enabled": "false",
    },
    "uninstall_tianyi_game_mod_loader": {
        "game_id": "game-1",
        "loader_kind": "beplinex",
        "remove_mods": "yes",
    },
    "open_tianyi_game_loader_folder": {"game_id": "game-1", "loader_kind": "beplinex"},
}


def _forwarded_game_id(args, kwargs):
    """callable 既可能把 game_id 作为位置参数，也可能作为关键字参数。"""
    if "game_id" in kwargs:
        return kwargs["game_id"]
    return args[0] if args else None


def test_lifecycle_callables_forward_payload_keep_outer_shape():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    for callable_name, payload in _PAYLOADS.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        assert response["message"] == "ok"
        method_name, args, kwargs = recorder.calls[-1]
        assert method_name == _LIFECYCLE_SERVICE_METHODS[callable_name]
        assert _forwarded_game_id(args, kwargs) == "game-1"

    restore_calls = [
        call
        for call in recorder.calls
        if call[0] == "restore_game_mod_loader_backup"
    ]
    assert len(restore_calls) == 1
    _method, _args, restore_kwargs = restore_calls[0]
    assert restore_kwargs["backup_id"] == "20260101-000000"
    assert restore_kwargs["loader_kind"] == "beplinex"

    toggle_calls = [
        call for call in recorder.calls if call[0] == "set_game_native_mod_enabled"
    ]
    assert len(toggle_calls) == 1
    _method, _args, toggle_kwargs = toggle_calls[0]
    assert toggle_kwargs["loader_kind"] == "beplinex"
    assert toggle_kwargs["mod_path"] == "BepInEx/plugins/MyMod.dll"
    assert toggle_kwargs["enabled"] is False

    uninstall_calls = [
        call for call in recorder.calls if call[0] == "uninstall_game_mod_loader"
    ]
    assert len(uninstall_calls) == 1
    _method, _args, uninstall_kwargs = uninstall_calls[0]
    assert uninstall_kwargs["remove_mods"] is True


def test_lifecycle_callable_string_payload_fallback():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    for callable_name in _LIFECYCLE_CALLABLES:
        asyncio.run(getattr(instance, callable_name)(payload="game-9"))
        _method, args, kwargs = recorder.calls[-1]
        assert _forwarded_game_id(args, kwargs) == "game-9", callable_name


def test_lifecycle_callables_error_outer_shape():
    instance = main.Plugin()
    instance.tianyi_service = _FailingService("加载器模块爆炸")
    for callable_name in _LIFECYCLE_CALLABLES:
        response = asyncio.run(
            getattr(instance, callable_name)(payload={"game_id": "g"})
        )
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "error", callable_name
        assert response["message"] == "加载器模块爆炸", callable_name
        assert response["data"] == {}, callable_name


def test_lifecycle_callables_require_service():
    instance = main.Plugin()
    for callable_name in _LIFECYCLE_CALLABLES:
        response = asyncio.run(
            getattr(instance, callable_name)(payload={"game_id": "g"})
        )
        assert response["status"] == "error"
        assert "天翼服务未初始化" in response["message"]


def test_lifecycle_callable_payload_overrides_kwargs():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    response = asyncio.run(
        instance.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "payload-game",
                "loader_kind": "smapi",
                "mod_path": "Mods/MyMod",
                "enabled": True,
            },
            game_id="kwarg-game",
            loader_kind="beplinex",
            mod_path="ignored",
            enabled=False,
        )
    )
    assert response["status"] == "success"
    _method, _args, kwargs = recorder.calls[-1]
    assert kwargs["game_id"] == "payload-game"
    assert kwargs["loader_kind"] == "smapi"
    assert kwargs["mod_path"] == "Mods/MyMod"
    assert kwargs["enabled"] is True


def test_restore_callable_accepts_backup_item_id_alias():
    """备份列表条目的字段是 id；restore callable 兼容 payload 里的 id。"""
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    response = asyncio.run(
        instance.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "game-1", "id": "20260101-120000"}
        )
    )
    assert response["status"] == "success", response
    _method, _args, kwargs = recorder.calls[-1]
    assert kwargs["backup_id"] == "20260101-120000"
    assert kwargs["loader_kind"] == ""


@pytest.mark.parametrize(
    "raw,expected",
    [
        (False, False),
        ("false", False),
        ("0", False),
        ("off", False),
        (True, True),
        ("true", True),
        ("1", True),
        ("on", True),
    ],
)
def test_toggle_callable_normalizes_bool_payload(raw, expected):
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    asyncio.run(
        instance.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/MyMod.dll",
                "enabled": raw,
            }
        )
    )
    _method, _args, kwargs = recorder.calls[-1]
    assert kwargs["enabled"] is expected


# ---------------------------------------------------------------------------
# 2) service 层校验：已安装游戏 / 空参数 / 自动检测失败
# ---------------------------------------------------------------------------


def test_lifecycle_methods_require_installed_game(plugin):
    calls = [
        lambda: plugin.list_tianyi_game_mod_loader_backups(
            payload={"game_id": "missing"}
        ),
        lambda: plugin.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "missing", "backup_id": "x"}
        ),
        lambda: plugin.scan_tianyi_game_native_mods(payload={"game_id": "missing"}),
        lambda: plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "missing",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/MyMod.dll",
            }
        ),
        lambda: plugin.uninstall_tianyi_game_mod_loader(
            payload={"game_id": "missing", "loader_kind": "beplinex"}
        ),
        lambda: plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "missing"}
        ),
    ]
    for invoke in calls:
        response = asyncio.run(invoke())
        assert response["status"] == "error", response
        assert "游戏未安装" in response["message"], response


def test_restore_empty_backup_id_readable(plugin, installed):
    response = asyncio.run(
        plugin.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "game-1", "backup_id": "  "}
        )
    )
    assert response["status"] == "error"
    assert "backup_id 不能为空" in response["message"]


def test_toggle_requires_loader_kind(plugin, installed):
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={"game_id": "game-1", "mod_path": "BepInEx/plugins/MyMod.dll"}
        )
    )
    assert response["status"] == "error"
    assert "loader_kind 不能为空" in response["message"]


def test_toggle_requires_mod_path(plugin, installed):
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={"game_id": "game-1", "loader_kind": "beplinex", "mod_path": "  "}
        )
    )
    assert response["status"] == "error"
    assert "mod_path 不能为空" in response["message"]


def test_uninstall_requires_loader_kind(plugin, installed):
    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "loader_kind 不能为空" in response["message"]


def test_scan_auto_detect_without_loader_recommendation(plugin, game_root, installed):
    """既没有 Unity 证据、也没有已安装加载器时，自动检测给可读错误。"""
    (game_root / "data.txt").unlink()
    response = asyncio.run(
        plugin.scan_tianyi_game_native_mods(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "未能确定 Mod 加载器" in response["message"]


def test_open_loader_folder_auto_detect_without_recommendation(plugin, game_root, installed):
    (game_root / "data.txt").unlink()
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "未能确定 Mod 加载器" in response["message"]


# ---------------------------------------------------------------------------
# 3) 真实 core：备份列表 / 恢复
# ---------------------------------------------------------------------------


def test_list_loader_backups_empty(plugin, installed):
    response = asyncio.run(
        plugin.list_tianyi_game_mod_loader_backups(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["items"] == []
    assert data["total"] == 0
    assert data["backup_dir"] == ""
    assert data["warnings"] == []
    assert data["game_id"] == "game-1"
    assert data["game_root"] == _real(installed)
    assert data["message"]


def test_list_loader_backups_reads_backup_dirs(plugin, installed, game_root):
    _make_loader_backup(
        game_root,
        "20260101-120000",
        {
            "BepInEx/version.txt": "5.4.23.2",
            "BepInEx/core/BepInEx.dll": b"OLD-DLL",
        },
    )
    _make_loader_backup(
        game_root,
        "20260102-130000",
        {"doorstop_config.ini": "[General]"},
    )
    response = asyncio.run(
        plugin.list_tianyi_game_mod_loader_backups(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["total"] == 2
    assert len(data["items"]) == 2
    assert data["backup_dir"] == os.path.join(
        _real(game_root), mod_loader_module.BACKUP_DIR_NAME
    )
    backup_ids = {_backup_item_id(item) for item in data["items"]}
    assert backup_ids == {"20260101-120000", "20260102-130000"}
    for item in data["items"]:
        assert {
            "id",
            "path",
            "created_at",
            "files",
            "file_count",
            "size_bytes",
            "loader_kind",
        } <= set(item)
        assert item["file_count"] == len(item["files"])
        assert item["files"] == sorted(item["files"])
        datetime.fromisoformat(item["created_at"])
        assert isinstance(item["loader_kind"], str)
        assert item["path"] == os.path.join(data["backup_dir"], item["id"])


def test_restore_loader_backup_restores_files(plugin, installed, game_root):
    _seed_bepinex(game_root, version="5.4.23.2", dll=b"OLD-DLL")
    backup = _make_loader_backup(
        game_root,
        "20260101-120000",
        {
            "BepInEx/version.txt": "5.4.23.2",
            "BepInEx/core/BepInEx.dll": b"OLD-DLL",
        },
    )
    # 模拟加载器安装覆盖后的新文件
    _write(game_root / "BepInEx" / "version.txt", "6.0.0")
    _write(game_root / "BepInEx" / "core" / "BepInEx.dll", b"NEW-DLL")

    response = asyncio.run(
        plugin.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "game-1", "backup_id": "20260101-120000"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["backup_id"] == "20260101-120000"
    assert data["loader_kind"] == "beplinex"
    assert isinstance(data["restored_files"], list)
    assert data["restored_files"] == sorted(data["restored_files"])
    assert "BepInEx/version.txt" in data["restored_files"]
    assert isinstance(data["warnings"], list)
    assert data["backup_dir"]
    assert os.path.isdir(data["backup_dir"])
    assert Path(data["backup_dir"]) == backup
    assert data["game_id"] == "game-1"
    assert data["game_root"] == _real(game_root)
    assert data["message"]

    assert (game_root / "BepInEx" / "version.txt").read_text(encoding="utf-8") == "5.4.23.2"
    assert (game_root / "BepInEx" / "core" / "BepInEx.dll").read_bytes() == b"OLD-DLL"


def test_restore_loader_backup_missing_id_readable(plugin, installed):
    response = asyncio.run(
        plugin.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "game-1", "backup_id": "20990101-000000"}
        )
    )
    assert response["status"] == "error"
    assert response["message"]
    assert "备份" in response["message"]


def test_list_loader_backups_core_exception_readable(plugin, installed, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("备份内核爆炸")

    monkeypatch.setattr(
        mod_loader_module, "list_loader_backups", boom, raising=False
    )
    response = asyncio.run(
        plugin.list_tianyi_game_mod_loader_backups(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "读取加载器备份失败：备份内核爆炸" in response["message"]


def test_other_lifecycle_core_exceptions_are_readable(
    plugin, installed, monkeypatch
):
    """core 的非 ValueError 异常统一补动作上下文，不把 traceback 泄漏给前端。"""

    def boom(*args, **kwargs):
        raise RuntimeError("内核爆炸")

    cases = [
        (
            "scan_native_mods",
            plugin.scan_tianyi_game_native_mods,
            {"game_id": "game-1", "loader_kind": "beplinex"},
            "扫描原生 Mod失败",
        ),
        (
            "set_native_mod_enabled",
            plugin.set_tianyi_game_native_mod_enabled,
            {
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/MyMod.dll",
                "enabled": False,
            },
            "切换原生 Mod 启用状态失败",
        ),
        (
            "uninstall_loader",
            plugin.uninstall_tianyi_game_mod_loader,
            {"game_id": "game-1", "loader_kind": "beplinex"},
            "卸载 Mod 加载器失败",
        ),
        (
            "restore_loader_backup",
            plugin.restore_tianyi_game_mod_loader_backup,
            {"game_id": "game-1", "backup_id": "20260101-120000"},
            "恢复加载器备份失败",
        ),
    ]
    for func_name, callable_func, payload, expected_action in cases:
        monkeypatch.setattr(
            mod_loader_module, func_name, boom, raising=False
        )
        response = asyncio.run(callable_func(payload=payload))
        assert response["status"] == "error", func_name
        assert expected_action in response["message"], func_name
        assert "内核爆炸" in response["message"], func_name


# ---------------------------------------------------------------------------
# 4) 真实 core：原生 Mod 扫描
# ---------------------------------------------------------------------------


def _seed_native_mods(game_root: Path) -> None:
    """在 BepInEx/plugins 下放文件与目录两种原生 Mod。"""
    _write(game_root / "BepInEx" / "core" / "BepInEx.dll", b"MZ")
    _write(game_root / "BepInEx" / "version.txt", "5.4.23.2")
    _write(
        game_root / "BepInEx" / "plugins" / "FolderMod" / "FolderMod.dll",
        b"MOD-DLL",
    )
    _write(game_root / "BepInEx" / "plugins" / "Single.dll", b"SINGLE")
    _write(game_root / "BepInEx" / "plugins" / "Disabled.dll.disabled", b"DISABLED")


def test_scan_native_mods_lists_files_and_dirs(plugin, installed, game_root):
    _seed_native_mods(game_root)
    response = asyncio.run(
        plugin.scan_tianyi_game_native_mods(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["loader_kind"] == "beplinex"
    assert data["loader_name"] == "BepInEx"
    assert data["mod_dir"] == os.path.join(_real(game_root), "BepInEx", "plugins")
    assert data["supported"] is True
    assert data["enabled_count"] == 2
    assert data["disabled_count"] == 1
    assert data["warnings"] == []
    assert data["game_id"] == "game-1"
    assert data["game_root"] == _real(game_root)
    assert data["message"]
    names_paths = [(item["name"].lower(), item["path"]) for item in data["items"]]
    assert names_paths == sorted(names_paths)
    by_name = {item["name"]: item for item in data["items"]}
    assert "FolderMod" in by_name
    assert "Single.dll" in by_name
    folder = by_name["FolderMod"]
    assert folder["kind"] == "dir"
    assert folder["is_dir"] is True
    assert folder["enabled"] is True
    assert folder["size_bytes"] >= len(b"MOD-DLL")
    single = by_name["Single.dll"]
    assert single["kind"] == "file"
    assert single["is_dir"] is False
    assert single["enabled"] is True
    assert single["size_bytes"] == len(b"SINGLE")


def test_scan_native_mods_auto_detects_kind(plugin, installed, game_root):
    _make_unity_game(game_root)
    _seed_native_mods(game_root)
    response = asyncio.run(
        plugin.scan_tianyi_game_native_mods(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    assert response["data"]["loader_kind"] == "beplinex"


def test_scan_native_mods_unknown_kind_readable(plugin, installed, game_root):
    _make_unity_game(game_root)
    response = asyncio.run(
        plugin.scan_tianyi_game_native_mods(
            payload={"game_id": "game-1", "loader_kind": "not-a-loader"}
        )
    )
    assert response["status"] == "error"
    assert "未知" in response["message"]


def test_scan_native_mods_unsupported_loader(plugin, installed, game_root):
    """ReShade 不支持原生 Mod 扫描：幂等返回 supported=False、空列表。"""
    response = asyncio.run(
        plugin.scan_tianyi_game_native_mods(
            payload={"game_id": "game-1", "loader_kind": "reshade"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["supported"] is False
    assert data["items"] == []
    assert data["mod_dir"] == ""
    assert data["loader_name"] == "ReShade"
    assert data["loader_kind"] == "reshade"
    assert data["message"]


# ---------------------------------------------------------------------------
# 5) 真实 core：原生 Mod 启停
# ---------------------------------------------------------------------------


def test_set_native_mod_enabled_disable_then_enable(plugin, installed, game_root):
    _seed_bepinex(game_root)
    mod_file = game_root / "BepInEx" / "plugins" / "MyMod.dll"
    _write(mod_file, b"MY-MOD")

    disable = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/MyMod.dll",
                "enabled": False,
            }
        )
    )
    assert disable["status"] == "success", disable
    disabled_data = disable["data"]
    assert set(disabled_data) >= {"changed", "path", "enabled", "loader_kind"}
    assert disabled_data["changed"] is True
    assert disabled_data["enabled"] is False
    assert disabled_data["loader_kind"] == "beplinex"
    assert disabled_data["path"] == _real(mod_file)
    assert not mod_file.exists()
    assert (game_root / "BepInEx" / "plugins" / "MyMod.dll.disabled").is_file()

    enable = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/MyMod.dll",
                "enabled": True,
            }
        )
    )
    assert enable["status"] == "success", enable
    assert enable["data"]["changed"] is True
    assert enable["data"]["enabled"] is True
    assert mod_file.is_file()
    assert not (game_root / "BepInEx" / "plugins" / "MyMod.dll.disabled").exists()


def test_set_native_mod_enabled_unsupported_loader(plugin, installed, game_root):
    _make_loader_backup(game_root, "seed", {})  # 确保游戏目录可写
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "reshade",
                "mod_path": "reshade-shaders/Shaders/My.fx",
                "enabled": False,
            }
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["changed"] is False
    assert data["enabled"] is False
    assert data["loader_kind"] == "reshade"
    assert "不支持" in data["message"]


def test_set_native_mod_enabled_directory_mod(plugin, installed, game_root):
    """SMAPI 目录式 Mod：Mods/<name> ↔ Mods.disabled/<name>。"""
    mod_dir = game_root / "Mods" / "MyMod"
    _write(mod_dir / "manifest.json", '{"Name": "MyMod"}')
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "smapi",
                "mod_path": "Mods/MyMod",
                "enabled": False,
            }
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["changed"] is True
    assert data["enabled"] is False
    assert data["loader_kind"] == "smapi"
    assert not mod_dir.exists()
    assert (game_root / "Mods.disabled" / "MyMod" / "manifest.json").is_file()
    # path 是启用态的规范绝对路径（即使当前处于禁用目录）。
    assert data["path"] == os.path.join(_real(game_root), "Mods", "MyMod")


def test_set_native_mod_enabled_rejects_out_of_root_path(plugin, installed, game_root, tmp_path):
    _seed_bepinex(game_root)
    outside = _write(tmp_path / "evil.dll", b"EVIL")
    for bad_path in (str(outside), "../evil.dll", "BepInEx/../../evil.dll"):
        response = asyncio.run(
            plugin.set_tianyi_game_native_mod_enabled(
                payload={
                    "game_id": "game-1",
                    "loader_kind": "beplinex",
                    "mod_path": bad_path,
                    "enabled": False,
                }
            )
        )
        assert response["status"] == "error", (bad_path, response)
        assert response["message"], bad_path
    assert outside.is_file()


def test_set_native_mod_enabled_unknown_kind(plugin, installed, game_root):
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "not-a-loader",
                "mod_path": "MyMod.dll",
                "enabled": False,
            }
        )
    )
    assert response["status"] == "error"
    assert "未知" in response["message"]


def test_set_native_mod_enabled_missing_mod(plugin, installed, game_root):
    _seed_bepinex(game_root)
    response = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/Missing.dll",
                "enabled": False,
            }
        )
    )
    assert response["status"] == "error"
    assert "找不到" in response["message"]


# ---------------------------------------------------------------------------
# 6) 真实 core：卸载加载器
# ---------------------------------------------------------------------------


def test_uninstall_loader_keeps_mods_by_default(plugin, installed, game_root, tmp_path):
    _seed_bepinex(game_root)
    plugin_mod = game_root / "BepInEx" / "plugins" / "MyMod.dll"
    _write(plugin_mod, b"MY-MOD")

    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["loader_kind"] == "beplinex"
    assert data["remove_mods"] is False
    assert data["installed"] is False
    assert isinstance(data["warnings"], list)
    assert isinstance(data["removed"], list) and data["removed"]
    assert isinstance(data["kept_mods"], list)
    assert data["game_id"] == "game-1"
    assert data["game_root"] == _real(game_root)
    assert data["message"]

    assert not (game_root / "BepInEx" / "core" / "BepInEx.dll").exists()
    assert plugin_mod.is_file()


def test_uninstall_loader_remove_mods(plugin, installed, game_root):
    _seed_bepinex(game_root)
    plugin_mod = game_root / "BepInEx" / "plugins" / "MyMod.dll"
    _write(plugin_mod, b"MY-MOD")

    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "remove_mods": True,
            }
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["remove_mods"] is True
    assert isinstance(data["removed"], list) and data["removed"]
    assert not plugin_mod.exists()


def test_uninstall_loader_not_installed_is_idempotent(plugin, installed, game_root):
    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["removed"] == []
    assert data["message"]


def test_uninstall_loader_unknown_kind_readable(plugin, installed, game_root):
    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(
            payload={"game_id": "game-1", "loader_kind": "not-a-loader"}
        )
    )
    assert response["status"] == "error"
    assert "未知" in response["message"]


# ---------------------------------------------------------------------------
# 7) 打开加载器原生 Mod 目录（mock 打开 helper）
# ---------------------------------------------------------------------------


def test_open_loader_folder_creates_and_opens(
    plugin, installed, game_root, launch_recorder
):
    _seed_bepinex(game_root)
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    expected = os.path.join(_real(game_root), "BepInEx", "plugins")
    assert data["path"] == expected
    assert data["loader_kind"] == "beplinex"
    assert data["opened"] is True
    assert data["game_id"] == "game-1"
    assert data["message"]
    assert os.path.isdir(expected)
    assert launch_recorder == [expected]


def test_open_loader_folder_auto_kind(plugin, installed, game_root, launch_recorder):
    _make_unity_game(game_root)
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["loader_kind"] == "beplinex"
    assert data["path"] == os.path.join(_real(game_root), "BepInEx", "plugins")
    assert os.path.isdir(data["path"])
    assert launch_recorder == [data["path"]]


def test_open_loader_folder_occupied_by_file(
    plugin, installed, game_root, launch_recorder
):
    target = game_root / "BepInEx" / "plugins"
    _write(target, "not-a-directory")
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "error"
    assert "被文件占用" in response["message"]
    assert launch_recorder == []


def test_open_loader_folder_unknown_kind(plugin, installed, game_root, launch_recorder):
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "game-1", "loader_kind": "not-a-loader"}
        )
    )
    assert response["status"] == "error"
    assert "未知" in response["message"]
    assert launch_recorder == []


def test_open_loader_folder_symlink_rejected(
    plugin, installed, game_root, launch_recorder
):
    plugins = game_root / "BepInEx" / "plugins"
    plugins.parent.mkdir(parents=True, exist_ok=True)
    real_dir = game_root / "real-plugins"
    real_dir.mkdir(parents=True, exist_ok=True)
    plugins.symlink_to(real_dir, target_is_directory=True)
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "error"
    assert "符号链接" in response["message"]
    assert launch_recorder == []


# ---------------------------------------------------------------------------
# 8) callable 端到端真实 core：备份/恢复/扫描/启停/卸载/打开
# ---------------------------------------------------------------------------


def test_callable_end_to_end_backup_and_restore(plugin, installed, game_root):
    _seed_bepinex(game_root, version="5.4.23.2", dll=b"OLD-DLL")
    _install_loader(plugin, "game-1", _loader_pack(Path(game_root).parent / "packs"))

    listed = asyncio.run(
        plugin.list_tianyi_game_mod_loader_backups(payload={"game_id": "game-1"})
    )
    assert listed["status"] == "success", listed
    assert listed["data"]["total"] == 1
    backup_id = _backup_item_id(listed["data"]["items"][0])

    restored = asyncio.run(
        plugin.restore_tianyi_game_mod_loader_backup(
            payload={"game_id": "game-1", "backup_id": backup_id, "loader_kind": "beplinex"}
        )
    )
    assert restored["status"] == "success", restored
    assert (game_root / "BepInEx" / "version.txt").read_text(encoding="utf-8") == "5.4.23.2"
    assert (game_root / "BepInEx" / "core" / "BepInEx.dll").read_bytes() == b"OLD-DLL"


def test_callable_end_to_end_scan_and_toggle_and_uninstall(
    plugin, installed, game_root, tmp_path
):
    _seed_bepinex(game_root)
    _install_loader(plugin, "game-1", _loader_pack(tmp_path))
    plugin_file = game_root / "BepInEx" / "plugins" / "NativeMod.dll"
    _write(plugin_file, b"NATIVE")

    scanned = asyncio.run(
        plugin.scan_tianyi_game_native_mods(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert scanned["status"] == "success", scanned
    names = {item["name"] for item in scanned["data"]["items"]}
    assert "NativeMod.dll" in names

    toggled = asyncio.run(
        plugin.set_tianyi_game_native_mod_enabled(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "mod_path": "BepInEx/plugins/NativeMod.dll",
                "enabled": False,
            }
        )
    )
    assert toggled["status"] == "success", toggled
    assert toggled["data"]["changed"] is True

    uninstalled = asyncio.run(
        plugin.uninstall_tianyi_game_mod_loader(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert uninstalled["status"] == "success", uninstalled
    assert uninstalled["data"]["removed"]
    assert (game_root / "BepInEx" / "plugins" / "NativeMod.dll.disabled").is_file()


def test_callable_end_to_end_open_folder(plugin, installed, game_root, launch_recorder):
    _seed_bepinex(game_root)
    response = asyncio.run(
        plugin.open_tianyi_game_loader_folder(
            payload={"game_id": "game-1", "loader_kind": "beplinex"}
        )
    )
    assert response["status"] == "success", response
    assert launch_recorder == [response["data"]["path"]]
