from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "py_modules"))

import save_vault
import web_account_flow
from web_account_flow import WebAccountFlowMixin, web_save_game_id


class _Dummy(WebAccountFlowMixin):
    def __init__(self, root: str, base: str = ""):
        self.root = root
        self.base = base

    def _feature_state_root(self) -> str:
        return self.root

    def _save_vault_root(self) -> str:
        return os.path.join(self.root, "save_vault")

    def _find_installed_record(self, game_id: str = ""):
        class _Record:
            game_title = "Test Game"
            platform = "pc"
            install_path = self.base
            emulator = ""
            rom_path = ""
            game_id = "game-1"

        return _Record()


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
        import zipfile

        with zipfile.ZipFile(bundle["zip_path"]) as archive:
            assert "freedeckcy-save-vault.json" in archive.namelist()
            assert "save.dat" in archive.namelist()
        assert bundle["file_count"] == 1
    finally:
        import shutil

        shutil.rmtree(bundle["temp_dir"], ignore_errors=True)


def test_restore_save_zip_restores_and_backs_up(tmp_path) -> None:
    import zipfile

    base = tmp_path / "game"
    base.mkdir()
    (base / "save.dat").write_text("OLD", encoding="utf-8")
    zip_path = tmp_path / "save.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("freedeckcy-save-vault.json", json.dumps({"files": [{"path": "save.dat"}], "base": str(base)}))
        archive.writestr("save.dat", "NEW")
    svc = _Dummy(str(tmp_path), str(base))
    result = svc._restore_save_zip(str(zip_path), "game-1", str(base), str(tmp_path / "work"))
    assert result["ok"] is True
    assert result["restored"] == 1
    assert (base / "save.dat").read_text(encoding="utf-8") == "NEW"
    assert result["backups"]
    assert (base / "save.dat").read_text(encoding="utf-8") == "NEW"


def test_web_error_message_hides_non_sync_errors() -> None:
    assert web_account_flow.WebAccountFlowMixin._web_error_message(RuntimeError("boom")) == "boom"
