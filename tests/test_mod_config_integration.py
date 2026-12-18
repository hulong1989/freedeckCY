"""Mod 配置编辑器后端接线集成测试（全部离线：tmp_path + monkeypatch）。

覆盖：

- 4 个 callable 的存在性 / 协程 / 参数签名 / 默认值 / payload 解析（dict 优先、
  字符串 payload、``id`` / ``content`` 别名、kwargs 兜底） / ``{status,message,data}``
  外壳 / 未初始化与异常错误外壳；
- ``ModConfigFlowMixin`` 进入 ``TianyiService`` MRO、方法可达、不反向 import；
- service 层先校验已安装游戏（未安装 / 安装目录丢失 / 空 game_id 的可读错误）；
- 真实临时 ``game_root`` + 已安装记录 + 真实 ``mod_config`` 核心的闭环：
  发现 BepInEx/SMAPI/Melon/SKSE/ReShade → 读取 → 保存 → 备份 → 恢复最新/指定
  备份；备份落在 ``<mods_root>/<game_id>/config_backups/<config_id>/``；
- 非法 JSON / 非法 cfg / 文本类型错误 / 不存在或越界的 config_id / 非法
  backup_id 的可读错误，且不破坏原文件、不产生多余备份；
- 空游戏目录返回 ``items: []`` 成功外壳；保存后 list / read 立即反映
  backup_count 与 backups 列表。
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import os
import stat
from pathlib import Path

import pytest

import config
import main
import mod_config
import mod_config_flow
from tianyi_service import TianyiInstalledGame, TianyiService

GAME_ID = "game-1"
GAME_TITLE = "Demo Game"

EXPECTED_PATHS = {
    "BepInEx/config/MyMod.cfg",
    "BepInEx/config/nested/Other.json",
    "Data/SKSE/Plugins/EngineFixes.toml",
    "Mods/CoolMod/config.json",
    "ReShade.ini",
    "UserData/MelonPreferences.cfg",
}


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
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(str(data), encoding="utf-8")
    return target


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(str(path)).st_mode)


def _id_for(relpath: str) -> str:
    return "cfg-" + hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:12]


def _add_installed(service: TianyiService, install_path, *, game_id: str = GAME_ID):
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": GAME_TITLE,
            "install_path": str(install_path),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _seed_configs(game_root: Path) -> None:
    """在临时 game_root 里铺一组 BepInEx / SMAPI / Melon / SKSE / ReShade 配置。"""
    _write(
        game_root / "BepInEx" / "config" / "MyMod.cfg",
        "[General]\n## comment\nEnabled = true\n",
    )
    _write(game_root / "BepInEx" / "config" / "nested" / "Other.json", '{"enabled": true}\n')
    _write(game_root / "Mods" / "CoolMod" / "config.json", '{"volume": 0.5}\n')
    _write(game_root / "UserData" / "MelonPreferences.cfg", "[General]\nTheme = dark\n")
    _write(game_root / "Data" / "SKSE" / "Plugins" / "EngineFixes.toml", "Enabled = true\n")
    _write(game_root / "ReShade.ini", "[General]\nEnable = 1\n")


def _call(plugin, callable_name: str, payload: dict) -> dict:
    response = asyncio.run(getattr(plugin, callable_name)(payload=payload))
    assert response["status"] == "success", response
    assert set(response) == {"status", "message", "data"}
    return response["data"]


def _call_error(plugin, callable_name: str, payload: dict) -> str:
    response = asyncio.run(getattr(plugin, callable_name)(payload=payload))
    assert response["status"] == "error", response
    assert set(response) == {"status", "message", "data"}
    assert response["data"] == {}
    return response["message"]


def _item_by_path(items, path: str) -> dict:
    matches = [item for item in items if item["path"] == path]
    assert len(matches) == 1, [item["path"] for item in items]
    return matches[0]


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态 / 下载 / Mods 目录都落在 tmp_path。"""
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
    root = tmp_path / "Game"
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "data.txt", "vanilla")
    return root


@pytest.fixture()
def installed(service, game_root):
    _add_installed(service, game_root)
    return game_root


@pytest.fixture()
def seeded(installed, game_root):
    _seed_configs(game_root)
    return game_root


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名 / MRO
# ---------------------------------------------------------------------------

