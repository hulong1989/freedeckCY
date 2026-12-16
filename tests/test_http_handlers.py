"""本地 HTTP handler 契约测试（P1 数据安全）。

覆盖 tianyi_http 的只读/写路由、错误脱敏、云存档 plan/apply 转发，
不依赖真实 Steam/网络。
"""

from __future__ import annotations

import asyncio
import json
import os

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import tianyi_http


class _FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.fail: Exception | None = None

    def _record(self, name: str, *args, **kwargs) -> None:
        self.calls.append((name, args, kwargs))
        if self.fail is not None:
            raise self.fail

    async def get_panel_state(self, **kwargs):
        self._record("get_panel_state", **kwargs)
        return {
            "tasks": [{"task_id": "t1", "status": "active"}],
            "plan": {"ok": True},
            "settings": {"download_dir": "/tmp/dl"},
            "login": {"logged_in": False},
            "catalog": {"total": 7},
        }

    async def list_catalog(self, query, page, page_size, **kwargs):
        self._record("list_catalog", query, page, page_size, **kwargs)
        return {"items": [], "total": 0}

    async def list_installed_games(self):
        self._record("list_installed_games")
        return [{"game_id": "g1"}]

    async def get_storage_options(self):
        self._record("get_storage_options")
        return {"external": []}

    async def get_diagnostics(self):
        self._record("get_diagnostics")
        return {"paths": {"state_file": "/home/deck/.local/state.json"}}

    async def run_diagnostics(self, include_network=True):
        self._record("run_diagnostics", include_network)
        return {"summary": {"ok": 1, "fail": 0}}

    async def export_diagnostics(self):
        self._record("export_diagnostics")
        return b"PK\x03\x04diag"

    async def check_update(self):
        self._record("check_update")
        return {"current": "0.46.0", "latest": "0.46.0", "has_update": False}

    async def get_settings(self):
        self._record("get_settings")
        return {"download_dir": "/tmp/dl"}

    async def update_settings(self, **kwargs):
        self._record("update_settings", **kwargs)
        return {"download_dir": kwargs.get("download_dir")}

    async def list_cloud_save_restore_options(self, **kwargs):
        self._record("list_cloud_save_restore_options", **kwargs)
        return {"versions": []}

    async def plan_cloud_save_restore(self, **kwargs):
        self._record("plan_cloud_save_restore", **kwargs)
        return {"plan": {"entries": []}, "conflicts": []}

    async def apply_cloud_save_restore(self, **kwargs):
        self._record("apply_cloud_save_restore", **kwargs)
        return {"ok": True, "applied": 0}

    async def import_catalog_csv(self, path, dry_run=False):
        self._record("import_catalog_csv", path, dry_run=dry_run)
        return {"ok": True, "rows": 15, "path": path, "dry_run": dry_run}

    async def rollback_catalog(self):
        self._record("rollback_catalog")
        return {"ok": True, "rolled_back": True, "rows": 15}


class _FakePlugin:
    def __init__(self, service: _FakeService | None = None) -> None:
        self.tianyi_service = service or _FakeService()


async def _with_client(fn, service: _FakeService | None = None):
    service = service or _FakeService()
    app = web.Application()
    tianyi_http.setup_routes(app, _FakePlugin(service))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await fn(client, service)
    finally:
        await client.close()


def _json_body(response):
    return asyncio.run(response.json())


def test_state_contract_returns_panel_fields():
    async def scenario(client, _service):
        response = await client.get("/api/tianyi/state")
        assert response.status == 200
        payload = await response.json()
        assert payload["status"] == "success"
        assert payload["data"]["tasks"][0]["task_id"] == "t1"
        assert payload["data"]["settings"]["download_dir"] == "/tmp/dl"
        assert payload["data"]["login"]["logged_in"] is False
        assert payload["data"]["catalog"]["total"] == 7

    asyncio.run(_with_client(scenario))


def test_catalog_forwards_filters_and_paging():
    async def scenario(client, service):
        response = await client.get("/api/tianyi/catalog?q=abc&page=2&page_size=10&platform=pc&category=action&sort=hot")
        assert response.status == 200
        payload = await response.json()
        assert payload["status"] == "success"
        name, args, kwargs = service.calls[-1]
        assert name == "list_catalog"
        assert args[:3] == ("abc", 2, 10)
        assert kwargs == {"platform": "pc", "category": "action", "sort": "hot"}

    asyncio.run(_with_client(scenario))


def test_installed_and_storage_endpoints():
    async def scenario(client, _service):
        installed = await client.get("/api/tianyi/installed")
        assert installed.status == 200
        assert (await installed.json())["data"][0]["game_id"] == "g1"
        storage = await client.get("/api/tianyi/storage/options")
        assert storage.status == 200
        assert (await storage.json())["data"]["external"] == []

    asyncio.run(_with_client(scenario))


def test_diagnostics_json_selfcheck_and_export():
    async def scenario(client, _service):
        diag = await client.get("/api/tianyi/diagnostics")
        assert diag.status == 200
        assert (await diag.json())["data"]["paths"]["state_file"]
        run = await client.post("/api/tianyi/diagnostics/run", json={})
        assert run.status == 200
        assert (await run.json())["data"]["summary"]["ok"] == 1
        export = await client.get("/api/tianyi/diagnostics/export")
        assert export.status == 200
        assert export.content_type == "application/zip"
        assert await export.read() == b"PK\x03\x04diag"

    asyncio.run(_with_client(scenario))


