"""Mod Profile 导出/导入核心（``mod_profile_io``）测试。

覆盖：
- ``sanitize_profile_name``：控制字符 / 路径分隔符 / 全角斜杠 / 长度截断 /
  空值回退 / 幂等 / Unicode 保留；
- ``build_export_document``：顶层结构与 JSON-safe、Profile 过滤与失效 id 忽略、
  name/version 排序、source/metadata 白名单、本机绝对路径与 device_id/token 等
  敏感字段不泄露、参数校验、500 Mod 上限；
- ``write_export``：返回值与 sha256、目录 0700 / 文件 0600、嵌套目录创建、原子
  覆盖、符号链接/目录/``..``/空路径拒绝、超 1MB 拒绝、失败不残留半截文件；
- ``inspect_export``：摘要 8 键、只读、坏 JSON / 非对象根 / 超限 / 符号链接抛
  ValueError，结构不完整返回 ok=False + warnings；
- ``plan_import``：id+name 优先、name（大小写不敏感）+ version 精确、name 唯一
  命中、missing / version_mismatch / unknown、重复名/重复导入、actions 与
  matched 一一对应、可传文件路径、不改输入、JSON-safe；
- 全部为纯本地测试：不联网、不下载、不触碰游戏目录。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import stat
from pathlib import Path

import pytest

import mod_profile_io as mpi

# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------

INSPECT_KEYS = {
    "ok",
    "schema",
    "game_id",
    "game_title",
    "profile_name",
    "mod_count",
    "created_at",
    "warnings",
}

DOC_KEYS = {"schema", "game_id", "game_title", "created_at", "app_version", "profile"}


def assert_json_safe(value) -> None:
    """确保返回值可无损 JSON 序列化，且不含 bytes/Path/set/tuple/NaN。"""
    json.dumps(value, ensure_ascii=False, allow_nan=False)
    stack = [value]
    while stack:
        item = stack.pop()
        assert not isinstance(item, (bytes, bytearray, Path, set, tuple, frozenset))
        if isinstance(item, float):
            assert math.isfinite(item), f"非有限浮点数: {item!r}"
        if isinstance(item, dict):
            for key, child in item.items():
                assert isinstance(key, str), f"非字符串 key: {key!r}"
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def make_mod(
    mod_id: str,
    name: str,
    version: str = "1.0.0",
    priority: int = 100,
    enabled: bool = True,
    **extra,
) -> dict:
    mod = {
        "id": mod_id,
        "name": name,
        "version": version,
        "priority": priority,
        "enabled": enabled,
    }
    mod.update(extra)
    return mod


def make_document(
    mods=None,
    *,
    name: str = "My Pack",
    game_id: str = "game-1",
    game_title: str = "Test Game",
    now: int = 1700000000,
    app_version: str = "0.36.0",
) -> dict:
    if mods is None:
        mods = [make_mod("m1", "Alpha")]
    profile = {"name": name, "mod_ids": [mod["id"] for mod in mods]}
    return mpi.build_export_document(
        game_id,
        game_title,
        profile,
        mods,
        now=now,
        app_version=app_version,
    )


def raw_document(mods) -> dict:
    """不经过 build 的原始文档（用于构造非法/边界结构）。"""
    return {
        "schema": 1,
        "game_id": "game-1",
        "game_title": "Test Game",
        "created_at": 1700000000,
        "app_version": "0.36.0",
        "profile": {"name": "Raw", "mods": list(mods)},
    }


def make_available(mod_id: str, name: str, version: str = "1.0.0") -> dict:
    return {"id": mod_id, "name": name, "version": version}


# ---------------------------------------------------------------------------
# sanitize_profile_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [None, "", " ", "   \t\n ", "/", "///", "\\\\", ".", "..", "\x00\x01"],
)
def test_sanitize_profile_name_falls_back(value):
    assert mpi.sanitize_profile_name(value) == mpi.DEFAULT_PROFILE_NAME == "profile"


def test_sanitize_profile_name_removes_controls_and_separators():
    cleaned = mpi.sanitize_profile_name(" my/\x00pro\\file\x07 pack ")
    assert cleaned == "myprofile pack"
    assert not any(ch in cleaned for ch in "/\\")
    assert not any(ord(ch) < 32 for ch in cleaned)


def test_sanitize_profile_name_handles_fullwidth_and_unicode_slashes():
    cleaned = mpi.sanitize_profile_name("Ａ／Ｂ＼Ｃ⁄Ｄ∕Ｅ")
    assert "／" not in cleaned and "＼" not in cleaned
    assert "⁄" not in cleaned and "∕" not in cleaned


def test_sanitize_profile_name_keeps_unicode_and_collapses_spaces():
    assert mpi.sanitize_profile_name("  我的   整合包  ") == "我的 整合包"


def test_sanitize_profile_name_truncates_to_64():
    cleaned = mpi.sanitize_profile_name("x" * 200)
    assert len(cleaned) == mpi.MAX_PROFILE_NAME == 64
    assert cleaned == "x" * 64


def test_sanitize_profile_name_is_idempotent():
    for value in (" a/b ", "x" * 100, "  ", "我的 包", "a\x00b"):
        once = mpi.sanitize_profile_name(value)
        assert mpi.sanitize_profile_name(once) == once


def test_sanitize_profile_name_non_string():
    assert mpi.sanitize_profile_name(123) == "profile"
    assert mpi.sanitize_profile_name(object()) == "profile"
    assert mpi.sanitize_profile_name(b"bytes-name") == "bytes-name"


def test_sanitize_profile_name_always_1_to_64_chars():
    for value in (None, "", " ", "a" * 999, "///", "我的包", "x"):
        cleaned = mpi.sanitize_profile_name(value)
        assert isinstance(cleaned, str)
        assert 1 <= len(cleaned) <= 64


# ---------------------------------------------------------------------------
# build_export_document
# ---------------------------------------------------------------------------


def test_build_document_structure_and_values():
    doc = make_document(
        [make_mod("m1", "Alpha"), make_mod("m2", "Beta", "2.0.0")],
        game_id="game-42",
        game_title="My Game",
        name="分享包",
        now=1234567890,
        app_version="0.36.0",
    )
    assert set(doc) == DOC_KEYS
    assert doc["schema"] == mpi.SCHEMA_VERSION == 1
    assert doc["game_id"] == "game-42"
    assert doc["game_title"] == "My Game"
    assert doc["created_at"] == 1234567890
    assert doc["app_version"] == "0.36.0"
    assert set(doc["profile"]) == {"name", "mods"}
    assert doc["profile"]["name"] == "分享包"
    assert [item["id"] for item in doc["profile"]["mods"]] == ["m1", "m2"]
    assert_json_safe(doc)


def test_build_document_defaults_now_and_app_version():
    doc = mpi.build_export_document(
        "game-1",
        "Game",
        {"name": "P", "mod_ids": ["m1"]},
        [make_mod("m1", "Alpha")],
    )
    assert isinstance(doc["created_at"], int)
    assert doc["created_at"] > 0
    assert doc["app_version"] == ""
    assert doc["game_title"] == "Game"


def test_build_document_accepts_now_zero():
    doc = mpi.build_export_document(
        "game-1", "", {"name": "P", "mod_ids": []}, [], now=0
    )
    assert doc["created_at"] == 0
    assert doc["profile"]["name"] == "P"
    assert doc["profile"]["mods"] == []
    assert_json_safe(doc)


def test_build_document_only_exports_profile_mod_ids_and_ignores_stale_ids():
    mods = [
        make_mod("m1", "Alpha"),
        make_mod("m2", "Beta"),
        make_mod("m3", "Gamma"),
    ]
    doc = mpi.build_export_document(
        "game-1",
        "Game",
        {"name": "P", "mod_ids": ["m2", "gone-mod", "m3"]},
        mods,
        now=1,
    )
    assert [item["id"] for item in doc["profile"]["mods"]] == ["m2", "m3"]


def test_build_document_sorts_by_name_then_version():
    mods = [
        make_mod("m3", "Gamma", "1.0.0"),
        make_mod("m1", "alpha", "1.10.0"),
        make_mod("m2", "Beta", "1.9.0"),
        make_mod("m4", "Alpha", "1.9.0"),
    ]
    doc = mpi.build_export_document(
        "game-1", "Game", {"name": "P", "mod_ids": [m["id"] for m in mods]}, mods
    )
    ordered = [(item["name"], item["version"]) for item in doc["profile"]["mods"]]
    # name 大小写不敏感：Alpha/alpha 在 Beta 之前；同名版本 1.9.0 < 1.10.0。
    assert ordered == [
        ("Alpha", "1.9.0"),
        ("alpha", "1.10.0"),
        ("Beta", "1.9.0"),
        ("Gamma", "1.0.0"),
    ]
    # 更严格地直接校验 (casefold(name), 版本数值) 排序键非递减。
    keys = [
        (
            item["name"].casefold(),
            mpi._version_sort_key(item["version"]),
        )
        for item in doc["profile"]["mods"]
    ]
    assert keys == sorted(keys)


def test_build_document_mod_entry_keys_and_defaults():
    doc = mpi.build_export_document(
        "game-1",
        "Game",
        {"name": "P", "mod_ids": ["m1"]},
        [{"id": "m1"}],
        now=1,
    )
    entry = doc["profile"]["mods"][0]
    assert set(entry) == {
        "id",
        "name",
        "version",
        "priority",
        "enabled",
        "source",
        "metadata",
    }
    assert entry["name"] == "m1"
    assert entry["version"] == ""
    assert entry["priority"] == 0
    assert entry["enabled"] is True
    assert entry["source"] is None
    assert entry["metadata"] is None


def test_build_document_normalizes_source_whitelist():
    source = {
        "kind": "thunderstore",
        "url": "https://thunderstore.io/package/download/A/B/1.0.0/",
        "namespace": "A",
        "name": "B",
        "version": "1.0.0",
        "community": "riskofrain2",
        "host": "thunderstore.io",
        "page_url": "https://thunderstore.io/c/riskofrain2/p/A/B/",
        "token": "secret",
    }
    doc = mpi.build_export_document(
        "g", "T", {"name": "P", "mod_ids": ["m1"]}, [make_mod("m1", "B", source=source)]
    )
    exported = doc["profile"]["mods"][0]["source"]
    assert set(exported) == {"kind", "url", "namespace", "name", "version", "community"}
    assert exported["kind"] == "thunderstore"
    assert exported["namespace"] == "A"
    assert exported["community"] == "riskofrain2"
    assert "token" not in exported


def test_build_document_source_accepts_download_url_and_clears_local_urls():
    source = {
        "kind": "thunderstore",
        "download_url": "https://cdn.example.com/x.zip",
        "namespace": "A",
        "name": "B",
        "version": "1.0.0",
    }
    doc = mpi.build_export_document(
        "g", "T", {"name": "P", "mod_ids": ["m1"]}, [make_mod("m1", "B", source=source)]
    )
    exported = doc["profile"]["mods"][0]["source"]
    assert exported["url"] == "https://cdn.example.com/x.zip"

    local_source = {
        "kind": "local",
        "url": "/home/deck/.local/share/mods/B",
        "namespace": "",
        "name": "B",
    }
    doc = mpi.build_export_document(
        "g",
        "T",
        {"name": "P", "mod_ids": ["m1"]},
        [make_mod("m1", "B", source=local_source)],
    )
    exported = doc["profile"]["mods"][0]["source"]
    assert exported["url"] == ""
    assert "/home/deck" not in json.dumps(doc)


def test_build_document_legacy_string_source_becomes_null():
    doc = mpi.build_export_document(
        "g",
        "T",
        {"name": "P", "mod_ids": ["m1"]},
        [make_mod("m1", "B", source="/home/deck/src/B")],
    )
    assert doc["profile"]["mods"][0]["source"] is None
    assert "/home/deck" not in json.dumps(doc)


def test_build_document_metadata_whitelist_and_dependencies():
    metadata = {
        "author": "someone",
        "dependencies": [
            "BepInEx-BepInExPack-5.4.2100",
            {"id": "dep-2", "version": "2.0.0", "required": False},
            {"id": "dep-3", "version": "3.0.0", "path": "/home/deck/dep", "token": "x"},
        ],
        "loader": "bepinex",
        "kind": "code-mod",
        "path": "/home/deck/metadata",
        "warnings": ["ignored"],
    }
    doc = mpi.build_export_document(
        "g",
        "T",
        {"name": "P", "mod_ids": ["m1"]},
        [make_mod("m1", "B", metadata=metadata)],
    )
    exported = doc["profile"]["mods"][0]["metadata"]
    assert set(exported) == {"author", "dependencies", "loader", "kind"}
    assert exported["author"] == "someone"
    assert exported["dependencies"][0] == "BepInEx-BepInExPack-5.4.2100"
    assert exported["dependencies"][1] == {
        "id": "dep-2",
        "version": "2.0.0",
        "required": False,
    }
    assert exported["dependencies"][2] == {
        "id": "dep-3",
        "version": "3.0.0",
        "required": True,
    }
    assert "/home/deck" not in json.dumps(doc)
    assert "token" not in json.dumps(doc)


def test_build_document_strips_secret_and_path_fields_from_mods():
    mods = [
        make_mod(
            "m1",
            "Alpha",
            path="/home/deck/mods/m1",
            install_path="/home/deck/game",
            game_root="/home/deck/game",
            device_id="device-secret",
            token="token-secret",
            api_key="key-secret",
            env={"SECRET": "value"},
        )
    ]
    doc = mpi.build_export_document(
        "game-1",
        "Game",
        {"name": "P", "mod_ids": ["m1"]},
        mods,
        now=1,
    )
    text = json.dumps(doc, ensure_ascii=False)
    for secret in (
        "/home/deck",
        "device-secret",
        "token-secret",
        "key-secret",
        "SECRET",
    ):
        assert secret not in text
    entry = doc["profile"]["mods"][0]
    assert set(entry) == {
        "id",
        "name",
        "version",
        "priority",
        "enabled",
        "source",
        "metadata",
    }
    assert_json_safe(doc)


def test_build_document_enabled_and_priority_preserved():
    mods = [make_mod("m1", "Alpha", priority=42, enabled=False)]
    doc = mpi.build_export_document(
        "g", "T", {"name": "P", "mod_ids": ["m1"]}, mods
    )
    entry = doc["profile"]["mods"][0]
    assert entry["priority"] == 42
    assert entry["enabled"] is False


def test_build_document_lenient_enabled_values():
    mods = [
        make_mod("m1", "A", enabled="false"),
        make_mod("m2", "B", enabled=0),
        make_mod("m3", "C", enabled="on"),
    ]
    doc = mpi.build_export_document(
        "g", "T", {"name": "P", "mod_ids": ["m1", "m2", "m3"]}, mods
    )
    states = {item["id"]: item["enabled"] for item in doc["profile"]["mods"]}
    assert states == {"m1": False, "m2": False, "m3": True}


@pytest.mark.parametrize(
    "args",
    [
        ("", "T", {"name": "P", "mod_ids": []}, []),
        (None, "T", {"name": "P", "mod_ids": []}, []),
        ("g", "T", None, []),
        ("g", "T", {"name": "P", "mod_ids": "m1"}, []),
        ("g", "T", {"name": "P", "mod_ids": []}, None),
        ("g", "T", {"name": "P", "mod_ids": []}, "mods"),
        ("g", "T", {"name": "P", "mod_ids": ["m1"]}, [{"name": "no id"}]),
        (
            "g",
            "T",
            {"name": "P", "mod_ids": ["m1", "m2"]},
            [make_mod("m1", "A"), make_mod("m1", "B")],
        ),
        ("g", "T", {"name": "P", "mod_ids": ["m1"]}, [make_mod("m1", "A", priority="bad")]),
    ],
)
def test_build_document_rejects_invalid_inputs(args):
    with pytest.raises(ValueError):
        mpi.build_export_document(*args)


def test_build_document_rejects_more_than_500_mods():
    mods = [make_mod(f"m{i}", f"Mod {i}") for i in range(mpi.MAX_MODS + 1)]
    with pytest.raises(ValueError):
        mpi.build_export_document(
            "g", "T", {"name": "P", "mod_ids": [m["id"] for m in mods]}, mods
        )


def test_build_document_allows_exactly_500_mods():
    mods = [make_mod(f"m{i}", f"Mod {i:03d}") for i in range(mpi.MAX_MODS)]
    doc = mpi.build_export_document(
        "g", "T", {"name": "P", "mod_ids": [m["id"] for m in mods]}, mods
    )
    assert len(doc["profile"]["mods"]) == 500
    assert_json_safe(doc)


# ---------------------------------------------------------------------------
# write_export
# ---------------------------------------------------------------------------


def test_write_export_creates_nested_file_with_secure_permissions(tmp_path):
    doc = make_document([make_mod("m1", "Alpha")])
    target = tmp_path / "a" / "b" / "profile.json"
    result = mpi.write_export(target, doc)

    assert set(result) == {"path", "size_bytes", "sha256"}
    assert result["path"] == str(target)
    payload = target.read_bytes()
    assert result["size_bytes"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert json.loads(payload.decode("utf-8")) == doc
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "a").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "a" / "b").stat().st_mode) == 0o700
    assert not list(target.parent.glob(mpi._TMP_PREFIX + "*"))


def test_write_export_accepts_pathlike_and_overwrites_atomically(tmp_path):
    doc = make_document([make_mod("m1", "Alpha")])
    target = tmp_path / "profile.json"
    target.write_text("old content")
    first = mpi.write_export(Path(target), doc)
    second = mpi.write_export(str(target), doc)

    assert first == second
    assert target.read_text(encoding="utf-8") != "old content"
    assert json.loads(target.read_text(encoding="utf-8")) == doc
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(mpi._TMP_PREFIX + "*"))


def test_write_export_relative_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    doc = make_document()
    result = mpi.write_export("relative.json", doc)
    resolved = Path(result["path"]).resolve()
    assert resolved == (tmp_path / "relative.json").resolve()
    assert resolved.exists()


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        None,
        123,
        "a\x00b.json",
        "\x00",
    ],
)
def test_write_export_rejects_invalid_paths(tmp_path, bad_path):
    doc = make_document()
    with pytest.raises(ValueError):
        mpi.write_export(bad_path, doc)


def test_write_export_rejects_path_traversal(tmp_path):
    doc = make_document()
    traversal = str(tmp_path / "sub" / ".." / "escape.json")
    with pytest.raises(ValueError):
        mpi.write_export(traversal, doc)
    assert not (tmp_path / "escape.json").exists()


def test_write_export_rejects_trailing_separator(tmp_path):
    doc = make_document()
    with pytest.raises(ValueError):
        mpi.write_export(str(tmp_path / "dir") + os.sep, doc)


def test_write_export_rejects_symlink_target(tmp_path):
    doc = make_document()
    victim = tmp_path / "victim.json"
    victim.write_text("original")
    link = tmp_path / "link.json"
    os.symlink(victim, link)
    with pytest.raises(ValueError):
        mpi.write_export(link, doc)
    assert victim.read_text() == "original"


def test_write_export_rejects_directory_target(tmp_path):
    doc = make_document()
    directory = tmp_path / "adir"
    directory.mkdir()
    with pytest.raises(ValueError):
        mpi.write_export(directory, doc)


def test_write_export_rejects_parent_that_is_a_file(tmp_path):
    doc = make_document()
    parent_file = tmp_path / "parent"
    parent_file.write_text("not a dir")
    with pytest.raises(ValueError):
        mpi.write_export(parent_file / "profile.json", doc)


def test_write_export_rejects_non_object_doc(tmp_path):
    target = tmp_path / "profile.json"
    for bad_doc in (None, [], "text", 42, ["a"]):
        with pytest.raises(ValueError):
            mpi.write_export(target, bad_doc)


def test_write_export_rejects_non_json_safe_doc(tmp_path):
    target = tmp_path / "profile.json"
    for bad_doc in (
        {"bad": {1, 2}},
        {"bad": object()},
        {"bad": float("nan")},
        {"bad": float("inf")},
        {"bad": b"bytes"},
    ):
        with pytest.raises(ValueError):
            mpi.write_export(target, bad_doc)
        assert not target.exists()


def test_write_export_rejects_oversized_document(tmp_path):
    target = tmp_path / "profile.json"
    doc = {"blob": "x" * (mpi.MAX_BYTES + 100)}
    with pytest.raises(ValueError):
        mpi.write_export(target, doc)
    assert not target.exists()


def test_write_export_rejects_too_many_mods(tmp_path):
    target = tmp_path / "profile.json"
    doc = raw_document([{"id": f"m{i}", "name": f"M{i}"} for i in range(mpi.MAX_MODS + 1)])
    with pytest.raises(ValueError):
        mpi.write_export(target, doc)
    assert not target.exists()


def test_write_export_failure_keeps_existing_file_and_cleans_temp(tmp_path, monkeypatch):
    target = tmp_path / "profile.json"
    target.write_text("old content")
    doc = make_document()

    def failing_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(mpi.os, "replace", failing_replace)
    with pytest.raises(ValueError):
        mpi.write_export(target, doc)
    monkeypatch.undo()

    assert target.read_text() == "old content"
    assert not list(tmp_path.glob(mpi._TMP_PREFIX + "*"))


def test_write_export_failure_creates_no_target(tmp_path, monkeypatch):
    target = tmp_path / "profile.json"
    doc = make_document()

    def failing_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(mpi.os, "replace", failing_replace)
    with pytest.raises(ValueError):
        mpi.write_export(target, doc)
    monkeypatch.undo()

    assert not target.exists()
    assert not list(tmp_path.glob(mpi._TMP_PREFIX + "*"))


# ---------------------------------------------------------------------------
# inspect_export
# ---------------------------------------------------------------------------


def test_inspect_export_valid_document(tmp_path):
    doc = make_document(
        [make_mod("m1", "Alpha"), make_mod("m2", "Beta", "2.0.0")],
        name="分享包",
        now=1700000000,
    )
    target = tmp_path / "profile.json"
    mpi.write_export(target, doc)

    summary = mpi.inspect_export(target)
    assert set(summary) == INSPECT_KEYS
    assert summary["ok"] is True
    assert summary["schema"] == 1
    assert summary["game_id"] == "game-1"
    assert summary["game_title"] == "Test Game"
    assert summary["profile_name"] == "分享包"
    assert summary["mod_count"] == 2
    assert summary["created_at"] == 1700000000
    assert summary["warnings"] == []
    assert_json_safe(summary)


def test_inspect_export_is_read_only(tmp_path):
    doc = make_document()
    target = tmp_path / "profile.json"
    mpi.write_export(target, doc)
    before = target.read_bytes()
    before_stat = target.stat()

    mpi.inspect_export(target)

    assert target.read_bytes() == before
    assert target.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert [p.name for p in tmp_path.iterdir()] == ["profile.json"]


def test_inspect_export_minimal_document_is_ok_with_warnings(tmp_path):
    target = tmp_path / "profile.json"
    target.write_text(
        json.dumps({"schema": 1, "game_id": "g", "profile": {"name": "P", "mods": []}}),
        encoding="utf-8",
    )
    summary = mpi.inspect_export(target)
    assert summary["ok"] is True
    assert summary["mod_count"] == 0
    assert summary["created_at"] == 0
    assert any("game_title" in warning for warning in summary["warnings"])


def test_inspect_export_bad_json_raises(tmp_path):
    target = tmp_path / "profile.json"
    for bad in ('{"schema": 1,', "not json at all", "", "   "):
        target.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            mpi.inspect_export(target)


def test_inspect_export_non_object_root_raises(tmp_path):
    target = tmp_path / "profile.json"
    for bad in ("[1, 2, 3]", '"string"', "null", "42"):
        target.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            mpi.inspect_export(target)


def test_inspect_export_invalid_utf8_raises(tmp_path):
    target = tmp_path / "profile.json"
    target.write_bytes(b"\xff\xfe\x00{")
    with pytest.raises(ValueError):
        mpi.inspect_export(target)


def test_inspect_export_rejects_nan_constant(tmp_path):
    target = tmp_path / "profile.json"
    target.write_text('{"schema": 1, "created_at": NaN}', encoding="utf-8")
    with pytest.raises(ValueError):
        mpi.inspect_export(target)


def test_inspect_export_oversized_file_raises(tmp_path):
    target = tmp_path / "profile.json"
    target.write_bytes(b'{"blob": "' + b"x" * (mpi.MAX_BYTES + 10) + b'"}')
    with pytest.raises(ValueError):
        mpi.inspect_export(target)


def test_inspect_export_custom_max_bytes(tmp_path):
    doc = raw_document([make_mod("m1", "Alpha")])
    target = tmp_path / "profile.json"
    mpi.write_export(target, doc)
    size = target.stat().st_size
    assert size > 64
    with pytest.raises(ValueError):
        mpi.inspect_export(target, max_bytes=64)
    assert mpi.inspect_export(target, max_bytes=size)["ok"] is True


@pytest.mark.parametrize("bad_max", [0, -1, True, False, "1024", 1.5, None])
def test_inspect_export_rejects_invalid_max_bytes(tmp_path, bad_max):
    target = tmp_path / "profile.json"
    mpi.write_export(target, make_document())
    with pytest.raises(ValueError):
        mpi.inspect_export(target, max_bytes=bad_max)


def test_inspect_export_missing_file_raises(tmp_path):
    with pytest.raises(ValueError):
        mpi.inspect_export(tmp_path / "missing.json")


def test_inspect_export_symlink_raises(tmp_path):
    doc = make_document()
    real = tmp_path / "real.json"
    mpi.write_export(real, doc)
    link = tmp_path / "link.json"
    os.symlink(real, link)
    with pytest.raises(ValueError):
        mpi.inspect_export(link)


def test_inspect_export_directory_raises(tmp_path):
    with pytest.raises(ValueError):
        mpi.inspect_export(tmp_path)


def test_inspect_export_empty_or_traversal_path_raises(tmp_path):
    for bad in ("", "   ", None, str(tmp_path / ".." / "x.json")):
        with pytest.raises(ValueError):
            mpi.inspect_export(bad)


def test_inspect_export_unsupported_schema_reports_not_ok(tmp_path):
    target = tmp_path / "profile.json"
    doc = raw_document([make_mod("m1", "Alpha")])
    doc["schema"] = 2
    target.write_text(json.dumps(doc), encoding="utf-8")
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["schema"] == 2
    assert any("schema" in warning for warning in summary["warnings"])


def test_inspect_export_missing_schema_reports_not_ok(tmp_path):
    target = tmp_path / "profile.json"
    target.write_text(
        json.dumps({"game_id": "g", "profile": {"name": "P", "mods": []}}),
        encoding="utf-8",
    )
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["schema"] == 0


def test_inspect_export_missing_profile_or_mods_reports_not_ok(tmp_path):
    target = tmp_path / "profile.json"
    target.write_text(
        json.dumps({"schema": 1, "game_id": "g", "profile": "bad"}),
        encoding="utf-8",
    )
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["mod_count"] == 0
    assert summary["profile_name"] == "profile"

    target.write_text(
        json.dumps({"schema": 1, "game_id": "g", "profile": {"name": "P"}}),
        encoding="utf-8",
    )
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["mod_count"] == 0


def test_inspect_export_missing_game_id_reports_not_ok(tmp_path):
    target = tmp_path / "profile.json"
    doc = raw_document([])
    del doc["game_id"]
    target.write_text(json.dumps(doc), encoding="utf-8")
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["game_id"] == ""


def test_inspect_export_too_many_mods_reports_not_ok(tmp_path):
    target = tmp_path / "profile.json"
    target.write_text(
        json.dumps(raw_document([{"id": f"m{i}", "name": f"M{i}"} for i in range(501)])),
        encoding="utf-8",
    )
    summary = mpi.inspect_export(target)
    assert summary["ok"] is False
    assert summary["mod_count"] == 501
    assert any("超过上限" in warning for warning in summary["warnings"])


def test_inspect_export_created_at_handling(tmp_path):
    target = tmp_path / "profile.json"
    doc = raw_document([])

    doc["created_at"] = 1700000000.0
    target.write_text(json.dumps(doc), encoding="utf-8")
    assert mpi.inspect_export(target)["created_at"] == 1700000000

    doc["created_at"] = 1.5
    target.write_text(json.dumps(doc), encoding="utf-8")
    assert mpi.inspect_export(target)["created_at"] == 1.5

    doc["created_at"] = "yesterday"
    target.write_text(json.dumps(doc), encoding="utf-8")
    summary = mpi.inspect_export(target)
    assert summary["created_at"] == 0
    assert any("created_at" in warning for warning in summary["warnings"])


def test_inspect_export_profile_name_sanitized(tmp_path):
    target = tmp_path / "profile.json"
    doc = raw_document([])
    doc["profile"]["name"] = " bad/../name\x00 "
    target.write_text(json.dumps(doc), encoding="utf-8")
    summary = mpi.inspect_export(target)
    name = summary["profile_name"]
    assert "/" not in name and "\\" not in name and "\x00" not in name
    assert 1 <= len(name) <= 64


# ---------------------------------------------------------------------------
# plan_import
# ---------------------------------------------------------------------------


def test_plan_import_result_structure():
    doc = make_document([make_mod("m1", "Alpha")])
    plan = mpi.plan_import(doc, [make_available("m1", "Alpha")])
    assert set(plan) == {
        "matched",
        "missing",
        "version_mismatch",
        "unknown",
        "actions",
        "warnings",
    }
    assert plan["matched"] == [
        {
            "import_id": "m1",
            "local_id": "m1",
            "name": "Alpha",
            "version": "1.0.0",
            "priority": 100,
        }
    ]
    assert plan["actions"] == [{"local_id": "m1", "enabled": True, "priority": 100}]
    assert plan["missing"] == []
    assert plan["version_mismatch"] == []
    assert plan["unknown"] == []
    assert_json_safe(plan)


def test_plan_import_id_and_name_match_preferred():
    doc = raw_document([{"id": "m1", "name": "Alpha", "version": "1.0.0"}])
    available = [
        make_available("m1", "Alpha", "9.9.9"),
        make_available("m2", "Alpha", "1.0.0"),
    ]
    plan = mpi.plan_import(doc, available)
    # id+name 命中优先（即使本地版本不同），不会走 name+version 命中 m2。
    assert [item["local_id"] for item in plan["matched"]] == ["m1"]


def test_plan_import_name_case_insensitive_version_exact():
    doc = raw_document(
        [{"id": "remote-id", "name": "Alpha", "version": "1.0.0", "priority": 7}]
    )
    plan = mpi.plan_import(
        doc, [make_available("local-1", "aLpHa", "1.0.0")]
    )
    assert plan["matched"] == [
        {
            "import_id": "remote-id",
            "local_id": "local-1",
            "name": "Alpha",
            "version": "1.0.0",
            "priority": 7,
        }
    ]
    assert plan["actions"] == [{"local_id": "local-1", "enabled": True, "priority": 7}]


def test_plan_import_version_is_exact():
    doc = raw_document([{"id": "x", "name": "Alpha", "version": "1.0"}])
    plan = mpi.plan_import(doc, [make_available("local-1", "Alpha", "1.0.0")])
    assert plan["matched"] == []
    assert plan["version_mismatch"][0]["local_id"] == "local-1"
    assert plan["version_mismatch"][0]["version"] == "1.0"
    assert plan["version_mismatch"][0]["local_version"] == "1.0.0"


def test_plan_import_unique_name_version_mismatch_not_applied():
    doc = raw_document(
        [{"id": "remote", "name": "Alpha", "version": "2.0.0", "enabled": True}]
    )
    plan = mpi.plan_import(doc, [make_available("local-1", "Alpha", "1.0.0")])
    assert plan["matched"] == []
    assert plan["actions"] == []
    assert len(plan["version_mismatch"]) == 1
    mismatch = plan["version_mismatch"][0]
    assert mismatch["import_id"] == "remote"
    assert mismatch["name"] == "Alpha"
    assert mismatch["version"] == "2.0.0"
    assert mismatch["local_id"] == "local-1"
    assert mismatch["local_version"] == "1.0.0"
    assert mismatch["matched"] is False


def test_plan_import_missing_entries():
    doc = raw_document(
        [
            {"id": "ghost-1", "name": "Ghost One", "version": "1.0.0"},
            {"id": "ghost-2", "name": "Ghost Two", "version": "2.0.0"},
        ]
    )
    plan = mpi.plan_import(doc, [make_available("local-1", "Alpha")])
    assert plan["matched"] == []
    assert plan["missing"] == [
        {"name": "Ghost One", "version": "1.0.0"},
        {"name": "Ghost Two", "version": "2.0.0"},
    ]


def test_plan_import_unknown_entries_not_applied():
    doc = raw_document(
        [
            {"version": "1.0.0"},
            {"name": "   ", "id": "", "version": "2.0.0"},
        ]
    )
    plan = mpi.plan_import(doc, [make_available("local-1", "Alpha")])
    assert plan["unknown"] == [
        {"name": "", "version": "1.0.0"},
        {"name": "", "version": "2.0.0"},
    ]
    assert plan["matched"] == []
    assert plan["actions"] == []


def test_plan_import_non_object_entry_is_unknown():
    doc = raw_document(["not-a-mod-dict"])
    plan = mpi.plan_import(doc, [])
    assert plan["unknown"] == [{"name": "", "version": ""}]


def test_plan_import_ambiguous_duplicate_names_not_auto_applied():
    doc = raw_document([{"id": "remote", "name": "Dup", "version": "9.0.0"}])
    available = [
        make_available("a", "Dup", "1.0.0"),
        make_available("b", "dup", "2.0.0"),
    ]
    plan = mpi.plan_import(doc, available)
    assert plan["matched"] == []
    assert plan["actions"] == []
    assert {item["local_id"] for item in plan["version_mismatch"]} == {"a", "b"}
    assert plan["warnings"]


def test_plan_import_duplicate_name_version_picks_first_with_warning():
    doc = raw_document([{"id": "remote", "name": "Dup", "version": "1.0.0"}])
    available = [
        make_available("a", "Dup", "1.0.0"),
        make_available("b", "Dup", "1.0.0"),
    ]
    plan = mpi.plan_import(doc, available)
    assert [item["local_id"] for item in plan["matched"]] == ["a"]
    assert plan["warnings"]


def test_plan_import_picks_matching_version_among_duplicates():
    doc = raw_document([{"id": "remote", "name": "Dup", "version": "2.0.0"}])
    available = [
        make_available("a", "Dup", "1.0.0"),
        make_available("b", "Dup", "2.0.0"),
    ]
    plan = mpi.plan_import(doc, available)
    assert [entry["local_id"] for entry in plan["matched"]] == ["b"]
    assert plan["version_mismatch"] == []


def test_plan_import_id_found_but_name_changed_falls_back_to_name_match():
    doc = raw_document([{"id": "m1", "name": "Renamed", "version": "1.0.0"}])
    available = [
        make_available("m1", "Old Name", "1.0.0"),
        make_available("m2", "Renamed", "1.0.0"),
    ]
    plan = mpi.plan_import(doc, available)
    assert [item["local_id"] for item in plan["matched"]] == ["m2"]
    assert plan["warnings"]


def test_plan_import_actions_one_to_one_with_matched_order():
    mods = [
        make_mod("m1", "Alpha", "1.0.0", priority=5, enabled=False),
        make_mod("m2", "Beta", "1.0.0", priority=9, enabled=True),
    ]
    doc = make_document(mods)
    available = [make_available("m1", "Alpha"), make_available("m2", "Beta")]
    plan = mpi.plan_import(doc, available)
    # build 按 name/version 排序：Alpha 在前。
    assert [entry["local_id"] for entry in plan["matched"]] == ["m1", "m2"]
    assert plan["actions"] == [
        {"local_id": "m1", "enabled": False, "priority": 5},
        {"local_id": "m2", "enabled": True, "priority": 9},
    ]


def test_plan_import_invalid_priority_defaults_with_warning():
    doc = raw_document(
        [{"id": "m1", "name": "Alpha", "version": "1.0.0", "priority": "not-a-number"}]
    )
    plan = mpi.plan_import(doc, [make_available("m1", "Alpha")])
    assert plan["matched"][0]["priority"] == 0
    assert plan["actions"][0]["priority"] == 0
    assert plan["warnings"]


def test_plan_import_empty_available_mods():
    doc = make_document([make_mod("m1", "Alpha")])
    plan = mpi.plan_import(doc, [])
    assert plan["matched"] == []
    assert plan["missing"] == [{"name": "Alpha", "version": "1.0.0"}]
    assert any("本地没有可用 Mod" in warning for warning in plan["warnings"])


def test_plan_import_none_available_mods_warns():
    doc = make_document([make_mod("m1", "Alpha")])
    plan = mpi.plan_import(doc, None)
    assert plan["missing"] == [{"name": "Alpha", "version": "1.0.0"}]
    assert any("未提供本地 Mod 列表" in warning for warning in plan["warnings"])


def test_plan_import_accepts_list_mods_mapping():
    doc = make_document([make_mod("m1", "Alpha")])
    plan = mpi.plan_import(
        doc, {"items": [make_available("m1", "Alpha")], "conflicts": []}
    )
    assert [item["local_id"] for item in plan["matched"]] == ["m1"]


@pytest.mark.parametrize(
    "bad_available",
    [123, "mods", {"no_items": True}, [123, "oops"]],
)
def test_plan_import_rejects_invalid_available_mods(bad_available):
    doc = make_document([make_mod("m1", "Alpha")])
    if isinstance(bad_available, list):
        # 非法条目只告警，不整体失败。
        plan = mpi.plan_import(doc, bad_available)
        assert plan["missing"] and plan["warnings"]
    else:
        with pytest.raises(ValueError):
            mpi.plan_import(doc, bad_available)


def test_plan_import_does_not_mutate_inputs():
    doc = make_document([make_mod("m1", "Alpha", priority=3, enabled=False)])
    available = [make_available("m1", "Alpha")]
    doc_before = copy.deepcopy(doc)
    available_before = copy.deepcopy(available)
    mpi.plan_import(doc, available)
    assert doc == doc_before
    assert available == available_before


def test_plan_import_accepts_file_path(tmp_path):
    doc = make_document([make_mod("m1", "Alpha")])
    target = tmp_path / "profile.json"
    mpi.write_export(target, doc)
    available = [make_available("m1", "Alpha")]
    from_path = mpi.plan_import(target, available)
    from_dict = mpi.plan_import(doc, available)
    assert from_path == from_dict


def test_plan_import_rejects_bad_documents(tmp_path):
    bad_docs = [
        None,
        42,
        [],
        "not a dict",
        {"schema": 2, "profile": {"mods": []}},
        {"profile": {"mods": []}},
        {"schema": 1},
        {"schema": 1, "profile": {"mods": "bad"}},
        {"schema": 1, "profile": {"mods": [{"id": "m"}] * 501}},
    ]
    for bad in bad_docs:
        with pytest.raises(ValueError):
            mpi.plan_import(bad, [])
    missing_path = tmp_path / "missing.json"
    with pytest.raises(ValueError):
        mpi.plan_import(missing_path, [])


def test_plan_import_bad_json_file_raises(tmp_path):
    target = tmp_path / "bad.json"
    target.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        mpi.plan_import(target, [])


def test_plan_import_duplicate_import_entries_deduped():
    doc = raw_document(
        [
            {"id": "m1", "name": "Alpha", "version": "1.0.0"},
            {"id": "m1", "name": "Alpha", "version": "1.0.0"},
        ]
    )
    plan = mpi.plan_import(doc, [make_available("m1", "Alpha")])
    assert [item["local_id"] for item in plan["matched"]] == ["m1"]
    assert len(plan["actions"]) == 1
    assert any("去重" in warning for warning in plan["warnings"])


def test_plan_import_id_only_entry_matches_with_warning():
    doc = raw_document([{"id": "m1", "version": "1.0.0"}])
    plan = mpi.plan_import(doc, [make_available("m1", "Alpha")])
    assert [item["local_id"] for item in plan["matched"]] == ["m1"]
    assert plan["matched"][0]["name"] == "Alpha"
    assert plan["warnings"]


def test_plan_import_warnings_are_strings():
    doc = raw_document(
        [
            {"version": "1"},
            {"id": "ghost", "name": "Ghost", "version": "1"},
        ]
    )
    plan = mpi.plan_import(doc, [])
    assert isinstance(plan["warnings"], list)
    assert all(isinstance(item, str) and item for item in plan["warnings"])
    assert_json_safe(plan)


def test_plan_import_ignores_extra_fields_in_available_mods():
    doc = raw_document(
        [
            {
                "id": "m1",
                "name": "Alpha",
                "version": "1.0.0",
                "priority": 100,
                "enabled": True,
            }
        ]
    )
    available = [
        {
            "id": "m1",
            "name": "Alpha",
            "version": "1.0.0",
            "priority": 999,
            "enabled": False,
            "path": "/home/deck/mods/m1",
            "source": "/home/deck/src",
        }
    ]
    plan = mpi.plan_import(doc, available)
    assert [item["local_id"] for item in plan["matched"]] == ["m1"]
    assert plan["actions"] == [{"local_id": "m1", "enabled": True, "priority": 100}]
    assert "/home/deck" not in json.dumps(plan)