_MOD_CONFIG_CALLABLES = {
    "list_tianyi_game_mod_configs": ["self", "payload", "game_id"],
    "read_tianyi_game_mod_config": ["self", "payload", "game_id", "config_id"],
    "save_tianyi_game_mod_config": [
        "self",
        "payload",
        "game_id",
        "config_id",
        "text",
    ],
    "restore_tianyi_game_mod_config_backup": [
        "self",
        "payload",
        "game_id",
        "config_id",
        "backup_id",
    ],
}

_SERVICE_METHODS = {
    "list_tianyi_game_mod_configs": "list_game_mod_configs",
    "read_tianyi_game_mod_config": "read_game_mod_config",
    "save_tianyi_game_mod_config": "save_game_mod_config",
    "restore_tianyi_game_mod_config_backup": "restore_game_mod_config_backup",
}


def test_mod_config_callables_exist_as_coroutines():
    for name in _MOD_CONFIG_CALLABLES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_mod_config_callable_signatures_and_safe_defaults():
    for name, expected in _MOD_CONFIG_CALLABLES.items():
        assert list(inspect.signature(getattr(main.Plugin, name)).parameters) == expected, name

    list_params = inspect.signature(main.Plugin.list_tianyi_game_mod_configs).parameters
    assert list_params["payload"].default is None
    assert list_params["game_id"].default == ""

    read_params = inspect.signature(main.Plugin.read_tianyi_game_mod_config).parameters
    assert read_params["payload"].default is None
    assert read_params["game_id"].default == ""
    assert read_params["config_id"].default == ""

    save_params = inspect.signature(main.Plugin.save_tianyi_game_mod_config).parameters
    assert save_params["payload"].default is None
    assert save_params["game_id"].default == ""
    assert save_params["config_id"].default == ""
    assert save_params["text"].default == ""

    restore_params = inspect.signature(
        main.Plugin.restore_tianyi_game_mod_config_backup
    ).parameters
    assert restore_params["payload"].default is None
    assert restore_params["game_id"].default == ""
    assert restore_params["config_id"].default == ""
    assert restore_params["backup_id"].default == ""


def test_mod_config_mixin_is_in_service_mro_and_methods_reachable():
    assert mod_config_flow.ModConfigFlowMixin in TianyiService.__mro__
    for name in _SERVICE_METHODS.values():
        assert name in mod_config_flow.ModConfigFlowMixin.__dict__, name
        assert callable(getattr(TianyiService, name, None)), name
        # 不是 tianyi_service.py 里重复定义的一份。
        assert name not in vars(TianyiService), name


def test_mod_config_modules_do_not_reverse_import():
    """核心只用 stdlib；mixin 不反向 import tianyi_service。"""
    core_tree = ast.parse(Path(mod_config.__file__).read_text(encoding="utf-8"))
    core_imports = set()
    for node in ast.walk(core_tree):
        if isinstance(node, ast.Import):
            core_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            core_imports.add(node.module.split(".")[0])
    assert core_imports
    for forbidden in ("config", "decky", "tianyi_service", "mod_manager", "mods_flow"):
        assert forbidden not in core_imports, forbidden

    flow_tree = ast.parse(Path(mod_config_flow.__file__).read_text(encoding="utf-8"))
    flow_imports = set()
    for node in ast.walk(flow_tree):
        if isinstance(node, ast.Import):
            flow_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            flow_imports.add(node.module.split(".")[0])
    assert "tianyi_service" not in flow_imports
    assert "config" not in flow_imports
    assert "decky" not in flow_imports


# ---------------------------------------------------------------------------
# 2) callable payload 解析 / 外壳
# ---------------------------------------------------------------------------

_RECORD_CASES = {
    "list_tianyi_game_mod_configs": (
        {"game_id": "game-1"},
        "list_game_mod_configs",
        {"game_id": "game-1"},
    ),
    "read_tianyi_game_mod_config": (
        {"game_id": "game-1", "config_id": "cfg-0123456789ab"},
        "read_game_mod_config",
        {"game_id": "game-1", "config_id": "cfg-0123456789ab"},
    ),
    "save_tianyi_game_mod_config": (
        {
            "game_id": "game-1",
            "config_id": "cfg-0123456789ab",
            "text": "[General]\nEnabled = false\n",
        },
        "save_game_mod_config",
        {
            "game_id": "game-1",
            "config_id": "cfg-0123456789ab",
            "text": "[General]\nEnabled = false\n",
        },
    ),
    "restore_tianyi_game_mod_config_backup": (
        {
            "game_id": "game-1",
            "config_id": "cfg-0123456789ab",
            "backup_id": "20260101T000000000000Z",
        },
        "restore_game_mod_config_backup",
        {
            "game_id": "game-1",
            "config_id": "cfg-0123456789ab",
            "backup_id": "20260101T000000000000Z",
        },
    ),
}