def test_update_check_contract():
    async def scenario(client, _service):
        response = await client.get("/api/tianyi/update-check")
        assert response.status == 200
        assert (await response.json())["data"]["latest"] == "0.46.0"

    asyncio.run(_with_client(scenario))


def test_settings_get_and_set_forward_payload():
    async def scenario(client, service):
        get_response = await client.get("/api/tianyi/settings")
        assert get_response.status == 200
        assert (await get_response.json())["data"]["download_dir"] == "/tmp/dl"
        set_response = await client.post(
            "/api/tianyi/settings",
            json={"download_dir": "/tmp/new", "split_count": 3, "auto_install": True},
        )
        assert set_response.status == 200
        name, _args, kwargs = service.calls[-1]
        assert name == "update_settings"
        assert kwargs["download_dir"] == "/tmp/new"
        assert kwargs["split_count"] == 3
        assert kwargs["auto_install"] is True

    asyncio.run(_with_client(scenario))


def test_cloud_restore_plan_apply_forward_payload():
    async def scenario(client, service):
        plan_response = await client.post(
            "/api/tianyi/cloud-save/restore/plan",
            json={
                "game_id": "g1",
                "game_key": "k1",
                "game_title": "Demo",
                "version_name": "v1",
                "selected_entry_ids": ["e1", "", "e2"],
            },
        )
        assert plan_response.status == 200
        name, _args, kwargs = service.calls[-1]
        assert name == "plan_cloud_save_restore"
        assert kwargs["game_id"] == "g1"
        assert kwargs["selected_entry_ids"] == ["e1", "e2"]
        assert kwargs["version_name"] == "v1"

        apply_response = await client.post(
            "/api/tianyi/cloud-save/restore/apply",
            json={"game_id": "g1", "game_key": "k1", "game_title": "Demo", "version_name": "v1"},
        )
        assert apply_response.status == 200
        assert service.calls[-1][0] == "apply_cloud_save_restore"
        # 旧调用不传 conflict_policy：默认按 overwrite 转发。
        assert service.calls[-1][2]["conflict_policy"] == "overwrite"

        # 新调用：policy 原样透传给 service。
        skip_response = await client.post(
            "/api/tianyi/cloud-save/restore/apply",
            json={"plan_id": "plan-1", "confirm_overwrite": False, "conflict_policy": "skip"},
        )
        assert skip_response.status == 200
        name, _args, kwargs = service.calls[-1]
        assert name == "apply_cloud_save_restore"
        assert kwargs["plan_id"] == "plan-1"
        assert kwargs["confirm_overwrite"] is False
        assert kwargs["conflict_policy"] == "skip"

    asyncio.run(_with_client(scenario))


def test_invalid_json_returns_400_not_500():
    async def scenario(client, _service):
        response = await client.post(
            "/api/tianyi/installed/launch",
            data="{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status == 400
        payload = await response.json()
        assert payload["status"] == "error"

    asyncio.run(_with_client(scenario))


def test_backend_exception_is_redacted(monkeypatch):
    async def scenario(client, service):
        home = os.path.expanduser("~")
        service.fail = RuntimeError(f"cookie=super-secret token=abc123 {home}/private")
        response = await client.get("/api/tianyi/diagnostics")
        assert response.status == 500
        text = await response.text()
        assert "super-secret" not in text
        assert "abc123" not in text
        assert f"{home}/private" not in text
        assert "<redacted>" in text

    asyncio.run(_with_client(scenario, service=_FakeService()))


def test_setup_routes_exposes_expected_handlers():
    async def scenario(client, _service):
        paths = {route.resource.canonical for route in client.server.app.router.routes() if route.resource}
        for path in (
            "/api/tianyi/state",
            "/api/tianyi/catalog",
            "/api/tianyi/installed",
            "/api/tianyi/diagnostics/export",
            "/api/tianyi/cloud-save/restore/plan",
            "/api/tianyi/cloud-save/restore/apply",
            "/api/tianyi/settings",
        ):
            assert path in paths, path

    asyncio.run(_with_client(scenario))

def test_catalog_import_http_is_opt_in(monkeypatch):
    async def scenario(client, _service):
        monkeypatch.delenv("FREEDECKCY_ALLOW_CATALOG_HTTP", raising=False)
        response = await client.post("/api/tianyi/catalog/import", json={"path": "/tmp/catalog.csv"})
        assert response.status == 403
        rollback = await client.post("/api/tianyi/catalog/rollback")
        assert rollback.status == 403

    asyncio.run(_with_client(scenario))


def test_catalog_import_http_enabled_forwards(monkeypatch):
    async def scenario(client, service):
        monkeypatch.setenv("FREEDECKCY_ALLOW_CATALOG_HTTP", "1")
        response = await client.post("/api/tianyi/catalog/import", json={"path": "/tmp/catalog.csv"})
        assert response.status == 200
        assert (await response.json())["data"]["rows"] == 15
        assert service.calls[-1][0] == "import_catalog_csv"
        rollback = await client.post("/api/tianyi/catalog/rollback")
        assert rollback.status == 200
        assert service.calls[-1][0] == "rollback_catalog"

    asyncio.run(_with_client(scenario))
