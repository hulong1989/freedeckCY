"""已安装游戏更新接口契约测试（callable + 本地 HTTP）。

覆盖：
- ``main.Plugin.check_tianyi_installed_updates`` / ``update_tianyi_installed_game``
  的 Decky callable 契约（成功包装、错误包装、参数透传、缺参兜底）；
- ``GET /api/tianyi/installed/updates`` 与 ``POST /api/tianyi/installed/update``
  的路由注册、转发与 400 校验；
- 新路由仍受 ``server_manager.cors_middleware`` 安全边界保护（未新增豁免）。

后端 service 全部用假对象替代，不联网、不读写状态文件。
"""

from __future__ import annotations

import asyncio
import inspect

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import main
import server_manager
import tianyi_http

UPDATES_PAYLOAD = {
    "checked_at": 1_730_000_000,
    "count": 1,
    "updates": [
        {
            "game_id": "g1",
            "game_title": "Demo Game",
            "installed_version": "1.0.0",
            "latest_version": "1.1.0",
            "update_available": True,
        }
    ],
}

UPDATE_RESULT = {"accepted": True, "task_id": "t-update-1"}


class _FakeService:
    """只暴露已安装更新接口的假 service。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.fail: Exception | None = None
        self.updates_payload = dict(UPDATES_PAYLOAD)
        self.update_result = dict(UPDATE_RESULT)

    def _record(self, name: str, *args, **kwargs) -> None:
        self.calls.append((name, args, kwargs))
        if self.fail is not None:
            raise self.fail

    async def check_installed_updates(self):
        self._record("check_installed_updates")
        return dict(self.updates_payload)

    async def update_installed_game(self, game_id):
        self._record("update_installed_game", game_id)
        return {**self.update_result, "game_id": game_id}


class _FakePlugin:
    def __init__(self, service: _FakeService | None = None) -> None:
        self.tianyi_service = service if service is not None else _FakeService()


def _make_plugin(service: _FakeService | None = None) -> main.Plugin:
    """构造注入了假服务的 Plugin（不执行 ``_main``，不启动本地服务）。"""
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


async def _with_client(fn, service: _FakeService | None = None, *, secured: bool = False):
    """起一个 aiohttp 测试服务；secured=True 时挂真实 CORS 中间件。"""
    service = service if service is not None else _FakeService()
    middlewares = [server_manager.cors_middleware] if secured else []
    app = web.Application(middlewares=middlewares)
    tianyi_http.setup_routes(app, _FakePlugin(service))
    client = TestClient(TestServer(app))
    await client.start_server()
    previous_ports = set(server_manager._ALLOWED_ORIGIN_PORTS)
    if secured:
        # 测试服务器端口就是「当前本机页面」的来源端口。
        server_manager._ALLOWED_ORIGIN_PORTS.add(int(client.port))
    try:
        await fn(client, service)
    finally:
        server_manager._ALLOWED_ORIGIN_PORTS.clear()
        server_manager._ALLOWED_ORIGIN_PORTS.update(previous_ports)
        await client.close()


# ---------------------------------------------------------------------------
# main.Plugin callable：check_tianyi_installed_updates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_callable_wraps_service_payload():
    """成功时返回 {status:'success', data}，且原样透传 service 载荷。"""
    service = _FakeService()
    plugin = _make_plugin(service)

    result = await plugin.check_tianyi_installed_updates()

    assert result == {"status": "success", "data": UPDATES_PAYLOAD}
    assert service.calls == [("check_installed_updates", (), {})]


@pytest.mark.asyncio
async def test_check_callable_wraps_service_error():
    """service 抛异常时返回 error 结构，不向 Decky RPC 抛异常。"""
    service = _FakeService()
    service.fail = RuntimeError("更新源不可用")
    plugin = _make_plugin(service)

    result = await plugin.check_tianyi_installed_updates()

    assert result["status"] == "error"
    assert "更新源不可用" in result["message"]
    assert result["data"] == {}


@pytest.mark.asyncio
async def test_check_callable_errors_when_service_missing():
    """服务未初始化时同样返回 error 结构。"""
    plugin = _make_plugin(None)
    assert plugin.tianyi_service is None

    result = await plugin.check_tianyi_installed_updates()

    assert result["status"] == "error"
    assert "天翼服务未初始化" in result["message"]
    assert result["data"] == {}


# ---------------------------------------------------------------------------
# main.Plugin callable：update_tianyi_installed_game
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_callable_forwards_positional_game_id():
    """game_id 位置参数按 game_id 透传给 service。"""
    service = _FakeService()
    plugin = _make_plugin(service)

    result = await plugin.update_tianyi_installed_game(game_id="g1")

    assert result["status"] == "success"
    assert result["data"]["game_id"] == "g1"
    assert service.calls[-1] == ("update_installed_game", ("g1",), {})


@pytest.mark.asyncio
async def test_update_callable_reads_payload_game_id():
    """payload.game_id 优先于缺省参数，并去掉首尾空白后转发。"""
    service = _FakeService()
    plugin = _make_plugin(service)

    result = await plugin.update_tianyi_installed_game(payload={"game_id": "  g2  "}, game_id="ignored")

    assert result["status"] == "success"
    assert result["data"]["game_id"] == "g2"
    assert service.calls[-1] == ("update_installed_game", ("g2",), {})


@pytest.mark.asyncio
async def test_update_callable_accepts_second_positional_arg():
    """兼容 Decky 以 (payload, game_id) 两个位置参数调用。"""
    service = _FakeService()
    plugin = _make_plugin(service)

    result = await plugin.update_tianyi_installed_game(None, "g3")

    assert result["status"] == "success"
    assert service.calls[-1] == ("update_installed_game", ("g3",), {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "game_id"),
    [
        (None, ""),
        ({}, ""),
        ({"game_id": "   "}, ""),
    ],
    ids=["no-args", "empty-payload", "blank-id"],
)
async def test_update_callable_rejects_missing_game_id(payload, game_id):
    """缺少 game_id 时返回 error，且不调用 service。"""
    service = _FakeService()
    plugin = _make_plugin(service)

    result = await plugin.update_tianyi_installed_game(payload=payload, game_id=game_id)

    assert result["status"] == "error"
    assert "game_id" in result["message"]
    assert result["data"] == {}
    assert service.calls == []


@pytest.mark.asyncio
async def test_update_callable_wraps_service_error():
    """service 抛异常时返回 error 结构并保留 game_id 透传。"""
    service = _FakeService()
    service.fail = RuntimeError("更新安装失败")
    plugin = _make_plugin(service)

    result = await plugin.update_tianyi_installed_game(payload={"game_id": "g4"})

    assert result["status"] == "error"
    assert "更新安装失败" in result["message"]
    assert result["data"] == {}
    assert service.calls[-1] == ("update_installed_game", ("g4",), {})


def test_installed_update_callables_have_expected_signatures():
    """Decky RPC 参数面固定：UI/前端按此契约调用。"""
    plugin_class = main.Plugin

    check_sig = inspect.signature(plugin_class.check_tianyi_installed_updates)
    assert list(check_sig.parameters) == ["self"]
    assert inspect.iscoroutinefunction(plugin_class.check_tianyi_installed_updates)

    update_sig = inspect.signature(plugin_class.update_tianyi_installed_game)
    assert list(update_sig.parameters) == ["self", "payload", "game_id"]
    assert update_sig.parameters["payload"].default is None
    assert update_sig.parameters["game_id"].default == ""
    assert inspect.iscoroutinefunction(plugin_class.update_tianyi_installed_game)


# ---------------------------------------------------------------------------
# 本地 HTTP：GET /api/tianyi/installed/updates
# ---------------------------------------------------------------------------


def test_http_get_installed_updates_returns_service_payload():
    async def scenario(client, service):
        response = await client.get("/api/tianyi/installed/updates")
        assert response.status == 200
        payload = await response.json()
        assert payload == {"status": "success", "data": UPDATES_PAYLOAD}
        assert service.calls == [("check_installed_updates", (), {})]

    asyncio.run(_with_client(scenario))


def test_http_get_installed_updates_wraps_service_error():
    async def scenario(client, service):
        service.fail = RuntimeError("更新检查失败")
        response = await client.get("/api/tianyi/installed/updates")
        assert response.status == 400
        payload = await response.json()
        assert payload["status"] == "error"
        assert "更新检查失败" in payload["message"]

    asyncio.run(_with_client(scenario))


# ---------------------------------------------------------------------------
# 本地 HTTP：POST /api/tianyi/installed/update
# ---------------------------------------------------------------------------


def test_http_post_installed_update_forwards_game_id():
    async def scenario(client, service):
        response = await client.post("/api/tianyi/installed/update", json={"game_id": " g7 "})
        assert response.status == 200
        payload = await response.json()
        assert payload["status"] == "success"
        assert payload["data"]["game_id"] == "g7"
        assert service.calls[-1] == ("update_installed_game", ("g7",), {})

    asyncio.run(_with_client(scenario))


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"game_id": ""},
        {"game_id": "   "},
        {"game_id": None},
    ],
    ids=["missing", "empty", "blank", "null"],
)
def test_http_post_installed_update_without_game_id_returns_400(body):
    async def scenario(client, service):
        response = await client.post("/api/tianyi/installed/update", json=body)
        assert response.status == 400
        payload = await response.json()
        assert payload["status"] == "error"
        assert "game_id" in payload["message"]
        assert service.calls == []

    asyncio.run(_with_client(scenario))


def test_http_post_installed_update_invalid_json_returns_400():
    async def scenario(client, service):
        response = await client.post(
            "/api/tianyi/installed/update",
            data="{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status == 400
        payload = await response.json()
        assert payload["status"] == "error"
        assert service.calls == []

    asyncio.run(_with_client(scenario))


def test_http_post_installed_update_wraps_service_error():
    async def scenario(client, service):
        service.fail = RuntimeError("游戏更新失败")
        response = await client.post("/api/tianyi/installed/update", json={"game_id": "g8"})
        assert response.status == 400
        payload = await response.json()
        assert payload["status"] == "error"
        assert "游戏更新失败" in payload["message"]

    asyncio.run(_with_client(scenario))


# ---------------------------------------------------------------------------
# 路由注册与安全中间件边界
# ---------------------------------------------------------------------------


def test_setup_routes_registers_installed_update_routes():
    async def scenario(client, _service):
        routes = {
            (route.method, route.resource.canonical)
            for route in client.server.app.router.routes()
            if route.resource is not None
        }
        assert ("GET", "/api/tianyi/installed/updates") in routes
        assert ("POST", "/api/tianyi/installed/update") in routes
        assert callable(tianyi_http.handle_installed_updates)
        assert callable(tianyi_http.handle_installed_update)

    asyncio.run(_with_client(scenario))


def test_installed_update_routes_stay_behind_cors_middleware():
    """新路由不新增安全豁免：跨站来源被拒，允许来源正常执行。"""

    async def scenario(client, service):
        port = int(client.port)

        evil_get = await client.get(
            "/api/tianyi/installed/updates",
            headers={"Origin": "https://evil.example.com"},
        )
        assert evil_get.status == 403
        assert service.calls == []

        cross_post = await client.post(
            "/api/tianyi/installed/update",
            json={"game_id": "g1"},
            headers={"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_post.status == 403
        assert service.calls == []

        foreign_port_post = await client.post(
            "/api/tianyi/installed/update",
            json={"game_id": "g1"},
            headers={"Origin": "http://127.0.0.1:6000"},
        )
        assert foreign_port_post.status == 403
        assert service.calls == []

        allowed = await client.post(
            "/api/tianyi/installed/update",
            json={"game_id": "g1"},
            headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        assert allowed.status == 200
        assert allowed.headers.get("Access-Control-Allow-Origin") == f"http://127.0.0.1:{port}"
        assert service.calls[-1] == ("update_installed_game", ("g1",), {})

    asyncio.run(_with_client(scenario, secured=True))
