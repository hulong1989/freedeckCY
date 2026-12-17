"""QAM RPC / 本地 HTTP 设置契约：开关字段写读与运行时生效。"""

from __future__ import annotations

import asyncio
import inspect

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import main
import tianyi_http
from tianyi_service import TianyiService
from tianyi_store import TianyiStateStore


class _FakePlugin:
    def __init__(self, downloads_dir: str = "") -> None:
        self.downloads_dir = downloads_dir

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


def _real_service(tmp_path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.plugin = _FakePlugin(str(tmp_path / "downloads"))
    service._invalidate_panel_cache = lambda **kwargs: None
    service._installed_updates_notice = {}
    service._auto_update_check_managed = True
    return service


def _settings_payload(tmp_path, **overrides) -> dict:
    payload = {
        "download_dir": str(tmp_path / "downloads"),
        "install_dir": str(tmp_path / "installed"),
        "split_count": 8,
        "page_size": 30,
        "auto_delete_package": True,
        "auto_install": True,
        "auto_restart_steam": True,
        "auto_check_updates": False,
        "proton_tool": "proton_experimental",
        "cloud_save_auto_upload": False,
        "cloud_save_include_emulators": False,
        "catalog_url": "https://example.com/catalog.csv",
        "community_nickname": "小明",
    }
    payload.update(overrides)
    return payload


class _CapturingService:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def get_settings(self):
        return {"download_dir": "/tmp/dl"}

    async def update_settings(self, **kwargs):
        self.calls.append(kwargs)
        return dict(kwargs)


async def _with_client(fn, service):
    plugin = main.Plugin()
    plugin.tianyi_service = service
    app = web.Application()
    tianyi_http.setup_routes(app, plugin)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await fn(client, service)
    finally:
        await client.close()


def test_rpc_settings_signature_exposes_both_toggles():
    params = inspect.signature(main.Plugin.set_tianyi_settings).parameters
    assert "auto_restart_steam" in params
    assert "auto_check_updates" in params


def test_rpc_and_http_forward_same_settings_fields(tmp_path):
    payload = _settings_payload(tmp_path)
    rpc_service = _CapturingService()
    plugin = main.Plugin()
    plugin.tianyi_service = rpc_service
    rpc_result = asyncio.run(plugin.set_tianyi_settings(payload))
    assert rpc_result["status"] == "success"
    rpc_kwargs = rpc_service.calls[-1]

    async def scenario(client, service):
        response = await client.post("/api/tianyi/settings", json=payload)
        assert response.status == 200
        assert (await response.json())["status"] == "success"

    http_service = _CapturingService()
    asyncio.run(_with_client(scenario, http_service))
    http_kwargs = http_service.calls[-1]

    assert set(rpc_kwargs) == set(http_kwargs)
    for key in (
        "auto_restart_steam",
        "auto_check_updates",
        "catalog_url",
        "community_nickname",
        "download_dir",
        "install_dir",
        "proton_tool",
    ):
        assert rpc_kwargs[key] == http_kwargs[key], key


def test_rpc_settings_writes_and_reads_back_auto_switches(tmp_path):
    service = _real_service(tmp_path)
    plugin = main.Plugin()
    plugin.tianyi_service = service

    async def scenario():
        payload = _settings_payload(tmp_path, auto_restart_steam=True, auto_check_updates=False)
        result = await plugin.set_tianyi_settings(payload)
        assert result["status"] == "success", result
        assert result["data"]["auto_restart_steam"] is True
        assert result["data"]["auto_check_updates"] is False
        readback = await service.get_settings()
        assert readback["auto_restart_steam"] is True
        assert readback["auto_check_updates"] is False
        assert readback["catalog_url"] == "https://example.com/catalog.csv"
        reloaded = TianyiStateStore(str(tmp_path / "state.json"))
        reloaded.load()
        assert reloaded.settings.auto_restart_steam is True
        assert reloaded.settings.auto_check_updates is False

        # 双向切换：两个开关都能写回并在读回中体现。
        payload2 = _settings_payload(tmp_path, auto_restart_steam=False, auto_check_updates=True)
        result2 = await plugin.set_tianyi_settings(payload2)
        assert result2["status"] == "success"
        readback2 = await service.get_settings()
        assert readback2["auto_restart_steam"] is False
        assert readback2["auto_check_updates"] is True
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None and not task.done()

        payload3 = _settings_payload(tmp_path, auto_restart_steam=True, auto_check_updates=False)
        result3 = await plugin.set_tianyi_settings(payload3)
        assert result3["status"] == "success"
        assert result3["data"]["auto_check_updates"] is False
        assert getattr(service, "_installed_update_check_task", None) is None
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_http_settings_roundtrip_covers_catalog_nickname_and_switches(tmp_path):
    service = _real_service(tmp_path)

    async def scenario(client, svc):
        payload = _settings_payload(
            tmp_path,
            auto_restart_steam=True,
            auto_check_updates=False,
            catalog_url="https://example.com/catalog.csv",
            community_nickname="  小明 ",
        )
        post = await client.post("/api/tianyi/settings", json=payload)
        assert post.status == 200, await post.text()
        posted = (await post.json())["data"]
        assert posted["auto_restart_steam"] is True
        assert posted["auto_check_updates"] is False
        assert posted["catalog_url"] == "https://example.com/catalog.csv"
        assert posted["community_nickname"] == "小明"

        get_response = await client.get("/api/tianyi/settings")
        assert get_response.status == 200
        readback = (await get_response.json())["data"]
        assert readback["auto_restart_steam"] is True
        assert readback["auto_check_updates"] is False
        assert readback["catalog_url"] == "https://example.com/catalog.csv"
        assert readback["community_nickname"] == "小明"

        payload2 = dict(payload, auto_restart_steam=False, auto_check_updates=True)
        post2 = await client.post("/api/tianyi/settings", json=payload2)
        assert post2.status == 200
        readback2 = (await (await client.get("/api/tianyi/settings")).json())["data"]
        assert readback2["auto_restart_steam"] is False
        assert readback2["auto_check_updates"] is True
        task = getattr(svc, "_installed_update_check_task", None)
        assert task is not None and not task.done()

        payload3 = dict(payload, auto_restart_steam=True, auto_check_updates=False)
        post3 = await client.post("/api/tianyi/settings", json=payload3)
        assert post3.status == 200
        assert getattr(svc, "_installed_update_check_task", None) is None
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_with_client(scenario, service))