def test_mod_config_callables_forward_payload_and_keep_outer_shape():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    for callable_name, (payload, method_name, expected) in _RECORD_CASES.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        assert response["message"] == "ok", callable_name
        assert response["data"] == {"message": "ok", "method": method_name}
        called_method, _args, kwargs = recorder.calls[-1]
        assert called_method == method_name, callable_name
        assert kwargs == expected, callable_name


def test_mod_config_callable_string_payload_fallback():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    for callable_name in _MOD_CONFIG_CALLABLES:
        asyncio.run(getattr(instance, callable_name)(payload="game-9"))
        _method, _args, kwargs = recorder.calls[-1]
        assert kwargs["game_id"] == "game-9", callable_name


def test_mod_config_callable_payload_overrides_kwargs():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    asyncio.run(
        instance.list_tianyi_game_mod_configs(
            payload={"game_id": "payload-game"}, game_id="kwarg-game"
        )
    )
    assert recorder.calls[-1][2] == {"game_id": "payload-game"}

    asyncio.run(
        instance.save_tianyi_game_mod_config(
            payload={
                "game_id": "payload-game",
                "config_id": "cfg-aaaaaaaaaaaa",
                "text": "[General]\nFrom = payload\n",
            },
            game_id="kwarg-game",
            config_id="cfg-bbbbbbbbbbbb",
            text="[General]\nFrom = kwarg\n",
        )
    )
    assert recorder.calls[-1][2] == {
        "game_id": "payload-game",
        "config_id": "cfg-aaaaaaaaaaaa",
        "text": "[General]\nFrom = payload\n",
    }

    asyncio.run(
        instance.restore_tianyi_game_mod_config_backup(
            payload={
                "game_id": "payload-game",
                "config_id": "cfg-aaaaaaaaaaaa",
                "backup_id": "backup-from-payload",
            },
            game_id="kwarg-game",
            config_id="cfg-bbbbbbbbbbbb",
            backup_id="backup-from-kwarg",
        )
    )
    assert recorder.calls[-1][2] == {
        "game_id": "payload-game",
        "config_id": "cfg-aaaaaaaaaaaa",
        "backup_id": "backup-from-payload",
    }


def test_mod_config_callable_accepts_id_and_content_aliases():
    """列表项字段 id / 编辑器 content 可作为 config_id / text 的别名。"""
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    asyncio.run(
        instance.read_tianyi_game_mod_config(
            payload={"game_id": "game-1", "id": "cfg-0123456789ab"}
        )
    )
    assert recorder.calls[-1][2]["config_id"] == "cfg-0123456789ab"

    asyncio.run(
        instance.save_tianyi_game_mod_config(
            payload={
                "game_id": "game-1",
                "id": "cfg-0123456789ab",
                "content": "[General]\nA = 1\n",
            }
        )
    )
    assert recorder.calls[-1][2]["config_id"] == "cfg-0123456789ab"
    assert recorder.calls[-1][2]["text"] == "[General]\nA = 1\n"

    asyncio.run(
        instance.restore_tianyi_game_mod_config_backup(
            payload={
                "game_id": "game-1",
                "id": "cfg-0123456789ab",
                "backup_id": "20260101T000000000000Z",
            }
        )
    )
    assert recorder.calls[-1][2]["config_id"] == "cfg-0123456789ab"
    assert recorder.calls[-1][2]["backup_id"] == "20260101T000000000000Z"


def test_mod_config_callables_error_outer_shape():
    instance = main.Plugin()
    instance.tianyi_service = _FailingService("配置模块爆炸")
    for callable_name in _MOD_CONFIG_CALLABLES:
        response = asyncio.run(
            getattr(instance, callable_name)(payload={"game_id": "g"})
        )
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "error", callable_name
        assert response["message"] == "配置模块爆炸", callable_name
        assert response["data"] == {}, callable_name


