"""P1.4 seam tests: FREEDECKCY_CLOUD_IMPL dispatch and Node fallback."""

from __future__ import annotations

import asyncio

import pytest

import tianyi_client as tc
from tianyi_client import ResolvedShare, TianyiApiError


def test_resolve_cloud_impl_values(monkeypatch):
    assert tc.resolve_cloud_impl({}) == "auto"
    assert tc.resolve_cloud_impl({"FREEDECKCY_CLOUD_IMPL": "python"}) == "python"
    assert tc.resolve_cloud_impl({"FREEDECKCY_CLOUD_IMPL": "py"}) == "python"
    assert tc.resolve_cloud_impl({"FREEDECKCY_CLOUD_IMPL": "node"}) == "node"
    assert tc.resolve_cloud_impl({"FREEDECKCY_CLOUD_IMPL": "nonsense"}) == "auto"
    assert tc.resolve_cloud_impl({"FREEDECKCY_CLOUD_IMPL": "  "}) == "auto"


def test_python_mode_never_calls_node(monkeypatch):
    calls = []

    async def fake_python(**kwargs):
        calls.append("python")
        return {"impl": "python"}

    async def fake_js(**kwargs):
        calls.append("node")
        return {"impl": "node"}

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "python")
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_python", fake_python)
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_js", fake_js)
    result = asyncio.run(tc._invoke_cloud_helper(action="list_versions", payload={}))
    assert result == {"impl": "python"}
    assert calls == ["python"]


def test_node_mode_never_calls_python(monkeypatch):
    calls = []

    async def fake_python(**kwargs):
        calls.append("python")
        return {"impl": "python"}

    async def fake_js(**kwargs):
        calls.append("node")
        return {"impl": "node"}

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "node")
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_python", fake_python)
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_js", fake_js)
    result = asyncio.run(tc._invoke_cloud_helper(action="list_versions", payload={}))
    assert result == {"impl": "node"}
    assert calls == ["node"]


def test_auto_prefers_python(monkeypatch):
    calls = []

    async def fake_python(**kwargs):
        calls.append("python")
        return {"impl": "python"}

    async def fake_js(**kwargs):
        calls.append("node")
        return {"impl": "node"}

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_python", fake_python)
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_js", fake_js)
    result = asyncio.run(tc._invoke_cloud_helper(action="list_versions", payload={}))
    assert result == {"impl": "python"}
    assert calls == ["python"]


def test_auto_falls_back_to_node_only_when_python_missing(monkeypatch):
    async def fake_python(**kwargs):
        raise ModuleNotFoundError("no tianyi_cloud_upload")

    async def fake_js(**kwargs):
        return {"impl": "node", "action": kwargs.get("action")}

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_python", fake_python)
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_js", fake_js)
    result = asyncio.run(tc._invoke_cloud_helper(action="list_versions", payload={}))
    assert result == {"impl": "node", "action": "list_versions"}


def test_auto_does_not_fallback_on_business_error(monkeypatch):
    """上传是写操作：业务错误不能静默重试 Node（避免重复上传副作用）。"""
    calls = []

    async def fake_python(**kwargs):
        calls.append("python")
        raise TianyiApiError("upload failed")

    async def fake_js(**kwargs):
        calls.append("node")
        return {"impl": "node"}

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_python", fake_python)
    monkeypatch.setattr(tc, "_invoke_cloud_helper_via_js", fake_js)
    with pytest.raises(TianyiApiError):
        asyncio.run(tc._invoke_cloud_helper(action="upload", payload={}))
    assert calls == ["python"]


def test_share_auto_python_then_node_readonly_fallback(monkeypatch):
    calls = []
    fallback = ResolvedShare(share_code="c", share_id="s", pwd="", files=[])

    async def fake_python(share_url, cookie):
        calls.append("python")
        raise TianyiApiError("python resolver failed")

    async def fake_js(share_url, cookie):
        calls.append("node")
        return fallback

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    monkeypatch.setattr(tc, "_resolve_share_via_python", fake_python)
    monkeypatch.setattr(tc, "_resolve_share_via_js", fake_js)
    assert asyncio.run(tc._resolve_share_fallback("url", "cookie")) is fallback
    assert calls == ["python", "node"]


def test_share_python_mode_never_calls_node(monkeypatch):
    calls = []
    resolved = ResolvedShare(share_code="c", share_id="s", pwd="", files=[])

    async def fake_python(share_url, cookie):
        calls.append("python")
        return resolved

    async def fake_js(share_url, cookie):
        calls.append("node")
        return resolved

    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "python")
    monkeypatch.setattr(tc, "_resolve_share_via_python", fake_python)
    monkeypatch.setattr(tc, "_resolve_share_via_js", fake_js)
    assert asyncio.run(tc._resolve_share_fallback("url", "cookie")) is resolved
    assert calls == ["python"]


def test_upload_impl_forwards_expected_payload(monkeypatch):
    captured = {}

    async def fake_dispatch(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(tc, "_invoke_cloud_helper", fake_dispatch)
    result = asyncio.run(
        tc._upload_archive_via_impl(
            cookie="c",
            access_token="a",
            session_key="s",
            local_file_path="/tmp/x.7z",
            remote_folder_parts=["games", "g1"],
            remote_name="x.7z",
        )
    )
    assert result == {"ok": True}
    assert captured["action"] == "upload"
    assert captured["payload"]["remote_folder_parts"] == ["games", "g1"]
    assert captured["payload"]["remote_name"] == "x.7z"
