"""社区治理（昵称 / 封禁 / 离线队列 / 评论点赞举报）测试。

覆盖 Web 1.7.0 后端契约：
- TianyiSettings.community_nickname 持久化与 update_settings 校验；
- 评论作者以昵称为准（空昵称时匿名玩家，显式 author 保留）；
- 403 封禁：评论/反应/点赞/举报抛错且不写本机、不入队；
- 网络失败：评论/反应写本机 pending 并入队，远端恢复后 get 时 flush 清空；
- 评论点赞/举报客户端 URL/JSON 与 403 语义；
- main.py 新增 callable 的签名与 payload/返回结构。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from types import SimpleNamespace

import pytest

import community_client
import config
import game_community
import main
from tianyi_service import COMMUNITY_BANNED_MESSAGE, TianyiService
from tianyi_store import (
    TianyiSettings,
    TianyiStateStore,
    clean_community_nickname,
    normalize_community_nickname,
)


# ---------------------------------------------------------------------------
# 假 aiohttp（客户端 URL/JSON 校验，不联网）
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
        self._fake.calls.append({"method": method, "url": url, "params": params, "json": json})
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


def _community_payload(game_id: str = "g1", **overrides) -> dict:
    payload = {
        "ok": True,
        "game_id": game_id,
        "likes": 0,
        "dislikes": 0,
        "my_reaction": "",
        "banned": False,
        "comments": [],
        "total_comments": 0,
    }
    payload.update(overrides)
    return payload


def _comment(comment_id: str = "c1", **overrides) -> dict:
    item = {
        "id": comment_id,
        "author": "玩家",
        "text": "评论",
        "created_at": 100,
        "mine": False,
        "likes": 0,
        "liked": False,
    }
    item.update(overrides)
    return item


# ---------------------------------------------------------------------------
# 设置：community_nickname
# ---------------------------------------------------------------------------


def test_settings_nickname_defaults_and_helpers():
    assert TianyiSettings().community_nickname == ""
    assert normalize_community_nickname("  小\n明\x00  ") == "小 明"
    assert clean_community_nickname("x" * 60) == "x" * 40
    assert clean_community_nickname("   ") == ""


def test_settings_from_dict_nickname_is_sanitized():
    settings = TianyiSettings.from_dict({"community_nickname": "\x00 " + "x" * 50})
    assert len(settings.community_nickname) == 40
    assert "\x00" not in settings.community_nickname
    assert TianyiSettings.from_dict({}).community_nickname == ""
    assert TianyiSettings.from_dict(None).community_nickname == ""


def test_state_store_persists_community_nickname(tmp_path):
    path = str(tmp_path / "state.json")
    store = TianyiStateStore(path)
    store.set_settings(community_nickname="  小 明  ")
    assert store.settings.community_nickname == "小 明"

    reloaded = TianyiStateStore(path)
    reloaded.load()
    assert reloaded.settings.community_nickname == "小 明"
    raw = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert raw["settings"]["community_nickname"] == "小 明"

    # 空值表示匿名，可以覆盖旧昵称。
    store.set_settings(community_nickname="   \n ")
    assert store.settings.community_nickname == ""


def _update_service(tmp_path):
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service._invalidate_panel_cache = lambda **kwargs: None
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path))
    return service


def test_update_settings_nickname_validation_and_persist(tmp_path):
    service = _update_service(tmp_path)

    data = asyncio.run(service.update_settings(community_nickname="  小 明\x00 "))
    assert data["community_nickname"] == "小 明"
    assert service.store.settings.community_nickname == "小 明"

    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.update_settings(community_nickname="配" * 41))
    assert "40" in str(excinfo.value)

    # 超出长度的请求不应覆盖旧值。
    assert service.store.settings.community_nickname == "小 明"
    cleared = asyncio.run(service.update_settings(community_nickname=""))
    assert cleared["community_nickname"] == ""


# ---------------------------------------------------------------------------
# 本机存储：pending 标记与离线队列
# ---------------------------------------------------------------------------


def _community_path() -> str:
    return os.path.join(config.DECKY_SEND_DIR, "community.json")


def test_pending_comment_marks_pending_and_enqueues(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    path = _community_path()

    data = game_community.add_comment(path, "g1", "离线评论", "小明", pending=True)
    comment = data["comments"][0]
    assert comment["pending"] is True
    assert comment["likes"] == 0
    assert comment["liked"] is False
    assert comment["author"] == "小明"

    pending = game_community.list_pending(path, "g1")
    assert len(pending) == 1
    assert set(pending[0]) == {"id", "type", "game_id", "text", "author", "created_at"}
    assert pending[0]["type"] == "comment"
    assert pending[0]["text"] == "离线评论"
    assert game_community.get_pending_count(path) == 1

    # 普通（非 pending）评论不带 pending 标记，也不入队。
    plain = game_community.add_comment(path, "g1", "在线评论", "小明")
    assert plain["comments"][0]["pending"] is False
    assert game_community.get_pending_count(path) == 1


def test_pending_reaction_marks_flag_and_collapses_latest(tmp_path):
    path = str(tmp_path / "community.json")
    data = game_community.react_game(path, "g1", "like", pending=True)
    assert data["reaction_pending"] is True
    entries = game_community.list_pending(path, "g1")
    assert len(entries) == 1
    assert set(entries[0]) == {"id", "type", "game_id", "reaction", "created_at"}
    assert entries[0]["reaction"] == "like"

    # 同一游戏离线反复切换只保留最新 reaction，避免旧顺序回放覆盖新状态。
    data = game_community.react_game(path, "g1", "dislike", pending=True)
    assert data["reaction_pending"] is True
    entries = game_community.list_pending(path, "g1")
    assert len(entries) == 1
    assert entries[0]["reaction"] == "dislike"

    # 已同步到远端后清掉残留 reaction 队列项。
    game_community.react_game(path, "g1", "none", pending=False)
    assert game_community.list_pending(path, "g1") == []


def test_pending_queue_enqueue_list_remove_and_dedupe(tmp_path):
    path = str(tmp_path / "community.json")
    entry = {"type": "comment", "game_id": "g1", "text": "同一条", "author": "我", "created_at": 1000}
    first = game_community.enqueue_pending(path, entry)
    # 30 秒内同 game+type+text 去重。
    second = game_community.enqueue_pending(path, dict(entry, created_at=1010))
    assert first["id"] == second["id"]
    assert game_community.get_pending_count(path) == 1

    other_game = {"type": "comment", "game_id": "g2", "text": "同一条", "author": "我", "created_at": 1000}
    game_community.enqueue_pending(path, other_game)
    assert len(game_community.list_pending(path)) == 2
    assert len(game_community.list_pending(path, "g1")) == 1

    assert game_community.remove_pending(path, first["id"]) is True
    assert game_community.get_pending_count(path) == 1
    assert game_community.remove_pending(path, first["id"]) is False


def test_pending_queue_capped_at_100(tmp_path):
    path = str(tmp_path / "community.json")
    for idx in range(105):
        game_community.enqueue_pending(
            path,
            {"type": "comment", "game_id": "g1", "text": f"c{idx}", "author": "我", "created_at": idx},
        )
    entries = game_community.list_pending(path)
    assert len(entries) == game_community.MAX_PENDING == 100
    assert entries[0]["text"] == "c5"
    assert entries[-1]["text"] == "c104"


def test_invalid_pending_entry_rejected(tmp_path):
    path = str(tmp_path / "community.json")
    with pytest.raises(ValueError):
        game_community.enqueue_pending(path, {"type": "unknown", "game_id": "g1"})
    with pytest.raises(ValueError):
        game_community.enqueue_pending(path, {"type": "comment", "game_id": "g1", "text": " "})


def test_delete_pending_comment_removes_queue_entry(tmp_path):
    path = str(tmp_path / "community.json")
    data = game_community.add_comment(path, "g1", "待同步", "我", pending=True)
    comment_id = data["comments"][0]["id"]
    assert game_community.get_pending_count(path) == 1

    game_community.delete_comment(path, "g1", comment_id)
    assert game_community.get_pending_count(path) == 0


def test_local_comments_keep_pending_flag_ordered_by_time(tmp_path):
    path = str(tmp_path / "community.json")
    game_community.add_comment(path, "g1", "第一条", "我", pending=True)
    game_community.add_comment(path, "g1", "第二条", "我")
    game_community.add_comment(path, "g1", "第三条", "我", pending=True)

    data = game_community.get_game_community(path, "g1")
    assert [item["text"] for item in data["comments"]] == ["第三条", "第二条", "第一条"]
    assert [item["pending"] for item in data["comments"]] == [True, False, True]
    for item in data["comments"]:
        assert item["liked"] is False
        assert item["likes"] == 0


# ---------------------------------------------------------------------------
# 客户端：sort / like / report / 403
# ---------------------------------------------------------------------------


def test_fetch_game_community_sort_hot_and_default(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_community_payload()))
    asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example", sort="hot")
    )
    assert fake.calls[0]["params"] == {"device_id": "dev", "sort": "hot"}

    fake2 = _install_fake(monkeypatch, _FakeResponse(payload=_community_payload()))
    asyncio.run(community_client.fetch_game_community("g1", "dev", base_url="https://x.example"))
    assert fake2.calls[0]["params"] == {"device_id": "dev", "sort": "latest"}

    fake3 = _install_fake(monkeypatch, _FakeResponse(payload=_community_payload()))
    asyncio.run(
        community_client.fetch_game_community("g1", "dev", base_url="https://x.example", sort="unknown")
    )
    assert fake3.calls[0]["params"]["sort"] == "latest"


def test_like_game_comment_posts_device_id(monkeypatch):
    fake = _install_fake(
        monkeypatch,
        _FakeResponse(payload={"ok": True, "comment_id": "c/1", "likes": 3, "liked": True}),
    )
    result = asyncio.run(
        community_client.like_game_comment("c/1", "dev-1", base_url="https://x.example")
    )
    assert result == {"ok": True, "comment_id": "c/1", "likes": 3, "liked": True}
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://x.example/api/community/comments/c%2F1/like"
    assert call["json"] == {"device_id": "dev-1"}
    assert call["params"] is None


def test_report_game_comment_posts_reason(monkeypatch):
    fake = _install_fake(
        monkeypatch,
        _FakeResponse(payload={"ok": True, "message": "举报成功", "duplicate": False}),
    )
    result = asyncio.run(
        community_client.report_game_comment(
            "c1", "dev-1", "  广告  ", base_url="https://x.example"
        )
    )
    assert result["message"] == "举报成功"
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://x.example/api/community/comments/c1/report"
    assert call["json"] == {"device_id": "dev-1", "reason": "广告"}


def test_report_game_comment_default_reason(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload={"ok": True, "message": "ok"}))
    asyncio.run(community_client.report_game_comment("c1", "dev", "  ", base_url="https://x.example"))
    assert fake.calls[0]["json"]["reason"] == "用户举报"


@pytest.mark.parametrize(
    "call_factory",
    [
        lambda: community_client.like_game_comment("c1", "dev", base_url="https://x.example"),
        lambda: community_client.report_game_comment(
            "c1", "dev", "广告", base_url="https://x.example"
        ),
        lambda: community_client.add_game_comment(
            "g1", "dev", "我", "评论", base_url="https://x.example"
        ),
        lambda: community_client.react_game_community(
            "g1", "dev", "like", base_url="https://x.example"
        ),
    ],
)
def test_write_403_raises_community_banned(monkeypatch, call_factory):
    _install_fake(
        monkeypatch,
        _FakeResponse(status=403, payload={"ok": False, "message": COMMUNITY_BANNED_MESSAGE}),
    )
    with pytest.raises(community_client.CommunityBannedError) as excinfo:
        asyncio.run(call_factory())
    assert isinstance(excinfo.value, community_client.CommunityApiError)
    assert excinfo.value.status == 403
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE


def test_write_403_falls_back_to_default_message_when_body_invalid(monkeypatch):
    _install_fake(monkeypatch, _FakeResponse(status=403, error=ValueError("bad body")))
    with pytest.raises(community_client.CommunityBannedError) as excinfo:
        asyncio.run(community_client.like_game_comment("c1", "dev", base_url="https://x.example"))
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE


def test_non_403_http_error_and_network_error_return_none(monkeypatch):
    _install_fake(monkeypatch, _FakeResponse(status=404, payload={"ok": False}))
    assert asyncio.run(
        community_client.like_game_comment("c1", "dev", base_url="https://x.example")
    ) is None
    _install_fake(monkeypatch, OSError("network down"))
    assert asyncio.run(
        community_client.report_game_comment("c1", "dev", "广告", base_url="https://x.example")
    ) is None


# ---------------------------------------------------------------------------
# TianyiService：昵称作者 / 离线 pending / flush / 封禁
# ---------------------------------------------------------------------------


def _build_service(tmp_path, monkeypatch, nickname: str = "") -> TianyiService:
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    service = TianyiService.__new__(TianyiService)
    service.store = SimpleNamespace(
        installed_games=[],
        settings=SimpleNamespace(
            catalog_url="https://catalog.example.com/catalog.csv",
            community_nickname=nickname,
        ),
    )
    return service


def test_comment_author_uses_community_nickname(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, nickname="小明")
    captured = {}

    async def fake_add(game_id, device_id, author, text, *, base_url="", timeout=0):
        captured.update(game_id=game_id, author=author, text=text)
        return _community_payload(game_id, total_comments=1, comments=[_comment("s1", author=author)])

    monkeypatch.setattr(community_client, "add_game_comment", fake_add)

    data = asyncio.run(service.add_game_comment("g1", "共享评论", "其他作者"))
    assert captured["author"] == "小明"
    assert data["source"] == "server"
    assert data["offline"] is False
    assert data["comments"][0]["author"] == "小明"


def test_comment_author_anonymous_and_explicit_author_without_nickname(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)
    captured = {}

    async def fake_add(game_id, device_id, author, text, *, base_url="", timeout=0):
        captured["author"] = author
        return _community_payload(game_id, total_comments=1, comments=[_comment("s1", author=author)])

    monkeypatch.setattr(community_client, "add_game_comment", fake_add)
    asyncio.run(service.add_game_comment("g1", "无昵称评论"))
    assert captured["author"] == "匿名玩家"

    asyncio.run(service.add_game_comment("g1", "显式作者评论", "玩家"))
    assert captured["author"] == "玩家"


def test_comment_network_failure_writes_pending_then_flush_on_recovery(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch, nickname="小明")

    async def failing_add(*args, **kwargs):
        return None

    async def failing_fetch(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "add_game_comment", failing_add)
    monkeypatch.setattr(community_client, "fetch_game_community", failing_fetch)

    offline = asyncio.run(service.add_game_comment("g1", "离线评论"))
    assert offline["source"] == "local"
    assert offline["offline"] is True
    assert offline["pending_count"] == 1
    assert offline["banned"] is False
    assert offline["comments"][0]["pending"] is True
    assert offline["comments"][0]["author"] == "小明"
    assert game_community.get_pending_count(_community_path()) == 1

    # 远端恢复：get 先 flush 队列，再拉远端；pending 清空且 source=server。
    order = []

    async def ok_add(game_id, device_id, author, text, *, base_url="", timeout=0):
        order.append("flush")
        return _community_payload(game_id, total_comments=1, comments=[_comment("s1", author=author, text=text)])

    async def ok_fetch(game_id, device_id, *, base_url="", sort="latest", timeout=0):
        order.append("fetch")
        return _community_payload(
            game_id,
            likes=4,
            banned=True,
            total_comments=1,
            comments=[_comment("s1", author=author_name, likes=4, liked=True)],
        )

    author_name = "小明"
    monkeypatch.setattr(community_client, "add_game_comment", ok_add)
    monkeypatch.setattr(community_client, "fetch_game_community", ok_fetch)

    recovered = asyncio.run(service.get_game_community("g1", "hot"))
    assert order == ["flush", "fetch"]
    assert recovered["source"] == "server"
    assert recovered["offline"] is False
    assert recovered["banned"] is True
    assert recovered["pending_count"] == 0
    assert recovered["comments"][0]["likes"] == 4
    assert recovered["comments"][0]["liked"] is True
    assert recovered["comments"][0]["pending"] is False
    assert game_community.get_pending_count(_community_path()) == 0
    # flush 成功后本机记录的 pending 标记也应清掉，之后再离线回退不会误显示“待同步”。
    local_after = game_community.get_game_community(_community_path(), "g1")
    assert local_after["comments"][0]["pending"] is False


def test_reaction_network_failure_writes_pending_then_flush_on_recovery(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def failing_react(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "react_game_community", failing_react)
    offline = asyncio.run(service.react_game_community("g1", "like"))
    assert offline["source"] == "local"
    assert offline["offline"] is True
    assert offline["pending_count"] == 1
    assert offline["my_reaction"] == "like"
    assert offline["reaction_pending"] is True
    assert game_community.get_pending_count(_community_path()) == 1

    async def ok_react(game_id, device_id, reaction, *, base_url="", timeout=0):
        assert reaction == "like"
        return _community_payload(game_id, likes=1, my_reaction="like")

    async def ok_fetch(game_id, device_id, *, base_url="", sort="latest", timeout=0):
        return _community_payload(game_id, likes=1, my_reaction="like")

    monkeypatch.setattr(community_client, "react_game_community", ok_react)
    monkeypatch.setattr(community_client, "fetch_game_community", ok_fetch)

    recovered = asyncio.run(service.get_game_community("g1"))
    assert recovered["source"] == "server"
    assert recovered["likes"] == 1
    assert recovered["pending_count"] == 0
    assert game_community.get_pending_count(_community_path()) == 0
    local_after = game_community.get_game_community(_community_path(), "g1")
    assert local_after["reaction_pending"] is False


def test_get_local_fallback_includes_pending_count_and_banned_flag(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def failing_fetch(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "fetch_game_community", failing_fetch)

    local = asyncio.run(service.get_game_community("g1"))
    assert local["source"] == "local"
    assert local["offline"] is True
    assert local["banned"] is False
    assert local["pending_count"] == 0

    async def banned_fetch(*args, **kwargs):
        raise community_client.CommunityBannedError()

    monkeypatch.setattr(community_client, "fetch_game_community", banned_fetch)
    banned = asyncio.run(service.get_game_community("g1"))
    assert banned["banned"] is True
    assert banned["source"] == "local"


def test_banned_comment_write_raises_and_does_not_write_local(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def banned_add(*args, **kwargs):
        raise community_client.CommunityBannedError()

    monkeypatch.setattr(community_client, "add_game_comment", banned_add)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.add_game_comment("g1", "被封禁的评论"))
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE

    local = game_community.get_game_community(_community_path(), "g1")
    assert local["comments"] == []
    assert game_community.get_pending_count(_community_path()) == 0


def test_banned_reaction_raises_and_does_not_write_local(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def banned_react(*args, **kwargs):
        raise community_client.CommunityBannedError()

    monkeypatch.setattr(community_client, "react_game_community", banned_react)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.react_game_community("g1", "like"))
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE
    assert game_community.get_pending_count(_community_path()) == 0


def test_flush_403_stops_and_returns_banned_local(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def failing_add(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "add_game_comment", failing_add)
    asyncio.run(service.add_game_comment("g1", "待同步评论"))
    assert game_community.get_pending_count(_community_path()) == 1

    async def banned_add(*args, **kwargs):
        raise community_client.CommunityBannedError()

    async def unexpected_fetch(*args, **kwargs):
        raise AssertionError("403 后不应继续远端 fetch")

    monkeypatch.setattr(community_client, "add_game_comment", banned_add)
    monkeypatch.setattr(community_client, "fetch_game_community", unexpected_fetch)

    data = asyncio.run(service.get_game_community("g1"))
    assert data["source"] == "local"
    assert data["offline"] is True
    assert data["banned"] is True
    # 队列保留，等封禁解除后仍可同步。
    assert game_community.get_pending_count(_community_path()) == 1


def test_like_comment_remote_success_and_network_failure(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)
    captured = {}

    async def fake_like(comment_id, device_id, *, base_url="", timeout=0):
        captured.update(comment_id=comment_id, device_id=device_id, base_url=base_url)
        return {"ok": True, "comment_id": comment_id, "likes": 5, "liked": True}

    monkeypatch.setattr(community_client, "like_game_comment", fake_like)
    data = asyncio.run(service.like_game_comment("g1", "c1"))
    assert data == {
        "game_id": "g1",
        "comment_id": "c1",
        "likes": 5,
        "liked": True,
        "source": "server",
        "offline": False,
    }
    assert captured["base_url"] == "https://catalog.example.com"

    async def banned_like(*args, **kwargs):
        raise community_client.CommunityBannedError()

    monkeypatch.setattr(community_client, "like_game_comment", banned_like)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.like_game_comment("g1", "c1"))
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE

    async def failing_like(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "like_game_comment", failing_like)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.like_game_comment("g1", "c1"))
    assert str(excinfo.value) == "网络不可用，请稍后重试"
    assert game_community.get_pending_count(_community_path()) == 0


def test_report_comment_remote_success_and_failures(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def fake_report(comment_id, device_id, reason, *, base_url="", timeout=0):
        assert reason == "广告"
        return {"ok": True, "message": "举报成功", "duplicate": True}

    monkeypatch.setattr(community_client, "report_game_comment", fake_report)
    data = asyncio.run(service.report_game_comment("c1", " 广告 "))
    assert data["comment_id"] == "c1"
    assert data["reported"] is True
    assert data["message"] == "举报成功"
    assert data["duplicate"] is True
    assert data["source"] == "server"

    async def banned_report(*args, **kwargs):
        raise community_client.CommunityBannedError()

    monkeypatch.setattr(community_client, "report_game_comment", banned_report)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.report_game_comment("c1"))
    assert str(excinfo.value) == COMMUNITY_BANNED_MESSAGE

    async def failing_report(*args, **kwargs):
        return None

    monkeypatch.setattr(community_client, "report_game_comment", failing_report)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.report_game_comment("c1"))
    assert str(excinfo.value) == "举报失败，请稍后重试"
    assert game_community.get_pending_count(_community_path()) == 0


def test_server_payload_comments_are_normalized(tmp_path, monkeypatch):
    service = _build_service(tmp_path, monkeypatch)

    async def fake_fetch(game_id, device_id, *, base_url="", sort="latest", timeout=0):
        return _community_payload(
            game_id,
            total_comments=2,
            comments=[{"id": "s1", "author": "A", "text": "新服务端评论", "created_at": 9}],
        )

    monkeypatch.setattr(community_client, "fetch_game_community", fake_fetch)
    data = asyncio.run(service.get_game_community("g1"))
    assert data["source"] == "server"
    comment = data["comments"][0]
    assert comment == {
        "id": "s1",
        "author": "A",
        "text": "新服务端评论",
        "created_at": 9,
        "mine": False,
        "likes": 0,
        "liked": False,
        "pending": False,
    }
    assert data["banned"] is False


# ---------------------------------------------------------------------------
# main.py callable：签名 / payload / 返回结构
# ---------------------------------------------------------------------------


class _FakeCommunityService:
    def __init__(self):
        self.calls = []
        self.banned = False

    async def get_game_community(self, game_id, sort="latest"):
        self.calls.append(("get", game_id, sort))
        return {"game_id": game_id, "source": "server", "offline": False, "banned": False, "comments": []}

    async def react_game_community(self, game_id, reaction):
        self.calls.append(("react", game_id, reaction))
        if self.banned:
            raise ValueError(COMMUNITY_BANNED_MESSAGE)
        return {"game_id": game_id, "source": "local", "offline": True, "banned": False}

    async def add_game_comment(self, game_id, text, author=None):
        self.calls.append(("add", game_id, text, author))
        if self.banned:
            raise ValueError(COMMUNITY_BANNED_MESSAGE)
        return {"game_id": game_id, "source": "local", "offline": True, "pending_count": 1}

    async def delete_game_comment(self, game_id, comment_id):
        self.calls.append(("delete", game_id, comment_id))
        return {"game_id": game_id, "source": "server"}

    async def like_game_comment(self, game_id, comment_id):
        self.calls.append(("like", game_id, comment_id))
        if self.banned:
            raise ValueError(COMMUNITY_BANNED_MESSAGE)
        return {
            "game_id": game_id,
            "comment_id": comment_id,
            "likes": 1,
            "liked": True,
            "source": "server",
            "offline": False,
        }

    async def report_game_comment(self, comment_id, reason="用户举报"):
        self.calls.append(("report", comment_id, reason))
        if self.banned:
            raise ValueError(COMMUNITY_BANNED_MESSAGE)
        return {
            "comment_id": comment_id,
            "reported": True,
            "message": "举报成功",
            "duplicate": False,
            "source": "server",
            "offline": False,
        }

    async def update_settings(self, **kwargs):
        self.calls.append(("update_settings", kwargs))
        return {"community_nickname": kwargs.get("community_nickname", "")}


def _plugin_with_fake_service():
    plugin = main.Plugin()
    plugin.tianyi_service = _FakeCommunityService()
    return plugin


def test_community_callable_signatures():
    get_params = list(inspect.signature(main.Plugin.get_tianyi_game_community).parameters)
    assert get_params == ["self", "payload", "game_id", "sort"]
    assert list(inspect.signature(main.Plugin.like_tianyi_game_comment).parameters) == [
        "self",
        "payload",
        "game_id",
        "comment_id",
    ]
    assert list(inspect.signature(main.Plugin.report_tianyi_game_comment).parameters) == [
        "self",
        "payload",
        "comment_id",
        "reason",
    ]
    assert list(inspect.signature(main.Plugin.set_tianyi_community_nickname).parameters) == [
        "self",
        "payload",
        "nickname",
    ]
    # 旧的社区 callable 签名保持。
    assert list(inspect.signature(main.Plugin.react_tianyi_game).parameters) == [
        "self",
        "payload",
        "game_id",
        "reaction",
    ]
    assert list(inspect.signature(main.Plugin.delete_tianyi_game_comment).parameters) == [
        "self",
        "payload",
        "game_id",
        "comment_id",
    ]


def test_main_get_community_accepts_payload_and_legacy_string():
    plugin = _plugin_with_fake_service()
    service = plugin.tianyi_service

    result = asyncio.run(plugin.get_tianyi_game_community({"game_id": "g1", "sort": "hot"}))
    assert result["status"] == "success"
    assert result["data"]["source"] == "server"
    assert service.calls[-1] == ("get", "g1", "hot")

    asyncio.run(plugin.get_tianyi_game_community("g2"))
    assert service.calls[-1] == ("get", "g2", "latest")


def test_main_like_report_and_nickname_payloads():
    plugin = _plugin_with_fake_service()
    service = plugin.tianyi_service

    liked = asyncio.run(plugin.like_tianyi_game_comment({"game_id": "g1", "comment_id": "c1"}))
    assert liked["status"] == "success"
    assert liked["data"]["likes"] == 1
    assert liked["data"]["liked"] is True
    assert service.calls[-1] == ("like", "g1", "c1")

    reported = asyncio.run(plugin.report_tianyi_game_comment({"comment_id": "c1", "reason": "广告"}))
    assert reported["status"] == "success"
    assert reported["data"]["reported"] is True
    assert service.calls[-1] == ("report", "c1", "广告")

    named = asyncio.run(plugin.set_tianyi_community_nickname({"nickname": "  小明 "}))
    assert named["status"] == "success"
    assert named["data"]["community_nickname"] == "  小明 "
    assert service.calls[-1] == ("update_settings", {"community_nickname": "  小明 "})


def test_main_community_callables_surface_banned_error():
    plugin = _plugin_with_fake_service()
    plugin.tianyi_service.banned = True

    for result in (
        asyncio.run(plugin.add_tianyi_game_comment({"game_id": "g1", "text": "hi"})),
        asyncio.run(plugin.react_tianyi_game({"game_id": "g1", "reaction": "like"})),
        asyncio.run(plugin.like_tianyi_game_comment({"game_id": "g1", "comment_id": "c1"})),
        asyncio.run(plugin.report_tianyi_game_comment({"comment_id": "c1"})),
    ):
        assert result["status"] == "error"
        assert result["message"] == COMMUNITY_BANNED_MESSAGE
        assert result["data"]["banned"] is True


def test_main_nickname_update_error_returns_status_error():
    plugin = _plugin_with_fake_service()

    async def failing_update(**kwargs):
        raise ValueError("社区昵称不能超过 40 个字符")

    plugin.tianyi_service.update_settings = failing_update
    result = asyncio.run(plugin.set_tianyi_community_nickname({"nickname": "x" * 41}))
    assert result["status"] == "error"
    assert "40" in result["message"]


def test_panel_state_settings_include_nickname(tmp_path):
    from dataclasses import asdict

    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.set_settings(community_nickname="小明")
    settings = asdict(store.settings)
    assert settings["community_nickname"] == "小明"


def test_main_set_tianyi_settings_forwards_nickname_payload():
    plugin = _plugin_with_fake_service()
    result = asyncio.run(plugin.set_tianyi_settings({"community_nickname": "小明"}))
    assert result["status"] == "success"
    assert plugin.tianyi_service.calls[-1][0] == "update_settings"
    assert plugin.tianyi_service.calls[-1][1]["community_nickname"] == "小明"


def test_client_like_and_report_accept_positional_base_url(monkeypatch):
    fake = _install_fake(
        monkeypatch,
        _FakeResponse(payload={"ok": True, "comment_id": "c1", "likes": 1, "liked": True}),
    )
    asyncio.run(community_client.like_game_comment("c1", "dev", "https://x.example"))
    assert fake.calls[0]["url"] == "https://x.example/api/community/comments/c1/like"

    fake = _install_fake(
        monkeypatch,
        _FakeResponse(payload={"ok": True, "message": "举报成功"}),
    )
    asyncio.run(community_client.report_game_comment("c1", "dev", "广告", "https://x.example"))
    assert fake.calls[0]["url"] == "https://x.example/api/community/comments/c1/report"


def test_add_comment_accepts_positional_pending_flag(tmp_path):
    path = str(tmp_path / "community.json")
    data = game_community.add_comment(path, "g1", "位置参数 pending", True)
    assert data["comments"][0]["pending"] is True
    assert game_community.get_pending_count(path) == 1
