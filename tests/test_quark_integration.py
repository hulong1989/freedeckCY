"""夸克网盘接入：来源识别、登录态、安装计划/任务、直链、诊断与收尾清理。

离线测试：所有网络与 aria2 交互均打桩，不联网、不起 aria2。
"""

from __future__ import annotations

import asyncio
import csv
import json
from types import SimpleNamespace

import pytest

import backup_migrate
import diagnostics_flow
import install_flow
import install_post_flow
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
from quark_client import QUARK_REFERER, QUARK_UA, QuarkApiError
from tianyi_client import ResolvedFile, ResolvedShare, TianyiApiError
from tianyi_service import TianyiService
from tianyi_store import QuarkLoginState, TianyiSettings, TianyiStateStore, TianyiTaskRecord

CATALOG_FIELDS = [
    "game_id", "title", "category_parent", "categories", "package_name", "server",
    "down_url", "shorturl", "pwd", "openpath", "filesize_z", "list_filesize",
    "platform", "cover_url", "cover_portrait_url", "steam_appid",
]

QUARK_SHARE_URL = "https://pan.quark.cn/s/abc123def456?pwd=9a8b"
QUARK_COOKIE = "__puus=demo-puus; __pus=demo-pus; __uid=1000"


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


def _quark_entry(game_id: str = "q1", *, title: str = "Quark Game") -> GameCatalogEntry:
    return GameCatalogEntry(
        game_id=game_id,
        title=title,
        category_parent="5",
        categories="动作冒险",
        down_url=QUARK_SHARE_URL,
        pwd="9a8b",
        openpath="QuarkGame/QuarkGame.7z",
        size_bytes=0,
        size_text="",
        platform="pc",
    )


def _quark_task(*, task_id: str = "t1", gid: str = "gid1", share_ctx=None) -> TianyiTaskRecord:
    return TianyiTaskRecord(
        task_id=task_id,
        gid=gid,
        game_id="q1",
        game_title="Quark Game",
        share_code="abc123def456",
        share_id="abc123def456",
        file_id="f1",
        file_name="QuarkGame.7z",
        download_dir="/tmp/dl",
        local_path="/tmp/dl/QuarkGame.7z",
        status="error",
        progress=0.0,
        speed=0,
        provider="quark",
        share_url=QUARK_SHARE_URL,
        share_ctx=dict(
            share_ctx
            if share_ctx is not None
            else {
                "provider": "quark",
                "pwd_id": "abc123def456",
                "passcode": "9a8b",
                "stoken": "st-1",
                "save_dir_fid": "dir-1",
                "files": [{"fid": "f1", "file_name": "QuarkGame.7z", "is_folder": False}],
                "saved_fids": {"f1": "saved-1"},
            }
        ),
    )


# ---------------------------------------------------------------------------
# 1) URL / provider 识别
# ---------------------------------------------------------------------------


def test_share_provider_detects_quark_and_others() -> None:
    assert svc._share_provider("https://pan.quark.cn/s/abc123def456") == "quark"
    assert svc._share_provider("https://www.pan.quark.cn/s/abc123def456?pwd=9a8b") == "quark"
    assert svc._share_provider("https://pan.quark.cn/s/abc#/list/share") == "quark"
    assert service_common._is_quark_share_url("https://pan.quark.cn/s/abc123def456") is True
    assert service_common._is_quark_share_url("https://pan.baidu.com/s/1abc") is False
    assert service_common._is_quark_share_url("https://example.com/s/abc") is False
    # 既有来源不受影响
    assert svc._share_provider("https://cloud.189.cn/t/abc") == "tianyi"
    assert svc._share_provider("https://pan.baidu.com/s/1abc") == "baidu"
    assert svc._share_provider("https://example.com") == ""


def test_game_catalog_quark_label_and_server_code() -> None:
    assert PROVIDER_LABELS["quark"] == "夸克网盘"
    assert _provider_for("q", QUARK_SHARE_URL) == "quark"
    assert _provider_for("quark", "") == "quark"
    assert _provider_for("", QUARK_SHARE_URL) == "quark"
    assert _is_valid_share_url(QUARK_SHARE_URL) is True
    assert _is_valid_share_url("https://pan.quark.cn/") is False


