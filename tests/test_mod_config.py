"""Mod 配置编辑器核心模块测试（纯 stdlib、全离线）。

覆盖 ``py_modules/mod_config.py``：

- 发现：BepInEx / SMAPI / MelonLoader / SKSE / ReShade 已知位置、item 字段与
  id 公式、BepInEx 200 上限、只扫已知位置、符号链接 / 隐藏目录 / 二进制 / 非
  UTF-8 / 超过 1MB 跳过、1MB 边界；
- 读取：文本 / 备份列表、非法与不存在的 id、符号链接 / 越界 / 过大 / 二进制拒绝；
- 保存：JSON 行列错误、BepInEx cfg 容忍校验、toml/yaml/text 仅基础文本校验、
  文本类型 / UTF-8 / 大小 / NUL 校验、保留权限位、默认 0644、临时文件 +
  fsync + os.replace 原子写、写失败与备份失败不破坏原文件；
- 备份：0600 文件 / 0700 目录、UTC 时间戳唯一 id、保留最近 10 份、恢复最新 /
  指定备份 / 恢复前再备份、越界与符号链接备份拒绝、备份目录被替换为符号链接；
- 并发：多线程保存被 RLock 串行化，不产生损坏文件或重复备份 id。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import mod_config

GAME_ID = "game-1"
MAX = mod_config.MAX_CONFIG_BYTES


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def _id_for(relpath: str) -> str:
    return "cfg-" + hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:12]


def _symlink_or_skip(target, link) -> None:
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持符号链接")


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(str(path)).st_mode)


class _Env:
    """临时 game_root + mods_root 环境与便捷操作。"""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.game = tmp_path / "Game"
        self.game.mkdir(parents=True, exist_ok=True)
        self.mods = tmp_path / "state" / "mod_manager"
        self.gid = GAME_ID

    # -- 文件 --
    def path(self, rel: str) -> Path:
        return self.game / rel

    def write(self, rel: str, data, mode=None) -> Path:
        target = self.game / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            target.write_bytes(data)
        else:
            target.write_text(str(data), encoding="utf-8")
        if mode is not None:
            os.chmod(target, mode)
        return target

    # -- 核心调用 --
    def discover(self):
        return mod_config.discover_configs(str(self.game), str(self.mods), self.gid)

    def items(self):
        return {item["path"]: item for item in self.discover()["items"]}

    def item(self, rel: str):
        return self.items()[rel]

    def cid(self, rel: str) -> str:
        return _id_for(rel)

    def read(self, rel: str, cid=None):
        return mod_config.read_config(
            str(self.game),
            str(self.mods),
            self.gid,
            self.cid(rel) if cid is None else cid,
        )

    def save(self, rel: str, text, cid=None):
        return mod_config.save_config(
            str(self.game),
            str(self.mods),
            self.gid,
            self.cid(rel) if cid is None else cid,
            text,
        )

    def restore(self, rel: str, bid: str = "", cid=None):
        return mod_config.restore_backup(
            str(self.game),
            str(self.mods),
            self.gid,
            self.cid(rel) if cid is None else cid,
            bid,
        )

    def list_backups(self, rel: str):
        return mod_config.list_backups(
            str(self.game), str(self.mods), self.gid, self.cid(rel)
        )

    def backup_dir(self, rel: str) -> Path:
        return self.mods / self.gid / "config_backups" / self.cid(rel)

    def backup_path(self, rel: str, bid: str) -> Path:
        return self.backup_dir(rel) / (bid + ".bak")

    def backup_text(self, rel: str, bid: str) -> str:
        return self.backup_path(rel, bid).read_text(encoding="utf-8")


@pytest.fixture()
def env(tmp_path) -> _Env:
    return _Env(tmp_path)


# ---------------------------------------------------------------------------
# 1) 配置发现
# ---------------------------------------------------------------------------


def test_discover_bepinex_configs_and_exact_item_shape(env):
    env.write("BepInEx/config/MyMod.cfg", "[General]\nEnabled = true\n")
    env.write("BepInEx/config/nested/Other.json", '{"enabled": true}\n')
    env.write("BepInEx/config/notes.txt", "hello\n")
    env.write("BepInEx/config/plugin.dll", b"MZ")
    env.write("BepInEx/config/.hidden/secret.cfg", "[General]\nA = 1\n")
    env.write("BepInEx/config/.secret.cfg", "[General]\nA = 1\n")
    env.write("BepInEx/plugins/Plugin.cfg", "[General]\nA = 1\n")

    result = env.discover()
    assert set(result) == {"items", "warnings"}
    assert result["warnings"] == []
    items = {item["path"]: item for item in result["items"]}
    assert set(items) == {
        "BepInEx/config/MyMod.cfg",
        "BepInEx/config/nested/Other.json",
        "BepInEx/config/notes.txt",
    }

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
    for item in items.values():
        assert set(item) == required_keys
        assert item["id"] == _id_for(item["path"])
        assert item["scope"] == "game"
        assert item["mod_id"] == ""
        assert item["mod_name"] == ""
        assert item["backup_count"] == 0
        assert item["editable"] is True
        assert isinstance(item["size_bytes"], int)
        assert isinstance(item["mtime"], int)

    cfg = items["BepInEx/config/MyMod.cfg"]
    assert cfg["name"] == "MyMod.cfg"
    assert cfg["format"] == "cfg"
    assert cfg["size_bytes"] == os.path.getsize(env.path("BepInEx/config/MyMod.cfg"))
    assert cfg["mtime"] == int(os.stat(env.path("BepInEx/config/MyMod.cfg")).st_mtime)

    nested = items["BepInEx/config/nested/Other.json"]
    assert nested["name"] == "nested/Other.json"
    assert nested["format"] == "json"
    assert items["BepInEx/config/notes.txt"]["format"] == "text"

    # 稳定排序 / 幂等：重复发现结果完全一致。
    again = env.discover()
    assert again == result
    assert [item["path"] for item in result["items"]] == sorted(items)


def test_discover_allows_all_bepinex_extensions(env):
    names = [
        "a.cfg",
        "b.ini",
        "c.json",
        "d.toml",
        "e.yaml",
        "f.yml",
        "g.txt",
        "h.dLL",
        "i.conf",
    ]
    for name in names:
        env.write(f"BepInEx/config/{name}", "x = 1\n")
    paths = set(env.items())
    assert paths == {
        "BepInEx/config/a.cfg",
        "BepInEx/config/b.ini",
        "BepInEx/config/c.json",
        "BepInEx/config/d.toml",
        "BepInEx/config/e.yaml",
        "BepInEx/config/f.yml",
        "BepInEx/config/g.txt",
    }
    formats = {item["name"]: item["format"] for item in env.items().values()}
    assert formats["e.yaml"] == "yaml"
    assert formats["f.yml"] == "yaml"
    assert formats["g.txt"] == "text"


def test_discover_smapi_mod_configs(env):
    env.write("Mods/CoolMod/config.json", '{"a": 1}\n')
    env.write("Mods/CoolMod/config-extra.json", '{"b": 2}\n')
    env.write("Mods/CoolMod/config.json.bak", '{"old": 1}\n')
    env.write("Mods/CoolMod/other.json", '{"c": 3}\n')
    env.write("Mods/CoolMod/nested/config.json", '{"deep": 1}\n')
    env.write("Mods/OtherMod/config2.json", '{"d": 4}\n')
    env.write("Mods/OtherMod/config.txt", "not json\n")
    env.write("Mods/.HiddenMod/config.json", '{"e": 5}\n')
    env.write("Mods/OtherMod/.config.json", '{"f": 6}\n')

    items = env.items()
    assert set(items) == {
        "Mods/CoolMod/config.json",
        "Mods/CoolMod/config-extra.json",
        "Mods/OtherMod/config2.json",
    }
    first = items["Mods/CoolMod/config.json"]
    assert first["name"] == "CoolMod/config.json"
    assert first["format"] == "json"
    assert first["scope"] == "mod"
    assert first["mod_name"] == "CoolMod"
    assert first["mod_id"] == "CoolMod"
    assert items["Mods/OtherMod/config2.json"]["mod_name"] == "OtherMod"


def test_discover_smapi_skips_symlinked_mod_dir_and_file(env):
    outside = env.tmp / "outside_mod"
    outside.mkdir()
    (outside / "config.json").write_text('{"secret": true}\n', encoding="utf-8")
    env.write("Mods/RealMod/config.json", '{"ok": true}\n')
    _symlink_or_skip(outside, env.game / "Mods" / "LinkedMod")
    _symlink_or_skip(
        outside / "config.json", env.game / "Mods" / "RealMod" / "config-link.json"
    )

    result = env.discover()
    paths = {item["path"] for item in result["items"]}
    assert paths == {"Mods/RealMod/config.json"}
    assert any("符号链接" in warning for warning in result["warnings"])


def test_discover_melon_skse_reshade_and_unknown_locations(env):
    env.write("UserData/MelonPreferences.cfg", "[General]\nA = 1\n")
    env.write("MelonLoader/Preferences/prefs.cfg", "[General]\nB = 2\n")
    env.write("MelonLoader/Preferences/nested/deep.cfg", "[General]\nC = 3\n")
    env.write("MelonLoader/Preferences/ignored.txt", "x\n")
    env.write("Data/SKSE/Plugins/EngineFixes.toml", "Enabled = true\n")
    env.write("Data/SKSE/Plugins/Some.json", '{"x": 1}\n')
    env.write("Data/SKSE/Plugins/Extra.ini", "[Main]\nX = 1\n")
    env.write("Data/SKSE/Plugins/ignored.cfg", "[Main]\nX = 1\n")
    env.write("Data/SKSE/Other/ignored.ini", "[Main]\nX = 1\n")
    env.write("ReShade.ini", "[General]\nA = 1\n")
    env.write("reshade-shaders/preset.ini", "[General]\nA = 1\n")
    env.write("Other.ini", "[General]\nA = 1\n")
    env.write("configs/Orphan.cfg", "[General]\nA = 1\n")

    items = env.items()
    assert set(items) == {
        "UserData/MelonPreferences.cfg",
        "MelonLoader/Preferences/prefs.cfg",
        "Data/SKSE/Plugins/EngineFixes.toml",
        "Data/SKSE/Plugins/Some.json",
        "Data/SKSE/Plugins/Extra.ini",
        "ReShade.ini",
    }
    assert items["UserData/MelonPreferences.cfg"]["name"] == "MelonPreferences.cfg"
    assert items["UserData/MelonPreferences.cfg"]["format"] == "cfg"
    assert items["MelonLoader/Preferences/prefs.cfg"]["name"] == (
        "MelonLoader/Preferences/prefs.cfg"
    )
    assert items["MelonLoader/Preferences/prefs.cfg"]["format"] == "cfg"
    assert items["Data/SKSE/Plugins/EngineFixes.toml"]["format"] == "toml"
    assert items["Data/SKSE/Plugins/EngineFixes.toml"]["name"] == (
        "Data/SKSE/Plugins/EngineFixes.toml"
    )
    assert items["Data/SKSE/Plugins/Some.json"]["format"] == "json"
    assert items["Data/SKSE/Plugins/Extra.ini"]["format"] == "ini"
    assert items["ReShade.ini"]["format"] == "ini"
    assert all(item["scope"] == "game" for item in items.values())


def test_discover_accepts_exactly_1mb_and_skips_oversize(env):
    env.write("BepInEx/config/exact.txt", "a" * MAX)
    env.write("BepInEx/config/over.txt", "b" * (MAX + 1))
    env.write("BepInEx/config/ok.cfg", "[General]\nA = 1\n")

    result = env.discover()
    paths = {item["path"] for item in result["items"]}
    assert paths == {"BepInEx/config/exact.txt", "BepInEx/config/ok.cfg"}
    exact = next(item for item in result["items"] if item["path"].endswith("exact.txt"))
    assert exact["size_bytes"] == MAX
    assert any("1MB" in warning and "over.txt" in warning for warning in result["warnings"])


def test_discover_skips_symlink_binary_invalid_utf8_and_nul(env):
    outside = env.tmp / "outside.cfg"
    outside.write_text("[Secret]\nToken = leak\n", encoding="utf-8")
    outside_dir = env.tmp / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.cfg").write_text("[Secret]\nToken = leak\n", encoding="utf-8")

    env.write("BepInEx/config/ok.cfg", "[General]\nA = 1\n")
    env.write("BepInEx/config/bin.txt", b"\x00\x01\x02binary")
    env.write("BepInEx/config/nul.cfg", b"[General]\nA = 1\x00\n")
    env.write("BepInEx/config/badutf8.txt", b"\xff\xfe\xfd")
    _symlink_or_skip(outside, env.game / "BepInEx" / "config" / "link.cfg")
    _symlink_or_skip(outside_dir, env.game / "BepInEx" / "config" / "linkdir")

    result = env.discover()
    assert [item["path"] for item in result["items"]] == ["BepInEx/config/ok.cfg"]
    warnings = "\n".join(result["warnings"])
    assert "符号链接" in warnings
    assert "bin.txt" in warnings or "nul.cfg" in warnings
    assert "badutf8.txt" in warnings
    assert "leak" not in json.dumps(result, ensure_ascii=False)


def test_discover_skips_symlinked_bepinex_config_root(env):
    outside = env.tmp / "outside_bepinex"
    outside.mkdir()
    (outside / "Secret.cfg").write_text("[Secret]\nToken = leak\n", encoding="utf-8")
    (env.game / "BepInEx").mkdir()
    _symlink_or_skip(outside, env.game / "BepInEx" / "config")

    result = env.discover()
    assert result["items"] == []
    assert any("符号链接" in warning for warning in result["warnings"])
    # 即使知道相对路径对应的 id，也不能读取符号链接目录里的文件。
    with pytest.raises(ValueError):
        mod_config.read_config(
            str(env.game), str(env.mods), env.gid, _id_for("BepInEx/config/Secret.cfg")
        )


def test_discover_caps_bepinex_at_200_with_warning(env):
    for index in range(205):
        env.write(f"BepInEx/config/cfg-{index:03d}.txt", f"value-{index}\n")

    result = env.discover()
    assert len(result["items"]) == 200
    assert [item["name"] for item in result["items"]] == [
        f"cfg-{index:03d}.txt" for index in range(200)
    ]
    assert any("200" in warning for warning in result["warnings"])


def test_discover_empty_game_returns_empty_items(env):
    result = env.discover()
    assert result == {"items": [], "warnings": []}


def test_discover_ignores_unknown_dirs_and_non_matching_files(env):
    env.write("Random/foo.cfg", "[General]\nA = 1\n")
    env.write("BepInEx/plugins/foo.cfg", "[General]\nA = 1\n")
    env.write("BepInEx/config2/foo.cfg", "[General]\nA = 1\n")
    env.write("Mods/OnlyText/config.txt", "hello\n")
    env.write("MelonLoader/Other/foo.cfg", "[General]\nA = 1\n")
    assert env.discover() == {"items": [], "warnings": []}


@pytest.mark.parametrize("bad_game_id", ["", "  ", "../escape", "a/b", "a\\b", "..", "a:b", "x" * 129])
def test_discover_rejects_bad_game_id(env, bad_game_id):
    with pytest.raises(ValueError):
        mod_config.discover_configs(str(env.game), str(env.mods), bad_game_id)


def test_discover_rejects_missing_or_non_directory_game_root(env):
    with pytest.raises(ValueError, match="不存在"):
        mod_config.discover_configs(str(env.tmp / "missing"), str(env.mods), env.gid)
    file_root = env.tmp / "not-a-dir"
    file_root.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="不存在"):
        mod_config.discover_configs(str(file_root), str(env.mods), env.gid)


# ---------------------------------------------------------------------------
# 2) 读取
# ---------------------------------------------------------------------------


def test_read_config_returns_text_item_and_backups(env):
    rel = "Mods/CoolMod/config.json"
    env.write(rel, '{"enabled": true}\n')
    item = env.item(rel)

    result = env.read(rel)
    assert set(result) == {"item", "text", "backups"}
    assert result["item"] == item
    assert result["text"] == '{"enabled": true}\n'
    assert "text" not in result["item"]
    assert result["backups"] == []

    saved = env.save(rel, '{"enabled": false}\n')
    after = env.read(rel)
    assert after["text"] == '{"enabled": false}\n'
    assert after["backups"] == [
        {
            "id": saved["backup_id"],
            "created_at": after["backups"][0]["created_at"],
            "size_bytes": after["backups"][0]["size_bytes"],
        }
    ]
    assert set(after["backups"][0]) == {"id", "created_at", "size_bytes"}
    assert after["backups"][0]["id"] == saved["backup_id"]
    assert after["item"]["backup_count"] == 1
    assert env.list_backups(rel)["backups"] == after["backups"]


@pytest.mark.parametrize(
    "config_id, fragment",
    [
        ("", "不能为空"),
        ("cfg-xyz", "非法"),
        ("../../etc/passwd", "非法"),
        (str("/etc/passwd"), "非法"),
        ("cfg-ABCDEF123456", "非法"),
        ("cfg-000000000000", "不存在"),
        ("cfg-" + "0" * 12 + "x", "非法"),
    ],
)
def test_read_config_rejects_bad_or_unknown_config_id(env, config_id, fragment):
    env.write("BepInEx/config/MyMod.cfg", "[General]\nA = 1\n")
    with pytest.raises(ValueError) as excinfo:
        env.read("BepInEx/config/MyMod.cfg", cid=config_id)
    assert fragment in str(excinfo.value)


def test_read_config_rejects_symlinked_config(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    cid = env.item(rel)["id"]
    outside = env.tmp / "outside.cfg"
    outside.write_text("[Secret]\nToken = leak\n", encoding="utf-8")
    env.path(rel).unlink()
    _symlink_or_skip(outside, env.path(rel))

    with pytest.raises(ValueError, match="符号链接"):
        env.read(rel, cid=cid)
    assert outside.read_text(encoding="utf-8") == "[Secret]\nToken = leak\n"
    assert os.path.islink(env.path(rel))


def test_read_config_rejects_symlinked_parent_directory(env):
    outside = env.tmp / "outside_userdata"
    outside.mkdir()
    (outside / "MelonPreferences.cfg").write_text(
        "[Secret]\nToken = leak\n", encoding="utf-8"
    )
    _symlink_or_skip(outside, env.game / "UserData")
    rel = "UserData/MelonPreferences.cfg"
    assert env.discover()["items"] == []

    with pytest.raises(ValueError, match="符号链接"):
        env.read(rel)


def test_read_config_rejects_oversize_after_listing(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    cid = env.item(rel)["id"]
    env.path(rel).write_text("a" * (MAX + 1), encoding="utf-8")

    with pytest.raises(ValueError, match="1MB"):
        env.read(rel, cid=cid)


def test_read_config_rejects_nul_and_invalid_utf8(env):
    env.write("BepInEx/config/nul.txt", b"abc\x00def")
    env.write("BepInEx/config/bad.txt", b"\xff\xfe\xfd")
    with pytest.raises(ValueError, match="NUL"):
        env.read("BepInEx/config/nul.txt")
    with pytest.raises(ValueError, match="UTF-8"):
        env.read("BepInEx/config/bad.txt")


def test_read_config_missing_after_deletion(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    cid = env.item(rel)["id"]
    env.path(rel).unlink()
    with pytest.raises(ValueError, match="不存在"):
        env.read(rel, cid=cid)


# ---------------------------------------------------------------------------
# 3) 保存：校验 / 权限 / 原子性 / 备份
# ---------------------------------------------------------------------------


def test_save_json_updates_file_and_creates_private_backup(env):
    rel = "BepInEx/config/Settings.json"
    old_text = '{"enabled": true, "nested": {"x": [1, 2, 3]}}\n'
    env.write(rel, old_text, mode=0o640)
    env.path(rel).chmod(0o640)
    old_bytes = env.path(rel).read_bytes()
    item = env.item(rel)
    new_text = (
        json.dumps(
            {"enabled": False, "nested": {"x": [1, 2, 3]}},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    result = env.save(rel, new_text)
    assert set(result) == {"config", "backup_id", "backup_created", "message"}
    assert result["backup_created"] is True
    assert isinstance(result["backup_id"], str) and result["backup_id"]
    assert "Settings.json" in result["message"]

    new_bytes = new_text.encode("utf-8")
    assert env.path(rel).read_bytes() == new_bytes
    assert _mode(env.path(rel)) == 0o640

    config = result["config"]
    assert config["id"] == item["id"]
    assert config["path"] == rel
    assert config["size_bytes"] == len(new_bytes)
    assert config["backup_count"] == 1
    assert config["editable"] is True

    # 备份目录 0700、备份文件 0600、内容是旧文件的原始字节。
    backup_dir = env.backup_dir(rel)
    assert _mode(backup_dir) == 0o700
    assert _mode(backup_dir.parent) == 0o700
    backup_path = env.backup_path(rel, result["backup_id"])
    assert backup_path.read_bytes() == old_bytes
    assert _mode(backup_path) == 0o600
    assert env.backup_text(rel, result["backup_id"]) == old_text

    backups = env.list_backups(rel)["backups"]
    assert [entry["id"] for entry in backups] == [result["backup_id"]]
    assert backups[0]["size_bytes"] == len(old_bytes)
    assert isinstance(backups[0]["created_at"], int)
    assert env.item(rel)["backup_count"] == 1

    # 原目录、备份目录均不残留临时文件。
    leftovers = [
        path.name
        for base in (env.path(rel).parent, backup_dir)
        for path in base.iterdir()
        if path.name.endswith(".tmp")
    ]
    assert leftovers == []


def test_save_json_invalid_reports_line_column_and_message(env):
    rel = "BepInEx/config/Settings.json"
    original = '{"enabled": true}\n'
    env.write(rel, original)
    bad = '{\n  "enabled": true,\n  "items": [1, 2,],\n}\n'
    with pytest.raises(json.JSONDecodeError) as decode_error:
        json.loads(bad)

    with pytest.raises(ValueError) as excinfo:
        env.save(rel, bad)
    message = str(excinfo.value)
    assert "JSON" in message
    assert f"第 {decode_error.value.lineno} 行" in message
    assert f"第 {decode_error.value.colno} 列" in message
    assert decode_error.value.msg in message
    assert env.path(rel).read_text(encoding="utf-8") == original
    assert not env.backup_dir(rel).exists()
    assert env.item(rel)["backup_count"] == 0


def test_save_json_accepts_unicode_and_top_level_array(env):
    rel = "BepInEx/config/Settings.json"
    env.write(rel, "[]\n")
    text = json.dumps(["中文", {"enabled": True, "n": 1.5}], ensure_ascii=False, indent=2) + "\n"
    result = env.save(rel, text)
    assert result["backup_created"] is True
    assert env.read(rel)["text"] == text
    assert json.loads(env.path(rel).read_text(encoding="utf-8")) == [
        "中文",
        {"enabled": True, "n": 1.5},
    ]


def test_save_bepinex_cfg_roundtrip(env):
    rel = "BepInEx/config/MyMod.cfg"
    original = "[General]\nEnabled = true\n"
    env.write(rel, original)
    valid = (
        "## BepInEx config\n"
        "[General]\n"
        "# comment\n"
        "; another comment\n"
        "\n"
        "Enabled = false\n"
        "Label = hello = world: part 2\n"
        "Empty =\n"
        "\n"
        "[Advanced]\n"
        "Key With Spaces = some value\n"
    )
    result = env.save(rel, valid)
    assert result["backup_created"] is True
    assert env.read(rel)["text"] == valid
    assert env.backup_text(rel, result["backup_id"]) == original


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "   \n\n\t\n",
        "[Broken\nKey = value\n",
        "this is not a config line\n",
        "= value\n",
        "[]\n",
        "[One]\nKey = ok\nnot a key value line\n",
    ],
)
def test_save_cfg_and_ini_reject_invalid_text(env, bad_text):
    rel = "BepInEx/config/MyMod.cfg"
    original = "[General]\nEnabled = true\n"
    env.write(rel, original)
    with pytest.raises(ValueError):
        env.save(rel, bad_text)
    assert env.path(rel).read_text(encoding="utf-8") == original
    assert env.item(rel)["backup_count"] == 0


def test_save_cfg_error_contains_line_number(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nEnabled = true\n")
    with pytest.raises(ValueError) as excinfo:
        env.save(rel, "[General]\nEnabled = true\nthis line is invalid\n")
    message = str(excinfo.value)
    assert "第 3 行" in message
    assert "invalid" in message


def test_save_ini_accepts_colon_semicolon_and_bom(env):
    rel = "ReShade.ini"
    env.write(rel, "[General]\nA = 1\n")
    text = "\ufeff; semicolon comment\n[General]\nKey : value\nColon = a:b\n"
    result = env.save(rel, text)
    assert result["backup_created"] is True
    # 写入的是调用方给的原始文本（含 BOM）；读取时 UTF-8-sig 去掉 BOM。
    assert env.path(rel).read_bytes() == text.encode("utf-8")
    assert env.read(rel)["text"].startswith("; semicolon comment")


def test_save_toml_yaml_text_only_basic_validation(env):
    env.write("Data/SKSE/Plugins/EngineFixes.toml", "Enabled = true\n")
    env.write("BepInEx/config/extra.yaml", "a: 1\n")
    env.write("BepInEx/config/notes.txt", "hello\n")

    # 故意不是合法 TOML / YAML：按需求只做基础文本校验，不解析语法。
    toml_text = "[[[ this is not valid toml\n"
    yaml_text = ":\n  - not: [valid yaml\n"
    assert env.save("Data/SKSE/Plugins/EngineFixes.toml", toml_text)["backup_created"]
    assert env.save("BepInEx/config/extra.yaml", yaml_text)["backup_created"]
    assert env.read("Data/SKSE/Plugins/EngineFixes.toml")["text"] == toml_text
    assert env.read("BepInEx/config/extra.yaml")["text"] == yaml_text

    # text 允许空内容（仅基础文本校验），但必须仍是 str。
    assert env.save("BepInEx/config/notes.txt", "")["backup_created"]
    assert env.read("BepInEx/config/notes.txt")["text"] == ""


@pytest.mark.parametrize(
    "bad_text, fragment",
    [
        (None, "文本字符串"),
        (123, "文本字符串"),
        (b"bytes", "文本字符串"),
        (["list"], "文本字符串"),
        ({"a": 1}, "文本字符串"),
        ("a\x00b", "NUL"),
        ("a\ud800b", "UTF-8"),
        ("a" * (MAX + 1), "1MB"),
    ],
)
def test_save_rejects_invalid_text_inputs(env, bad_text, fragment):
    rel = "BepInEx/config/notes.txt"
    original = "hello\n"
    env.write(rel, original)
    with pytest.raises(ValueError) as excinfo:
        env.save(rel, bad_text)
    assert fragment in str(excinfo.value)
    assert env.path(rel).read_text(encoding="utf-8") == original
    assert env.item(rel)["backup_count"] == 0


def test_save_accepts_exactly_1mb_text(env):
    rel = "BepInEx/config/notes.txt"
    env.write(rel, "hello\n")
    text = "a" * MAX
    result = env.save(rel, text)
    assert result["config"]["size_bytes"] == MAX
    assert env.path(rel).read_bytes() == text.encode("utf-8")
    assert env.read(rel)["text"] == text


def test_save_rejects_arbitrary_paths_and_unknown_id(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    dangerous = [
        str(env.path(rel)),
        "../outside.cfg",
        "BepInEx/config/../../outside.cfg",
        "",
        "cfg-000000000000",
        "cfg-" + "f" * 12,
    ]
    for config_id in dangerous:
        with pytest.raises(ValueError):
            mod_config.save_config(
                str(env.game), str(env.mods), env.gid, config_id, "[General]\nB = 2\n"
            )
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nA = 1\n"
    assert not env.backup_dir(rel).exists()
    assert not (env.tmp / "outside.cfg").exists()


def test_save_rejects_symlink_target(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    outside = env.tmp / "outside.cfg"
    outside.write_text("[General]\nA = 1\n", encoding="utf-8")
    env.path(rel).unlink()
    _symlink_or_skip(outside, env.path(rel))

    with pytest.raises(ValueError, match="符号链接"):
        env.save(rel, "[General]\nA = 2\n")
    assert outside.read_text(encoding="utf-8") == "[General]\nA = 1\n"
    assert os.path.islink(env.path(rel))


def test_save_rejects_existing_file_over_1mb(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    cid = env.item(rel)["id"]
    env.path(rel).write_text("a" * (MAX + 1), encoding="utf-8")
    with pytest.raises(ValueError, match="1MB"):
        env.save(rel, "[General]\nA = 2\n", cid=cid)
    assert env.path(rel).stat().st_size == MAX + 1
    assert not env.backup_dir(rel).exists()


def test_save_missing_target_skips_backup_and_uses_default_mode(env, monkeypatch):
    rel = "BepInEx/config/new.cfg"
    (env.game / "BepInEx" / "config").mkdir(parents=True)
    cid = _id_for(rel)
    candidate = mod_config._Candidate(
        relpath=rel,
        name="new.cfg",
        format="cfg",
        scope="game",
        mod_id="",
        mod_name="",
        category="bepinex",
    )
    monkeypatch.setattr(mod_config, "_locate_candidate", lambda root, config_id: candidate)

    result = env.save(rel, "[General]\nA = 1\n", cid=cid)
    assert result["backup_created"] is False
    assert result["backup_id"] == ""
    assert result["config"]["backup_count"] == 0
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nA = 1\n"
    assert _mode(env.path(rel)) == 0o644
    assert not (env.mods / env.gid / "config_backups").exists()
    # 新文件随后能被正常发现 / 读取。
    assert env.item(rel)["id"] == cid


def test_save_write_failure_keeps_original_and_cleans_temp(env, monkeypatch):
    rel = "BepInEx/config/MyMod.cfg"
    original = "[General]\nA = 1\n"
    env.write(rel, original, mode=0o640)
    env.path(rel).chmod(0o640)
    target = str(env.path(rel))
    real_replace = os.replace

    def _failing_replace(src, dst, *args, **kwargs):
        if os.path.abspath(str(dst)) == os.path.abspath(target):
            raise OSError("模拟 replace 失败")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(mod_config.os, "replace", _failing_replace)
    with pytest.raises(ValueError, match="写入配置失败"):
        env.save(rel, "[General]\nA = 2\n")

    assert env.path(rel).read_text(encoding="utf-8") == original
    assert _mode(env.path(rel)) == 0o640
    leftovers = [p.name for p in env.path(rel).parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    # 备份这一步已在写之前成功，用于保证「有备份才覆盖」。
    assert len(list(env.backup_dir(rel).glob("*.bak"))) == 1


def test_save_backup_failure_aborts_without_touching_config(env):
    rel = "BepInEx/config/MyMod.cfg"
    original = "[General]\nA = 1\n"
    env.write(rel, original)
    # 用同名普通文件占住 config_backups，令备份目录无法创建。
    (env.mods / env.gid).mkdir(parents=True)
    (env.mods / env.gid / "config_backups").write_text("blocker", encoding="utf-8")

    with pytest.raises(ValueError) as excinfo:
        env.save(rel, "[General]\nA = 2\n")
    assert "备份" in str(excinfo.value)
    assert env.path(rel).read_text(encoding="utf-8") == original
    assert env.path(rel).stat().st_size == len(original.encode("utf-8"))


def test_save_retains_latest_10_backups(env):
    rel = "BepInEx/config/MyMod.cfg"
    initial = "[General]\nStep = 0\n"
    env.write(rel, initial)
    contents = [initial]
    saved_ids = []
    for step in range(1, 13):
        text = f"[General]\nStep = {step}\n"
        result = env.save(rel, text)
        assert result["backup_created"] is True
        saved_ids.append(result["backup_id"])
        contents.append(text)

    assert len(set(saved_ids)) == 12
    entries = env.list_backups(rel)["backups"]
    assert len(entries) == mod_config.MAX_BACKUPS == 10
    assert [entry["id"] for entry in entries] == list(reversed(saved_ids[-10:]))
    assert env.item(rel)["backup_count"] == 10

    # 最旧的两份（Step 0 / Step 1 的备份）已被清理；最新备份是第 11 步之前的 Step 11。
    for pruned_id in saved_ids[:2]:
        assert not env.backup_path(rel, pruned_id).exists()
    assert env.backup_text(rel, entries[0]["id"]) == contents[-2]
    assert env.backup_text(rel, entries[-1]["id"]) == contents[2]


def test_save_is_serialized_under_concurrency(env):
    rel = "BepInEx/config/Settings.json"
    env.write(rel, '{"n": 0}\n')
    cid = env.item(rel)["id"]

    def _save(index: int):
        return mod_config.save_config(
            str(env.game), str(env.mods), env.gid, cid, json.dumps({"n": index})
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_save, range(8)))

    assert len(results) == 8
    assert all(result["backup_created"] for result in results)
    ids = [result["backup_id"] for result in results]
    assert len(set(ids)) == 8
    # 每次保存都留下一条合法 JSON 备份；最后文件也是合法 JSON。
    final = json.loads(env.path(rel).read_text(encoding="utf-8"))
    assert final["n"] in range(8)
    entries = env.list_backups(rel)["backups"]
    assert len(entries) == 8
    assert len({entry["id"] for entry in entries}) == 8
    for entry in entries:
        assert json.loads(env.backup_text(rel, entry["id"]))["n"] in range(8)
    assert env.item(rel)["backup_count"] == 8


# ---------------------------------------------------------------------------
# 4) 恢复与备份列表
# ---------------------------------------------------------------------------


def test_restore_latest_and_specific_backups(env):
    rel = "BepInEx/config/MyMod.cfg"
    text_a = "[General]\nValue = A\n"
    text_b = "[General]\nValue = B\n"
    text_c = "[General]\nValue = C\n"
    env.write(rel, text_a)
    first = env.save(rel, text_b)  # 备份 A
    second = env.save(rel, text_c)  # 备份 B
    assert env.path(rel).read_text(encoding="utf-8") == text_c
    entries = env.list_backups(rel)["backups"]
    assert [entry["id"] for entry in entries] == [second["backup_id"], first["backup_id"]]

    # 空 backup_id = 最新备份（B）
    restored = env.restore(rel, "")
    assert set(restored) == {"config", "restored_from", "backup_created", "message"}
    assert restored["restored_from"] == second["backup_id"]
    assert restored["backup_created"] is True
    assert restored["config"]["backup_count"] == 3
    assert "MyMod.cfg" in restored["message"]
    assert env.path(rel).read_text(encoding="utf-8") == text_b == env.read(rel)["text"]

    # 指定旧备份（A）
    restored_old = env.restore(rel, first["backup_id"])
    assert restored_old["restored_from"] == first["backup_id"]
    assert restored_old["backup_created"] is True
    assert env.path(rel).read_text(encoding="utf-8") == text_a
    # 恢复前的内容（B）也已被备份。
    latest = env.list_backups(rel)["backups"][0]
    assert env.backup_text(rel, latest["id"]) == text_b
    assert restored_old["config"]["backup_count"] == 4


def test_restore_preserves_current_mode_and_backup_permissions(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n", mode=0o640)
    env.path(rel).chmod(0o640)
    env.save(rel, "[General]\nValue = B\n")
    assert _mode(env.path(rel)) == 0o640

    restored = env.restore(rel)
    assert _mode(env.path(rel)) == 0o640
    assert restored["backup_created"] is True
    backup_dir = env.backup_dir(rel)
    assert _mode(backup_dir) == 0o700
    for path in backup_dir.glob("*.bak"):
        assert _mode(path) == 0o600
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = A\n"


def test_restore_oldest_backup_before_pruning_it(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nStep = 0\n")
    for step in range(1, 13):
        env.save(rel, f"[General]\nStep = {step}\n")
    entries = env.list_backups(rel)["backups"]
    assert len(entries) == 10
    oldest = entries[-1]["id"]
    oldest_text = env.backup_text(rel, oldest)
    assert "Step = 2" in oldest_text

    restored = env.restore(rel, oldest)
    assert restored["restored_from"] == oldest
    assert restored["config"]["backup_count"] == 10
    assert env.path(rel).read_text(encoding="utf-8") == oldest_text
    # 恢复前的当前内容（Step 12）被备份，且仍保持 10 份上限。
    assert len(env.list_backups(rel)["backups"]) == 10
    assert env.backup_text(rel, env.list_backups(rel)["backups"][0]["id"]).endswith(
        "Step = 12\n"
    )


def test_restore_accepts_backup_id_with_bak_suffix(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    saved = env.save(rel, "[General]\nValue = B\n")
    result = env.restore(rel, saved["backup_id"] + ".bak")
    assert result["restored_from"] == saved["backup_id"]
    assert env.read(rel)["text"] == "[General]\nValue = A\n"


@pytest.mark.parametrize(
    "bad_backup_id",
    ["../evil", "..", "/etc/passwd", "a/b", "..\\evil", "bad id", ".hidden", "x" * 129, "a\x00b"],
)
def test_restore_rejects_bad_backup_id(env, bad_backup_id):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    env.save(rel, "[General]\nValue = B\n")
    with pytest.raises(ValueError):
        env.restore(rel, bad_backup_id)
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"
    assert len(env.list_backups(rel)["backups"]) == 1


def test_restore_rejects_missing_backup_and_no_backups(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    with pytest.raises(ValueError, match="没有可恢复"):
        env.restore(rel, "")
    saved = env.save(rel, "[General]\nValue = B\n")
    with pytest.raises(ValueError, match="备份不存在"):
        env.restore(rel, "20200101T000000000000Z")
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"
    assert [entry["id"] for entry in env.list_backups(rel)["backups"]] == [
        saved["backup_id"]
    ]


def test_restore_rejects_symlink_backup(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    saved = env.save(rel, "[General]\nValue = B\n")
    backup_dir = env.backup_dir(rel)
    outside = env.tmp / "outside.bak"
    outside.write_text("[General]\nValue = EVIL\n", encoding="utf-8")
    _symlink_or_skip(outside, backup_dir / "evil.bak")

    assert [entry["id"] for entry in env.list_backups(rel)["backups"]] == [
        saved["backup_id"]
    ]
    with pytest.raises(ValueError, match="符号链接"):
        env.restore(rel, "evil")
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"
    assert outside.read_text(encoding="utf-8") == "[General]\nValue = EVIL\n"


def test_restore_and_save_reject_symlinked_backup_directory(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    saved = env.save(rel, "[General]\nValue = B\n")
    backup_dir = env.backup_dir(rel)
    external = env.tmp / "external_backups"
    backup_dir.rename(external)
    _symlink_or_skip(external, backup_dir)

    # 列表不跟随符号链接目录 / 不暴露其中的备份。
    assert env.list_backups(rel)["backups"] == []
    with pytest.raises(ValueError):
        env.restore(rel, saved["backup_id"])
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"

    # 保存需要先备份，备份目录不安全时必须中止，不能覆盖原文件。
    with pytest.raises(ValueError) as excinfo:
        env.save(rel, "[General]\nValue = C\n")
    assert "备份" in str(excinfo.value)
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"
    assert (external / (saved["backup_id"] + ".bak")).exists()


def test_restore_rejects_corrupt_backup_contents(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    env.save(rel, "[General]\nValue = B\n")
    backup_dir = env.backup_dir(rel)
    (backup_dir / "nul.bak").write_bytes(b"[General]\nA = 1\x00\n")
    (backup_dir / "big.bak").write_bytes(b"x" * (MAX + 1))

    with pytest.raises(ValueError, match="NUL"):
        env.restore(rel, "nul")
    with pytest.raises(ValueError, match="1MB"):
        env.restore(rel, "big")
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"


def test_restore_write_failure_keeps_current(env, monkeypatch):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    env.save(rel, "[General]\nValue = B\n")
    target = str(env.path(rel))
    real_replace = os.replace

    def _failing_replace(src, dst, *args, **kwargs):
        if os.path.abspath(str(dst)) == os.path.abspath(target):
            raise OSError("模拟 restore replace 失败")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(mod_config.os, "replace", _failing_replace)
    with pytest.raises(ValueError, match="写入配置失败"):
        env.restore(rel, "")
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = B\n"
    leftovers = [p.name for p in env.path(rel).parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    # 恢复前的当前内容已备份（写失败不影响已完成的备份）。
    assert len(env.list_backups(rel)["backups"]) == 2


def test_restore_missing_current_skips_backup(env, monkeypatch):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nValue = A\n")
    env.save(rel, "[General]\nValue = B\n")  # 备份 A
    env.path(rel).unlink()
    candidate = mod_config._Candidate(
        relpath=rel,
        name="MyMod.cfg",
        format="cfg",
        scope="game",
        mod_id="",
        mod_name="",
        category="bepinex",
    )
    monkeypatch.setattr(mod_config, "_locate_candidate", lambda root, config_id: candidate)

    result = env.restore(rel, "")
    assert result["backup_created"] is False
    assert result["restored_from"] == env.list_backups(rel)["backups"][0]["id"]
    assert env.path(rel).read_text(encoding="utf-8") == "[General]\nValue = A\n"
    assert _mode(env.path(rel)) == 0o644
    assert len(env.list_backups(rel)["backups"]) == 1


def test_list_backups_empty_order_filter_and_backup_count(env):
    rel = "BepInEx/config/MyMod.cfg"
    env.write(rel, "[General]\nA = 1\n")
    assert env.list_backups(rel) == {"backups": [], "message": "暂无配置备份"}

    backup_dir = env.backup_dir(rel)
    backup_dir.mkdir(parents=True)
    (backup_dir / "20260101-000001.bak").write_text("old", encoding="utf-8")
    (backup_dir / "20260101-000002.bak").write_text("newer", encoding="utf-8")
    os.utime(backup_dir / "20260101-000001.bak", (1000, 1000))
    os.utime(backup_dir / "20260101-000002.bak", (2000, 2000))
    (backup_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    (backup_dir / "bad name.bak").write_text("ignored", encoding="utf-8")
    outside = env.tmp / "outside.bak"
    outside.write_text("outside", encoding="utf-8")
    _symlink_or_skip(outside, backup_dir / "symlink.bak")

    result = env.list_backups(rel)
    assert set(result) == {"backups", "message"}
    assert [entry["id"] for entry in result["backups"]] == [
        "20260101-000002",
        "20260101-000001",
    ]
    assert [entry["created_at"] for entry in result["backups"]] == [2000, 1000]
    assert [entry["size_bytes"] for entry in result["backups"]] == [5, 3]
    assert all(set(entry) == {"id", "created_at", "size_bytes"} for entry in result["backups"])
    assert env.item(rel)["backup_count"] == 2


def test_list_backups_rejects_bad_id_and_missing_root(env):
    with pytest.raises(ValueError, match="非法"):
        mod_config.list_backups(str(env.game), str(env.mods), env.gid, "../../etc/passwd")
    with pytest.raises(ValueError, match="不存在"):
        mod_config.list_backups(
            str(env.tmp / "missing"), str(env.mods), env.gid, _id_for("x.cfg")
        )
    with pytest.raises(ValueError, match="不能为空"):
        mod_config.list_backups(str(env.game), str(env.mods), env.gid, "")
