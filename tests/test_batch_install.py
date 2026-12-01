"""批量安装 TianyiService.batch_install_games 测试。

不构造完整服务：只验证去重/截断/顺序/单失败继续等编排逻辑。
"""

from __future__ import annotations

import asyncio

import main
from tianyi_service import BATCH_INSTALL_MAX_GAMES, TianyiService


def _service() -> TianyiService:
    return TianyiService.__new__(TianyiService)


def _fake_start_install(calls, fail_ids=(), reused=False):
    async def _start_install(*, game_id="", **kwargs):
        calls.append(game_id)
        if game_id in fail_ids:
            raise RuntimeError(f"cannot install {game_id}")
        return {
            "tasks": [{"task_id": f"task-{game_id}"}],
            "reused": reused,
        }

    return _start_install


def test_batch_install_dedupes_and_continues_after_failure(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(
        service,
        "start_install",
        _fake_start_install(calls, fail_ids={"g2"}),
    )

    result = asyncio.run(
        service.batch_install_games(["g1", "g2", "g2", "", "  ", "g3"])
    )

    assert calls == ["g1", "g2", "g3"]
    assert result["attempted"] == 3
    assert result["started"] == 2
    assert result["failed"] == 1
    assert [item["game_id"] for item in result["results"]] == ["g1", "g2", "g3"]
    assert [item["ok"] for item in result["results"]] == [True, False, True]
    assert result["results"][0]["task_ids"] == ["task-g1"]
    assert result["results"][1]["task_ids"] == []
    assert result["results"][1]["message"] == "RuntimeError: cannot install g2"
    assert result["errors"] == [
        {"game_id": "g2", "message": "RuntimeError: cannot install g2"}
    ]


def test_batch_install_caps_at_20(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(service, "start_install", _fake_start_install(calls))
    ids = [f"g{index}" for index in range(25)]

    result = asyncio.run(service.batch_install_games(ids))

    assert len(calls) == BATCH_INSTALL_MAX_GAMES == 20
    assert result["attempted"] == 20
    assert result["started"] == 20
    assert result["failed"] == 0
    assert result["errors"] == []
    assert result["results"][-1]["game_id"] == "g19"


def test_batch_install_reports_reused_tasks(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(service, "start_install", _fake_start_install(calls, reused=True))

    result = asyncio.run(service.batch_install_games(["g1"]))

    assert result["started"] == 1
    assert result["results"][0]["reused"] is True
    assert result["results"][0]["task_ids"] == ["task-g1"]


def test_batch_install_empty_input(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(service, "start_install", _fake_start_install(calls))

    result = asyncio.run(service.batch_install_games([]))

    assert calls == []
    assert result == {
        "attempted": 0,
        "started": 0,
        "failed": 0,
        "results": [],
        "errors": [],
    }


def test_batch_install_accepts_single_string(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(service, "start_install", _fake_start_install(calls))

    result = asyncio.run(service.batch_install_games("g1"))

    assert calls == ["g1"]
    assert result["attempted"] == 1


def test_main_batch_install_callable_accepts_string_and_list():
    plugin = main.Plugin.__new__(main.Plugin)
    received = []

    class FakeService:
        async def batch_install_games(self, game_ids):
            received.append(list(game_ids))
            return {
                "attempted": len(game_ids),
                "started": len(game_ids),
                "failed": 0,
                "results": [],
                "errors": [],
            }

    plugin.tianyi_service = FakeService()

    from_payload = asyncio.run(
        plugin.batch_install_tianyi_games(payload={"game_ids": "g1"})
    )
    assert from_payload["status"] == "success"
    assert received[-1] == ["g1"]

    from_args = asyncio.run(plugin.batch_install_tianyi_games(game_ids=["g2", "g3"]))
    assert from_args["status"] == "success"
    assert received[-1] == ["g2", "g3"]

    empty = asyncio.run(plugin.batch_install_tianyi_games())
    assert empty["status"] == "success"
    assert received[-1] == []


def test_main_batch_install_callable_returns_error_status():
    plugin = main.Plugin.__new__(main.Plugin)

    class BrokenService:
        async def batch_install_games(self, game_ids):
            raise RuntimeError("service down")

    plugin.tianyi_service = BrokenService()
    result = asyncio.run(plugin.batch_install_tianyi_games(payload={"game_ids": ["g1"]}))
    assert result["status"] == "error"
    assert "service down" in result["message"]
