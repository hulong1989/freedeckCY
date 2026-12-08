"""Auto-update-check setting and scheduler contract."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import installed_flow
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
