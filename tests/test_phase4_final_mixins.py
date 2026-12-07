"""Phase 4 收尾拆分契约：LocalImport / Profiles / SaveVault。"""

from __future__ import annotations

import ast
from pathlib import Path

import library_flow
import local_import_flow
import profiles_flow
import save_vault_flow
import tianyi_service
from local_import_flow import LocalImportFlowMixin
from profiles_flow import ProfilesFlowMixin
from save_vault_flow import SaveVaultFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

LOCAL_IMPORT = {
    "_feature_bool", "_feature_timestamp", "_file_sha256", "_feature_state_root",
    "_save_vault_root", "_download_queue_state_path", "_default_backup_output_path",
    "_normalize_backup_output_path", "_normalize_scan_roots", "scan_local_games",
    "_normalize_local_import_item", "_coerce_local_import_items", "import_local_games",
    "_create_local_import_shortcut",
}
PROFILES = {
    "_game_profiles_path", "_catalog_entry_for_game", "_profile_game_meta", "_profile_view",
    "_load_game_profile", "_profile_restart_pending", "_profile_applied_state",
    "get_game_profile", "update_game_profile", "reset_game_profile", "_apply_game_profile",
    "_resolve_profile_proton_tool", "_build_profile_launch_options", "_apply_profile_to_pc",
    "_safe_profile_wrapper_path", "_apply_profile_to_emulator", "_profile_install_overrides",
    "_profile_install_proton_tool", "_profile_install_launch_options", "_profile_share_bool",
    "_profile_share_env_key_list", "_select_share_env", "_shared_profile_view",
    "profile_share_context", "share_game_profile", "list_shared_game_profiles",
    "apply_shared_game_profile", "report_shared_profile", "_shared_rating_average",
    "_shared_profile_tags", "rate_shared_game_profile",
}
SAVE_VAULT = {
    "_flatten_save_source_paths", "_build_save_vault_entries", "_discover_save_source_paths",
    "_append_save_vault_empty_snapshot", "_save_vault_snapshot_view", "create_save_vault_snapshot",
    "list_save_vault", "list_save_vault_snapshots", "delete_save_vault_snapshot",
    "_normalize_save_vault_allowed_roots", "build_save_vault_restore_plan", "export_backup",
    "inspect_backup", "build_backup_restore_plan", "restore_backup",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_mixins_in_mro_and_methods_reachable() -> None:
    mro = TianyiService.__mro__
    for cls in (LocalImportFlowMixin, ProfilesFlowMixin, SaveVaultFlowMixin):
        assert cls in mro
    for name in LOCAL_IMPORT | PROFILES | SAVE_VAULT:
        assert hasattr(TianyiService, name), name


def test_ownership_and_no_duplicates() -> None:
    moved = set()
    for filename, clsname, expected in (
        ("local_import_flow.py", "LocalImportFlowMixin", LOCAL_IMPORT),
        ("profiles_flow.py", "ProfilesFlowMixin", PROFILES),
        ("save_vault_flow.py", "SaveVaultFlowMixin", SAVE_VAULT),
    ):
        actual = _defined_methods(PY_MODULES / filename, clsname)
        assert actual == expected, filename
        assert not (moved & actual)
        moved |= actual
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & moved)


def test_class_constants_and_classmethod_contract() -> None:
    assert LocalImportFlowMixin.SAVE_VAULT_DIRNAME == "save_vault"
    assert LocalImportFlowMixin.DOWNLOAD_QUEUE_FILENAME == "download_queue.json"
    assert LocalImportFlowMixin.LOCAL_IMPORT_SUBDIR == "local_import"
    assert LocalImportFlowMixin.BACKUP_FILE_PREFIX == "freedeckcy-backup"
    assert library_flow.LIBRARY_RECENT_LIMIT == 60
    assert hasattr(tianyi_service, "CLOUD_SAVE_INSTALL_FALLBACK_DIRS")


def test_no_reverse_import_and_line_budget() -> None:
    for name in ("local_import_flow.py", "profiles_flow.py", "save_vault_flow.py"):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service"
        assert len(source.splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 1500