def test_mod_config_callables_require_service():
    instance = main.Plugin()
    for callable_name in _MOD_CONFIG_CALLABLES:
        response = asyncio.run(
            getattr(instance, callable_name)(payload={"game_id": "g"})
        )
        assert response["status"] == "error", callable_name
        assert "天翼服务未初始化" in response["message"], callable_name
        assert response["data"] == {}, callable_name


def test_mod_config_callables_empty_payload_do_not_crash():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    for callable_name in _MOD_CONFIG_CALLABLES:
        response = asyncio.run(getattr(instance, callable_name)(payload={}))
        assert response["status"] == "success", callable_name
        _method, _args, kwargs = recorder.calls[-1]
        assert kwargs["game_id"] == "", callable_name
        if callable_name in ("read_tianyi_game_mod_config", "save_tianyi_game_mod_config"):
            assert kwargs["config_id"] == "", callable_name
        if callable_name == "save_tianyi_game_mod_config":
            assert kwargs["text"] == "", callable_name
        if callable_name == "restore_tianyi_game_mod_config_backup":
            assert kwargs["backup_id"] == "", callable_name


# ---------------------------------------------------------------------------
# 3) service 层：已安装校验 / 直接方法
# ---------------------------------------------------------------------------


def test_service_methods_require_installed_game(service):
    with pytest.raises(ValueError, match="未安装"):
        asyncio.run(service.list_game_mod_configs("missing-game"))
    with pytest.raises(ValueError, match="未安装"):
        asyncio.run(service.read_game_mod_config("missing-game", "cfg-0123456789ab"))
    with pytest.raises(ValueError, match="未安装"):
        asyncio.run(
            service.save_game_mod_config("missing-game", "cfg-0123456789ab", "x")
        )
    with pytest.raises(ValueError, match="未安装"):
        asyncio.run(
            service.restore_game_mod_config_backup(
                "missing-game", "cfg-0123456789ab", ""
            )
        )


def test_service_methods_require_game_id_and_real_install_dir(service, tmp_path):
    with pytest.raises(ValueError, match="game_id"):
        asyncio.run(service.list_game_mod_configs(""))
    _add_installed(service, tmp_path / "GoneGame", game_id="game-gone")
    with pytest.raises(ValueError, match="未安装"):
        asyncio.run(service.list_game_mod_configs("game-gone"))


def test_callables_report_uninstalled_game(installed, plugin, service):
    _add_installed(service, installed.parent / "GoneGame", game_id="game-gone")
    cases = [
        ("list_tianyi_game_mod_configs", {"game_id": "missing"}),
        (
            "read_tianyi_game_mod_config",
            {"game_id": "missing", "config_id": _id_for("BepInEx/config/MyMod.cfg")},
        ),
        (
            "save_tianyi_game_mod_config",
            {
                "game_id": "missing",
                "config_id": _id_for("BepInEx/config/MyMod.cfg"),
                "text": "x = 1\n",
            },
        ),
        (
            "restore_tianyi_game_mod_config_backup",
            {
                "game_id": "missing",
                "config_id": _id_for("BepInEx/config/MyMod.cfg"),
                "backup_id": "",
            },
        ),
    ]
    for callable_name, payload in cases:
        message = _call_error(plugin, callable_name, payload)
        assert "未安装" in message, (callable_name, message)
    message = _call_error(plugin, "list_tianyi_game_mod_configs", {"game_id": "game-gone"})
    assert "未安装" in message
    message = _call_error(plugin, "list_tianyi_game_mod_configs", {})
    assert "game_id" in message


# ---------------------------------------------------------------------------
# 4) 真实临时 game_root 闭环
# ---------------------------------------------------------------------------


