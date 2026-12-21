"""目录链接健康（Web 公共端点）：客户端校验、缓存、flow 与 callable 契约。

覆盖：
- 200 响应（t/b/q 多状态、items=[]、无 error/url 字段）；
- 500/404/429/坏 JSON/非 ok/字段不合法/超时/网络失败 → available:false，不抛异常；
- 成功缓存 5 分钟、失败缓存 45 秒、LRU 上限 200、fresh 绕过缓存、缓存按 base 隔离；
- game_id 校验（空/控制字符/>200）、payload 的字段与状态白名单；
- CatalogHealthFlowMixin 的 API base 解析（catalog_url > 默认目录地址）；
- main.Plugin.get_tianyi_catalog_link_health 的 {status,message,data} 外壳、
  payload dict/str 兼容、非法 id、服务异常兜底；
- 静态边界：flow 不 import tianyi_service、mixin 已被 TianyiService 继承。
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest
from aiohttp import web

import catalog_health_client
import catalog_health_flow
import community_client
import config
import main
from tianyi_service import TianyiService

LINK_HEALTH_PATH = "/api/catalog/link-health"


# ---------------------------------------------------------------------------
# 本地 aiohttp stub / 假时钟 / 假服务
# ---------------------------------------------------------------------------


class _HealthServer:
    """本地 aiohttp 测试服务：GET /api/catalog/link-health。"""

    def __init__(self, handler: Callable[[web.Request], Any]) -> None:
        self.handler = handler
        self.requests: List[web.Request] = []
        self.runner: Optional[web.AppRunner] = None
        self.base = ""

    async def __aenter__(self) -> "_HealthServer":
        app = web.Application()

        async def _wrapped(request: web.Request) -> web.StreamResponse:
            self.requests.append(request)
            return await self.handler(request)

        app.router.add_get(LINK_HEALTH_PATH, _wrapped)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = self.runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self.runner is not None:
            await self.runner.cleanup()


class _Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


def _json_handler(payload: Dict[str, Any], *, status: int = 200, headers: Optional[Dict[str, str]] = None):
    async def handler(request: web.Request) -> web.Response:
        return web.json_response(payload, status=status, headers=headers or {})

    return handler


def _item(server: str = "t", status: str = "ok", **extra: Any) -> Dict[str, Any]:
    base = {
        "server": server,
        "status": status,
        "checked_at": "2026-12-17T10:00:00Z",
        "imported_at": 1797000000,
    }
    base.update(extra)
    return base


def _ok_payload(items: List[Dict[str, Any]], game_id: str = "123", fetched_at: int = 1797000123) -> Dict[str, Any]:
    return {"ok": True, "game_id": game_id, "items": items, "fetched_at": fetched_at}


def _service(catalog_url: str = "https://example.test/catalog.csv", client: Any = None) -> TianyiService:
    service = object.__new__(TianyiService)
    service.store = SimpleNamespace(settings=SimpleNamespace(catalog_url=catalog_url))
    if client is not None:
        service._catalog_health_client_instance = client
    return service


class _FakeHealthService:
    def __init__(self, result: Optional[Dict[str, Any]] = None, error: Optional[Exception] = None) -> None:
        self.result = result if result is not None else {
            "game_id": "123",
            "items": [_item("t", "ok"), _item("b", "alive_pwd_unverified")],
            "available": True,
            "fetched_at": 1797000123,
            "cached": False,
        }
        self.error = error
        self.calls: List[tuple] = []

    async def get_catalog_link_health(self, game_id: str, fresh: bool = False) -> Dict[str, Any]:
        self.calls.append((game_id, fresh))
        if self.error is not None:
            raise self.error
        return self.result


def _plugin(service: Any) -> main.Plugin:
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


@pytest.fixture(autouse=True)
def _reset_default_health_client():
    catalog_health_client.reset_default_client()
    try:
        yield
    finally:
        catalog_health_client.reset_default_client()


# ---------------------------------------------------------------------------
# 字段与状态校验（纯函数）
# ---------------------------------------------------------------------------


def test_normalize_game_id_validation() -> None:
    assert catalog_health_client.normalize_game_id(" 123 ") == "123"
    assert catalog_health_client.normalize_game_id("PS2CH148(1)") == "PS2CH148(1)"
    assert catalog_health_client.normalize_game_id("3ds_3dsch001") == "3ds_3dsch001"
    assert catalog_health_client.normalize_game_id(None) == ""
    assert catalog_health_client.normalize_game_id("") == ""
    assert catalog_health_client.normalize_game_id("   ") == ""
    assert catalog_health_client.normalize_game_id(123) == "123"
    assert catalog_health_client.normalize_game_id(True) == ""
    assert catalog_health_client.normalize_game_id("bad\nid") == ""
    assert catalog_health_client.normalize_game_id("bad\x00id") == ""
    assert catalog_health_client.normalize_game_id("x" * 200) == "x" * 200
    assert catalog_health_client.normalize_game_id("x" * 201) == ""


@pytest.mark.parametrize("status", sorted(catalog_health_client.HEALTH_STATUSES))
def test_all_whitelisted_statuses_are_accepted(status: str) -> None:
    item = catalog_health_client.normalize_health_item(_item("b", status))
    assert item is not None and item["status"] == status


@pytest.mark.parametrize("status", ["", "bogus", "ok?", None, 3, "dead;rm -rf"])
def test_unknown_or_malformed_statuses_are_dropped(status: Any) -> None:
    assert catalog_health_client.normalize_health_item(_item("t", status)) is None


def test_missing_pwd_status_is_kept_and_not_dropped() -> None:
    """Web 1.85.2 起 checker 会输出 missing_pwd；客户端必须保留该合法状态，不能当未知状态丢弃。"""
    assert "missing_pwd" in catalog_health_client.HEALTH_STATUSES
    raw = _item("b", "missing_pwd", error="链接可打开，但目录缺少提取码", url="https://secret.example/x")
    item = catalog_health_client.normalize_health_item(raw)
    assert item == {
        "server": "b",
        "status": "missing_pwd",
        "checked_at": "2026-12-17T10:00:00Z",
        "imported_at": 1797000000,
    }
    assert "error" not in item and "url" not in item
    assert catalog_health_client.normalize_status(" MIssing_PWD ") == "missing_pwd"
    items = catalog_health_client.normalize_health_items([_item("b", "missing_pwd"), _item("t", "ok")])
    assert [entry["status"] for entry in items] == ["missing_pwd", "ok"]


def test_normalize_health_item_only_keeps_four_contract_fields() -> None:
    raw = _item(
        "t",
        "dead",
        error="SECRET ERROR TEXT",
        url="https://secret.example/share",
        pwd="abcd",
        report_url="https://secret.example/report",
        extra="x",
    )
    item = catalog_health_client.normalize_health_item(raw)
    assert item == {
        "server": "t",
        "status": "dead",
        "checked_at": "2026-12-17T10:00:00Z",
        "imported_at": 1797000000,
    }
    assert "error" not in item and "url" not in item


def test_normalize_checked_at_accepts_iso_null_and_epoch() -> None:
    assert catalog_health_client.normalize_checked_at("2026-12-17T10:00:00Z") == "2026-12-17T10:00:00Z"
    assert catalog_health_client.normalize_checked_at("2026-12-17T10:00:00+08:00") == "2026-12-17T10:00:00+08:00"
    assert catalog_health_client.normalize_checked_at(None) is None
    assert catalog_health_client.normalize_checked_at("") is None
    assert catalog_health_client.normalize_checked_at("not-a-date") is None
    assert catalog_health_client.normalize_checked_at("x" * 100) is None
    assert catalog_health_client.normalize_checked_at(1797000000) == "2026-12-11T14:40:00Z"


def test_normalize_health_items_filters_duplicates_and_bad_entries() -> None:
    items = catalog_health_client.normalize_health_items(
        [
            _item("t", "ok", error="leak"),
            _item("t", "dead"),  # 同 server 只保留第一条
            _item("b", "alive_pwd_unverified"),
            _item("q", "bogus"),  # 未知状态丢弃
            {"server": "q", "status": "ok", "checked_at": "bad", "imported_at": "bad"},
            {"server": "../../etc", "status": "ok"},
            "not-a-dict",
            None,
        ]
    )
    assert [item["server"] for item in items] == ["t", "b", "q"]
    assert items[0]["status"] == "ok"
    assert items[2]["checked_at"] is None and items[2]["imported_at"] == 0
    assert all(set(item) == {"server", "status", "checked_at", "imported_at"} for item in items)


def test_normalize_health_items_truncates_to_limit() -> None:
    raw = [{"server": f"s{i}", "status": "ok"} for i in range(100)]
    items = catalog_health_client.normalize_health_items(raw)
    assert len(items) == catalog_health_client.MAX_HEALTH_ITEMS


def test_normalize_health_payload_contract() -> None:
    good = catalog_health_client.normalize_health_payload(_ok_payload([_item("q", "blocked")]), "123")
    assert good["ok"] is True
    assert good["items"][0]["server"] == "q"
    assert good["fetched_at"] == 1797000123

    # fetched_at 非法/缺失时回退到当前时间（非零整数）。
    fallback = catalog_health_client.normalize_health_payload(
        {"ok": True, "game_id": "123", "items": []}, "123", now=1700000000
    )
    assert fallback == {"ok": True, "items": [], "fetched_at": 1700000000}

    assert catalog_health_client.normalize_health_payload([], "123")["ok"] is False
    assert catalog_health_client.normalize_health_payload({"ok": False, "message": "x"}, "123")["ok"] is False
    assert catalog_health_client.normalize_health_payload({"ok": True, "game_id": "other", "items": []}, "123")["ok"] is False
    assert catalog_health_client.normalize_health_payload({"ok": True, "game_id": "123", "items": {}}, "123")["ok"] is False
    assert catalog_health_client.normalize_health_payload({"ok": True, "game_id": "123"}, "123")["ok"] is False


# ---------------------------------------------------------------------------
# 本地 aiohttp 服务：真实 HTTP 请求
# ---------------------------------------------------------------------------


def test_http_success_orders_and_filters_fields() -> None:
    async def scenario() -> None:
        payload = _ok_payload(
            [
                _item("t", "ok", error="should-not-leak", url="https://leak.example/x"),
                _item("b", "alive_pwd_unverified", error="also-secret"),
                _item("q", "dead", url="https://leak.example/y"),
            ],
            fetched_at=1797000999,
        )
        async with _HealthServer(_json_handler(payload)) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("123", base_url=server.base)
            assert result["available"] is True
            assert result["cached"] is False
            assert result["game_id"] == "123"
            assert result["fetched_at"] == 1797000999
            assert [item["server"] for item in result["items"]] == ["t", "b", "q"]
            assert [item["status"] for item in result["items"]] == ["ok", "alive_pwd_unverified", "dead"]
            for item in result["items"]:
                assert set(item) == {"server", "status", "checked_at", "imported_at"}
            assert "error" not in json.dumps(result) and "leak.example" not in json.dumps(result)

            request = server.requests[0]
            assert request.path == LINK_HEALTH_PATH
            assert request.query.get("game_id") == "123"
            # GET 查询，无鉴权头 / 无 body。
            assert request.method == "GET"
            assert request.headers.get("Authorization") is None

    asyncio.run(scenario())


def test_http_empty_items_is_available_true() -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([], game_id="999", fetched_at=1797000000))) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("999", base_url=server.base)
            assert result == {
                "game_id": "999",
                "items": [],
                "available": True,
                "fetched_at": 1797000000,
                "cached": False,
            }

    asyncio.run(scenario())


def test_http_request_encodes_special_game_id() -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([], game_id="PS2CH148(1)"))) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("PS2CH148(1)", base_url=server.base)
            assert result["available"] is True
            assert server.requests[0].query.get("game_id") == "PS2CH148(1)"

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [500, 404, 403, 502])
def test_http_error_statuses_are_silent_failures(status: int) -> None:
    async def scenario() -> None:
        async with _HealthServer(
            _json_handler({"ok": False, "message": "server secret detail"}, status=status)
        ) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("123", base_url=server.base)
            assert result["available"] is False
            assert result["items"] == []
            assert result["game_id"] == "123"
            assert isinstance(result["fetched_at"], int) and result["fetched_at"] > 0
            assert result["message"]
            assert "server secret detail" not in result["message"]
            assert "error" not in result and "url" not in result

    asyncio.run(scenario())


def test_http_429_honors_retry_after_in_cache_ttl() -> None:
    async def scenario() -> None:
        calls = {"n": 0}
        clock = _Clock()

        async def handler(request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.json_response(
                {"ok": False, "message": "rate limited"},
                status=429,
                headers={"Retry-After": "60"},
            )

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient(clock=clock)
            first = await client.get_game_link_health("123", base_url=server.base)
            assert first["available"] is False
            assert "限流" in first["message"]
            clock.advance(50)  # 超过默认 45s，但未到 Retry-After 60s
            again = await client.get_game_link_health("123", base_url=server.base)
            assert again["available"] is False
            assert calls["n"] == 1
            clock.advance(11)
            await client.get_game_link_health("123", base_url=server.base)
            assert calls["n"] == 2

    asyncio.run(scenario())


def test_http_bad_json_is_failure() -> None:
    async def scenario() -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.Response(text="<html>not json</html>", content_type="text/html", status=200)

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("123", base_url=server.base)
            assert result["available"] is False
            assert result["items"] == []
            assert "解析" in result["message"]

    asyncio.run(scenario())


def test_http_ok_false_payload_is_failure() -> None:
    async def scenario() -> None:
        async with _HealthServer(
            _json_handler({"ok": False, "message": "game not found", "error": "secret"})
        ) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("123", base_url=server.base)
            assert result["available"] is False
            assert result["items"] == []
            assert "game not found" in result["message"]
            assert "secret" not in result["message"]

    asyncio.run(scenario())


def test_http_timeout_is_failure() -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def handler(request: web.Request) -> web.Response:
            await release.wait()
            return web.json_response(_ok_payload([]))

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient(timeout=0.15)
            started = time.monotonic()
            try:
                result = await client.get_game_link_health("123", base_url=server.base)
                elapsed = time.monotonic() - started
            finally:
                release.set()
            assert result["available"] is False
            assert result["items"] == []
            assert "超时" in result["message"]
            assert elapsed < 2.0

    asyncio.run(scenario())


def test_connection_refused_is_failure() -> None:
    async def scenario() -> None:
        # 先取一个端口再关掉服务：连接会被拒绝。
        async with _HealthServer(_json_handler(_ok_payload([]))) as server:
            base = server.base
        client = catalog_health_client.CatalogLinkHealthClient(timeout=1.0)
        result = await client.get_game_link_health("123", base_url=base)
        assert result["available"] is False
        assert result["items"] == []
        assert result["message"]

    asyncio.run(scenario())


def test_http_invalid_items_are_filtered_not_leaked() -> None:
    async def scenario() -> None:
        payload = _ok_payload(
            [
                _item("t", "ok", error="secret"),
                _item("b", "not-a-status"),
                {"server": "q", "status": "dead", "checked_at": 1797000000, "imported_at": "12"},
                {"server": "x", "status": "error", "checked_at": "bad", "imported_at": None},
                {"server": "t", "status": "dead"},
            ]
        )
        async with _HealthServer(_json_handler(payload)) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("123", base_url=server.base)
            assert result["available"] is True
            assert [item["server"] for item in result["items"]] == ["t", "q", "x"]
            assert result["items"][1]["imported_at"] == 12
            assert result["items"][1]["checked_at"] == "2026-12-11T14:40:00Z"
            assert result["items"][2]["checked_at"] is None
            assert "secret" not in json.dumps(result)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 缓存：TTL / 失败缓存 / LRU / fresh
# ---------------------------------------------------------------------------


def test_success_cache_hit_and_ttl() -> None:
    async def scenario() -> None:
        clock = _Clock()
        calls = {"n": 0}

        async def handler(request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.json_response(_ok_payload([_item("t", "ok")], fetched_at=1797000000))

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient(clock=clock)
            first = await client.get_game_link_health("123", base_url=server.base)
            assert first["cached"] is False and calls["n"] == 1
            hit = await client.get_game_link_health("123", base_url=server.base)
            assert hit["cached"] is True and calls["n"] == 1
            assert hit["items"] == first["items"] and hit["fetched_at"] == first["fetched_at"]

            clock.advance(catalog_health_client.CACHE_TTL_SECONDS - 1)
            still = await client.get_game_link_health("123", base_url=server.base)
            assert still["cached"] is True and calls["n"] == 1

            clock.advance(2)
            after = await client.get_game_link_health("123", base_url=server.base)
            assert after["cached"] is False and calls["n"] == 2
            assert catalog_health_client.CACHE_TTL_SECONDS == 300.0

    asyncio.run(scenario())


def test_failure_cache_ttl_and_retry() -> None:
    async def scenario() -> None:
        clock = _Clock()
        calls = {"n": 0}

        async def handler(request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.Response(status=500)

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient(clock=clock)
            first = await client.get_game_link_health("123", base_url=server.base)
            assert first["available"] is False and calls["n"] == 1
            cached_failure = await client.get_game_link_health("123", base_url=server.base)
            assert cached_failure["available"] is False and calls["n"] == 1
            assert "cached" not in cached_failure
            assert cached_failure["message"] == first["message"]
            clock.advance(catalog_health_client.FAILURE_CACHE_TTL_SECONDS - 1)
            await client.get_game_link_health("123", base_url=server.base)
            assert calls["n"] == 1
            clock.advance(2)
            await client.get_game_link_health("123", base_url=server.base)
            assert calls["n"] == 2
            assert 30.0 <= catalog_health_client.FAILURE_CACHE_TTL_SECONDS <= 60.0

    asyncio.run(scenario())


def test_fresh_bypasses_cache_and_refreshes() -> None:
    async def scenario() -> None:
        clock = _Clock()
        calls = {"n": 0}

        async def handler(request: web.Request) -> web.Response:
            calls["n"] += 1
            return web.json_response(_ok_payload([_item("t", "ok")], fetched_at=1797000000 + calls["n"]))

        async with _HealthServer(handler) as server:
            client = catalog_health_client.CatalogLinkHealthClient(clock=clock)
            first = await client.get_game_link_health("123", base_url=server.base)
            fresh = await client.get_game_link_health("123", base_url=server.base, fresh=True)
            assert first["cached"] is False and fresh["cached"] is False
            assert calls["n"] == 2
            assert fresh["fetched_at"] == 1797000002
            hit = await client.get_game_link_health("123", base_url=server.base)
            assert hit["cached"] is True and hit["fetched_at"] == 1797000002

    asyncio.run(scenario())


def test_cache_is_isolated_by_api_base() -> None:
    async def scenario() -> None:
        calls = {"a": 0, "b": 0}

        async def handler_a(request: web.Request) -> web.Response:
            calls["a"] += 1
            return web.json_response(_ok_payload([_item("t", "ok")], fetched_at=1))

        async def handler_b(request: web.Request) -> web.Response:
            calls["b"] += 1
            return web.json_response(_ok_payload([_item("b", "dead")], fetched_at=2))

        async with _HealthServer(handler_a) as server_a, _HealthServer(handler_b) as server_b:
            client = catalog_health_client.CatalogLinkHealthClient()
            a = await client.get_game_link_health("123", base_url=server_a.base)
            b = await client.get_game_link_health("123", base_url=server_b.base)
            assert a["items"][0]["server"] == "t" and b["items"][0]["server"] == "b"
            assert calls == {"a": 1, "b": 1}
            await client.get_game_link_health("123", base_url=server_a.base)
            await client.get_game_link_health("123", base_url=server_b.base)
            assert calls == {"a": 1, "b": 1}

    asyncio.run(scenario())


def test_lru_eviction_and_limit(monkeypatch) -> None:
    calls: List[str] = []

    async def fake_fetch(game_id: str, *, base_url: str, timeout: float = 8.0) -> Dict[str, Any]:
        calls.append(game_id)
        return {"ok": True, "items": [_item("t", "ok")], "fetched_at": 1000}

    monkeypatch.setattr(catalog_health_client, "fetch_game_link_health", fake_fetch)
    clock = _Clock()
    client = catalog_health_client.CatalogLinkHealthClient(max_entries=2, clock=clock)

    async def scenario() -> None:
        await client.get_game_link_health("g1", base_url="http://stub")
        await client.get_game_link_health("g2", base_url="http://stub")
        hit = await client.get_game_link_health("g1", base_url="http://stub")  # g1 变成最近使用
        assert hit["cached"] is True and calls == ["g1", "g2"]
        await client.get_game_link_health("g3", base_url="http://stub")  # 淘汰 g2
        assert client.cache_size == 2
        assert (await client.get_game_link_health("g1", base_url="http://stub"))["cached"] is True
        assert calls == ["g1", "g2", "g3"]
        evicted = await client.get_game_link_health("g2", base_url="http://stub")
        assert evicted["cached"] is False
        assert calls == ["g1", "g2", "g3", "g2"]
        client.clear_cache()
        assert client.cache_size == 0

    asyncio.run(scenario())
    assert catalog_health_client.CACHE_MAX_ENTRIES == 200


def test_cache_lru_never_exceeds_200_entries(monkeypatch) -> None:
    async def fake_fetch(game_id: str, *, base_url: str, timeout: float = 8.0) -> Dict[str, Any]:
        return {"ok": True, "items": [], "fetched_at": 1000}

    monkeypatch.setattr(catalog_health_client, "fetch_game_link_health", fake_fetch)
    client = catalog_health_client.CatalogLinkHealthClient(clock=_Clock())

    async def scenario() -> None:
        for index in range(205):
            await client.get_game_link_health(f"g{index}", base_url="http://stub")
        assert client.cache_size == 200

    asyncio.run(scenario())


def test_invalid_id_never_hits_network_or_cache() -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([]))) as server:
            client = catalog_health_client.CatalogLinkHealthClient()
            result = await client.get_game_link_health("", base_url=server.base)
            assert result["available"] is False
            assert result["items"] == []
            assert result["message"] == "游戏 ID 无效"
            assert server.requests == []
            assert client.cache_size == 0

    asyncio.run(scenario())


def test_missing_base_returns_failure_without_network() -> None:
    async def scenario() -> None:
        client = catalog_health_client.CatalogLinkHealthClient()
        result = await client.get_game_link_health("123", base_url="")
        assert result["available"] is False
        assert result["items"] == []
        assert "目录地址" in result["message"]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# CatalogHealthFlowMixin：base 解析 / 失败降级 / 默认客户端缓存复用
# ---------------------------------------------------------------------------


def test_flow_resolves_base_from_catalog_url_and_returns_items() -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([_item("b", "ok")]))) as server:
            service = _service(catalog_url=f"{server.base}/catalog.csv")
            assert service._catalog_health_base_url() == server.base
            result = await service.get_catalog_link_health("123")
            assert result["available"] is True
            assert result["items"] == [
                {
                    "server": "b",
                    "status": "ok",
                    "checked_at": "2026-12-17T10:00:00Z",
                    "imported_at": 1797000000,
                }
            ]
            assert result["cached"] is False
            assert server.requests[0].query.get("game_id") == "123"

            again = await service.get_catalog_link_health("123")
            assert again["cached"] is True
            assert len(server.requests) == 1

    asyncio.run(scenario())


def test_flow_falls_back_to_default_catalog_url(monkeypatch) -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([]))) as server:
            monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", f"{server.base}/catalog.csv")
            service = _service(catalog_url="")
            assert service._catalog_health_base_url() == server.base
            result = await service.get_catalog_link_health("123")
            assert result["available"] is True

    asyncio.run(scenario())


def test_flow_invalid_game_id_returns_readable_failure_without_request() -> None:
    async def scenario() -> None:
        async with _HealthServer(_json_handler(_ok_payload([]))) as server:
            service = _service(catalog_url=f"{server.base}/catalog.csv")
            empty = await service.get_catalog_link_health("")
            assert empty["available"] is False and empty["items"] == []
            assert empty["message"] == "缺少游戏 ID"
            invalid = await service.get_catalog_link_health("bad\nid")
            assert invalid["available"] is False
            assert invalid["message"] == "游戏 ID 无效"
            assert server.requests == []

    asyncio.run(scenario())


def test_flow_network_failure_does_not_raise() -> None:
    async def scenario() -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.Response(status=500)

        async with _HealthServer(handler) as server:
            service = _service(catalog_url=f"{server.base}/catalog.csv")
            result = await service.get_catalog_link_health("123")
            assert result["available"] is False
            assert result["items"] == []
            assert result["game_id"] == "123"
            assert result["message"]
            assert isinstance(result["fetched_at"], int)

    asyncio.run(scenario())


def test_flow_uses_injected_client() -> None:
    async def scenario() -> None:
        calls: List[tuple] = []

        class _Client:
            async def get_game_link_health(self, game_id: str, *, base_url: str = "", fresh: bool = False):
                calls.append((game_id, base_url, fresh))
                return {
                    "game_id": game_id,
                    "items": [],
                    "available": True,
                    "fetched_at": 1,
                    "cached": False,
                }

        service = _service(catalog_url="https://example.test/catalog.csv", client=_Client())
        result = await service.get_catalog_link_health(" 42 ", fresh=True)
        assert result["available"] is True
        assert calls == [("42", "https://example.test", True)]

    asyncio.run(scenario())


def test_community_client_base_and_health_share_resolution() -> None:
    assert community_client.resolve_api_base("https://example.test/catalog.csv") == "https://example.test"
    assert community_client.resolve_api_base("") == community_client.resolve_api_base("")


# ---------------------------------------------------------------------------
# main.Plugin.get_tianyi_catalog_link_health callable 外壳
# ---------------------------------------------------------------------------


def test_callable_success_dict_payload() -> None:
    service = _FakeHealthService()
    plugin = _plugin(service)

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"}))

    assert result["status"] == "success"
    assert result["data"] is service.result
    assert result["message"] == ""
    assert service.calls == [("123", False)]


def test_callable_success_string_payload_and_keyword() -> None:
    service = _FakeHealthService()
    plugin = _plugin(service)

    by_str = asyncio.run(plugin.get_tianyi_catalog_link_health(payload="456"))
    assert by_str["status"] == "success"
    assert service.calls[-1] == ("456", False)

    by_kw = asyncio.run(plugin.get_tianyi_catalog_link_health(game_id="789"))
    assert by_kw["status"] == "success"
    assert service.calls[-1] == ("789", False)

    dict_wins = asyncio.run(
        plugin.get_tianyi_catalog_link_health(payload={"game_id": "111"}, game_id="222")
    )
    assert dict_wins["status"] == "success"
    assert service.calls[-1] == ("111", False)


def test_callable_fresh_payload_dict_and_bool() -> None:
    service = _FakeHealthService()
    plugin = _plugin(service)

    asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123", "fresh": True}))
    assert service.calls[-1] == ("123", True)
    asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123", "fresh": "true"}))
    assert service.calls[-1] == ("123", True)
    asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123", "fresh": "0"}))
    assert service.calls[-1] == ("123", False)
    asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"}, fresh=True))
    assert service.calls[-1] == ("123", True)


@pytest.mark.parametrize("value", ["", "   ", None])
def test_callable_empty_game_id_is_readable_error(value: Any) -> None:
    service = _FakeHealthService()
    plugin = _plugin(service)

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": value}))

    assert result["status"] == "error"
    assert result["message"] == "缺少游戏 ID"
    assert result["data"]["available"] is False
    assert result["data"]["items"] == []
    assert "缺少游戏 ID" in result["data"]["message"]
    assert service.calls == []


@pytest.mark.parametrize("value", ["bad\nid", "x" * 201, "bad\x00id"])
def test_callable_invalid_game_id_is_readable_error(value: str) -> None:
    service = _FakeHealthService()
    plugin = _plugin(service)

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": value}))

    assert result["status"] == "error"
    assert result["message"] == "游戏 ID 无效"
    assert result["data"]["available"] is False and result["data"]["items"] == []
    assert service.calls == []


def test_callable_available_false_data_is_success_envelope_with_message() -> None:
    failure = {
        "game_id": "123",
        "items": [],
        "available": False,
        "fetched_at": 1797000000,
        "message": "链接健康查询超时",
    }
    service = _FakeHealthService(result=failure)
    plugin = _plugin(service)

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"}))

    assert result["status"] == "success"
    assert result["message"] == "链接健康查询超时"
    assert result["data"] == failure


def test_callable_service_exception_returns_error_with_safe_data() -> None:
    service = _FakeHealthService(error=RuntimeError("boom unexpected"))
    plugin = _plugin(service)

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"}))

    assert result["status"] == "error"
    assert "boom unexpected" in result["message"]
    assert result["data"]["available"] is False
    assert result["data"]["items"] == []
    assert result["data"]["game_id"] == "123"
    assert isinstance(result["data"]["fetched_at"], int)


def test_callable_missing_service_returns_error_not_raise() -> None:
    plugin = main.Plugin()
    plugin.tianyi_service = None

    result = asyncio.run(plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"}))

    assert result["status"] == "error"
    assert result["data"]["available"] is False


def test_callable_end_to_end_with_real_flow_and_local_server() -> None:
    async def scenario() -> None:
        async with _HealthServer(
            _json_handler(_ok_payload([_item("t", "ok"), _item("b", "alive_pwd_unverified")]))
        ) as server:
            service = _service(catalog_url=f"{server.base}/catalog.csv")
            plugin = _plugin(service)
            result = await plugin.get_tianyi_catalog_link_health(payload={"game_id": "123"})
            assert result["status"] == "success"
            assert result["data"]["available"] is True
            assert [item["status"] for item in result["data"]["items"]] == ["ok", "alive_pwd_unverified"]

            bad = await plugin.get_tianyi_catalog_link_health(payload="")
            assert bad["status"] == "error" and bad["message"] == "缺少游戏 ID"
            assert len(server.requests) == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 静态边界 / 接线契约
# ---------------------------------------------------------------------------


def test_mixin_is_inherited_and_methods_exist() -> None:
    assert catalog_health_flow.CatalogHealthFlowMixin in TianyiService.__mro__
    assert callable(getattr(TianyiService, "get_catalog_link_health", None))
    assert callable(getattr(main.Plugin, "get_tianyi_catalog_link_health", None))

    import inspect

    signature = inspect.signature(main.Plugin.get_tianyi_catalog_link_health)
    assert "payload" in signature.parameters
    assert "game_id" in signature.parameters


def test_flow_does_not_import_tianyi_service_and_client_uses_shared_tls() -> None:
    from pathlib import Path

    py_modules = Path(__file__).resolve().parent.parent / "py_modules"
    flow_source = (py_modules / "catalog_health_flow.py").read_text(encoding="utf-8")
    client_source = (py_modules / "catalog_health_client.py").read_text(encoding="utf-8")
    for forbidden_import in ("import tianyi_service", "from tianyi_service"):
        assert forbidden_import not in flow_source
        assert forbidden_import not in client_source
    assert "build_tls_context" in client_source
    assert "community_client.resolve_api_base" in flow_source
    assert LINK_HEALTH_PATH in client_source
    # 只读：不得出现目录写操作 / 下载 / 安装调用。
    for forbidden in ("update_catalog_csv", "import_catalog_csv", "start_install", "POST", "PUT", "DELETE"):
        assert forbidden not in client_source, forbidden
        assert forbidden not in flow_source, forbidden


def test_main_imports_health_client_module() -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "import catalog_health_client" in source
    assert "async def get_tianyi_catalog_link_health(" in source
    assert "catalog_health_client.normalize_game_id" in source
