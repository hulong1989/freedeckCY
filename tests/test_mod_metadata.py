"""mod_metadata 核心模块测试。

覆盖范围：
- ``parse_semver`` / ``compare_versions`` / ``version_satisfies``：宽松版本解析、
  多段版本、预发布、比较符 / caret / tilde / 通配符 / 区间 / 或；
- ``normalize_dependency``：Thunderstore 字符串、``id@version``、SMAPI dict、
  可选依赖、非法输入；
- ``read_metadata``：SMAPI / Thunderstore manifest、BepInEx / MelonLoader /
  ReShade 目录结构、README / 文件名回退、损坏 JSON 修复、Unicode、空值、
  不存在路径、只读性、确定性、JSON-safe；
- ``validate_dependencies`` / ``sort_load_order``：缺失 / 可选缺失 / 版本不满足 /
  版本约束 / available / 大小写 / 循环 / 稳定拓扑排序 / 非法输入；
- ``check_game_compatibility``：``*`` / 空 / 比较符 / caret / tilde / 区间 /
  未提供版本 / 无法解析；
- 模块依赖安全：只 import stdlib、不 import decky / 网络 / 进程执行模块。

所有文件系统测试均使用 pytest ``tmp_path``，不联网、不触碰真实游戏目录。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path

import pytest

import mod_metadata as mm

MODULE_PATH = Path(__file__).resolve().parent.parent / "py_modules" / "mod_metadata.py"
METADATA_KEYS = {
    "name",
    "version",
    "author",
    "description",
    "kind",
    "loader",
    "unique_id",
    "dependencies",
    "game_version",
    "source",
    "confidence",
    "warnings",
}


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def write_file(path: Path, data) -> Path:
    """写文本或二进制文件（自动建父目录）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


def write_json(path: Path, payload) -> Path:
    return write_file(path, json.dumps(payload, ensure_ascii=False))


def make_manifest_dir(tmp_path: Path, payload, dirname: str = "mod") -> Path:
    root = tmp_path / dirname
    root.mkdir(parents=True, exist_ok=True)
    write_json(root / "manifest.json", payload)
    return root


def make_mod(mod_id: str, version: str = "1.0.0", deps=None) -> dict:
    return {
        "id": mod_id,
        "name": mod_id.upper(),
        "version": version,
        "dependencies": deps if deps is not None else [],
    }


def make_dep(dep_id: str, version: str = "", required: bool = True) -> dict:
    return {"id": dep_id, "version": version, "required": required}


# ---------------------------------------------------------------------------
# parse_semver
# ---------------------------------------------------------------------------


def test_parse_semver_basic():
    parsed = mm.parse_semver("1.2.3")
    assert parsed["valid"] is True
    assert (parsed["major"], parsed["minor"], parsed["patch"]) == (1, 2, 3)
    assert parsed["parts"] == [1, 2, 3]
    assert parsed["prerelease"] == ""
    assert parsed["build"] == ""
    json.dumps(parsed)


def test_parse_semver_extended_forms():
    assert mm.parse_semver("v1.2.3")["valid"] is True
    assert mm.parse_semver("V2")["major"] == 2
    four = mm.parse_semver("1.2.3.4")
    assert four["valid"] is True
    assert four["parts"] == [1, 2, 3, 4]
    pre = mm.parse_semver("1.2.3-beta.1+build.5")
    assert pre["prerelease"] == "beta.1"
    assert pre["build"] == "build.5"
    assert mm.parse_semver(1.2)["valid"] is True


def test_parse_semver_invalid_is_lenient_and_json_safe():
    for value in (None, "", "banana", "1..2", "  ", 3 + 4j):
        parsed = mm.parse_semver(value)
        assert parsed["valid"] is False
        assert parsed["parts"] == []
        assert parsed["major"] == 0
        json.dumps(parsed)


def test_compare_versions_numeric_and_padding():
    assert mm.compare_versions("1.2", "1.2.0") == 0
    assert mm.compare_versions("1.2.10", "1.2.9") == 1
    assert mm.compare_versions("1.2.9", "1.2.10") == -1
    assert mm.compare_versions("v1.0", "1.0") == 0
    assert mm.compare_versions("1.0.0.1", "1.0.0") == 1
    assert mm.compare_versions("2", "1.9.9") == 1


def test_compare_versions_prerelease():
    assert mm.compare_versions("1.0.0-beta", "1.0.0") == -1
    assert mm.compare_versions("1.0.0", "1.0.0-beta") == 1
    assert mm.compare_versions("1.0.0-alpha", "1.0.0-beta") == -1
    assert mm.compare_versions("1.0.0-beta.2", "1.0.0-beta.10") == -1
    assert mm.compare_versions("1.0.0-rc.1", "1.0.0-rc.1") == 0


def test_compare_versions_lenient_fallback():
    assert mm.compare_versions(None, "") == 0
    assert mm.compare_versions("abc", "abc") == 0
    assert mm.compare_versions("abc", "abd") == -1
    assert mm.compare_versions("mod-2", "mod-10") == -1
    json.dumps(mm.compare_versions("x", "y"))


def test_version_satisfies_operators():
    assert mm.version_satisfies("1.2.3", "*") is True
    assert mm.version_satisfies("1.2.3", "") is True
    assert mm.version_satisfies("1.2.3", "ANY") is True
    assert mm.version_satisfies("1.2.3", "1.2.3") is True
    assert mm.version_satisfies("1.2.4", "1.2.3") is False
    assert mm.version_satisfies("1.2.4", "=1.2.4") is True
    assert mm.version_satisfies("1.2.4", ">=1.2.3") is True
    assert mm.version_satisfies("1.2.2", "<=1.2.3") is True
    assert mm.version_satisfies("1.2.3", ">1.2.3") is False
    assert mm.version_satisfies("1.2.3", "<1.2.3") is False


