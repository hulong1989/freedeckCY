"""迅雷网盘接入：来源识别、登录态、安装计划/任务、直链、诊断与备份脱敏。

离线测试：所有网络与 aria2 交互均打桩，不联网、不起 aria2。
"""

from __future__ import annotations

import asyncio
import copy
import csv
import json
from types import SimpleNamespace

import pytest

import backup_migrate
import diagnostics_flow
import install_flow
import login_flow
import service_common
import submission
import tianyi_service as svc
from game_catalog import (
    PROVIDER_LABELS,
    GameCatalog,
    GameCatalogEntry,
    _is_valid_share_url,
    _provider_for,
)
from tianyi_client import ResolvedFile, ResolvedShare, TianyiApiError
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore, TianyiTaskRecord, XunleiLoginState
from xunlei_client import XUNLEI_REFERER, XUNLEI_UA, XunleiApiError

CATALOG_FIELDS = [
    "game_id", "title", "category_parent", "categories", "package_name", "server",
    "down_url", "shorturl", "pwd", "openpath", "filesize_z", "list_filesize",
    "platform", "cover_url", "cover_portrait_url", "steam_appid",
]

XUNLEI_SHARE_URL = "https://pan.xunlei.com/s/VNabc123def456?pwd=4f2a"
XUNLEI_AUTHORIZATION = "Bearer demo-xunlei-auth"
XUNLEI_COOKIE = "xlly=demo-cookie; sessionid=abc"
XUNLEI_DEVICE_ID = "0123456789abcdef0123456789abcdef"


