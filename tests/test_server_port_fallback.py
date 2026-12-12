"""本地服务端口占用回退测试（扫码登录/本地 Web 依赖服务）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import server_manager


def _plugin(tmp_path):
    return SimpleNamespace(
        server_running=False,
        server_port=59271,
        server_host="127.0.0.1",
        SETTINGS_KEY="freedeckcy_settings",
        SETTING_RUNNING="running",
        SETTING_PORT="port",
        SETTING_DOWNLOAD_DIR="download_dir",
        downloads_dir=str(tmp_path),
    )


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_pick_fallback_port_skips_busy(monkeypatch):
    monkeypatch.setattr(server_manager.utils, "is_port_in_use", lambda port: int(port) in {60000, 60001})
    assert server_manager._pick_fallback_port(60000, attempts=4) == 60002


def test_start_server_falls_back_when_port_busy(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    port = _free_port()
    fallback = _free_port()
    while fallback == port:
        fallback = _free_port()
    monkeypatch.setattr(server_manager.utils, "is_port_in_use", lambda value: int(value) == port)
    monkeypatch.setattr(server_manager, "_backup_settings_path", lambda plugin: str(tmp_path / "settings.json"))
    monkeypatch.setattr(server_manager, "_pick_fallback_port", lambda preferred, attempts=50: fallback)
    saved_ports = set(server_manager._ALLOWED_ORIGIN_PORTS)

    async def _scenario():
        result = await server_manager.start_server(plugin, port)
        assert result["status"] == "success", result
        assert result["port"] == fallback
        assert plugin.server_port == fallback
        assert fallback in server_manager._ALLOWED_ORIGIN_PORTS
        await server_manager.stop_server(plugin)

    try:
        asyncio.run(_scenario())
    finally:
        server_manager._ALLOWED_ORIGIN_PORTS.clear()
        server_manager._ALLOWED_ORIGIN_PORTS.update(saved_ports)


def test_start_server_reports_error_when_all_ports_busy(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    monkeypatch.setattr(server_manager.utils, "is_port_in_use", lambda value: True)
    monkeypatch.setattr(server_manager, "_backup_settings_path", lambda plugin: str(tmp_path / "settings.json"))

    result = asyncio.run(server_manager.start_server(plugin, 59271))
    assert result["status"] == "error"
    assert "占用" in result["message"]
    assert plugin.server_running is False