def test_callable_e2e_list_discovers_known_locations(seeded, plugin, game_root):
    data = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    assert set(data) == {"game_id", "game_root", "items", "warnings", "message"}
    assert data["game_id"] == GAME_ID
    assert data["game_root"] == os.path.realpath(str(game_root))
    assert data["warnings"] == []
    assert data["message"]
    assert len(data["items"]) == len(EXPECTED_PATHS)
    assert {item["path"] for item in data["items"]} == EXPECTED_PATHS

    required_keys = {
        "id",
        "name",
        "path",
        "format",
        "size_bytes",
        "mtime",
        "scope",
        "mod_id",
        "mod_name",
        "backup_count",
        "editable",
    }
    for item in data["items"]:
        assert set(item) == required_keys
        assert item["id"] == _id_for(item["path"])
        assert item["backup_count"] == 0
        assert item["editable"] is True
        assert item["path"] == item["path"].replace(os.sep, "/")
        assert not os.path.isabs(item["path"])

    cfg = _item_by_path(data["items"], "BepInEx/config/MyMod.cfg")
    assert cfg["name"] == "MyMod.cfg"
    assert cfg["format"] == "cfg"
    assert cfg["scope"] == "game"
    assert cfg["mod_id"] == ""
    assert cfg["mod_name"] == ""

    json_item = _item_by_path(data["items"], "BepInEx/config/nested/Other.json")
    assert json_item["name"] == "nested/Other.json"
    assert json_item["format"] == "json"

    smapi = _item_by_path(data["items"], "Mods/CoolMod/config.json")
    assert smapi["scope"] == "mod"
    assert smapi["mod_name"] == "CoolMod"
    assert smapi["mod_id"] == "CoolMod"
    assert smapi["name"] == "CoolMod/config.json"
    assert smapi["format"] == "json"

    assert _item_by_path(data["items"], "UserData/MelonPreferences.cfg")["format"] == "cfg"
    assert _item_by_path(data["items"], "Data/SKSE/Plugins/EngineFixes.toml")["format"] == "toml"
    assert _item_by_path(data["items"], "ReShade.ini")["format"] == "ini"


def test_callable_e2e_read_config_and_text(seeded, plugin):
    data = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cfg = _item_by_path(data["items"], "BepInEx/config/MyMod.cfg")

    read = _call(
        plugin,
        "read_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cfg["id"]},
    )
    assert set(read) == {"config", "backups", "message"}
    assert read["config"]["id"] == cfg["id"]
    assert read["config"]["path"] == "BepInEx/config/MyMod.cfg"
    assert read["config"]["text"] == "[General]\n## comment\nEnabled = true\n"
    assert "text" not in cfg  # list item 不带文本
    assert read["backups"] == []
    assert read["message"]

    smapi = _item_by_path(data["items"], "Mods/CoolMod/config.json")
    smapi_read = _call(
        plugin,
        "read_tianyi_game_mod_config",
        {"game_id": GAME_ID, "id": smapi["id"]},
    )
    assert smapi_read["config"]["text"] == '{"volume": 0.5}\n'
    assert smapi_read["config"]["scope"] == "mod"
    assert smapi_read["config"]["mod_name"] == "CoolMod"


