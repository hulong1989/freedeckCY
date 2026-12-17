from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "py_modules"))

import save_vault
import web_account_flow
from web_account_flow import WebAccountFlowMixin, web_save_game_id


class _Dummy(WebAccountFlowMixin):
    def __init__(
        self,
        root: str,
        base: str = "",
        current_save_root: str = "",
        game_id: str = "game-1",
    ):
        self.root = root
        self.base = base
        self.current_save_root = current_save_root
        self.game_id = game_id

    def _feature_state_root(self) -> str:
        return self.root

    def _save_vault_root(self) -> str:
        return os.path.join(self.root, "save_vault")

    def _find_installed_record(self, game_id: str = ""):
        class _Record:
            game_title = "Test Game"
            platform = "pc"
            emulator = ""
            rom_path = ""

        record = _Record()
        record.game_id = self.game_id
        record.install_path = self.base
        return record

    async def _discover_save_source_paths(self, record):
        paths = [self.current_save_root] if self.current_save_root else []
        return paths, "test", {}


def _make_save_zip(
    path,
    *,
    game_id: str | None = "game-1",
    base: str = "",
    files: dict[str, bytes] | None = None,
    manifest_extra: dict | None = None,
    include_manifest: bool = True,
) -> str:
    entries = dict(files or {})
    manifest: dict = {
        "format": "freedeckCY-save-vault-v1",
        "base": base,
        "files": [{"path": rel, "size_bytes": len(data)} for rel, data in entries.items()],
    }
    if game_id is not None:
        manifest["game_id"] = game_id
    if manifest_extra:
        manifest.update(manifest_extra)
    with zipfile.ZipFile(path, "w") as archive:
        if include_manifest:
            archive.writestr("freedeckcy-save-vault.json", json.dumps(manifest))
        for rel, data in entries.items():
            archive.writestr(rel, data)
    return str(path)


def _current_root(tmp_path) -> str:
    root = tmp_path / "current-device" / "Game" / "Saves"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def test_web_save_game_id_is_stable_and_legal() -> None:
    assert web_save_game_id("steam-123") == "steam-123"
    mapped = web_save_game_id("中文/游戏 id")
    assert mapped.startswith("freedeck-")
    assert mapped == web_save_game_id("中文/游戏 id")
    assert len(mapped) <= 64
    assert all(ch.isalnum() or ch in "._-" for ch in mapped)


def test_web_account_state_roundtrip_and_clear(tmp_path) -> None:
    svc = _Dummy(str(tmp_path))
    assert svc._load_web_account()["token"] == ""
    svc._save_web_account("token-value", "alice")
    assert svc._load_web_account() == {"token": "token-value", "username": "alice"}
    assert os.path.isfile(svc._web_account_state_path())
    svc._clear_web_account_file()
    assert svc._load_web_account() == {"token": "", "username": ""}


def test_build_save_vault_zip_contains_manifest_and_files(tmp_path) -> None:
    root = tmp_path / "root"
    base = tmp_path / "game"
    root.mkdir()
    base.mkdir()
    (base / "save.dat").write_text("SAVE", encoding="utf-8")
    vault_root = root / "save_vault"
    vault_root.mkdir()
    save_vault.add_snapshot(
        str(vault_root),
        "game-1",
        [{"path": "save.dat", "size_bytes": 4, "sha256": ""}],
        manifest={"base": str(base), "record": {"game_id": "game-1", "platform": "pc"}},
    )
    snapshot = save_vault.list_snapshots(str(vault_root), "game-1")[0]
    svc = _Dummy(str(root), str(base))
    bundle = svc._build_save_vault_zip("game-1", str(snapshot["id"]))
    try:
        with zipfile.ZipFile(bundle["zip_path"]) as archive:
            assert "freedeckcy-save-vault.json" in archive.namelist()
            assert "save.dat" in archive.namelist()
        assert bundle["file_count"] == 1
    finally:
        shutil.rmtree(bundle["temp_dir"], ignore_errors=True)