def _service(tmp_path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "dl"),
        install_dir=str(tmp_path / "in"),
    )
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path / "dl"), server_running=False, server_port=0)
    service.catalog = SimpleNamespace(
        entries=[],
        get_by_game_id=lambda game_id: None,
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    service._post_process_failures = {}
    service._readd_attempts = {}
    service._task_sync_misses = {}
    service._post_process_jobs = {}
    return service


def _xunlei_entry(game_id: str = "x1", *, title: str = "Xunlei Game") -> GameCatalogEntry:
    return GameCatalogEntry(
        game_id=game_id,
        title=title,
        category_parent="5",
        categories="动作冒险",
        server="x",
        down_url=XUNLEI_SHARE_URL,
        pwd="4f2a",
        openpath="XunleiGame/XunleiGame.7z",
        size_bytes=0,
        size_text="",
        platform="pc",
    )


def _xunlei_task(*, task_id: str = "t1", gid: str = "gid1", share_ctx=None) -> TianyiTaskRecord:
    return TianyiTaskRecord(
        task_id=task_id,
        gid=gid,
        game_id="x1",
        game_title="Xunlei Game",
        share_code="VNabc123def456",
        share_id="VNabc123def456",
        file_id="f1",
        file_name="XunleiGame.7z",
        download_dir="/tmp/dl",
        local_path="/tmp/dl/XunleiGame.7z",
        status="error",
        progress=0.0,
        speed=0,
        provider="xunlei",
        share_url=XUNLEI_SHARE_URL,
        share_ctx=dict(
            share_ctx
            if share_ctx is not None
            else {
                "provider": "xunlei",
                "share_id": "VNabc123def456",
                "pass_code": "4f2a",
                "pass_code_token": "pct-1",
                "device_id": XUNLEI_DEVICE_ID,
                "files": [
                    {
                        "file_id": "f1",
                        "name": "XunleiGame.7z",
                        "size": 10,
                        "is_folder": False,
                        "folder_id": "",
                        "download_url": "https://dl.example/xunlei",
                    }
                ],
            }
        ),
    )


# ---------------------------------------------------------------------------
# 1) URL / provider 识别
# ---------------------------------------------------------------------------


def test_share_provider_detects_xunlei_and_others() -> None:
    assert svc._share_provider("https://pan.xunlei.com/s/VNabc123") == "xunlei"
    assert svc._share_provider("https://www.pan.xunlei.com/s/VNabc123?pwd=4f2a") == "xunlei"
    assert service_common._is_xunlei_share_url("https://pan.xunlei.com/s/VNabc123") is True
    assert service_common._is_xunlei_share_url("https://pan.xunlei.com/") is False
    assert service_common._is_xunlei_share_url("https://pan.baidu.com/s/1abc") is False
    assert service_common._is_xunlei_share_url("https://example.com/s/VNabc") is False
    # 既有来源不受影响
    assert svc._share_provider("https://cloud.189.cn/t/abc") == "tianyi"
    assert svc._share_provider("https://pan.baidu.com/s/1abc") == "baidu"
    assert svc._share_provider("https://pan.quark.cn/s/abc123def456") == "quark"
    assert svc._share_provider("https://example.com") == ""


def test_game_catalog_xunlei_label_and_server_code() -> None:
    assert PROVIDER_LABELS["xunlei"] == "迅雷网盘"
    assert _provider_for("x", XUNLEI_SHARE_URL) == "xunlei"
    assert _provider_for("xunlei", "") == "xunlei"
    assert _provider_for("", XUNLEI_SHARE_URL) == "xunlei"
    assert _is_valid_share_url(XUNLEI_SHARE_URL) is True
    assert _is_valid_share_url("https://pan.xunlei.com/") is False
    assert _is_valid_share_url("https://pan.xunlei.com/VNabc123") is False


def test_game_catalog_lists_xunlei_entry(tmp_path) -> None:
    path = tmp_path / "catalog.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CATALOG_FIELDS)
        writer.writeheader()
        writer.writerow(
            {
                "game_id": "x1",
                "title": "Xunlei Only",
                "server": "x",
                "down_url": XUNLEI_SHARE_URL,
                "openpath": "XunleiOnly/XunleiOnly.7z",
                "platform": "pc",
                "filesize_z": "1024",
                "list_filesize": "1 KB",
            }
        )
    catalog = GameCatalog(str(path))
    catalog.load()
    result = catalog.list(page_size=10)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["provider"] == "xunlei"
    assert item["provider_label"] == "迅雷网盘"


def test_submission_recognizes_xunlei_without_mislabeling_others() -> None:
    assert submission._share_provider(XUNLEI_SHARE_URL) == "xunlei"
    assert submission._share_provider("https://cloud.189.cn/t/abc") == "tianyi"
    assert submission._parse_share_url(XUNLEI_SHARE_URL) == ("VNabc123def456", "4f2a")

    data = {
        "name": "Xunlei Game",
        "platform": "pc",
        "share_url": XUNLEI_SHARE_URL,
        "openpath": "XunleiGame/XunleiGame.7z",
    }
    normalized, errors, _warnings = submission.validate_submission(data)
    assert errors == []
    row = submission.build_catalog_row(normalized, "99")
    assert row["server"] == "x"
    assert row["down_url"].startswith("https://pan.xunlei.com/s/VNabc123def456")
    assert row["shorturl"] == "VNabc123def456"


def test_submission_rejects_invalid_xunlei_url() -> None:
    with pytest.raises(submission.ShareUrlError):
        submission._parse_share_url("https://pan.xunlei.com/not-a-share")
    data = {
        "name": "Bad Xunlei",
        "platform": "pc",
        "share_url": "https://pan.xunlei.com/",
        "openpath": "Bad/Bad.7z",
    }
    _normalized, errors, _warnings = submission.validate_submission(data)
    assert any("share_url 无效" in item for item in errors)


# ---------------------------------------------------------------------------
# 2) 登录态：XunleiLoginState / store / login_flow / backup 脱敏
# ---------------------------------------------------------------------------


def test_xunlei_login_state_logged_in_detection() -> None:
    assert XunleiLoginState(authorization="Bearer x").logged_in is True
    assert XunleiLoginState(cookie="xlly=1").logged_in is True
    assert XunleiLoginState(authorization="", cookie="", user_account="u").logged_in is False
    assert XunleiLoginState().logged_in is False


def test_store_roundtrips_xunlei_login(tmp_path) -> None:
    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.xunlei_login.authorization = XUNLEI_AUTHORIZATION
    store.xunlei_login.cookie = XUNLEI_COOKIE
    store.xunlei_login.user_account = "迅雷用户"
    store.xunlei_login.updated_at = 1700000000
    store.save()

    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.authorization == XUNLEI_AUTHORIZATION
    assert reloaded.xunlei_login.cookie == XUNLEI_COOKIE
    assert reloaded.xunlei_login.user_account == "迅雷用户"
    assert reloaded.xunlei_login.updated_at == 1700000000
    assert reloaded.xunlei_login.logged_in is True


def test_login_flow_save_check_clear_xunlei_credentials(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)

    saved = asyncio.run(
        service.save_xunlei_credentials(
            "authorization: Bearer demo-auth",
            "Cookie: xlly=demo-cookie",
            "手动账号",
        )
    )
    assert saved["ok"] is True
    assert saved["logged_in"] is True
    assert saved["has_authorization"] is True
    assert saved["has_cookie"] is True
    assert "warning" not in saved
    assert service.store.xunlei_login.authorization == "Bearer demo-auth"
    assert service.store.xunlei_login.cookie == "xlly=demo-cookie"
    assert service.store.xunlei_login.user_account == "手动账号"
    assert "demo-auth" not in json.dumps(saved, ensure_ascii=False)
    assert "demo-cookie" not in json.dumps(saved, ensure_ascii=False)

    payload = service._xunlei_login_payload()
    assert payload["logged_in"] is True
    assert payload["user_account"] == "手动账号"
    assert "demo-auth" not in json.dumps(payload, ensure_ascii=False)
    assert "demo-cookie" not in json.dumps(payload, ensure_ascii=False)

    async def _fake_health(authorization: str, cookie: str):
        assert authorization == "Bearer demo-auth"
        assert cookie == "xlly=demo-cookie"
        return {
            "ok": True,
            "stage": "ok",
            "message": "迅雷网盘登录正常",
            "error": "",
            "user": "迅雷用户",
            "has_authorization": True,
            "has_cookie": True,
        }

    monkeypatch.setattr(login_flow, "check_xunlei_health", _fake_health)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is True
    assert health["user"] == "迅雷用户"
    assert health["stage"] == "ok"
    assert service.store.xunlei_login.user_account == "迅雷用户"
    assert "demo-auth" not in json.dumps(health, ensure_ascii=False)
    assert "demo-cookie" not in json.dumps(health, ensure_ascii=False)

    cleared = asyncio.run(service.clear_xunlei_login())
    assert cleared["ok"] is True
    assert cleared["logged_in"] is False
    assert service.store.xunlei_login.authorization == ""
    assert service.store.xunlei_login.cookie == ""


def test_login_flow_rejects_empty_xunlei_credentials(tmp_path) -> None:
    service = _service(tmp_path)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service.save_xunlei_credentials("", "   "))
    assert excinfo.value.diagnostics.get("stage") == "xunlei_login"

    # 只填写 Cookie：允许保存，但提示需要登录的分享可能失败。
    saved = asyncio.run(service.save_xunlei_credentials("", "xlly=demo-cookie"))
    assert saved["ok"] is True
    assert saved["has_authorization"] is False
    assert saved["has_cookie"] is True
    assert "warning" in saved


