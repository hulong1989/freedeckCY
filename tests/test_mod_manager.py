"""本地游戏 Mod 管理核心（mod_manager）测试。

覆盖：
- inspect_source：路径安全、符号链接、空目录、文件数/字节上限、name_hint；
- 安装：布局/manifest/哈希/唯一 id/启用即部署/禁用不部署/上限回滚；
- list_mods：空态、字段、排序、冲突、Profile 状态、损坏/恶意 manifest；
- 启停：启用/禁用、原文件还原、游戏更新冲突不覆盖；
- priority：高优先级胜出、同优先级按 created_at、再按 id、切换胜者；
- originals：只备份一次、二进制精确还原、卸载还原、新增文件删除；
- 冲突：overlap / game_updated / missing_source / unsafe_path；
- Profile：创建快照、覆盖、应用、missing、删除、active 清理；
- restore_vanilla：全部禁用 + 还原、外部修改跳过、空态幂等；
- 安全：非法 id、越界路径、符号链接、恶意 manifest、不写 mods_root/game_root 之外；
- 所有返回值 JSON-safe、无临时文件残留。

全部使用 pytest tmp_path，不联网、不触碰用户真实目录。
"""

from __future__ import annotations

import hashlib
import inspect as py_inspect
import json
import os
import stat
from pathlib import Path

import pytest

import mod_manager as mm

