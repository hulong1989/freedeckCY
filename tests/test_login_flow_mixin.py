"""登录域拆分契约（P0 阶段 3B）。

校验 LoginFlowMixin 进入 MRO、39 个登录方法可达、主文件不再重复定义、
10 个登录常量归属新模块且取值不变，并保证新模块不反向 import 主模块。
"""

from __future__ import annotations

import ast
from pathlib import Path

import login_flow
import tianyi_service
from login_flow import LoginFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

METHODS = {
    "get_cloud_login_url", "get_login_url", "get_library_url",
    "peek_login_url", "peek_library_url", "check_login_state",
    "_baidu_web_login_payload", "check_baidu_web_login_health",
    "start_baidu_qr_login", "poll_baidu_qr_login", "cancel_baidu_qr_login",
    "clear_baidu_login",
    "_quark_login_payload", "save_quark_cookie", "check_quark_login_health",
    "clear_quark_login",
    "start_quark_qr_login", "poll_quark_qr_login", "cancel_quark_qr_login",
    "_xunlei_login_payload", "save_xunlei_credentials", "check_xunlei_login_health",
    "clear_xunlei_login",
    "start_xunlei_qr_login", "poll_xunlei_qr_login", "cancel_xunlei_qr_login",
    "_baidu_openapi_payload", "_baidu_openapi_credentials",
    "get_baidu_openapi_authorize_url", "start_baidu_openapi_device_login",
    "poll_baidu_openapi_device_login", "cancel_baidu_openapi_device_login",
    "set_baidu_openapi_app", "exchange_baidu_openapi_code",
    "clear_baidu_openapi_login", "check_baidu_openapi_login_state",
    "_ensure_baidu_openapi_access_token",
    "save_manual_cookie", "clear_login",
    "start_qr_login", "poll_qr_login", "stop_qr_login",
    "get_qr_login_state", "get_qr_login_image",
    "start_login_capture", "stop_login_capture", "get_login_capture_status",
}

# 登录域模块级常量：搬迁后取值必须逐字保持不变（值拷贝会让旧 patch 失效，故断言值而非仅存在）。
CONSTANTS = {
    "QR_LOGIN_SESSION_TIMEOUT_SECONDS": 300,
    "QR_LOGIN_HTTP_TIMEOUT_SECONDS": 20,
    "CAPTURE_DEFAULT_TIMEOUT_SECONDS": 240,
    "CAPTURE_MIN_TIMEOUT_SECONDS": 30,
    "CAPTURE_MAX_TIMEOUT_SECONDS": 600,
    "QR_STATUS_SUCCESS": 0,
    "QR_STATUS_WAITING": {-106},
    "QR_STATUS_SCANNED_WAIT_CONFIRM": {-11002},
    "QR_STATUS_EXPIRED": {-11001, -20099},
    "QR_STATUS_NEED_EXTRA_VERIFY": {-134},
}

FLOW_MODULES = sorted(path.name for path in PY_MODULES.glob("*_flow.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = _parse(path)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _module_level_names(path: Path) -> set[str]:
    """模块级赋值目标名（常量归属检查用）。"""
    names: set[str] = set()
    for node in _parse(path).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_login_mixin_in_mro() -> None:
    assert LoginFlowMixin in TianyiService.__mro__
    assert tianyi_service.LoginFlowMixin is LoginFlowMixin


def test_login_methods_reachable() -> None:
    for name in METHODS:
        assert callable(getattr(TianyiService, name, None)), name


def test_method_ownership_and_no_duplicates() -> None:
    moved = _defined_methods(PY_MODULES / "login_flow.py", "LoginFlowMixin")
    assert moved == METHODS

    # 主文件不得再保留同名实现，否则会出现两份实现漂移。
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & METHODS)

    # 其它 mixin 也不允许定义同名方法，避免 MRO 静默遮蔽其中一份。
    for filename in FLOW_MODULES:
        if filename == "login_flow.py":
            continue
        tree = _parse(PY_MODULES / filename)
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            duplicated = {
                n.name
                for n in cls.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in METHODS
            }
            assert not duplicated, f"{filename}:{cls.name} 与 LoginFlowMixin 存在同名方法：{sorted(duplicated)}"


def test_constants_moved_with_exact_values() -> None:
    for name, expected in CONSTANTS.items():
        value = getattr(login_flow, name, None)
        assert value == expected, f"login_flow.{name} 取值变化：{value!r} != {expected!r}"
        assert type(value) is type(expected), f"login_flow.{name} 类型变化：{type(value)!r}"

    # 常量只定义在新模块；若主文件仍为兼容而 re-export，必须是同一个对象/值。
    main_defined = _module_level_names(PY_MODULES / "tianyi_service.py")
    assert not (main_defined & set(CONSTANTS)), f"常量仍在主文件定义：{sorted(main_defined & set(CONSTANTS))}"
    for name in CONSTANTS:
        if hasattr(tianyi_service, name):
            assert getattr(tianyi_service, name) == getattr(login_flow, name)


def test_no_reverse_import_and_line_budget() -> None:
    source = (PY_MODULES / "login_flow.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(alias.name != "tianyi_service" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tianyi_service"

    assert "TianyiService." not in source
    assert len(source.splitlines()) < 1500
    # 主文件行数棘轮：登录域整体迁出后显著缩小，防止后续把实现搬回主文件。
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 7000
