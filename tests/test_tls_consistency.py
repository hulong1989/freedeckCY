"""统一 TLS/CA、降级开关默认关闭与自检辅助测试（行为 + 源码混合断言）。"""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path
from types import SimpleNamespace

import pytest

import baidu_openapi_client
import baidu_qr
import tianyi_client
import update_flow
from tianyi_client import describe_tls_context

PY_MODULES = Path(__file__).resolve().parents[1] / "py_modules"


def test_describe_tls_context_uses_bundled_ca():
    info = describe_tls_context()
    assert info["ca_count"] >= 50
    assert info["insecure"] is False
    assert info["verify_mode"] != "CERT_NONE"
    assert "cacert.pem" in str(info["bundled_ca"])
    assert str(info["selected_ca_file"]).endswith("cacert.pem")


def test_network_modules_import_shared_tls_context():
    for name in (
        "qr_login.py",
        "baidu_qr.py",
        "baidu_openapi_client.py",
        "update_flow.py",
        "gamebanana_client.py",
        "nexus_client.py",
        "steam_workshop_client.py",
        "thunderstore_client.py",
        "web_sync_client.py",
        "mods_flow.py",
        "emulator_manager.py",
        "steam_shortcuts.py",
    ):
        source = (PY_MODULES / name).read_text(encoding="utf-8")
        assert "build_tls_context" in source or "make_aiohttp_connector" in source, name


def test_aria2_prefers_bundled_ca():
    source = (PY_MODULES / "aria2_manager.py").read_text(encoding="utf-8")
    assert 'os.path.join(os.path.dirname(os.path.realpath(__file__)), "cacert.pem")' in source


def test_openapi_ssl_context_uses_bundled_ca_even_with_bad_env(monkeypatch, tmp_path):
    bad = tmp_path / "bad-ca.pem"
    bad.write_text("", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_FILE", str(bad))
    context = baidu_openapi_client._build_ssl_context()
    assert len(context.get_ca_certs()) >= 50
    assert context.verify_mode != ssl.CERT_NONE


def test_openapi_ssl_context_fallback_also_prefers_bundled_ca(monkeypatch):
    def _boom():
        raise RuntimeError("shared tls helper unavailable")

    monkeypatch.setattr(tianyi_client, "build_tls_context", _boom)
    context = baidu_openapi_client._build_ssl_context()
    assert len(context.get_ca_certs()) >= 50
    assert context.verify_mode != ssl.CERT_NONE


def test_tls_downgrade_env_switches_default_off(monkeypatch):
    monkeypatch.delenv("FREEDECKCY_UPDATE_INSECURE_TLS", raising=False)
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    assert update_flow.update_insecure_tls_enabled() is False
    assert baidu_qr.baidu_insecure_tls_enabled() is False
    monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", "1")
    monkeypatch.setenv("FREEDECK_BAIDU_INSECURE_TLS", "1")
    assert update_flow.update_insecure_tls_enabled() is True
    assert baidu_qr.baidu_insecure_tls_enabled() is True


def test_github_update_cert_failure_does_not_auto_downgrade(monkeypatch):
    monkeypatch.delenv("FREEDECKCY_UPDATE_INSECURE_TLS", raising=False)
    flags: list = []

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, headers=None, **kwargs):
            raise ssl.SSLCertVerificationError("certificate verify failed")

    def _connector(*args, **kwargs):
        flags.append(kwargs.get("ssl", "missing"))
        return None

    monkeypatch.setattr(update_flow.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(update_flow.aiohttp, "TCPConnector", _connector)
    service = update_flow.UpdateFlowMixin.__new__(update_flow.UpdateFlowMixin)
    service.store = SimpleNamespace(settings=SimpleNamespace(catalog_url=""))
    service._update_tls_insecure = False
    result = asyncio.run(update_flow.UpdateFlowMixin._check_github_update(service, "0.58.20"))
    assert result["ok"] is False
    assert result["tls_insecure"] is False
    assert len(flags) == 1
    assert flags[0] is not False


def test_baidu_urllib_cert_failure_does_not_auto_downgrade(monkeypatch):
    monkeypatch.delenv("FREEDECK_BAIDU_INSECURE_TLS", raising=False)
    calls: list = []

    def _fake_fetch(url, params=None, *, timeout=15.0, insecure=False, cookies=None):
        calls.append((bool(insecure), dict(cookies or {})))
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(baidu_qr, "_urllib_fetch", _fake_fetch)
    with pytest.raises(ssl.SSLCertVerificationError):
        baidu_qr._urllib_get_text("https://passport.baidu.com/x")
    assert calls == [(False, {})]


def test_source_downgrade_paths_are_env_gated():
    update_src = (PY_MODULES / "update_flow.py").read_text(encoding="utf-8")
    assert "for insecure in (False, True)" not in update_src
    assert "update_insecure_tls_enabled()" in update_src
    assert "FREEDECKCY_UPDATE_INSECURE_TLS" in update_src
    assert "拒绝下载 .sha256" in update_src

    baidu_src = (PY_MODULES / "baidu_qr.py").read_text(encoding="utf-8")
    assert "baidu_insecure_tls_enabled()" in baidu_src
    assert "attempts = [True, False]" not in baidu_src
    assert "FREEDECK_BAIDU_INSECURE_TLS" in baidu_src

    openapi_src = (PY_MODULES / "baidu_openapi_client.py").read_text(encoding="utf-8")
    assert "build_tls_context" in openapi_src
    assert "cacert.pem" in openapi_src
