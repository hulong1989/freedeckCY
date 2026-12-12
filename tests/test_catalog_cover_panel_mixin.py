"""Catalog / Cover / Panel 拆分契约（P0 阶段 3C/3D）。"""

from __future__ import annotations

import ast
from pathlib import Path

import asyncio
import catalog_flow
import config
import cover_flow
import panel_flow
import tianyi_service
from catalog_flow import CatalogFlowMixin
from cover_flow import CoverFlowMixin
from panel_flow import PanelFlowMixin
from tianyi_service import TianyiService

PY_MODULES = Path(__file__).resolve().parent.parent / "py_modules"

CATALOG_METHODS = {
    "_auto_update_catalog", "clear_catalog_update_notice", "_parse_catalog_rows",
    "_validate_catalog_csv", "_fetch_catalog_csv", "_fetch_catalog_signature",
    "_download_catalog_csv", "_catalog_update_meta_path", "get_catalog_update",
    "update_catalog_csv", "import_catalog_csv", "rollback_catalog", "_write_catalog_meta", "refresh_catalog", "list_catalog",
    "restore_bundled_catalog_seed", "_atomic_write_catalog_bytes",
}
COVER_METHODS = {
    "_load_cover_cache", "_save_cover_cache", "_catalog_entry_cover", "resolve_catalog_cover",
    "_build_catalog_cover_terms", "_normalize_cover_text", "_pick_catalog_cover_candidate",
    "_extract_store_app_id", "_extract_store_cover_url", "get_cover_proxy_base",
    "fetch_cover_image", "_build_store_square_cover_url", "_fetch_protondb_summary",
    "_build_hltb_search_payload", "_fetch_hltb_token", "_post_hltb_search",
    "_post_hltb_search_legacy", "_pick_hltb_candidate", "resolve_hltb_stats",
}
PANEL_METHODS = {
    "_normalize_panel_mode", "_panel_task_refresh_window", "_panel_installed_refresh_window",
    "_count_active_tasks", "_invalidate_panel_cache", "get_panel_state", "get_task_center",
}


def _defined_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_mixins_in_mro_and_methods_reachable() -> None:
    mro = TianyiService.__mro__
    for cls in (CatalogFlowMixin, CoverFlowMixin, PanelFlowMixin):
        assert cls in mro
    for name in CATALOG_METHODS | COVER_METHODS | PANEL_METHODS:
        assert hasattr(TianyiService, name), name


def test_ownership_and_no_duplicates() -> None:
    catalog = _defined_methods(PY_MODULES / "catalog_flow.py", "CatalogFlowMixin")
    cover = _defined_methods(PY_MODULES / "cover_flow.py", "CoverFlowMixin")
    panel = _defined_methods(PY_MODULES / "panel_flow.py", "PanelFlowMixin")
    assert catalog == CATALOG_METHODS
    assert cover == COVER_METHODS
    assert panel == PANEL_METHODS
    assert not (catalog & cover) and not (catalog & panel) and not (cover & panel)
    main = _defined_methods(PY_MODULES / "tianyi_service.py", "TianyiService")
    assert not (main & (CATALOG_METHODS | COVER_METHODS | PANEL_METHODS))


def test_constants() -> None:
    assert cover_flow.CATALOG_COVER_CACHE_TTL_SECONDS == 7 * 24 * 3600
    assert cover_flow.CATALOG_COVER_NEGATIVE_TTL_SECONDS == 1800
    assert cover_flow.CATALOG_COVER_HTTP_TIMEOUT_SECONDS == 6.0
    assert cover_flow.CATALOG_COVER_SEARCH_LIMIT == 8
    assert cover_flow.HLTB_SEARCH_LIMIT == 12
    assert cover_flow.HLTB_TOKEN_URL == "https://howlongtobeat.com/api/finder/init"
    assert panel_flow.PANEL_POLL_MODE_ACTIVE == "active"
    assert panel_flow.PANEL_TASK_REFRESH_ACTIVE_SECONDS == 1.0
    assert panel_flow.PANEL_INSTALLED_REFRESH_BACKGROUND_SECONDS == 120.0
    assert tianyi_service.PANEL_POLL_MODE_IDLE is panel_flow.PANEL_POLL_MODE_IDLE


def test_module_identity_and_no_reverse_import() -> None:
    assert catalog_flow.config is config
    assert cover_flow.config is config
    assert panel_flow.asyncio is asyncio
    for name in ("catalog_flow.py", "cover_flow.py", "panel_flow.py"):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name != "tianyi_service" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tianyi_service"


def test_line_budgets() -> None:
    for name in ("catalog_flow.py", "cover_flow.py", "panel_flow.py"):
        assert len((PY_MODULES / name).read_text(encoding="utf-8").splitlines()) < 1500
    assert len((PY_MODULES / "tianyi_service.py").read_text(encoding="utf-8").splitlines()) < 5100
