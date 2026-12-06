"""备份与迁移助手（backup_migrate）测试。

覆盖：
- build_export_plan：文件清单/大小、敏感文件排除、state.json 脱敏与路径提示、
  符号链接不跟随、可重建项、封面缓存开关、云存档索引开关、错误输入；
- create_bundle：manifest 版本/生成时间/来源设备、只读源文件、计划过期检测、
  计划注入防护、失败不破坏旧输出、zip 权限、临时文件清理；
- inspect_bundle：清单/版本/大小、路径穿越/绝对路径/符号链接/加密等坏包拒绝、
  manifest 与实际内容不一致的拒绝；
- build_restore_plan：新增/冲突/覆盖、path_map 路径重映射、未映射路径提示、
  需要重建的文件、非法 path_map、目标符号链接拒绝；
- restore_bundle：dry_run 不落盘、实际恢复 + 路径重写、覆盖/跳过语义、坏包/
  篡改包/危险目标拒绝、失败回滚、修改权限。

全部使用 ``tmp_path``，不联网、不触碰真实 Decky/Steam 目录。
"""

from __future__ import annotations

import json
import os
import stat
import zipfile

import pytest

import backup_migrate as bm

OLD_DIR = "/old/games"
OLD_INSTALL = "/old/installed"

SECRET_COOKIE = "BDUSS=SUPER_SECRET_COOKIE_VALUE"
SECRET_BAIDU_COOKIE = "BDUSS=BAIDU_SECRET_COOKIE"
SECRET_TOKEN = "SUPER_SECRET_ACCESS_TOKEN"
SECRET_KEY = "SUPER_SECRET_KEY"
DEVICE_ID = "DEVICE-UUID-PLAINTEXT-1234567890"


# ---------------------------------------------------------------------------
# 测试数据 / 辅助函数
# ---------------------------------------------------------------------------


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    return path


def _write_json(path, data):
    return _write(path, json.dumps(data, ensure_ascii=False))


def _state_payload():
    """构造接近真实 tianyi/state.json 的内容（含各种凭据与绝对路径）。"""
    return {
        "login": {"cookie": SECRET_COOKIE, "user_account": "alice", "updated_at": 1},
        "baidu_login": {
            "cookie": SECRET_BAIDU_COOKIE,
            "user_account": "bob",
            "updated_at": 2,
        },
        "baidu_openapi": {
            "app_key": "APP_KEY_VALUE",
            "secret_key": SECRET_KEY,
            "access_token": SECRET_TOKEN,
            "refresh_token": "REFRESH_TOKEN_VALUE",
            "expires_at": 9999999999,
        },
        "settings": {
            "download_dir": OLD_DIR,
            "install_dir": OLD_INSTALL,
            "split_count": 8,
            "page_size": 50,
            "community_nickname": "nick",
        },
        "tasks": [
            {
                "task_id": "t1",
                "game_id": "g1",
                "game_title": "Game One",
                "file_name": "game.zip",
                "download_dir": OLD_DIR,
                "local_path": f"{OLD_DIR}/game.zip",
                "status": "done",
                "share_url": "https://pan.baidu.com/s/1abcdef?pwd=8899",
                "share_ctx": {
                    "provider": "baidu",
                    "share_url": "https://pan.baidu.com/s/1abcdef",
                    "randsk": "RANDSK_SECRET_VALUE",
                    "uk": 12345,
                },
            }
        ],
        "installed_games": [
            {
                "game_id": "g1",
                "game_title": "Game One",
                "install_path": f"{OLD_INSTALL}/Game One",
                "source_path": f"{OLD_DIR}/game.zip",
            }
        ],
        "cloud_save_last_result": {
            "ok": True,
            "games": [{"game_id": "g1", "path": f"{OLD_INSTALL}/Game One/save"}],
        },
        "cloud_save_restore_last_result": {"ok": True},
        "cloud_save_fingerprints": {"g1": "fingerprint-one"},
    }


def _make_state(
    tmp_path,
    *,
    cover=True,
    catalog=True,
    community=True,
    sensitive=True,
    extra=True,
):
    """构造一个包含已知文件/敏感文件/可重建文件的假状态目录。"""
    state = tmp_path / "state"
    (state / "tianyi").mkdir(parents=True, exist_ok=True)
    _write_json(
        state / "library_prefs.json",
        {
            "version": 1,
            "games": {
                "g1": {"favorite": True, "hidden": False, "last_played_at": 10, "updated_at": 11}
            },
        },
    )
    _write_json(
        state / "game_profiles.json",
        {
            "version": 1,
            "profiles": {"g1": {"game_id": "g1", "launch_args": "-windowed", "env": {}}},
        },
    )
    _write_json(state / "tianyi" / "state.json", _state_payload())
    if cover:
        _write_json(
            state / "tianyi" / "cover_cache.json",
            {"g1": {"cover_url": "https://example.com/a.jpg", "expires_at": 9999999999}},
        )
    if catalog:
        _write(state / "tianyi" / "catalog.csv", "game_id,title\ng1,Game One\n")
        _write_json(state / "tianyi" / "catalog.csv.meta.json", {"etag": "abc"})
        _write_json(state / "catalog-remote-cache.json", {"fetched_at": 1})
    if community:
        _write_json(
            state / "community.json",
            {"device_id": DEVICE_ID, "pending": [{"game_id": "g1"}]},
        )
    if sensitive:
        _write(state / ".env", "SECRET_TOKEN=abc\n")
        _write(state / "token.txt", "plain-token")
        _write_json(state / "account.json", {"user": "alice", "password": "pw"})
        _write_json(state / "cookies.json", {"bduss": "x"})
        _write_json(state / "credentials.json", {"secret_key": "x"})
        _write(state / "id_rsa", "PRIVATE KEY")
        _write(state / "app.log", "token=abc")
    if extra:
        _write(state / "notes.txt", "hello backup")
        _write(state / "image.png", b"\x89PNG\r\n\x1a\nfake")
        _write(state / "tianyi" / "blob.bin", b"\x00\x01\x02")
    return state


