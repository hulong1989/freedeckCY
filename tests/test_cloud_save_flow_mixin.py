"""云存档域拆分契约（P0 阶段 2B）。

校验三类 mixin 进入 MRO、方法集合可达、主文件不再重复定义、
常量归属/re-export 正确，且新模块不反向 import tianyi_service。
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import config
import cloud_path_flow
import cloud_save_flow
import cloud_save_restore_flow
from cloud_path_flow import CloudPathFlowMixin
from cloud_save_flow import CloudSaveFlowMixin
from cloud_save_restore_flow import CloudSaveRestoreFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

SAVE_METHODS = {
    "_new_cloud_save_state", "_copy_cloud_save_result", "_cloud_save_state_snapshot_locked",
    "_set_cloud_save_state", "_get_cloud_save_state_snapshot", "_cancel_cloud_save_task",
    "get_cloud_save_upload_status", "start_cloud_save_upload", "_maybe_schedule_launcher_repair",
    "_repair_emulator_launchers", "_poll_game_watch", "_maybe_auto_cloud_upload",
    "_cloud_save_fingerprint", "_archive_single_game_saves", "_cleanup_cloud_save_temp_paths",
    "_run_cloud_save_upload_task",
}
RESTORE_METHODS = {
    "_new_cloud_save_restore_state", "_copy_cloud_save_restore_result",
    "_cloud_save_restore_state_snapshot_locked", "_set_cloud_save_restore_state",
    "_get_cloud_save_restore_state_snapshot", "_clear_cloud_save_restore_plan",
    "get_cloud_save_restore_status", "list_cloud_save_restore_options",
    "mark_cloud_save_restore_failed", "list_cloud_save_restore_entries",
    "_plan_emulator_save_restore", "plan_cloud_save_restore", "apply_cloud_save_restore",
}
PATH_METHODS = {
    "_normalize_existing_dir", "_normalize_dir_path", "_dedupe_paths", "_extract_proton_relative_path",
    "_resolve_current_compat_user_dir", "_build_cloud_save_game_key", "_parse_cloud_save_version_timestamp",
    "_format_cloud_save_version_time", "_collect_cloud_restore_games", "_migrate_legacy_backup_roots",
    "_migrate_all_legacy_backups", "_prune_cloud_save_backups", "_normalize_cloud_restore_entries",
    "_extract_manifest_playtime_payload", "_merge_cloud_restore_playtime", "_build_cloud_save_match_tokens",
    "_dedupe_existing_paths", "_should_keep_cloud_save_dir", "_scan_cloud_save_paths",
    "_collect_cloud_save_paths_from_proton", "_collect_cloud_save_paths_from_install",
    "_collect_cloud_save_candidates", "_download_and_extract_cloud_restore_version",
    "_resolve_cloud_restore_target_candidates", "_build_restore_copy_plan", "_compute_common_working_dir",
    "_format_restore_rel_path", "_restore_path_stats", "_build_restore_conflict_detail",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_cloud_mixins_in_mro() -> None:
    mro = TianyiService.__mro__
    for cls in (CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin):
        assert cls in mro


def test_cloud_methods_reachable() -> None:
    for name in SAVE_METHODS | RESTORE_METHODS | PATH_METHODS:
        assert hasattr(TianyiService, name), name


def test_method_ownership_and_counts() -> None:
    save = _defined_methods(PY_MODULES / "cloud_save_flow.py", "CloudSaveFlowMixin")
    restore = _defined_methods(PY_MODULES / "cloud_save_restore_flow.py", "CloudSaveRestoreFlowMixin")
    path = _defined_methods(PY_MODULES / "cloud_path_flow.py", "CloudPathFlowMixin")
    assert save == SAVE_METHODS
    assert restore == RESTORE_METHODS
    assert path == PATH_METHODS
    assert not (save & restore) and not (save & path) and not (restore & path)
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & (SAVE_METHODS | RESTORE_METHODS | PATH_METHODS))


def test_constants_and_reexports() -> None:
    assert cloud_save_flow.CLOUD_SAVE_UPLOAD_ROOT == "freedeckCYCloudSaves"
    assert "uploading" in cloud_save_flow.CLOUD_SAVE_TASK_STAGES
    assert "ready" in cloud_save_restore_flow.CLOUD_SAVE_RESTORE_TASK_STAGES
    assert cloud_path_flow.CLOUD_SAVE_DATE_FORMAT == "%Y%m%d_%H%M%S"
    assert cloud_path_flow.CLOUD_SAVE_SCAN_MAX_DEPTH == 6
    assert cloud_path_flow.CLOUD_SAVE_SCAN_MAX_MATCHES == 32
    assert cloud_path_flow.CLOUD_SAVE_MAX_SOURCE_PATHS == 24
    assert cloud_path_flow.CLOUD_SAVE_RESTORE_CONFLICT_SAMPLES == 16
    assert cloud_path_flow.CLOUD_SAVE_RESTORE_CONFLICT_LIMIT == 200
    import tianyi_service
    assert tianyi_service.CLOUD_SAVE_DATE_FORMAT == cloud_path_flow.CLOUD_SAVE_DATE_FORMAT
    assert tianyi_service.CLOUD_SAVE_SCAN_MAX_DEPTH == cloud_path_flow.CLOUD_SAVE_SCAN_MAX_DEPTH
    assert tianyi_service.CLOUD_SAVE_INSTALL_FALLBACK_DIRS == cloud_path_flow.CLOUD_SAVE_INSTALL_FALLBACK_DIRS


def test_module_identity_and_no_reverse_import() -> None:
    assert cloud_save_flow.config is config
    assert cloud_save_restore_flow.config is config
    assert cloud_path_flow.asyncio is asyncio
    for name in ("cloud_save_flow.py", "cloud_save_restore_flow.py", "cloud_path_flow.py"):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service"


def test_line_budgets() -> None:
    for name in ("cloud_save_flow.py", "cloud_save_restore_flow.py", "cloud_path_flow.py"):
        assert len((PY_MODULES / name).read_text(encoding="utf-8").splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 8500
