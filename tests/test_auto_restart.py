"""ROADMAP 9.3: optional auto-restart after a successful install."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import install_post_flow
from tianyi_store import TianyiSettings, TianyiStateStore


def test_auto_restart_setting_roundtrip(tmp_path):
    store = TianyiStateStore(str(tmp_path / "state.json"))
    assert store.settings.auto_restart_steam is False
    store.set_settings(auto_restart_steam=True)
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.settings.auto_restart_steam is True
    assert TianyiSettings.from_dict({"auto_restart_steam": 1}).auto_restart_steam is True


def test_install_schedules_auto_restart_when_enabled(monkeypatch):
    calls = []

    def fake_restart():
        calls.append("restart")
        return {"ok": True}

    service = SimpleNamespace()
    service.store = SimpleNamespace(settings=TianyiSettings(auto_restart_steam=True))
    service.plugin = SimpleNamespace(_restart_steam_best_effort=fake_restart)

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(install_post_flow.asyncio, "sleep", fake_sleep)

    async def scenario():
        install_post_flow.InstallPostFlowMixin._schedule_auto_steam_restart(service, "g1", "Demo")
        task = getattr(service, "_auto_steam_restart_task", None)
        assert task is not None
        await task

    asyncio.run(scenario())
    assert calls == ["restart"]


def test_install_does_not_schedule_when_disabled():
    service = SimpleNamespace()
    service.store = SimpleNamespace(settings=TianyiSettings(auto_restart_steam=False))
    service.plugin = SimpleNamespace(_restart_steam_best_effort=lambda: {"ok": True})
    install_post_flow.InstallPostFlowMixin._schedule_auto_steam_restart(service, "g1", "Demo")
    assert getattr(service, "_auto_steam_restart_task", None) is None


def test_install_schedules_nothing_without_plugin_restart():
    service = SimpleNamespace()
    service.store = SimpleNamespace(settings=TianyiSettings(auto_restart_steam=True))
    service.plugin = SimpleNamespace()
    install_post_flow.InstallPostFlowMixin._schedule_auto_steam_restart(service, "g1", "Demo")
    assert getattr(service, "_auto_steam_restart_task", None) is None


def test_bad_restart_does_not_escape(monkeypatch):
    def boom():
        raise RuntimeError("systemctl failed")

    service = SimpleNamespace()
    service.store = SimpleNamespace(settings=TianyiSettings(auto_restart_steam=True))
    service.plugin = SimpleNamespace(_restart_steam_best_effort=boom)

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(install_post_flow.asyncio, "sleep", fake_sleep)

    async def scenario():
        install_post_flow.InstallPostFlowMixin._schedule_auto_steam_restart(service, "g1", "Demo")
        await service._auto_steam_restart_task

    asyncio.run(scenario())