def _export(state, tmp_path, **kwargs):
    """导出并返回（bundle 路径, plan, inspect 结果）。"""
    plan = bm.build_export_plan(state, **kwargs)
    bundle = tmp_path / "bundle.zip"
    created = bm.create_bundle(state, bundle, plan)
    return str(bundle), plan, created


def _zip_entries(path):
    with zipfile.ZipFile(path) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _manifest(path):
    with zipfile.ZipFile(path) as archive:
        return json.loads(archive.read("manifest.json").decode("utf-8"))


def _rewrite_zip(src, dst, *, replace=None, add=None, drop=None):
    """复制 zip 并替换/新增/删除指定条目，用于构造坏包。"""
    replace = replace or {}
    add = add or {}
    drop = set(drop or ())
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if info.filename in drop:
                continue
            data = replace.get(info.filename, zin.read(info))
            if isinstance(data, str):
                data = data.encode("utf-8")
            zout.writestr(info, data)
        for name, data in add.items():
            if isinstance(data, str):
                data = data.encode("utf-8")
            zout.writestr(name, data)
    return str(dst)


def _tamper_payload(src, dst, *, target="state/library_prefs.json"):
    """保持大小不变地篡改某个 payload（manifest 不更新，用于测试 sha 校验）。"""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename == target and data:
                data = bytes([data[0] ^ 0xFF]) + data[1:]
            zout.writestr(info, data)
    return str(dst)


def _empty_manifest(**overrides):
    manifest = {
        "format": bm.BUNDLE_FORMAT,
        "bundle_version": bm.MANIFEST_VERSION,
        "created_at": 1700000000,
        "file_count": 0,
        "total_bytes": 0,
        "entries": [],
    }
    manifest.update(overrides)
    return manifest


def _craft_zip(path, entries, manifest=None):
    """手工构造 zip，entries 为 {name: bytes}。"""
    with zipfile.ZipFile(path, "w") as archive:
        if manifest is not None:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, data in entries.items():
            archive.writestr(name, data)
    return str(path)


# ---------------------------------------------------------------------------
# build_export_plan
# ---------------------------------------------------------------------------


def test_build_export_plan_lists_known_files_and_sizes(tmp_path):
    state = _make_state(tmp_path)
    plan = bm.build_export_plan(state)

    rels = [item["rel_path"] for item in plan["files"]]
    assert "library_prefs.json" in rels
    assert "game_profiles.json" in rels
    assert "tianyi/state.json" in rels
    assert "notes.txt" in rels  # 额外的小文本状态文件也带上
    assert plan["file_count"] == len(plan["files"])
    assert plan["total_bytes"] == sum(item["size"] for item in plan["files"])
    assert plan["total_bytes"] == sum(item["export_size"] for item in plan["files"])
    categories = {item["category"] for item in plan["files"]}
    assert {"library", "profiles", "settings"} <= categories
    # 每个计划条目都能 JSON 化（不夹带原始字节）
    json.dumps(plan, ensure_ascii=False)


def test_build_export_plan_excludes_sensitive_files(tmp_path):
    state = _make_state(tmp_path)
    plan = bm.build_export_plan(state)
    rels = {item["rel_path"] for item in plan["files"]}

    for name in (".env", "token.txt", "account.json", "cookies.json", "credentials.json", "id_rsa", "app.log"):
        assert name not in rels
        assert any(item["rel_path"] == name for item in plan["excluded"])
    assert any(item["category"] == "sensitive" for item in plan["excluded"])
    assert any("敏感" in message for message in plan["warnings"])


def test_build_export_plan_redacts_state_json_and_reports_hints(tmp_path):
    state = _make_state(tmp_path)
    plan = bm.build_export_plan(state)

    redacted_paths = {item["json_path"] for item in plan["redactions"]}
    assert "login" in redacted_paths
    assert "baidu_login" in redacted_paths
    assert "baidu_openapi" in redacted_paths
    assert any("凭据" in message for message in plan["warnings"])

    hints = {item["json_path"]: item["path"] for item in plan["path_hints"]}
    assert hints["settings.download_dir"] == OLD_DIR
    assert hints["installed_games[0].install_path"] == f"{OLD_INSTALL}/Game One"

    dumped = json.dumps(plan, ensure_ascii=False)
    for secret in (SECRET_COOKIE, SECRET_BAIDU_COOKIE, SECRET_TOKEN, SECRET_KEY):
        assert secret not in dumped
    assert "RANDSK_SECRET_VALUE" not in dumped