def test_game_catalog_lists_quark_entry(tmp_path) -> None:
    path = tmp_path / "catalog.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CATALOG_FIELDS)
        writer.writeheader()
        writer.writerow(
            {
                "game_id": "q1",
                "title": "Quark Only",
                "server": "q",
                "down_url": QUARK_SHARE_URL,
                "openpath": "QuarkOnly/QuarkOnly.7z",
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
    assert item["provider"] == "quark"
    assert item["provider_label"] == "夸克网盘"


def test_submission_recognizes_quark_without_mislabeling_tianyi() -> None:
    assert submission._share_provider(QUARK_SHARE_URL) == "quark"
    assert submission._share_provider("https://cloud.189.cn/t/abc") == "tianyi"
    assert submission._parse_share_url(QUARK_SHARE_URL) == ("abc123def456", "9a8b")

    data = {
        "name": "Quark Game",
        "platform": "pc",
        "share_url": QUARK_SHARE_URL,
        "openpath": "QuarkGame/QuarkGame.7z",
    }
    normalized, errors, _warnings = submission.validate_submission(data)
    assert errors == []
    row = submission.build_catalog_row(normalized, "99")
    assert row["server"] == "q"
    assert row["down_url"].startswith("https://pan.quark.cn/s/abc123def456")
    assert row["shorturl"] == "abc123def456"


def test_submission_rejects_invalid_quark_url() -> None:
    with pytest.raises(submission.ShareUrlError):
        submission._parse_share_url("https://pan.quark.cn/not-a-share")
    data = {
        "name": "Bad Quark",
        "platform": "pc",
        "share_url": "https://pan.quark.cn/",
        "openpath": "Bad/Bad.7z",
    }
    _normalized, errors, _warnings = submission.validate_submission(data)
    assert any("share_url 无效" in item for item in errors)


# ---------------------------------------------------------------------------
# 2) 登录态：QuarkLoginState / store / login_flow / backup 脱敏
# ---------------------------------------------------------------------------


def test_quark_login_state_logged_in_detection() -> None:
    assert QuarkLoginState(cookie="__puus=abc").logged_in is True
    assert QuarkLoginState(cookie="__pus=abc").logged_in is True
    assert QuarkLoginState(cookie="a=1; __puus=abc; b=2").logged_in is True
    assert QuarkLoginState(cookie="foo=bar").logged_in is False
    assert QuarkLoginState().logged_in is False


def test_store_roundtrips_quark_login(tmp_path) -> None:
    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.quark_login.cookie = QUARK_COOKIE
    store.quark_login.user_account = "夸克用户"
    store.quark_login.updated_at = 1700000000
    store.save()

    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.cookie == QUARK_COOKIE
    assert reloaded.quark_login.user_account == "夸克用户"
    assert reloaded.quark_login.updated_at == 1700000000
    assert reloaded.quark_login.logged_in is True


def test_login_flow_save_check_clear_quark_cookie(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)

    saved = asyncio.run(service.save_quark_cookie("Cookie: __puus=x; __pus=y", "手动账号"))
    assert saved["ok"] is True
    assert saved["logged_in"] is True
    assert service.store.quark_login.cookie == "__puus=x; __pus=y"
    assert service.store.quark_login.user_account == "手动账号"
    assert "warning" not in saved

    payload = service._quark_login_payload()
    assert payload["logged_in"] is True
    assert payload["user_account"] == "手动账号"

    async def _fake_health(cookie: str):
        assert cookie == "__puus=x; __pus=y"
        return {
            "ok": True,
            "stage": "ok",
            "message": "夸克网盘登录正常",
            "error": "",
            "user": "夸克用户",
            "member_type": "NORMAL",
            "total_capacity": 100,
            "use_capacity": 10,
        }

    monkeypatch.setattr(login_flow, "check_quark_health", _fake_health)
    health = asyncio.run(service.check_quark_login_health())
    assert health["ok"] is True
    assert health["user"] == "夸克用户"
    assert health["member_type"] == "NORMAL"
    assert health["total_capacity"] == 100
    assert service.store.quark_login.user_account == "夸克用户"

    cleared = asyncio.run(service.clear_quark_login())
    assert cleared["ok"] is True
    assert cleared["logged_in"] is False
    assert service.store.quark_login.cookie == ""


def test_login_flow_rejects_empty_or_non_login_cookie(tmp_path) -> None:
    service = _service(tmp_path)
    with pytest.raises(TianyiApiError):
        asyncio.run(service.save_quark_cookie("   "))

    saved = asyncio.run(service.save_quark_cookie("foo=bar"))
    assert saved["ok"] is True
    assert saved["logged_in"] is False
    assert "warning" in saved


def test_backup_migrate_redacts_quark_login() -> None:
    assert "quark_login" in backup_migrate._LOGIN_SECTIONS
    raw = json.dumps(
        {
            "quark_login": {"cookie": QUARK_COOKIE, "user_account": "u", "updated_at": 1},
            "settings": {"download_dir": "/old/dl"},
        }
    ).encode("utf-8")
    result = backup_migrate._sanitize_state_bytes(raw, include_cloud_index=True)
    sanitized = result["sanitized"]
    assert "quark_login" not in sanitized
    assert any(item["json_path"] == "quark_login" for item in result["redactions"])
    assert "__puus" not in json.dumps(sanitized, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 3) 安装链路：plan / 建任务 / 直链 headers / 重取直链
# ---------------------------------------------------------------------------


def test_build_install_plan_quark_requires_login(tmp_path) -> None:
    service = _service(tmp_path)
    service.catalog = SimpleNamespace(
        entries=[_quark_entry()],
        get_by_game_id=lambda game_id: _quark_entry() if str(game_id) == "q1" else None,
    )
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._build_install_plan(game_id="q1"))
    assert "夸克" in str(excinfo.value)
    assert excinfo.value.diagnostics.get("stage") == "quark_login"

    # Cookie 存在但没有 __pus/__puus：仍视为未登录，并给出明确提示。
    service.store.quark_login.cookie = "foo=bar"
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._build_install_plan(game_id="q1"))
    assert "__puus" in str(excinfo.value)