def test_callable_e2e_save_backup_restore_closure(seeded, plugin, game_root, service, tmp_path):
    state_root = Path(config.DECKY_SEND_DIR)
    rel = "BepInEx/config/MyMod.cfg"
    path = game_root / rel
    original_text = "[General]\n## comment\nEnabled = true\n"
    new_text = "[General]\n## edited\nEnabled = false\nValue = a = b\n"

    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cfg = _item_by_path(listed["items"], rel)
    cid = cfg["id"]

    saved = _call(
        plugin,
        "save_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid, "text": new_text},
    )
    assert set(saved) == {"config", "backup_id", "backup_created", "message"}
    assert saved["backup_created"] is True
    assert saved["backup_id"]
    assert saved["config"]["id"] == cid
    assert saved["config"]["size_bytes"] == len(new_text.encode("utf-8"))
    assert saved["config"]["backup_count"] == 1
    assert "MyMod.cfg" in saved["message"]
    assert path.read_text(encoding="utf-8") == new_text

    # 备份布局：<mods_root>/<game_id>/config_backups/<config_id>/<UTC时间戳>.bak
    backup_dir = state_root / "mod_manager" / GAME_ID / "config_backups" / cid
    backup_path = backup_dir / (saved["backup_id"] + ".bak")
    assert backup_dir.is_dir()
    assert backup_path.is_file()
    assert backup_path.read_text(encoding="utf-8") == original_text
    assert _mode(backup_dir) == 0o700
    assert _mode(backup_dir.parent) == 0o700
    assert _mode(backup_path) == 0o600
    assert _mode(path) == 0o644

    # 保存后立刻刷新：list backup_count / read backups 都能看到新备份。
    refreshed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    assert _item_by_path(refreshed["items"], rel)["backup_count"] == 1
    read_after_save = _call(
        plugin,
        "read_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid},
    )
    assert read_after_save["config"]["text"] == new_text
    assert read_after_save["config"]["backup_count"] == 1
    assert [entry["id"] for entry in read_after_save["backups"]] == [saved["backup_id"]]
    assert set(read_after_save["backups"][0]) == {"id", "created_at", "size_bytes"}
    assert read_after_save["backups"][0]["size_bytes"] == len(original_text.encode("utf-8"))

    # 不传 backup_id = 恢复最新备份。
    restored = _call(
        plugin,
        "restore_tianyi_game_mod_config_backup",
        {"game_id": GAME_ID, "config_id": cid},
    )
    assert set(restored) == {"config", "restored_from", "backup_created", "message"}
    assert restored["restored_from"] == saved["backup_id"]
    assert restored["backup_created"] is True
    assert restored["config"]["backup_count"] == 2
    assert path.read_text(encoding="utf-8") == original_text
    assert "MyMod.cfg" in restored["message"]

    read_after_restore = _call(
        plugin,
        "read_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid},
    )
    assert read_after_restore["config"]["text"] == original_text
    assert len(read_after_restore["backups"]) == 2
    backups_after_restore = read_after_restore["backups"]
    # 最新一条是「恢复前」自动备份的新文本（new_text）。
    newest_id = backups_after_restore[0]["id"]
    assert (backup_dir / (newest_id + ".bak")).read_text(encoding="utf-8") == new_text

    # 指定 backup_id 恢复：用 id 别名 + backups[].id。
    restored_specific = _call(
        plugin,
        "restore_tianyi_game_mod_config_backup",
        {"game_id": GAME_ID, "id": cid, "backup_id": newest_id},
    )
    assert restored_specific["restored_from"] == newest_id
    assert restored_specific["backup_created"] is True
    assert restored_specific["config"]["backup_count"] == 3
    assert path.read_text(encoding="utf-8") == new_text

    final_list = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    assert _item_by_path(final_list["items"], rel)["backup_count"] == 3


def test_callable_e2e_save_reports_json_validation_error(seeded, plugin, game_root):
    rel = "BepInEx/config/nested/Other.json"
    path = game_root / rel
    original_text = path.read_text(encoding="utf-8")
    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cid = _item_by_path(listed["items"], rel)["id"]

    bad_text = '{\n  "enabled": true,\n  "items": [1, 2,],\n}\n'
    message = _call_error(
        plugin,
        "save_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid, "text": bad_text},
    )
    assert "JSON" in message
    assert "行" in message and "列" in message
    assert path.read_text(encoding="utf-8") == original_text

    refreshed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    assert _item_by_path(refreshed["items"], rel)["backup_count"] == 0


def test_callable_e2e_save_reports_cfg_validation_error(seeded, plugin, game_root):
    rel = "BepInEx/config/MyMod.cfg"
    path = game_root / rel
    original_text = path.read_text(encoding="utf-8")
    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cid = _item_by_path(listed["items"], rel)["id"]

    message = _call_error(
        plugin,
        "save_tianyi_game_mod_config",
        {
            "game_id": GAME_ID,
            "config_id": cid,
            "text": "[General]\nEnabled = true\nnot a valid cfg line\n",
        },
    )
    assert "第 3 行" in message
    assert path.read_text(encoding="utf-8") == original_text


def test_callable_e2e_save_rejects_non_text_payload(seeded, plugin, game_root):
    rel = "BepInEx/config/MyMod.cfg"
    path = game_root / rel
    original_text = path.read_text(encoding="utf-8")
    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cid = _item_by_path(listed["items"], rel)["id"]

    message = _call_error(
        plugin,
        "save_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid, "text": None},
    )
    assert "文本字符串" in message
    assert path.read_text(encoding="utf-8") == original_text

    message = _call_error(
        plugin,
        "save_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid, "text": "a\x00b"},
    )
    assert "NUL" in message
    assert path.read_text(encoding="utf-8") == original_text


