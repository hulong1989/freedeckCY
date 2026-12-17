"""Phase 4 拆分契约：Tasks / Installed / Playtime / Library。

校验四个 mixin 进入 MRO、方法归属/不重名、主文件不再重复定义、无反向 import。
"""

from __future__ import annotations

import ast
from pathlib import Path

import installed_flow
import library_flow
import playtime_flow
import tasks_flow
import tianyi_service
from installed_flow import InstalledFlowMixin
from library_flow import LibraryFlowMixin
from playtime_flow import PlaytimeFlowMixin
from tasks_flow import TasksFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

TASKS = {
    "_tasks_persist_signature", "_task_local_path", "_file_matches_expected_size",
    "_verify_downloaded_file", "_try_recover_task", "_quarantine_download_file",
    "_readd_task_download", "refresh_tasks", "_refresh_tasks_locked", "pause_task",
    "resume_task", "pause_all_tasks", "resume_all_tasks", "retry_all_failed_tasks",
    "apply_saved_download_speed_limit", "set_download_speed_limit", "remove_task",
    "retry_task", "_has_alternate_source", "diagnose_task", "_catalog_provider_key",
    "retry_task_with_fallback", "_find_task", "_cleanup_tasks",
}
INSTALLED = {
    "_build_installed_summary", "_find_installed_record", "_installed_record_to_view",
    "list_installed_games", "launch_installed_game", "verify_installed_game",
    "installed_health_report", "repair_installed_game", "reinstall_installed_game",
    "reinstall_installed_games", "_normalize_scan_title", "_find_scanned_executable",
    "scan_installed_games", "open_installed_folder",
    "check_installed_updates", "update_installed_game", "_schedule_installed_update_check",
    "_sync_installed_update_check",
}
PLAYTIME = {
    "_installed_record_session_key", "_derive_tianyi_launch_token", "_snapshot_record_playtime",
    "_resolve_installed_record_by_app_id", "_recover_playtime_sessions_from_store",
    "_finalize_active_playtime_sessions", "record_game_action", "get_library_game_time_stats",
    "_collect_playtime_session_events", "get_playtime_stats",
}
LIBRARY = {
    "_library_prefs_path", "get_library_prefs", "set_game_favorite", "set_game_hidden",
    "mark_game_played", "_recent_library_game_ids", "list_my_games",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_mixins_in_mro_and_methods_reachable() -> None:
    mro = TianyiService.__mro__
    for cls in (TasksFlowMixin, InstalledFlowMixin, PlaytimeFlowMixin, LibraryFlowMixin):
        assert cls in mro
    for name in TASKS | INSTALLED | PLAYTIME | LIBRARY:
        assert hasattr(TianyiService, name), name


def test_ownership_and_no_duplicates() -> None:
    files = [
        ("tasks_flow.py", "TasksFlowMixin", TASKS),
        ("installed_flow.py", "InstalledFlowMixin", INSTALLED),
        ("playtime_flow.py", "PlaytimeFlowMixin", PLAYTIME),
        ("library_flow.py", "LibraryFlowMixin", LIBRARY),
    ]
    moved = set()
    for filename, clsname, expected in files:
        actual = _defined_methods(PY_MODULES / filename, clsname)
        assert actual == expected, filename
        assert not (moved & actual)
        moved |= actual
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & moved)


def test_no_reverse_import_and_line_budgets() -> None:
    for name in ("tasks_flow.py", "installed_flow.py", "playtime_flow.py", "library_flow.py"):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service"
        assert len(source.splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 3200


def test_library_recent_limit_available() -> None:
    assert library_flow.LIBRARY_RECENT_LIMIT == 60
    assert playtime_flow.PLAYTIME_SESSION_MAX_SECONDS == 12 * 3600
    assert tasks_flow.TASK_RETENTION_SECONDS > 0