def test_build_export_plan_does_not_follow_symlinks(tmp_path):
    state = _make_state(tmp_path)
    outside = _write_json(tmp_path / "outside.json", {"secret": "outside-data"})
    os.symlink(str(outside), str(state / "link.json"))
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    _write_json(outside_dir / "nested.json", {"secret": "nested"})
    os.symlink(str(outside_dir), str(state / "linkdir"))

    plan = bm.build_export_plan(state)
    rels = {item["rel_path"] for item in plan["files"]}
    assert "link.json" not in rels
    assert "linkdir" not in rels
    outside_rels = [rel for rel in rels if rel.startswith(("link", "outside", "nested"))]
    assert outside_rels == []
    excluded = {item["rel_path"] for item in plan["excluded"]}
    assert {"link.json", "linkdir"} <= excluded


def test_build_export_plan_excludes_rebuildable_and_binary(tmp_path):
    state = _make_state(tmp_path)
    plan = bm.build_export_plan(state)
    rels = {item["rel_path"] for item in plan["files"]}
    rebuild_rels = {item["rel_path"] for item in plan["rebuild"]}

    assert "tianyi/catalog.csv" not in rels
    assert "community.json" not in rels
    assert "image.png" not in rels
    assert "tianyi/blob.bin" not in rels
    assert {"tianyi/catalog.csv", "community.json"} <= rebuild_rels


def test_build_export_plan_cover_cache_optional(tmp_path):
    state = _make_state(tmp_path)

    default_plan = bm.build_export_plan(state)
    assert "tianyi/cover_cache.json" not in {
        item["rel_path"] for item in default_plan["files"]
    }
    assert "tianyi/cover_cache.json" in {item["rel_path"] for item in default_plan["rebuild"]}

    with_cover = bm.build_export_plan(state, include_covers=True)
    assert "tianyi/cover_cache.json" in {item["rel_path"] for item in with_cover["files"]}
    assert with_cover["include_covers"] is True


def test_build_export_plan_cloud_index_flag(tmp_path):
    state = _make_state(tmp_path)
    with_cloud = bm.build_export_plan(state)
    assert with_cloud["include_cloud_index"] is True
    assert with_cloud["cloud_index_included"] is True

    without_cloud = bm.build_export_plan(state, include_cloud_index=False)
    assert without_cloud["cloud_index_included"] is False
    assert any("云存档索引未包含" in message for message in without_cloud["warnings"])
    redacted = {item["json_path"] for item in without_cloud["redactions"]}
    assert "cloud_save_last_result" in redacted


def test_build_export_plan_rejects_invalid_state_dir(tmp_path):
    with pytest.raises(bm.BackupError):
        bm.build_export_plan(tmp_path / "missing")
    with pytest.raises(bm.BackupError):
        bm.build_export_plan("")
    _write(tmp_path / "plain.txt", "x")
    with pytest.raises(bm.BackupError):
        bm.build_export_plan(tmp_path / "plain.txt")


def test_build_export_plan_rejects_symlink_state_dir(tmp_path):
    real = _make_state(tmp_path)
    link = tmp_path / "state-link"
    os.symlink(str(real), str(link))
    with pytest.raises(bm.BackupError) as excinfo:
        bm.build_export_plan(link)
    assert excinfo.value.code == "unsafe_state_dir"


