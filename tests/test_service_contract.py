"""服务 / RPC 公共契约快照（P0 渐进拆分守卫）。

P0 阶段 tianyi_service.py 仍在持续拆分，本测试只做「低成本、不碰实现细节」的契约快照，
保证拆分不会改坏主入口与本地网页层依赖的公共面：

- TianyiService 仍继承 UpdateFlowMixin / ModsFlowMixin / ModInstallFlowMixin /
  ModProfileFlowMixin；并发拆分出的 CommunityFlowMixin 若已落地，再校验社区域继承。
- main.py（插件入口）与 tianyi_http.py（本地网页层）从 tianyi_service 导入的名字仍可解析。
- install / cloud / login / task / mod / community 六个业务域的关键方法仍挂在 TianyiService 上。
- main.py 暴露的公开 RPC 方法仍映射到对应的 service 方法。
- 新拆出的 flow 模块不反向 import tianyi_service，避免循环依赖。
- 三个 Mods mixin 之间没有同名方法，避免 MRO 遮蔽导致两份实现漂移。

全部为 AST / 属性级断言：不实例化服务、不联网、不读写状态文件。
"""

from __future__ import annotations

import ast
import functools
import importlib
from pathlib import Path

import pytest

import tianyi_service as svc
from cloud_path_flow import CloudPathFlowMixin
from cloud_save_flow import CloudSaveFlowMixin
from cloud_save_restore_flow import CloudSaveRestoreFlowMixin
from install_flow import InstallFlowMixin
from catalog_flow import CatalogFlowMixin
from cover_flow import CoverFlowMixin
from login_capture_flow import LoginCaptureFlowMixin
from tasks_flow import TasksFlowMixin
from installed_flow import InstalledFlowMixin
from playtime_flow import PlaytimeFlowMixin
from library_flow import LibraryFlowMixin
from local_import_flow import LocalImportFlowMixin
from profiles_flow import ProfilesFlowMixin
from save_vault_flow import SaveVaultFlowMixin
from panel_flow import PanelFlowMixin
from install_post_flow import InstallPostFlowMixin
from mod_install_flow import ModInstallFlowMixin
from mod_profile_flow import ModProfileFlowMixin
from mods_flow import ModsFlowMixin
from gamebanana_flow import GameBananaFlowMixin
from nexus_flow import NexusFlowMixin
from mod_update_flow import ModUpdateFlowMixin
from steam_workshop_flow import SteamWorkshopFlowMixin
from thunderstore_flow import ThunderstoreFlowMixin
from tianyi_service import TianyiService
from update_flow import UpdateFlowMixin

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"
REPO_ROOT = PY_MODULES.parent

# 期望的 flow 模块 -> 该模块应定义的 mixin（service_common 只放 helper，无 mixin）。
FLOW_MODULES: dict[str, str | None] = {
    "update_flow.py": "UpdateFlowMixin",
    "mods_flow.py": "ModsFlowMixin",
    "mod_install_flow.py": "ModInstallFlowMixin",
    "mod_profile_flow.py": "ModProfileFlowMixin",
    "thunderstore_flow.py": "ThunderstoreFlowMixin",
    "gamebanana_flow.py": "GameBananaFlowMixin",
    "nexus_flow.py": "NexusFlowMixin",
    "mod_update_flow.py": "ModUpdateFlowMixin",
    "steam_workshop_flow.py": "SteamWorkshopFlowMixin",
    "install_flow.py": "InstallFlowMixin",
    "login_capture_flow.py": "LoginCaptureFlowMixin",
    "panel_flow.py": "PanelFlowMixin",
    "library_flow.py": "LibraryFlowMixin",
    "save_vault_flow.py": "SaveVaultFlowMixin",
    "profiles_flow.py": "ProfilesFlowMixin",
    "local_import_flow.py": "LocalImportFlowMixin",
    "playtime_flow.py": "PlaytimeFlowMixin",
    "installed_flow.py": "InstalledFlowMixin",
    "tasks_flow.py": "TasksFlowMixin",
    "cover_flow.py": "CoverFlowMixin",
    "catalog_flow.py": "CatalogFlowMixin",
    "install_post_flow.py": "InstallPostFlowMixin",
    "cloud_save_flow.py": "CloudSaveFlowMixin",
    "cloud_save_restore_flow.py": "CloudSaveRestoreFlowMixin",
    "cloud_path_flow.py": "CloudPathFlowMixin",
    "service_common.py": None,
}