def test_version_satisfies_caret_and_tilde():
    assert mm.version_satisfies("1.9.0", "^1.2.3") is True
    assert mm.version_satisfies("2.0.0", "^1.2.3") is False
    assert mm.version_satisfies("1.2.2", "^1.2.3") is False
    assert mm.version_satisfies("0.2.9", "^0.2.3") is True
    assert mm.version_satisfies("0.3.0", "^0.2.3") is False
    assert mm.version_satisfies("1.2.9", "~1.2.3") is True
    assert mm.version_satisfies("1.3.0", "~1.2.3") is False
    assert mm.version_satisfies("1.2.9", "~1.2") is True
    assert mm.version_satisfies("1.9.0", "~1") is True
    assert mm.version_satisfies("2.0.0", "~1") is False


def test_version_satisfies_wildcard_and_ranges():
    assert mm.version_satisfies("1.2.7", "1.2.*") is True
    assert mm.version_satisfies("1.2.7", "1.2.x") is True
    assert mm.version_satisfies("1.3.0", "1.2.*") is False
    assert mm.version_satisfies("1.5.0", "1.*") is True
    assert mm.version_satisfies("1.5.0", ">=1.0 <2.0") is True
    assert mm.version_satisfies("2.0.1", ">=1.0 <2.0") is False
    assert mm.version_satisfies("1.5.0", ">=1.0, <2.0") is True
    assert mm.version_satisfies("1.5.0", "<1.0 || >=1.4") is True
    assert mm.version_satisfies("1.2.3", "<1.0 || >=1.4") is False


def test_version_satisfies_invalid_inputs_return_false():
    assert mm.version_satisfies("1.2.3", "garbage") is False
    assert mm.version_satisfies("abc", ">=1.0") is False
    assert mm.version_satisfies(None, ">=1.0") is False
    assert mm.version_satisfies("", "*") is True
    json.dumps(mm.version_satisfies("1.0", ">=1"))


# ---------------------------------------------------------------------------
# normalize_dependency
# ---------------------------------------------------------------------------


def test_normalize_thunderstore_strings():
    dep = mm.normalize_dependency("BepInEx-BepInExPack-5.4.2100")
    assert dep == {"id": "BepInEx-BepInExPack", "version": "5.4.2100", "required": True}
    multi = mm.normalize_dependency("Author-My-Mod-1.0.0-beta")
    assert multi == {"id": "Author-My-Mod", "version": "1.0.0-beta", "required": True}
    no_version = mm.normalize_dependency("Author-Mod")
    assert no_version == {"id": "Author-Mod", "version": "", "required": True}
    four = mm.normalize_dependency("Author-Mod-1.2.3.4")
    assert four["id"] == "Author-Mod"
    assert four["version"] == "1.2.3.4"


def test_normalize_string_variants():
    at = mm.normalize_dependency("Pathoschild.ContentPatcher@2.0.0")
    assert at["id"] == "Pathoschild.ContentPatcher"
    assert at["version"] == "2.0.0"
    spaced = mm.normalize_dependency("Pathoschild.ContentPatcher 2.0.0")
    assert spaced["id"] == "Pathoschild.ContentPatcher"
    assert spaced["version"] == "2.0.0"
    comparator = mm.normalize_dependency(">=1.0.0")
    assert comparator["id"] == ""
    assert comparator["version"] == ">=1.0.0"
    quoted = mm.normalize_dependency("'Quoted-Mod-1.0.0'")
    assert quoted["id"] == "Quoted-Mod"
    assert quoted["version"] == "1.0.0"
    stripped = mm.normalize_dependency("v1.2.3")
    assert stripped["id"] == "v1.2.3"


def test_normalize_smapi_mapping():
    dep = mm.normalize_dependency(
        {"UniqueID": "Pathoschild.ContentPatcher", "MinimumVersion": "2.0.0", "IsRequired": True}
    )
    assert dep == {
        "id": "Pathoschild.ContentPatcher",
        "version": "2.0.0",
        "required": True,
    }
    optional = mm.normalize_dependency(
        {"UniqueID": "A.Lib", "MinimumVersion": "1.0", "IsRequired": False}
    )
    assert optional["required"] is False
    assert optional["version"] == "1.0"


def test_normalize_mapping_lowercase_and_optional():
    dep = mm.normalize_dependency({"id": "a", "version": "1.0", "required": "no"})
    assert dep == {"id": "a", "version": "1.0", "required": False}
    optional = mm.normalize_dependency({"name": "Some Mod", "optional": True})
    assert optional["id"] == "Some Mod"
    assert optional["required"] is False
    no_version = mm.normalize_dependency({"id": "a", "required": "yes"})
    assert no_version == {"id": "a", "version": "", "required": True}


def test_normalize_invalid_inputs_are_lenient():
    for value in (None, 123, 3.5, True, [], {"foo": "bar"}):
        dep = mm.normalize_dependency(value)
        assert set(dep) == {"id", "version", "required"}
        assert dep["id"] == ""
        assert dep["required"] is True
    json.dumps(mm.normalize_dependency(None))


def test_normalize_is_idempotent_and_json_safe():
    dep = mm.normalize_dependency("Author-Mod-1.0.0")
    assert mm.normalize_dependency(dep) == dep
    assert set(dep) == {"id", "version", "required"}
    json.dumps(dep)