def test_callable_e2e_unknown_and_malicious_config_ids(seeded, plugin, game_root):
    rel = "BepInEx/config/MyMod.cfg"
    path = game_root / rel
    original_text = path.read_text(encoding="utf-8")
    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cid = _item_by_path(listed["items"], rel)["id"]

    for callable_name, payload in (
        (
            "read_tianyi_game_mod_config",
            {"game_id": GAME_ID, "config_id": "cfg-000000000000"},
        ),
        (
            "save_tianyi_game_mod_config",
            {"game_id": GAME_ID, "config_id": "cfg-000000000000", "text": "x = 1\n"},
        ),
        (
            "restore_tianyi_game_mod_config_backup",
            {"game_id": GAME_ID, "config_id": "cfg-000000000000"},
        ),
    ):
        message = _call_error(plugin, callable_name, payload)
        assert "不存在" in message, (callable_name, message)

    for bad_id in ("../../etc/passwd", str(path), "", "cfg-xyz"):
        for callable_name, payload in (
            ("read_tianyi_game_mod_config", {"game_id": GAME_ID, "config_id": bad_id}),
            (
                "save_tianyi_game_mod_config",
                {"game_id": GAME_ID, "config_id": bad_id, "text": "x = 1\n"},
            ),
            (
                "restore_tianyi_game_mod_config_backup",
                {"game_id": GAME_ID, "config_id": bad_id},
            ),
        ):
            message = _call_error(plugin, callable_name, payload)
            assert message, (callable_name, bad_id)
    assert path.read_text(encoding="utf-8") == original_text

    # 合法 id 但没有备份时，恢复错误可读。
    message = _call_error(
        plugin,
        "restore_tianyi_game_mod_config_backup",
        {"game_id": GAME_ID, "config_id": cid},
    )
    assert "没有可恢复" in message
    assert path.read_text(encoding="utf-8") == original_text


def test_callable_e2e_save_and_restore_validate_backup_id(seeded, plugin, game_root):
    rel = "BepInEx/config/MyMod.cfg"
    path = game_root / rel
    listed = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    cid = _item_by_path(listed["items"], rel)["id"]
    new_text = "[General]\nEnabled = false\n"
    saved = _call(
        plugin,
        "save_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid, "text": new_text},
    )

    message = _call_error(
        plugin,
        "restore_tianyi_game_mod_config_backup",
        {"game_id": GAME_ID, "config_id": cid, "backup_id": "../outside"},
    )
    assert "备份 id 非法" in message
    assert path.read_text(encoding="utf-8") == new_text

    message = _call_error(
        plugin,
        "restore_tianyi_game_mod_config_backup",
        {"game_id": GAME_ID, "config_id": cid, "backup_id": "20200101T000000000000Z"},
    )
    assert "备份不存在" in message
    assert path.read_text(encoding="utf-8") == new_text

    read = _call(
        plugin,
        "read_tianyi_game_mod_config",
        {"game_id": GAME_ID, "config_id": cid},
    )
    assert [entry["id"] for entry in read["backups"]] == [saved["backup_id"]]


def test_callable_e2e_empty_game_succeeds_with_empty_items(installed, plugin, game_root):
    data = _call(plugin, "list_tianyi_game_mod_configs", {"game_id": GAME_ID})
    assert set(data) == {"game_id", "game_root", "items", "warnings", "message"}
    assert data["items"] == []
    assert data["warnings"] == []
    assert data["message"]
    assert data["game_root"] == os.path.realpath(str(game_root))


def test_service_e2e_list_and_read_direct(seeded, service, game_root):
    """service 方法直接调用也返回同样的数据形状（callable 之外的入口）。"""
    listed = asyncio.run(service.list_game_mod_configs(GAME_ID))
    assert set(listed) == {"game_id", "game_root", "items", "warnings", "message"}
    assert listed["game_id"] == GAME_ID
    assert listed["game_root"] == os.path.realpath(str(game_root))
    assert {item["path"] for item in listed["items"]} == EXPECTED_PATHS
    cfg = _item_by_path(listed["items"], "BepInEx/config/MyMod.cfg")

    read = asyncio.run(service.read_game_mod_config(GAME_ID, cfg["id"]))
    assert set(read) == {"config", "backups", "message"}
    assert read["config"]["text"] == "[General]\n## comment\nEnabled = true\n"

    with pytest.raises(ValueError, match="不存在"):
        asyncio.run(service.read_game_mod_config(GAME_ID, "cfg-000000000000"))
    with pytest.raises(ValueError, match="非法"):
        asyncio.run(service.read_game_mod_config(GAME_ID, "../../etc/passwd"))