# 社区 flow 由并发任务拆分，模块名允许有差异：按类名扫描候选文件。
COMMUNITY_MODULE_FILE = "community_flow.py"
COMMUNITY_MIXIN = "CommunityFlowMixin"

CORE_MIXINS = (UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, ThunderstoreFlowMixin, GameBananaFlowMixin, NexusFlowMixin, ModUpdateFlowMixin, SteamWorkshopFlowMixin, InstallFlowMixin, InstallPostFlowMixin, CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin, LoginCaptureFlowMixin, CatalogFlowMixin, CoverFlowMixin, PanelFlowMixin, TasksFlowMixin)

# 各业务域的关键方法快照（只取入口级方法，不覆盖全部实现）。
SERVICE_METHOD_GROUPS: dict[str, tuple[str, ...]] = {
    "core": (
        "initialize",
        "shutdown",
        "maintenance_tick",
        "get_panel_state",
        "update_settings",
    ),
    "update": (
        "check_update",
        "download_update",
        "prepare_update_install",
    ),
    "install": (
        "prepare_install",
        "start_install",
        "batch_install_games",
        "preflight_install",
        "list_installed_games",
        "launch_installed_game",
        "uninstall_installed_game",
        "verify_installed_game",
        "repair_installed_game",
        "reinstall_installed_game",
    ),
    "cloud": (
        "start_cloud_save_upload",
        "get_cloud_save_upload_status",
        "list_cloud_save_restore_options",
        "list_cloud_save_restore_entries",
        "plan_cloud_save_restore",
        "apply_cloud_save_restore",
        "get_cloud_save_restore_status",
    ),
    "login": (
        "get_login_url",
        "get_cloud_login_url",
        "check_login_state",
        "start_qr_login",
        "poll_qr_login",
        "stop_qr_login",
        "start_baidu_qr_login",
        "poll_baidu_qr_login",
        "clear_login",
        "start_quark_qr_login",
        "poll_quark_qr_login",
        "cancel_quark_qr_login",
        "start_xunlei_qr_login",
        "poll_xunlei_qr_login",
        "cancel_xunlei_qr_login",
    ),
    "task": (
        "get_task_center",
        "refresh_tasks",
        "pause_task",
        "resume_task",
        "retry_task",
        "remove_task",
        "diagnose_task",
        "pause_all_tasks",
        "resume_all_tasks",
    ),
    "mod": (
        "list_game_mods",
        "check_mod_updates",
        "update_mod",
        "install_game_mod",
        "install_game_mod_from_url",
        "uninstall_game_mod",
        "get_game_mod_loader",
        "list_game_mod_profiles",
        "apply_game_mod_profile_import",
    ),
    "thunderstore": (
        "list_thunderstore_communities",
        "search_thunderstore_mods",
        "get_thunderstore_mod",
        "install_thunderstore_mod",
        "resolve_thunderstore_dependencies",
    ),
    "gamebanana": (
        "search_gamebanana_mods",
        "get_gamebanana_mod",
        "install_gamebanana_mod",
    ),
    "nexus": (
        "get_nexus_status",
        "set_nexus_api_key",
        "clear_nexus_api_key",
        "search_nexus_games",
        "list_nexus_mods",
        "get_nexus_mod",
        "install_nexus_mod",
    ),
    "steam_workshop": (
        "get_steam_workshop_status",
        "set_steam_workshop_key",
        "clear_steam_workshop_key",
        "list_steam_workshop",
        "get_steam_workshop_item",
    ),
    "community": (
        "get_game_community",
        "react_game_community",
        "add_game_comment",
        "delete_game_comment",
        "like_game_comment",
        "report_game_comment",
    ),
}

