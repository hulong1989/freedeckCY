"""原生任务中心服务层与 Decky callable 测试。

覆盖 v0.37.0“原生任务中心”的后端契约：

- ``TianyiService.get_task_center`` 从面板状态载荷取任务；载荷缺失/非法 ``tasks``
  时回退到内存态 ``store.tasks``；``recent_limit`` 收敛到 1..100；
- 面板状态异常向上抛出，由 callable 层兜底成 ``status=error``；
- ``main.Plugin.get_tianyi_task_center`` 的 payload / recent_limit 参数语义与返回结构。

全部离线：用 ``AsyncMock`` 打桩 ``get_panel_state``，用
``TianyiService.__new__`` 构造不落盘的服务壳；不联网、不访问 Steam、不写真实文件。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

import main
from task_center import build_task_center
from tianyi_service import TianyiService
from tianyi_store import TianyiTaskRecord

#: 空任务中心 counts 期望值（与 task_center.build_task_center 输出一致）。
_EMPTY_COUNTS = {
    "total": 0,
    "active": 0,
    "failed": 0,
    "downloading": 0,
    "queued": 0,
    "paused": 0,
    "installing": 0,
    "error": 0,
    "complete": 0,
}


# ---------------------------------------------------------------------------
# 测试夹具构造：全部在内存里完成
# ---------------------------------------------------------------------------


def _panel_task(task_id: str = "t1", **overrides) -> dict:
    """构造与 ``tianyi_service._task_to_view`` 同构的面板任务字典。"""
    item = {
        "task_id": task_id,
        "game_id": f"game-{task_id}",
        "game_title": f"Game {task_id}",
        "file_name": f"{task_id}.zip",
        "status": "active",
        "progress": 0.0,
        "speed": 0,
        "error_reason": "",
        "install_status": "pending",
        "install_message": "",
        "installed_path": "",
        "post_processed": False,
        "platform": "pc",
        "updated_at": 0,
    }
    item.update(overrides)
    return item


def _store_record(task_id: str = "s1", **overrides) -> TianyiTaskRecord:
    """构造内存态任务记录（``from_dict`` 不落盘）。"""
    data = {
        "task_id": task_id,
        "game_id": f"game-{task_id}",
        "game_title": f"Game {task_id}",
        "file_name": f"{task_id}.zip",
        "status": "active",
        "progress": 0.0,
        "speed": 0,
        "updated_at": 0,
    }
    data.update(overrides)
    return TianyiTaskRecord.from_dict(data)


def _make_service(
    panel_state=None,
    *,
    panel_error: BaseException | None = None,
    store_tasks=None,
) -> TianyiService:
    """构造不触碰文件系统的 TianyiService 壳。

    与 ``tests/test_diagnostics.py`` 同一模式：绕过 ``__init__``，只注入
    ``get_task_center`` 实际读到的 ``store`` 与打桩的 ``get_panel_state``。
    """
    service = TianyiService.__new__(TianyiService)
    service.store = SimpleNamespace(tasks=list(store_tasks or []))
    panel_mock = AsyncMock(return_value=panel_state)
    if panel_error is not None:
        panel_mock.side_effect = panel_error
    service.get_panel_state = panel_mock
    return service


def _make_service_mock(return_value=None, *, side_effect: BaseException | None = None) -> SimpleNamespace:
    """构造只暴露 ``get_task_center`` 的假服务，供 callable 层测试。"""
    mock = AsyncMock(return_value=return_value)
    if side_effect is not None:
        mock.side_effect = side_effect
    return SimpleNamespace(get_task_center=mock)


def _make_plugin(service) -> main.Plugin:
    """构造注入了假服务的 Plugin（不执行 ``_main``，不启动本地服务）。"""
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


# ---------------------------------------------------------------------------
# TianyiService.get_task_center
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_builds_task_center_from_panel_state_payload():
    """面板载荷里有 tasks：按阶段分组、统计并透传给 callable。"""
    panel_state = {
        "tasks": [
            _panel_task("dl", status="active", progress=42.5, updated_at=500),
            _panel_task("q", status="waiting", updated_at=400),
            _panel_task("fail", status="error", updated_at=300),
            _panel_task("ok", status="complete", install_status="installed", updated_at=200),
            _panel_task("gone", status="removed", updated_at=100),
        ],
    }
    service = _make_service(panel_state)

    center = await service.get_task_center()

    assert center["counts"] == {
        "total": 5,
        "active": 2,
        "failed": 1,
        "downloading": 1,
        "queued": 1,
        "paused": 0,
        "installing": 0,
        "error": 1,
        "complete": 1,
    }
    assert [item["task_id"] for item in center["active"]] == ["dl", "q"]
    assert [item["task_id"] for item in center["failed"]] == ["fail"]
    assert [item["task_id"] for item in center["recent"]] == ["ok", "gone"]
    assert center["tasks"] == center["active"] + center["failed"] + center["recent"]
    assert isinstance(center["generated_at"], int)
    # 面板轮询必须走 active 快路径（与 QAM 主面板一致）。
    service.get_panel_state.assert_awaited_once_with(
        request_context={"poll_mode": "active", "visible": True, "has_focus": True}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "panel_state",
    [
        pytest.param(None, id="payload-none"),
        pytest.param({}, id="payload-empty-dict"),
        pytest.param({"tasks": None}, id="tasks-none"),
        pytest.param({"tasks": "broken"}, id="tasks-wrong-type"),
        pytest.param({"tasks": {}}, id="tasks-wrong-mapping"),
    ],
)
async def test_service_falls_back_to_store_tasks_when_payload_has_no_tasks(panel_state):
    """载荷没有可用 tasks（含 payload 为 None）时回退到内存态任务。"""
    store_tasks = [
        _store_record("s-active", status="active", progress=12.5, updated_at=10),
        _store_record("s-done", status="complete", install_status="installed", updated_at=20),
    ]
    service = _make_service(panel_state, store_tasks=store_tasks)

    center = await service.get_task_center()

    assert [item["task_id"] for item in center["active"]] == ["s-active"]
    assert [item["task_id"] for item in center["recent"]] == ["s-done"]
    assert center["active"][0]["game_title"] == "Game s-active"
    assert center["active"][0]["percent"] == 12.5
    assert center["counts"]["total"] == 2
    # 返回值必须能直接 JSON 序列化（Decky RPC 契约）。
    assert json.loads(json.dumps(center))["counts"]["total"] == 2


@pytest.mark.asyncio
async def test_service_prefers_panel_tasks_over_store_tasks():
    """载荷有 tasks 列表时不能回退覆盖（避免显示过期缓存）。"""
    service = _make_service(
        {"tasks": [_panel_task("panel")]},
        store_tasks=[_store_record("store")],
    )

    center = await service.get_task_center()

    assert [item["task_id"] for item in center["active"]] == ["panel"]
    assert center["counts"]["total"] == 1


@pytest.mark.asyncio
async def test_service_returns_empty_center_for_empty_panel_tasks():
    """空列表是合法载荷：返回空中心，而不是回退到 store。"""
    service = _make_service({"tasks": []}, store_tasks=[_store_record("store")])

    center = await service.get_task_center()

    assert center["counts"] == _EMPTY_COUNTS
    assert center["active"] == []
    assert center["failed"] == []
    assert center["recent"] == []
    assert center["tasks"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recent_limit", "expected"),
    [
        (0, 1),
        (-5, 1),
        (3, 3),
        (100, 100),
        (999, 100),
    ],
)
async def test_service_clamps_recent_limit(recent_limit, expected):
    """recent_limit 收敛到 1..100；counts 不受截断影响。"""
    tasks = [
        _panel_task(f"c{index:03d}", status="complete", install_status="installed", updated_at=10_000 - index)
        for index in range(120)
    ]
    service = _make_service({"tasks": tasks})

    center = await service.get_task_center(recent_limit=recent_limit)

    assert len(center["recent"]) == expected
    assert center["recent"][0]["task_id"] == "c000"
    assert center["counts"]["total"] == 120
    assert center["counts"]["complete"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recent_limit", "expected"),
    [
        ("7", 7),
        (5.9, 5),
        (None, 20),
        ("abc", 20),
    ],
)
async def test_service_coerces_non_int_recent_limit(recent_limit, expected):
    """非 int 的 recent_limit 宽松转换，非法值回退默认 20。"""
    tasks = [
        _panel_task(f"c{index:03d}", status="complete", install_status="installed", updated_at=10_000 - index)
        for index in range(30)
    ]
    service = _make_service({"tasks": tasks})

    center = await service.get_task_center(recent_limit=recent_limit)

    assert len(center["recent"]) == expected


@pytest.mark.asyncio
async def test_service_propagates_panel_state_errors():
    """面板状态异常不由服务层吞掉，交由 callable 层统一兜底。"""
    service = _make_service(panel_error=RuntimeError("面板状态不可用"))

    with pytest.raises(RuntimeError, match="面板状态不可用"):
        await service.get_task_center()

    service.get_panel_state.assert_awaited_once()


# ---------------------------------------------------------------------------
# main.Plugin.get_tianyi_task_center（Decky callable）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plugin_callable_success_uses_payload_recent_limit():
    """payload.recent_limit 优先，返回 {status, data} 包装。"""
    expected = build_task_center(
        [_panel_task("a", updated_at=10)],
        now=1_700_000_000,
        recent_limit=5,
    )
    service = _make_service_mock(expected)
    plugin = _make_plugin(service)

    result = await plugin.get_tianyi_task_center(payload={"recent_limit": 5})

    assert result == {"status": "success", "data": expected}
    service.get_task_center.assert_awaited_once_with(recent_limit=5)


@pytest.mark.asyncio
async def test_plugin_callable_accepts_payload_none():
    """payload 为 None/缺省时使用位置或默认 recent_limit。"""
    service = _make_service_mock(build_task_center([], now=0))
    plugin = _make_plugin(service)

    explicit = await plugin.get_tianyi_task_center(None, 30)
    default = await plugin.get_tianyi_task_center()

    assert explicit["status"] == "success"
    assert default["status"] == "success"
    assert service.get_task_center.await_args_list == [
        call(recent_limit=30),
        call(recent_limit=20),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload_limit", "expected"),
    [
        ("abc", 20),
        ("12", 12),
        (None, 20),
        (5.9, 5),
    ],
)
async def test_plugin_callable_coerces_non_int_recent_limit(payload_limit, expected):
    """payload.recent_limit 非 int 时 callable 层先转换，非法值回退 20。"""
    service = _make_service_mock(build_task_center([], now=0))
    plugin = _make_plugin(service)

    result = await plugin.get_tianyi_task_center(payload={"recent_limit": payload_limit})

    assert result["status"] == "success"
    service.get_task_center.assert_awaited_once_with(recent_limit=expected)


@pytest.mark.asyncio
async def test_plugin_callable_returns_error_when_service_missing():
    """服务未初始化时返回 error 结构，不向 Decky RPC 抛异常。"""
    plugin = main.Plugin()
    assert plugin.tianyi_service is None

    result = await plugin.get_tianyi_task_center()

    assert result["status"] == "error"
    assert "天翼服务未初始化" in result["message"]
    assert result["data"] == {}


@pytest.mark.asyncio
async def test_plugin_callable_returns_error_when_service_raises():
    """服务异常（如面板状态失败）兜底为 error，且保留 recent_limit 透传。"""
    service = _make_service_mock(side_effect=RuntimeError("任务中心不可用"))
    plugin = _make_plugin(service)

    result = await plugin.get_tianyi_task_center(payload={"recent_limit": 3})

    assert result["status"] == "error"
    assert "任务中心不可用" in result["message"]
    assert result["data"] == {}
    service.get_task_center.assert_awaited_once_with(recent_limit=3)
