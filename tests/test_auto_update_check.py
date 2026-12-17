"""Auto-update-check setting and scheduler contract."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import installed_flow
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore


def test_auto_check_updates_setting_roundtrip(tmp_path):
    store = TianyiStateStore(str(tmp_path / "state.json"))
    assert store.settings.auto_check_updates is True
    store.set_settings(auto_check_updates=False)
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.settings.auto_check_updates is False
    assert TianyiSettings.from_dict({"auto_check_updates": 0}).auto_check_updates is False


def test_scheduler_skips_when_disabled(monkeypatch):
    service = SimpleNamespace(store=SimpleNamespace(settings=TianyiSettings(auto_check_updates=False)))
    installed_flow.InstalledFlowMixin._schedule_installed_update_check(service)
    assert getattr(service, "_installed_update_check_task", None) is None


def test_scheduler_creates_task_when_enabled(monkeypatch):
    service = SimpleNamespace(store=SimpleNamespace(settings=TianyiSettings(auto_check_updates=True)))

    async def scenario():
        installed_flow.InstalledFlowMixin._schedule_installed_update_check(service)
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


def test_check_result_updates_panel_notice(monkeypatch):
    service = SimpleNamespace(
        store=SimpleNamespace(installed_games=[], settings=TianyiSettings(auto_check_updates=True), save=lambda: None),
        catalog=SimpleNamespace(entries=[]),
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    service._installed_updates_notice = {}
    result = asyncio.run(installed_flow.InstalledFlowMixin.check_installed_updates(service))
    assert result["checked"] == 0
    assert service._installed_updates_notice["count"] == 0
    assert "message" in service._installed_updates_notice


def test_sync_requires_managed_flag():
    service = SimpleNamespace(
        store=SimpleNamespace(settings=TianyiSettings(auto_check_updates=True)),
        _auto_update_check_managed=False,
    )
    installed_flow.InstalledFlowMixin._sync_installed_update_check(service)
    assert getattr(service, "_installed_update_check_task", None) is None


def test_runtime_toggle_stops_and_restarts_background_check():
    settings = TianyiSettings(auto_check_updates=True)
    service = SimpleNamespace(
        store=SimpleNamespace(settings=settings),
        _auto_update_check_managed=True,
    )

    async def scenario():
        installed_flow.InstalledFlowMixin._sync_installed_update_check(service)
        first = getattr(service, "_installed_update_check_task", None)
        assert first is not None and not first.done()

        settings.auto_check_updates = False
        installed_flow.InstalledFlowMixin._sync_installed_update_check(service)
        assert getattr(service, "_installed_update_check_task", None) is None
        await asyncio.gather(first, return_exceptions=True)
        assert first.done()

        settings.auto_check_updates = True
        installed_flow.InstalledFlowMixin._sync_installed_update_check(service)
        second = getattr(service, "_installed_update_check_task", None)
        assert second is not None and second is not first and not second.done()
        installed_flow.InstalledFlowMixin._sync_installed_update_check(service)
        # 已启用且任务运行中时保持幂等，不重复创建任务。
        assert getattr(service, "_installed_update_check_task", None) is second
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)

    asyncio.run(scenario())


def test_background_loop_reads_latest_setting_before_check(monkeypatch):
    settings = TianyiSettings(auto_check_updates=True)
    calls = []
    service = SimpleNamespace(
        store=SimpleNamespace(settings=settings, installed_games=[], save=lambda: None),
        catalog=SimpleNamespace(entries=[]),
        _installed_updates_notice={},
        _auto_update_check_managed=True,
    )
    service._invalidate_panel_cache = lambda **kwargs: None

    async def _fake_check():
        calls.append("check")
        settings.auto_check_updates = False
        return {"checked": 0, "updates": [], "message": ""}

    service.check_installed_updates = _fake_check
    monkeypatch.setattr(installed_flow, "AUTO_UPDATE_CHECK_INITIAL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(installed_flow, "AUTO_UPDATE_CHECK_INTERVAL_SECONDS", 0.01)

    async def scenario():
        installed_flow.InstalledFlowMixin._schedule_installed_update_check(service)
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(scenario())
    # 第一轮执行检查时关闭开关，下一轮读取最新设置后立即退出循环。
    assert calls == ["check"]
    assert getattr(service, "_installed_update_check_task", None) is None


def test_background_loop_skips_check_when_disabled_during_initial_delay(monkeypatch):
    settings = TianyiSettings(auto_check_updates=True)
    calls = []
    service = SimpleNamespace(
        store=SimpleNamespace(settings=settings, installed_games=[], save=lambda: None),
        catalog=SimpleNamespace(entries=[]),
        _installed_updates_notice={},
        _auto_update_check_managed=True,
    )
    service._invalidate_panel_cache = lambda **kwargs: None

    async def _fake_check():
        calls.append("check")
        return {"checked": 0, "updates": [], "message": ""}

    service.check_installed_updates = _fake_check
    monkeypatch.setattr(installed_flow, "AUTO_UPDATE_CHECK_INITIAL_DELAY_SECONDS", 0.03)
    monkeypatch.setattr(installed_flow, "AUTO_UPDATE_CHECK_INTERVAL_SECONDS", 0.01)

    async def scenario():
        installed_flow.InstalledFlowMixin._schedule_installed_update_check(service)
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None
        settings.auto_check_updates = False
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(scenario())
    assert calls == []


def test_update_settings_toggles_runtime_scheduler(tmp_path):
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service._invalidate_panel_cache = lambda **kwargs: None
    service._auto_update_check_managed = True

    async def scenario():
        await service.update_settings(auto_check_updates=False)
        assert getattr(service, "_installed_update_check_task", None) is None

        await service.update_settings(auto_check_updates=True)
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None and not task.done()

        await service.update_settings(auto_check_updates=False)
        assert getattr(service, "_installed_update_check_task", None) is None
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_maintenance_tick_syncs_runtime_toggle(tmp_path):
    settings = TianyiSettings(auto_check_updates=False)
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.set_settings(auto_check_updates=False)
    service.plugin = SimpleNamespace()
    service._auto_update_check_managed = True
    service._maintenance_lock = asyncio.Lock()
    service._refresh_lock = asyncio.Lock()
    service._post_process_jobs = {}
    service._installed_updates_notice = {}
    service._invalidate_panel_cache = lambda **kwargs: None

    async def _fake_refresh(**kwargs):
        return []

    service.refresh_tasks = _fake_refresh  # type: ignore[method-assign]
    service._poll_game_watch = lambda: None  # type: ignore[method-assign]
    service._maybe_schedule_launcher_repair = lambda: None  # type: ignore[method-assign]
    service._migrate_all_legacy_backups = lambda: 0  # type: ignore[method-assign]

    async def scenario():
        service.store.set_settings(auto_check_updates=True)
        result = await service.maintenance_tick()
        assert result["ok"] is True
        task = getattr(service, "_installed_update_check_task", None)
        assert task is not None and not task.done()

        service.store.set_settings(auto_check_updates=False)
        result2 = await service.maintenance_tick()
        assert result2["ok"] is True
        assert getattr(service, "_installed_update_check_task", None) is None
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
