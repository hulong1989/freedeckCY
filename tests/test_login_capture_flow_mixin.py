"""登录采集域拆分契约（P0 阶段 3A）。

校验 LoginCaptureFlowMixin 进入 MRO、29 个方法可达、主文件不再重复定义、
LocalWebNotReadyError 公共契约保持，且新模块不反向 import。
"""

from __future__ import annotations

import ast
from pathlib import Path

import login_capture_flow
import service_common
import tianyi_service
from login_capture_flow import LoginCaptureFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

METHODS = {
    "_set_qr_login_state", "_safe_close_client_session", "_close_qr_login_context_locked",
    "_build_qr_ssl_context", "_build_qr_headers", "_parse_json_like_text",
    "_extract_qr_status_code", "_extract_qr_redirect_url",
    "_build_tianyi_cookie_from_cookie_jar", "_bootstrap_qr_login_context",
    "_finalize_qr_login_success", "_set_capture_state", "_normalize_capture_host",
    "_get_or_create_user_finger", "_exchange_qr_redirect_for_session",
    "_exchange_session_key_for_cookie", "_refresh_qr_login_state_payload",
    "_summarize_qr_redirect_url", "_verify_qr_cookie_with_retry",
    "_finalize_qr_login_success_inner",
    "_extract_probe_hosts", "_is_capture_redirect_loop", "_build_capture_diag_payload",
    "_verify_cookie_candidate", "_derive_capture_failure_reason",
    "_attempt_capture_sources_once", "_capture_loop", "_collect_tianyi_cookie_from_cdp",
    "_cookie_db_candidate_paths", "_read_cookie_db_rows", "_collect_tianyi_cookie_from_cookie_db",
    "_get_all_cookies_from_ws", "_build_tianyi_cookie_string", "_ensure_local_web_ready",
    "_peek_local_web_url", "_probe_local_route",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_capture_mixin_in_mro() -> None:
    assert LoginCaptureFlowMixin in TianyiService.__mro__


def test_capture_methods_reachable() -> None:
    for name in METHODS:
        assert hasattr(TianyiService, name), name


def test_method_ownership_and_no_duplicates() -> None:
    moved = _defined_methods(PY_MODULES / "login_capture_flow.py", "LoginCaptureFlowMixin")
    assert moved == METHODS
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & METHODS)


def test_local_web_error_contract() -> None:
    assert service_common.LocalWebNotReadyError is tianyi_service.LocalWebNotReadyError
    err = tianyi_service.LocalWebNotReadyError("x", reason="r", diagnostics={"a": 1})
    assert isinstance(err, RuntimeError)
    assert err.reason == "r" and err.diagnostics == {"a": 1}


def test_no_reverse_import_and_line_budget() -> None:
    source = (PY_MODULES / "login_capture_flow.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(alias.name != "tianyi_service" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tianyi_service"
    assert len(source.splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 7500
