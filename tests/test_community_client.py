"""共享评论客户端 + 服务端/本机回退测试。

用假 aiohttp 模块和假 HTTP 响应，不联网。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

import community_client
import config
import game_community
from tianyi_service import TianyiService


# ---------------------------------------------------------------------------
# 假 aiohttp / 假 HTTP
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status: int = 200, payload=None, error=None):
        self.status = status
        self._payload = payload
        self._error = error

    async def json(self, content_type=None):
        if self._error is not None:
            raise self._error
        return self._payload


class _FakeRequest:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    def __init__(self, fake_aiohttp, **kwargs):
        self._fake = fake_aiohttp
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def request(self, method, url, *, params=None, json=None):
        self._fake.calls.append(
            {"method": method, "url": url, "params": params, "json": json}
        )
        if isinstance(self._fake.response, Exception):
            raise self._fake.response
        return _FakeRequest(self._fake.response)


class _FakeAiohttp:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.session_kwargs = []

    def ClientTimeout(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def TCPConnector(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def ClientSession(self, **kwargs):
        self.session_kwargs.append(kwargs)
        return _FakeSession(self, **kwargs)


def _install_fake(monkeypatch, response) -> _FakeAiohttp:
    fake = _FakeAiohttp(response)
    monkeypatch.setattr(community_client, "aiohttp", fake)
    monkeypatch.setattr(community_client, "build_tls_context", lambda: "test-ssl")
    return fake


def _empty_community(game_id: str = "g1", **overrides) -> dict:
    payload = {
        "ok": True,
        "game_id": game_id,
        "likes": 0,
        "dislikes": 0,
        "my_reaction": "",
        "comments": [],
        "total_comments": 0,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


def test_resolve_api_base_from_catalog_url_and_default():
    assert community_client.resolve_api_base("https://host:8443/a/catalog.csv") == "https://host:8443"
    assert community_client.resolve_api_base("http://1.2.3.4:8088/catalog.csv?x=1") == "http://1.2.3.4:8088"
    assert community_client.resolve_api_base("not-a-url") == _default_base()
    assert community_client.resolve_api_base("") == _default_base()


def _default_base() -> str:
    parsed = urlparse(config.DEFAULT_CATALOG_CSV_URL)
    return f"{parsed.scheme}://{parsed.netloc}"


def test_fetch_game_community_success(monkeypatch):
    payload = _empty_community("g 1", likes=2)
    fake = _install_fake(monkeypatch, _FakeResponse(payload=payload))

    result = asyncio.run(
        community_client.fetch_game_community(
            "g 1",
            "dev-1",
            base_url="https://catalog.example.com/path/catalog.csv",
        )
    )

    assert result == payload
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://catalog.example.com/api/community/game/g%201"
    assert call["params"] == {"device_id": "dev-1", "sort": "latest"}
    assert call["json"] is None
    assert fake.session_kwargs[0]["timeout"].total == community_client.REQUEST_TIMEOUT_SECONDS


def test_fetch_404_returns_none(monkeypatch):
    _install_fake(monkeypatch, _FakeResponse(status=404, payload={"ok": False}))
    assert asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example")
    ) is None


def test_network_error_returns_none(monkeypatch):
    _install_fake(monkeypatch, OSError("network down"))
    assert asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example")
    ) is None


def test_invalid_json_or_payload_returns_none(monkeypatch):
    _install_fake(monkeypatch, _FakeResponse(error=ValueError("bad json")))
    assert asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example")
    ) is None

    _install_fake(monkeypatch, _FakeResponse(payload={"ok": False}))
    assert asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example")
    ) is None

    _install_fake(monkeypatch, _FakeResponse(payload=["not", "a", "dict"]))
    assert asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example")
    ) is None


def test_reaction_posts_validated_body(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_empty_community(my_reaction="like", likes=1)))

    result = asyncio.run(
        community_client.react_game_community(
            "g1", "dev-1", "LIKE", base_url="https://x.example"
        )
    )

    assert result["my_reaction"] == "like"
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://x.example/api/community/game/g1/reaction"
    assert call["json"] == {"device_id": "dev-1", "reaction": "like"}


def test_invalid_reaction_skips_request(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_empty_community()))
    assert asyncio.run(
        community_client.react_game_community(
            "g1", "dev", "angry", base_url="https://x.example"
        )
    ) is None
    assert fake.calls == []


def test_add_comment_posts_author_and_text(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_empty_community(total_comments=1)))

    result = asyncio.run(
        community_client.add_game_comment(
            "g1", "dev-1", " 玩家 ", "  很好玩  ", base_url="https://x.example"
        )
    )

    assert result["total_comments"] == 1
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://x.example/api/community/game/g1/comments"
    assert call["json"] == {"device_id": "dev-1", "author": "玩家", "text": "很好玩"}


def test_empty_comment_skips_request(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_empty_community()))
    assert asyncio.run(
        community_client.add_game_comment("g1", "dev", "我", "   ", base_url="https://x.example")
    ) is None
    assert fake.calls == []


def test_delete_comment_encodes_id(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_empty_community()))

    result = asyncio.run(
        community_client.delete_game_comment(
            "c/1", "dev-1", base_url="https://x.example"
        )
    )

    assert result["ok"] is True
    call = fake.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == "https://x.example/api/community/comments/c%2F1"
    assert call["json"] == {"device_id": "dev-1"}


# ---------------------------------------------------------------------------
# 设备 ID 持久化
# ---------------------------------------------------------------------------


def test_device_id_is_stable_and_persisted(tmp_path):
    path = str(tmp_path / "community.json")

    first = game_community.get_device_id(path)
    uuid.UUID(first)  # 合法 uuid4 字符串
    assert game_community.get_device_id(path) == first
    stored = json.loads((tmp_path / "community.json").read_text(encoding="utf-8"))
    assert stored["device_id"] == first

    # 写评论不会覆盖设备 ID
    game_community.add_comment(path, "g1", "hello")
    assert game_community.get_device_id(path) == first
    stored = json.loads((tmp_path / "community.json").read_text(encoding="utf-8"))
    assert stored["device_id"] == first
    assert stored["games"]["g1"]["comments"][0]["text"] == "hello"


def test_device_id_regenerated_when_store_corrupt(tmp_path):
    path = tmp_path / "community.json"
    path.write_text("{broken", encoding="utf-8")
    device_id = game_community.get_device_id(str(path))
    uuid.UUID(device_id)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["device_id"] == device_id


# ---------------------------------------------------------------------------
# TianyiService：远端成功 / 404 回退本机
# ---------------------------------------------------------------------------


def _build_service(tmp_path, monkeypatch) -> TianyiService:
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    service = TianyiService.__new__(TianyiService)
    service.store = SimpleNamespace(
        installed_games=[],
        settings=SimpleNamespace(catalog_url="https://catalog.example.com/catalog.csv"),
    )
    return service


def test_service_prefers_server_response(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)
    captured = {}

    async def fake_fetch(game_id, device_id, *, base_url="", sort="latest", timeout=0):
        captured.update(game_id=game_id, device_id=device_id, base_url=base_url, sort=sort)
        return _empty_community(game_id, likes=7, my_reaction="like")

    async def fake_react(game_id, device_id, reaction, *, base_url="", timeout=0):
        captured["reaction"] = (game_id, device_id, reaction, base_url)
        return _empty_community(game_id, likes=8, my_reaction=reaction)

    monkeypatch.setattr(community_client, "fetch_game_community", fake_fetch)
    monkeypatch.setattr(community_client, "react_game_community", fake_react)

    data = asyncio.run(service.get_game_community("g1"))
    assert data["source"] == "server"
    assert data["offline"] is False
    assert data["likes"] == 7
    assert captured["game_id"] == "g1"
    assert captured["base_url"] == "https://catalog.example.com"
    uuid.UUID(captured["device_id"])

    reacted = asyncio.run(service.react_game_community("g1", "like"))
    assert reacted["source"] == "server"
    assert reacted["offline"] is False
    assert reacted["likes"] == 8
    assert captured["reaction"] == ("g1", captured["device_id"], "like", "https://catalog.example.com")


def test_service_falls_back_to_local_when_server_unavailable(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "fetch_game_community", _none)
    monkeypatch.setattr(community_client, "react_game_community", _none)
    monkeypatch.setattr(community_client, "add_game_comment", _none)
    monkeypatch.setattr(community_client, "delete_game_comment", _none)

    initial = asyncio.run(service.get_game_community("g1"))
    assert initial["source"] == "local"
    assert initial["offline"] is True
    assert initial["total_comments"] == 0

    reacted = asyncio.run(service.react_game_community("g1", "like"))
    assert reacted["source"] == "local"
    assert reacted["offline"] is True
    assert reacted["likes"] == 1
    assert reacted["my_reaction"] == "like"

    commented = asyncio.run(service.add_game_comment("g1", "很好玩", "我"))
    assert commented["source"] == "local"
    assert commented["offline"] is True
    assert commented["total_comments"] == 1
    comment_id = commented["comments"][0]["id"]

    deleted = asyncio.run(service.delete_game_comment("g1", comment_id))
    assert deleted["source"] == "local"
    assert deleted["offline"] is True
    assert deleted["total_comments"] == 0

    # 本地写入确实落盘，下一次回退仍能看到
    persisted = asyncio.run(service.get_game_community("g1"))
    assert persisted["source"] == "local"
    assert persisted["likes"] == 1


def test_service_remote_comment_and_delete(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)
    captured = {}

    async def fake_add(game_id, device_id, author, text, *, base_url="", timeout=0):
        captured["add"] = (game_id, device_id, author, text, base_url)
        return _empty_community(
            game_id,
            total_comments=1,
            comments=[{
                "id": "server-comment-1",
                "author": author,
                "text": text,
                "created_at": 123,
                "mine": True,
            }],
        )

    async def fake_delete(comment_id, device_id, *, base_url="", timeout=0):
        captured["delete"] = (comment_id, device_id, base_url)
        return _empty_community(total_comments=0)

    monkeypatch.setattr(community_client, "add_game_comment", fake_add)
    monkeypatch.setattr(community_client, "delete_game_comment", fake_delete)

    added = asyncio.run(service.add_game_comment("g1", "共享评论", "玩家"))
    assert added["source"] == "server"
    assert added["offline"] is False
    assert added["total_comments"] == 1
    assert added["comments"][0]["id"] == "server-comment-1"
    assert captured["add"][0] == "g1"
    assert captured["add"][2:] == ("玩家", "共享评论", "https://catalog.example.com")

    deleted = asyncio.run(service.delete_game_comment("g1", "server-comment-1"))
    assert deleted["source"] == "server"
    assert deleted["offline"] is False
    assert deleted["total_comments"] == 0
    assert captured["delete"] == ("server-comment-1", captured["add"][1], "https://catalog.example.com")


def test_local_comment_still_works_when_remote_raises(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def _boom(*args, **kwargs):
        raise RuntimeError("server exploded")

    monkeypatch.setattr(community_client, "add_game_comment", _boom)

    data = asyncio.run(service.add_game_comment("g1", "本机也要能写", "我"))
    assert data["source"] == "local"
    assert data["offline"] is True
    assert data["comments"][0]["text"] == "本机也要能写"