def test_restore_save_zip_restores_and_backs_up(tmp_path) -> None:
    """显式 target_root 位于当前设备允许存档根时仍兼容；manifest.base 不被写回。"""
    base = tmp_path / "game"
    base.mkdir()
    (base / "save.dat").write_text("OLD", encoding="utf-8")
    old_base = tmp_path / "old-device" / "Game" / "Saves"
    zip_path = _make_save_zip(tmp_path / "save.zip", base=str(old_base), files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), str(base), current_save_root=str(base))
    result = svc._restore_save_zip(str(zip_path), "game-1", str(base), str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["restored"] == 1
    assert result["base"] == os.path.realpath(str(base))
    assert (base / "save.dat").read_text(encoding="utf-8") == "NEW"
    assert result["backups"]
    backup_text = open(result["backups"][0], encoding="utf-8").read()
    assert backup_text == "OLD"
    assert not old_base.exists()


def test_restore_cross_device_maps_manifest_base_to_current_device(tmp_path) -> None:
    """manifest.base 是源设备绝对路径时，按当前设备候选根映射而非写回源路径。"""
    current_root = _current_root(tmp_path)
    old_base = tmp_path / "old-device" / "Game" / "Saves"
    old_base.mkdir(parents=True)
    (old_base / "save.dat").write_text("OLD-DEVICE", encoding="utf-8")
    with open(os.path.join(current_root, "save.dat"), "w", encoding="utf-8") as fh:
        fh.write("OLD-CURRENT")
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        base=str(old_base),
        files={"save.dat": b"NEW", "slot/nested.dat": b"NESTED"},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    result = svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["base"] == os.path.realpath(current_root)
    assert result["restored"] == 2
    assert open(os.path.join(current_root, "save.dat"), encoding="utf-8").read() == "NEW"
    assert open(os.path.join(current_root, "slot", "nested.dat"), encoding="utf-8").read() == "NESTED"
    # 源设备路径保持原样，绝不被恢复覆盖。
    assert open(os.path.join(old_base, "save.dat"), encoding="utf-8").read() == "OLD-DEVICE"
    assert not os.path.exists(os.path.join(old_base, "slot"))


def test_restore_maps_deeper_manifest_base_under_current_candidate(tmp_path) -> None:
    """manifest.base 比当前候选根更深时，先对齐后缀再映射，避免写错层级。"""
    current_root = tmp_path / "current-device" / "Game"
    current_root.mkdir(parents=True)
    old_base = tmp_path / "old-device" / "Game" / "Saves"
    zip_path = _make_save_zip(tmp_path / "save.zip", base=str(old_base), files={"slot.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), current_save_root=str(current_root))
    result = svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert result["ok"] is True
    expected = current_root / "Saves" / "slot.dat"
    assert expected.read_text(encoding="utf-8") == "NEW"
    assert not (current_root / "slot.dat").exists()


def test_restore_malicious_base_rejected_when_no_current_mapping(tmp_path) -> None:
    """没有当前设备候选根时不能退回 manifest.base；恶意 base 必须被拒绝。"""
    evil_base = tmp_path / "evil-base"
    evil_base.mkdir()
    (evil_base / "save.dat").write_text("KEEP", encoding="utf-8")
    zip_path = _make_save_zip(tmp_path / "save.zip", base=str(evil_base), files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), base="", current_save_root="")
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "存档目录" in str(exc_info.value)
    assert (evil_base / "save.dat").read_text(encoding="utf-8") == "KEEP"
    assert not list(evil_base.glob("*.freedeckcy-bak-*"))


def test_restore_malicious_base_ignored_when_current_root_exists(tmp_path) -> None:
    """恶意 base 存在时也不会被当作目标，只会映射到当前设备候选根。"""
    current_root = _current_root(tmp_path)
    evil_base = tmp_path / "evil-base"
    evil_base.mkdir()
    (evil_base / "save.dat").write_text("KEEP", encoding="utf-8")
    zip_path = _make_save_zip(tmp_path / "save.zip", base=str(evil_base), files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    result = svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["base"] == os.path.realpath(current_root)
    assert open(os.path.join(current_root, "save.dat"), encoding="utf-8").read() == "NEW"
    assert (evil_base / "save.dat").read_text(encoding="utf-8") == "KEEP"


def test_restore_rejects_out_of_bounds_target_root(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    zip_path = _make_save_zip(tmp_path / "save.zip", base=str(outside), files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", str(outside), str(tmp_path / "work"))
    assert "target_root" in str(exc_info.value)
    assert not (outside / "save.dat").exists()
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "relative/path", str(tmp_path / "work"))
    assert "绝对路径" in str(exc_info.value)


def test_restore_rejects_symlink_target_root_escape(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link_inside = os.path.join(current_root, "escape")
    os.symlink(str(outside), link_inside, target_is_directory=True)
    zip_path = _make_save_zip(tmp_path / "save.zip", base="/old/device", files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", link_inside, str(tmp_path / "work"))
    assert "target_root" in str(exc_info.value)
    assert not (outside / "save.dat").exists()


def test_restore_explicit_target_root_inside_allowed_root(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    nested = os.path.join(current_root, "slot1")
    zip_path = _make_save_zip(tmp_path / "save.zip", base="/old/device", files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    result = svc._restore_save_zip(str(zip_path), "game-1", nested, str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["base"] == os.path.realpath(nested)
    assert open(os.path.join(nested, "save.dat"), encoding="utf-8").read() == "NEW"


def test_restore_uses_explicit_whitelist_when_discovery_empty(tmp_path) -> None:
    """测试/接线白名单可替代发现逻辑，但依然不能指向任意路径。"""
    current_root = _current_root(tmp_path)
    zip_path = _make_save_zip(tmp_path / "save.zip", base="/old/device", files={"save.dat": b"NEW"})
    svc = _Dummy(str(tmp_path), base="", current_save_root="")
    svc._web_save_restore_allowed_roots = [current_root]
    result = svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["base"] == os.path.realpath(current_root)
    assert open(os.path.join(current_root, "save.dat"), encoding="utf-8").read() == "NEW"
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValueError):
        svc._restore_save_zip(str(zip_path), "game-1", str(outside), str(tmp_path / "work-2"))


def test_restore_rejects_mismatched_manifest_game_id(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        game_id="other-game",
        base="/old/device/Game/Saves",
        files={"save.dat": b"NEW"},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "game_id" in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "save.dat"))

    missing_id = _make_save_zip(
        tmp_path / "missing-id.zip",
        game_id=None,
        base="/old/device/Game/Saves",
        files={"save.dat": b"NEW"},
    )
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(missing_id), "game-1", "", str(tmp_path / "work-2"))
    assert "缺少 game_id" in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "save.dat"))


def test_restore_accepts_stable_web_game_id_mapping(tmp_path) -> None:
    local_game_id = "中文/游戏 id"
    current_root = _current_root(tmp_path)
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        game_id=web_save_game_id(local_game_id),
        base="/old/device/Game/Saves",
        files={"save.dat": b"NEW"},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root, game_id=local_game_id)
    result = svc._restore_save_zip(str(zip_path), local_game_id, "", str(tmp_path / "work"))
    assert result["ok"] is True
    assert open(os.path.join(current_root, "save.dat"), encoding="utf-8").read() == "NEW"


def test_restore_rejects_zip_entry_limit(monkeypatch, tmp_path) -> None:
    current_root = _current_root(tmp_path)
    monkeypatch.setattr(web_account_flow, "MAX_SAVE_ZIP_ENTRIES", 3)
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        base="/old/device",
        files={"a.dat": b"A", "b.dat": b"B", "c.dat": b"C"},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "条目数" in str(exc_info.value)
    assert os.listdir(current_root) == []


def test_restore_rejects_single_file_size_limit(monkeypatch, tmp_path) -> None:
    current_root = _current_root(tmp_path)
    monkeypatch.setattr(web_account_flow, "MAX_SAVE_ZIP_SINGLE_FILE_BYTES", 512)
    zip_path = _make_save_zip(tmp_path / "save.zip", base="/old/device", files={"save.dat": b"X" * 1024})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "单个文件超过上限" in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "save.dat"))


def test_restore_rejects_total_uncompressed_size_limit(monkeypatch, tmp_path) -> None:
    current_root = _current_root(tmp_path)
    monkeypatch.setattr(web_account_flow, "MAX_SAVE_ZIP_TOTAL_BYTES", 600)
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        base="/old/device",
        files={"a.dat": b"A" * 300, "b.dat": b"B" * 300},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "总大小超过上限" in str(exc_info.value)
    assert os.listdir(current_root) == []


def test_restore_rejects_symlink_entry(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    zip_path = tmp_path / "symlink.zip"
    manifest = {"game_id": "game-1", "base": "/old/device", "files": [{"path": "link"}]}
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("freedeckcy-save-vault.json", json.dumps(manifest))
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "符号链接" in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "link"))