# main.Plugin 公开 RPC -> TianyiService 方法（前后端 / Decky 调用契约）。
RPC_METHOD_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("install", "prepare_tianyi_install", "prepare_install"),
    ("install", "start_tianyi_install", "start_install"),
    ("install", "list_tianyi_installed_games", "list_installed_games"),
    ("install", "uninstall_tianyi_installed_game", "uninstall_installed_game"),
    ("cloud", "start_tianyi_cloud_save_upload", "start_cloud_save_upload"),
    ("cloud", "plan_tianyi_cloud_save_restore", "plan_cloud_save_restore"),
    ("cloud", "apply_tianyi_cloud_save_restore", "apply_cloud_save_restore"),
    ("login", "get_tianyi_login_url", "get_login_url"),
    ("login", "clear_tianyi_login", "clear_login"),
    ("login", "start_baidu_qr_login", "start_baidu_qr_login"),
    ("login", "start_quark_qr_login", "start_quark_qr_login"),
    ("login", "poll_quark_qr_login", "poll_quark_qr_login"),
    ("login", "cancel_quark_qr_login", "cancel_quark_qr_login"),
    ("login", "start_xunlei_qr_login", "start_xunlei_qr_login"),
    ("login", "poll_xunlei_qr_login", "poll_xunlei_qr_login"),
    ("login", "cancel_xunlei_qr_login", "cancel_xunlei_qr_login"),
    ("task", "get_tianyi_task_center", "get_task_center"),
    ("task", "pause_tianyi_task", "pause_task"),
    ("task", "retry_tianyi_task_with_fallback", "retry_task_with_fallback"),
    ("mod", "list_tianyi_game_mods", "list_game_mods"),
    ("mod", "check_mod_updates", "check_mod_updates"),
    ("mod", "update_mod", "update_mod"),
    ("mod", "install_tianyi_game_mod", "install_game_mod"),
    ("mod", "uninstall_tianyi_game_mod", "uninstall_game_mod"),
    ("mod", "search_thunderstore_mods", "search_thunderstore_mods"),
    ("mod", "install_thunderstore_mod", "install_thunderstore_mod"),
    ("mod", "search_gamebanana_mods", "search_gamebanana_mods"),
    ("mod", "get_gamebanana_mod", "get_gamebanana_mod"),
    ("mod", "install_gamebanana_mod", "install_gamebanana_mod"),
    ("mod", "get_nexus_status", "get_nexus_status"),
    ("mod", "set_nexus_api_key", "set_nexus_api_key"),
    ("mod", "clear_nexus_api_key", "clear_nexus_api_key"),
    ("mod", "search_nexus_games", "search_nexus_games"),
    ("mod", "list_nexus_mods", "list_nexus_mods"),
    ("mod", "get_nexus_mod", "get_nexus_mod"),
    ("mod", "install_nexus_mod", "install_nexus_mod"),
    ("mod", "get_steam_workshop_status", "get_steam_workshop_status"),
    ("mod", "set_steam_workshop_key", "set_steam_workshop_key"),
    ("mod", "clear_steam_workshop_key", "clear_steam_workshop_key"),
    ("mod", "list_steam_workshop", "list_steam_workshop"),
    ("mod", "get_steam_workshop_item", "get_steam_workshop_item"),
    ("community", "get_tianyi_game_community", "get_game_community"),
    ("community", "react_tianyi_game", "react_game_community"),
    ("community", "add_tianyi_game_comment", "add_game_comment"),
    ("community", "delete_tianyi_game_comment", "delete_game_comment"),
)