def test_build_install_plan_quark_resolves_share(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.catalog = SimpleNamespace(
        entries=[_quark_entry()],
        get_by_game_id=lambda game_id: _quark_entry() if str(game_id) == "q1" else None,
    )
    expected_ctx = {"provider": "quark", "pwd_id": "abc123def456", "stoken": "st-1", "files": []}

    async def _fake_resolve(share_url, cookie):
        assert share_url == QUARK_SHARE_URL
        assert cookie == QUARK_COOKIE
        resolved = ResolvedShare(
            share_code="abc123def456",
            share_id="abc123def456",
            pwd="9a8b",
            files=[ResolvedFile(file_id="f1", name="QuarkGame.7z", size=100, is_folder=False)],
        )
        return resolved, expected_ctx

    monkeypatch.setattr(install_flow, "resolve_quark_share", _fake_resolve)
    plan = asyncio.run(service._build_install_plan(game_id="q1"))
    assert plan["provider"] == "quark"
    assert plan["share_ctx"] == expected_ctx
    assert plan["share_code"] == "abc123def456"
    assert plan["files"][0]["file_id"] == "f1"
    assert plan["game_title"] == "Quark Game"


def test_build_install_plan_quark_resolve_error_has_code_stage(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.catalog = SimpleNamespace(
        entries=[_quark_entry()],
        get_by_game_id=lambda game_id: _quark_entry() if str(game_id) == "q1" else None,
    )

    async def _fake_resolve(share_url, cookie):
        raise QuarkApiError(
            "分享已被取消",
            code=41012,
            stage="share_detail",
            diagnostics={"stage": "share_detail"},
        )

    monkeypatch.setattr(install_flow, "resolve_quark_share", _fake_resolve)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._build_install_plan(game_id="q1"))
    diagnostics = excinfo.value.diagnostics
    assert diagnostics["provider"] == "quark"
    assert diagnostics["code"] == 41012
    # 保留夸克客户端真实出错阶段，便于任务诊断区分 token/detail/save/download。
    assert diagnostics["stage"] == "share_detail"
    assert QUARK_COOKIE not in json.dumps(diagnostics, ensure_ascii=False)


def test_create_quark_tasks_uses_quark_headers_and_share_ctx(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    calls = []

    class _FakeAria2:
        async def ensure_running(self):
            return None

        async def add_uri(self, **kwargs):
            calls.append(kwargs)
            return "gid-quark"

    service.aria2 = _FakeAria2()
    share_ctx = {
        "provider": "quark",
        "pwd_id": "abc123def456",
        "passcode": "9a8b",
        "stoken": "st-1",
        "save_dir_fid": "dir-1",
        "files": [
            {
                "fid": "f1",
                "file_name": "QuarkGame.7z",
                "share_fid_token": "tok-f1",
                "is_folder": False,
            }
        ],
        "saved_fids": {},
    }

    async def _fake_fetch(cookie, fetch_ctx, file_id, file_name=""):
        assert cookie == QUARK_COOKIE
        assert fetch_ctx is share_ctx
        assert file_id == "f1"
        assert file_name == "QuarkGame.7z"
        fetch_ctx["saved_fids"]["f1"] = "saved-1"
        return "https://dl.quark.example/file"

    monkeypatch.setattr(install_flow, "fetch_quark_download_url", _fake_fetch)
    plan = {
        "provider": "quark",
        "share_url": QUARK_SHARE_URL,
        "share_ctx": share_ctx,
        "share_id": "abc123def456",
        "share_code": "abc123def456",
        "game_id": "q1",
        "game_title": "Quark Game",
        "openpath": "QuarkGame/QuarkGame.7z",
        "download_dir": str(tmp_path / "dl"),
        "platform": "pc",
        "files": [{"file_id": "f1", "name": "QuarkGame.7z", "size": 100}],
    }
    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))

    assert calls[0]["direct_url"] == "https://dl.quark.example/file"
    assert calls[0]["cookie"] == QUARK_COOKIE
    assert calls[0]["referer"] == QUARK_REFERER
    assert calls[0]["user_agent"] == QUARK_UA
    assert tasks[0].provider == "quark"
    assert tasks[0].share_ctx["provider"] == "quark"
    assert tasks[0].share_ctx["stoken"] == "st-1"
    assert tasks[0].share_ctx["saved_fids"] == {"f1": "saved-1"}
    assert isinstance(tasks[0].share_ctx["files"], list)