@pytest.mark.parametrize(
    ("bad_name", "expected"),
    [
        ("../evil.txt", "路径穿越"),
        ("/etc/passwd", "绝对路径"),
        ("C:\\Windows\\evil.dll", "盘符路径"),
    ],
)
def test_restore_rejects_zip_path_traversal_and_absolute_entries(tmp_path, bad_name, expected) -> None:
    current_root = _current_root(tmp_path)
    zip_path = _make_save_zip(tmp_path / "bad.zip", base="/old/device", files={"save.dat": b"NEW"})
    with zipfile.ZipFile(zip_path, "a") as archive:
        archive.writestr(bad_name, b"BAD")
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert expected in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "save.dat"))


def test_restore_rejects_manifest_path_traversal(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    zip_path = tmp_path / "manifest-traversal.zip"
    manifest = {"game_id": "game-1", "base": "/old/device", "files": [{"path": "../evil.txt"}]}
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("freedeckcy-save-vault.json", json.dumps(manifest))
        archive.writestr("evil.txt", b"BAD")
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "路径穿越" in str(exc_info.value)


def test_restore_rejects_missing_manifest_and_missing_listed_file(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    no_manifest = tmp_path / "no-manifest.zip"
    with zipfile.ZipFile(no_manifest, "w") as archive:
        archive.writestr("save.dat", b"NEW")
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(no_manifest), "game-1", "", str(tmp_path / "work-1"))
    assert "缺少存档清单" in str(exc_info.value)

    missing = tmp_path / "missing.zip"
    missing_manifest = {
        "format": "freedeckCY-save-vault-v1",
        "game_id": "game-1",
        "base": "/old/device",
        "files": [{"path": "save.dat", "size_bytes": 3}],
    }
    with zipfile.ZipFile(missing, "w") as archive:
        archive.writestr("freedeckcy-save-vault.json", json.dumps(missing_manifest))
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(missing), "game-1", "", str(tmp_path / "work-2"))
    assert "缺少清单列出的文件" in str(exc_info.value)
    assert not os.path.exists(os.path.join(current_root, "save.dat"))


