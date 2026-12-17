"""GitHub 更新链路 TLS 降级默认关闭的行为测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
from types import SimpleNamespace

import pytest

import update_flow
from tianyi_service import TianyiService

SHA256_VALUE = hashlib.sha256(b"UPDATE-ZIP-BYTES").hexdigest()


def _capture_warnings(monkeypatch, logger) -> list[str]:
    records: list[str] = []

    def _fake_warning(message, *args, **kwargs):
        try:
            records.append(str(message) % args if args else str(message))
        except Exception:
            records.append(f"{message} {args}")

    monkeypatch.setattr(logger, "warning", _fake_warning)
    return records


def _service():
    service = TianyiService.__new__(TianyiService)
    service.store = SimpleNamespace(settings=SimpleNamespace(catalog_url=""))
    service._update_cache = None
    service._update_cache_at = 0.0
    service._update_tls_insecure = False
    return service


class _FakeContent:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size: int):
        step = max(1, int(size or 1))
        for index in range(0, len(self._body), step):
            yield self._body[index:index + step]


class _FakeResponse:
    def __init__(self, status: int = 200, payload=None, body: bytes = b""):
        self.status = status
        self._payload = payload
        self._body = body
        self.content = _FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        if self._body:
            return self._body.decode("utf-8", "replace")
        return json.dumps(self._payload or {})


def _install_fake_session(monkeypatch, *, attempts, ssl_flags):
    state = {"index": 0}

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, headers=None, **kwargs):
            index = min(state["index"], len(attempts) - 1)
            state["index"] += 1
            item = attempts[index]
            if isinstance(item, BaseException):
                raise item
            return _FakeResponse(**item)

    def _fake_connector(*args, **kwargs):
        ssl_flags.append(kwargs.get("ssl", "missing"))
        return None

    monkeypatch.setattr(update_flow.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(update_flow.aiohttp, "TCPConnector", _fake_connector)


def _release_payload() -> list:
    return [
        {
            "tag_name": "v0.59.0",
            "draft": False,
            "prerelease": False,
            "html_url": "https://github.com/hulong1989/freedeckCY/releases/tag/v0.59.0",
            "name": "0.59.0",
            "published_at": "2026-01-01T00:00:00Z",
            "assets": [
                {
                    "name": "freedeckCY-v0.59.0.zip",
                    "browser_download_url": "https://github.com/hulong1989/freedeckCY/releases/download/v0.59.0/freedeckCY-v0.59.0.zip",
                    "size": 16,
                    "digest": f"sha256:{SHA256_VALUE}",
                }
            ],
        }
    ]


def _download_update() -> dict:
    return {
        "ok": True,
        "current": "0.58.20",
        "latest": "0.59.0",
        "has_update": True,
        "tls_insecure": True,
        "assets": [
            {
                "name": "freedeckCY-v0.59.0.zip",
                "url": "https://github.com/hulong1989/freedeckCY/releases/download/v0.59.0/freedeckCY-v0.59.0.zip",
                "size": len(b"UPDATE-ZIP-BYTES"),
                "digest": f"sha256:{SHA256_VALUE}",
            }
        ],
    }


def test_github_cert_failure_fails_without_insecure_retry(monkeypatch):
    monkeypatch.delenv("FREEDECKCY_UPDATE_INSECURE_TLS", raising=False)
    ssl_flags: list = []
    _install_fake_session(
        monkeypatch,
        attempts=[ssl.SSLCertVerificationError("certificate verify failed")],
        ssl_flags=ssl_flags,
    )
    service = _service()
    result = asyncio.run(service._check_github_update("0.58.20"))
    assert result["ok"] is False
    assert result["tls_insecure"] is False
    assert "检查更新失败" in result["message"]
    assert "FREEDECKCY_UPDATE_INSECURE_TLS" in result["message"]
    # 默认只尝试证书校验模式一次；不自动降级。
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False
    assert service._update_tls_insecure is False


def test_github_cert_failure_retries_insecure_with_explicit_env(monkeypatch):
    monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", "1")
    warnings = _capture_warnings(monkeypatch, update_flow.logger)
    ssl_flags: list = []
    _install_fake_session(
        monkeypatch,
        attempts=[
            ssl.SSLCertVerificationError("certificate verify failed"),
            {"status": 200, "payload": _release_payload()},
        ],
        ssl_flags=ssl_flags,
    )
    service = _service()
    result = asyncio.run(service._check_github_update("0.58.20"))
    assert result["ok"] is True
    assert result["latest"] == "0.59.0"
    assert result["tls_insecure"] is True
    assert len(ssl_flags) == 2
    assert ssl_flags[0] is not False
    assert ssl_flags[1] is False
    assert service._update_tls_insecure is True
    assert any("FREEDECKCY_UPDATE_INSECURE_TLS" in record for record in warnings)


def test_github_non_cert_error_does_not_retry_even_with_env(monkeypatch):
    monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", "1")
    ssl_flags: list = []
    _install_fake_session(monkeypatch, attempts=[OSError("network unreachable")], ssl_flags=ssl_flags)
    service = _service()
    result = asyncio.run(service._check_github_update("0.58.20"))
    assert result["ok"] is False
    assert "network unreachable" in result["message"]
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("", False),
        ("0", False),
        ("false", False),
        ("2", False),
    ],
)
def test_update_insecure_tls_env_parsing(monkeypatch, value, expected):
    if value:
        monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", value)
    else:
        monkeypatch.delenv("FREEDECKCY_UPDATE_INSECURE_TLS", raising=False)
    assert update_flow.update_insecure_tls_enabled() is expected


def test_get_update_sha256_refuses_sha_asset_when_insecure(monkeypatch):
    warnings = _capture_warnings(monkeypatch, update_flow.logger)
    update = {
        "assets": [
            {"name": "freedeckCY-v0.59.0.zip", "url": "https://example.com/x.zip"},
            {"name": "freedeckCY-v0.59.0.zip.sha256", "url": "https://example.com/x.zip.sha256"},
        ]
    }
    asset = update["assets"][0]

    def _forbidden(*args, **kwargs):
        raise AssertionError("TLS 校验关闭时不应下载 .sha256 作为可信校验值")

    monkeypatch.setattr(update_flow.aiohttp, "ClientSession", _forbidden)
    service = _service()
    assert asyncio.run(service._get_update_sha256(update, asset, True)) == ""
    assert any(".sha256" in record for record in warnings)


def test_get_update_sha256_accepts_release_digest_when_insecure(monkeypatch):
    update = {
        "assets": [
            {
                "name": "freedeckCY-v0.59.0.zip",
                "url": "https://example.com/x.zip",
                "digest": f"sha256:{SHA256_VALUE}",
            }
        ]
    }

    def _forbidden(*args, **kwargs):
        raise AssertionError("已有 digest 时不应再发起网络请求")

    monkeypatch.setattr(update_flow.aiohttp, "ClientSession", _forbidden)
    service = _service()
    assert asyncio.run(service._get_update_sha256(update, update["assets"][0], True)) == SHA256_VALUE


def test_get_update_sha256_still_fetches_sha_asset_when_verified(monkeypatch):
    ssl_flags: list = []
    _install_fake_session(
        monkeypatch,
        attempts=[{"status": 200, "body": f"{SHA256_VALUE}  freedeckCY-v0.59.0.zip\n".encode("utf-8")}],
        ssl_flags=ssl_flags,
    )
    update = {
        "assets": [
            {"name": "freedeckCY-v0.59.0.zip", "url": "https://example.com/x.zip"},
            {"name": "freedeckCY-v0.59.0.zip.sha256", "url": "https://example.com/x.zip.sha256"},
        ]
    }
    service = _service()
    assert asyncio.run(service._get_update_sha256(update, update["assets"][0], False)) == SHA256_VALUE
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False


def test_prepare_update_install_rejects_sha_asset_only_after_insecure_check(monkeypatch):
    monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", "1")
    monkeypatch.setattr(update_flow.platform, "machine", lambda: "x86_64")
    service = _service()

    async def _fake_update(*args, **kwargs):
        return {
            "ok": True,
            "current": "0.58.20",
            "latest": "0.59.0",
            "has_update": True,
            "tls_insecure": True,
            "assets": [
                {
                    "name": "freedeckCY-v0.59.0.zip",
                    "url": "https://example.com/x.zip",
                    "size": 4,
                },
                {
                    "name": "freedeckCY-v0.59.0.zip.sha256",
                    "url": "https://example.com/x.zip.sha256",
                },
            ],
        }

    def _forbidden(*args, **kwargs):
        raise AssertionError("不应回退到未校验通道下载 .sha256")

    service.check_update = _fake_update  # type: ignore[method-assign]
    monkeypatch.setattr(update_flow.aiohttp, "ClientSession", _forbidden)
    result = asyncio.run(service.prepare_update_install())
    assert result["ok"] is False
    assert "SHA256" in result["message"]


def test_download_update_requires_env_for_insecure_download(monkeypatch, tmp_path):
    monkeypatch.setattr(update_flow.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(update_flow, "_default_update_download_dir", lambda: str(tmp_path / "dl"))
    warnings = _capture_warnings(monkeypatch, update_flow.logger)
    service = _service()

    async def _fake_update(*args, **kwargs):
        return dict(_download_update())

    service.check_update = _fake_update  # type: ignore[method-assign]

    # 1) 环境变量未设置：即使状态里残留 tls_insecure，也必须走校验模式。
    monkeypatch.delenv("FREEDECKCY_UPDATE_INSECURE_TLS", raising=False)
    ssl_flags: list = []
    _install_fake_session(
        monkeypatch,
        attempts=[{"status": 200, "body": b"UPDATE-ZIP-BYTES"}],
        ssl_flags=ssl_flags,
    )
    verified = asyncio.run(service.download_update())
    assert verified["ok"] is True
    assert verified["tls_insecure"] is False
    assert len(ssl_flags) == 1
    assert ssl_flags[0] is not False
    assert (tmp_path / "dl" / "freedeckCY-v0.59.0.zip").read_bytes() == b"UPDATE-ZIP-BYTES"

    # 2) 显式设置环境变量：允许降级并给出明确警告。
    monkeypatch.setenv("FREEDECKCY_UPDATE_INSECURE_TLS", "1")
    insecure_flags: list = []
    _install_fake_session(
        monkeypatch,
        attempts=[{"status": 200, "body": b"UPDATE-ZIP-BYTES"}],
        ssl_flags=insecure_flags,
    )
    insecure = asyncio.run(service.download_update())
    assert insecure["ok"] is True
    assert insecure["tls_insecure"] is True
    assert insecure_flags == [False]
    assert any("FREEDECKCY_UPDATE_INSECURE_TLS" in record for record in warnings)