def test_build_export_plan_entry_and_size_limits(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    _write(state / "notes.txt", "x" * 4096)
    monkeypatch.setattr(bm, "MAX_ENTRY_BYTES", 1024)
    plan = bm.build_export_plan(state)
    excluded = {item["rel_path"]: item for item in plan["excluded"]}
    assert "notes.txt" in excluded
    assert excluded["notes.txt"]["category"] == "too_large"

    # 条目数超过上限时 create_bundle 拒绝生成（计划本身按正常上限生成）
    monkeypatch.undo()
    state2 = tmp_path / "state2"
    state2.mkdir()
    _write(state2 / "a.txt", "a")
    _write(state2 / "b.txt", "b")
    plan2 = bm.build_export_plan(state2)
    assert plan2["file_count"] == 2
    monkeypatch.setattr(bm, "MAX_ENTRIES", 1)
    with pytest.raises(bm.BackupError) as excinfo:
        bm.create_bundle(state2, tmp_path / "out.zip", plan2)
    assert excinfo.value.code == "too_many_entries"


def test_build_export_plan_detects_secret_content_in_extra_file(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    _write(state / "custom_config.json", json.dumps({"note": "BDUSS=leaked-cookie-value"}))
    plan = bm.build_export_plan(state)
    rels = {item["rel_path"] for item in plan["files"]}
    assert "custom_config.json" not in rels
    excluded = {item["rel_path"]: item for item in plan["excluded"]}
    assert excluded["custom_config.json"]["category"] == "sensitive"


# ---------------------------------------------------------------------------
# create_bundle
# ---------------------------------------------------------------------------


def test_create_bundle_writes_manifest_and_payload(tmp_path):
    state = _make_state(tmp_path)
    bundle, plan, created = _export(state, tmp_path)

    names = list(zipfile.ZipFile(bundle).namelist())
    assert names[0] == "manifest.json"
    manifest = _manifest(bundle)
    assert manifest["format"] == bm.BUNDLE_FORMAT
    assert manifest["bundle_version"] == bm.MANIFEST_VERSION
    assert manifest["created_at"] > 0
    assert manifest["created_at_text"].endswith("Z")
    assert manifest["file_count"] == len(manifest["entries"])
    assert manifest["total_bytes"] == sum(item["size"] for item in manifest["entries"])
    assert created["ok"] is True
    assert created["file_count"] == plan["file_count"]

    payload_names = {name for name in names if name != "manifest.json"}
    assert payload_names == {f"state/{entry['rel_path']}" for entry in manifest["entries"]}
    assert all(name.startswith("state/") for name in payload_names)
    assert manifest["total_bytes"] == created["total_bytes"] == plan["total_bytes"]
    json.dumps(created, ensure_ascii=False)  # 返回值可直接 JSON 化


def test_create_bundle_manifest_has_source_without_device_id_plaintext(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path)
    manifest = _manifest(bundle)
    source = manifest["source"]
    assert source["state_dir_name"] == "state"
    assert source["device_id_included"] is False
    assert "device_id" not in source
    assert len(source.get("device_id_hash", "")) == 16
    dumped = json.dumps(manifest, ensure_ascii=False)
    assert DEVICE_ID not in dumped
    assert str(state) not in dumped  # manifest 不写本机绝对状态目录


def test_create_bundle_is_read_only_and_private(tmp_path):
    state = _make_state(tmp_path)
    before = {
        path.relative_to(state).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in state.rglob("*")
        if path.is_file()
    }
    bundle, _plan, _created = _export(state, tmp_path)
    after = {
        path.relative_to(state).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in state.rglob("*")
        if path.is_file()
    }
    assert before == after, "导出过程不得修改源文件"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(bundle).st_mode) == 0o600


def test_create_bundle_rejects_stale_plan(tmp_path):
    state = _make_state(tmp_path)
    plan = bm.build_export_plan(state)
    _write_json(state / "library_prefs.json", {"version": 1, "games": {"changed": {}}})
    with pytest.raises(bm.BackupError) as excinfo:
        bm.create_bundle(state, tmp_path / "stale.zip", plan)
    assert excinfo.value.code == "source_changed"
    assert not (tmp_path / "stale.zip").exists()


def test_create_bundle_rejects_crafted_plan(tmp_path):
    state = _make_state(tmp_path)
    crafted = {
        "ok": True,
        "format": bm.BUNDLE_FORMAT,
        "state_dir": str(state),
        "include_cloud_index": True,
        "include_covers": False,
        "files": [
            {
                "rel_path": "token.txt",
                "source": str(state / "token.txt"),
                "category": "extra",
                "mode": "copy",
                "size": 0,
                "sha256": "",
            }
        ],
    }
    with pytest.raises(bm.BackupError) as excinfo:
        bm.create_bundle(state, tmp_path / "evil.zip", crafted)
    assert excinfo.value.code == "invalid_plan"

    crafted["files"][0]["rel_path"] = "../outside.json"
    with pytest.raises(bm.BackupError):
        bm.create_bundle(state, tmp_path / "evil2.zip", crafted)


def test_create_bundle_rejects_output_inside_state_dir(tmp_path):
    state = _make_state(tmp_path)
    with pytest.raises(bm.BackupError) as excinfo:
        bm.create_bundle(state, state / "bundle.zip")
    assert excinfo.value.code == "invalid_output"


def test_create_bundle_failure_keeps_existing_output(tmp_path):
    state = _make_state(tmp_path)
    output = tmp_path / "existing.zip"
    output.write_bytes(b"old-bundle-content")
    plan = bm.build_export_plan(state)
    _write_json(state / "library_prefs.json", {"version": 1, "games": {}})
    with pytest.raises(bm.BackupError):
        bm.create_bundle(state, output, plan)
    assert output.read_bytes() == b"old-bundle-content"
    leftovers = [name for name in os.listdir(tmp_path) if name.startswith(".freedeckcy-")]
    assert leftovers == []


def test_create_bundle_without_plan_uses_defaults(tmp_path):
    state = _make_state(tmp_path)
    result = bm.create_bundle(state, tmp_path / "default.zip")
    assert result["include_cloud_index"] is True
    assert result["include_covers"] is False
    assert result["file_count"] >= 3


# ---------------------------------------------------------------------------
# inspect_bundle
# ---------------------------------------------------------------------------


def test_inspect_bundle_summary(tmp_path):
    state = _make_state(tmp_path)
    bundle, plan, _created = _export(state, tmp_path)
    info = bm.inspect_bundle(bundle)

    assert info["ok"] is True
    assert info["format"] == bm.BUNDLE_FORMAT
    assert info["bundle_version"] == bm.MANIFEST_VERSION
    assert info["created_at"] > 0
    assert info["file_count"] == plan["file_count"]
    assert len(info["files"]) == info["file_count"]
    assert info["total_bytes"] == sum(item["size"] for item in info["files"])
    assert info["zip_path"] == bundle
    assert {"library", "profiles", "settings"} <= set(info["categories"])
    assert info["manifest"]["format"] == bm.BUNDLE_FORMAT
    assert "entries" in info["manifest"]


def test_inspect_bundle_rejects_path_traversal_entry(tmp_path):
    bad = _craft_zip(
        tmp_path / "traversal.zip",
        {"state/../evil.txt": "x"},
        manifest=_empty_manifest(entries=[], file_count=0),
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "unsafe_zip_entry"


def test_inspect_bundle_rejects_absolute_entry(tmp_path):
    bad = _craft_zip(tmp_path / "abs.zip", {"/etc/passwd": "x"}, manifest=_empty_manifest())
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "unsafe_zip_entry"


def test_inspect_bundle_rejects_backslash_traversal(tmp_path):
    bad = _craft_zip(
        tmp_path / "backslash.zip", {"state\\..\\evil.txt": "x"}, manifest=_empty_manifest()
    )
    with pytest.raises(bm.BackupError):
        bm.inspect_bundle(bad)


def test_inspect_bundle_rejects_symlink_entry(tmp_path):
    bad = str(tmp_path / "symlink.zip")
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", json.dumps(_empty_manifest()))
        info = zipfile.ZipInfo("state/link.json")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "zip_symlink"


def test_inspect_bundle_rejects_missing_manifest(tmp_path):
    bad = _craft_zip(tmp_path / "nomanifest.zip", {"state/a.json": "{}"})
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "manifest_missing"


def test_inspect_bundle_rejects_invalid_manifest(tmp_path):
    bundle, _plan, _created = _export(_make_state(tmp_path), tmp_path / "src")

    broken_json = _rewrite_zip(
        bundle, tmp_path / "bad-json.zip", replace={"manifest.json": b"not json"}
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(broken_json)
    assert excinfo.value.code == "manifest_invalid"

    manifest = _manifest(bundle)
    manifest["format"] = "other-format"
    wrong_format = _rewrite_zip(
        bundle, tmp_path / "wrong-format.zip", replace={"manifest.json": json.dumps(manifest)}
    )
    with pytest.raises(bm.BackupError):
        bm.inspect_bundle(wrong_format)

    manifest = _manifest(bundle)
    manifest["bundle_version"] = bm.MANIFEST_VERSION + 1
    too_new = _rewrite_zip(
        bundle, tmp_path / "too-new.zip", replace={"manifest.json": json.dumps(manifest)}
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(too_new)
    assert excinfo.value.code == "version_unsupported"


def test_inspect_bundle_rejects_manifest_mismatch(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")

    # 清单记录了 zip 里不存在的文件
    manifest = _manifest(bundle)
    manifest["entries"].append(
        {
            "path": "state/ghost.json",
            "rel_path": "ghost.json",
            "category": "extra",
            "mode": "copy",
            "size": 2,
            "sha256": "",
        }
    )
    manifest["file_count"] = len(manifest["entries"])
    manifest["total_bytes"] += 2
    missing = _rewrite_zip(
        bundle, tmp_path / "missing-entry.zip", replace={"manifest.json": json.dumps(manifest)}
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(missing)
    assert excinfo.value.code == "manifest_mismatch"

    # zip 里有清单未记录的文件
    extra = _rewrite_zip(
        bundle, tmp_path / "extra-entry.zip", add={"state/evil.json": b"{}"}
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(extra)
    assert excinfo.value.code == "manifest_mismatch"

    # 清单大小与 zip 内容大小不一致
    manifest = _manifest(bundle)
    victim = next(
        item for item in manifest["entries"] if item["rel_path"] == "library_prefs.json"
    )
    victim["size"] = victim["size"] + 1
    manifest["total_bytes"] += 1
    wrong_size = _rewrite_zip(
        bundle, tmp_path / "wrong-size.zip", replace={"manifest.json": json.dumps(manifest)}
    )
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(wrong_size)
    assert excinfo.value.code == "manifest_mismatch"


def test_inspect_bundle_rejects_bad_zip(tmp_path):
    not_zip = _write(tmp_path / "not.zip", "this is not a zip")
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(not_zip)
    assert excinfo.value.code == "invalid_bundle"

    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(tmp_path / "missing.zip")
    assert excinfo.value.code == "bundle_not_found"


# ---------------------------------------------------------------------------
# build_restore_plan
# ---------------------------------------------------------------------------


def test_build_restore_plan_actions_and_counts(tmp_path):
    state = _make_state(tmp_path)
    bundle, plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)

    assert restore_plan["ok"] is True
    assert restore_plan["bundle_version"] == bm.MANIFEST_VERSION
    assert restore_plan["file_count"] == plan["file_count"]
    assert restore_plan["new_files"] == plan["file_count"]
    assert restore_plan["skipped_files"] == 0
    assert restore_plan["conflicts"] == []
    assert restore_plan["target_state_dir"].endswith("restored")
    assert all(action["action"] == "write" for action in restore_plan["actions"])


def test_build_restore_plan_conflicts_and_overwrite(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    _write(target / "library_prefs.json", '{"sentinel": true}')

    plan_skip = bm.build_restore_plan(bundle, target, overwrite=False)
    conflicts = {item["rel_path"]: item for item in plan_skip["conflicts"]}
    assert "library_prefs.json" in conflicts
    assert conflicts["library_prefs.json"]["resolution"] == "skip"
    assert plan_skip["skipped_files"] == 1
    action = next(
        item for item in plan_skip["actions"] if item["rel_path"] == "library_prefs.json"
    )
    assert action["action"] == "skip"

    plan_overwrite = bm.build_restore_plan(bundle, target, overwrite=True)
    conflicts = {item["rel_path"]: item for item in plan_overwrite["conflicts"]}
    assert conflicts["library_prefs.json"]["resolution"] == "overwrite"
    assert plan_overwrite["overwrite_files"] == 1


def test_build_restore_plan_path_mapping(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(
        bundle, target, path_map={OLD_DIR: "/mnt/sd/games", OLD_INSTALL: "/mnt/sd/installed"}
    )

    changes = {item["json_path"]: item for item in restore_plan["path_changes"]}
    assert changes["settings.download_dir"]["to"] == "/mnt/sd/games"
    assert changes["settings.install_dir"]["to"] == "/mnt/sd/installed"
    assert (
        changes["installed_games[0].install_path"]["to"]
        == "/mnt/sd/installed/Game One"
    )
    assert restore_plan["path_map"] == {
        OLD_DIR: "/mnt/sd/games",
        OLD_INSTALL: "/mnt/sd/installed",
    }
    assert restore_plan["unmapped_paths"] == []


def test_build_restore_plan_reports_unmapped_paths(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    restore_plan = bm.build_restore_plan(bundle, tmp_path / "restored")
    assert restore_plan["path_changes"] == []
    assert restore_plan["unmapped_paths"]
    assert any("未映射" in message for message in restore_plan["warnings"])


def test_build_restore_plan_rebuild_required(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    restore_plan = bm.build_restore_plan(bundle, tmp_path / "restored")
    rebuild_rels = {item["rel_path"] for item in restore_plan["rebuild"]}
    assert {"tianyi/cover_cache.json", "community.json", "tianyi/catalog.csv"} <= rebuild_rels
    assert all(item["path"].startswith(restore_plan["target_state_dir"]) for item in restore_plan["rebuild"])


def test_build_restore_plan_invalid_path_map(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    with pytest.raises(bm.BackupError) as excinfo:
        bm.build_restore_plan(bundle, tmp_path / "restored", path_map={"old": "/new"})
    assert excinfo.value.code == "invalid_path_map"
    with pytest.raises(bm.BackupError):
        bm.build_restore_plan(bundle, tmp_path / "restored", path_map={"": "/new"})
    with pytest.raises(bm.BackupError):
        bm.build_restore_plan(bundle, tmp_path / "restored", path_map=[("a", "/b")])


def test_build_restore_plan_rejects_target_symlink(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    real_target = tmp_path / "real"
    real_target.mkdir()
    link = tmp_path / "target-link"
    os.symlink(str(real_target), str(link))
    with pytest.raises(bm.BackupError) as excinfo:
        bm.build_restore_plan(bundle, link)
    assert excinfo.value.code == "unsafe_target"


def test_build_restore_plan_accepts_inspect_result(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, created = _export(state, tmp_path / "src")
    restore_plan = bm.build_restore_plan(created, tmp_path / "restored")
    assert restore_plan["bundle_path"] == bundle
    assert restore_plan["file_count"] == created["file_count"]


def test_build_restore_plan_marks_target_file_symlink_as_reject(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    target.mkdir()
    outside = _write(tmp_path / "outside-prefs.json", "outside")
    os.symlink(str(outside), str(target / "library_prefs.json"))

    restore_plan = bm.build_restore_plan(bundle, target)
    rejects = {item["rel_path"] for item in restore_plan["conflicts"] if item["resolution"] == "reject"}
    assert "library_prefs.json" in rejects
    assert restore_plan["supported"] is False
    with pytest.raises(bm.BackupError) as excinfo:
        bm.restore_bundle(bundle, target, restore_plan)
    assert excinfo.value.code == "unsafe_target"
    assert outside.read_text(encoding="utf-8") == "outside"


# ---------------------------------------------------------------------------
# restore_bundle
# ---------------------------------------------------------------------------


def test_restore_dry_run_makes_no_changes(tmp_path):
    state = _make_state(tmp_path)
    bundle, plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target, path_map={OLD_DIR: "/new/games"})

    result = bm.restore_bundle(bundle, target, restore_plan, dry_run=True)
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["restored_files"] == 0
    assert result["would_restore_files"] == plan["file_count"]
    assert any(action["action"] == "write" for action in result["actions"])
    assert not target.exists(), "dry_run 不得创建目标目录/文件"


def test_restore_bundle_writes_files_and_remaps_paths(tmp_path):
    state = _make_state(tmp_path)
    bundle, plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(
        bundle, target, path_map={OLD_DIR: "/mnt/sd/games", OLD_INSTALL: "/mnt/sd/installed"}
    )

    result = bm.restore_bundle(bundle, target, restore_plan)
    assert result["ok"] is True
    assert result["dry_run"] is False
    assert result["restored_files"] == plan["file_count"]
    assert result["created_files"] == plan["file_count"]
    assert result["skipped_files"] == 0

    # 原样复制
    source_prefs = json.loads((state / "library_prefs.json").read_text(encoding="utf-8"))
    restored_prefs = json.loads((target / "library_prefs.json").read_text(encoding="utf-8"))
    assert restored_prefs == source_prefs
    assert (target / "notes.txt").read_text(encoding="utf-8") == "hello backup"

    # 路径重映射
    restored_state = json.loads((target / "tianyi" / "state.json").read_text(encoding="utf-8"))
    assert restored_state["settings"]["download_dir"] == "/mnt/sd/games"
    assert restored_state["settings"]["install_dir"] == "/mnt/sd/installed"
    assert restored_state["tasks"][0]["local_path"] == "/mnt/sd/games/game.zip"
    assert (
        restored_state["installed_games"][0]["install_path"]
        == "/mnt/sd/installed/Game One"
    )
    assert (
        restored_state["cloud_save_last_result"]["games"][0]["path"]
        == "/mnt/sd/installed/Game One/save"
    )
    assert result["path_changes"]


def test_restore_state_json_contains_no_credentials(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    bm.restore_bundle(bundle, target, restore_plan)

    restored_text = (target / "tianyi" / "state.json").read_text(encoding="utf-8")
    for secret in (
        SECRET_COOKIE,
        SECRET_BAIDU_COOKIE,
        SECRET_TOKEN,
        SECRET_KEY,
        "APP_KEY_VALUE",
        "RANDSK_SECRET_VALUE",
    ):
        assert secret not in restored_text
    restored = json.loads(restored_text)
    assert "login" not in restored
    assert "baidu_login" not in restored
    assert "baidu_openapi" not in restored
    assert restored["settings"]["community_nickname"] == "nick"
    assert restored["cloud_save_fingerprints"] == {"g1": "fingerprint-one"}


def test_restore_skips_existing_without_overwrite(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    _write(target / "library_prefs.json", '{"sentinel": true}')
    restore_plan = bm.build_restore_plan(bundle, target, overwrite=False)

    result = bm.restore_bundle(bundle, target, restore_plan)
    assert result["skipped_files"] == 1
    assert (target / "library_prefs.json").read_text(encoding="utf-8") == '{"sentinel": true}'
    assert (target / "game_profiles.json").exists()


def test_restore_overwrites_when_requested(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    _write(target / "library_prefs.json", '{"sentinel": true}')
    restore_plan = bm.build_restore_plan(bundle, target, overwrite=True)

    result = bm.restore_bundle(bundle, target, restore_plan)
    assert result["overwritten_files"] == 1
    restored = json.loads((target / "library_prefs.json").read_text(encoding="utf-8"))
    assert restored["games"]["g1"]["favorite"] is True


def test_restore_rejects_tampered_payload(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    tampered = _tamper_payload(bundle, tmp_path / "tampered.zip")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(tampered, target)
    with pytest.raises(bm.BackupError) as excinfo:
        bm.restore_bundle(tampered, target, restore_plan)
    assert excinfo.value.code == "hash_mismatch"
    assert not target.exists(), "校验失败不得写入任何文件"


def test_restore_rejects_path_traversal_bundle(tmp_path):
    bad = _craft_zip(
        tmp_path / "traversal.zip",
        {"state/../evil.txt": "x"},
        manifest=_empty_manifest(),
    )
    target = tmp_path / "restored"
    with pytest.raises(bm.BackupError):
        bm.restore_bundle(bad, target, {"ok": True, "actions": []})
    assert not target.exists()


def test_restore_rejects_plan_target_mismatch(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    restore_plan = bm.build_restore_plan(bundle, tmp_path / "target-a")
    with pytest.raises(bm.BackupError) as excinfo:
        bm.restore_bundle(bundle, tmp_path / "target-b", restore_plan)
    assert excinfo.value.code == "plan_mismatch"


def test_restore_rolls_back_on_failure(tmp_path):
    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("需要非 root 的 POSIX 权限模型")
    state = _make_state(tmp_path)
    bundle, plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    blocked = target / "tianyi"
    blocked.mkdir(parents=True)
    os.chmod(blocked, 0o500)
    try:
        restore_plan = bm.build_restore_plan(bundle, target)
        with pytest.raises(bm.BackupError) as excinfo:
            bm.restore_bundle(bundle, target, restore_plan)
        error = excinfo.value
        assert error.code == "restore_failed"
        assert error.detail.get("rollback", 0) >= 1
        # 已写入的文件必须被回滚删除
        assert not (target / "library_prefs.json").exists()
        assert not (target / "game_profiles.json").exists()
    finally:
        os.chmod(blocked, 0o700)


def test_restore_result_reports_rebuild_required(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    result = bm.restore_bundle(bundle, target, restore_plan)
    rebuild_rels = {item["rel_path"] for item in result["rebuild_required"]}
    assert "tianyi/catalog.csv" in rebuild_rels
    assert "community.json" in rebuild_rels


def test_restore_sets_private_permissions(tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX 权限模型")
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    bm.restore_bundle(bundle, target, restore_plan)

    assert stat.S_IMODE(os.stat(target / "game_profiles.json").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(target / "tianyi").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(target / "tianyi" / "state.json").st_mode) == 0o600


def test_restore_rejects_unsafe_plan_actions(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    # 计划里混入 ../ 动作必须被拒绝
    restore_plan["actions"][0] = dict(restore_plan["actions"][0], rel_path="../escape.json")
    with pytest.raises(bm.BackupError):
        bm.restore_bundle(bundle, target, restore_plan)
    assert not target.exists()


def test_create_bundle_creates_output_parent_dir(tmp_path):
    state = _make_state(tmp_path)
    output = tmp_path / "deep" / "nested" / "bundle.zip"
    created = bm.create_bundle(state, output)
    assert output.is_file()
    assert created["zip_path"] == str(output)
    assert created["file_count"] >= 3


def test_inspect_bundle_and_restore_empty_state_dir(tmp_path):
    state = tmp_path / "empty-state"
    state.mkdir()
    bundle = tmp_path / "empty.zip"
    created = bm.create_bundle(state, bundle)
    assert created["file_count"] == 0
    info = bm.inspect_bundle(bundle)
    assert info["file_count"] == 0
    assert info["total_bytes"] == 0
    assert info["warnings"]

    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    assert restore_plan["actions"] == []
    result = bm.restore_bundle(bundle, target, restore_plan)
    assert result["restored_files"] == 0


def test_build_restore_plan_accepts_pathlib_path_map(tmp_path):
    from pathlib import Path

    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    restore_plan = bm.build_restore_plan(
        bundle,
        tmp_path / "restored",
        path_map={Path(OLD_DIR): Path("/mnt/new/games")},
    )
    assert restore_plan["path_map"] == {OLD_DIR: "/mnt/new/games"}


def test_restore_without_cloud_index_omits_cloud_keys(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src", include_cloud_index=False)
    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(bundle, target)
    bm.restore_bundle(bundle, target, restore_plan)
    restored = json.loads((target / "tianyi" / "state.json").read_text(encoding="utf-8"))
    assert "cloud_save_last_result" not in restored
    assert "cloud_save_fingerprints" not in restored
    assert restored["settings"]["community_nickname"] == "nick"


def test_build_restore_plan_rejects_non_directory_occupation(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "restored"
    # target/tianyi 被普通文件占用，导致 state.json 无法恢复
    _write(target / "tianyi", "occupied")
    restore_plan = bm.build_restore_plan(bundle, target)
    rejects = {item["rel_path"] for item in restore_plan["conflicts"] if item["resolution"] == "reject"}
    assert "tianyi/state.json" in rejects
    with pytest.raises(bm.BackupError) as excinfo:
        bm.restore_bundle(bundle, target, restore_plan)
    assert excinfo.value.code == "unsafe_target"
    assert (target / "tianyi").read_text(encoding="utf-8") == "occupied"
    assert not (target / "library_prefs.json").exists()


def test_inspect_accepts_minimal_manifest_and_root_layout(tmp_path):
    """兼容手写/极简包：manifest 只有 version，文件直接放 zip 根目录。"""
    minimal = tmp_path / "minimal.zip"
    with zipfile.ZipFile(minimal, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"version": 1}))
        archive.writestr("library_prefs.json", json.dumps({"version": 1, "games": {}}))
        archive.writestr(
            "tianyi/state.json", json.dumps({"settings": {"download_dir": OLD_DIR}})
        )
    info = bm.inspect_bundle(minimal)
    assert info["bundle_version"] == 1
    assert {item["rel_path"] for item in info["files"]} == {
        "library_prefs.json",
        "tianyi/state.json",
    }
    assert info["warnings"]

    target = tmp_path / "restored"
    restore_plan = bm.build_restore_plan(
        minimal, target, path_map={OLD_DIR: "/mnt/new/games"}
    )
    bm.restore_bundle(minimal, target, restore_plan)
    assert (target / "library_prefs.json").is_file()
    restored_state = json.loads((target / "tianyi" / "state.json").read_text(encoding="utf-8"))
    assert restored_state["settings"]["download_dir"] == "/mnt/new/games"


def test_inspect_bundle_rejects_oversized_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "MAX_ENTRY_BYTES", 1024)
    bad = tmp_path / "oversized.zip"
    payload = b"x" * 2048
    manifest = _empty_manifest(
        file_count=1,
        total_bytes=len(payload),
        entries=[
            {
                "path": "state/big.json",
                "rel_path": "big.json",
                "category": "extra",
                "mode": "copy",
                "size": len(payload),
                "sha256": "",
            }
        ],
    )
    _craft_zip(bad, {"state/big.json": payload}, manifest=manifest)
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "too_large"


def test_inspect_bundle_rejects_too_many_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(bm, "MAX_ENTRIES", 2)
    rels = ["a.json", "b.json", "c.json"]
    manifest = _empty_manifest(
        file_count=3,
        total_bytes=6,
        entries=[
            {
                "path": f"state/{rel}",
                "rel_path": rel,
                "category": "extra",
                "mode": "copy",
                "size": 2,
                "sha256": "",
            }
            for rel in rels
        ],
    )
    bad = tmp_path / "many.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for rel in rels:
            archive.writestr(f"state/{rel}", "{}")
    with pytest.raises(bm.BackupError) as excinfo:
        bm.inspect_bundle(bad)
    assert excinfo.value.code == "too_many_entries"


def test_restore_creates_nested_target_dirs(tmp_path):
    state = _make_state(tmp_path)
    bundle, _plan, _created = _export(state, tmp_path / "src")
    target = tmp_path / "nested" / "deep" / "state"
    restore_plan = bm.build_restore_plan(bundle, target)
    result = bm.restore_bundle(bundle, target, restore_plan)
    assert result["restored_files"] == restore_plan["file_count"]
    assert (target / "tianyi" / "state.json").is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o700