def test_fetch_quark_direct_url_wraps_error_with_code_stage(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE

    async def _fake_fetch(cookie, share_ctx, file_id, file_name=""):
        assert cookie == QUARK_COOKIE
        raise QuarkApiError("提取码错误", code=41007, stage="share_token")

    monkeypatch.setattr(install_flow, "fetch_quark_download_url", _fake_fetch)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._fetch_quark_direct_url({"provider": "quark"}, "f1", "a.7z"))
    diagnostics = excinfo.value.diagnostics
    assert diagnostics["provider"] == "quark"
    assert diagnostics["code"] == 41007
    assert diagnostics["stage"] == "share_token"


def test_fetch_quark_direct_url_requires_login(tmp_path) -> None:
    service = _service(tmp_path)
    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._fetch_quark_direct_url({"provider": "quark"}, "f1"))
    assert excinfo.value.diagnostics.get("stage") == "quark_login"


def test_readd_quark_task_replaces_uri_with_quark_headers(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            captured["replace"] = (gid, url)

        async def add_uri(self, **kwargs):
            captured["add"] = kwargs
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        assert share_ctx["saved_fids"] == {"f1": "saved-1"}
        assert file_name == "QuarkGame.7z"
        return "https://dl.quark.example/readd"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_fetch)
    task = _quark_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["replace"] == ("gid1", "https://dl.quark.example/readd")
    assert task.status == "waiting"


def test_readd_quark_task_falls_back_to_add_uri_when_gid_gone(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            raise RuntimeError("gid gone")

        async def add_uri(self, **kwargs):
            captured.update(kwargs)
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/readd2"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_fetch)
    task = _quark_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["cookie"] == QUARK_COOKIE
    assert captured["referer"] == QUARK_REFERER
    assert captured["user_agent"] == QUARK_UA
    assert task.gid == "gid-new"


def test_readd_quark_failure_persists_diagnostic_without_cookie(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE

    async def _fake_fetch(share_ctx, file_id, file_name=""):
        raise TianyiApiError(
            "夸克网盘解析失败：分享已被取消",
            diagnostics={"stage": "quark_resolve_share", "code": 41012, "provider": "quark"},
        )

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_fetch)
    task = _quark_task()
    service.store.tasks = [task]
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is False
    last_error = task.share_ctx["last_error"]
    assert last_error["code"] == 41012
    assert last_error["stage"] == "quark_resolve_share"
    assert last_error["provider"] == "quark"

    report = asyncio.run(service.diagnose_task("t1"))
    assert report["provider"] == "quark"
    assert report["error_code"] == 41012
    assert report["error_stage"] == "quark_resolve_share"
    assert QUARK_COOKIE not in json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 4) 安装收尾清理
# ---------------------------------------------------------------------------


class _FakeCleanupResult:
    def __init__(self, result):
        self.result = result

    async def __call__(self, cookie, share_ctx):
        self.cookie = cookie
        self.share_ctx = dict(share_ctx)
        self.share_ctx["saved_fids"] = dict(share_ctx.get("saved_fids") or {})
        return self.result