GID = "game-1"


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_tree(root: Path, files: dict) -> Path:
    """按 {相对路径: str|bytes} 建目录写文件。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            data = data.encode("utf-8")
        target.write_bytes(data)
    return root


def read_bytes(path: Path) -> bytes:
    return Path(path).read_bytes()


def read_text(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8")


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


class ModEnv:
    """测试环境：<tmp>/mod_manager（受管目录） + <tmp>/game（游戏目录）。"""

    def __init__(self, base: Path):
        self.base = Path(base)
        self.mods_root = self.base / "mod_manager"
        self.game_root = self.base / "game"
        self.game_root.mkdir(parents=True, exist_ok=True)

    # ---- 路径 ---------------------------------------------------------
    def game_dir(self, game_id: str = GID) -> Path:
        return self.mods_root / game_id

    def mod_dir(self, mod_id: str, game_id: str = GID) -> Path:
        return self.game_dir(game_id) / "mods" / mod_id

    def target(self, rel: str) -> Path:
        return self.game_root / rel

    def original(self, rel: str, game_id: str = GID) -> Path:
        return self.game_dir(game_id) / "originals" / rel

    def manifest_path(self, mod_id: str, game_id: str = GID) -> Path:
        return self.mod_dir(mod_id, game_id) / "manifest.json"

    def manifest(self, mod_id: str, game_id: str = GID) -> dict:
        return json.loads(read_text(self.manifest_path(mod_id, game_id)))

    def state(self, game_id: str = GID):
        path = self.game_dir(game_id) / "state.json"
        if not path.exists():
            return None
        return json.loads(read_text(path))

    def profiles_file(self, game_id: str = GID):
        path = self.game_dir(game_id) / "profiles.json"
        if not path.exists():
            return None
        return json.loads(read_text(path))

    # ---- 构造 / 调用 ---------------------------------------------------
    def source(self, files: dict, name: str = "MyMod") -> Path:
        return write_tree(self.base / "sources" / name, files)

    def write_game(self, files: dict) -> None:
        write_tree(self.game_root, files)

    def install(self, source, *, game_id: str = GID, game_root=None, **kwargs):
        game_root = self.game_root if game_root is None else game_root
        return mm.install_from_directory(
            self.mods_root, game_id, game_root, source, **kwargs
        )

    def list(self, *, game_id: str = GID, game_root="default"):
        root = self.game_root if game_root == "default" else game_root
        return mm.list_mods(self.mods_root, game_id, root)

    def items(self, *, game_id: str = GID) -> list:
        return self.list(game_id=game_id)["items"]

    def tamper_manifest(self, mod_id: str, mutate, game_id: str = GID) -> None:
        path = self.manifest_path(mod_id, game_id)
        data = json.loads(read_text(path))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def tmp_artifacts(self) -> list:
        """所有 .modtmp-* 临时文件（应当为空）。"""
        result = []
        for root in (self.mods_root, self.game_root):
            if root.exists():
                result.extend(root.rglob(".modtmp-*"))
        return result


@pytest.fixture()
def env(tmp_path: Path) -> ModEnv:
    return ModEnv(tmp_path)


# ===========================================================================
# 0. 模块契约
# ===========================================================================


def test_public_api_is_sync_and_signatures():
    expected = {
        "inspect_source": ["source_dir", "max_files", "max_bytes"],
        "install_from_directory": [
            "mods_root",
            "game_id",
            "game_root",
            "source_dir",
            "name",
            "version",
            "priority",
            "enabled",
        ],
        "list_mods": ["mods_root", "game_id", "game_root"],
        "set_enabled": ["mods_root", "game_id", "game_root", "mod_id", "enabled"],
        "set_priority": ["mods_root", "game_id", "game_root", "mod_id", "priority"],
        "uninstall_mod": ["mods_root", "game_id", "game_root", "mod_id"],
        "restore_vanilla": ["mods_root", "game_id", "game_root"],
        "list_profiles": ["mods_root", "game_id"],
        "create_profile": ["mods_root", "game_id", "name"],
        "apply_profile": ["mods_root", "game_id", "game_root", "name"],
        "delete_profile": ["mods_root", "game_id", "name"],
        "detect_conflicts": ["mods_root", "game_id", "game_root"],
    }
    for name, params in expected.items():
        func = getattr(mm, name)
        assert not py_inspect.iscoroutinefunction(func)
        signature = py_inspect.signature(func)
        assert list(signature.parameters) == params


# ===========================================================================
# 1. inspect_source
# ===========================================================================


def test_inspect_source_basic(env: ModEnv):
    src = env.source(
        {
            "shared.txt": "hello",
            "dir/nested.txt": "nested",
            "dir/zzz.bin": b"\x00\x01\x02",
        },
        name="MyMod",
    )
    result = mm.inspect_source(src)
    assert result["files"] == ["dir/nested.txt", "dir/zzz.bin", "shared.txt"]
    assert result["name_hint"] == "MyMod"
    assert result["skipped"] == []
    assert_json_safe(result)


def test_inspect_source_accepts_pathlib_and_trailing_slash(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="ModA")
    assert mm.inspect_source(Path(str(src) + "/"))["files"] == ["a.txt"]


def test_inspect_source_empty_dir_raises(env: ModEnv):
    src = env.base / "empty"
    src.mkdir()
    with pytest.raises(ValueError, match="空"):
        mm.inspect_source(src)


def test_inspect_source_only_empty_subdirs_raises(env: ModEnv):
    src = env.base / "empty_nested"
    (src / "a" / "b").mkdir(parents=True)
    with pytest.raises(ValueError):
        mm.inspect_source(src)


def test_inspect_source_missing_or_file_raises(env: ModEnv):
    with pytest.raises(ValueError, match="不存在"):
        mm.inspect_source(env.base / "nope")
    file_path = env.base / "plain.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="不是目录"):
        mm.inspect_source(file_path)


def test_inspect_source_symlink_root_raises(env: ModEnv):
    real = env.source({"a.txt": "a"}, name="RealMod")
    fake = env.base / "linked_mod"
    os.symlink(real, fake)
    with pytest.raises(ValueError, match="符号链接"):
        mm.inspect_source(fake)


def test_inspect_source_skips_symlinks(env: ModEnv):
    outside_file = env.base / "outside.txt"
    outside_file.write_text("OUTSIDE", encoding="utf-8")
    outside_dir = env.base / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("LEAK", encoding="utf-8")

    src = env.source({"real.txt": "REAL", "nested/file.txt": "NESTED"}, name="SymSrc")
    os.symlink(outside_file, src / "link_file.txt")
    os.symlink(outside_dir, src / "link_dir")

    result = mm.inspect_source(src)
    assert result["files"] == ["nested/file.txt", "real.txt"]
    assert sorted(item["path"] for item in result["skipped"]) == ["link_dir", "link_file.txt"]
    assert {item["reason"] for item in result["skipped"]} == {"symlink"}
    assert "leak.txt" not in result["files"]

    # 安装时同样不会复制符号链接指向的内容。
    res = env.install(src, name="SymMod")
    mod = res["mod"]
    assert [entry["path"] for entry in mod["files"]] == ["nested/file.txt", "real.txt"]
    assert read_text(env.target("real.txt")) == "REAL"
    assert not env.target("link_file.txt").exists()
    assert read_text(outside_file) == "OUTSIDE"


def test_inspect_source_only_symlinks_raises(env: ModEnv):
    outside = env.base / "outside.txt"
    outside.write_text("OUT", encoding="utf-8")
    src = env.base / "only_links"
    src.mkdir()
    os.symlink(outside, src / "link.txt")
    with pytest.raises(ValueError):
        mm.inspect_source(src)


def test_inspect_source_max_files_limit(env: ModEnv):
    src = env.source({"a.txt": "a", "b.txt": "b", "c.txt": "c"}, name="Many")
    with pytest.raises(ValueError, match="上限"):
        mm.inspect_source(src, max_files=2)


def test_inspect_source_max_bytes_limit(env: ModEnv):
    src = env.source({"a.bin": "AAAA", "b.bin": "BBBB"}, name="Big")
    with pytest.raises(ValueError, match="上限"):
        mm.inspect_source(src, max_bytes=7)


def test_inspect_source_invalid_limits(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="Limit")
    for kwargs in (
        {"max_files": 0},
        {"max_bytes": 0},
        {"max_files": -3},
        {"max_files": "x"},
        {"max_bytes": object()},
    ):
        with pytest.raises(ValueError):
            mm.inspect_source(src, **kwargs)


# ===========================================================================
# 2. install_from_directory
# ===========================================================================


def test_install_creates_layout_manifest_and_hashes(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source(
        {"shared.txt": "MODDED", "sub/new.bin": b"\x00\x01\xffBIN"}, name="MyMod"
    )
    result = env.install(src)

    assert set(result) == {"mod", "conflicts", "message"}
    mod = result["mod"]
    assert mod["id"]
    assert mod["name"] == "MyMod"
    assert mod["version"] == ""
    assert mod["game_id"] == GID
    assert mod["enabled"] is True
    assert mod["priority"] == 100
    assert isinstance(mod["created_at"], float)
    assert mod["source"] == str(src.resolve())

    files = {entry["path"]: entry for entry in mod["files"]}
    assert set(files) == {"shared.txt", "sub/new.bin"}
    assert files["shared.txt"]["size_bytes"] == len(b"MODDED")
    assert files["shared.txt"]["sha256"] == sha256_bytes(b"MODDED")
    assert files["sub/new.bin"]["sha256"] == sha256_bytes(b"\x00\x01\xffBIN")

    # 磁盘上的 manifest 与返回值一致。
    assert env.manifest(mod["id"]) == mod
    # files/ 下是字节级复制的源文件。
    mod_files_root = env.mod_dir(mod["id"]) / "files"
    assert read_bytes(mod_files_root / "shared.txt") == b"MODDED"
    assert read_bytes(mod_files_root / "sub" / "new.bin") == b"\x00\x01\xffBIN"
    # 默认 enabled → 已部署并备份原文件。
    assert read_text(env.target("shared.txt")) == "MODDED"
    assert read_text(env.original("shared.txt")) == "VANILLA"
    assert result["conflicts"] == []
    assert "已安装" in result["message"]
    assert_json_safe(result)


def test_install_file_count_and_size_bytes_are_correct(env: ModEnv):
    src = env.source({"a.txt": "12345", "b.txt": "678"}, name="Counts")
    mod = env.install(src)["mod"]
    item = env.items()[0]
    assert item["file_count"] == 2
    assert item["size_bytes"] == 8
    assert sum(entry["size_bytes"] for entry in mod["files"]) == 8


def test_install_default_name_from_hint_and_custom_fields(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="NameHintMod")
    default_mod = env.install(src)["mod"]
    assert default_mod["name"] == "NameHintMod"
    assert default_mod["priority"] == 100
    assert default_mod["enabled"] is True

    src2 = env.source({"a.txt": "a"}, name="SecondSrc")
    custom = env.install(
        src2, name="自定义名字", version="1.2.3", priority=250, enabled=False
    )["mod"]
    assert custom["name"] == "自定义名字"
    assert custom["version"] == "1.2.3"
    assert custom["priority"] == 250
    assert custom["enabled"] is False


def test_install_unique_ids_for_same_source(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="Dup")
    first = env.install(src)["mod"]
    second = env.install(src)["mod"]
    assert first["id"] != second["id"]
    assert len(env.items()) == 2


def test_install_binary_and_unicode_files(env: ModEnv):
    src = env.source({"数据/文本.txt": "你好，世界", "bin/raw.bin": bytes(range(256))})
    mod = env.install(src, name="汉化补丁")["mod"]
    assert mod["name"] == "汉化补丁"
    assert mod["id"].startswith("mod-")
    assert read_text(env.target("数据/文本.txt")) == "你好，世界"
    assert read_bytes(env.target("bin/raw.bin")) == bytes(range(256))
    assert_json_safe(mod)


def test_install_enabled_new_file_creates_no_backup(env: ModEnv):
    src = env.source({"brand_new.txt": "NEW"}, name="NewFile")
    env.install(src)
    assert read_text(env.target("brand_new.txt")) == "NEW"
    assert not env.original("brand_new.txt").exists()


def test_install_disabled_does_not_deploy(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source({"shared.txt": "MODDED"}, name="Disabled")
    result = env.install(src, enabled=False)
    assert result["mod"]["enabled"] is False
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert env.state() is None
    assert not env.original("shared.txt").exists()
    assert "未启用" in result["message"]


def test_install_disabled_then_enabled_deploys(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source({"shared.txt": "MODDED"}, name="Later")
    mod = env.install(src, enabled=False)["mod"]
    result = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], True)
    assert result["mod"]["enabled"] is True
    assert read_text(env.target("shared.txt")) == "MODDED"
    assert read_text(env.original("shared.txt")) == "VANILLA"
    assert env.state() is not None


def test_install_empty_or_missing_source_raises_without_partial_mod(env: ModEnv):
    empty = env.base / "empty_src"
    empty.mkdir()
    with pytest.raises(ValueError):
        env.install(empty)
    with pytest.raises(ValueError):
        env.install(env.base / "no_such_source")
    assert env.items() == []


def test_install_source_is_file_raises(env: ModEnv):
    file_path = env.base / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        env.install(file_path)


def test_install_requires_valid_game_root_when_enabled(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="NoGame")
    with pytest.raises(ValueError, match="游戏目录"):
        env.install(src, game_root=env.base / "not_installed")
    not_dir = env.base / "not_a_dir"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        env.install(src, game_root=not_dir)
    assert env.items() == []


def test_install_disabled_allows_missing_game_root(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="NoGameDisabled")
    result = env.install(src, enabled=False, game_root=env.base / "not_installed")
    assert result["mod"]["enabled"] is False
    assert len(env.items()) == 1


def test_install_respects_file_count_limit(env: ModEnv, monkeypatch):
    monkeypatch.setattr(mm, "MAX_FILES", 2)
    src = env.source({"a.txt": "a", "b.txt": "b", "c.txt": "c"}, name="TooMany")
    with pytest.raises(ValueError, match="上限"):
        env.install(src)
    assert env.items() == []
    assert not list(env.game_dir().glob("mods/*/manifest.json"))


def test_install_respects_total_bytes_limit(env: ModEnv, monkeypatch):
    monkeypatch.setattr(mm, "MAX_TOTAL_BYTES", 4)
    src = env.source({"a.txt": "AAA", "b.txt": "BBB"}, name="TooBig")
    with pytest.raises(ValueError, match="上限"):
        env.install(src)
    assert env.items() == []


def test_install_does_not_modify_source_tree(env: ModEnv):
    src = env.source({"a.txt": "AAA", "sub/b.bin": b"\x01\x02"}, name="SourceRO")
    before = {
        str(path.relative_to(src)): (read_bytes(path), path.stat().st_mtime_ns)
        for path in sorted(src.rglob("*"))
        if path.is_file()
    }
    env.install(src)
    after = {
        str(path.relative_to(src)): (read_bytes(path), path.stat().st_mtime_ns)
        for path in sorted(src.rglob("*"))
        if path.is_file()
    }
    assert before == after


def test_install_rejects_bad_priority(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="BadPrio")
    for value in ("abc", None, object(), 10 ** 9):
        with pytest.raises(ValueError):
            env.install(src, priority=value)


def test_install_manifest_persists_and_is_json(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="Persist")
    mod = env.install(src)["mod"]
    raw = read_text(env.manifest_path(mod["id"]))
    payload = json.loads(raw)
    assert payload["id"] == mod["id"]
    assert payload["files"][0]["path"] == "a.txt"
    # 原子写不留临时文件。
    assert env.tmp_artifacts() == []


# ===========================================================================
# 3. list_mods
# ===========================================================================


def test_list_mods_empty_state(env: ModEnv):
    result = mm.list_mods(env.mods_root, GID)
    assert result == {
        "items": [],
        "conflicts": [],
        "profiles": {},
        "active_profile": None,
    }
    assert_json_safe(result)
    # game_root 不存在也不应崩。
    assert mm.list_mods(env.mods_root, GID, env.base / "missing_game")["items"] == []


def test_list_mods_fields_and_sorting(env: ModEnv):
    env.write_game({"shared.txt": "V"})
    env.install(env.source({"shared.txt": "LOW"}, name="Low"), priority=100)
    env.install(env.source({"shared.txt": "MID"}, name="Mid"), priority=200)
    env.install(env.source({"shared.txt": "HIGH"}, name="High"), priority=300)

    result = env.list()
    items = result["items"]
    assert [item["priority"] for item in items] == [300, 200, 100]
    for item in items:
        assert set(item) >= {
            "id",
            "name",
            "version",
            "enabled",
            "priority",
            "file_count",
            "size_bytes",
            "conflicts",
            "created_at",
            "files",
            "source",
        }
        assert item["enabled"] is True
        assert isinstance(item["conflicts"], list)
        assert isinstance(item["created_at"], float)
    assert items[0]["name"] == "High"
    assert items[0]["file_count"] == 1
    assert items[0]["size_bytes"] == len(b"HIGH")
    assert result["active_profile"] is None
    assert result["profiles"] == {}
    assert_json_safe(result)


def test_list_mods_overlap_conflicts(env: ModEnv):
    env.write_game({"shared.txt": "V"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"), priority=100)["mod"]
    b = env.install(env.source({"shared.txt": "BBB"}, name="B"), priority=200)["mod"]

    result = env.list()
    conflicts = result["conflicts"]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["path"] == "shared.txt"
    assert conflict["winner"] == b["id"]
    assert conflict["mods"] == [b["id"], a["id"]]
    assert conflict["kind"] == "overlap"

    by_id = {item["id"]: item for item in result["items"]}
    assert by_id[a["id"]]["conflicts"] == ["shared.txt"]
    assert by_id[b["id"]]["conflicts"] == ["shared.txt"]
    assert read_text(env.target("shared.txt")) == "BBB"


def test_list_mods_reports_game_updated_conflict(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MOD"}, name="Upd"))["mod"]
    env.target("shared.txt").write_text("GAME_UPDATE", encoding="utf-8")

    # 不传 game_root：只能看到静态冲突（此例没有）。
    assert env.list(game_root=None)["conflicts"] == []

    result = env.list()
    conflicts = result["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "game_updated"
    assert conflicts[0]["path"] == "shared.txt"
    assert conflicts[0]["winner"] == mod["id"]
    assert conflicts[0]["mods"] == [mod["id"]]
    assert conflicts[0]["expected_sha256"] == sha256_bytes(b"MOD")
    assert conflicts[0]["actual_sha256"] == sha256_bytes(b"GAME_UPDATE")
    assert result["items"][0]["conflicts"] == ["shared.txt"]
    assert_json_safe(result)


def test_list_mods_corrupt_manifest_ignored(env: ModEnv):
    mod_dir = env.game_dir() / "mods" / "broken"
    mod_dir.mkdir(parents=True)
    (mod_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    result = env.list()
    assert result["items"] == []
    # 损坏 manifest 的目录不会导致崩溃，但也不会被当成可操作 Mod。
    with pytest.raises(ValueError, match="不存在"):
        mm.uninstall_mod(env.mods_root, GID, env.game_root, "broken")


def test_list_mods_unsafe_manifest_paths_reported(env: ModEnv):
    mod_dir = env.game_dir() / "mods" / "evil"
    (mod_dir / "files").mkdir(parents=True)
    manifest = {
        "id": "evil",
        "name": "Evil",
        "version": "",
        "game_id": GID,
        "enabled": True,
        "priority": 100,
        "created_at": 1.0,
        "files": [
            {"path": "../escape.txt", "size_bytes": 0, "sha256": ""},
            {"path": "/abs.txt", "size_bytes": 0, "sha256": ""},
            {"path": "a/../../b.txt", "size_bytes": 0, "sha256": ""},
        ],
        "source": "",
    }
    (mod_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = env.list()
    assert len(result["items"]) == 1
    kinds = [conflict["kind"] for conflict in result["conflicts"]]
    assert kinds.count("unsafe_path") == 3
    assert all(conflict["winner"] is None for conflict in result["conflicts"])
    # 不会因为恶意 manifest 在游戏目录或 mods_root 之外写文件。
    assert not (env.base / "escape.txt").exists()
    assert list(env.game_root.rglob("*")) == []


def test_list_mods_with_bad_game_root_is_graceful(env: ModEnv):
    env.install(env.source({"a.txt": "a"}, name="BadRoot"))
    bad_root = env.base / "bad_root_file"
    bad_root.write_text("x", encoding="utf-8")
    result = mm.list_mods(env.mods_root, GID, bad_root)
    assert len(result["items"]) == 1


def test_list_mods_game_updated_item_conflicts_only_for_involved(env: ModEnv):
    env.write_game({"a.txt": "A", "b.txt": "B"})
    mod_a = env.install(env.source({"a.txt": "MA"}, name="ModA"))["mod"]
    mod_b = env.install(env.source({"b.txt": "MB"}, name="ModB"))["mod"]
    env.target("a.txt").write_text("GAME_A", encoding="utf-8")
    items = {item["id"]: item for item in env.items()}
    assert items[mod_a["id"]]["conflicts"] == ["a.txt"]
    assert items[mod_b["id"]]["conflicts"] == []


# ===========================================================================
# 4. 启用 / 禁用
# ===========================================================================


def test_enable_disable_roundtrip(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="RoundTrip"))["mod"]
    assert read_text(env.target("shared.txt")) == "MODDED"
    assert env.state() is not None

    disabled = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    assert disabled["mod"]["enabled"] is False
    assert disabled["conflicts"] == []
    assert "还原" in disabled["message"]
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert env.state() is None
    assert env.manifest(mod["id"])["enabled"] is False
    # 备份保留，便于再次启用。
    assert read_text(env.original("shared.txt")) == "VANILLA"

    enabled = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], True)
    assert enabled["mod"]["enabled"] is True
    assert read_text(env.target("shared.txt")) == "MODDED"
    assert env.state() is not None
    assert_json_safe(enabled)


def test_set_enabled_missing_mod_raises(env: ModEnv):
    with pytest.raises(ValueError, match="不存在"):
        mm.set_enabled(env.mods_root, GID, env.game_root, "no-such-mod", True)


def test_set_enabled_invalid_mod_id_raises(env: ModEnv):
    for mod_id in ("", "..", "../evil", "a/b", "a\\b", "x" * 200, None, 123):
        with pytest.raises(ValueError):
            mm.set_enabled(env.mods_root, GID, env.game_root, mod_id, True)


def test_set_enabled_does_not_overwrite_game_updated_file(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="ExtUpd"))["mod"]
    env.target("shared.txt").write_text("GAME_V2", encoding="utf-8")

    result = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    assert read_text(env.target("shared.txt")) == "GAME_V2"
    assert any(conflict["kind"] == "game_updated" for conflict in result["conflicts"])
    assert "警告" in result["message"]
    assert env.state() is None


def test_set_enabled_rejects_symlink_target(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="LinkTarget"))["mod"]
    outside = env.base / "outside.txt"
    outside.write_text("OUTSIDE", encoding="utf-8")
    env.target("shared.txt").unlink()
    os.symlink(outside, env.target("shared.txt"))

    disabled = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    assert read_text(outside) == "OUTSIDE"
    assert "警告" in disabled["message"]
    assert env.state() is None

    # 重新启用时也不写穿符号链接。
    enabled = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], True)
    assert read_text(outside) == "OUTSIDE"
    assert enabled["conflicts"]


def test_set_enabled_idempotent(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="Idem"))["mod"]
    again = mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], True)
    assert read_text(env.target("shared.txt")) == "MODDED"
    assert again["mod"]["enabled"] is True


# ===========================================================================
# 5. priority
# ===========================================================================


def test_priority_higher_wins_and_switch(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"), priority=100)["mod"]
    b = env.install(env.source({"shared.txt": "BBB"}, name="B"), priority=200)["mod"]
    assert read_text(env.target("shared.txt")) == "BBB"

    conflicts = mm.detect_conflicts(env.mods_root, GID, env.game_root)
    overlap = [item for item in conflicts if item["kind"] == "overlap"]
    assert overlap[0]["winner"] == b["id"]

    result = mm.set_priority(env.mods_root, GID, env.game_root, a["id"], 300)
    assert result["mod"]["priority"] == 300
    assert read_text(env.target("shared.txt")) == "AAA"
    assert result["conflicts"][0]["winner"] == a["id"]

    result = mm.set_priority(env.mods_root, GID, env.game_root, b["id"], 400)
    assert read_text(env.target("shared.txt")) == "BBB"
    assert result["conflicts"][0]["winner"] == b["id"]
    assert env.state()["files"]["shared.txt"]["mod_id"] == b["id"]
    assert_json_safe(result)


def test_priority_tie_first_installed_wins(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="First"), priority=100)["mod"]
    env.install(env.source({"shared.txt": "BBB"}, name="Second"), priority=100)
    assert read_text(env.target("shared.txt")) == "AAA"
    conflicts = mm.detect_conflicts(env.mods_root, GID, env.game_root)
    overlap = [item for item in conflicts if item["kind"] == "overlap"][0]
    assert overlap["winner"] == a["id"]


def test_priority_tie_falls_back_to_id(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"), priority=100)["mod"]
    b = env.install(env.source({"shared.txt": "BBB"}, name="B"), priority=100)["mod"]
    # 抹平 created_at，只剩 id 作为稳定排序键。
    env.tamper_manifest(a["id"], lambda data: data.update({"created_at": 123.0}))
    env.tamper_manifest(b["id"], lambda data: data.update({"created_at": 123.0}))
    mm.set_priority(env.mods_root, GID, env.game_root, a["id"], 100)

    expected_winner = min(a["id"], b["id"])
    expected_content = "AAA" if expected_winner == a["id"] else "BBB"
    assert read_text(env.target("shared.txt")) == expected_content
    overlap = [
        item
        for item in mm.detect_conflicts(env.mods_root, GID, env.game_root)
        if item["kind"] == "overlap"
    ][0]
    assert overlap["winner"] == expected_winner


def test_set_priority_validation(env: ModEnv):
    mod = env.install(env.source({"a.txt": "a"}, name="PrioErr"))["mod"]
    with pytest.raises(ValueError, match="不存在"):
        mm.set_priority(env.mods_root, GID, env.game_root, "nope", 200)
    for value in ("bad", None, object(), 10 ** 9):
        with pytest.raises(ValueError):
            mm.set_priority(env.mods_root, GID, env.game_root, mod["id"], value)


# ===========================================================================
# 6. originals 备份与还原
# ===========================================================================


def test_originals_backup_only_once(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"))["mod"]
    assert read_text(env.original("shared.txt")) == "VANILLA"

    mm.set_enabled(env.mods_root, GID, env.game_root, a["id"], False)
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert read_text(env.original("shared.txt")) == "VANILLA"

    # 模拟游戏更新后装上另一个覆盖同一文件的 Mod：备份不应被覆盖。
    env.target("shared.txt").write_text("NEW_GAME", encoding="utf-8")
    env.install(env.source({"shared.txt": "BBB"}, name="B"))
    assert read_text(env.target("shared.txt")) == "BBB"
    assert read_text(env.original("shared.txt")) == "VANILLA"


def test_originals_restore_binary_exact(env: ModEnv):
    original = b"\x00\x01\x02\xff\xfeORIGINAL"
    env.write_game({"data/blob.bin": original})
    src = env.source({"data/blob.bin": b"MODDED"})
    mod = env.install(src)["mod"]
    assert read_bytes(env.target("data/blob.bin")) == b"MODDED"

    mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    assert read_bytes(env.target("data/blob.bin")) == original
    assert read_bytes(env.original("data/blob.bin")) == original


def test_uninstall_restores_original_and_removes_mod(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="Remove"))["mod"]
    result = mm.uninstall_mod(env.mods_root, GID, env.game_root, mod["id"])
    assert result["removed"] is True
    assert result["restored_files"] == ["shared.txt"]
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert not env.mod_dir(mod["id"]).exists()
    assert env.items() == []
    assert "已卸载" in result["message"]
    assert_json_safe(result)


def test_uninstall_removes_file_added_by_mod(env: ModEnv):
    src = env.source({"added.txt": "NEW"}, name="Adder")
    mod = env.install(src)["mod"]
    assert env.target("added.txt").exists()
    result = mm.uninstall_mod(env.mods_root, GID, env.game_root, mod["id"])
    assert not env.target("added.txt").exists()
    assert result["restored_files"] == ["added.txt"]


def test_uninstall_missing_mod_raises(env: ModEnv):
    with pytest.raises(ValueError, match="不存在"):
        mm.uninstall_mod(env.mods_root, GID, env.game_root, "missing")


def test_uninstall_disabled_mod_without_game_root(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="Offline")
    mod = env.install(src, enabled=False)["mod"]
    result = mm.uninstall_mod(
        env.mods_root, GID, env.base / "missing_game", mod["id"]
    )
    assert result["removed"] is True
    assert not env.mod_dir(mod["id"]).exists()


def test_uninstall_keeps_other_winner_content(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"), priority=300)["mod"]
    env.install(env.source({"shared.txt": "BBB"}, name="B"), priority=200)
    assert read_text(env.target("shared.txt")) == "AAA"

    result = mm.uninstall_mod(env.mods_root, GID, env.game_root, a["id"])
    assert read_text(env.target("shared.txt")) == "BBB"
    # 由 B 接管，不属于还原原版。
    assert result["restored_files"] == []
    assert read_text(env.original("shared.txt")) == "VANILLA"


# ===========================================================================
# 7. detect_conflicts
# ===========================================================================


def test_detect_conflicts_empty(env: ModEnv):
    assert mm.detect_conflicts(env.mods_root, GID) == []
    assert mm.detect_conflicts(env.mods_root, GID, env.game_root) == []


def test_detect_conflicts_missing_source(env: ModEnv):
    src = env.source({"a.txt": "AAA", "b.txt": "BBB"}, name="MissingSrc")
    mod = env.install(src)["mod"]
    (env.mod_dir(mod["id"]) / "files" / "a.txt").unlink()
    conflicts = mm.detect_conflicts(env.mods_root, GID, env.game_root)
    missing = [item for item in conflicts if item["kind"] == "missing_source"]
    assert len(missing) == 1
    assert missing[0]["path"] == "a.txt"
    assert missing[0]["mods"] == [mod["id"]]


def test_detect_conflicts_unsafe_paths(env: ModEnv):
    mod_dir = env.game_dir() / "mods" / "evil"
    (mod_dir / "files").mkdir(parents=True)
    (mod_dir / "manifest.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "name": "Evil",
                "files": [{"path": "../escape.txt", "size_bytes": 0, "sha256": ""}],
                "enabled": True,
            }
        ),
        encoding="utf-8",
    )
    conflicts = mm.detect_conflicts(env.mods_root, GID, env.game_root)
    assert any(item["kind"] == "unsafe_path" for item in conflicts)
    assert not (env.base / "escape.txt").exists()


def test_detect_conflicts_is_read_only(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod = env.install(env.source({"shared.txt": "MODDED"}, name="ReadOnly"))["mod"]
    state_before = read_text(env.game_dir() / "state.json")
    target_before = read_text(env.target("shared.txt"))
    manifest_before = read_text(env.manifest_path(mod["id"]))
    conflicts = mm.detect_conflicts(env.mods_root, GID, env.game_root)
    assert conflicts == []
    assert read_text(env.game_dir() / "state.json") == state_before
    assert read_text(env.target("shared.txt")) == target_before
    assert read_text(env.manifest_path(mod["id"])) == manifest_before


def test_detect_conflicts_external_change_not_overwritten_on_install(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    env.install(env.source({"shared.txt": "AAA"}, name="A"))
    env.target("shared.txt").write_text("GAME_V2", encoding="utf-8")

    res = env.install(env.source({"shared.txt": "BBB"}, name="B2"), priority=500)
    assert any(item["kind"] == "game_updated" for item in res["conflicts"])
    assert read_text(env.target("shared.txt")) == "GAME_V2"
    assert "冲突" in res["message"]


def test_game_update_resolution_by_reinstall(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    first = env.install(env.source({"shared.txt": "AAA"}, name="A"))["mod"]
    env.target("shared.txt").write_text("GAME_V2", encoding="utf-8")

    removed = mm.uninstall_mod(env.mods_root, GID, env.game_root, first["id"])
    assert "警告" in removed["message"]
    assert read_text(env.target("shared.txt")) == "GAME_V2"

    env.install(env.source({"shared.txt": "AAA"}, name="A"))
    assert read_text(env.target("shared.txt")) == "AAA"


# ===========================================================================
# 8. Profiles
# ===========================================================================


def test_profiles_empty_state(env: ModEnv):
    result = mm.list_profiles(env.mods_root, GID)
    assert result == {"version": 1, "active_profile": None, "profiles": {}}
    assert_json_safe(result)


def test_create_profile_snapshots_enabled_mods(env: ModEnv):
    a = env.install(env.source({"a.txt": "a"}, name="OnMod"), enabled=True)["mod"]
    env.install(env.source({"b.txt": "b"}, name="OffMod"), enabled=False)
    result = mm.create_profile(env.mods_root, GID, "默认组合")
    assert result["name"] == "默认组合"
    assert result["mod_ids"] == [a["id"]]
    assert isinstance(result["updated_at"], float)
    assert result["replaced"] is False

    profiles_file = env.profiles_file()
    assert profiles_file["version"] == 1
    assert profiles_file["profiles"]["默认组合"]["mod_ids"] == [a["id"]]
    assert "active_profile" not in profiles_file
    assert_json_safe(result)


def test_create_profile_overwrites_and_lists(env: ModEnv):
    a = env.install(env.source({"a.txt": "a"}, name="A"))["mod"]
    first = mm.create_profile(env.mods_root, GID, "p")
    assert first["replaced"] is False
    mm.set_enabled(env.mods_root, GID, env.game_root, a["id"], False)
    second = mm.create_profile(env.mods_root, GID, "p")
    assert second["replaced"] is True
    assert second["mod_ids"] == []

    listed = mm.list_profiles(env.mods_root, GID)
    assert listed["profiles"]["p"]["mod_ids"] == []
    assert listed["active_profile"] is None
    assert_json_safe(listed)


def test_apply_profile_toggles_enabled_and_deploys(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"))["mod"]
    b = env.install(env.source({"b.txt": "B"}, name="B"))["mod"]
    all_profile = mm.create_profile(env.mods_root, GID, "all")
    assert set(all_profile["mod_ids"]) == {a["id"], b["id"]}

    # 只启用 A 的组合。
    mm.set_enabled(env.mods_root, GID, env.game_root, b["id"], False)
    mm.create_profile(env.mods_root, GID, "only-a")

    # 应用 all：B 重新启用，文件写回。
    applied = mm.apply_profile(env.mods_root, GID, env.game_root, "all")
    assert set(applied["enabled"]) == {a["id"], b["id"]}
    assert applied["missing"] == []
    assert applied["active_profile"] == "all"
    assert read_text(env.target("b.txt")) == "B"
    assert read_text(env.target("shared.txt")) == "AAA"

    # 应用 only-a：B 被禁用，新增文件被移除。
    applied = mm.apply_profile(env.mods_root, GID, env.game_root, "only-a")
    assert applied["enabled"] == [a["id"]]
    assert not env.target("b.txt").exists()
    assert env.items()[0]["conflicts"] == []
    assert mm.list_profiles(env.mods_root, GID)["active_profile"] == "only-a"
    assert_json_safe(applied)


def test_apply_profile_reports_missing_mods(env: ModEnv):
    env.install(env.source({"a.txt": "a"}, name="A"))
    b = env.install(env.source({"b.txt": "b"}, name="B"))["mod"]
    mm.create_profile(env.mods_root, GID, "both")
    mm.uninstall_mod(env.mods_root, GID, env.game_root, b["id"])

    applied = mm.apply_profile(env.mods_root, GID, env.game_root, "both")
    assert applied["missing"] == [b["id"]]
    assert "不存在" in applied["message"]
    assert len(applied["enabled"]) == 1


def test_apply_profile_missing_raises(env: ModEnv):
    with pytest.raises(ValueError, match="不存在"):
        mm.apply_profile(env.mods_root, GID, env.game_root, "no-such-profile")


def test_apply_profile_requires_valid_game_root(env: ModEnv):
    mm.create_profile(env.mods_root, GID, "p")
    with pytest.raises(ValueError, match="游戏目录"):
        mm.apply_profile(env.mods_root, GID, env.base / "missing_game", "p")


def test_delete_profile(env: ModEnv):
    mm.create_profile(env.mods_root, GID, "p")
    mm.apply_profile(env.mods_root, GID, env.game_root, "p")
    assert mm.list_profiles(env.mods_root, GID)["active_profile"] == "p"

    deleted = mm.delete_profile(env.mods_root, GID, "p")
    assert deleted["deleted"] is True
    listed = mm.list_profiles(env.mods_root, GID)
    assert "p" not in listed["profiles"]
    assert listed["active_profile"] is None

    again = mm.delete_profile(env.mods_root, GID, "p")
    assert again["deleted"] is False
    assert_json_safe(again)


def test_profile_name_validation(env: ModEnv):
    for bad in ("", "..", ".", "../evil", "a/b", "a\\b", "x" * 200, None, 123):
        with pytest.raises(ValueError):
            mm.create_profile(env.mods_root, GID, bad)
    assert not (env.mods_root / "evil").exists()
    assert env.profiles_file() is None


# ===========================================================================
# 9. restore_vanilla
# ===========================================================================


def test_restore_vanilla_disables_all_and_restores(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"))["mod"]
    b = env.install(env.source({"added.txt": "ADDED"}, name="B"))["mod"]
    assert read_text(env.target("shared.txt")) == "AAA"
    assert read_text(env.target("added.txt")) == "ADDED"

    result = mm.restore_vanilla(env.mods_root, GID, env.game_root)
    assert set(result["disabled"]) == {a["id"], b["id"]}
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert not env.target("added.txt").exists()
    assert env.state() is None
    assert all(item["enabled"] is False for item in env.items())
    assert_json_safe(result)


def test_restore_vanilla_empty_and_missing_dirs(env: ModEnv):
    result = mm.restore_vanilla(
        env.mods_root, "game-missing", env.base / "missing_game"
    )
    assert result["disabled"] == []
    assert result["restored_files"] == []
    assert "没有" in result["message"]

    # 有 manifest 但全部 disabled、无部署记录时也不需要 game_root。
    env.install(env.source({"a.txt": "a"}, name="Disabled"), enabled=False)
    result = mm.restore_vanilla(env.mods_root, GID, env.base / "missing_game")
    assert result["disabled"] == []
    assert "没有已启用" in result["message"]


def test_restore_vanilla_skips_externally_updated_file(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    env.install(env.source({"shared.txt": "MOD"}, name="Upd"))
    env.target("shared.txt").write_text("GAME_V2", encoding="utf-8")

    result = mm.restore_vanilla(env.mods_root, GID, env.game_root)
    assert read_text(env.target("shared.txt")) == "GAME_V2"
    assert "shared.txt" not in result["restored_files"]
    assert "警告" in result["message"]
    assert env.state() is None


def test_restore_vanilla_requires_game_root_when_mods_enabled(env: ModEnv):
    env.install(env.source({"a.txt": "a"}, name="NeedsRoot"))
    with pytest.raises(ValueError, match="游戏目录"):
        mm.restore_vanilla(env.mods_root, GID, env.base / "missing_game")


# ===========================================================================
# 10. 安全 / 边界
# ===========================================================================


def test_invalid_game_id_rejected_everywhere(env: ModEnv):
    src = env.source({"a.txt": "a"}, name="Src")
    for bad in ("", "..", "../evil", "a/b", "a\\b", "x" * 500, None, 123):
        with pytest.raises(ValueError):
            mm.list_mods(env.mods_root, bad)
        with pytest.raises(ValueError):
            mm.list_profiles(env.mods_root, bad)
        with pytest.raises(ValueError):
            mm.create_profile(env.mods_root, bad, "p")
        with pytest.raises(ValueError):
            env.install(src, game_id=bad)
    assert not (env.base / "evil").exists()


def test_invalid_mods_root_rejected(env: ModEnv):
    for bad in (None, "", 123, b"bytes"):
        with pytest.raises(ValueError):
            mm.list_mods(bad, GID)


def test_malicious_manifest_never_writes_outside(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    mod_dir = env.game_dir() / "mods" / "evil"
    (mod_dir / "files").mkdir(parents=True)
    (mod_dir / "files" / "x.txt").write_text("PAYLOAD", encoding="utf-8")
    (mod_dir / "manifest.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "name": "Evil",
                "enabled": True,
                "priority": 999,
                "created_at": 1.0,
                "files": [
                    {"path": "../escape.txt", "size_bytes": 7, "sha256": ""},
                    {"path": "../../escape2.txt", "size_bytes": 7, "sha256": ""},
                    {"path": "x.txt", "size_bytes": 7, "sha256": ""},
                ],
            }
        ),
        encoding="utf-8",
    )

    result = mm.set_enabled(env.mods_root, GID, env.game_root, "evil", True)
    assert any(item["kind"] == "unsafe_path" for item in result["conflicts"])
    assert not (env.base / "escape.txt").exists()
    assert not (env.game_root.parent / "escape2.txt").exists()

    disable = mm.set_enabled(env.mods_root, GID, env.game_root, "evil", False)
    assert disable["mod"]["enabled"] is False
    assert not (env.base / "escape.txt").exists()
    assert env.tmp_artifacts() == []


def test_source_symlink_cannot_escape(env: ModEnv):
    outside = env.base / "outside_secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    src = env.source({"real.txt": "REAL"}, name="Escape")
    os.symlink(outside, src / "secret.txt")
    env.install(src)
    assert not env.target("secret.txt").exists()
    assert read_text(outside) == "SECRET"


def test_symlink_target_blocks_deploy(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    outside = env.base / "outside_target.txt"
    outside.write_text("OUT", encoding="utf-8")
    env.target("shared.txt").unlink()
    os.symlink(outside, env.target("shared.txt"))

    src = env.source({"shared.txt": "MOD"}, name="LinkDeploy")
    result = env.install(src)
    assert result["conflicts"]
    assert read_text(outside) == "OUT"
    assert env.target("shared.txt").is_symlink()


def test_no_temp_files_and_json_safe_full_flow(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA", "keep.txt": "KEEP"})
    src_a = env.source({"shared.txt": "AAA", "sub/a.txt": "A"}, name="FlowA")
    src_b = env.source({"shared.txt": "BBB", "new.txt": "NEW"}, name="FlowB")

    outputs = []
    installed_a = env.install(src_a, name="A", version="1.0.0")
    outputs.append(installed_a)
    installed_b = env.install(src_b, name="B", priority=200)
    outputs.append(installed_b)
    outputs.append(mm.list_mods(env.mods_root, GID, env.game_root))
    outputs.append(mm.detect_conflicts(env.mods_root, GID, env.game_root))
    outputs.append(mm.list_profiles(env.mods_root, GID))
    outputs.append(mm.create_profile(env.mods_root, GID, "p"))
    outputs.append(mm.apply_profile(env.mods_root, GID, env.game_root, "p"))
    outputs.append(
        mm.set_enabled(env.mods_root, GID, env.game_root, installed_b["mod"]["id"], False)
    )
    outputs.append(
        mm.set_priority(env.mods_root, GID, env.game_root, installed_a["mod"]["id"], 500)
    )
    outputs.append(
        mm.uninstall_mod(env.mods_root, GID, env.game_root, installed_b["mod"]["id"])
    )
    outputs.append(mm.restore_vanilla(env.mods_root, GID, env.game_root))
    outputs.append(mm.delete_profile(env.mods_root, GID, "p"))

    for output in outputs:
        assert_json_safe(output)
    assert env.tmp_artifacts() == []
    # 没有被外部改动过的文件最终回到原版。
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert read_text(env.target("keep.txt")) == "KEEP"
    assert not env.target("new.txt").exists()
    assert not env.target("sub/a.txt").exists()


def test_all_writes_inside_expected_roots(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source({"shared.txt": "MOD", "extra.txt": "EXTRA"}, name="Inside")
    before_game = {str(p.relative_to(env.game_root)) for p in env.game_root.rglob("*")}
    mod = env.install(src)["mod"]
    mm.set_priority(env.mods_root, GID, env.game_root, mod["id"], 300)
    mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], True)
    mm.uninstall_mod(env.mods_root, GID, env.game_root, mod["id"])

    # 游戏目录之外的 <tmp> 顶层只允许出现 game / mod_manager / sources。
    allowed = {"game", "mod_manager", "sources"}
    top_level = {path.name for path in env.base.iterdir()}
    assert top_level <= allowed
    after_game = {str(p.relative_to(env.game_root)) for p in env.game_root.rglob("*")}
    assert before_game <= after_game or after_game <= before_game
    # 文件内容回到原版。
    assert read_text(env.target("shared.txt")) == "VANILLA"


def test_filesystem_layout_matches_spec(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source({"shared.txt": "MOD", "nested/x.txt": "X"}, name="Layout")
    mod = env.install(src)["mod"]
    game_dir = env.game_dir()
    assert (game_dir / "mods" / mod["id"] / "manifest.json").is_file()
    assert (game_dir / "mods" / mod["id"] / "files" / "shared.txt").is_file()
    assert (game_dir / "originals" / "shared.txt").read_text(encoding="utf-8") == "VANILLA"
    assert (game_dir / "state.json").is_file()
    mm.create_profile(env.mods_root, GID, "p")
    assert (game_dir / "profiles.json").is_file()


def test_manifest_file_sha256_matches_source(env: ModEnv):
    payload = b"\x00hello\xff"
    src = env.source({"blob.bin": payload}, name="HashCheck")
    mod = env.install(src)["mod"]
    entry = mod["files"][0]
    assert entry["path"] == "blob.bin"
    assert entry["size_bytes"] == len(payload)
    assert entry["sha256"] == sha256_bytes(payload)


def test_uninstall_after_profile_apply(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    a = env.install(env.source({"shared.txt": "AAA"}, name="A"))["mod"]
    mm.create_profile(env.mods_root, GID, "p")
    mm.set_enabled(env.mods_root, GID, env.game_root, a["id"], False)
    assert read_text(env.target("shared.txt")) == "VANILLA"
    mm.apply_profile(env.mods_root, GID, env.game_root, "p")
    assert read_text(env.target("shared.txt")) == "AAA"
    mm.uninstall_mod(env.mods_root, GID, env.game_root, a["id"])
    assert read_text(env.target("shared.txt")) == "VANILLA"
    # 卸载后应用旧 Profile 只报告 missing，不阻塞。
    applied = mm.apply_profile(env.mods_root, GID, env.game_root, "p")
    assert applied["missing"] == [a["id"]]
    assert applied["enabled"] == []


# ===========================================================================
# 11. 补充：契约细节 / 纯 stdlib
# ===========================================================================


def test_module_is_pure_stdlib_without_decky_or_config():
    source = Path(mm.__file__).read_text(encoding="utf-8")
    for forbidden in (
        "import config",
        "import decky",
        "import aiohttp",
        "subprocess",
        "urllib",
        "requests",
    ):
        assert forbidden not in source
    assert mm.__all__


def test_install_accepts_string_boolean_flags(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    src = env.source({"shared.txt": "MODDED"}, name="StrBool")
    disabled = env.install(src, enabled="false")
    assert disabled["mod"]["enabled"] is False
    assert read_text(env.target("shared.txt")) == "VANILLA"

    mod_id = disabled["mod"]["id"]
    enabled = mm.set_enabled(env.mods_root, GID, env.game_root, mod_id, "true")
    assert enabled["mod"]["enabled"] is True
    assert read_text(env.target("shared.txt")) == "MODDED"
    disabled_again = mm.set_enabled(env.mods_root, GID, env.game_root, mod_id, "0")
    assert disabled_again["mod"]["enabled"] is False


def test_install_rejects_symlink_source_root(env: ModEnv):
    real = env.source({"a.txt": "a"}, name="RealRoot")
    linked = env.base / "linked_root"
    os.symlink(real, linked)
    with pytest.raises(ValueError, match="符号链接"):
        env.install(linked)
    assert env.items() == []


def test_profile_lifecycle_without_game_root(env: ModEnv):
    env.install(env.source({"a.txt": "a"}, name="A"), enabled=False)
    # 只需要 mods_root，不需要 game_root。
    created = mm.create_profile(env.mods_root, GID, "p")
    assert created["mod_ids"] == []
    listed = mm.list_profiles(env.mods_root, GID)
    assert "p" in listed["profiles"]
    deleted = mm.delete_profile(env.mods_root, GID, "p")
    assert deleted["deleted"] is True
    assert_json_safe(created)
    assert_json_safe(listed)


def test_mods_dir_symlink_escape_rejected(env: ModEnv):
    outside = env.base / "outside_mods"
    outside.mkdir()
    env.game_dir().mkdir(parents=True)
    os.symlink(outside, env.game_dir() / "mods")

    src = env.source({"a.txt": "a"}, name="EscapeMods")
    with pytest.raises(ValueError):
        env.install(src)
    assert list(outside.rglob("*")) == []
    assert not (env.game_dir() / "mods" / "x").exists()


def test_originals_dir_symlink_escape_blocks_backup(env: ModEnv):
    env.write_game({"shared.txt": "VANILLA"})
    outside = env.base / "outside_originals"
    outside.mkdir()
    env.game_dir().mkdir(parents=True)
    os.symlink(outside, env.game_dir() / "originals")

    src = env.source({"shared.txt": "MOD"}, name="EscapeBackup")
    result = env.install(src)
    assert any(item["kind"] == "unsafe_path" for item in result["conflicts"])
    assert "警告" in result["message"]
    # 没有备份成功就不覆盖游戏文件，也不写穿符号链接。
    assert read_text(env.target("shared.txt")) == "VANILLA"
    assert list(outside.rglob("*")) == []


def test_install_same_content_still_backs_up_original(env: ModEnv):
    # Mod 文件与游戏原文件内容相同时，仍必须先备份原文件，
    # 否则禁用/卸载时会把原版文件误删。
    env.write_game({"shared.txt": "SAME"})
    src = env.source({"shared.txt": "SAME"}, name="SameContent")
    mod = env.install(src)["mod"]
    assert read_text(env.target("shared.txt")) == "SAME"
    assert read_text(env.original("shared.txt")) == "SAME"
    assert env.state() is not None

    mm.set_enabled(env.mods_root, GID, env.game_root, mod["id"], False)
    assert read_text(env.target("shared.txt")) == "SAME"
    assert env.target("shared.txt").is_file()

    mm.uninstall_mod(env.mods_root, GID, env.game_root, mod["id"])
    assert read_text(env.target("shared.txt")) == "SAME"