# ---------------------------------------------------------------------------
# read_metadata - SMAPI
# ---------------------------------------------------------------------------


def test_read_smapi_manifest_full(tmp_path):
    payload = {
        "Name": "Automate",
        "Author": "Pathoschild",
        "Version": "2.0.0",
        "Description": "自动化农场",
        "UniqueID": "Pathoschild.Automate",
        "EntryDll": "Automate.dll",
        "MinimumApiVersion": "4.0.0",
        "MinimumGameVersion": "1.6.0",
        "Dependencies": [
            {
                "UniqueID": "Pathoschild.ContentPatcher",
                "MinimumVersion": "2.0.0",
                "IsRequired": True,
            }
        ],
    }
    root = make_manifest_dir(tmp_path, payload, "smapi")
    result = mm.read_metadata(str(root))

    assert set(result) == METADATA_KEYS
    assert result["name"] == "Automate"
    assert result["version"] == "2.0.0"
    assert result["author"] == "Pathoschild"
    assert result["description"] == "自动化农场"
    assert result["kind"] == "code-mod"
    assert result["loader"] == "smapi"
    assert result["unique_id"] == "Pathoschild.Automate"
    assert result["dependencies"] == [
        {"id": "Pathoschild.ContentPatcher", "version": "2.0.0", "required": True}
    ]
    assert result["game_version"] == ">=1.6.0"
    assert result["source"] == str(root)
    assert result["confidence"] >= 0.9
    assert result["warnings"] == []
    json.dumps(result)


def test_read_smapi_content_pack(tmp_path):
    payload = {
        "Name": "Big Farm Pack",
        "Author": "Alice",
        "Version": "1.2.0",
        "Description": "内容包",
        "UniqueID": "Alice.BigFarmPack",
        "MinimumApiVersion": "4.0.0",
        "ContentPackFor": {
            "UniqueID": "Pathoschild.ContentPatcher",
            "MinimumVersion": "2.0.0",
        },
        "Dependencies": [
            {"UniqueID": "A.Lib", "MinimumVersion": "1.0.0", "IsRequired": False}
        ],
    }
    result = mm.read_metadata(str(make_manifest_dir(tmp_path, payload, "content-pack")))
    assert result["kind"] == "content-pack"
    assert result["loader"] == "smapi"
    dependency_ids = [dep["id"] for dep in result["dependencies"]]
    assert dependency_ids == ["A.Lib", "Pathoschild.ContentPatcher"]
    assert result["dependencies"][0]["required"] is False
    assert result["dependencies"][1]["required"] is True
    assert result["warnings"] == []


def test_read_smapi_missing_fields_warns(tmp_path):
    payload = {"EntryDll": "X.dll"}
    result = mm.read_metadata(str(make_manifest_dir(tmp_path, payload, "partial")))
    assert result["loader"] == "smapi"
    assert result["kind"] == "code-mod"
    joined = "\n".join(result["warnings"])
    assert "Name" in joined
    assert "Version" in joined
    assert "UniqueID" in joined
    assert result["confidence"] < 0.9
    json.dumps(result)


def test_read_smapi_ignores_invalid_dependency_entries(tmp_path):
    payload = {
        "Name": "X",
        "Version": "1.0.0",
        "UniqueID": "X.Mod",
        "Dependencies": [None, 123, {}, {"UniqueID": "Good.Dep"}],
    }
    result = mm.read_metadata(str(make_manifest_dir(tmp_path, payload, "deps")))
    assert result["dependencies"] == [{"id": "Good.Dep", "version": "", "required": True}]
    joined = "\n".join(result["warnings"])
    assert "依赖项" in joined


def test_read_smapi_unicode_values(tmp_path):
    payload = {
        "Name": "农场助手·测试",
        "Author": "某作者",
        "Version": "1.0.0",
        "Description": "支持中文与 emoji 🎮",
        "UniqueID": "作者.农场助手",
    }
    result = mm.read_metadata(str(make_manifest_dir(tmp_path, payload, "unicode")))
    assert result["name"] == "农场助手·测试"
    assert result["author"] == "某作者"
    assert "🎮" in result["description"]
    assert result["unique_id"] == "作者.农场助手"
    serialized = json.dumps(result, ensure_ascii=False)
    assert "农场助手" in serialized


# ---------------------------------------------------------------------------
# read_metadata - Thunderstore
# ---------------------------------------------------------------------------


def test_read_thunderstore_manifest_with_dirname_author(tmp_path):
    root = tmp_path / "SomeAuthor-SomeMod-1.2.3"
    root.mkdir()
    write_json(
        root / "manifest.json",
        {
            "name": "SomeMod",
            "version_number": "1.2.3",
            "website_url": "",
            "description": "Thunderstore 包",
            "dependencies": [
                "BepInEx-BepInExPack-5.4.2100",
                "SomeAuthor-Other-2.0.0",
            ],
        },
    )
    result = mm.read_metadata(str(root))
    assert result["name"] == "SomeMod"
    assert result["version"] == "1.2.3"
    assert result["author"] == "SomeAuthor"
    assert result["unique_id"] == "SomeAuthor-SomeMod"
    assert result["loader"] == "thunderstore"
    assert result["kind"] == "unknown"
    assert result["dependencies"] == [
        {"id": "BepInEx-BepInExPack", "version": "5.4.2100", "required": True},
        {"id": "SomeAuthor-Other", "version": "2.0.0", "required": True},
    ]
    assert result["confidence"] >= 0.85
    json.dumps(result)


