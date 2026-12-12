"""Mods 域拆分契约（阶段 1B）。

保证：
- 三个 mixin 都被 TianyiService 继承，关键方法/常量仍在；
- 新模块不反向 import tianyi_service（避免循环依赖）；
- 文件体量不超过 1500 行目标（tianyi_service 本身是后续阶段才达标）；
- 原 tianyi_service 不再定义 mods 方法（纯搬迁，不重复实现）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import mod_install_flow
import mod_profile_flow
import mods_flow
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"


def _defined_methods(module_path: Path, class_name: str) -> set[str]:
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_service_inherits_all_mod_mixins() -> None:
    """TianyiService 的 MRO 必须包含三个 Mods mixin 且顺序稳定。"""
    mro = TianyiService.__mro__
    assert mods_flow.ModsFlowMixin in mro
    assert mod_install_flow.ModInstallFlowMixin in mro
    assert mod_profile_flow.ModProfileFlowMixin in mro
    assert mro.index(mods_flow.ModsFlowMixin) < mro.index(mod_install_flow.ModInstallFlowMixin)
    assert mro.index(mod_install_flow.ModInstallFlowMixin) < mro.index(mod_profile_flow.ModProfileFlowMixin)


def test_key_methods_are_reachable_on_service() -> None:
    """main.py / 测试依赖的关键方法仍能从 TianyiService 访问。"""
    for name in (
        "list_game_mods",
        "install_game_mod",
        "install_game_mod_from_url",
        "get_game_mod_loader",
        "install_game_mod_loader",
        "uninstall_game_mod_loader",
        "get_game_mod_dependencies",
        "open_game_mod_folder",
        "set_game_mod_enabled",
        "set_game_mod_priority",
        "uninstall_game_mod",
        "list_game_mod_profiles",
        "export_game_mod_profile",
        "inspect_game_mod_profile_file",
        "plan_game_mod_profile_import",
        "apply_game_mod_profile_import",
    ):
        assert hasattr(TianyiService, name), name


def test_mod_constants_live_in_using_modules() -> None:
    """可被测试 monkeypatch 的常量必须在实际使用它的模块里。"""
    for name in (
        "MOD_ZIP_MAX_FILES",
        "MOD_ZIP_MAX_BYTES",
        "MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS",
        "MOD_METADATA_AUTOFILL_CONFIDENCE",
        "MOD_URL_MAX_DOWNLOAD_BYTES",
        "MOD_URL_DOWNLOAD_ALLOW_HTTP",
        "MOD_THUNDERSTORE_DOWNLOAD_TEMPLATE",
    ):
        assert hasattr(mods_flow, name), name
    assert hasattr(mod_install_flow, "MOD_EXECUTABLE_WARNING")
    assert mod_profile_flow.ModProfileFlowMixin.MOD_PROFILE_FILE_MAX_BYTES == 1024 * 1024


def test_new_modules_do_not_import_tianyi_service() -> None:
    """mixin 只能依赖 self 与叶子模块，不能反向 import 主模块。"""
    for name in (
        "mods_flow.py",
        "mod_install_flow.py",
        "mod_profile_flow.py",
        "mod_update_flow.py",
        "service_common.py",
    ):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names), name
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service", name


def test_file_size_budget() -> None:
    """四个 Mods mixin 与 service_common 都保持在 1500 行以内。"""
    for name in (
        "mods_flow.py",
        "mod_install_flow.py",
        "mod_profile_flow.py",
        "mod_update_flow.py",
        "service_common.py",
    ):
        lines = len((PY_MODULES / name).read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, (name, lines)


def test_methods_are_not_duplicated_in_main_file() -> None:
    """搬迁后 tianyi_service.py 不再定义 mods 方法，避免两份实现漂移。"""
    main_methods = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    moved = (
        _defined_methods(PY_MODULES / "mods_flow.py", "ModsFlowMixin")
        | _defined_methods(PY_MODULES / "mod_install_flow.py", "ModInstallFlowMixin")
        | _defined_methods(PY_MODULES / "mod_profile_flow.py", "ModProfileFlowMixin")
    )
    assert len(moved) == 91
    assert not (main_methods & moved)
    assert "rate_shared_game_profile" not in main_methods
    assert hasattr(TianyiService, "rate_shared_game_profile")
