"""游戏启动配置中心（功能 7）测试。

覆盖：
- game_profiles 存储：原子写/权限/损坏回退/上限/字段规范化/env 解析；
- callable 返回结构、部分更新、重置；
- PC 已安装应用：LaunchOptions(token+args)、per-game Proton、重启标记；
- 模拟器已安装应用：wrapper 写入 extra_args/env（shlex.quote）；
- 未安装仅保存；安装流程与扫描补快捷方式时自动应用；
- LaunchOptions 带参数后，卸载/匹配/去重仍按 token 工作。

全部使用 tmp_path，不联网、不触碰真实 Steam / 用户目录。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shlex
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import game_profiles
import main
import steam_shortcuts as sc
import tianyi_service as svc_module
import installed_flow
import profiles_flow
import install_flow
import install_post_flow
import vdf
from emulator_manager import create_launch_wrapper
from game_catalog import GameCatalogEntry
from tianyi_service import TianyiService
from tianyi_store import TianyiInstalledGame, TianyiTaskRecord

STEAM64 = "76561198000000000"


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


class _FakePlugin:
    def __init__(self, downloads_dir: Path):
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
            if str(entry.game_id) == str(game_id):
                return entry
        return None


def _entry(
    game_id: str = "game-1",
    title: str = "Demo Game",
    *,
    platform: str = "pc",
    openpath: str = "",
    executable_name: str = "",
) -> GameCatalogEntry:
    return GameCatalogEntry(
        game_id=game_id,
        title=title,
        category_parent="",
        categories="",
        down_url="",
        pwd="",
        openpath=openpath,
        size_bytes=1024,
        size_text="1 KB",
        platform=platform,
        executable_name=executable_name,
    )


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态/置文件都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    instance.catalog = _FakeCatalog([])
    return instance


@pytest.fixture()
def plugin(service):
    instance = main.Plugin()
    instance.tianyi_service = service
    return instance


def _make_install_dir(tmp_path: Path, game_id: str = "game-1", exe_name: str = "Demo.exe") -> Path:
    install = tmp_path / "Games" / game_id
    (install / "bin").mkdir(parents=True, exist_ok=True)
    (install / "bin" / exe_name).write_bytes(b"MZ fake exe")
    return install


def _install_record(
    service: TianyiService,
    install_path: Path,
    *,
    game_id: str = "game-1",
    platform: str = "pc",
    emulator: str = "",
    rom_path: str = "",
    launcher_path: str = "",
) -> TianyiInstalledGame:
    record = TianyiInstalledGame(
        game_id=game_id,
        game_title="Demo Game",
        install_path=str(install_path),
        source_path=str(install_path),
        platform=platform,
        emulator=emulator,
        rom_path=rom_path,
        launcher_path=launcher_path,
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _profile_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "game_profiles.json"


# ---------------------------------------------------------------------------
# game_profiles 存储
# ---------------------------------------------------------------------------


def test_store_roundtrip_atomic_permissions(tmp_path):
    path = _profile_path(tmp_path)
    profile = game_profiles.upsert_profile(
        "g-1",
        launch_args="--foo",
        env={"A": "1"},
        proton_tool="proton_experimental",
        notes="hello",
        path=str(path),
    )
    assert profile["launch_args"] == "--foo"
    assert profile["env"] == {"A": "1"}
    assert profile["proton_tool"] == "proton_experimental"
    assert profile["notes"] == "hello"
    assert profile["updated_at"] > 0

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["profiles"]["g-1"]["env"] == {"A": "1"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    # 原子写不会留下临时文件
    assert list(path.parent.glob(".game_profiles_*")) == []

    loaded = game_profiles.get_profile("g-1", path=str(path))
    assert loaded["notes"] == "hello"
    assert game_profiles.has_profile(loaded) is True

    assert game_profiles.delete_profile("g-1", path=str(path)) is True
    assert game_profiles.get_profile("g-1", path=str(path))["updated_at"] == 0


def test_store_corrupt_and_invalid_structure_falls_back_empty(tmp_path):
    path = _profile_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text("{not json", encoding="utf-8")
    assert game_profiles.load(str(path)) == {"version": 1, "profiles": {}}
    assert game_profiles.get_profile("g", path=str(path))["launch_args"] == ""

    path.write_text(json.dumps({"version": 1, "profiles": []}), encoding="utf-8")
    assert game_profiles.load(str(path))["profiles"] == {}

    # 单条坏记录被丢弃，好记录保留
    path.write_text(
        json.dumps({"version": 1, "profiles": {"ok": {"launch_args": "--x"}, "bad": "nope"}}),
        encoding="utf-8",
    )
    loaded = game_profiles.load(str(path))
    assert list(loaded["profiles"]) == ["ok"]


def test_normalize_profile_limits_and_invalid_values():
    long_args = "a" * 3000
    long_notes = "b" * 3000
    env = {"GOOD": "v" * 800 + "\x00tail", "1BAD": "x", "A-B": "y"}
    env.update({f"K{index}": "v" for index in range(40)})
    raw = game_profiles.normalize_profile(
        {
            "game_id": "x" * 500,
            "launch_args": long_args,
            "emulator_args": long_args,
            "env": env,
            "notes": long_notes,
            "proton_tool": "bad tool!",
        },
        "g",
    )
    assert raw["game_id"] == "x" * game_profiles.MAX_GAME_ID
    assert len(raw["launch_args"]) == game_profiles.MAX_LAUNCH_ARGS
    assert len(raw["emulator_args"]) == game_profiles.MAX_EMULATOR_ARGS
    assert len(raw["notes"]) == game_profiles.MAX_NOTES
    assert len(raw["env"]) == game_profiles.MAX_ENV_ITEMS
    assert "1BAD" not in raw["env"] and "A-B" not in raw["env"]
    assert "\x00" not in raw["env"]["GOOD"]
    assert len(raw["env"]["GOOD"]) <= game_profiles.MAX_ENV_VALUE
    # 非法 Proton 工具回退 auto
    assert raw["proton_tool"] == "auto"
    assert game_profiles.normalize_proton_tool("none") == "none"
    assert game_profiles.normalize_proton_tool("skip") == "skip"
    assert game_profiles.normalize_proton_tool("") == "auto"
    assert game_profiles.normalize_proton_tool("proton_9.0-2") == "proton_9.0-2"
    assert game_profiles.normalize_proton_tool("x" * 200) == "auto"
    assert game_profiles.normalize_proton_tool("工具") == "auto"


def test_parse_env_accepts_dict_and_string():
    assert game_profiles.parse_env({"A": "1", "B": 2}) == {"A": "1", "B": "2"}
    assert game_profiles.parse_env("A=1\nB=2\n# comment\nbroken line\nC = x y") == {
        "A": "1",
        "B": "2",
        "C": "x y",
    }
    assert game_profiles.parse_env("export D=4") == {"D": "4"}
    assert game_profiles.parse_env("1BAD=x\nA-B=y\nGOOD_OK=z") == {"GOOD_OK": "z"}
    too_many = "\n".join(f"K{index}={index}" for index in range(40))
    parsed = game_profiles.parse_env(too_many)
    assert len(parsed) == game_profiles.MAX_ENV_ITEMS
    assert list(parsed)[0] == "K0"
    assert game_profiles.parse_env(None) == {}


def test_store_max_profiles_pruned(tmp_path):
    path = _profile_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    profiles = {
        f"g{index}": {"game_id": f"g{index}", "launch_args": "--x", "updated_at": index}
        for index in range(5001)
    }
    path.write_text(json.dumps({"version": 1, "profiles": profiles}), encoding="utf-8")
    loaded = game_profiles.load(str(path))
    assert len(loaded["profiles"]) == game_profiles.MAX_PROFILES

    game_profiles.upsert_profile("g-new", launch_args="--y", path=str(path))
    loaded = game_profiles.load(str(path))
    assert len(loaded["profiles"]) == game_profiles.MAX_PROFILES
    assert "g-new" in loaded["profiles"]
    # 最旧（updated_at 最小）的记录被淘汰
    assert "g0" not in loaded["profiles"]


def test_default_profile_kept_but_has_profile_false(tmp_path):
    path = _profile_path(tmp_path)
    profile = game_profiles.upsert_profile("g-1", path=str(path))
    assert profile["updated_at"] > 0, "空配置也保留记录/时间戳"
    assert game_profiles.has_profile(profile) is False
    stored = game_profiles.load(str(path))["profiles"]
    assert "g-1" in stored

    # 部分字段更新保留其它字段
    game_profiles.upsert_profile("g-1", launch_args="--a", path=str(path))
    updated = game_profiles.upsert_profile("g-1", notes="n", path=str(path))
    assert updated["launch_args"] == "--a"
    assert updated["notes"] == "n"
    assert updated["updated_at"] >= profile["updated_at"]
    # 空字符串显式清空
    cleared = game_profiles.upsert_profile("g-1", launch_args="", path=str(path))
    assert cleared["launch_args"] == ""
    assert cleared["notes"] == "n"


# ---------------------------------------------------------------------------
# 模拟器启动脚本扩展
# ---------------------------------------------------------------------------


def test_create_launch_wrapper_extra_args_and_env(tmp_path):
    wrapper = tmp_path / "launch.sh"
    create_launch_wrapper(
        command=["/usr/bin/mgba"],
        rom_path="/roms/a b.gba",
        wrapper_path=str(wrapper),
        platform_name="gba",
        extra_args=["--fullscreen", "--title=hello world"],
        env={"CUSTOM_ENV": "a b'c", "1BAD-KEY": "ignored"},
    )
    text = wrapper.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
    # 额外参数逐个用 shlex.quote 写入 exec 行
    assert shlex.quote("--title=hello world") in text
    assert "--fullscreen" in text
    # 环境变量同样 shlex.quote
    quoted_value = shlex.quote("a b'c")
    assert f"export CUSTOM_ENV={quoted_value}" in text
    assert "1BAD-KEY" not in text
    assert os.access(wrapper, os.X_OK)

    # extra_args 传字符串时按 shell 规则切分
    wrapper2 = tmp_path / "launch2.sh"
    create_launch_wrapper(
        command=["/usr/bin/mgba"],
        rom_path="/roms/a.gba",
        wrapper_path=str(wrapper2),
        extra_args="--a 'b c'",
    )
    text2 = wrapper2.read_text(encoding="utf-8")
    assert shlex.quote("b c") in text2


def test_create_launch_wrapper_default_unchanged(tmp_path):
    wrapper = tmp_path / "launch.sh"
    create_launch_wrapper(
        command=["/usr/bin/mgba"],
        rom_path="/roms/a.gba",
        wrapper_path=str(wrapper),
    )
    text = wrapper.read_text(encoding="utf-8")
    assert "export " not in text
    assert "exec /usr/bin/mgba -f /roms/a.gba" in text


# ---------------------------------------------------------------------------
# callable 结构 / 未安装保存 / 重置
# ---------------------------------------------------------------------------


def _expected_data_keys() -> set:
    return {
        "game_id",
        "platform",
        "emulator",
        "installed",
        "has_profile",
        "launch_args",
        "emulator_args",
        "env",
        "proton_tool",
        "notes",
        "updated_at",
        "applied",
        "requires_steam_restart",
        "message",
    }


def test_callable_signatures():
    assert list(inspect.signature(main.Plugin.get_tianyi_game_profile).parameters) == [
        "self",
        "payload",
        "game_id",
    ]
    assert list(inspect.signature(main.Plugin.update_tianyi_game_profile).parameters) == [
        "self",
        "payload",
        "game_id",
        "launch_args",
        "emulator_args",
        "env",
        "proton_tool",
        "notes",
    ]
    assert list(inspect.signature(main.Plugin.reset_tianyi_game_profile).parameters) == [
        "self",
        "payload",
        "game_id",
    ]


def test_callable_uninstalled_save_and_get(plugin, service, tmp_path):
    service.catalog = _FakeCatalog([_entry("gba-1", "Demo GBA", platform="gba")])

    response = asyncio.run(plugin.get_tianyi_game_profile(payload={"game_id": "gba-1"}))
    assert response["status"] == "success"
    data = response["data"]
    assert set(data) == _expected_data_keys()
    assert data["game_id"] == "gba-1"
    assert data["platform"] == "gba"
    assert data["emulator"] == "mgba"
    assert data["installed"] is False
    assert data["has_profile"] is False
    assert data["env"] == {}
    assert data["proton_tool"] == "auto"
    assert data["applied"] is False
    assert data["requires_steam_restart"] is False

    updated = asyncio.run(
        plugin.update_tianyi_game_profile(
            payload={
                "game_id": "gba-1",
                "launch_args": "--windowed",
                "emulator_args": "--fullscreen --scale 2",
                "env": "A=1\nB=two",
                "proton_tool": "none",
                "notes": "备注",
            }
        )
    )
    assert updated["status"] == "success"
    data = updated["data"]
    assert data["has_profile"] is True
    assert data["installed"] is False
    assert data["applied"] is False
    assert data["requires_steam_restart"] is False
    assert "安装后自动生效" in data["message"]
    assert data["launch_args"] == "--windowed"
    assert data["emulator_args"] == "--fullscreen --scale 2"
    assert data["env"] == {"A": "1", "B": "two"}
    assert data["proton_tool"] == "none"
    assert data["notes"] == "备注"
    assert data["updated_at"] > 0
    # 已落盘
    stored = game_profiles.get_profile("gba-1", path=str(_profile_path(tmp_path)))
    assert stored["env"] == {"A": "1", "B": "two"}

    fetched = asyncio.run(plugin.get_tianyi_game_profile(payload={"game_id": "gba-1"}))
    assert fetched["data"]["launch_args"] == "--windowed"

    reset = asyncio.run(plugin.reset_tianyi_game_profile(payload={"game_id": "gba-1"}))
    assert reset["status"] == "success"
    assert reset["data"]["has_profile"] is False
    assert reset["data"]["launch_args"] == ""
    assert "已删除启动配置" in reset["data"]["message"]
    assert game_profiles.get_profile("gba-1", path=str(_profile_path(tmp_path)))["updated_at"] == 0


def test_callable_partial_update_keeps_other_fields(plugin, service):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    asyncio.run(plugin.update_tianyi_game_profile(payload={"game_id": "g1", "launch_args": "--a"}))
    data = asyncio.run(
        plugin.update_tianyi_game_profile(payload={"game_id": "g1", "notes": "only notes"})
    )["data"]
    assert data["launch_args"] == "--a"
    assert data["notes"] == "only notes"

    cleared = asyncio.run(
        plugin.update_tianyi_game_profile(payload={"game_id": "g1", "launch_args": ""})
    )["data"]
    assert cleared["launch_args"] == ""


def test_callable_missing_game_id_returns_error(plugin):
    response = asyncio.run(plugin.get_tianyi_game_profile(payload={}))
    assert response["status"] == "error"
    assert response["data"] == {}
    assert "game_id" in response["message"]

    updated = asyncio.run(plugin.update_tianyi_game_profile(payload={}, game_id=""))
    assert updated["status"] == "error"

    reset = asyncio.run(plugin.reset_tianyi_game_profile(game_id=""))
    assert reset["status"] == "error"


# ---------------------------------------------------------------------------
# PC 已安装应用
# ---------------------------------------------------------------------------


def test_pc_apply_token_args_and_proton(service, tmp_path, monkeypatch):
    entry = _entry("game-1", "Demo Game", openpath="bin/Demo.exe")
    service.catalog = _FakeCatalog([entry])
    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")
    service.store.settings.proton_tool = "proton_9.0"
    asyncio.run(asyncio.to_thread(service.store.save))

    calls = {}

    async def _fake_update(*, game_id, launch_options, proton_tool):
        calls["game_id"] = game_id
        calls["launch_options"] = launch_options
        calls["proton_tool"] = proton_tool
        return {"ok": True, "action": "updated", "proton": {"ok": True, "tool": proton_tool}}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _fake_update)

    data = asyncio.run(
        service.update_game_profile("game-1", launch_args="--windowed -lang zh", proton_tool="auto")
    )
    assert data["applied"] is True
    assert data["requires_steam_restart"] is True
    assert data["installed"] is True
    assert data["has_profile"] is True
    assert "重启 Steam" in data["message"]
    assert calls["game_id"] == "game-1"
    assert calls["launch_options"] == "freedeckcy:tianyi:game-1 --windowed -lang zh"
    # proton_tool=auto 时用全局设置
    assert calls["proton_tool"] == "proton_9.0"

    # 显式 none / 具体工具名直接透传
    asyncio.run(service.update_game_profile("game-1", proton_tool="none"))
    assert calls["proton_tool"] == "none"
    asyncio.run(service.update_game_profile("game-1", proton_tool="proton_custom"))
    assert calls["proton_tool"] == "proton_custom"
    # 应用成功后登记重启提示，详情页重新打开时能显示「需要重启 Steam」
    assert service._steam_restart_pending.get("pending") is True
    assert service._steam_restart_pending.get("game_id") == "game-1"


def test_pc_apply_shortcut_missing_reports_not_applied(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("game-1")])
    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")

    async def _fake_update(**kwargs):
        return {"ok": False, "message": "未找到对应 freedeckCY 快捷方式，无法应用启动配置"}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _fake_update)

    data = asyncio.run(service.update_game_profile("game-1", launch_args="--a"))
    assert data["has_profile"] is True
    assert data["applied"] is False
    assert data["requires_steam_restart"] is False
    assert "应用失败" in data["message"]
    assert "未找到对应" in data["message"]


def test_pc_apply_without_executable_reports_not_applied(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("game-1")])
    install = tmp_path / "Games" / "game-1"
    install.mkdir(parents=True)
    _install_record(service, install, game_id="game-1")

    called = []

    async def _fake_update(**kwargs):
        called.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _fake_update)

    data = asyncio.run(service.update_game_profile("game-1", launch_args="--a"))
    assert data["applied"] is False
    assert called == []
    assert "可执行文件" in data["message"]


def test_pc_reset_restores_token_only_and_global_proton(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("game-1")])
    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")
    service.store.settings.proton_tool = "proton_global"
    asyncio.run(asyncio.to_thread(service.store.save))

    calls = []

    async def _fake_update(*, game_id, launch_options, proton_tool):
        calls.append({"launch_options": launch_options, "proton_tool": proton_tool})
        return {"ok": True, "proton": {"ok": True, "tool": proton_tool}}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _fake_update)

    asyncio.run(service.update_game_profile("game-1", launch_args="--a", proton_tool="proton_x"))
    assert calls[-1]["launch_options"] == "freedeckcy:tianyi:game-1 --a"
    assert calls[-1]["proton_tool"] == "proton_x"

    data = asyncio.run(service.reset_game_profile("game-1"))
    assert data["has_profile"] is False
    assert data["applied"] is True
    assert data["requires_steam_restart"] is True
    assert calls[-1]["launch_options"] == "freedeckcy:tianyi:game-1"
    assert calls[-1]["proton_tool"] == "proton_global"
    assert "已恢复默认启动选项" in data["message"]


# ---------------------------------------------------------------------------
# 模拟器已安装应用
# ---------------------------------------------------------------------------


def _emulator_service_setup(service, tmp_path, monkeypatch, *, platform="gba", game_id="gba-1"):
    entry = _entry(game_id, "Demo GBA", platform=platform)
    service.catalog = _FakeCatalog([entry])
    install = tmp_path / "Games" / game_id
    install.mkdir(parents=True, exist_ok=True)
    rom = install / "demo.gba"
    rom.write_bytes(b"rom")
    record = _install_record(
        service,
        install,
        game_id=game_id,
        platform=platform,
        emulator="mgba",
        rom_path=str(rom),
    )

    async def _fake_ensure(platform_name, plugin_dir="", *, allow_download=True):
        return ["/usr/bin/mgba"]

    monkeypatch.setattr(profiles_flow, "ensure_emulator", _fake_ensure)
    return record, install, rom


def test_emulator_apply_writes_wrapper_args_env(service, tmp_path, monkeypatch):
    record, install, rom = _emulator_service_setup(service, tmp_path, monkeypatch)
    captured = {}

    def _fake_wrapper(**kwargs):
        captured.update(kwargs)
        wrapper = Path(kwargs["wrapper_path"])
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        return str(wrapper)

    monkeypatch.setattr(profiles_flow, "create_launch_wrapper", _fake_wrapper)

    data = asyncio.run(
        service.update_game_profile(
            "gba-1",
            emulator_args="--fullscreen --scale 2",
            env={"GBA_ENV": "a b", "SECOND": "2"},
        )
    )
    assert data["applied"] is True
    assert data["requires_steam_restart"] is False
    assert data["platform"] == "gba"
    assert data["emulator"] == "mgba"
    assert captured["platform_name"] == "gba"
    assert captured["rom_path"] == os.path.realpath(rom)
    assert captured["wrapper_path"] == str(install / "launch-freedeckcy.sh")
    assert captured["extra_args"] == "--fullscreen --scale 2"
    assert captured["env"] == {"GBA_ENV": "a b", "SECOND": "2"}
    assert record.launcher_path == str(install / "launch-freedeckcy.sh")
    assert "下次启动生效" in data["message"]


def test_emulator_apply_real_wrapper_contains_quoted_env_and_args(service, tmp_path, monkeypatch):
    _emulator_service_setup(service, tmp_path, monkeypatch)
    service.catalog = _FakeCatalog([_entry("gba-1", "Demo GBA", platform="gba")])
    record = service.store.installed_games[0]

    data = asyncio.run(
        service.update_game_profile(
            "gba-1",
            emulator_args="--title='hello world'",
            env={"GBA_ENV": "x y", "EMPTY": ""},
        )
    )
    assert data["applied"] is True
    text = Path(record.launcher_path).read_text(encoding="utf-8")
    assert "#!/usr/bin/env bash" in text
    assert shlex.quote("hello world") in text or "--title=" in text
    assert f"export GBA_ENV={shlex.quote('x y')}" in text
    assert f"export EMPTY={shlex.quote('')}" in text


def test_emulator_apply_3ds_cia_not_supported(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("3ds-1", "Demo 3DS", platform="3ds")])
    install = tmp_path / "Games" / "3ds-1"
    install.mkdir(parents=True)
    record = _install_record(service, install, game_id="3ds-1", platform="3ds", emulator="azahar")

    async def _fake_ensure(*args, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("3DS CIA 场景不应调用 ensure_emulator")

    monkeypatch.setattr(profiles_flow, "ensure_emulator", _fake_ensure)

    data = asyncio.run(service.update_game_profile("3ds-1", emulator_args="--x"))
    assert data["has_profile"] is True
    assert data["applied"] is False
    assert "3DS CIA" in data["message"]
    assert record.launcher_path == ""


def test_emulator_apply_refuses_unsafe_wrapper_path(service, tmp_path, monkeypatch):
    _emulator_service_setup(service, tmp_path, monkeypatch)
    record = service.store.installed_games[0]
    outside = tmp_path / "outside-launch.sh"
    outside.write_text("#!/bin/sh\n", encoding="utf-8")
    record.launcher_path = str(outside)

    data = asyncio.run(service.update_game_profile("gba-1", emulator_args="--x"))
    assert data["applied"] is False
    assert "拒绝重写" in data["message"]
    assert outside.read_text(encoding="utf-8") == "#!/bin/sh\n"


def test_emulator_apply_missing_rom(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("gba-1", "Demo GBA", platform="gba")])
    install = tmp_path / "Games" / "gba-1"
    install.mkdir(parents=True)
    _install_record(service, install, game_id="gba-1", platform="gba", emulator="mgba")

    data = asyncio.run(service.update_game_profile("gba-1", emulator_args="--x"))
    assert data["applied"] is False
    assert "ROM" in data["message"]


def test_emulator_reset_rewrites_default_wrapper(service, tmp_path, monkeypatch):
    _emulator_service_setup(service, tmp_path, monkeypatch)
    captured = {}

    def _fake_wrapper(**kwargs):
        captured.update(kwargs)
        return str(kwargs["wrapper_path"])

    monkeypatch.setattr(profiles_flow, "create_launch_wrapper", _fake_wrapper)
    asyncio.run(service.update_game_profile("gba-1", emulator_args="--fullscreen", env={"A": "1"}))
    assert captured["extra_args"] == "--fullscreen"

    data = asyncio.run(service.reset_game_profile("gba-1"))
    assert data["has_profile"] is False
    assert data["applied"] is True
    assert data["requires_steam_restart"] is False
    assert captured["extra_args"] == ""
    assert captured["env"] == {}


# ---------------------------------------------------------------------------
# 安装流程自动应用
# ---------------------------------------------------------------------------


def _task(
    game_id: str,
    *,
    platform: str = "pc",
    openpath: str = "",
    title: str = "Demo Game",
) -> TianyiTaskRecord:
    return TianyiTaskRecord(
        task_id=f"task-{game_id}",
        gid="gid",
        game_id=game_id,
        game_title=title,
        share_code="code",
        share_id="share",
        file_id="file",
        file_name="demo.zip",
        download_dir="/tmp",
        local_path="",
        status="completed",
        progress=1.0,
        speed=0,
        platform=platform,
        openpath=openpath,
    )


def test_install_pc_auto_applies_profile(service, tmp_path, monkeypatch):
    entry = _entry("game-1", "Demo Game", openpath="bin/Demo.exe")
    service.catalog = _FakeCatalog([entry])
    install = _make_install_dir(tmp_path, "game-1")
    asyncio.run(
        service.update_game_profile(
            "game-1",
            launch_args="--foo bar",
            proton_tool="proton_custom",
        )
    )
    captured = {}

    async def _fake_add(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "appid_unsigned": 321}

    async def _no_cover(**kwargs):
        return {}

    monkeypatch.setattr(install_post_flow, "add_or_update_tianyi_shortcut", _fake_add)
    monkeypatch.setattr(service, "resolve_catalog_cover", _no_cover)

    result = asyncio.run(
        service._auto_register_task_to_steam(
            task=_task("game-1", openpath="bin/Demo.exe"),
            target_dir=str(install),
        )
    )
    assert result["ok"] is True
    assert captured["launch_options"] == "freedeckcy:tianyi:game-1 --foo bar"
    assert captured["proton_tool"] == "proton_custom"
    assert captured["exe_path"].endswith("Demo.exe")


def test_install_pc_without_profile_uses_global_proton(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("game-2", "Demo 2", openpath="bin/Demo.exe")])
    install = _make_install_dir(tmp_path, "game-2")
    service.store.settings.proton_tool = "proton_global"
    captured = {}

    async def _fake_add(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "appid_unsigned": 322}

    async def _no_cover(**kwargs):
        return {}

    monkeypatch.setattr(install_post_flow, "add_or_update_tianyi_shortcut", _fake_add)
    monkeypatch.setattr(service, "resolve_catalog_cover", _no_cover)

    asyncio.run(
        service._auto_register_task_to_steam(
            task=_task("game-2", openpath="bin/Demo.exe"),
            target_dir=str(install),
        )
    )
    assert captured["launch_options"] == "freedeckcy:tianyi:game-2"
    assert captured["proton_tool"] == "proton_global"


def test_install_emulator_auto_applies_profile(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("gba-1", "Demo GBA", platform="gba")])
    install = tmp_path / "Games" / "gba-1"
    install.mkdir(parents=True)
    rom = install / "demo.gba"
    rom.write_bytes(b"rom")
    asyncio.run(
        service.update_game_profile(
            "gba-1",
            emulator_args="--fullscreen --scale 3",
            env={"GBA_ENV": "yes"},
        )
    )
    captured_wrapper = {}
    captured_add = {}

    def _fake_find_rom(*args, **kwargs):
        return str(rom)

    async def _fake_ensure(*args, **kwargs):
        return ["/usr/bin/mgba"]

    def _fake_setup(*args, **kwargs):
        return []

    def _fake_wrapper(**kwargs):
        captured_wrapper.update(kwargs)
        return str(kwargs["wrapper_path"])

    async def _fake_add(**kwargs):
        captured_add.update(kwargs)
        return {"ok": True, "appid_unsigned": 400}

    async def _no_cover(**kwargs):
        return {}

    monkeypatch.setattr(install_post_flow, "find_rom_file", _fake_find_rom)
    monkeypatch.setattr(install_post_flow, "ensure_emulator", _fake_ensure)
    monkeypatch.setattr(install_post_flow, "setup_emulator", _fake_setup)
    monkeypatch.setattr(install_post_flow, "create_launch_wrapper", _fake_wrapper)
    monkeypatch.setattr(install_post_flow, "add_or_update_tianyi_shortcut", _fake_add)
    monkeypatch.setattr(service, "resolve_catalog_cover", _no_cover)

    result = asyncio.run(
        service._auto_register_task_to_steam(
            task=_task("gba-1", platform="gba", openpath="demo.gba"),
            target_dir=str(install),
        )
    )
    assert result["ok"] is True
    assert captured_wrapper["platform_name"] == "gba"
    assert captured_wrapper["extra_args"] == "--fullscreen --scale 3"
    assert captured_wrapper["env"] == {"GBA_ENV": "yes"}
    # 模拟器快捷方式仍只写 token（参数在 wrapper 里）
    assert captured_add["launch_options"] == "freedeckcy:tianyi:gba-1"
    assert captured_add["proton_tool"] == "none"


def test_scan_recovery_applies_pc_profile(service, tmp_path, monkeypatch):
    install_root = tmp_path / "Games"
    entry = _entry("game-1", "Demo Game", openpath="bin/Demo.exe")
    service.catalog = _FakeCatalog([entry])
    service.store.settings.install_dir = str(install_root)
    asyncio.run(asyncio.to_thread(service.store.save))

    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")
    # 记录存在但没有 AppID，走扫描第二遍补快捷方式；此处避免真实写 Steam。
    async def _noop_update(**kwargs):
        return {"ok": False, "message": "test: skip"}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _noop_update)
    asyncio.run(
        service.update_game_profile("game-1", launch_args="--scan-arg", proton_tool="proton_scan")
    )
    captured = {}

    def _fake_list_all():
        return {"ok": True, "rows": []}

    async def _fake_add(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "appid_unsigned": 555}

    monkeypatch.setattr(svc_module, "list_all_shortcuts_sync", _fake_list_all)
    monkeypatch.setattr(installed_flow, "add_or_update_tianyi_shortcut", _fake_add)

    result = asyncio.run(service.scan_installed_games())
    assert result["steam_recovered_count"] == 1
    assert captured["launch_options"] == "freedeckcy:tianyi:game-1 --scan-arg"
    assert captured["proton_tool"] == "proton_scan"


# ---------------------------------------------------------------------------
# Steam 快捷方式兼容（带参数 LaunchOptions）
# ---------------------------------------------------------------------------


def _account_id() -> str:
    return str(int(STEAM64) & 0xFFFFFFFF)


@pytest.fixture()
def fake_steam(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FREEDECKCY_STEAM_ROOT", raising=False)

    root = home / ".steam" / "steam"
    (root / "steamapps").mkdir(parents=True)
    user_id = _account_id()
    (root / "userdata" / user_id / "config").mkdir(parents=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "loginusers.vdf").write_text(
        f'"users"\n{{\n\t"{STEAM64}"\n\t{{\n\t\t"MostRecent"\t\t"1"\n\t}}\n}}\n',
        encoding="utf-8",
    )
    (root / "config" / "config.vdf").write_text(
        '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n'
        '\t\t\t{\n\t\t\t\t"CompatToolMapping"\n\t\t\t\t{\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n',
        encoding="utf-8",
    )
    return root, user_id


def _make_exe(tmp_path: Path) -> Path:
    exe = tmp_path / "DemoGame" / "Demo.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    return exe


def _read_shortcuts(root: Path, user_id: str) -> dict:
    path = root / "userdata" / user_id / "config" / "shortcuts.vdf"
    return vdf.binary_loads(path.read_bytes())


def test_shortcut_tokens_first_segment():
    assert sc._shortcut_tokens({"LaunchOptions": "freedeckcy:tianyi:abc --foo bar"}) == ["abc"]
    assert sc._shortcut_tokens({"DevkitGameID": "abc"}) == ["abc"]
    assert sc._shortcut_tokens(
        {"LaunchOptions": "freedeckcy:tianyi:abc --foo", "DevkitGameID": "abc"}
    ) == ["abc"]
    assert sc._shortcut_tokens({"LaunchOptions": "--user-args"}) == ["--user-args"]


def test_update_shortcut_launch_keeps_other_fields(fake_steam, tmp_path):
    root, user_id = fake_steam
    exe = _make_exe(tmp_path)
    asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="3001",
            display_name="Demo",
            exe_path=str(exe),
            launch_options="freedeckcy:tianyi:3001",
            proton_tool="none",
        )
    )
    # 模拟用户自定义字段，验证 update 不会覆盖它们
    config_dir = root / "userdata" / user_id / "config"
    payload = vdf.binary_loads((config_dir / "shortcuts.vdf").read_bytes())
    entry = list(payload["shortcuts"].values())[0]
    entry["AppName"] = "Custom Name"
    entry["icon"] = "/grid/custom.png"
    (config_dir / "shortcuts.vdf").write_bytes(vdf.binary_dumps(payload))
    original_exe = entry["exe"]

    result = asyncio.run(
        sc.update_tianyi_shortcut_launch(
            game_id="3001",
            launch_options="freedeckcy:tianyi:3001 --windowed -novid",
            proton_tool="none",
        )
    )
    assert result["ok"] is True, result
    assert result["action"] == "updated"

    payload = _read_shortcuts(root, user_id)
    entry = list(payload["shortcuts"].values())[0]
    assert entry["LaunchOptions"] == "freedeckcy:tianyi:3001 --windowed -novid"
    assert entry["DevkitGameID"] == "3001"
    assert entry["AppName"] == "Custom Name"
    assert entry["icon"] == "/grid/custom.png"
    assert entry["exe"] == original_exe
    assert result["launch_options"] == "freedeckcy:tianyi:3001 --windowed -novid"

    # 幂等：再次应用同参数不重写
    again = asyncio.run(
        sc.update_tianyi_shortcut_launch(
            game_id="3001",
            launch_options="freedeckcy:tianyi:3001 --windowed -novid",
            proton_tool="none",
        )
    )
    assert again["ok"] is True
    assert again["action"] == "unchanged"


def test_update_shortcut_launch_missing_returns_not_ok(fake_steam, tmp_path):
    result = asyncio.run(
        sc.update_tianyi_shortcut_launch(
            game_id="missing",
            launch_options="freedeckcy:tianyi:missing --a",
            proton_tool="none",
        )
    )
    assert result["ok"] is False
    assert result["launch_options"] == "freedeckcy:tianyi:missing --a"
    assert "未找到" in result["message"]


def test_update_shortcut_launch_writes_proton_mapping(fake_steam, tmp_path):
    root, user_id = fake_steam
    exe = _make_exe(tmp_path)
    asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="3002",
            display_name="Demo 2",
            exe_path=str(exe),
            launch_options="freedeckcy:tianyi:3002",
            proton_tool="none",
        )
    )
    result = asyncio.run(
        sc.update_tianyi_shortcut_launch(
            game_id="3002",
            launch_options="freedeckcy:tianyi:3002 --arg",
            proton_tool="proton_experimental",
        )
    )
    assert result["ok"] is True
    app_id = int(result["appid_unsigned"])
    config_text = (root / "config" / "config.vdf").read_text(encoding="utf-8")
    assert str(app_id) in config_text
    assert "proton_experimental" in config_text
    assert result["proton"]["ok"] is True
    # 写前备份沿用现有机制
    assert list((root / "userdata" / user_id / "config").glob("shortcuts.vdf.freedeckcy-bak-*"))


def test_remove_and_resolve_still_match_with_args(fake_steam, tmp_path):
    root, user_id = fake_steam
    exe = _make_exe(tmp_path)
    asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="3003",
            display_name="Demo 3",
            exe_path=str(exe),
            launch_options="freedeckcy:tianyi:3003",
            proton_tool="none",
        )
    )
    asyncio.run(
        sc.update_tianyi_shortcut_launch(
            game_id="3003",
            launch_options="freedeckcy:tianyi:3003 --foo --bar",
            proton_tool="none",
        )
    )

    listing = sc.list_tianyi_shortcuts_sync()
    assert listing["ok"] is True
    assert "3003" in listing["by_token"]
    assert listing["by_token"]["3003"]["launch_options"] == "freedeckcy:tianyi:3003 --foo --bar"

    resolved = sc.resolve_tianyi_shortcut_sync(game_id="3003")
    assert resolved["ok"] is True

    # 带参数后仍能按 token 去重，不新增条目
    again = asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="3003",
            display_name="Demo 3",
            exe_path=str(exe),
            launch_options="freedeckcy:tianyi:3003 --foo --bar",
            proton_tool="none",
        )
    )
    assert again["action"] in {"updated", "unchanged"}
    payload = _read_shortcuts(root, user_id)
    assert len(payload["shortcuts"]) == 1

    removed = asyncio.run(sc.remove_tianyi_shortcut(game_id="3003"))
    assert removed["ok"] is True
    assert removed["removed"] is True
    payload = _read_shortcuts(root, user_id)
    assert payload["shortcuts"] == {}


def test_add_shortcut_with_args_dedupes_on_token(fake_steam, tmp_path):
    root, user_id = fake_steam
    exe = _make_exe(tmp_path)
    kwargs = dict(
        game_id="3004",
        display_name="Demo 4",
        exe_path=str(exe),
        launch_options="freedeckcy:tianyi:3004 --first",
        proton_tool="none",
    )
    first = asyncio.run(sc.add_or_update_tianyi_shortcut(**kwargs))
    second = asyncio.run(sc.add_or_update_tianyi_shortcut(**kwargs))
    assert first["action"] == "created"
    assert second["action"] == "unchanged"

    payload = _read_shortcuts(root, user_id)
    assert len(payload["shortcuts"]) == 1
    entry = list(payload["shortcuts"].values())[0]
    assert entry["LaunchOptions"] == "freedeckcy:tianyi:3004 --first"
    assert entry["DevkitGameID"] == "3004"


# ---------------------------------------------------------------------------
# get 的 applied 计算 / 3DS CIA 识别（前端详情页契约）
# ---------------------------------------------------------------------------


def test_get_pc_reports_applied_when_shortcut_matches(service, fake_steam, tmp_path):
    service.catalog = _FakeCatalog([_entry("game-1", "Demo Game", openpath="bin/Demo.exe")])
    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")
    asyncio.run(
        asyncio.to_thread(
            game_profiles.upsert_profile,
            "game-1",
            launch_args="--foo",
            path=str(_profile_path(tmp_path)),
        )
    )
    asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="game-1",
            display_name="Demo",
            exe_path=str(install / "bin" / "Demo.exe"),
            launch_options="freedeckcy:tianyi:game-1 --foo",
            proton_tool="none",
        )
    )

    data = asyncio.run(service.get_game_profile("game-1"))
    assert data["installed"] is True
    assert data["has_profile"] is True
    assert data["applied"] is True
    assert "已应用" in data["message"]
    assert data["requires_steam_restart"] is False


def test_get_pc_not_applied_when_shortcut_has_no_args(service, fake_steam, tmp_path):
    service.catalog = _FakeCatalog([_entry("game-1", openpath="bin/Demo.exe")])
    install = _make_install_dir(tmp_path, "game-1")
    _install_record(service, install, game_id="game-1")
    asyncio.run(
        asyncio.to_thread(
            game_profiles.upsert_profile,
            "game-1",
            launch_args="--foo",
            path=str(_profile_path(tmp_path)),
        )
    )
    asyncio.run(
        sc.add_or_update_tianyi_shortcut(
            game_id="game-1",
            display_name="Demo",
            exe_path=str(install / "bin" / "Demo.exe"),
            launch_options="freedeckcy:tianyi:game-1",
            proton_tool="none",
        )
    )

    data = asyncio.run(service.get_game_profile("game-1"))
    assert data["applied"] is False
    assert data["has_profile"] is True
    assert "尚未应用" in data["message"]


def test_get_emulator_reports_applied_from_wrapper(service, tmp_path, monkeypatch):
    _record, install, rom = _emulator_service_setup(service, tmp_path, monkeypatch)
    wrapper_path = install / "launch-freedeckcy.sh"
    create_launch_wrapper(
        command=["/usr/bin/mgba"],
        rom_path=str(rom),
        wrapper_path=str(wrapper_path),
        platform_name="gba",
        extra_args="--fullscreen",
        env={"GBA_ENV": "yes"},
    )
    asyncio.run(
        asyncio.to_thread(
            game_profiles.upsert_profile,
            "gba-1",
            emulator_args="--fullscreen",
            env={"GBA_ENV": "yes"},
            path=str(_profile_path(tmp_path)),
        )
    )

    data = asyncio.run(service.get_game_profile("gba-1"))
    assert data["applied"] is True
    assert "已应用" in data["message"]

    # 配置改了但还没应用 -> applied=False
    asyncio.run(
        asyncio.to_thread(
            game_profiles.upsert_profile,
            "gba-1",
            emulator_args="--fullscreen --scale 4",
            path=str(_profile_path(tmp_path)),
        )
    )
    stale = asyncio.run(service.get_game_profile("gba-1"))
    assert stale["applied"] is False
    assert "尚未写入" in stale["message"]


def test_3ds_cia_emulator_hidden_and_apply_unsupported(service, tmp_path, monkeypatch):
    service.catalog = _FakeCatalog([_entry("3ds-1", "Demo 3DS", platform="3ds")])
    install = tmp_path / "Games" / "3ds-1"
    install.mkdir(parents=True)
    _install_record(service, install, game_id="3ds-1", platform="3ds", emulator="azahar")

    data = asyncio.run(service.get_game_profile("3ds-1"))
    assert data["platform"] == "3ds"
    assert data["emulator"] == ""  # CIA 无独立启动脚本，前端据此隐藏模拟器参数
    assert data["applied"] is False

    updated = asyncio.run(service.update_game_profile("3ds-1", emulator_args="--x"))
    assert updated["emulator"] == ""
    assert updated["applied"] is False
    assert "3DS CIA" in updated["message"]


def test_3ds_rom_keeps_emulator(service, tmp_path):
    service.catalog = _FakeCatalog([_entry("3ds-2", "Demo 3DS ROM", platform="3ds")])
    install = tmp_path / "Games" / "3ds-2"
    install.mkdir(parents=True)
    rom = install / "demo.3ds"
    rom.write_bytes(b"rom")
    _install_record(
        service,
        install,
        game_id="3ds-2",
        platform="3ds",
        emulator="azahar",
        rom_path=str(rom),
    )
    data = asyncio.run(service.get_game_profile("3ds-2"))
    assert data["emulator"] == "azahar"


def test_pc_apply_allows_mocked_executable_resolution(service, tmp_path, monkeypatch):
    """exe 解析被 mock 时，不要求安装目录真实存在（便于后端单测/嵌入式环境）。"""
    service.catalog = _FakeCatalog([_entry("game-9")])
    record = TianyiInstalledGame(
        game_id="game-9",
        game_title="Mocked",
        install_path=str(tmp_path / "does-not-exist"),
        source_path="",
    )
    service.store.installed_games.append(record)
    calls = {}

    monkeypatch.setattr(service, "_find_scanned_executable", lambda path, entry: "/fake/Demo.exe")

    async def _fake_update(*, game_id, launch_options, proton_tool):
        calls["launch_options"] = launch_options
        return {"ok": True}

    monkeypatch.setattr(profiles_flow, "update_tianyi_shortcut_launch", _fake_update)

    data = asyncio.run(service.update_game_profile("game-9", launch_args="--x"))
    assert data["applied"] is True
    assert calls["launch_options"] == "freedeckcy:tianyi:game-9 --x"


def test_emulator_apply_uses_record_rom_path_without_stat(service, tmp_path, monkeypatch):
    """rom_path 已记录即视为可应用；不因文件暂时缺失而拒绝（与前端/安装记录一致）。"""
    service.catalog = _FakeCatalog([_entry("gba-9", "Demo GBA 9", platform="gba")])
    install = tmp_path / "Games" / "gba-9"
    install.mkdir(parents=True)
    _install_record(
        service,
        install,
        game_id="gba-9",
        platform="gba",
        emulator="mgba",
        rom_path=str(install / "missing.gba"),
    )
    captured = {}

    async def _fake_ensure(*args, **kwargs):
        return ["/usr/bin/mgba"]

    def _fake_wrapper(**kwargs):
        captured.update(kwargs)
        return str(kwargs["wrapper_path"])

    monkeypatch.setattr(profiles_flow, "ensure_emulator", _fake_ensure)
    monkeypatch.setattr(profiles_flow, "create_launch_wrapper", _fake_wrapper)

    data = asyncio.run(service.update_game_profile("gba-9", emulator_args="--x"))
    assert data["applied"] is True
    assert captured["rom_path"].endswith("missing.gba")