def test_backup_migrate_redacts_xunlei_login() -> None:
    assert "xunlei_login" in backup_migrate._LOGIN_SECTIONS
    raw = json.dumps(
        {
            "xunlei_login": {
                "authorization": XUNLEI_AUTHORIZATION,
                "cookie": XUNLEI_COOKIE,
                "user_account": "u",
                "updated_at": 1,
            },
            "settings": {"download_dir": "/old/dl"},
        }
    ).encode("utf-8")
    result = backup_migrate._sanitize_state_bytes(raw, include_cloud_index=True)
    sanitized = result["sanitized"]
    assert "xunlei_login" not in sanitized
    assert any(item["json_path"] == "xunlei_login" for item in result["redactions"])
    dumped = json.dumps(sanitized, ensure_ascii=False)
    assert "demo-xunlei-auth" not in dumped
    assert "demo-cookie" not in dumped


# ---------------------------------------------------------------------------
# 3) 安装链路：plan / 建任务 / 直链 / 重取直链
# ---------------------------------------------------------------------------


def test_build_install_plan_xunlei_public_share_without_login(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.catalog = SimpleNamespace(
        entries=[_xunlei_entry()],
        get_by_game_id=lambda game_id: _xunlei_entry() if str(game_id) == "x1" else None,
    )
    expected_ctx = {
        "provider": "xunlei",
        "share_id": "VNabc123def456",
        "pass_code": "4f2a",
        "device_id": "deadbeefdeadbeefdeadbeefdeadbeef",
        "files": [],
    }
    captured = {}

    async def _fake_resolve(share_url, authorization="", cookie="", *, device_id="", **kwargs):
        captured.update(
            {
                "share_url": share_url,
                "authorization": authorization,
                "cookie": cookie,
                "device_id": device_id,
            }
        )
        resolved = ResolvedShare(
            share_code="VNabc123def456",
            share_id="VNabc123def456",
            pwd="4f2a",
            files=[ResolvedFile(file_id="f1", name="XunleiGame.7z", size=100, is_folder=False)],
        )
        return resolved, expected_ctx

    monkeypatch.setattr(install_flow, "resolve_xunlei_share", _fake_resolve)
    plan = asyncio.run(service._build_install_plan(game_id="x1"))
    assert plan["provider"] == "xunlei"
    assert plan["share_ctx"] == expected_ctx
    assert plan["share_code"] == "VNabc123def456"
    assert plan["files"][0]["file_id"] == "f1"
    assert plan["game_title"] == "Xunlei Game"
    # 未登录也能解析公开分享：Authorization/Cookie 传空串。
    assert captured["authorization"] == ""
    assert captured["cookie"] == ""


def test_build_install_plan_xunlei_reuses_persisted_device_id(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.tasks = [
        _xunlei_task(task_id="old", share_ctx={"provider": "xunlei", "device_id": XUNLEI_DEVICE_ID})
    ]
    service.catalog = SimpleNamespace(
        entries=[_xunlei_entry()],
        get_by_game_id=lambda game_id: _xunlei_entry() if str(game_id) == "x1" else None,
    )
    captured = {}

    async def _fake_resolve(share_url, authorization="", cookie="", *, device_id="", **kwargs):
        captured["device_id"] = device_id
        resolved = ResolvedShare(
            share_code="VNabc123def456",
            share_id="VNabc123def456",
            pwd="4f2a",
            files=[ResolvedFile(file_id="f1", name="XunleiGame.7z", size=100, is_folder=False)],
        )
        return resolved, {"provider": "xunlei", "device_id": device_id}

    monkeypatch.setattr(install_flow, "resolve_xunlei_share", _fake_resolve)
    asyncio.run(service._build_install_plan(game_id="x1"))
    assert captured["device_id"] == XUNLEI_DEVICE_ID


def test_build_install_plan_xunlei_passes_stored_credentials(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = "authorization: Bearer demo-auth"
    service.store.xunlei_login.cookie = "Cookie: xlly=demo-cookie"
    service.catalog = SimpleNamespace(
        entries=[_xunlei_entry()],
        get_by_game_id=lambda game_id: _xunlei_entry() if str(game_id) == "x1" else None,
    )
    captured = {}

    async def _fake_resolve(share_url, authorization="", cookie="", *, device_id="", **kwargs):
        captured["authorization"] = authorization
        captured["cookie"] = cookie
        resolved = ResolvedShare(
            share_code="VNabc123def456",
            share_id="VNabc123def456",
            pwd="4f2a",
            files=[ResolvedFile(file_id="f1", name="XunleiGame.7z", size=100, is_folder=False)],
        )
        return resolved, {"provider": "xunlei"}

    monkeypatch.setattr(install_flow, "resolve_xunlei_share", _fake_resolve)
    asyncio.run(service._build_install_plan(game_id="x1"))
    assert captured["authorization"] == "Bearer demo-auth"
    assert captured["cookie"] == "xlly=demo-cookie"


def test_build_install_plan_xunlei_resolve_error_has_code_stage(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.catalog = SimpleNamespace(
        entries=[_xunlei_entry()],
        get_by_game_id=lambda game_id: _xunlei_entry() if str(game_id) == "x1" else None,
    )

    async def _fake_resolve(share_url, authorization="", cookie="", *, device_id="", **kwargs):
        raise XunleiApiError(
            "分享访问被拒绝",
            code=403,
            status=403,
            stage="auth",
            diagnostics={"stage": "auth"},
        )

    monkeypatch.setattr(install_flow, "resolve_xunlei_share", _fake_resolve)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._build_install_plan(game_id="x1"))
    diagnostics = excinfo.value.diagnostics
    assert diagnostics["provider"] == "xunlei"
    assert diagnostics["code"] == 403
    assert diagnostics["stage"] == "auth"
    assert "Authorization/Cookie" in str(excinfo.value)
    assert "demo-xunlei-auth" not in json.dumps(diagnostics, ensure_ascii=False)


def test_create_xunlei_tasks_uses_download_headers_and_compacts_ctx(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = "Bearer demo-auth"
    service.store.xunlei_login.cookie = "xlly=demo-cookie"
    calls = []

    class _FakeAria2:
        async def ensure_running(self):
            return None

        async def add_uri(self, **kwargs):
            calls.append(kwargs)
            return "gid-xunlei"

    service.aria2 = _FakeAria2()
    share_ctx = {
        "provider": "xunlei",
        "share_id": "VNabc123def456",
        "pass_code": "4f2a",
        "pass_code_token": "pct-1",
        "device_id": XUNLEI_DEVICE_ID,
        "share_url": XUNLEI_SHARE_URL,
        "files": [
            {
                "file_id": "f1",
                "name": "XunleiGame.7z",
                "size": 100,
                "is_folder": False,
                "download_url": "https://dl.example/inline",
            }
        ],
        "_authorization": "Bearer demo-auth",
        "_cookie": "xlly=demo-cookie",
    }

    async def _fake_fetch(fetch_ctx, file_id, file_name="", **kwargs):
        assert fetch_ctx["_authorization"] == "Bearer demo-auth"
        assert fetch_ctx["_cookie"] == "xlly=demo-cookie"
        assert file_id == "f1"
        assert file_name == "XunleiGame.7z"
        return "https://dl.example/xunlei"

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    plan = {
        "provider": "xunlei",
        "share_url": XUNLEI_SHARE_URL,
        "share_ctx": share_ctx,
        "share_id": "VNabc123def456",
        "share_code": "VNabc123def456",
        "game_id": "x1",
        "game_title": "Xunlei Game",
        "openpath": "XunleiGame/XunleiGame.7z",
        "download_dir": str(tmp_path / "dl"),
        "platform": "pc",
        "files": [{"file_id": "f1", "name": "XunleiGame.7z", "size": 100}],
    }
    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))

    assert calls[0]["direct_url"] == "https://dl.example/xunlei"
    assert calls[0]["cookie"] == ""
    assert calls[0]["referer"] == XUNLEI_REFERER
    assert calls[0]["user_agent"] == XUNLEI_UA
    assert tasks[0].provider == "xunlei"
    persisted = tasks[0].share_ctx
    assert persisted["provider"] == "xunlei"
    assert persisted["device_id"] == XUNLEI_DEVICE_ID
    assert "_authorization" not in persisted
    assert "_cookie" not in persisted
    assert "download_url" not in persisted["files"][0]
    dumped = json.dumps(persisted, ensure_ascii=False)
    assert "demo-auth" not in dumped
    assert "demo-cookie" not in dumped


def test_fetch_xunlei_direct_url_wraps_error_with_code_stage(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = XUNLEI_AUTHORIZATION

    async def _fake_fetch(share_ctx, file_id, file_name="", **kwargs):
        assert share_ctx["_authorization"] == "Bearer demo-xunlei-auth"
        raise XunleiApiError("forbidden", code=403, status=403, stage="auth")

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._fetch_xunlei_direct_url({"provider": "xunlei"}, "f1", "a.7z"))
    diagnostics = excinfo.value.diagnostics
    assert diagnostics["provider"] == "xunlei"
    assert diagnostics["code"] == 403
    assert diagnostics["stage"] == "auth"
    assert "Authorization/Cookie" in str(excinfo.value)


def test_fetch_xunlei_direct_url_works_without_login(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)

    async def _fake_fetch(share_ctx, file_id, file_name="", **kwargs):
        assert share_ctx["_authorization"] == ""
        assert share_ctx["_cookie"] == ""
        return "https://dl.example/public"

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    url = asyncio.run(service._fetch_xunlei_direct_url({"provider": "xunlei"}, "f1"))
    assert url == "https://dl.example/public"


def test_readd_xunlei_task_replaces_uri_with_download_headers(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            captured["replace"] = (gid, url)

        async def add_uri(self, **kwargs):
            captured["add"] = kwargs
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        assert file_id == "f1"
        assert file_name == "XunleiGame.7z"
        return "https://dl.example/readd"

    monkeypatch.setattr(service, "_fetch_xunlei_direct_url", _fake_fetch)
    task = _xunlei_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["replace"] == ("gid1", "https://dl.example/readd")
    assert task.status == "waiting"


def test_readd_xunlei_task_falls_back_to_add_uri_when_gid_gone(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            raise RuntimeError("gid gone")

        async def add_uri(self, **kwargs):
            captured.update(kwargs)
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        return "https://dl.example/readd2"

    monkeypatch.setattr(service, "_fetch_xunlei_direct_url", _fake_fetch)
    task = _xunlei_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["cookie"] == ""
    assert captured["referer"] == XUNLEI_REFERER
    assert captured["user_agent"] == XUNLEI_UA
    assert task.gid == "gid-new"


def test_readd_xunlei_failure_persists_diagnostic_without_credentials(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = XUNLEI_AUTHORIZATION

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        raise TianyiApiError(
            "迅雷网盘直链获取失败：访问被拒绝",
            diagnostics={"stage": "auth", "code": 403, "provider": "xunlei"},
        )

    monkeypatch.setattr(service, "_fetch_xunlei_direct_url", _fake_fetch)
    task = _xunlei_task()
    service.store.tasks = [task]
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is False
    last_error = task.share_ctx["last_error"]
    assert last_error["code"] == 403
    assert last_error["stage"] == "auth"
    assert last_error["provider"] == "xunlei"

    report = asyncio.run(service.diagnose_task("t1"))
    assert report["provider"] == "xunlei"
    assert report["error_code"] == 403
    assert report["error_stage"] == "auth"
    assert "demo-xunlei-auth" not in json.dumps(report, ensure_ascii=False)


def test_catalog_provider_key_supports_xunlei() -> None:
    assert TianyiService._catalog_provider_key(SimpleNamespace(server="x", down_url="")) == "xunlei"
    assert (
        TianyiService._catalog_provider_key(SimpleNamespace(server="", down_url=XUNLEI_SHARE_URL))
        == "xunlei"
    )
    assert (
        TianyiService._catalog_provider_key(SimpleNamespace(server="q", down_url="https://pan.quark.cn/s/abc"))
        == "quark"
    )


def test_provider_error_detail_extracts_xunlei_fields() -> None:
    detail = service_common._provider_error_detail(
        XunleiApiError("需要登录", code=403, status=403, stage="auth")
    )
    assert detail["code"] == 403
    assert detail["stage"] == "auth"
    assert "需要登录" in detail["message"]

    wrapped = TianyiApiError(
        "迅雷网盘直链获取失败",
        diagnostics={"provider": "xunlei", "code": 16, "stage": "xunlei_direct_url"},
    )
    detail = service_common._provider_error_detail(wrapped)
    assert detail["provider"] == "xunlei"
    assert detail["code"] == 16
    assert detail["stage"] == "xunlei_direct_url"


# ---------------------------------------------------------------------------
# 4) 诊断：xunlei 检查与登录态摘要
# ---------------------------------------------------------------------------


def _diagnostics_service(tmp_path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "dl"),
        install_dir=str(tmp_path / "in"),
    )
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path), server_running=False, server_port=0)
    service.catalog = SimpleNamespace(
        entries=[],
        platform_counts=lambda: [{"value": "pc", "label": "PC", "count": 1}],
        cover_index_total=0,
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    return service


class _FakeHttpContext:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAiohttpSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return _FakeHttpContext()


def test_run_diagnostics_reports_xunlei_login_without_network(tmp_path, monkeypatch) -> None:
    import aiohttp

    service = _diagnostics_service(tmp_path)
    service.store.xunlei_login.authorization = XUNLEI_AUTHORIZATION
    service.store.xunlei_login.cookie = XUNLEI_COOKIE
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeAiohttpSession)
    monkeypatch.setattr(aiohttp, "ClientTimeout", lambda **kwargs: None)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda ssl=None: None)

    async def _fake_qr():
        return {"sign": "sign-1"}

    monkeypatch.setattr(diagnostics_flow, "request_qr", _fake_qr)

    async def _fake_quark_health(cookie: str):
        return {"ok": False, "stage": "login", "message": "未配置", "user": ""}

    async def _fake_xunlei_health(authorization: str, cookie: str):
        assert authorization == XUNLEI_AUTHORIZATION
        assert cookie == XUNLEI_COOKIE
        return {
            "ok": True,
            "stage": "ok",
            "message": "迅雷网盘登录正常",
            "user": "迅雷用户",
        }

    monkeypatch.setattr(diagnostics_flow, "check_quark_health", _fake_quark_health)
    monkeypatch.setattr(diagnostics_flow, "check_xunlei_health", _fake_xunlei_health)
    monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")
    monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")

    result = asyncio.run(service.run_diagnostics(include_network=True))
    by_id = {item["id"]: item for item in result["checks"]}
    assert by_id["xunlei_login"]["status"] == "ok"
    assert "迅雷用户" in by_id["xunlei_login"]["detail"]
    dumped = json.dumps(result, ensure_ascii=False)
    assert "demo-xunlei-auth" not in dumped
    assert "demo-cookie" not in dumped


def test_get_diagnostics_includes_xunlei_login_flag_only(tmp_path, monkeypatch) -> None:
    service = _diagnostics_service(tmp_path)
    service.store.xunlei_login.authorization = XUNLEI_AUTHORIZATION
    service.store.xunlei_login.cookie = XUNLEI_COOKIE
    service.store.login.cookie = "UID=123; accessToken=secret-token"
    monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")
    monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")
    diagnostics = asyncio.run(service.get_diagnostics())
    assert diagnostics["logins"]["xunlei"] is True
    assert diagnostics["logins"]["tianyi"] is True
    dumped = json.dumps(diagnostics, ensure_ascii=False)
    assert "demo-xunlei-auth" not in dumped
    assert "demo-cookie" not in dumped
    assert "secret-token" not in dumped


# ---------------------------------------------------------------------------
# 7) 扫码 refresh_token 接线：resolve/fetch/readd 回写 store 与 compact 语义
# ---------------------------------------------------------------------------


def test_build_install_plan_xunlei_passes_refresh_token_and_persists_rotation(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = "Bearer old-auth"
    service.store.xunlei_login.refresh_token = "RT-OLD"
    service.catalog = SimpleNamespace(
        entries=[_xunlei_entry()],
        get_by_game_id=lambda game_id: _xunlei_entry() if str(game_id) == "x1" else None,
    )
    captured = {}

    async def _fake_resolve(share_url, authorization="", cookie="", *, device_id="", refresh_token="", **kwargs):
        captured["refresh_token"] = refresh_token
        captured["authorization"] = authorization
        resolved = ResolvedShare(
            share_code="VNabc123def456",
            share_id="VNabc123def456",
            pwd="4f2a",
            files=[ResolvedFile(file_id="f1", name="XunleiGame.7z", size=100, is_folder=False)],
        )
        ctx = {
            "provider": "xunlei",
            "share_id": "VNabc123def456",
            "files": [{"file_id": "f1", "name": "XunleiGame.7z", "size": 100, "is_folder": False}],
            "_authorization": "Bearer new-auth",
            "_cookie": "",
            "_refresh_token": "RT-NEW",
            "expires_at": 1800000000,
            "_credentials_updated": {
                "authorization": "Bearer new-auth",
                "refresh_token": "RT-NEW",
                "expires_at": 1800000000,
                "user_id": "u-9",
            },
        }
        return resolved, ctx

    monkeypatch.setattr(install_flow, "resolve_xunlei_share", _fake_resolve)
    plan = asyncio.run(service._build_install_plan(game_id="x1"))
    assert captured["refresh_token"] == "RT-OLD"
    assert captured["authorization"] == "Bearer old-auth"
    assert plan["provider"] == "xunlei"
    state = service.store.xunlei_login
    assert state.authorization == "Bearer new-auth"
    assert state.refresh_token == "RT-NEW"
    assert state.expires_at == 1800000000
    assert state.user_account == "u-9"
    assert "refresh_token" not in plan["share_ctx"]
    assert plan["share_ctx"]["expires_at"] == 1800000000
    assert "authorization" not in {key for key in plan["share_ctx"] if not str(key).startswith("_")}
    # 计划返回给调用方时仍含运行时私有键；任务持久化前须 compact，不能落私钥。
    compacted = service._compact_share_ctx(plan["share_ctx"])
    dumped = json.dumps(compacted, ensure_ascii=False)
    assert "new-auth" not in dumped
    assert "refresh_token" not in compacted
    assert compacted["expires_at"] == 1800000000
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.refresh_token == "RT-NEW"
    assert reloaded.xunlei_login.expires_at == 1800000000


def test_fetch_xunlei_direct_url_persists_refreshed_credentials_even_on_error(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = "Bearer old-auth"
    service.store.xunlei_login.refresh_token = "RT-OLD"
    seen = {}

    async def _fake_fetch(share_ctx, file_id, file_name="", *, on_credentials_refreshed=None, **kwargs):
        seen["refresh_token"] = share_ctx.get("_refresh_token")
        assert on_credentials_refreshed is not None
        on_credentials_refreshed(
            {
                "authorization": "Bearer new-auth",
                "refresh_token": "RT-NEW",
                "expires_at": 1800000001,
                "user_id": "u-9",
            }
        )
        raise XunleiApiError("转存失败", code=500, stage="restore")

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    share_ctx = {"provider": "xunlei"}
    with pytest.raises(TianyiApiError):
        asyncio.run(service._fetch_xunlei_direct_url(share_ctx, "f1", "XunleiGame.7z"))
    assert seen["refresh_token"] == "RT-OLD"
    state = service.store.xunlei_login
    assert state.authorization == "Bearer new-auth"
    assert state.refresh_token == "RT-NEW"
    assert state.expires_at == 1800000001
    assert "refresh_token" not in share_ctx
    assert share_ctx["expires_at"] == 1800000001
    assert "_authorization" not in share_ctx
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.authorization == "Bearer new-auth"
    assert reloaded.xunlei_login.refresh_token == "RT-NEW"


def test_readd_xunlei_task_persists_refreshed_credentials(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.xunlei_login.authorization = "Bearer old-auth"
    service.store.xunlei_login.refresh_token = "RT-OLD"
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            captured["replace"] = (gid, url)

        async def add_uri(self, **kwargs):
            captured["add"] = kwargs
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(share_ctx, file_id, file_name="", *, on_credentials_refreshed=None, **kwargs):
        assert share_ctx["_refresh_token"] == "RT-OLD"
        assert on_credentials_refreshed is not None
        on_credentials_refreshed(
            {
                "authorization": "Bearer new-auth",
                "refresh_token": "RT-NEW",
                "expires_at": 1800000002,
                "user_id": "u-9",
            }
        )
        return "https://dl.example/readd"

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    task = _xunlei_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["replace"] == ("gid1", "https://dl.example/readd")
    assert service.store.xunlei_login.authorization == "Bearer new-auth"
    assert service.store.xunlei_login.refresh_token == "RT-NEW"
    assert "refresh_token" not in task.share_ctx
    assert task.share_ctx["expires_at"] == 1800000002
    assert "new-auth" not in json.dumps(task.share_ctx, ensure_ascii=False)


def test_compact_share_ctx_drops_refresh_secret_keeps_expiry_metadata(tmp_path) -> None:
    service = _service(tmp_path)
    ctx = {
        "provider": "xunlei",
        "share_id": "VNabc123def456",
        "refresh_token": "RT-KEEP",
        "expires_at": 1800000000,
        "_authorization": "Bearer SECRET-AUTH",
        "_cookie": "SECRET-COOKIE",
        "_refresh_token": "RT-KEEP",
        "_credentials_updated": {"authorization": "Bearer SECRET-AUTH", "refresh_token": "RT-KEEP"},
        "files": [
            {
                "file_id": "f1",
                "name": "Game.7z",
                "download_url": "https://dl.example/signed",
                "restored_fid": "own-1",
                "_authorization": "Bearer SECRET-AUTH",
            }
        ],
    }
    compacted = service._compact_share_ctx(ctx)
    # refresh_token 是长期凭据，不能随任务落盘（旧任务旧 refresh 不得覆盖当前 store）。
    assert "refresh_token" not in compacted
    assert "RT-KEEP" not in json.dumps(compacted, ensure_ascii=False)
    assert compacted["expires_at"] == 1800000000
    assert compacted["files"][0]["restored_fid"] == "own-1"
    dumped = json.dumps(compacted, ensure_ascii=False)
    assert "SECRET-AUTH" not in dumped
    assert "SECRET-COOKIE" not in dumped
    assert "download_url" not in dumped
    assert "_authorization" not in compacted
    assert "_credentials_updated" not in compacted


def test_prepare_and_start_install_redact_private_share_ctx(tmp_path, monkeypatch) -> None:
    """prepare/start 的 RPC 返回不得携带分享 Cookie/Authorization/直链。"""
    service = _service(tmp_path)
    service._lock = asyncio.Lock()
    service._refresh_lock = asyncio.Lock()

    def _make_plan():
        return {
            "game_id": "x1",
            "game_title": "Xunlei Game",
            "provider": "xunlei",
            "can_install": True,
            "download_dir": str(tmp_path / "dl"),
            "install_dir": str(tmp_path / "in"),
            "files": [
                {
                    "file_id": "f1",
                    "name": "Game.7z",
                    "size": 10,
                    "is_folder": False,
                    "path": "XunleiGame/Game.7z",
                }
            ],
            "share_ctx": {
                "provider": "xunlei",
                "share_id": "VNabc123def456",
                "refresh_token": "RT-KEEP",
                "expires_at": 1800000000,
                "restored_fids": {"f1": "own-1"},
                "_authorization": "Bearer SECRET-AUTH",
                "_cookie": "SECRET-COOKIE",
                "_refresh_token": "RT-KEEP",
                "_credentials_updated": {"authorization": "Bearer SECRET-AUTH"},
                "files": [
                    {
                        "file_id": "f1",
                        "name": "Game.7z",
                        "is_folder": False,
                        "restored_fid": "own-1",
                        "download_url": "https://dl.example/signed",
                        "_authorization": "Bearer SECRET-AUTH",
                    }
                ],
            },
        }

    async def _fake_build(**kwargs):
        return copy.deepcopy(_make_plan())

    async def _fake_create(**kwargs):
        return []

    async def _fake_refresh(**kwargs):
        return []

    monkeypatch.setattr(service, "_build_install_plan", _fake_build)
    monkeypatch.setattr(service, "_create_tasks_from_plan", _fake_create)
    monkeypatch.setattr(service, "refresh_tasks", _fake_refresh)

    prepared = asyncio.run(service.prepare_install(game_id="x1"))
    started = asyncio.run(service.start_install(game_id="x1"))
    for result in (prepared, started):
        dumped = json.dumps(result, ensure_ascii=False)
        assert "SECRET-AUTH" not in dumped
        assert "SECRET-COOKIE" not in dumped
        assert "RT-KEEP" not in dumped
        assert "https://dl.example/signed" not in dumped
        plan_data = result.get("plan") if isinstance(result.get("plan"), dict) else result
        ctx = plan_data["share_ctx"]
        assert "refresh_token" not in ctx
        assert ctx["expires_at"] == 1800000000
        assert ctx["restored_fids"] == {"f1": "own-1"}
        assert ctx["files"][0]["restored_fid"] == "own-1"
        assert "_authorization" not in ctx
        assert "_cookie" not in ctx
        assert "_credentials_updated" not in ctx
        assert "_refresh_token" not in ctx
        assert "download_url" not in ctx["files"][0]
    # 内部 build_plan 的原始返回值仍应保留完整上下文（start_install 建任务要用）。
    raw = asyncio.run(service._build_install_plan(game_id="x1"))
    assert raw["share_ctx"]["_authorization"] == "Bearer SECRET-AUTH"


# ---------------------------------------------------------------------------
# 8) refresh_token 生命周期（P1：手动换凭据 / 登出后旧任务重试 / 并发快照）
# ---------------------------------------------------------------------------


def test_manual_save_clears_old_xunlei_refresh_and_health_does_not_use_it(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-auth"
    state.refresh_token = "RT-OLD"
    state.expires_at = 1800000000
    state.updated_at = 100

    asyncio.run(service.save_xunlei_credentials(authorization="Bearer manual-new"))
    assert state.authorization == "Bearer manual-new"
    assert state.refresh_token == ""
    assert state.expires_at == 0

    async def _forbidden_refresh(*args, **kwargs):
        raise AssertionError("手动保存新凭据后不应再用旧 refresh_token 刷新")

    seen = {}

    async def _healthy(authorization, cookie):
        seen["authorization"] = authorization
        return {"ok": True, "stage": "ok", "message": "ok", "user": "manual-user", "error": ""}

    monkeypatch.setattr(login_flow, "refresh_xunlei_access_token", _forbidden_refresh)
    monkeypatch.setattr(login_flow, "check_xunlei_health", _healthy)
    health = asyncio.run(service.check_xunlei_login_health())
    assert health["ok"] is True
    assert seen["authorization"] == "Bearer manual-new"
    assert state.authorization == "Bearer manual-new"
    assert state.refresh_token == ""
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.xunlei_login.refresh_token == ""
    assert reloaded.xunlei_login.expires_at == 0


def test_manual_credential_change_prevents_old_task_refresh_override(tmp_path, monkeypatch) -> None:
    """手动保存新凭据后，旧任务 share_ctx 里的旧 refresh_token 不得再去刷并覆盖 store。"""
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-auth"
    state.refresh_token = "RT-OLD"
    state.expires_at = 1800000000
    state.updated_at = 100
    asyncio.run(service.save_xunlei_credentials(authorization="Bearer manual-new"))
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            captured["replace"] = (gid, url)

        async def add_uri(self, **kwargs):
            captured["add"] = kwargs
            return "gid-new"

    service.aria2 = _FakeAria2()
    seen = {}

    async def _fake_fetch(share_ctx, file_id, file_name="", *, on_credentials_refreshed=None, **kwargs):
        seen["refresh_token"] = share_ctx.get("_refresh_token")
        seen["authorization"] = share_ctx.get("_authorization")
        if seen["refresh_token"]:
            # 旧逻辑会拿任务里的旧 refresh 刷出旧账号并回写，这里模拟其破坏性结果。
            on_credentials_refreshed(
                {
                    "authorization": "Bearer OLD-ACCOUNT-REFRESHED",
                    "refresh_token": "RT-ROTATED-OLD",
                    "expires_at": 1800000999,
                }
            )
        return "https://dl.example/manual-ok"

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    old_ctx = {
        "provider": "xunlei",
        "share_id": "VNabc123def456",
        "refresh_token": "RT-OLD",
        "files": [{"file_id": "f1", "name": "XunleiGame.7z", "is_folder": False}],
    }
    task = _xunlei_task(share_ctx=old_ctx)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert seen["refresh_token"] == ""
    assert seen["authorization"] == "Bearer manual-new"
    assert state.authorization == "Bearer manual-new"
    assert state.refresh_token == ""
    assert state.expires_at == 0
    assert "OLD-ACCOUNT-REFRESHED" not in json.dumps(state.__dict__, ensure_ascii=False)


def test_logged_out_retry_does_not_resurrect_old_xunlei_refresh(tmp_path, monkeypatch) -> None:
    """登出（clear）后重试旧任务：不得用任务里残留的旧 refresh_token 复活已登出账号。"""
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-auth"
    state.refresh_token = "RT-OLD"
    state.expires_at = 1800000000
    state.updated_at = 100
    asyncio.run(service.clear_xunlei_login())
    assert state.authorization == ""
    assert state.refresh_token == ""
    assert state.expires_at == 0
    seen = {}

    async def _fake_fetch(share_ctx, file_id, file_name="", *, on_credentials_refreshed=None, **kwargs):
        seen["refresh_token"] = share_ctx.get("_refresh_token")
        seen["authorization"] = share_ctx.get("_authorization")
        if seen["refresh_token"]:
            on_credentials_refreshed(
                {
                    "authorization": "Bearer RESURRECTED",
                    "refresh_token": "RT-RESURRECTED",
                    "expires_at": 1800001111,
                }
            )
            return "https://dl.example/resurrected"
        raise XunleiApiError("需要登录", code=401, status=401, stage="auth")

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    old_ctx = {
        "provider": "xunlei",
        "share_id": "VNabc123def456",
        "refresh_token": "RT-OLD",
        "files": [{"file_id": "f1", "name": "XunleiGame.7z", "is_folder": False}],
    }
    task = _xunlei_task(share_ctx=old_ctx)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is False
    assert seen["refresh_token"] == ""
    assert seen["authorization"] == ""
    assert state.authorization == ""
    assert state.refresh_token == ""
    assert state.logged_in is False


def test_inflight_xunlei_refresh_discarded_if_store_changed(tmp_path, monkeypatch) -> None:
    """刷新进行中用户手动换凭据：旧账号的刷新结果必须丢弃。"""
    service = _service(tmp_path)
    state = service.store.xunlei_login
    state.authorization = "Bearer old-auth"
    state.refresh_token = "RT-OLD"
    state.expires_at = 1800000000
    state.updated_at = 100
    seen = {}

    async def _fake_fetch(share_ctx, file_id, file_name="", *, on_credentials_refreshed=None, **kwargs):
        # 模拟取链 await 期间用户手动保存了新凭据。
        await service.save_xunlei_credentials(authorization="Bearer user-new")
        seen["during_fetch_authorization"] = state.authorization
        on_credentials_refreshed(
            {
                "authorization": "Bearer OLD-ACCOUNT-REFRESHED",
                "refresh_token": "RT-OLD-ROTATED",
                "expires_at": 1800000222,
            }
        )
        return "https://dl.example/still-ok"

    monkeypatch.setattr(install_flow, "fetch_xunlei_download_url", _fake_fetch)
    share_ctx = {"provider": "xunlei"}
    url = asyncio.run(service._fetch_xunlei_direct_url(share_ctx, "f1", "XunleiGame.7z"))
    assert url == "https://dl.example/still-ok"
    assert seen["during_fetch_authorization"] == "Bearer user-new"
    assert state.authorization == "Bearer user-new"
    assert state.refresh_token == ""
    assert state.expires_at == 0
    assert "expires_at" not in share_ctx
    assert "OLD-ACCOUNT-REFRESHED" not in json.dumps(state.__dict__, ensure_ascii=False)
