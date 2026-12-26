"""安装域拆分契约（P0 阶段 2A）。

校验：
- InstallFlowMixin / InstallPostFlowMixin 进入 TianyiService MRO；
- 53 个安装方法可访问，主文件不再重复定义；
- 两个新文件各自方法数正确、互不重名、不反向 import；
- 常量归属与 re-export 值一致；模块对象保持同一份。
"""

from __future__ import annotations

import ast
from pathlib import Path

import asyncio
import config
import install_flow
import install_post_flow
from install_flow import (
    BATCH_INSTALL_MAX_GAMES,
    INSTALL_SPACE_ESTIMATE_FACTOR,
    InstallFlowMixin,
    POST_PROCESS_MAX_ATTEMPTS,
    PREFLIGHT_MIN_FREE_BYTES,
)
from install_post_flow import ARCHIVE_SUFFIXES, EXTRACT_FREE_SPACE_MARGIN, InstallPostFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

INSTALL_FLOW_METHODS = {
    "_resolve_record_app_id", "_can_remove_compatdata_dir", "preview_uninstall",
    "uninstall_installed_game", "_uninstall_installed_game_impl", "prepare_install",
    "start_install", "batch_install_games", "create_tasks_for_game", "_build_install_plan",
    "_compact_share_ctx", "_compact_baidu_share_ctx", "_plan_for_rpc",
    "_persist_quark_cookie_update", "_persist_xunlei_credential_updates",
    "_fetch_baidu_web_direct_url", "_fetch_baidu_direct_url", "_fetch_quark_direct_url",
    "_fetch_xunlei_direct_url",
    "_create_tasks_from_plan", "_recover_unfinished_install_tasks", "_install_group_members",
    "_group_install_lead", "_post_process_group_key", "_post_process_backoff_active",
    "_record_post_process_failure", "_clear_post_process_failure", "_give_up_post_process",
    "_maybe_schedule_group_post_process", "_schedule_post_process_task", "_run_post_process_task",
    "_preflight_probe_path", "preflight_install",
}
INSTALL_POST_METHODS = {
    "_install_lock_for", "_resolve_install_root", "_post_process_completed_task",
    "_cleanup_baidu_transfer_files", "_cleanup_quark_transfer_files",
    "_quarantine_stale_aria2_sidecars", "_wait_payload_settled",
    "_precheck_archive_payload", "_schedule_archive_repair", "_install_payload",
    "_compute_group_size_bytes", "_finalize_group_install", "_resolve_install_target_dir",
    "_auto_register_task_to_steam", "_auto_register_emulator_to_steam",
    "_derive_display_title_for_steam", "_find_declared_executable",
    "_resolve_installed_executable_path", "_find_path_by_leaf_name",
    "_find_first_executable_candidate", "_sanitize_path_segment", "_is_archive_file",
    "_safe_extract_tar", "_assert_staging_safe", "_extract_archive_to_dir",
    "_merge_extracted_content", "_merge_path", "_schedule_auto_steam_restart",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_install_mixins_in_mro() -> None:
    mro = TianyiService.__mro__
    assert InstallFlowMixin in mro
    assert InstallPostFlowMixin in mro


def test_install_methods_reachable() -> None:
    for name in INSTALL_FLOW_METHODS | INSTALL_POST_METHODS:
        assert hasattr(TianyiService, name), name


def test_method_ownership_and_no_duplicates() -> None:
    flow_methods = _defined_methods(PY_MODULES / "install_flow.py", "InstallFlowMixin")
    post_methods = _defined_methods(PY_MODULES / "install_post_flow.py", "InstallPostFlowMixin")
    assert flow_methods == INSTALL_FLOW_METHODS
    assert post_methods == INSTALL_POST_METHODS
    assert not (flow_methods & post_methods)
    main_methods = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main_methods & (flow_methods | post_methods))


def test_constants_and_reexports() -> None:
    assert install_flow.BATCH_INSTALL_MAX_GAMES == 20
    assert install_flow.PREFLIGHT_MIN_FREE_BYTES == 512 * 1024 * 1024
    assert install_flow.POST_PROCESS_MAX_ATTEMPTS == 5
    assert install_flow.INSTALL_SPACE_ESTIMATE_FACTOR == 1.5
    assert ".7z" in ARCHIVE_SUFFIXES and ".rar" in ARCHIVE_SUFFIXES and ".tar.xz" in ARCHIVE_SUFFIXES
    assert EXTRACT_FREE_SPACE_MARGIN == 1.05
    import tianyi_service
    assert tianyi_service.BATCH_INSTALL_MAX_GAMES == BATCH_INSTALL_MAX_GAMES
    assert tianyi_service.PREFLIGHT_MIN_FREE_BYTES == PREFLIGHT_MIN_FREE_BYTES
    assert tianyi_service.POST_PROCESS_MAX_ATTEMPTS == POST_PROCESS_MAX_ATTEMPTS


def test_module_identity_and_no_reverse_import() -> None:
    assert install_flow.config is config
    assert install_post_flow.asyncio is asyncio
    for name in ("install_flow.py", "install_post_flow.py"):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service"


def test_line_budgets() -> None:
    # 2026-12：夸克/迅雷扫码刷新凭据回写 + prepare 计划脱敏接线后放宽 install_flow 预算。
    assert len((PY_MODULES / "install_flow.py").read_text(encoding="utf-8").splitlines()) < 1700
    assert len((PY_MODULES / "install_post_flow.py").read_text(encoding="utf-8").splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 11300