def test_read_thunderstore_under_bepinex(tmp_path):
    root = tmp_path / "pkg"
    write_json(
        root / "manifest.json",
        {
            "name": "CoolMod",
            "version_number": "1.0.0",
            "description": "d",
            "dependencies": [],
        },
    )
    write_file(root / "BepInEx" / "plugins" / "CoolMod.dll", b"\x00MZfake")
    result = mm.read_metadata(str(root))
    assert result["loader"] == "bepinex"
    assert result["kind"] == "code-mod"
    assert result["name"] == "CoolMod"
    assert result["warnings"] == []


def test_read_thunderstore_invalid_dependency_filtered(tmp_path):
    root = tmp_path / "pkg"
    write_json(
        root / "manifest.json",
        {
            "name": "Mod",
            "version_number": "1.0.0",
            "dependencies": ["", "BepInEx-BepInExPack-5.4.2100"],
        },
    )
    result = mm.read_metadata(str(root))
    assert len(result["dependencies"]) == 1
    assert result["dependencies"][0]["id"] == "BepInEx-BepInExPack"
    assert any("依赖项" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# read_metadata - BepInEx / MelonLoader
# ---------------------------------------------------------------------------


def test_read_bepinex_dll_structure(tmp_path):
    root = tmp_path / "BepInEx" / "plugins"
    write_file(root / "BetterChests-1.2.0.dll", b"\x00MZbinary")
    result = mm.read_metadata(str(root))
    assert result["name"] == "BetterChests"
    assert result["version"] == "1.2.0"
    assert result["kind"] == "code-mod"
    assert result["loader"] == "bepinex"
    assert result["unique_id"] == "BetterChests"
    assert result["dependencies"] == []
    assert 0.5 <= result["confidence"] <= 0.7
    assert any("回退" in warning for warning in result["warnings"])
    json.dumps(result)


def test_read_bepinex_with_readme(tmp_path):
    root = tmp_path / "BepInEx" / "plugins" / "MyMod"
    write_file(root / "MyMod.dll", b"\x00MZ")
    write_file(
        root / "README.md",
        "# My Mod\n\nA great mod for testing things.\n\nAuthor: DevX\nVersion: 4.5.6\n",
    )
    result = mm.read_metadata(str(root))
    assert result["name"] == "MyMod"
    assert result["version"] == "4.5.6"
    assert result["author"] == "DevX"
    assert result["loader"] == "bepinex"
    assert result["kind"] == "code-mod"


def test_read_melonloader_json_and_dll(tmp_path):
    root = tmp_path / "melongame"
    write_json(
        root / "Mods" / "MyMod.json",
        {
            "name": "My Mod",
            "version": "3.1.0",
            "author": "MelonDev",
            "description": "不错的 Mod",
            "dependencies": ["BepInEx-BepInExPack-5.4.2100"],
        },
    )
    write_file(root / "Mods" / "MyMod.dll", b"\x00MZ")
    result = mm.read_metadata(str(root))
    assert result["name"] == "My Mod"
    assert result["version"] == "3.1.0"
    assert result["author"] == "MelonDev"
    assert result["loader"] == "melonloader"
    assert result["kind"] == "code-mod"
    assert result["dependencies"][0]["id"] == "BepInEx-BepInExPack"
    assert result["warnings"] == []


def test_read_melonloader_dll_only(tmp_path):
    root = tmp_path / "melon"
    write_file(root / "Mods" / "PlainMod.dll", b"\x00MZ")
    result = mm.read_metadata(str(root))
    assert result["name"] == "PlainMod"
    assert result["loader"] == "melonloader"
    assert result["kind"] == "code-mod"
    assert 0.4 <= result["confidence"] <= 0.6
    assert any("版本" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# read_metadata - ReShade
# ---------------------------------------------------------------------------


def test_read_reshade_shader(tmp_path):
    root = tmp_path / "reshade-shaders" / "Shaders"
    write_file(root / "NiceShader.fx", "// shader source\n")
    result = mm.read_metadata(str(root))
    assert result["name"] == "NiceShader"
    assert result["kind"] == "shader"
    assert result["loader"] == "reshade"
    assert result["confidence"] <= 0.6
    assert any("回退" in warning for warning in result["warnings"])


def test_read_reshade_preset_ini_metadata(tmp_path):
    root = tmp_path / "presets"
    write_file(
        root / "Cinematic.ini",
        "; Author: Bob\n"
        "; Version: 2.0.0\n"
        "; Description: Nice preset for the game\n"
        "; Game version: >=1.0\n"
        "[Preset]\n"
        "Techniques=1\n",
    )
    result = mm.read_metadata(str(root))
    assert result["name"] == "Cinematic"
    assert result["version"] == "2.0.0"
    assert result["author"] == "Bob"
    assert result["description"] == "Nice preset for the game"
    assert result["game_version"] == ">=1.0"
    assert result["kind"] == "preset"
    assert result["loader"] == "reshade"
    assert 0.4 <= result["confidence"] <= 0.6
    json.dumps(result)


# ---------------------------------------------------------------------------
# read_metadata - README / 文件名回退
# ---------------------------------------------------------------------------


def test_read_readme_fallback(tmp_path):
    root = tmp_path / "cool"
    write_file(
        root / "README.md",
        "# Cool Mod v2.3.4\n"
        "\n"
        "A very cool mod for testing.\n"
        "\n"
        "Author: Alice\n"
        "Version: 2.3.4\n"
        "Requires game version: 1.6.0\n",
    )
    result = mm.read_metadata(str(root))
    assert result["name"] == "Cool Mod"
    assert result["version"] == "2.3.4"
    assert result["author"] == "Alice"
    assert "cool mod" in result["description"].lower()
    assert result["game_version"] == ">=1.6.0"
    assert result["loader"] == "generic"
    assert result["kind"] == "unknown"
    assert result["confidence"] == 0.4
    assert any("回退" in warning for warning in result["warnings"])
    json.dumps(result)


def test_read_readme_plain_title_heuristic(tmp_path):
    root = tmp_path / "moon"
    write_file(root / "README.md", "Moonlight\n\nA mod for testing.\n\nAuthor: Bob\n")
    result = mm.read_metadata(str(root))
    assert result["name"] == "Moonlight"
    assert result["author"] == "Bob"


def test_read_filename_fallback(tmp_path):
    root = tmp_path / "FallbackMod-1.2.3"
    write_file(root / "notes.txt", "plain notes")
    result = mm.read_metadata(str(root))
    assert result["name"] == "FallbackMod"
    assert result["version"] == "1.2.3"
    assert result["loader"] == "generic"
    assert result["confidence"] == 0.25
    assert any("目录名" in warning for warning in result["warnings"])


def test_read_dirname_bracket_author(tmp_path):
    root = tmp_path / "[Alice] Cool Mod-1.5.0"
    write_file(root / "notes.txt", "notes")
    result = mm.read_metadata(str(root))
    assert result["name"] == "Cool Mod"
    assert result["version"] == "1.5.0"
    assert result["author"] == "Alice"


# ---------------------------------------------------------------------------
# read_metadata - 损坏 / 异常 JSON
# ---------------------------------------------------------------------------


def test_read_corrupt_json_warns_and_falls_back(tmp_path):
    root = tmp_path / "broken"
    write_file(root / "manifest.json", '{"Name": "X",')
    result = mm.read_metadata(str(root))
    assert result["name"] == "broken"
    assert result["confidence"] <= 0.25
    joined = "\n".join(result["warnings"])
    assert "manifest.json" in joined
    assert "JSON" in joined


def test_read_json_trailing_comma_repaired(tmp_path):
    root = tmp_path / "salvage"
    write_file(
        root / "manifest.json",
        '{"Name":"Salvaged","Author":"A","Version":"1.0.0","UniqueID":"A.Salvaged",}',
    )
    result = mm.read_metadata(str(root))
    assert result["name"] == "Salvaged"
    assert result["version"] == "1.0.0"
    assert result["author"] == "A"
    assert result["loader"] == "smapi"
    assert any("宽松" in warning for warning in result["warnings"])


def test_read_json_non_object_warns(tmp_path):
    root = tmp_path / "listjson"
    write_file(root / "manifest.json", "[]")
    result = mm.read_metadata(str(root))
    assert result["name"] == "listjson"
    assert any("JSON 对象" in warning for warning in result["warnings"])


def test_read_json_without_metadata_fields_warns(tmp_path):
    root = tmp_path / "wrongkeys"
    write_json(root / "manifest.json", {"foo": "bar"})
    result = mm.read_metadata(str(root))
    assert result["name"] == "wrongkeys"
    assert any("可识别" in warning for warning in result["warnings"])


def test_read_empty_manifest_values(tmp_path):
    root = tmp_path / "emptymanifest"
    write_json(
        root / "manifest.json",
        {"Name": "", "Version": None, "UniqueID": "", "Dependencies": [None, 123]},
    )
    result = mm.read_metadata(str(root))
    assert result["dependencies"] == []
    assert result["warnings"]
    json.dumps(result)


# ---------------------------------------------------------------------------
# read_metadata - 输入边界 / 只读 / 确定性
# ---------------------------------------------------------------------------


def test_read_missing_dir_does_not_raise(tmp_path):
    result = mm.read_metadata(str(tmp_path / "does-not-exist"))
    assert result["confidence"] == 0.0
    assert result["name"] == ""
    assert result["warnings"]
    json.dumps(result)


def test_read_none_and_integer_source_does_not_raise():
    for value in (None, 123, b"", 3.5):
        result = mm.read_metadata(value)
        assert set(result) == METADATA_KEYS
        assert result["confidence"] == 0.0
        assert result["warnings"]
        json.dumps(result)


def test_read_file_path_fallback(tmp_path):
    target = tmp_path / "LooseMod-1.0.0.dll"
    write_file(target, b"\x00binary")
    result = mm.read_metadata(str(target))
    assert result["name"] == "LooseMod"
    assert result["version"] == "1.0.0"
    assert result["kind"] == "code-mod"
    assert result["confidence"] <= 0.3
    assert any("不是目录" in warning for warning in result["warnings"])


def test_read_empty_dir(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    result = mm.read_metadata(str(root))
    assert result["warnings"]
    assert result["confidence"] <= 0.25
    json.dumps(result)


def test_read_metadata_is_read_only_and_deterministic(tmp_path):
    root = tmp_path / "readonly"
    write_file(root / "manifest.json", json.dumps({"Name": "X", "Version": "1.0.0"}))
    write_file(root / "README.md", "# X\n\nSome description text here.\n")
    write_file(root / "BepInEx" / "plugins" / "X.dll", b"\x00MZ")

    def snapshot():
        state = {}
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state

    before = snapshot()
    first = mm.read_metadata(str(root))
    second = mm.read_metadata(str(root))
    after = snapshot()
    assert before == after
    assert first == second
    assert first["source"] == str(root)
    json.dumps(first)


def test_read_metadata_accepts_pathlike(tmp_path):
    root = make_manifest_dir(tmp_path, {"Name": "P", "Version": "1.0.0", "UniqueID": "P.Mod"}, "p")
    result = mm.read_metadata(root)
    assert result["name"] == "P"
    assert result["source"] == str(root)


def test_read_metadata_all_formats_are_json_safe(tmp_path):
    cases = {}

    smapi = tmp_path / "smapi"
    write_json(smapi / "manifest.json", {"Name": "S", "Version": "1.0.0", "UniqueID": "S.Mod"})
    cases["smapi"] = smapi

    thunderstore = tmp_path / "Author-Mod-1.0.0"
    write_json(thunderstore / "manifest.json", {"name": "M", "version_number": "1.0.0"})
    cases["thunderstore"] = thunderstore

    bepinex = tmp_path / "BepInEx" / "plugins"
    write_file(bepinex / "Mod.dll", b"\x00")
    cases["bepinex"] = bepinex

    melon = tmp_path / "melon"
    write_file(melon / "Mods" / "Mod.dll", b"\x00")
    write_json(melon / "Mods" / "Mod.json", {"name": "M", "version": "1.0.0"})
    cases["melon"] = melon

    reshade = tmp_path / "reshade-shaders" / "Shaders"
    write_file(reshade / "S.fx", "// fx")
    cases["reshade"] = reshade

    readme = tmp_path / "readme"
    write_file(readme / "README.md", "# R\n\nSome description text here.\n")
    cases["readme"] = readme

    corrupt = tmp_path / "corrupt"
    write_file(corrupt / "manifest.json", "{broken")
    cases["corrupt"] = corrupt

    empty = tmp_path / "empty"
    empty.mkdir()
    cases["empty"] = empty

    for name, directory in cases.items():
        result = mm.read_metadata(str(directory))
        assert set(result) == METADATA_KEYS, name
        json.dumps(result)
        for dependency in result["dependencies"]:
            assert set(dependency) == {"id", "version", "required"}
            assert isinstance(dependency["required"], bool)


def test_module_imports_are_stdlib_only():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    forbidden_calls = {"eval", "exec", "__import__", "compile"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls
    allowed = {"__future__", "json", "logging", "os", "re", "stat", "typing", "heapq"}
    assert imported <= allowed
    assert "decky" not in imported
    assert "subprocess" not in imported
    assert "socket" not in imported


# ---------------------------------------------------------------------------
# validate_dependencies
# ---------------------------------------------------------------------------


def test_validate_empty():
    result = mm.validate_dependencies([])
    assert result["ok"] is True
    assert result["missing"] == []
    assert result["mismatched"] == []
    assert result["cycles"] == []
    assert result["order"] == []
    assert result["warnings"] == []
    assert mm.validate_dependencies(None)["ok"] is True
    json.dumps(result)


def test_validate_satisfied_orders_dependency_first():
    result = mm.validate_dependencies([make_mod("a", deps=[make_dep("b")]), make_mod("b")])
    assert result["ok"] is True
    assert result["order"] == ["b", "a"]
    assert result["missing"] == []
    assert result["cycles"] == []


def test_validate_missing_required_dependency():
    result = mm.validate_dependencies(
        [make_mod("a", deps=[make_dep("b", "2.0.0")])]
    )
    assert result["ok"] is False
    assert result["missing"] == [{"mod": "a", "id": "b", "version": "2.0.0"}]
    assert any("缺少依赖" in warning for warning in result["warnings"])
    assert result["order"] == ["a"]


def test_validate_optional_missing_dependency_is_ok():
    result = mm.validate_dependencies(
        [make_mod("a", deps=[make_dep("b", required=False)])]
    )
    assert result["ok"] is True
    assert result["missing"] == []
    assert any("可选依赖未安装" in warning for warning in result["warnings"])


def test_validate_version_mismatch():
    result = mm.validate_dependencies(
        [
            make_mod("a", deps=[make_dep("b", "2.0.0")]),
            make_mod("b", "1.5.0"),
        ]
    )
    assert result["ok"] is False
    assert result["mismatched"] == [
        {"mod": "a", "id": "b", "version": "2.0.0", "actual": "1.5.0", "optional": False}
    ]
    assert any("依赖版本不满足" in warning for warning in result["warnings"])


def test_validate_version_minimum_semantics():
    assert (
        mm.validate_dependencies(
            [make_mod("a", deps=[make_dep("b", "2.0.0")]), make_mod("b", "2.5.0")]
        )["ok"]
        is True
    )
    assert (
        mm.validate_dependencies(
            [make_mod("a", deps=[make_dep("b", "2.0.0")]), make_mod("b", "1.9.9")]
        )["ok"]
        is False
    )


def test_validate_explicit_version_constraint_forms():
    satisfied = mm.validate_dependencies(
        [make_mod("a", deps=[make_dep("b", ">=2.0.0")]), make_mod("b", "2.0.0")]
    )
    assert satisfied["ok"] is True
    caret = mm.validate_dependencies(
        [make_mod("a", deps=[make_dep("b", "^2.0")]), make_mod("b", "3.0.0")]
    )
    assert caret["ok"] is False
    assert caret["mismatched"][0]["version"] == "^2.0"


def test_validate_optional_version_mismatch_is_warning_only():
    result = mm.validate_dependencies(
        [
            make_mod("a", deps=[make_dep("b", "2.0.0", required=False)]),
            make_mod("b", "1.0.0"),
        ]
    )
    assert result["ok"] is True
    assert result["mismatched"][0]["optional"] is True
    assert any("可选依赖版本不满足" in warning for warning in result["warnings"])


def test_validate_available_variants():
    mod = make_mod("a", deps=[make_dep("b", "2.0.0")])
    from_dict = mm.validate_dependencies([mod], available={"b": "2.1.0"})
    assert from_dict["ok"] is True
    assert from_dict["missing"] == []
    assert from_dict["order"] == ["a"]

    from_list = mm.validate_dependencies([mod], available=[{"id": "b", "version": "2.1.0"}])
    assert from_list["ok"] is True

    from_nested = mm.validate_dependencies([mod], available={"b": {"version": "2.1.0"}})
    assert from_nested["ok"] is True

    case_insensitive = mm.validate_dependencies([mod], available={"B": "2.1.0"})
    assert case_insensitive["ok"] is True


def test_validate_available_without_version_is_lenient():
    result = mm.validate_dependencies(
        [make_mod("a", deps=[make_dep("b", ">=2.0.0")])], available=["b"]
    )
    assert result["ok"] is True
    assert result["missing"] == []
    assert any("无法校验依赖版本" in warning for warning in result["warnings"])


def test_validate_invalid_available_is_lenient():
    result = mm.validate_dependencies([make_mod("a")], available=123)
    assert result["ok"] is True
    assert any("available" in warning for warning in result["warnings"])


def test_validate_cycle_path_and_ok():
    result = mm.validate_dependencies(
        [
            make_mod("a", deps=[make_dep("b")]),
            make_mod("b", deps=[make_dep("a")]),
        ]
    )
    assert result["ok"] is False
    assert result["cycles"] == [["a", "b", "a"]]
    assert sorted(result["order"]) == ["a", "b"]
    assert any("循环依赖" in warning for warning in result["warnings"])


def test_validate_self_cycle():
    result = mm.validate_dependencies([make_mod("x", deps=[make_dep("x")])])
    assert result["ok"] is False
    assert result["cycles"] == [["x", "x"]]


def test_validate_three_node_cycle():
    result = mm.validate_dependencies(
        [
            make_mod("a", deps=[make_dep("b")]),
            make_mod("b", deps=[make_dep("c")]),
            make_mod("c", deps=[make_dep("a")]),
        ]
    )
    assert result["cycles"] == [["a", "b", "c", "a"]]
    assert result["ok"] is False


def test_validate_stable_input_order_for_independent_mods():
    result = mm.validate_dependencies([make_mod("z"), make_mod("a"), make_mod("m")])
    assert result["order"] == ["z", "a", "m"]


def test_validate_diamond_dependency_order():
    result = mm.validate_dependencies(
        [
            make_mod("app", deps=[make_dep("left"), make_dep("right")]),
            make_mod("left", deps=[make_dep("base")]),
            make_mod("right", deps=[make_dep("base")]),
            make_mod("base"),
        ]
    )
    assert result["ok"] is True
    assert result["order"].index("base") < result["order"].index("left")
    assert result["order"].index("base") < result["order"].index("right")
    assert result["order"].index("left") < result["order"].index("app")
    assert result["order"].index("right") < result["order"].index("app")


def test_validate_case_insensitive_ids():
    result = mm.validate_dependencies(
        [
            {"id": "Alpha", "version": "1.0.0", "dependencies": ["beta"]},
            {"id": "BETA", "version": "2.0.0", "dependencies": []},
        ]
    )
    assert result["ok"] is True
    assert result["missing"] == []
    assert result["order"] == ["BETA", "Alpha"]


def test_validate_dependency_strings_and_smapi_dicts():
    thunderstore = mm.validate_dependencies(
        [
            make_mod("a", deps=["BepInEx-BepInExPack-5.4.2100"]),
            make_mod("BepInEx-BepInExPack", "5.4.2100"),
        ]
    )
    assert thunderstore["ok"] is True

    smapi = mm.validate_dependencies(
        [
            {
                "id": "a",
                "version": "1.0.0",
                "dependencies": [
                    {"UniqueID": "b.lib", "MinimumVersion": "1.2.0", "IsRequired": True}
                ],
            },
            {"id": "b.lib", "version": "1.3.0"},
        ]
    )
    assert smapi["ok"] is True


def test_validate_duplicate_ids_warn_once():
    result = mm.validate_dependencies([make_mod("a"), make_mod("a")])
    assert result["order"] == ["a"]
    assert result["ok"] is True
    assert any("重复" in warning for warning in result["warnings"])


def test_validate_invalid_mod_entries_are_lenient():
    result = mm.validate_dependencies([None, "not-a-mod", 42])
    assert result["ok"] is True
    assert result["order"] == []
    assert len(result["warnings"]) >= 3


def test_validate_missing_id_derived_from_name():
    result = mm.validate_dependencies([{"name": "Foo", "version": "1.0.0"}])
    assert result["order"] == ["Foo"]
    assert any("缺少 id" in warning for warning in result["warnings"])


def test_validate_accepts_single_mapping_and_keyword_available():
    result = mm.validate_dependencies({"id": "a"}, available={})
    assert result["order"] == ["a"]
    json.dumps(result)


# ---------------------------------------------------------------------------
# sort_load_order
# ---------------------------------------------------------------------------


def test_sort_load_order_dependency_first():
    result = mm.sort_load_order([make_mod("a", deps=["b"]), make_mod("b")])
    assert set(result) == {"order", "cycles", "warnings"}
    assert result["order"] == ["b", "a"]
    assert result["cycles"] == []
    json.dumps(result)


def test_sort_load_order_stable_input_order():
    result = mm.sort_load_order([make_mod("z"), make_mod("a"), make_mod("m")])
    assert result["order"] == ["z", "a", "m"]


def test_sort_load_order_cycles_reported():
    result = mm.sort_load_order(
        [make_mod("a", deps=["b"]), make_mod("b", deps=["a"])]
    )
    assert result["cycles"] == [["a", "b", "a"]]
    assert sorted(result["order"]) == ["a", "b"]
    assert any("循环依赖" in warning for warning in result["warnings"])


def test_sort_load_order_empty_and_json_safe():
    result = mm.sort_load_order([])
    assert result == {"order": [], "cycles": [], "warnings": []}
    json.dumps(result)


# ---------------------------------------------------------------------------
# check_game_compatibility
# ---------------------------------------------------------------------------


def test_compat_star_and_empty_requirement():
    assert mm.check_game_compatibility({"game_version": "*"}, "1.6.0") == {
        "ok": True,
        "warning": "",
    }
    assert mm.check_game_compatibility({"game_version": ""}, "1.6.0")["ok"] is True
    assert mm.check_game_compatibility({}, "1.6.0")["ok"] is True
    assert mm.check_game_compatibility(None, "1.6.0")["ok"] is True


def test_compat_minimum_requirement():
    assert mm.check_game_compatibility({"game_version": ">=1.6.0"}, "1.6.10")["ok"] is True
    mismatch = mm.check_game_compatibility({"game_version": ">=1.6.0"}, "1.5.9")
    assert mismatch["ok"] is False
    assert "1.6.0" in mismatch["warning"]
    # 裸版本按最低版本理解（产品语义）
    assert mm.check_game_compatibility({"game_version": "1.6.0"}, "1.6.5")["ok"] is True
    assert mm.check_game_compatibility({"game_version": "1.6.0"}, "1.5.0")["ok"] is False


def test_compat_minimum_game_version_key():
    assert mm.check_game_compatibility({"MinimumGameVersion": "1.6"}, "1.7.0")["ok"] is True
    assert mm.check_game_compatibility({"MinimumGameVersion": "1.6"}, "1.5.0")["ok"] is False


def test_compat_exact_equality():
    assert mm.check_game_compatibility({"game_version": "=1.6.0"}, "1.6.0")["ok"] is True
    assert mm.check_game_compatibility({"game_version": "=1.6.0"}, "1.6.1")["ok"] is False


def test_compat_caret_tilde_and_range():
    assert mm.check_game_compatibility({"game_version": "^1.2"}, "1.9.0")["ok"] is True
    assert mm.check_game_compatibility({"game_version": "^1.2"}, "2.0.0")["ok"] is False
    assert mm.check_game_compatibility({"game_version": "~1.2.3"}, "1.2.9")["ok"] is True
    assert mm.check_game_compatibility({"game_version": "~1.2.3"}, "1.3.0")["ok"] is False
    assert mm.check_game_compatibility({"game_version": ">=1.0 <2.0"}, "1.5.0")["ok"] is True
    assert mm.check_game_compatibility({"game_version": ">=1.0 <2.0"}, "2.5.0")["ok"] is False
    assert mm.check_game_compatibility({"game_version": "<1.0 || >=1.4"}, "1.5.0")["ok"] is True


def test_compat_unknown_actual_and_invalid_requirement():
    unknown = mm.check_game_compatibility({"game_version": ">=1.6.0"}, "")
    assert unknown["ok"] is True
    assert unknown["warning"]

    invalid = mm.check_game_compatibility({"game_version": "banana"}, "1.6.0")
    assert invalid["ok"] is True
    assert invalid["warning"]


def test_compat_accepts_metadata_dict_and_string(tmp_path):
    root = make_manifest_dir(
        tmp_path,
        {
            "Name": "S",
            "Version": "1.0.0",
            "UniqueID": "S.Mod",
            "MinimumGameVersion": "1.6.0",
        },
        "compat",
    )
    metadata = mm.read_metadata(str(root))
    assert metadata["game_version"] == ">=1.6.0"
    assert mm.check_game_compatibility(metadata, "1.7.0")["ok"] is True
    assert mm.check_game_compatibility(">=2.0", "1.0")["ok"] is False


def test_compat_output_shape_json_safe():
    result = mm.check_game_compatibility({"game_version": ">=1.0"}, "1.0.0")
    assert set(result) == {"ok", "warning"}
    assert isinstance(result["ok"], bool)
    assert isinstance(result["warning"], str)
    json.dumps(result)


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "read_metadata",
        "normalize_dependency",
        "parse_semver",
        "compare_versions",
        "version_satisfies",
        "validate_dependencies",
        "sort_load_order",
        "check_game_compatibility",
    ],
)
def test_public_api_available(name):
    assert callable(getattr(mm, name))


def test_readme_symlink_is_skipped(tmp_path):
    """README 是符号链接时用 lstat 跳过，不跟随读取目录外文件。"""
    outside = tmp_path / "outside-readme.md"
    outside.write_text(
        "# Outside Title\n\nAuthor: Evil\n", encoding="utf-8"
    )
    root = tmp_path / "ModDir"
    write_file(root / "data.txt", "content")
    try:
        os.symlink(outside, root / "README.md")
    except (OSError, NotImplementedError):  # pragma: no cover - 平台不支持符号链接
        pytest.skip("当前平台不支持创建符号链接")

    result = mm.read_metadata(str(root))
    assert result["name"] != "Outside Title"
    assert result["author"] != "Evil"
    assert result["confidence"] < mm.CONFIDENCE_README
    assert any("符号链接" in warning for warning in result["warnings"])
