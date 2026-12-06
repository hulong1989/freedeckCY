"""Mod 加载器检测 / 安装 / 原生 Mod 管理核心（mod_loader）测试。

覆盖：
- LOADERS 规格：5 种加载器、必需字段、标记文件、原生 Mod 目录、JSJON-safe；
- detect_loader：空目录 / 非 Unity 游戏 / Unity Mono / Unity IL2CPP / Stardew /
  Skyrim / ReShade（dxgi.dll 改名）、版本文件探测、推荐逻辑、只读性、错误路径；
- loader_mod_dir / classify_loader_files：各加载器目录映射、符号链接跳过、错误；
- install_loader：从已解压目录安装、复制清单、版本、备份、拒绝覆盖非加载器文件、
  拒绝 Mod 目录覆盖、符号链接 / 路径穿越 / 备份目录逃逸、包裹目录兼容、错误路径；
- set_native_mod_enabled：BepInEx / MelonLoader 的 .dll ↔ .dll.disabled、
  SMAPI / MelonLoader 的 Mods ↔ Mods.disabled、ReShade/SKSE 不支持、路径安全；
- remove_loader：默认保留 Mod、remove_mods 全删、各加载器卸载、幂等、错误路径；
- list_loader_backups：字段 / 排序 / 只读 / 符号链接与损坏备份跳过；
- restore_loader_backup：真实安装备份往返恢复、覆盖 / 新建、非法 ID / 越界 /
  符号链接、备份保留可重复恢复、回滚、loader_kind 提示；
- scan_native_mods：各加载器原生启停状态识别、ReShade 不支持、只读、符号链接；
- uninstall_loader：默认保留 / remove_mods 删除、幂等、错误路径；
- 所有公开返回值 JSON-safe；模块不联网、不执行加载器、只新建源目录之外的文件。

全部使用 pytest tmp_path：不联网、不触碰用户真实目录。
"""

from __future__ import annotations

import inspect as py_inspect
import json
import os
import stat
from datetime import datetime
from pathlib import Path

import pytest