def test_cleanup_quark_transfer_files_merges_group_fids(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    fake = _FakeCleanupResult({"ok": True, "deleted": 2, "error": ""})
    monkeypatch.setattr(install_post_flow, "cleanup_quark_transfer", fake)
    members = [
        _quark_task(task_id="t1", share_ctx={"provider": "quark", "saved_fids": {"f1": "s1"}}),
        _quark_task(task_id="t2", share_ctx={"provider": "quark", "saved_fids": {"f2": "s2"}}),
    ]
    asyncio.run(service._cleanup_quark_transfer_files(members))
    assert fake.cookie == QUARK_COOKIE
    assert fake.share_ctx["saved_fids"] == {"f1": "s1", "f2": "s2"}
    assert all(member.share_ctx["saved_fids"] == {} for member in members)


def test_cleanup_quark_transfer_files_failure_is_swallowed(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    fake = _FakeCleanupResult({"ok": False, "deleted": 0, "error": "删除失败"})
    monkeypatch.setattr(install_post_flow, "cleanup_quark_transfer", fake)
    members = [_quark_task(task_id="t1", share_ctx={"provider": "quark", "saved_fids": {"f1": "s1"}})]
    asyncio.run(service._cleanup_quark_transfer_files(members))  # 不应抛异常
    assert members[0].share_ctx["saved_fids"] == {"f1": "s1"}


def test_cleanup_quark_transfer_files_skips_non_quark_members(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    calls = []

    async def _fake_cleanup(cookie, share_ctx):
        calls.append(share_ctx)
        return {"ok": True, "deleted": 0, "error": ""}

    monkeypatch.setattr(install_post_flow, "cleanup_quark_transfer", _fake_cleanup)
    baidu_task = _quark_task(task_id="b1", share_ctx={})
    baidu_task.provider = "baidu"
    asyncio.run(service._cleanup_quark_transfer_files([baidu_task]))
    assert calls == []


# ---------------------------------------------------------------------------
# 5) 诊断：quark 检查与登录态摘要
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


def test_run_diagnostics_reports_quark_login_without_network(tmp_path, monkeypatch) -> None:
    import aiohttp

    service = _diagnostics_service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeAiohttpSession)
    monkeypatch.setattr(aiohttp, "ClientTimeout", lambda **kwargs: None)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda ssl=None: None)

    async def _fake_qr():
        return {"sign": "sign-1"}

    monkeypatch.setattr(diagnostics_flow, "request_qr", _fake_qr)

    async def _fake_quark_health(cookie: str):
        assert cookie == QUARK_COOKIE
        return {
            "ok": True,
            "stage": "ok",
            "message": "夸克网盘登录正常",
            "user": "夸克用户",
            "member_type": "NORMAL",
        }

    monkeypatch.setattr(diagnostics_flow, "check_quark_health", _fake_quark_health)
    monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")
    monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")

    result = asyncio.run(service.run_diagnostics(include_network=True))
    by_id = {item["id"]: item for item in result["checks"]}
    assert by_id["quark_login"]["status"] == "ok"
    assert "夸克用户" in by_id["quark_login"]["detail"]
    dumped = json.dumps(result, ensure_ascii=False)
    assert "__puus" not in dumped
    assert "__pus" not in dumped


def test_get_diagnostics_includes_login_flags_only(tmp_path, monkeypatch) -> None:
    service = _diagnostics_service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.store.login.cookie = "UID=123; accessToken=secret-token"
    monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")
    monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")
    diagnostics = asyncio.run(service.get_diagnostics())
    assert diagnostics["logins"]["quark"] is True
    assert diagnostics["logins"]["tianyi"] is True
    dumped = json.dumps(diagnostics, ensure_ascii=False)
    assert "__puus" not in dumped
    assert "secret-token" not in dumped


def test_provider_error_detail_extracts_quark_fields() -> None:
    detail = service_common._provider_error_detail(
        QuarkApiError("需要提取码", code=41008, stage="share_token")
    )
    assert detail["code"] == 41008
    assert detail["stage"] == "share_token"
    assert "提取码" in detail["message"]

    wrapped = TianyiApiError(
        "夸克网盘直链获取失败",
        diagnostics={"provider": "quark", "code": 41012, "stage": "save"},
    )
    detail = service_common._provider_error_detail(wrapped)
    assert detail["provider"] == "quark"
    assert detail["code"] == 41012
    assert detail["stage"] == "save"


# ---------------------------------------------------------------------------
# 6) 夸克 Cookie 轮换回写：fetch / resolve / readd 路径
# ---------------------------------------------------------------------------


def test_fetch_quark_direct_url_persists_rotated_cookie(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    rotated = "__puus=rotated-puus; __pus=rotated-pus; __uid=1000"

    async def _fake_fetch(cookie, share_ctx, file_id, file_name=""):
        assert cookie == QUARK_COOKIE
        assert file_id == "f1"
        share_ctx["_credentials_updated"] = {"cookie": rotated}
        return "https://dl.quark.example/rot"

    monkeypatch.setattr(install_flow, "fetch_quark_download_url", _fake_fetch)
    share_ctx = {"provider": "quark", "files": [{"fid": "f1"}]}
    url = asyncio.run(service._fetch_quark_direct_url(share_ctx, "f1", "QuarkGame.7z"))
    assert url == "https://dl.quark.example/rot"
    state = service.store.quark_login
    assert state.cookie == rotated
    assert state.logged_in is True
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.cookie == rotated


def test_fetch_quark_direct_url_persists_rotated_cookie_on_error(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    rotated = "__puus=rotated-on-error; __pus=rotated-pus"

    async def _fake_fetch(cookie, share_ctx, file_id, file_name=""):
        share_ctx["_credentials_updated"] = {"cookie": rotated}
        raise QuarkApiError("forbidden", code=403, stage="auth")

    monkeypatch.setattr(install_flow, "fetch_quark_download_url", _fake_fetch)
    share_ctx = {"provider": "quark", "files": [{"fid": "f1"}]}
    with pytest.raises(TianyiApiError):
        asyncio.run(service._fetch_quark_direct_url(share_ctx, "f1", "QuarkGame.7z"))
    assert service.store.quark_login.cookie == rotated
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.cookie == rotated


def test_readd_quark_task_persists_rotated_cookie(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    rotated = "__puus=rotated-readd; __pus=rotated-readd; __uid=1000"
    captured = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            captured["replace"] = (gid, url)

        async def update_request_headers(self, gid, headers):
            captured["headers"] = list(headers)

        async def add_uri(self, **kwargs):
            captured["add"] = kwargs
            return "gid-new"

    service.aria2 = _FakeAria2()

    async def _fake_fetch(cookie, share_ctx, file_id, file_name=""):
        assert cookie == QUARK_COOKIE
        share_ctx["_credentials_updated"] = {"cookie": rotated}
        return "https://dl.quark.example/readd-rot"

    monkeypatch.setattr(install_flow, "fetch_quark_download_url", _fake_fetch)
    task = _quark_task()
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is True
    assert captured["replace"] == ("gid1", "https://dl.quark.example/readd-rot")
    # fetch 期间 Cookie 已轮换并写回 store；changeUri 的 header 必须用新 Cookie。
    assert any("rotated-readd" in header for header in captured["headers"] if header.startswith("Cookie:"))
    assert service.store.quark_login.cookie == rotated
    assert service.store.quark_login.logged_in is True
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.cookie == rotated


def test_build_install_plan_quark_persists_resolve_rotated_cookie(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.catalog = SimpleNamespace(
        entries=[_quark_entry()],
        get_by_game_id=lambda game_id: _quark_entry() if str(game_id) == "q1" else None,
    )
    rotated = "__puus=rotated-resolve; __pus=rotated-resolve; __uid=1000"

    async def _fake_resolve(share_url, cookie):
        assert cookie == QUARK_COOKIE
        resolved = ResolvedShare(
            share_code="abc123def456",
            share_id="abc123def456",
            pwd="9a8b",
            files=[ResolvedFile(file_id="f1", name="QuarkGame.7z", size=100, is_folder=False)],
        )
        ctx = {
            "provider": "quark",
            "pwd_id": "abc123def456",
            "stoken": "st-1",
            "files": [{"fid": "f1", "file_name": "QuarkGame.7z", "is_folder": False}],
            "_cookie": rotated,
            "_credentials_updated": {"cookie": rotated},
        }
        return resolved, ctx

    monkeypatch.setattr(install_flow, "resolve_quark_share", _fake_resolve)
    plan = asyncio.run(service._build_install_plan(game_id="q1"))
    assert plan["provider"] == "quark"
    assert service.store.quark_login.cookie == rotated
    assert plan["share_ctx"]["_cookie"] == rotated
    reloaded = TianyiStateStore(str(tmp_path / "state.json"))
    reloaded.load()
    assert reloaded.quark_login.cookie == rotated
