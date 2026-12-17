"""更新流程 mixin 的拆分契约。"""

from __future__ import annotations

import asyncio
import time

from tianyi_service import TianyiService
from update_flow import (
    UpdateFlowMixin,
    _default_update_download_dir,
    _is_windows_client_tag,
    _parse_version,
    _select_plugin_release,
)


def _service(current: str = "0.44.0") -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service._update_cache = None
    service._update_cache_at = 0.0
    service._plugin_version = lambda: current  # type: ignore[method-assign]
    return service


def _update(version: str, source: str) -> dict:
    return {
        "ok": True,
        "source": source,
        "current": "0.44.0",
        "latest": version,
        "has_update": _parse_version(version) > _parse_version("0.44.0"),
        "assets": [],
    }


def test_update_flow_mixin_wired_into_service():
    assert issubclass(TianyiService, UpdateFlowMixin)
    for name in ("_check_server_update", "_check_github_update", "check_update", "download_update"):
        assert hasattr(TianyiService, name)


def test_update_version_parser_handles_suffixes():
    assert _parse_version("v0.26.42") > _parse_version("0.26.41")
    assert _parse_version("1.2.3-beta") == (1, 2, 3)


def test_update_package_uses_internal_downloads_dir():
    path = _default_update_download_dir()
    assert path.endswith("/Downloads") or path.endswith("\\Downloads")


def test_server_update_still_wins_when_newer():
    service = _service()

    async def server(current):
        return _update("0.45.0", "server")

    async def github(current):
        raise AssertionError("server 已有更新时不应再请求 GitHub")

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "server" and result["latest"] == "0.45.0"


def test_server_result_resets_stale_insecure_flag():
    """上一次 GitHub 降级状态不能污染本次自有服务器（已验签）更新结果。"""
    service = _service()
    service._update_tls_insecure = True

    async def server(current):
        return _update("0.45.0", "server")

    async def github(current):
        raise AssertionError("server 已有更新时不应再请求 GitHub")

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "server"
    assert service._update_tls_insecure is False


def test_stale_server_falls_back_to_github():
    service = _service()

    async def server(current):
        return _update("0.36.0", "server")

    async def github(current):
        return _update("0.45.0", "github")

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "github" and result["latest"] == "0.45.0"


def test_stale_server_kept_when_github_fails():
    service = _service()

    async def server(current):
        return _update("0.36.0", "server")

    async def github(current):
        return {"ok": False, "current": current, "message": "offline"}

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "server" and result["latest"] == "0.36.0"


def test_github_result_used_when_server_unavailable():
    service = _service()

    async def server(current):
        return None

    async def github(current):
        return _update("0.45.0", "github")

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "github" and result["has_update"] is True


def test_stale_server_does_not_get_cached_as_fresh(monkeypatch):
    """回退 GitHub 后缓存结果也应标记为 GitHub，避免展示错误的服务器版本。"""
    service = _service()
    service._update_cache = None
    service._update_cache_at = 0.0

    async def server(current):
        return _update("0.36.0", "server")

    async def github(current):
        return {"ok": False, "current": current, "message": "offline"}

    service._check_server_update = server  # type: ignore[method-assign]
    service._check_github_update = github  # type: ignore[method-assign]
    result = asyncio.run(service.check_update(force=True))
    assert result["source"] == "server"
    assert service._update_cache is not None
    assert service._update_cache["latest"] == "0.36.0"
    assert time.time() - service._update_cache_at < 5


def test_windows_client_release_tag_is_ignored():
    assert _is_windows_client_tag("win-v0.9.7")
    assert _is_windows_client_tag("win-v0.8.0")
    assert not _is_windows_client_tag("v0.57.0")
    assert not _is_windows_client_tag("0.57.0")


def test_github_latest_selection_skips_windows_client_release():
    releases = [
        {"tag_name": "win-v0.9.7", "draft": False, "prerelease": False},
        {"tag_name": "win-v0.9.6", "draft": False, "prerelease": False},
        {"tag_name": "v0.57.0", "draft": False, "prerelease": False},
        {"tag_name": "v0.56.0", "draft": False, "prerelease": False},
    ]
    selected = _select_plugin_release(releases)
    assert selected is not None
    assert selected["tag_name"] == "v0.57.0"


def test_github_latest_selection_returns_none_when_only_windows_releases():
    releases = [
        {"tag_name": "win-v0.9.7", "draft": False, "prerelease": False},
    ]
    assert _select_plugin_release(releases) is None
