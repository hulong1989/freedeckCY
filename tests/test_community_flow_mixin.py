"""Community 域拆分契约（阶段 1D）。

保证：
- `CommunityFlowMixin` 被 `TianyiService` 继承，20 个社区方法仍可访问；
- `COMMUNITY_BANNED_MESSAGE` 在两个模块都可 import（main.py 走 re-export）；
- `_is_within_dir` 已下沉到 service_common，并保持 tianyi_service 兼容导出；
- 新模块不反向 import tianyi_service（避免循环依赖）；
- 原 tianyi_service 不再定义社区方法与常量（纯搬迁，不重复实现）；
- `get_storage_options` 等非社区方法不归 Community mixin（v0.40.0 起归 Diagnostics）；
- `game_community` 别名仍在新模块模块级，保证测试 monkeypatch 目标可解析。
"""

from __future__ import annotations

import ast
from pathlib import Path

import community_flow
import main
import service_common
import tianyi_service
from tianyi_service import COMMUNITY_BANNED_MESSAGE, TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

# 1D 搬迁清单：7 个社区 helper + 13 个 payload/公开社区方法。
MOVED_METHODS = (
    "_community_store_path",
    "_community_base_url",
    "_community_nickname",
    "_community_author",
    "_community_request_context",
    "_community_safe_int",
    "_community_comment_view",
    "_community_payload_view",
    "_community_server_payload",
    "_community_local_payload",
    "_community_pending_count",
    "_community_remove_pending_entry",
    "_flush_community_pending",
    "_community_local_result",
    "get_game_community",
    "react_game_community",
    "add_game_comment",
    "like_game_comment",
    "report_game_comment",
    "delete_game_comment",
)

# 方法体引用的 game_community 函数别名（测试 patch 目标落在新模块）。
GAME_COMMUNITY_ALIASES = (
    "_community_add_comment",
    "_community_delete_comment",
    "_community_get_device_id",
    "_community_get_game",
    "_community_get_pending_count",
    "_community_list_pending",
    "_community_mark_comment_synced",
    "_community_mark_reaction_synced",
    "_community_react_game",
    "_community_remove_pending",
)


def _defined_methods(module_path: Path, class_name: str) -> set[str]:
    """用 AST 取模块内指定类定义的方法名（不含继承来的）。"""
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_service_inherits_community_mixin() -> None:
    """TianyiService 的 MRO 必须包含 CommunityFlowMixin。"""
    mro = TianyiService.__mro__
    assert community_flow.CommunityFlowMixin in mro
    assert issubclass(TianyiService, community_flow.CommunityFlowMixin)


def test_key_methods_are_reachable_on_service() -> None:
    """main.py / 测试依赖的社区方法仍能从 TianyiService 访问。"""
    for name in MOVED_METHODS:
        assert hasattr(TianyiService, name), name
    # 公共 RPC 名在 main.py 中有对应 callable，保证前端入口不断。
    for plugin_name, service_name in (
        ("get_tianyi_game_community", "get_game_community"),
        ("react_tianyi_game", "react_game_community"),
        ("add_tianyi_game_comment", "add_game_comment"),
        ("delete_tianyi_game_comment", "delete_game_comment"),
        ("like_tianyi_game_comment", "like_game_comment"),
        ("report_tianyi_game_comment", "report_game_comment"),
    ):
        assert hasattr(TianyiService, service_name), service_name
        assert callable(getattr(main.Plugin, plugin_name, None)), plugin_name


def test_banned_message_is_importable_from_both_modules() -> None:
    """main.py 仍从 tianyi_service import；两边必须是同一个字符串对象。"""
    assert COMMUNITY_BANNED_MESSAGE == "该设备已被限制发言"
    assert tianyi_service.COMMUNITY_BANNED_MESSAGE is community_flow.COMMUNITY_BANNED_MESSAGE
    assert main.COMMUNITY_BANNED_MESSAGE is community_flow.COMMUNITY_BANNED_MESSAGE


def test_is_within_dir_helper_moved_to_service_common() -> None:
    """`_is_within_dir` 定义在 service_common，主模块与新模块都做兼容导出。"""
    assert hasattr(service_common, "_is_within_dir")
    assert tianyi_service._is_within_dir is service_common._is_within_dir
    assert community_flow._is_within_dir is service_common._is_within_dir


def test_new_module_does_not_import_tianyi_service() -> None:
    """mixin 只能依赖 self 与叶子模块，不能反向 import 主模块。"""
    source = (PY_MODULES / "community_flow.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "tianyi_service" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tianyi_service"


def test_methods_are_not_duplicated_in_main_file() -> None:
    """搬迁后 tianyi_service.py 不再定义社区方法，避免两份实现漂移。"""
    main_methods = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    moved = _defined_methods(PY_MODULES / "community_flow.py", "CommunityFlowMixin")
    assert moved == set(MOVED_METHODS)
    assert not (main_methods & moved)
    # get_storage_options 属后续 Diagnostics 域（v0.40.0），不能出现在 Community mixin。
    assert "get_storage_options" not in moved
    assert hasattr(TianyiService, "get_storage_options")


def test_community_constant_not_defined_in_main_file() -> None:
    """常量定义只保留在新模块，主文件通过 import 复用（re-export 面）。"""
    main_tree = ast.parse((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8"))
    names = {
        target.id
        for node in main_tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "COMMUNITY_BANNED_MESSAGE" not in names
    assert "COMMUNITY_BANNED_MESSAGE" in {
        target.id
        for node in ast.parse((PY_MODULES / "community_flow.py").read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def test_game_community_patch_targets_live_in_new_module() -> None:
    """方法体解析的是新模块全局名：10 个别名必须在新模块可 patch。"""
    for name in GAME_COMMUNITY_ALIASES:
        assert callable(getattr(community_flow, name)), name


def test_file_size_budget() -> None:
    """新 mixin 保持在 1500 行以内（主文件体量由后续阶段逐步下调）。"""
    lines = len((PY_MODULES / "community_flow.py").read_text(encoding="utf-8").splitlines())
    assert lines <= 1500, lines