def test_restore_rejects_parent_file_conflict_without_partial_writes(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    blocker = os.path.join(current_root, "sub")
    with open(blocker, "w", encoding="utf-8") as fh:
        fh.write("BLOCKER")
    zip_path = _make_save_zip(
        tmp_path / "save.zip",
        base="/old/device",
        files={"a.dat": b"A", "sub/save.dat": b"NEW"},
    )
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    with pytest.raises(ValueError) as exc_info:
        svc._restore_save_zip(str(zip_path), "game-1", "", str(tmp_path / "work"))
    assert "父路径已被文件占用" in str(exc_info.value)
    assert open(blocker, encoding="utf-8").read() == "BLOCKER"
    assert not os.path.exists(os.path.join(current_root, "a.dat"))


def test_restore_keeps_existing_backups_unique(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    target = os.path.join(current_root, "save.dat")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("ORIGINAL")
    svc = _Dummy(str(tmp_path), current_save_root=current_root)
    first = _make_save_zip(tmp_path / "first.zip", base="/old/device", files={"save.dat": b"FIRST"})
    r1 = svc._restore_save_zip(str(first), "game-1", "", str(tmp_path / "work-1"))
    second = _make_save_zip(tmp_path / "second.zip", base="/old/device", files={"save.dat": b"SECOND"})
    r2 = svc._restore_save_zip(str(second), "game-1", "", str(tmp_path / "work-2"))
    assert r1["restored"] == 1 and r2["restored"] == 1
    assert len(r1["backups"]) == 1 and len(r2["backups"]) == 1
    assert r1["backups"][0] != r2["backups"][0]
    assert open(r1["backups"][0], encoding="utf-8").read() == "ORIGINAL"
    assert open(r2["backups"][0], encoding="utf-8").read() == "FIRST"
    assert open(target, encoding="utf-8").read() == "SECOND"


def test_restore_web_save_vault_uses_async_discovery(tmp_path) -> None:
    current_root = _current_root(tmp_path)
    zip_path = _make_save_zip(tmp_path / "save.zip", base="/old/device", files={"save.dat": b"REMOTE"})
    svc = _Dummy(str(tmp_path), current_save_root=current_root)

    async def _fake_download(save_id: str = "", target_path: str = ""):
        shutil.copyfile(str(zip_path), target_path)
        return {"ok": True, "download": {"save_id": save_id}}

    svc.download_web_save_vault = _fake_download  # type: ignore[method-assign]
    result = asyncio.run(svc.restore_web_save_vault("game-1", "save-1"))
    assert result["ok"] is True
    assert result["base"] == os.path.realpath(current_root)
    assert open(os.path.join(current_root, "save.dat"), encoding="utf-8").read() == "REMOTE"


def test_web_error_message_hides_non_sync_errors() -> None:
    assert web_account_flow.WebAccountFlowMixin._web_error_message(RuntimeError("boom")) == "boom"