import mod_loader as ml


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def build(root: Path, files: dict) -> Path:
    """按 {相对路径: str|bytes|None} 建目录写文件；None 表示创建空目录。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = root / rel
        if content is None:
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return root


def snapshot(root: Path) -> dict:
    """目录快照，用于断言“只读 / 无副作用”。"""
    root = Path(root)
    result = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_symlink():
            result[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            result[rel] = "dir"
        else:
            result[rel] = path.read_bytes()
    return result


def assert_json_safe(value) -> None:
    """确保返回值可无损 JSON 序列化，且不含 bytes/Path/set/tuple。"""
    json.dumps(value, ensure_ascii=False)
    stack = [value]
    while stack:
        item = stack.pop()
        assert not isinstance(item, (bytes, bytearray, Path, set, tuple, frozenset))
        if isinstance(item, dict):
            for key, child in item.items():
                assert isinstance(key, str), f"非字符串 key: {key!r}"
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def read_bytes(path: Path) -> bytes:
    return Path(path).read_bytes()


def read_text(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def make_unity_mono(root: Path) -> Path:
    return build(
        root,
        {
            "UnityPlayer.dll": b"unity",
            "MonoBleedingEdge/": None,
        },
    )


def make_unity_il2cpp(root: Path) -> Path:
    return build(
        root,
        {
            "GameAssembly.dll": b"il2cpp",
            "Game_Data/il2cpp_data/": None,
        },
    )


def make_stardew(root: Path) -> Path:
    return build(
        root,
        {
            "Stardew Valley.exe": b"game",
            "StardewModdingAPI": b"SMAPI 4.0.8",
            "smapi-internal/": None,
        },
    )


def make_skyrim(root: Path) -> Path:
    return build(
        root,
        {
            "SkyrimSE.exe": b"game",
            "skse64_loader.exe": b"SKSE 2.2.6",
            "skse64_1_6_1170.dll": b"skse",
            "Data/SKSE/Plugins/": None,
        },
    )


def beplinex_source(base: Path, version: str = "5.4.23.2") -> Path:
    return build(
        base,
        {
            "BepInEx/core/BepInEx.dll": ("BepInEx %s" % version).encode(),
            "winhttp.dll": b"proxy",
            "doorstop_config.ini": "[General]\nenabled=true\n",
        },
    )


def melonloader_source(base: Path) -> Path:
    return build(
        base,
        {
            "MelonLoader/MelonLoader.dll": b"MelonLoader 0.6.6",
            "MelonLoader/version.txt": "0.6.6\n",
        },
    )


def smapi_source(base: Path) -> Path:
    return build(
        base,
        {
            "StardewModdingAPI": b"SMAPI 4.0.8",
            "smapi-internal/SMAPI.Toolkit.dll": b"x",
        },
    )


def skse_source(base: Path) -> Path:
    return build(
        base,
        {
            "skse64_loader.exe": b"SKSE 2.2.6",
            "skse64_1_6_1170.dll": b"skse",
        },
    )


def reshade_source(base: Path) -> Path:
    return build(
        base,
        {
            "ReShade64.dll": b"ReShade 6.1.1",
            "ReShade.ini": "Version=6.1.1\n",
        },
    )


@pytest.fixture()
def game(tmp_path: Path) -> Path:
    root = tmp_path / "game"
    root.mkdir()
    return root


@pytest.fixture()
def mod_root(tmp_path: Path) -> Path:
    root = tmp_path / "loader-source"
    root.mkdir()
    return root


# ===========================================================================
# 0. 模块契约
# ===========================================================================


def test_module_public_api_exists():
    for name in (
        "LOADERS",
        "ModLoaderError",
        "detect_loader",
        "install_loader",
        "loader_mod_dir",
        "classify_loader_files",
        "set_native_mod_enabled",
        "remove_loader",
    ):
        assert hasattr(ml, name), name
    assert issubclass(ml.ModLoaderError, ValueError)
    assert ml.BACKUP_DIR_NAME == ".freedeckcy-loader-backup"


def test_loaders_spec_is_json_safe_and_complete():
    assert set(ml.LOADERS) == {"beplinex", "melonloader", "smapi", "skse", "reshade"}
    expected_names = {
        "beplinex": "BepInEx",
        "melonloader": "MelonLoader",
        "smapi": "SMAPI",
        "skse": "SKSE",
        "reshade": "ReShade",
    }
    expected_mod_dirs = {
        "beplinex": "BepInEx/plugins",
        "melonloader": "Mods",
        "smapi": "Mods",
        "skse": "Data",
        "reshade": "reshade-shaders",
    }
    for kind, spec in ml.LOADERS.items():
        assert spec["kind"] == kind
        assert spec["display_name"] == expected_names[kind]
        assert isinstance(spec["marker_files"], list) and spec["marker_files"]
        assert spec["mod_dir"] == expected_mod_dirs[kind]
        assert isinstance(spec["native_disable"], bool)
    assert ml.LOADERS["beplinex"]["native_disable"] is True
    assert ml.LOADERS["melonloader"]["native_disable"] is True
    assert ml.LOADERS["smapi"]["native_disable"] is True
    assert ml.LOADERS["skse"]["native_disable"] is False
    assert ml.LOADERS["reshade"]["native_disable"] is False
    assert "BepInEx/core/BepInEx.dll" in ml.LOADERS["beplinex"]["marker_files"]
    assert "winhttp.dll" in ml.LOADERS["beplinex"]["marker_files"]
    assert "MelonLoader/MelonLoader.dll" in ml.LOADERS["melonloader"]["marker_files"]
    assert "dxgi.dll" in ml.LOADERS["reshade"]["marker_files"]
    assert_json_safe(ml.LOADERS)


def test_detect_and_remove_keyword_only_signatures():
    detect_params = py_inspect.signature(ml.detect_loader).parameters
    assert detect_params["game_title"].kind is py_inspect.Parameter.KEYWORD_ONLY
    assert detect_params["appid"].kind is py_inspect.Parameter.KEYWORD_ONLY
    remove_params = py_inspect.signature(ml.remove_loader).parameters
    assert remove_params["remove_mods"].kind is py_inspect.Parameter.KEYWORD_ONLY
    assert remove_params["remove_mods"].default is False


def test_module_has_no_network_or_execution_dependency():
    source = py_inspect.getsource(ml)
    for forbidden in (
        "import requests",
        "import urllib",
        "import http.client",
        "import socket",
        "import subprocess",
        "os.system",
        "subprocess.run",
        "Popen",
        "exec(",
        "eval(",
    ):
        assert forbidden not in source, forbidden


# ===========================================================================
# 1. detect_loader：运行时启发式
# ===========================================================================


def test_detect_empty_directory_is_graceful(game: Path):
    info = ml.detect_loader(game)
    assert info["unity"] is False
    assert info["mono"] is False
    assert info["il2cpp"] is False
    assert info["installed"] == []
    assert info["recommended"] is None
    assert info["mod_dir"] == ""
    # 无 Unity 也给出 ReShade 候选
    kinds = [candidate["kind"] for candidate in info["candidates"]]
    assert kinds == ["reshade"]
    assert info["candidates"][0]["installed"] is False
    assert_json_safe(info)


def test_detect_missing_game_root_raises():
    with pytest.raises(ml.ModLoaderError):
        ml.detect_loader("/definitely/not/here/freedeckcy")
    with pytest.raises(ml.ModLoaderError):
        ml.detect_loader("")


def test_detect_game_root_is_file_raises(tmp_path: Path):
    path = tmp_path / "game.exe"
    path.write_bytes(b"x")
    with pytest.raises(ml.ModLoaderError):
        ml.detect_loader(path)


def test_detect_unity_mono(game: Path):
    make_unity_mono(game)
    info = ml.detect_loader(game)
    assert info["unity"] is True
    assert info["mono"] is True
    assert info["il2cpp"] is False
    kinds = [candidate["kind"] for candidate in info["candidates"]]
    assert kinds == ["beplinex", "melonloader", "reshade"]
    assert info["recommended"] == "beplinex"
    assert info["candidates"][0]["recommended"] is True
    assert sum(1 for candidate in info["candidates"] if candidate["recommended"]) == 1
    assert info["candidates"][0]["mod_dir"] == "BepInEx/plugins"
    assert info["mod_dir"] == str(game / "BepInEx" / "plugins")
    assert_json_safe(info)


def test_detect_unity_mono_from_data_directory(game: Path):
    build(game, {"Game_Data/Managed/Assembly-CSharp.dll": b"x"})
    info = ml.detect_loader(game)
    assert info["unity"] is True
    assert info["mono"] is True
    assert info["il2cpp"] is False


def test_detect_unity_il2cpp(game: Path):
    make_unity_il2cpp(game)
    info = ml.detect_loader(game)
    assert info["unity"] is True
    assert info["il2cpp"] is True
    assert info["mono"] is False
    assert info["recommended"] == "beplinex"
    beplinex = next(c for c in info["candidates"] if c["kind"] == "beplinex")
    assert "IL2CPP" in beplinex["reason"]
    assert_json_safe(info)


def test_detect_game_assembly_alone_is_il2cpp(game: Path):
    build(game, {"GameAssembly.dll": b"x"})
    info = ml.detect_loader(game)
    assert info["unity"] is True
    assert info["il2cpp"] is True
    assert info["mono"] is False


def test_detect_stardew_by_title_and_appid(game: Path):
    info = ml.detect_loader(
        game, game_title="Stardew Valley", appid=413150
    )
    assert info["unity"] is False
    kinds = [candidate["kind"] for candidate in info["candidates"]]
    assert kinds == ["smapi", "reshade"]
    assert info["recommended"] == "smapi"
    smapi = info["candidates"][0]
    assert smapi["installed"] is False
    assert smapi["mod_dir"] == "Mods"
    assert info["mod_dir"] == str(game / "Mods")
    assert_json_safe(info)


def test_detect_stardew_from_files_without_title(game: Path):
    make_stardew(game)
    info = ml.detect_loader(game)
    assert info["installed"] == ["smapi"]
    assert info["recommended"] == "smapi"
    smapi = next(c for c in info["candidates"] if c["kind"] == "smapi")
    assert smapi["installed"] is True
    assert smapi["marker"] in {"StardewModdingAPI", "smapi-internal"}
    assert smapi["version"] == "4.0.8"
    assert_json_safe(info)


def test_detect_skyrim_by_title_and_appid(game: Path):
    info = ml.detect_loader(
        game, game_title="The Elder Scrolls V: Skyrim", appid="489830"
    )
    kinds = [candidate["kind"] for candidate in info["candidates"]]
    assert kinds == ["skse", "reshade"]
    assert info["recommended"] == "skse"
    assert info["mod_dir"] == str(game / "Data")
    assert_json_safe(info)


def test_detect_skyrim_from_files(game: Path):
    make_skyrim(game)
    info = ml.detect_loader(game)
    assert info["installed"] == ["skse"]
    assert info["recommended"] == "skse"
    skse = next(c for c in info["candidates"] if c["kind"] == "skse")
    assert skse["version"] == "2.2.6"
    assert skse["marker"] == "skse64_loader.exe"
    assert skse["mod_dir"] == "Data"
    assert_json_safe(info)


def test_detect_reshade_without_unity(game: Path):
    build(
        game,
        {
            "game.exe": b"game",
            "dxgi.dll": b"reshade proxy",
            "ReShade.ini": "Version=6.1.1\n",
        },
    )
    info = ml.detect_loader(game)
    assert info["unity"] is False
    assert info["installed"] == ["reshade"]
    assert info["recommended"] == "reshade"
    reshade = info["candidates"][0]
    assert reshade["kind"] == "reshade"
    assert reshade["installed"] is True
    assert reshade["version"] == "6.1.1"
    assert info["mod_dir"] == str(game / "reshade-shaders")
    assert_json_safe(info)


def test_detect_no_unity_plain_game_still_gets_reshade_candidate(game: Path):
    build(game, {"game.exe": b"game"})
    info = ml.detect_loader(game)
    assert [c["kind"] for c in info["candidates"]] == ["reshade"]
    assert info["recommended"] == "reshade"
    assert_json_safe(info)


def test_detect_top_level_mod_dir_matches_loader_mod_dir(game: Path):
    make_unity_mono(game)
    info = ml.detect_loader(game)
    assert info["mod_dir"] == ml.loader_mod_dir(game, info["recommended"])
    assert info["mod_dir"] == ml.loader_mod_dir(game, "beplinex")


def test_detect_version_from_bepinex_version_txt(game: Path):
    make_unity_mono(game)
    build(
        game,
        {
            "BepInEx/version.txt": "5.4.23.2\n",
        },
    )
    info = ml.detect_loader(game)
    beplinex = next(c for c in info["candidates"] if c["kind"] == "beplinex")
    assert beplinex["installed"] is True
    assert beplinex["version"] == "5.4.23.2"
    assert beplinex["marker"] == "BepInEx/version.txt"
    assert info["installed"] == ["beplinex"]


def test_detect_bepinex_binary_version(game: Path):
    make_unity_mono(game)
    build(
        game,
        {"BepInEx/core/BepInEx.dll": b"MZ fake BepInEx 5.4.23.2 binary"},
    )
    info = ml.detect_loader(game)
    beplinex = next(c for c in info["candidates"] if c["kind"] == "beplinex")
    assert beplinex["installed"] is True
    assert beplinex["version"] == "5.4.23.2"
    assert beplinex["marker"] == "BepInEx/core/BepInEx.dll"
    assert "5.4.23.2" in beplinex["reason"]


def test_detect_melonloader_installed(game: Path):
    make_unity_mono(game)
    build(
        game,
        {
            "MelonLoader/MelonLoader.dll": b"MelonLoader 0.6.6",
            "MelonLoader/version.txt": "0.6.6\n",
        },
    )
    info = ml.detect_loader(game)
    assert info["installed"] == ["melonloader"]
    assert info["recommended"] == "melonloader"
    melon = info["candidates"][0]
    assert melon["kind"] == "melonloader"
    assert melon["version"] == "0.6.6"
    assert melon["mod_dir"] == "Mods"
    assert info["mod_dir"] == str(game / "Mods")


def test_detect_installed_loader_on_unmatched_platform_is_still_listed(game: Path):
    # 非 Unity 目录里却有 BepInEx 标记：仍然列出并视为已安装。
    build(game, {"game.exe": b"game", "BepInEx/core/BepInEx.dll": b"BepInEx 5.4.23.2"})
    info = ml.detect_loader(game)
    assert info["installed"] == ["beplinex"]
    assert info["recommended"] == "beplinex"
    kinds = [candidate["kind"] for candidate in info["candidates"]]
    assert "beplinex" in kinds and "reshade" in kinds
    assert_json_safe(info)


def test_detect_is_read_only(game: Path):
    make_unity_mono(game)
    build(game, {"Game_Data/globalgamemanagers": b"x", "save.dat": b"save"})
    before = snapshot(game)
    ml.detect_loader(game, game_title="Stardew Valley", appid="413150")
    assert snapshot(game) == before


def test_detect_accepts_pathlike_and_none_hints(game: Path):
    make_unity_mono(game)
    info = ml.detect_loader(Path(game), game_title=None, appid=None)
    assert info["recommended"] == "beplinex"
    assert_json_safe(info)


# ===========================================================================
# 2. loader_mod_dir / classify_loader_files
# ===========================================================================


@pytest.mark.parametrize(
    "kind, mod_dir",
    [
        ("beplinex", "BepInEx/plugins"),
        ("melonloader", "Mods"),
        ("smapi", "Mods"),
        ("skse", "Data"),
        ("reshade", "reshade-shaders"),
    ],
)
def test_loader_mod_dir(game: Path, kind: str, mod_dir: str):
    result = ml.loader_mod_dir(game, kind)
    assert result == str(game / mod_dir)
    # 不创建目录
    assert not (game / mod_dir).exists()
    assert_json_safe(result)


def test_loader_mod_dir_aliases_and_errors(game: Path):
    assert ml.loader_mod_dir(game, "BepInEx") == str(game / "BepInEx" / "plugins")
    assert ml.loader_mod_dir(game, "bepinex") == str(game / "BepInEx" / "plugins")
    with pytest.raises(ml.ModLoaderError):
        ml.loader_mod_dir(game, "nope")
    with pytest.raises(ml.ModLoaderError):
        ml.loader_mod_dir("/missing/game", "smapi")


def test_classify_loader_files_maps_to_plugin_dir(mod_root: Path):
    build(
        mod_root / "MyMod",
        {
            "MyMod.dll": b"dll",
            "readme.txt": "readme",
            "assets/icon.png": b"png",
        },
    )
    result = ml.classify_loader_files(mod_root / "MyMod", "beplinex")
    assert result["loader_kind"] == "beplinex"
    assert result["plugin_dir"] == "BepInEx/plugins"
    assert result["mod_files"] == ["MyMod.dll", "assets/icon.png", "readme.txt"]
    assert "beplinex" in result["message"].lower() or "BepInEx" in result["message"]
    assert result["skipped"] == []
    assert_json_safe(result)


@pytest.mark.parametrize(
    "kind, plugin_dir",
    [
        ("beplinex", "BepInEx/plugins"),
        ("melonloader", "Mods"),
        ("smapi", "Mods"),
        ("skse", "Data"),
        ("reshade", "reshade-shaders"),
    ],
)
def test_classify_loader_files_plugin_dir(mod_root: Path, kind: str, plugin_dir: str):
    build(mod_root, {"a.dll": b"x"})
    result = ml.classify_loader_files(mod_root, kind)
    assert result["loader_kind"] == kind
    assert result["plugin_dir"] == plugin_dir
    assert result["mod_files"] == ["a.dll"]
    assert_json_safe(result)


def test_classify_loader_files_skips_symlinks(mod_root: Path, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    build(mod_root, {"real.dll": b"x"})
    (mod_root / "linked.dll").symlink_to(outside)
    result = ml.classify_loader_files(mod_root, "beplinex")
    assert result["mod_files"] == ["real.dll"]
    assert {"path": "linked.dll", "reason": "symlink"} in result["skipped"]
    assert read_bytes(outside) == b"secret"
    assert_json_safe(result)


def test_classify_loader_files_errors(mod_root: Path, tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.classify_loader_files(mod_root, "unknown")
    with pytest.raises(ml.ModLoaderError):
        ml.classify_loader_files(tmp_path / "missing", "beplinex")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ml.ModLoaderError):
        ml.classify_loader_files(empty, "beplinex")
    linked = tmp_path / "linked-source"
    linked.symlink_to(mod_root)
    with pytest.raises(ml.ModLoaderError):
        ml.classify_loader_files(linked, "beplinex")


# ===========================================================================
# 3. install_loader
# ===========================================================================


def test_install_bepinex_fresh(game: Path, mod_root: Path):
    source = beplinex_source(mod_root / "BepInEx_win_x64_5.4.23.2")
    result = ml.install_loader(game, "beplinex", source)
    assert result["kind"] == "beplinex"
    assert result["installed"] is True
    assert result["version"] == "5.4.23.2"
    assert result["copied_files"] == [
        "BepInEx/core/BepInEx.dll",
        "doorstop_config.ini",
        "winhttp.dll",
    ]
    assert result["backup_dir"] == ""
    assert "BepInEx" in result["message"]
    assert read_bytes(game / "BepInEx" / "core" / "BepInEx.dll").startswith(b"BepInEx")
    assert read_bytes(game / "winhttp.dll") == b"proxy"
    # 安装后加载器 Mod 目录已创建，可直接放 Mod
    assert (game / "BepInEx" / "plugins").is_dir()
    # 没有覆盖 -> 不产生备份目录
    assert not (game / ml.BACKUP_DIR_NAME).exists()
    info = ml.detect_loader(game)
    assert info["installed"] == ["beplinex"]
    assert info["recommended"] == "beplinex"
    assert_json_safe(result)


def test_install_does_not_modify_source(game: Path, mod_root: Path):
    source = beplinex_source(mod_root)
    before = snapshot(source)
    ml.install_loader(game, "beplinex", source)
    assert snapshot(source) == before


def test_install_backups_overwritten_loader_files(game: Path, mod_root: Path):
    build(
        game,
        {
            "winhttp.dll": b"OLD PROXY",
            "doorstop_config.ini": b"OLD CONFIG",
            "save.dat": b"SAVE",
        },
    )
    source = beplinex_source(mod_root)
    result = ml.install_loader(game, "beplinex", source)
    backup_dir = Path(result["backup_dir"])
    assert result["backup_dir"].startswith(str(game / ml.BACKUP_DIR_NAME))
    assert backup_dir.is_dir()
    assert read_bytes(backup_dir / "winhttp.dll") == b"OLD PROXY"
    assert read_bytes(backup_dir / "doorstop_config.ini") == b"OLD CONFIG"
    # 只备份被覆盖的文件；新增的 core DLL 不在备份里
    assert not (backup_dir / "BepInEx" / "core" / "BepInEx.dll").exists()
    backed_up = sorted(
        str(path.relative_to(backup_dir)) for path in backup_dir.rglob("*") if path.is_file()
    )
    assert backed_up == ["doorstop_config.ini", "winhttp.dll"]
    assert read_bytes(game / "winhttp.dll") == b"proxy"
    assert read_bytes(game / "save.dat") == b"SAVE"
    assert result["installed"] is True
    assert_json_safe(result)


def test_install_upgrade_backs_up_previous_loader_version(game: Path, mod_root: Path):
    source = beplinex_source(mod_root / "v1")
    first = ml.install_loader(game, "beplinex", source)
    assert first["version"] == "5.4.23.2"
    assert ml.detect_loader(game)["installed"] == ["beplinex"]

    source_v2 = beplinex_source(mod_root / "v2", version="6.0.0")
    second = ml.install_loader(game, "beplinex", source_v2)
    assert second["version"] == "6.0.0"
    backup_dir = Path(second["backup_dir"])
    assert read_bytes(backup_dir / "BepInEx" / "core" / "BepInEx.dll") == (
        b"BepInEx 5.4.23.2"
    )
    assert read_bytes(game / "BepInEx" / "core" / "BepInEx.dll") == b"BepInEx 6.0.0"
    assert ml.detect_loader(game)["installed"] == ["beplinex"]


def test_install_rejects_overwriting_non_loader_file(game: Path, mod_root: Path):
    build(game, {"game.exe": b"GAME"})
    source = beplinex_source(mod_root)
    (source / "game.exe").write_bytes(b"EVIL")
    with pytest.raises(ml.ModLoaderError, match="非 .*BepInEx|覆盖"):
        ml.install_loader(game, "beplinex", source)
    # 预检失败必须发生在写文件之前
    assert read_bytes(game / "game.exe") == b"GAME"
    assert not (game / "BepInEx").exists()
    assert not (game / ml.BACKUP_DIR_NAME).exists()


def test_install_rejects_overwriting_mod_directory_file(game: Path, mod_root: Path):
    build(game, {"BepInEx/plugins/MyMod.dll": b"MOD"})
    source = beplinex_source(mod_root)
    build(source, {"BepInEx/plugins/MyMod.dll": b"NEW"})
    with pytest.raises(ml.ModLoaderError, match="Mod"):
        ml.install_loader(game, "beplinex", source)
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll") == b"MOD"
    assert not (game / "BepInEx" / "core").exists()


def test_install_rejects_symlink_escape_in_game_root(game: Path, mod_root: Path):
    outside = game.parent / "outside"
    outside.mkdir()
    os.symlink(outside, game / "BepInEx")
    source = beplinex_source(mod_root)
    with pytest.raises(ml.ModLoaderError, match="符号链接"):
        ml.install_loader(game, "beplinex", source)
    assert list(outside.rglob("*")) == []
    assert not (outside / "core").exists()


def test_install_rejects_symlink_in_source(game: Path, mod_root: Path):
    source = beplinex_source(mod_root)
    outside = mod_root / "outside.txt"
    outside.write_bytes(b"secret")
    os.symlink(outside, source / "linked.txt")
    with pytest.raises(ml.ModLoaderError, match="符号链接"):
        ml.install_loader(game, "beplinex", source)
    assert not (game / "BepInEx").exists()
    assert read_bytes(outside) == b"secret"


def test_install_rejects_symlinked_backup_dir(game: Path, mod_root: Path):
    outside = game.parent / "backup-outside"
    outside.mkdir()
    os.symlink(outside, game / ml.BACKUP_DIR_NAME)
    build(game, {"winhttp.dll": b"OLD"})
    source = beplinex_source(mod_root)
    with pytest.raises(ml.ModLoaderError, match="符号链接"):
        ml.install_loader(game, "beplinex", source)
    # 备份目录不可用时，不应开始复制
    assert read_bytes(game / "winhttp.dll") == b"OLD"
    assert not (game / "BepInEx").exists()
    assert list(outside.rglob("*")) == []


@pytest.mark.parametrize(
    "kind",
    ["beplinex", "melonloader", "smapi", "skse", "reshade"],
)
def test_install_rejects_empty_source(game: Path, tmp_path: Path, kind: str):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ml.ModLoaderError):
        ml.install_loader(game, kind, empty)


def test_install_rejects_mod_source_for_loader(game: Path, mod_root: Path):
    build(mod_root, {"MyMod.dll": b"x", "manifest.json": "{}"})
    with pytest.raises(ml.ModLoaderError, match="安装包|关键文件"):
        ml.install_loader(game, "beplinex", mod_root)


def test_install_rejects_zip_archive_path(game: Path, tmp_path: Path):
    archive = tmp_path / "BepInEx.zip"
    archive.write_bytes(b"PK\x03\x04")
    with pytest.raises(ml.ModLoaderError, match="解压|目录"):
        ml.install_loader(game, "beplinex", archive)


def test_install_rejects_source_inside_game_root(game: Path):
    source = beplinex_source(game / "extracted")
    with pytest.raises(ml.ModLoaderError, match="游戏目录"):
        ml.install_loader(game, "beplinex", source)
    assert not (game / "BepInEx" / "plugins").exists()


def test_install_accepts_wrapped_source_directory(game: Path, mod_root: Path):
    wrapper = mod_root / "BepInEx_win_x64_5.4.23.2"
    beplinex_source(wrapper)
    result = ml.install_loader(game, "beplinex", wrapper)
    assert "BepInEx_win_x64_5.4.23.2" not in result["copied_files"]
    assert "BepInEx/core/BepInEx.dll" in result["copied_files"]
    assert (game / "BepInEx" / "core" / "BepInEx.dll").is_file()


def test_install_melonloader(game: Path, mod_root: Path):
    source = melonloader_source(mod_root)
    result = ml.install_loader(game, "melonloader", source)
    assert result["kind"] == "melonloader"
    assert result["version"] == "0.6.6"
    assert (game / "MelonLoader" / "MelonLoader.dll").is_file()
    assert (game / "Mods").is_dir()  # 原生 Mod 目录已创建
    info = ml.detect_loader(game)
    assert info["installed"] == ["melonloader"]
    assert info["recommended"] == "melonloader"
    assert_json_safe(result)


def test_install_smapi(game: Path, mod_root: Path):
    source = smapi_source(mod_root)
    result = ml.install_loader(game, "smapi", source)
    assert result["kind"] == "smapi"
    assert result["version"] == "4.0.8"
    assert result["installed"] is True
    assert (game / "StardewModdingAPI").is_file()
    assert (game / "Mods").is_dir()
    assert ml.detect_loader(game, game_title="Stardew Valley")["installed"] == ["smapi"]
    assert_json_safe(result)


def test_install_skse(game: Path, mod_root: Path):
    source = skse_source(mod_root)
    result = ml.install_loader(game, "skse", source)
    assert result["kind"] == "skse"
    assert result["version"] == "2.2.6"
    assert (game / "skse64_loader.exe").is_file()
    assert ml.detect_loader(game, game_title="Skyrim")["installed"] == ["skse"]
    assert_json_safe(result)


def test_install_reshade(game: Path, mod_root: Path):
    source = reshade_source(mod_root)
    result = ml.install_loader(game, "reshade", source)
    assert result["kind"] == "reshade"
    assert result["version"] == "6.1.1"
    assert (game / "ReShade64.dll").is_file()
    assert (game / "ReShade.ini").is_file()
    assert (game / "reshade-shaders").is_dir()
    info = ml.detect_loader(game)
    assert info["installed"] == ["reshade"]
    assert info["recommended"] == "reshade"
    assert_json_safe(result)


def test_install_errors(game: Path, tmp_path: Path, mod_root: Path):
    source = beplinex_source(mod_root)
    with pytest.raises(ml.ModLoaderError):
        ml.install_loader(game, "unknown", source)
    with pytest.raises(ml.ModLoaderError):
        ml.install_loader(tmp_path / "missing-game", "beplinex", source)
    with pytest.raises(ml.ModLoaderError):
        ml.install_loader(game, "beplinex", tmp_path / "missing-source")


def test_install_preserves_unrelated_game_files(game: Path, mod_root: Path):
    build(
        game,
        {
            "save.dat": b"SAVE",
            "Content/data.json": b'{"x": 1}',
        },
    )
    before = snapshot(game)
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    after = snapshot(game)
    for rel, value in before.items():
        assert after[rel] == value
    assert after["BepInEx/core/BepInEx.dll"].startswith(b"BepInEx")


# ===========================================================================
# 4. set_native_mod_enabled
# ===========================================================================


def test_bepinex_dll_disable_and_enable(game: Path):
    build(game, {"BepInEx/plugins/MyMod.dll": b"MOD"})
    assert ml.set_native_mod_enabled(game, "beplinex", "MyMod.dll", False) is True
    assert not (game / "BepInEx" / "plugins" / "MyMod.dll").exists()
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll.disabled") == b"MOD"
    # 幂等
    assert ml.set_native_mod_enabled(game, "beplinex", "MyMod.dll", False) is True

    assert ml.set_native_mod_enabled(game, "beplinex", "MyMod.dll", True) is True
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll") == b"MOD"
    assert not (game / "BepInEx" / "plugins" / "MyMod.dll.disabled").exists()


def test_bepinex_toggle_with_paths(game: Path):
    absolute = build(game, {"BepInEx/plugins/MyMod.dll": b"MOD"}) / "BepInEx" / "plugins" / "MyMod.dll"
    fullrel = "BepInEx/plugins/MyMod.dll"
    assert ml.set_native_mod_enabled(game, "beplinex", absolute, "false") is True
    assert (game / "BepInEx" / "plugins" / "MyMod.dll.disabled").is_file()
    assert ml.set_native_mod_enabled(
        game, "beplinex", "BepInEx/plugins/MyMod.dll.disabled", "true"
    ) is True
    assert (game / fullrel).is_file()


def test_bepinex_directory_mod_toggle(game: Path):
    build(game, {"BepInEx/plugins/MyMod/MyMod.dll": b"MOD"})
    assert ml.set_native_mod_enabled(game, "beplinex", "MyMod", False) is True
    assert not (game / "BepInEx" / "plugins" / "MyMod").exists()
    assert (game / "BepInEx" / "plugins.disabled" / "MyMod" / "MyMod.dll").is_file()
    assert ml.set_native_mod_enabled(game, "beplinex", "MyMod", True) is True
    assert (game / "BepInEx" / "plugins" / "MyMod" / "MyMod.dll").is_file()


def test_smapi_directory_toggle(game: Path):
    build(game, {"Mods/MyMod/manifest.json": "{}", "Mods/MyMod/MyMod.dll": b"MOD"})
    assert ml.set_native_mod_enabled(game, "smapi", "MyMod", False) is True
    assert not (game / "Mods" / "MyMod").exists()
    assert (game / "Mods.disabled" / "MyMod" / "manifest.json").is_file()
    assert ml.set_native_mod_enabled(game, "smapi", "Mods.disabled/MyMod", True) is True
    assert (game / "Mods" / "MyMod" / "MyMod.dll").is_file()
    assert not (game / "Mods.disabled" / "MyMod").exists()


def test_smapi_toggle_accepts_absolute_path(game: Path):
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    absolute = game / "Mods" / "MyMod"
    assert ml.set_native_mod_enabled(game, "smapi", absolute, False) is True
    assert (game / "Mods.disabled" / "MyMod").is_dir()
    absolute_disabled = game / "Mods.disabled" / "MyMod"
    assert ml.set_native_mod_enabled(game, "smapi", absolute_disabled, True) is True
    assert (game / "Mods" / "MyMod").is_dir()


def test_melonloader_file_and_directory_toggle(game: Path):
    build(
        game,
        {
            "MelonLoader/Mods/DllMod.dll": b"DLL",
            "MelonLoader/Mods/DirMod/mod.json": "{}",
        },
    )
    assert ml.set_native_mod_enabled(game, "melonloader", "DllMod.dll", False) is True
    assert (game / "MelonLoader" / "Mods" / "DllMod.dll.disabled").is_file()
    assert ml.set_native_mod_enabled(game, "melonloader", "DllMod.dll", True) is True
    assert (game / "MelonLoader" / "Mods" / "DllMod.dll").is_file()

    assert ml.set_native_mod_enabled(game, "melonloader", "DirMod", False) is True
    assert (
        game / "MelonLoader" / "Mods.disabled" / "DirMod" / "mod.json"
    ).is_file()
    assert ml.set_native_mod_enabled(game, "melonloader", "DirMod", True) is True
    assert (game / "MelonLoader" / "Mods" / "DirMod").is_dir()


def test_melonloader_root_mods_toggle(game: Path):
    build(game, {"Mods/MyMod/MyMod.dll": b"MOD"})
    assert ml.set_native_mod_enabled(game, "melonloader", "MyMod", False) is True
    assert (game / "Mods.disabled" / "MyMod").is_dir()
    assert ml.set_native_mod_enabled(game, "melonloader", "MyMod", True) is True
    assert (game / "Mods" / "MyMod").is_dir()


def test_native_toggle_unsupported_loaders_return_false(game: Path):
    before = snapshot(game)
    assert ml.set_native_mod_enabled(game, "reshade", "x", True) is False
    assert ml.set_native_mod_enabled(game, "skse", "x", False) is False
    assert snapshot(game) == before


def test_native_toggle_errors(game: Path, tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.set_native_mod_enabled(game, "nope", "MyMod", True)
    with pytest.raises(ml.ModLoaderError):
        ml.set_native_mod_enabled(tmp_path / "missing-game", "beplinex", "MyMod", True)
    with pytest.raises(ml.ModLoaderError):
        ml.set_native_mod_enabled(game, "beplinex", "NotThere.dll", True)
    with pytest.raises(ml.ModLoaderError):
        ml.set_native_mod_enabled(game, "beplinex", "../outside.dll", True)
    outside = tmp_path / "outside.dll"
    outside.write_bytes(b"secret")
    with pytest.raises(ml.ModLoaderError):
        ml.set_native_mod_enabled(game, "beplinex", outside, True)
    assert read_bytes(outside) == b"secret"


def test_native_toggle_rejects_symlink_mod(game: Path, tmp_path: Path):
    outside = tmp_path / "outside.dll"
    outside.write_bytes(b"secret")
    build(game, {"BepInEx/plugins/": None})
    os.symlink(outside, game / "BepInEx" / "plugins" / "Evil.dll")
    with pytest.raises(ml.ModLoaderError, match="符号链接"):
        ml.set_native_mod_enabled(game, "beplinex", "Evil.dll", False)
    assert read_bytes(outside) == b"secret"
    assert (game / "BepInEx" / "plugins" / "Evil.dll").is_symlink()


def test_native_toggle_rejects_destination_conflict(game: Path):
    build(
        game,
        {
            "BepInEx/plugins/MyMod.dll": b"ENABLED",
            "BepInEx/plugins/MyMod.dll.disabled": b"DISABLED",
        },
    )
    with pytest.raises(ml.ModLoaderError, match="已存在"):
        ml.set_native_mod_enabled(game, "beplinex", "MyMod.dll", False)
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll") == b"ENABLED"
    assert (
        read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll.disabled") == b"DISABLED"
    )


def test_native_toggle_rejects_symlinked_mod_dir(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-plugins"
    outside.mkdir()
    build(game, {"BepInEx/": None})
    os.symlink(outside, game / "BepInEx" / "plugins")
    with pytest.raises(ml.ModLoaderError, match="符号链接"):
        ml.set_native_mod_enabled(game, "beplinex", "MyMod.dll", True)
    assert list(outside.rglob("*")) == []


# ===========================================================================
# 5. remove_loader
# ===========================================================================


def test_remove_bepinex_keeps_mods_by_default(game: Path, mod_root: Path):
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    build(game, {"BepInEx/plugins/MyMod.dll": b"MOD"})
    result = ml.remove_loader(game, "beplinex")
    assert result["kind"] == "beplinex"
    assert result["removed"]
    assert "BepInEx/core" in result["removed"]
    assert "winhttp.dll" in result["removed"]
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll") == b"MOD"
    assert "BepInEx/plugins" in result["kept"]
    assert result["installed"] is False
    assert ml.detect_loader(game)["installed"] == []
    assert_json_safe(result)


def test_remove_bepinex_with_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    build(game, {"BepInEx/plugins/MyMod.dll": b"MOD"})
    result = ml.remove_loader(game, "beplinex", remove_mods=True)
    assert result["remove_mods"] is True
    assert not (game / "BepInEx").exists()
    assert not (game / "BepInEx" / "plugins" / "MyMod.dll").exists()
    assert result["kept"] == []


def test_remove_melonloader_keeps_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "melonloader", melonloader_source(mod_root))
    build(game, {"Mods/MyMod/mod.json": "{}"})
    result = ml.remove_loader(game, "melonloader")
    assert not (game / "MelonLoader").exists()
    assert not (game / "version.dll").exists()
    assert read_text(game / "Mods" / "MyMod" / "mod.json") == "{}"
    assert "Mods" in result["kept"]
    assert ml.detect_loader(game)["installed"] == []
    assert_json_safe(result)


def test_remove_melonloader_with_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "melonloader", melonloader_source(mod_root))
    build(game, {"Mods/MyMod/mod.json": "{}"})
    result = ml.remove_loader(game, "melonloader", remove_mods=True)
    assert not (game / "Mods").exists()
    assert result["remove_mods"] is True


def test_remove_smapi_keeps_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "smapi", smapi_source(mod_root))
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    result = ml.remove_loader(game, "smapi")
    assert not (game / "StardewModdingAPI").exists()
    assert not (game / "smapi-internal").exists()
    assert (game / "Mods" / "MyMod" / "manifest.json").is_file()
    assert "Mods" in result["kept"]
    assert ml.detect_loader(game, game_title="Stardew Valley")["installed"] == []


def test_remove_skse_keeps_plugins(game: Path, mod_root: Path):
    ml.install_loader(game, "skse", skse_source(mod_root))
    build(game, {"Data/SKSE/Plugins/MyPlugin.dll": b"PLUGIN"})
    result = ml.remove_loader(game, "skse")
    assert not (game / "skse64_loader.exe").exists()
    assert read_bytes(game / "Data" / "SKSE" / "Plugins" / "MyPlugin.dll") == b"PLUGIN"
    assert "Data/SKSE/Plugins" in result["kept"]
    assert ml.detect_loader(game)["installed"] == []


def test_remove_reshade_keeps_shaders_and_proxy(game: Path, mod_root: Path):
    build(
        game,
        {
            "dxgi.dll": b"reshade proxy",
            "ReShade.ini": "Version=6.1.1\n",
        },
    )
    (game / "reshade-shaders" / "Shaders").mkdir(parents=True)
    (game / "reshade-shaders" / "Shaders" / "a.fx").write_bytes(b"fx")
    result = ml.remove_loader(game, "reshade")
    assert not (game / "ReShade.ini").exists()
    assert not (game / "dxgi.dll").exists()  # 已识别为 ReShade 的代理 DLL
    assert (game / "reshade-shaders" / "Shaders" / "a.fx").is_file()
    assert "reshade-shaders" in result["kept"]
    assert ml.detect_loader(game)["installed"] == []


def test_remove_is_idempotent_when_not_installed(game: Path):
    build(game, {"save.dat": b"SAVE"})
    result = ml.remove_loader(game, "beplinex")
    assert result["removed"] == []
    assert result["installed"] is False
    assert read_bytes(game / "save.dat") == b"SAVE"
    assert_json_safe(result)


def test_remove_errors(game: Path, tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.remove_loader(game, "unknown")
    with pytest.raises(ml.ModLoaderError):
        ml.remove_loader(tmp_path / "missing-game", "beplinex")


def test_remove_does_not_follow_symlinked_marker(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-winhttp.dll"
    outside.write_bytes(b"GAME PROXY")
    build(game, {"BepInEx/core/BepInEx.dll": b"BepInEx 5.4.23.2"})
    os.symlink(outside, game / "winhttp.dll")
    result = ml.remove_loader(game, "beplinex")
    assert (game / "winhttp.dll").is_symlink() is False
    assert not (game / "winhttp.dll").exists()
    assert read_bytes(outside) == b"GAME PROXY"
    assert "winhttp.dll" in result["removed"]


def test_remove_preserves_unrelated_files(game: Path, mod_root: Path):
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    build(game, {"game.exe": b"GAME", "save.dat": b"SAVE", "Content/a.json": "{}"})
    before = {rel: value for rel, value in snapshot(game).items()}
    ml.remove_loader(game, "beplinex", remove_mods=True)
    after = snapshot(game)
    for rel in ("game.exe", "save.dat", "Content/a.json"):
        assert after[rel] == before[rel]


# ===========================================================================
# 6. 补充边界
# ===========================================================================


def test_detect_bepinex_utf16_version(game: Path):
    make_unity_mono(game)
    build(
        game,
        {
            "BepInEx/core/BepInEx.dll": "BepInEx 5.4.23.2".encode("utf-16-le"),
        },
    )
    beplinex = next(
        c for c in ml.detect_loader(game)["candidates"] if c["kind"] == "beplinex"
    )
    assert beplinex["installed"] is True
    assert beplinex["version"] == "5.4.23.2"


def test_detect_unity_from_globalgamemanagers(game: Path):
    build(game, {"Game_Data/globalgamemanagers": b"x"})
    info = ml.detect_loader(game)
    assert info["unity"] is True
    assert info["mono"] is True
    assert info["recommended"] == "beplinex"


def test_install_skips_macos_metadata_junk(game: Path, mod_root: Path):
    source = beplinex_source(mod_root)
    build(
        source,
        {
            ".DS_Store": b"junk",
            "__MACOSX/." + "._BepInEx": b"junk",
        },
    )
    result = ml.install_loader(game, "beplinex", source)
    assert ".DS_Store" not in result["copied_files"]
    assert not (game / ".DS_Store").exists()
    assert not (game / "__MACOSX").exists()
    assert "BepInEx/core/BepInEx.dll" in result["copied_files"]


def test_install_backup_dir_timestamp_shape(game: Path, mod_root: Path):
    build(game, {"winhttp.dll": b"OLD"})
    result = ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    backup_dir = Path(result["backup_dir"])
    assert backup_dir.parent == game / ml.BACKUP_DIR_NAME
    assert backup_dir.name[:8].isdigit()
    assert backup_dir.name[8] == "-"
    assert backup_dir.name[9:15].isdigit()


def test_install_version_txt_fallback(game: Path, mod_root: Path):
    source = build(
        mod_root,
        {
            "BepInEx/core/BepInEx.dll": b"fake binary without version",
            "BepInEx/core/version.txt": "6.0.0-pre.1\n",
        },
    )
    result = ml.install_loader(game, "beplinex", source)
    assert result["version"] == "6.0.0"


def test_install_rejects_backslash_filename(game: Path, mod_root: Path):
    source = beplinex_source(mod_root)
    weird = source / "evil\\..\\outside.txt"
    if weird.parent != source:
        pytest.skip("当前平台不允许创建该文件名")
    try:
        weird.write_bytes(b"x")
    except OSError:
        pytest.skip("当前平台不允许创建该文件名")
    with pytest.raises(ml.ModLoaderError):
        ml.install_loader(game, "beplinex", source)
    assert not (game / "BepInEx").exists()


def test_install_loader_kind_alias(game: Path, mod_root: Path):
    result = ml.install_loader(game, "BepInEx", beplinex_source(mod_root))
    assert result["kind"] == "beplinex"


def test_classify_loader_files_is_read_only(mod_root: Path):
    build(mod_root, {"MyMod.dll": b"x", "readme.md": "hi"})
    before = snapshot(mod_root)
    ml.classify_loader_files(mod_root, "smapi")
    assert snapshot(mod_root) == before


def test_remove_smapi_with_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "smapi", smapi_source(mod_root))
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    result = ml.remove_loader(game, "smapi", remove_mods=True)
    assert not (game / "Mods").exists()
    assert not (game / "StardewModdingAPI").exists()
    assert result["remove_mods"] is True


def test_remove_keeps_loader_backup_dir(game: Path, mod_root: Path):
    build(game, {"winhttp.dll": b"OLD"})
    install = ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    backup_dir = Path(install["backup_dir"])
    ml.remove_loader(game, "beplinex", remove_mods=True)
    assert backup_dir.is_dir()
    assert read_bytes(backup_dir / "winhttp.dll") == b"OLD"


def test_native_toggle_already_in_requested_state(game: Path):
    build(
        game,
        {
            "BepInEx/plugins/Enabled.dll": b"A",
            "BepInEx/plugins/Disabled.dll.disabled": b"B",
        },
    )
    assert ml.set_native_mod_enabled(game, "beplinex", "Enabled.dll", True) is True
    assert ml.set_native_mod_enabled(game, "beplinex", "Disabled.dll", False) is True
    assert (game / "BepInEx" / "plugins" / "Enabled.dll").is_file()
    assert (game / "BepInEx" / "plugins" / "Disabled.dll.disabled").is_file()


def test_detect_stardew_from_int_appid_only(game: Path):
    info = ml.detect_loader(game, appid=413150)
    assert info["recommended"] == "smapi"
    assert [c["kind"] for c in info["candidates"]] == ["smapi", "reshade"]


def test_detect_skyrim_from_int_appid_only(game: Path):
    info = ml.detect_loader(game, appid=489830)
    assert info["recommended"] == "skse"
    assert [c["kind"] for c in info["candidates"]] == ["skse", "reshade"]


def test_detect_ignores_bogus_appid(game: Path):
    build(game, {"game.exe": b"x"})
    info = ml.detect_loader(game, appid="not-an-appid")
    assert info["recommended"] == "reshade"


def test_functions_accept_symlinked_game_root(tmp_path: Path):
    real_game = tmp_path / "real-game"
    build(
        real_game,
        {
            "BepInEx/core/BepInEx.dll": b"BepInEx 5.4.23.2",
            "BepInEx/plugins/MyMod.dll": b"MOD",
        },
    )
    linked = tmp_path / "linked-game"
    linked.symlink_to(real_game)
    assert ml.loader_mod_dir(linked, "beplinex") == str(linked / "BepInEx" / "plugins")
    # 经符号链接传入的绝对 Mod 路径也能正确启停
    absolute = linked / "BepInEx" / "plugins" / "MyMod.dll"
    assert ml.set_native_mod_enabled(linked, "beplinex", absolute, False) is True
    assert (real_game / "BepInEx" / "plugins" / "MyMod.dll.disabled").is_file()
    assert ml.set_native_mod_enabled(
        linked, "beplinex", "BepInEx/plugins/MyMod.dll.disabled", True
    ) is True
    assert (real_game / "BepInEx" / "plugins" / "MyMod.dll").is_file()
    info = ml.detect_loader(linked)
    assert info["mod_dir"] == str(linked / "BepInEx" / "plugins")
    assert_json_safe(info)


# ===========================================================================
# 10. list_loader_backups：安装备份只读浏览
# ===========================================================================


def make_backup(game: Path, backup_id: str, files: dict) -> Path:
    """在 game/.freedeckcy-loader-backup/<backup_id>/ 下按 files 建备份。"""
    return build(Path(game) / ml.BACKUP_DIR_NAME / backup_id, files)


def try_symlink(target, link) -> bool:
    """尝试创建符号链接；平台不支持时返回 False（调用方 skip）。"""
    try:
        Path(link).symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        return False


def test_list_loader_backups_without_dir(game: Path):
    info = ml.list_loader_backups(game)
    assert info == {"items": [], "total": 0, "backup_dir": "", "warnings": []}
    assert_json_safe(info)


def test_list_loader_backups_missing_game_root_raises(tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.list_loader_backups(tmp_path / "not-here")
    path = tmp_path / "game.bin"
    path.write_bytes(b"x")
    with pytest.raises(ml.ModLoaderError):
        ml.list_loader_backups(path)


def test_list_loader_backups_fields_and_order(game: Path):
    make_backup(game, "20260101-010101", {"a.dll": b"a", "b.dll": b"bb"})
    make_backup(game, "20260103-030303", {"c.dll": b"ccc"})
    make_backup(game, "20260102-020202", {"d.dll": b"dddd"})
    info = ml.list_loader_backups(game)
    assert info["total"] == 3
    assert [item["id"] for item in info["items"]] == [
        "20260103-030303",
        "20260102-020202",
        "20260101-010101",
    ]
    newest = info["items"][0]
    assert newest["path"] == str(game / ml.BACKUP_DIR_NAME / "20260103-030303")
    assert newest["files"] == ["c.dll"]
    assert newest["file_count"] == 1
    assert newest["size_bytes"] == 3
    assert newest["created_at"] == "2026-01-03T03:03:03"
    datetime.fromisoformat(newest["created_at"])
    again = ml.list_loader_backups(game)
    assert again["items"][2]["files"] == ["a.dll", "b.dll"]
    assert again["items"][2]["size_bytes"] == 3
    assert info["backup_dir"] == str(game / ml.BACKUP_DIR_NAME)
    assert_json_safe(info)


def test_list_loader_backups_from_real_install(game: Path, mod_root: Path):
    build(game, {"winhttp.dll": b"OLD"})
    first = ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    assert first["backup_dir"]
    (game / "winhttp.dll").write_bytes(b"NEWER")
    second = ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    assert second["backup_dir"]
    assert second["backup_dir"] != first["backup_dir"]

    info = ml.list_loader_backups(game)
    assert info["total"] == 2
    ids = [item["id"] for item in info["items"]]
    assert ids[0] == Path(second["backup_dir"]).name
    assert ids[1] == Path(first["backup_dir"]).name
    for item in info["items"]:
        assert item["loader_kind"] == "beplinex"
        assert "winhttp.dll" in item["files"]
        assert item["size_bytes"] == sum(
            (Path(item["path"]) / rel).stat().st_size for rel in item["files"]
        )
    # 恢复最旧备份里的旧 winhttp.dll
    result = ml.restore_loader_backup(game, ids[1])
    assert read_bytes(game / "winhttp.dll") == b"OLD"
    assert result["restored_files"] == ["winhttp.dll"]


def test_list_loader_backups_skips_empty_broken_and_loose(game: Path, tmp_path: Path):
    make_backup(game, "20260101-000000", {})
    broken = make_backup(game, "20260102-000000", {})
    secret = tmp_path / "secret.dll"
    secret.write_bytes(b"SECRET")
    if not try_symlink(secret, broken / "link.dll"):
        pytest.skip("当前平台不支持创建符号链接")
    build(game, {ml.BACKUP_DIR_NAME + "/loose.txt": "x"})
    info = ml.list_loader_backups(game)
    assert info["items"] == []
    assert info["total"] == 0
    joined = "\n".join(info["warnings"])
    assert "20260101-000000" in joined
    assert "20260102-000000" in joined
    assert "loose.txt" in joined
    assert "SECRET" not in json.dumps(info)


def test_list_loader_backups_skips_symlinked_backup(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-backup"
    build(outside, {"evil.dll": b"SECRET"})
    backup_root = game / ml.BACKUP_DIR_NAME
    backup_root.mkdir(parents=True)
    if not try_symlink(outside, backup_root / "20260101-000000"):
        pytest.skip("当前平台不支持创建符号链接")
    info = ml.list_loader_backups(game)
    assert info["items"] == []
    assert info["warnings"]
    assert "SECRET" not in json.dumps(info)


def test_list_loader_backups_symlinked_root_is_graceful(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-root"
    build(outside, {"20260101-000000/winhttp.dll": b"x"})
    if not try_symlink(outside, game / ml.BACKUP_DIR_NAME):
        pytest.skip("当前平台不支持创建符号链接")
    info = ml.list_loader_backups(game)
    assert info["items"] == []
    assert info["total"] == 0
    assert info["warnings"]
    assert info["backup_dir"] == str(game / ml.BACKUP_DIR_NAME)


def test_list_loader_backups_hidden_entries(game: Path):
    make_backup(game, "20260101-000000", {".doorstop_version": b"v", "a.dll": b"a"})
    backup_root = game / ml.BACKUP_DIR_NAME
    (backup_root / ".DS_Store").write_bytes(b"junk")
    (backup_root / ".hidden-backup").mkdir()
    info = ml.list_loader_backups(game)
    assert info["total"] == 1
    assert info["items"][0]["files"] == [".doorstop_version", "a.dll"]


def test_list_loader_backups_loader_kind_inference(game: Path):
    make_backup(game, "20260101-000000", {"MelonLoader/MelonLoader.dll": b"x"})
    make_backup(game, "20260102-000000", {"StardewModdingAPI": b"x"})
    make_backup(game, "20260103-000000", {"game.exe": b"x"})
    by_id = {item["id"]: item for item in ml.list_loader_backups(game)["items"]}
    assert by_id["20260101-000000"]["loader_kind"] == "melonloader"
    assert by_id["20260102-000000"]["loader_kind"] == "smapi"
    assert by_id["20260103-000000"]["loader_kind"] == ""


def test_list_loader_backups_is_read_only(game: Path):
    make_backup(game, "20260101-000000", {"a.dll": b"a"})
    before = snapshot(game)
    ml.list_loader_backups(game)
    assert snapshot(game) == before


# ===========================================================================
# 11. restore_loader_backup：安全恢复
# ===========================================================================


def test_restore_roundtrip_and_repeatable(game: Path, mod_root: Path):
    build(game, {"winhttp.dll": b"OLD"})
    install = ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    backup_dir = Path(install["backup_dir"])
    backup_id = backup_dir.name
    backup_snapshot = snapshot(backup_dir)
    (game / "winhttp.dll").write_bytes(b"REPLACED")

    result = ml.restore_loader_backup(game, backup_id)
    assert result["backup_id"] == backup_id
    assert result["restored_files"] == ["winhttp.dll"]
    assert result["backup_dir"] == install["backup_dir"]
    assert result["loader_kind"] == "beplinex"
    assert read_bytes(game / "winhttp.dll") == b"OLD"
    assert snapshot(backup_dir) == backup_snapshot  # 备份目录保留且未被改动
    assert_json_safe(result)

    again = ml.restore_loader_backup(game, backup_id, loader_kind="beplinex")
    assert again["restored_files"] == ["winhttp.dll"]
    assert read_bytes(game / "winhttp.dll") == b"OLD"
    assert not again["warnings"]
    assert ml.list_loader_backups(game)["total"] == 1


def test_restore_overwrites_and_creates(game: Path):
    make_backup(
        game,
        "20260101-000000",
        {"BepInEx/plugins/MyMod.dll": b"MOD", "winhttp.dll": b"BACKUP"},
    )
    build(game, {"winhttp.dll": b"CURRENT"})
    result = ml.restore_loader_backup(game, "20260101-000000")
    assert result["restored_files"] == [
        "BepInEx/plugins/MyMod.dll",
        "winhttp.dll",
    ]
    assert read_bytes(game / "winhttp.dll") == b"BACKUP"
    assert read_bytes(game / "BepInEx" / "plugins" / "MyMod.dll") == b"MOD"
    assert result["warnings"] == []


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        ".",
        "..",
        ".hidden",
        "a/b",
        "a\\b",
        "/abs/path",
        "C:\\evil",
        "x\x00y",
        "a" * 101,
    ],
)
def test_restore_rejects_unsafe_backup_id(game: Path, bad_id: str):
    make_backup(game, "20260101-000000", {"winhttp.dll": b"OK"})
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, bad_id)
    assert not (game / "winhttp.dll").exists()


def test_restore_missing_backup_raises(game: Path):
    make_backup(game, "20260101-000000", {"a.dll": b"a"})
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20200101-000000")


def test_restore_empty_backup_raises(game: Path):
    make_backup(game, "20260101-000000", {})
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")


def test_restore_missing_game_root_raises(tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(tmp_path / "not-here", "20260101-000000")


def test_restore_symlinked_root_raises(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-root"
    build(outside, {"20260101-000000/winhttp.dll": b"x"})
    if not try_symlink(outside, game / ml.BACKUP_DIR_NAME):
        pytest.skip("当前平台不支持创建符号链接")
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")


def test_restore_symlinked_backup_dir_raises(game: Path, tmp_path: Path):
    outside = tmp_path / "outside-backup"
    build(outside, {"winhttp.dll": b"x"})
    backup_root = game / ml.BACKUP_DIR_NAME
    backup_root.mkdir(parents=True)
    if not try_symlink(outside, backup_root / "20260101-000000"):
        pytest.skip("当前平台不支持创建符号链接")
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")
    assert not (game / "winhttp.dll").exists()


def test_restore_skips_symlink_entries(game: Path, tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"SECRET")
    backup_dir = make_backup(game, "20260101-000000", {"winhttp.dll": b"OK"})
    if not try_symlink(secret, backup_dir / "evil.dll"):
        pytest.skip("当前平台不支持创建符号链接")
    result = ml.restore_loader_backup(game, "20260101-000000")
    assert result["restored_files"] == ["winhttp.dll"]
    assert result["warnings"]
    assert not (game / "evil.dll").exists()
    assert read_bytes(game / "winhttp.dll") == b"OK"


def test_restore_refuses_backup_dir_target(game: Path):
    make_backup(
        game,
        "20260101-000000",
        {ml.BACKUP_DIR_NAME + "/evil.dll": b"x"},
    )
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")
    assert not (game / ml.BACKUP_DIR_NAME / "evil.dll").exists()


def test_restore_target_occupied_by_dir_has_no_side_effect(game: Path):
    make_backup(game, "20260101-000000", {"a.dll": b"A", "zz.dll": b"Z"})
    (game / "zz.dll").mkdir(parents=True)
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")
    assert not (game / "a.dll").exists()
    assert (game / "zz.dll").is_dir()


def test_restore_rejects_symlink_ancestor_target(game: Path, tmp_path: Path):
    make_backup(
        game,
        "20260101-000000",
        {"BepInEx/core/BepInEx.dll": b"X", "a.dll": b"A"},
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    if not try_symlink(outside, game / "BepInEx"):
        pytest.skip("当前平台不支持创建符号链接")
    before = snapshot(game)
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")
    assert not (game / "a.dll").exists()
    assert list(outside.iterdir()) == []
    assert snapshot(game) == before


def test_restore_rejects_symlinked_target_file(game: Path, tmp_path: Path):
    make_backup(game, "20260101-000000", {"a.dll": b"A"})
    outside = tmp_path / "outside.dll"
    outside.write_bytes(b"OUTSIDE")
    if not try_symlink(outside, game / "a.dll"):
        pytest.skip("当前平台不支持创建符号链接")
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000")
    assert read_bytes(outside) == b"OUTSIDE"
    assert (game / "a.dll").is_symlink()


def test_restore_rollback_on_copy_failure(game: Path, monkeypatch):
    make_backup(game, "20260101-000000", {"a.dll": b"BACKUP-A", "b.dll": b"BACKUP-B"})
    build(game, {"a.dll": b"CURRENT-A"})
    original = ml._copy_regular_file

    def failing_copy(src, dst):
        if str(dst).endswith("b.dll"):
            raise OSError("模拟复制失败")
        return original(src, dst)

    monkeypatch.setattr(ml, "_copy_regular_file", failing_copy)
    with pytest.raises(OSError):
        ml.restore_loader_backup(game, "20260101-000000")
    # 已覆盖的 a.dll 回滚到恢复前内容，新建的 b.dll 被清理
    assert read_bytes(game / "a.dll") == b"CURRENT-A"
    assert not (game / "b.dll").exists()
    # 备份本身不受影响
    assert read_bytes(game / ml.BACKUP_DIR_NAME / "20260101-000000" / "a.dll") == b"BACKUP-A"


def test_restore_loader_kind_hint(game: Path):
    make_backup(game, "20260101-000000", {"winhttp.dll": b"BACKUP"})
    # 传入合法 kind：不接受推断歧义
    result = ml.restore_loader_backup(game, "20260101-000000", loader_kind="beplinex")
    assert result["loader_kind"] == "beplinex"
    assert result["warnings"] == []
    # 与推断不一致：仅 warning，不阻止恢复
    result = ml.restore_loader_backup(game, "20260101-000000", loader_kind="melonloader")
    assert result["loader_kind"] == "melonloader"
    assert result["warnings"]
    assert read_bytes(game / "winhttp.dll") == b"BACKUP"
    # 未知 kind 直接报错
    with pytest.raises(ml.ModLoaderError):
        ml.restore_loader_backup(game, "20260101-000000", loader_kind="nope")


# ===========================================================================
# 12. scan_native_mods：原生 Mod 只读扫描
# ===========================================================================


def test_scan_native_mods_beplinex_states(game: Path):
    build(
        game,
        {
            "BepInEx/plugins/Enabled.dll": b"E",
            "BepInEx/plugins/Disabled.dll.disabled": b"DD",
            "BepInEx/plugins/ModDir/mod.dll": b"12345",
            "BepInEx/plugins/notes.txt": "not a mod",
            "BepInEx/plugins/.DS_Store": b"junk",
            "BepInEx/plugins.disabled/OffDir/x.dll": b"zz",
        },
    )
    info = ml.scan_native_mods(game, "beplinex")
    assert info["supported"] is True
    assert info["loader_kind"] == "beplinex"
    assert info["loader_name"] == "BepInEx"
    assert info["mod_dir"] == str(game / "BepInEx" / "plugins")
    by_path = {item["path"]: item for item in info["items"]}
    assert set(by_path) == {
        "BepInEx/plugins/Enabled.dll",
        "BepInEx/plugins/Disabled.dll.disabled",
        "BepInEx/plugins/ModDir",
        "BepInEx/plugins.disabled/OffDir",
    }
    assert by_path["BepInEx/plugins/Enabled.dll"]["enabled"] is True
    assert by_path["BepInEx/plugins/Enabled.dll"]["kind"] == "file"
    assert by_path["BepInEx/plugins/Enabled.dll"]["is_dir"] is False
    assert by_path["BepInEx/plugins/Enabled.dll"]["size_bytes"] == 1
    disabled = by_path["BepInEx/plugins/Disabled.dll.disabled"]
    assert disabled["enabled"] is False
    assert disabled["name"] == "Disabled.dll"
    mod_dir = by_path["BepInEx/plugins/ModDir"]
    assert mod_dir["kind"] == "dir" and mod_dir["is_dir"] is True
    assert mod_dir["enabled"] is True
    assert mod_dir["size_bytes"] == 5
    assert by_path["BepInEx/plugins.disabled/OffDir"]["enabled"] is False
    assert by_path["BepInEx/plugins/Enabled.dll"]["abs_path"] == str(
        game / "BepInEx" / "plugins" / "Enabled.dll"
    )
    assert info["enabled_count"] == 2
    assert info["disabled_count"] == 2
    assert info["warnings"] == []
    assert_json_safe(info)


def test_scan_native_mods_melonloader_layouts(game: Path):
    build(
        game,
        {
            "Mods/Enabled.dll": b"1",
            "Mods/Disabled.dll.disabled": b"2",
            "Mods/ModDir/mod.dll": b"3",
            "Mods.disabled/OffDir/mod.dll": b"4",
            "MelonLoader/Mods/AliasDir/x.dll": b"5",
            "MelonLoader/Mods.disabled/AliasOff/y.dll": b"6",
        },
    )
    info = ml.scan_native_mods(game, "melonloader")
    assert info["mod_dir"] == str(game / "Mods")
    by_path = {item["path"]: item for item in info["items"]}
    assert set(by_path) == {
        "Mods/Enabled.dll",
        "Mods/Disabled.dll.disabled",
        "Mods/ModDir",
        "Mods.disabled/OffDir",
        "MelonLoader/Mods/AliasDir",
        "MelonLoader/Mods.disabled/AliasOff",
    }
    assert by_path["Mods/Enabled.dll"]["enabled"] is True
    assert by_path["Mods/Disabled.dll.disabled"]["enabled"] is False
    assert by_path["Mods/ModDir"]["enabled"] is True
    assert by_path["Mods.disabled/OffDir"]["enabled"] is False
    assert by_path["MelonLoader/Mods/AliasDir"]["enabled"] is True
    assert by_path["MelonLoader/Mods.disabled/AliasOff"]["enabled"] is False
    assert info["enabled_count"] == 3
    assert info["disabled_count"] == 3
    assert_json_safe(info)


def test_scan_native_mods_smapi_dirs_only(game: Path):
    build(
        game,
        {
            "Mods/ModA/manifest.json": "{}",
            "Mods/ModB/manifest.json": "{}",
            "Mods/readme.txt": "not a mod",
            "Mods.disabled/OffMod/manifest.json": "{}",
        },
    )
    info = ml.scan_native_mods(game, "smapi")
    assert info["supported"] is True
    assert info["mod_dir"] == str(game / "Mods")
    assert [item["path"] for item in info["items"]] == [
        "Mods/ModA",
        "Mods/ModB",
        "Mods.disabled/OffMod",
    ]
    assert all(item["kind"] == "dir" for item in info["items"])
    assert [item["enabled"] for item in info["items"]] == [True, True, False]
    assert [item["name"] for item in info["items"]] == ["ModA", "ModB", "OffMod"]
    assert_json_safe(info)


def test_scan_native_mods_skse_plugins(game: Path):
    build(
        game,
        {
            "Data/SKSE/Plugins/foo.dll": b"F",
            "Data/SKSE/Plugins/bar.dll.disabled": b"B",
            "Data/SKSE/Plugins/SubDir/x.dll": b"S",
        },
    )
    info = ml.scan_native_mods(game, "skse")
    assert info["supported"] is True
    assert info["mod_dir"] == str(game / "Data" / "SKSE" / "Plugins")
    by_path = {item["path"]: item for item in info["items"]}
    assert set(by_path) == {
        "Data/SKSE/Plugins/foo.dll",
        "Data/SKSE/Plugins/bar.dll.disabled",
        "Data/SKSE/Plugins/SubDir",
    }
    assert by_path["Data/SKSE/Plugins/foo.dll"]["enabled"] is True
    assert by_path["Data/SKSE/Plugins/bar.dll.disabled"]["enabled"] is False
    assert by_path["Data/SKSE/Plugins/SubDir"]["enabled"] is True
    assert_json_safe(info)


def test_scan_native_mods_reshade_unsupported(game: Path):
    info = ml.scan_native_mods(game, "reshade")
    assert info["supported"] is False
    assert info["items"] == []
    assert info["mod_dir"] == ""
    assert info["loader_kind"] == "reshade"
    assert info["message"]
    assert_json_safe(info)


def test_scan_native_mods_unknown_or_missing_raises(game: Path, tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.scan_native_mods(game, "definitely-not-a-loader")
    with pytest.raises(ml.ModLoaderError):
        ml.scan_native_mods(game, "")
    with pytest.raises(ml.ModLoaderError):
        ml.scan_native_mods(tmp_path / "not-here", "beplinex")


def test_scan_native_mods_not_installed_is_graceful(game: Path):
    expected_mod_dirs = {
        "beplinex": game / "BepInEx" / "plugins",
        "melonloader": game / "Mods",
        "smapi": game / "Mods",
        "skse": game / "Data" / "SKSE" / "Plugins",
    }
    for kind, expected in expected_mod_dirs.items():
        info = ml.scan_native_mods(game, kind)
        assert info["supported"] is True
        assert info["items"] == []
        assert info["mod_dir"] == str(expected)
        assert info["message"]
        assert info["supported"] is True
        assert_json_safe(info)


def test_scan_native_mods_is_read_only(game: Path):
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    before = snapshot(game)
    ml.scan_native_mods(game, "melonloader")
    ml.scan_native_mods(game, "smapi")
    assert snapshot(game) == before


def test_scan_native_mods_skips_symlinks(game: Path, tmp_path: Path):
    build(game, {"Mods/RealMod/manifest.json": "{}"})
    secret = tmp_path / "secret.dll"
    secret.write_bytes(b"SECRET")
    if not try_symlink(secret, game / "Mods" / "Evil.dll"):
        pytest.skip("当前平台不支持创建符号链接")
    outside_dir = tmp_path / "outside-mods"
    build(outside_dir, {"EvilMod/manifest.json": "{}"})
    if not try_symlink(outside_dir, game / "Mods.disabled"):
        pytest.skip("当前平台不支持创建符号链接")
    info = ml.scan_native_mods(game, "smapi")
    assert [item["name"] for item in info["items"]] == ["RealMod"]
    assert info["warnings"]
    assert_json_safe(info)


def test_scan_native_mods_dir_size_ignores_symlinks(game: Path, tmp_path: Path):
    build(
        game,
        {
            "Mods/ModA/manifest.json": "{}",
            "Mods/ModA/sub/mod.dll": b"12345",
        },
    )
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 4096)
    if not try_symlink(big, game / "Mods" / "ModA" / "big.bin"):
        pytest.skip("当前平台不支持创建符号链接")
    info = ml.scan_native_mods(game, "melonloader")
    item = next(item for item in info["items"] if item["name"] == "ModA")
    assert item["size_bytes"] == 2 + 5


# ===========================================================================
# 13. uninstall_loader：卸载包装
# ===========================================================================


def test_uninstall_loader_default_keeps_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    build(game, {"BepInEx/plugins/MyMod.dll": b"M"})
    result = ml.uninstall_loader(game, "beplinex")
    assert result["loader_kind"] == "beplinex"
    assert "BepInEx/core" in result["removed"]
    assert "winhttp.dll" in result["removed"]
    assert result["kept_mods"] == ["BepInEx/plugins"]
    assert result["remove_mods"] is False
    assert result["installed"] is False
    assert (game / "BepInEx" / "plugins" / "MyMod.dll").is_file()
    assert not (game / "winhttp.dll").exists()
    assert_json_safe(result)


def test_uninstall_loader_remove_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "beplinex", beplinex_source(mod_root))
    build(game, {"BepInEx/plugins/MyMod.dll": b"M"})
    result = ml.uninstall_loader(game, "beplinex", remove_mods=True)
    assert result["remove_mods"] is True
    assert result["kept_mods"] == []
    assert "BepInEx/plugins" in result["removed"]
    assert not (game / "BepInEx").exists()
    assert_json_safe(result)


def test_uninstall_loader_smapi_keeps_mods(game: Path, mod_root: Path):
    ml.install_loader(game, "smapi", smapi_source(mod_root))
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    result = ml.uninstall_loader(game, "smapi")
    assert result["loader_kind"] == "smapi"
    assert result["kept_mods"] == ["Mods"]
    assert (game / "Mods" / "MyMod" / "manifest.json").is_file()
    assert not (game / "StardewModdingAPI").exists()
    assert result["installed"] is False


def test_uninstall_loader_not_installed_idempotent(game: Path):
    build(game, {"Mods/MyMod/manifest.json": "{}"})
    result = ml.uninstall_loader(game, "smapi")
    assert result["removed"] == []
    assert result["kept_mods"] == ["Mods"]
    assert result["installed"] is False
    assert "无需移除" in result["message"]
    assert (game / "Mods" / "MyMod").is_dir()
    assert_json_safe(result)


def test_uninstall_loader_errors(game: Path, tmp_path: Path):
    with pytest.raises(ml.ModLoaderError):
        ml.uninstall_loader(game, "definitely-not-a-loader")
    with pytest.raises(ml.ModLoaderError):
        ml.uninstall_loader(game, "")
    with pytest.raises(ml.ModLoaderError):
        ml.uninstall_loader(tmp_path / "not-here", "beplinex")


# ===========================================================================
# 14. 新 API 契约 / JSON-safety
# ===========================================================================


def test_new_public_api_contract():
    for name in (
        "list_loader_backups",
        "restore_loader_backup",
        "scan_native_mods",
        "uninstall_loader",
    ):
        assert name in ml.__all__, name
        assert callable(getattr(ml, name))

    restore_params = py_inspect.signature(ml.restore_loader_backup).parameters
    assert list(restore_params) == ["game_root", "backup_id", "loader_kind"]
    assert (
        restore_params["loader_kind"].kind is py_inspect.Parameter.KEYWORD_ONLY
    )
    assert restore_params["loader_kind"].default == ""

    uninstall_params = py_inspect.signature(ml.uninstall_loader).parameters
    assert list(uninstall_params) == ["game_root", "loader_kind", "remove_mods"]
    assert uninstall_params["remove_mods"].kind is py_inspect.Parameter.KEYWORD_ONLY
    assert uninstall_params["remove_mods"].default is False


def test_new_api_callable_via_getattr(tmp_path: Path):
    root = tmp_path / "game"
    root.mkdir()
    assert getattr(ml, "list_loader_backups")(root)["total"] == 0
    for kind in ("beplinex", "melonloader", "smapi", "skse", "reshade"):
        assert getattr(ml, "scan_native_mods")(root, kind)["loader_kind"] == kind
    assert getattr(ml, "uninstall_loader")(root, "beplinex")["removed"] == []


def test_new_api_json_safe_on_empty_game(tmp_path: Path):
    root = tmp_path / "game"
    root.mkdir()
    assert_json_safe(ml.list_loader_backups(root))
    for kind in ("beplinex", "melonloader", "smapi", "skse", "reshade"):
        assert_json_safe(ml.scan_native_mods(root, kind))
    assert_json_safe(ml.uninstall_loader(root, "beplinex"))
    make_backup(root, "20260101-000000", {"winhttp.dll": b"x"})
    assert_json_safe(ml.restore_loader_backup(root, "20260101-000000"))