# ----------------------------- AST / 导入辅助 -----------------------------


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _defined_class_names(path: Path) -> set[str]:
    """文件顶层定义的类名。"""
    return {node.name for node in _parse(path).body if isinstance(node, ast.ClassDef)}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    """某个类自身定义的方法名（不含继承）。"""
    tree = _parse(path)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    return {
        node.name
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _from_import_names(path: Path, module: str) -> set[str]:
    """收集文件里 `from <module> import ...` 导入的名字。"""
    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module:
            names.update(alias.name for alias in node.names)
    return names


def _imported_module_names(path: Path) -> set[str]:
    """收集文件 import 的顶层模块名（`import x` 与 `from x import y` 的 x）。"""
    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def _plugin_entry():
    """导入插件入口 main.py（模块级只定义 Plugin，import 无副作用）。"""
    return importlib.import_module("main")


@functools.cache
def _discover_community_module() -> Path | None:
    """定位并发拆分出的社区 flow 模块；按类名扫描候选文件，兼容文件名差异。"""
    candidates = [PY_MODULES / COMMUNITY_MODULE_FILE]
    candidates.extend(
        path for path in sorted(PY_MODULES.glob("*community*.py")) if path != candidates[0]
    )
    for path in candidates:
        if path.exists() and COMMUNITY_MIXIN in _defined_class_names(path):
            return path
    return None


def _community_mixin_or_skip() -> type:
    """返回 CommunityFlowMixin；模块尚未落地时 skip（拆分器仍在并发执行）。"""
    path = _discover_community_module()
    if path is None:
        pytest.skip("CommunityFlowMixin 尚未拆分落地（并发任务），跳过社区域契约断言")
    mixin = getattr(importlib.import_module(path.stem), COMMUNITY_MIXIN, None)
    assert mixin is not None, f"{path.name} 未定义 {COMMUNITY_MIXIN}"
    return mixin


# ----------------------------- 继承关系 -----------------------------


@pytest.mark.parametrize("mixin", CORE_MIXINS, ids=[mixin.__name__ for mixin in CORE_MIXINS])
def test_service_inherits_flow_mixin(mixin: type) -> None:
    """TianyiService 的 MRO 必须包含每个已拆分域 mixin。"""
    assert issubclass(TianyiService, mixin)


def test_service_inherits_community_flow_when_available() -> None:
    """社区 flow 落地后，TianyiService 必须一并继承（未落地时跳过）。"""
    mixin = _community_mixin_or_skip()
    assert issubclass(TianyiService, mixin)


# ----------------------------- 主入口导入 -----------------------------


def test_main_imports_from_service_resolve() -> None:
    """main.py 从 tianyi_service 导入的名字仍可解析。"""
    main = _plugin_entry()

    assert main.TianyiService is TianyiService
    assert main.LocalWebNotReadyError is svc.LocalWebNotReadyError
    assert main.COMMUNITY_BANNED_MESSAGE == svc.COMMUNITY_BANNED_MESSAGE

    expected = {"COMMUNITY_BANNED_MESSAGE", "LocalWebNotReadyError", "TianyiService"}
    imported = _from_import_names(REPO_ROOT / "main.py", "tianyi_service")
    assert expected <= imported, f"main.py 不再导入：{sorted(expected - imported)}"
    assert not {name for name in imported if not hasattr(svc, name)}


def test_local_web_layer_imports_from_service_resolve() -> None:
    """main.py 拉起的本地网页层依赖 tianyi_service 的异常与脱敏函数。"""
    imported = _from_import_names(PY_MODULES / "tianyi_http.py", "tianyi_service")
    assert {"LocalWebNotReadyError", "_redact_text"} <= imported
    assert not {name for name in imported if not hasattr(svc, name)}


def test_service_shared_symbols_keep_shape() -> None:
    """常量 / 异常 / 脱敏函数的最小行为契约（main.py 与 tianyi_http.py 依赖）。"""
    assert isinstance(svc.COMMUNITY_BANNED_MESSAGE, str)
    assert svc.COMMUNITY_BANNED_MESSAGE

    error = svc.LocalWebNotReadyError(
        "本地网页未就绪", reason="local_web_down", diagnostics={"port": 0}
    )
    assert isinstance(error, RuntimeError)
    assert error.reason == "local_web_down"
    assert error.diagnostics == {"port": 0}

    assert svc._redact_text("token=secret") == "token=<redacted>"


# ----------------------------- service / RPC 方法面 -----------------------------


@pytest.mark.parametrize(
    ("domain", "names"),
    list(SERVICE_METHOD_GROUPS.items()),
    ids=list(SERVICE_METHOD_GROUPS),
)
def test_key_service_methods_exist(domain: str, names: tuple[str, ...]) -> None:
    """各业务域入口方法仍可从 TianyiService 访问。"""
    missing = [name for name in names if not callable(getattr(TianyiService, name, None))]
    assert not missing, f"{domain} 域关键方法缺失：{missing}"


@pytest.mark.parametrize(
    ("domain", "rpc_name", "service_name"),
    RPC_METHOD_PAIRS,
    ids=[rpc_name for _, rpc_name, _ in RPC_METHOD_PAIRS],
)
def test_public_rpc_method_maps_to_service(domain: str, rpc_name: str, service_name: str) -> None:
    """main.Plugin 的公开 RPC 仍委托到同名语义的 service 方法。"""
    plugin_class = _plugin_entry().Plugin
    assert callable(getattr(plugin_class, rpc_name, None)), f"main.Plugin.{rpc_name} 缺失（{domain} 域 RPC）"
    assert callable(getattr(TianyiService, service_name, None)), f"TianyiService.{service_name} 缺失（{domain} 域）"


# ----------------------------- flow 模块边界 -----------------------------


def _flow_module_files() -> list[str]:
    files = list(FLOW_MODULES)
    community_path = _discover_community_module()
    if community_path is not None:
        files.append(community_path.name)
    return files


@pytest.mark.parametrize("filename", _flow_module_files())
def test_flow_modules_do_not_import_tianyi_service(filename: str) -> None:
    """mixin / helper 只能依赖 self 与叶子模块，不能反向 import 主模块。"""
    assert "tianyi_service" not in _imported_module_names(PY_MODULES / filename), (
        f"{filename} 反向 import tianyi_service，会形成循环依赖"
    )


@pytest.mark.parametrize(
    ("filename", "class_name"),
    [(filename, class_name) for filename, class_name in FLOW_MODULES.items() if class_name],
)
def test_flow_modules_define_expected_mixin(filename: str, class_name: str) -> None:
    """每个 flow 模块仍定义自己的 mixin（防止实现被搬回主模块或丢失）。"""
    assert class_name in _defined_class_names(PY_MODULES / filename)


def test_community_flow_module_contract_when_available() -> None:
    """社区 flow 落地后：模块需定义 CommunityFlowMixin 且不反向依赖主模块。"""
    path = _discover_community_module()
    if path is None:
        pytest.skip("community_flow 尚未拆分落地（并发任务），跳过社区域模块断言")
    assert COMMUNITY_MIXIN in _defined_class_names(path)
    assert "tianyi_service" not in _imported_module_names(path)


def test_service_common_keeps_shared_helpers() -> None:
    """tianyi_service 依赖的公共 helper 仍在 service_common 中。"""
    service_common = importlib.import_module("service_common")
    for name in ("_launch_external", "_safe_int"):
        assert callable(getattr(service_common, name, None)), name


# ----------------------------- Mods mixin 无重名 -----------------------------


def test_mods_mixins_do_not_duplicate_methods() -> None:
    """三个 Mods mixin 之间不能有同名方法，否则 MRO 会静默遮蔽其中一份实现。"""
    groups = {
        "ModsFlowMixin": _defined_methods(PY_MODULES / "mods_flow.py", "ModsFlowMixin"),
        "ModInstallFlowMixin": _defined_methods(PY_MODULES / "mod_install_flow.py", "ModInstallFlowMixin"),
        "ModProfileFlowMixin": _defined_methods(PY_MODULES / "mod_profile_flow.py", "ModProfileFlowMixin"),
    }
    for name, methods in groups.items():
        assert methods, f"{name} 未定义任何方法"

    labels = list(groups)
    for index, left in enumerate(labels):
        for right in labels[index + 1:]:
            duplicated = groups[left] & groups[right]
            assert not duplicated, f"{left} 与 {right} 存在同名方法：{sorted(duplicated)}"
