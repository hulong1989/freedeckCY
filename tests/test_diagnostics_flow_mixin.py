"""Diagnostics / Storage 拆分契约（P0 阶段 1C）。

校验：
- DiagnosticsFlowMixin 进入 TianyiService MRO，16 个方法可达；
- 5 个 helper 在 service_common，且仍可从 tianyi_service 导入（tianyi_http 契约）；
- 主文件不再定义这些方法；新模块不反向 import tianyi_service；
- 诊断测试的 2 个模块级 patch 目标在新模块上存在。
"""

from __future__ import annotations

import ast
from pathlib import Path

import diagnostics_flow
import service_common
from diagnostics_flow import DiagnosticsFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

METHODS = {
    "_plugin_version",
    "get_diagnostics",
    "_runtime_version_check",
    "run_diagnostics",
    "export_diagnostics",
    "export_diagnostics_to_downloads",
    "_storage_cleanup_paths",
    "scan_storage_cleanup",
    "clean_storage_cleanup",
    "get_storage_options",
    "_empty_download_queue_stats",
    "_read_download_queue_snapshot",
    "get_download_queue_stats",
    "list_download_queue",
    "get_emulator_health",
    "get_emulator_repair_plan",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_diagnostics_mixin_in_mro() -> None:
    assert DiagnosticsFlowMixin in TianyiService.__mro__


def test_diagnostics_methods_reachable() -> None:
    for name in METHODS:
        assert hasattr(TianyiService, name), name


def test_helpers_are_shared_from_service_common() -> None:
    for name in ("_redact_text", "_runtime_arch_name", "_tail_text", "_task_to_view", "_write_private_file"):
        assert callable(getattr(service_common, name)), name
        # tianyi_http.py / main.py 仍从 tianyi_service 导入 _redact_text，必须保持 re-export。
        assert callable(getattr(__import__("tianyi_service"), name)), name


def test_patch_targets_bound_in_new_module() -> None:
    assert callable(diagnostics_flow._find_steam_root)
    assert callable(diagnostics_flow._tail_text)


def test_main_no_longer_defines_diagnostics_methods() -> None:
    main_methods = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main_methods & METHODS)
    # 阶段 4 才搬的 localimport helper 必须仍留在主类。
    assert "_download_queue_state_path" not in main_methods
    assert hasattr(TianyiService, "_download_queue_state_path")
    assert hasattr(TianyiService, "_feature_bool")


def test_no_reverse_import_and_line_budget() -> None:
    source = (PY_MODULES / "diagnostics_flow.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(alias.name != "tianyi_service" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tianyi_service"
    assert len(source.splitlines()) <= 1500
