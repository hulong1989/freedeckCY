"""下载调度/aria2/建任务链路回归测试（离线）。

覆盖本轮审计确认并修复的问题：
1. 新建下载计划前必须隔离同名遗留文件（aria2 continue 会把旧包当已下载前缀）；
2. 目标文件名不可越出下载目录，活动/待安装任务占用的同名路径直接拒绝；
3. 百度网页任务重取直链时保留 file_name（/FreedeckTmp 转存路径推导）；
4. changeUri 原地换链前同步刷新 Cookie/UA/Referer header；
5. header 值中的 CR/LF 必须清洗，避免请求头注入；
6. 夸克 Cookie 丢失时重取直链要留下 stage=quark_login 诊断；
7. provider 大小写规范化与 catalog server 别名识别。
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

import tasks_flow
from aria2_manager import (
    ARIA2_DEFAULT_USER_AGENT,
    Aria2Error,
    Aria2Manager,
    build_download_headers,
)
from quark_client import QUARK_REFERER, QUARK_UA
from baidu_client import BaiduApiError
from tianyi_client import ResolvedFile, ResolvedShare, TianyiApiError
from tianyi_service import TianyiService
from tianyi_store import (
    BaiduLoginState,
    TianyiSettings,
    TianyiStateStore,
    TianyiTaskRecord,
    has_baidu_bduss_cookie,
)

QUARK_COOKIE = "__puus=demo-puus; __pus=demo-pus; __uid=1000"
BAIDU_COOKIE = "BDUSS=demo-bduss; STOKEN=demo-stoken"
BAIDU_REFERER = "https://pan.baidu.com/disk/home"
BAIDU_UA = "pan.baidu.com"


def _service(tmp_path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "dl"),
        install_dir=str(tmp_path / "in"),
    )
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path / "dl"), server_running=False, server_port=0)
    service.catalog = SimpleNamespace(entries=[], get_by_game_id=lambda game_id: None)
    service._invalidate_panel_cache = lambda **kwargs: None
    service._readd_attempts = {}
    service._task_sync_misses = {}
    service._post_process_failures = {}
    service._post_process_jobs = {}
    return service


class _RecordingAria2:
    def __init__(self, *, gid: str = "gid-new") -> None:
        self.gid = gid
        self.added = []
        self.replaced = []
        self.updated = []
        self.events = []

    async def ensure_running(self):
        return {"status": "running"}

    async def add_uri(self, **kwargs):
        self.added.append(kwargs)
        self.events.append(("add_uri", kwargs))
        return self.gid

    async def replace_uri(self, gid, url):
        self.replaced.append((gid, url))
        self.events.append(("replace_uri", gid, url))

    async def update_request_headers(self, gid, headers):
        self.updated.append((gid, list(headers)))
        self.events.append(("update_request_headers", gid, list(headers)))
        return True

    async def remove(self, gid):
        return None


def _task(
    tmp_path,
    *,
    provider: str = "tianyi",
    file_name: str = "DemoGame.7z",
    gid: str = "gid-1",
    progress: float = 0.0,
    share_ctx=None,
    share_id: str = "share-1",
) -> TianyiTaskRecord:
    download_dir = str(tmp_path / "dl")
    return TianyiTaskRecord(
        task_id="t1",
        gid=gid,
        game_id="g1",
        game_title="DemoGame",
        share_code="code",
        share_id=share_id,
        file_id="f1",
        file_name=file_name,
        download_dir=download_dir,
        local_path=str(tmp_path / "dl" / file_name),
        status="error",
        progress=progress,
        speed=0,
        provider=provider,
        share_url="https://example.com/share",
        share_ctx=dict(share_ctx or {}),
    )


def _plan(tmp_path, *, provider: str, name: str = "DemoGame.7z", file_id: str = "f1") -> dict:
    dl = tmp_path / "dl"
    dl.mkdir(parents=True, exist_ok=True)
    return {
        "provider": provider,
        "share_url": "https://example.com/share",
        "share_ctx": {"provider": provider},
        "share_id": "share-1",
        "share_code": "code",
        "game_id": "g1",
        "game_title": "DemoGame",
        "openpath": f"DemoGame/{name}",
        "download_dir": str(dl),
        "platform": "pc",
        "files": [{"file_id": file_id, "name": name, "size": 1024}],
    }


# ---------------------------------------------------------------------------
# 1) 建任务：残留文件隔离 / 路径安全 / provider 规范化
# ---------------------------------------------------------------------------


def test_create_tasks_quarantines_stale_file_before_add(tmp_path, monkeypatch):
    """旧安装包/旧源半成品必须挪走，不能被 aria2 continue=true 当成已下载前缀。"""
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="baidu")
    dl = tmp_path / "dl"
    stale = dl / "DemoGame.7z"
    stale.write_bytes(b"OLD-ARCHIVE-BYTES")
    (dl / "DemoGame.7z.aria2").write_bytes(b"old-control-file")

    class _FakeAria2(_RecordingAria2):
        async def add_uri(self, **kwargs):
            self.added.append(kwargs)
            self.stale_seen_at_add = stale.exists()
            self.sidecar_seen_at_add = (dl / "DemoGame.7z.aria2").exists()
            return "gid-1"

    service.aria2 = _FakeAria2()

    async def _fake_direct(share_ctx, file_id, file_name=""):
        assert file_name == "DemoGame.7z"
        return "https://d.pcs.baidu.com/file/demo"

    monkeypatch.setattr(service, "_fetch_baidu_web_direct_url", _fake_direct)
    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))

    assert service.aria2.stale_seen_at_add is False, "旧文件还在目标路径，aria2 会继续拼旧前缀"
    assert service.aria2.sidecar_seen_at_add is False, "旧 .aria2 控制文件会恢复旧进度"
    backups = [
        p for p in dl.iterdir()
        if ".freedeckcy-stale-" in p.name and not p.name.endswith(".aria2")
    ]
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"OLD-ARCHIVE-BYTES"
    sidecars = [p for p in dl.iterdir() if ".freedeckcy-stale-" in p.name and p.name.endswith(".aria2")]
    assert len(sidecars) == 1
    assert sidecars[0].read_bytes() == b"old-control-file"
    assert tasks[0].local_path == str(stale)
    assert service.aria2.added[0]["out_name"] == "DemoGame.7z"


def test_create_tasks_refuses_active_path_collision(tmp_path, monkeypatch):
    """另一个活动/待安装任务正在使用同名文件时，不能再建一个写同一路径的任务。"""
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="quark")
    active = _task(tmp_path, provider="tianyi", gid="gid-active")
    active.status = "waiting"
    active.task_id = "active-task"
    service.store.tasks = [active]
    service.aria2 = _RecordingAria2()

    async def _should_not_fetch(*args, **kwargs):
        raise AssertionError("路径冲突应在取直链前就拒绝")

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _should_not_fetch)
    with pytest.raises(TianyiApiError, match="同名文件"):
        asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))
    assert service.aria2.added == []


def test_create_tasks_rejects_duplicate_target_in_plan(tmp_path, monkeypatch):
    """同一安装计划里两个文件同名会互相覆盖，必须提前报错。"""
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="quark")
    plan["files"] = [
        {"file_id": "f1", "name": "Game/a.7z", "size": 1},
        {"file_id": "f2", "name": "Game\\a.7z", "size": 1},
    ]
    service.aria2 = _RecordingAria2()

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/file"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    with pytest.raises(TianyiApiError, match="同名文件"):
        asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))
    assert service.aria2.added == []


def test_create_tasks_sanitizes_path_traversal_name_and_provider_case(tmp_path, monkeypatch):
    """分享文件名不得越出下载目录；provider 大写也要走对应分支而不是回退天翼。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    plan = _plan(tmp_path, provider="Quark", name="../../escape.7z")
    service.aria2 = _RecordingAria2()
    fetched = []

    async def _fake_direct(share_ctx, file_id, file_name=""):
        fetched.append(file_name)
        return "https://dl.quark.example/file"

    async def _tianyi_must_not_run(*args, **kwargs):
        raise AssertionError("Quark 计划不应走天翼取链/fetch_access_token")

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    monkeypatch.setattr("install_flow.fetch_access_token", _tianyi_must_not_run)
    monkeypatch.setattr("install_flow.fetch_download_url", _tianyi_must_not_run)

    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))

    assert tasks[0].provider == "quark"
    assert tasks[0].file_name == "escape.7z"
    assert tasks[0].local_path == str(tmp_path / "dl" / "escape.7z")
    assert fetched == ["escape.7z"]
    assert service.aria2.added[0]["out_name"] == "escape.7z"
    assert service.aria2.added[0]["cookie"] == QUARK_COOKIE
    assert service.aria2.added[0]["referer"] == QUARK_REFERER
    assert service.aria2.added[0]["user_agent"] == QUARK_UA
    assert not (tmp_path / "escape.7z").exists()


def test_create_tasks_rejects_unknown_provider(tmp_path, monkeypatch):
    """未知 provider 不能被静默当成天翼链路。"""
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="weird-cloud")
    service.aria2 = _RecordingAria2()

    async def _should_not_run(*args, **kwargs):
        raise AssertionError("未知 provider 不应发起取链")

    monkeypatch.setattr("install_flow.fetch_access_token", _should_not_run)
    with pytest.raises(TianyiApiError, match="不支持的网盘来源"):
        asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))


# ---------------------------------------------------------------------------
# 2) 重试/恢复：Baidu 文件名、replace_uri header、夸克诊断
# ---------------------------------------------------------------------------


def test_readd_baidu_passes_file_name_for_transfer_path(tmp_path, monkeypatch):
    """百度网页重取直链必须和首次建任务一样带 file_name，供 /FreedeckTmp 路径推导。"""
    service = _service(tmp_path)
    service.store.baidu_login.cookie = BAIDU_COOKIE
    service.aria2 = _RecordingAria2()
    task = _task(
        tmp_path,
        provider="baidu",
        file_name="BaiduGame.7z",
        share_ctx={"provider": "baidu", "share_id": "456", "files": {"f1": {"file_id": "f1"}}},
    )
    seen = {}

    async def _fake_direct(share_ctx, file_id, file_name=""):
        seen["share_ctx"] = share_ctx
        seen["file_id"] = file_id
        seen["file_name"] = file_name
        return "https://d.pcs.baidu.com/file/fresh"

    monkeypatch.setattr(service, "_fetch_baidu_web_direct_url", _fake_direct)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))

    assert ok is True
    assert seen["file_id"] == "f1"
    assert seen["file_name"] == "BaiduGame.7z"
    assert service.aria2.replaced == [("gid-1", "https://d.pcs.baidu.com/file/fresh")]


def test_readd_updates_headers_before_replace_uri(tmp_path, monkeypatch):
    """重新登录后原地换链：先刷新 header（新 Cookie），再 changeUri。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.aria2 = _RecordingAria2()
    task = _task(
        tmp_path,
        provider="quark",
        file_name="QuarkGame.7z",
        share_ctx={"provider": "quark", "pwd_id": "p", "stoken": "s", "saved_fids": {"f1": "s1"}},
    )

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/refreshed"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))

    assert ok is True
    assert [event[0] for event in service.aria2.events] == ["update_request_headers", "replace_uri"]
    gid, headers = service.aria2.updated[0]
    assert gid == "gid-1"
    assert f"Cookie: {QUARK_COOKIE}" in headers
    assert f"Referer: {QUARK_REFERER}" in headers
    assert f"User-Agent: {QUARK_UA}" in headers
    assert service.aria2.replaced == [("gid-1", "https://dl.quark.example/refreshed")]


def test_readd_falls_back_to_add_uri_when_header_update_fails(tmp_path, monkeypatch):
    """changeOption 失败（常见于 gid 已不在 aria2）时回退 addUri，并携带最新 Cookie。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE

    class _FailingUpdateAria2(_RecordingAria2):
        async def update_request_headers(self, gid, headers):
            self.events.append(("update_request_headers", gid, list(headers)))
            raise RuntimeError("Cannot change option for GID")

    service.aria2 = _FailingUpdateAria2(gid="gid-new")
    task = _task(
        tmp_path,
        provider="quark",
        file_name="QuarkGame.7z",
        share_ctx={"provider": "quark", "pwd_id": "p", "stoken": "s", "saved_fids": {"f1": "s1"}},
    )

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/fallback"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))

    assert ok is True
    assert [event[0] for event in service.aria2.events] == ["update_request_headers", "add_uri"]
    add = service.aria2.added[0]
    assert add["cookie"] == QUARK_COOKIE
    assert add["referer"] == QUARK_REFERER
    assert add["user_agent"] == QUARK_UA
    assert add["out_name"] == "QuarkGame.7z"
    assert task.gid == "gid-new"
    assert task.status == "waiting"


def test_readd_quark_missing_cookie_records_login_diagnostic(tmp_path, monkeypatch):
    """夸克 Cookie 为空时也要留下 stage=quark_login 诊断，而不是静默返回 False。"""
    service = _service(tmp_path)
    task = _task(
        tmp_path,
        provider="quark",
        file_name="QuarkGame.7z",
        share_ctx={
            "provider": "quark",
            "pwd_id": "p",
            "stoken": "s",
            "files": [{"fid": "f1", "file_name": "QuarkGame.7z", "is_folder": False}],
        },
    )
    service.store.tasks = [task]

    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))
    assert ok is False
    last_error = task.share_ctx["last_error"]
    assert last_error["stage"] == "quark_login"
    assert last_error["provider"] == "quark"

    report = asyncio.run(service.diagnose_task(task.task_id))
    assert report["provider"] == "quark"
    assert report["error_stage"] == "quark_login"


# ---------------------------------------------------------------------------
# 3) aria2 header 清洗 / changeOption 比较
# ---------------------------------------------------------------------------


def test_aria2_add_uri_sanitizes_crlf_in_headers(tmp_path, monkeypatch):
    manager = Aria2Manager(plugin_dir=str(tmp_path), work_dir=str(tmp_path / "work"))
    calls = []

    async def _ensure_running():
        return {"status": "running"}

    async def _rpc_call(method, params=None):
        calls.append((method, params))
        return "gid-1"

    manager.ensure_running = _ensure_running  # type: ignore[assignment]
    monkeypatch.setattr(manager, "_rpc_call", _rpc_call)

    gid = asyncio.run(
        manager.add_uri(
            direct_url="https://example.com/file.bin",
            cookie="BDUSS=abc\r\nInjected: 1;\n STOKEN=def",
            download_dir=str(tmp_path),
            out_name="file.bin",
            split=4,
            referer="https://pan.baidu.com/\r\nX-Bad: 1",
            user_agent="UA\nX-Bad: 2",
        )
    )
    assert gid == "gid-1"
    method, params = calls[0]
    assert method == "aria2.addUri"
    headers = params[1]["header"]
    assert headers == [
        "User-Agent: UA X-Bad: 2",
        "Referer: https://pan.baidu.com/ X-Bad: 1",
        "Cookie: BDUSS=abc; Injected: 1; STOKEN=def",
    ]
    assert all("\r" not in item and "\n" not in item for item in headers)
    assert [item.split(":", 1)[0] for item in headers] == ["User-Agent", "Referer", "Cookie"]
    assert params[1]["continue"] == "true"


def test_aria2_add_uri_defaults_and_empty_cookie_omitted(tmp_path, monkeypatch):
    manager = Aria2Manager(plugin_dir=str(tmp_path), work_dir=str(tmp_path / "work"))
    captured = {}

    async def _ensure_running():
        return {"status": "running"}

    async def _rpc_call(method, params=None):
        captured["options"] = params[1]
        return "gid-2"

    manager.ensure_running = _ensure_running  # type: ignore[assignment]
    monkeypatch.setattr(manager, "_rpc_call", _rpc_call)

    asyncio.run(
        manager.add_uri(
            direct_url="https://example.com/file.bin",
            cookie="   ",
            download_dir=str(tmp_path),
            out_name="file.bin",
            split=1,
        )
    )
    assert captured["options"]["header"] == [
        f"User-Agent: {ARIA2_DEFAULT_USER_AGENT}",
        "Referer: https://cloud.189.cn/",
    ]
    assert build_download_headers() == [
        f"User-Agent: {ARIA2_DEFAULT_USER_AGENT}",
        "Referer: https://cloud.189.cn/",
    ]


@pytest.mark.parametrize("bad_url", ["", "file:///etc/passwd", "ftp://example.com/a", "javascript:alert(1)"])
def test_aria2_add_uri_rejects_non_http_url(tmp_path, bad_url):
    manager = Aria2Manager(plugin_dir=str(tmp_path), work_dir=str(tmp_path / "work"))
    with pytest.raises(Aria2Error, match="直链格式无效"):
        asyncio.run(
            manager.add_uri(
                direct_url=bad_url,
                cookie="",
                download_dir=str(tmp_path),
                out_name="a.bin",
                split=1,
            )
        )


def test_aria2_update_request_headers_only_when_changed(tmp_path, monkeypatch):
    manager = Aria2Manager(plugin_dir=str(tmp_path), work_dir=str(tmp_path / "work"))
    calls = []
    current = {
        "header": [
            "User-Agent: u",
            "Referer: r",
            "Cookie: old",
        ]
    }

    async def _rpc_call(method, params=None):
        calls.append((method, params))
        if method == "aria2.getOption":
            return dict(current)
        return "OK"

    monkeypatch.setattr(manager, "_rpc_call", _rpc_call)

    same = ["Cookie: old", "Referer: r", "User-Agent: u"]
    assert asyncio.run(manager.update_request_headers("gid-1", same)) is False
    assert [method for method, _ in calls] == ["aria2.getOption"]

    calls.clear()
    fresh = ["Cookie: new", "Referer: r", "User-Agent: u"]
    assert asyncio.run(manager.update_request_headers("gid-1", fresh)) is True
    assert [method for method, _ in calls] == ["aria2.getOption", "aria2.changeOption"]
    assert calls[1][1] == ["gid-1", {"header": fresh}]


# ---------------------------------------------------------------------------
# 4) catalog provider 别名（供换源判断）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "server,url,expected",
    [
        ("cloud.189.cn", "", "tianyi"),
        ("pan.baidu.com", "", "baidu"),
        ("pan.quark.cn", "", "quark"),
        ("pan.xunlei.com", "", "xunlei"),
        ("", "https://pan.quark.cn/s/abc", "quark"),
        ("", "https://pan.xunlei.com/s/VNabc", "xunlei"),
        ("unknown", "", "other"),
    ],
)
def test_catalog_provider_key_accepts_alias_servers(server, url, expected):
    entry = SimpleNamespace(server=server, down_url=url)
    assert TianyiService._catalog_provider_key(entry) == expected


# ---------------------------------------------------------------------------
# 5) 百度 BDUSS 判定统一（BDUSS_BFESS / XBDUSS / 空值）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cookie,expected",
    [
        ("BDUSS=demo", True),
        ("BDUSS_BFESS=demo", True),
        ("BAIDUID=x; BDUSS=demo; STOKEN=s", True),
        ("Cookie: BDUSS=demo; STOKEN=s", True),
        ("XBDUSS=demo", False),
        ("BDUSS=", False),
        ("BDUSS= ; STOKEN=s", False),
        ("bduss=demo", False),
        ("", False),
        ("STOKEN=only", False),
    ],
)
def test_baidu_bduss_cookie_detection(cookie, expected):
    assert has_baidu_bduss_cookie(cookie) is expected
    state = BaiduLoginState(cookie=cookie)
    assert state.logged_in is expected


def test_build_install_plan_baidu_accepts_bduss_bfess(tmp_path, monkeypatch):
    """只有 BDUSS_BFESS 时也应走百度网页链路，而不是误判未登录。"""
    service = _service(tmp_path)
    service.store.baidu_login.cookie = "BDUSS_BFESS=demo-bfess"
    entry = SimpleNamespace(
        game_id="b1",
        title="Baidu Game",
        down_url="https://pan.baidu.com/s/1abc",
        pwd="x9k2",
        openpath="Game/Game.7z",
        executable_name="",
        platform="pc",
    )
    service.catalog = SimpleNamespace(
        entries=[entry],
        get_by_game_id=lambda game_id: entry if str(game_id) == "b1" else None,
    )
    seen = {}

    async def _fake_resolve(share_url, cookie):
        seen["cookie"] = cookie
        return (
            ResolvedShare(
                share_code="1abc",
                share_id="1",
                pwd="x9k2",
                files=[ResolvedFile(file_id="f1", name="Game.7z", size=10, is_folder=False)],
            ),
            {"provider": "baidu", "share_id": "1", "files": {}},
        )

    monkeypatch.setattr("install_flow.resolve_baidu_share", _fake_resolve)
    monkeypatch.setattr(
        "install_flow.resolve_baidu_openapi_share_url",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("不应走 OpenAPI")),
    )
    plan = asyncio.run(service._build_install_plan(game_id="b1"))
    assert plan["provider"] == "baidu"
    assert seen["cookie"] == "BDUSS_BFESS=demo-bfess"


@pytest.mark.parametrize("cookie", ["XBDUSS=demo", "BDUSS=", "STOKEN=only"])
def test_build_install_plan_baidu_rejects_fake_bduss(tmp_path, monkeypatch, cookie):
    """XBDUSS / 空 BDUSS 不能当已登录；没有 OpenAPI 配置时应提示扫码登录。"""
    service = _service(tmp_path)
    service.store.baidu_login.cookie = cookie
    entry = SimpleNamespace(
        game_id="b1",
        title="Baidu Game",
        down_url="https://pan.baidu.com/s/1abc",
        pwd="",
        openpath="Game/Game.7z",
        executable_name="",
        platform="pc",
    )
    service.catalog = SimpleNamespace(
        entries=[entry],
        get_by_game_id=lambda game_id: entry if str(game_id) == "b1" else None,
    )
    with pytest.raises(TianyiApiError, match="请先扫码登录百度网盘"):
        asyncio.run(service._build_install_plan(game_id="b1"))


def test_fetch_baidu_web_direct_url_uses_strict_bduss_check(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.store.baidu_login.cookie = "XBDUSS=not-a-login"
    with pytest.raises(BaiduApiError, match="未登录百度网盘"):
        asyncio.run(service._fetch_baidu_web_direct_url({"share_id": "1"}, "f1", "a.7z"))


def test_post_process_failure_best_effort_cleans_transfer_files(tmp_path, monkeypatch):
    """安装失败也要尽力清理转存临时文件（本地包保留，手动重试无需重新转存）。"""
    import install_post_flow

    service = _service(tmp_path)
    service._install_locks = {}
    service.store.tasks = []
    task = _task(tmp_path, provider="baidu", gid="gid-1")
    task.status = "complete"
    task.file_size = 0
    task.post_processed = False
    task.share_ctx = {"provider": "baidu", "baidu_transfer_path": "/FreedeckTmp/DemoGame.7z"}
    service.store.tasks = [task]
    cleaned = []

    async def _clean_baidu(members):
        cleaned.append(("baidu", [m.task_id for m in members]))

    async def _clean_quark(members):
        cleaned.append(("quark", [m.task_id for m in members]))

    monkeypatch.setattr(service, "_cleanup_baidu_transfer_files", _clean_baidu)
    monkeypatch.setattr(service, "_cleanup_quark_transfer_files", _clean_quark)
    asyncio.run(service._post_process_completed_task(task))

    assert task.install_status == "failed"
    assert task.post_processed is True
    assert ("baidu", ["t1"]) in cleaned


# ---------------------------------------------------------------------------
# 6) aria2 直链过期（400/401/403）自动换链一次
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code,message,expected",
    [
        (22, "The response status is not successful. status=403", True),
        ("22", "The response status is not successful. status=400", True),
        (22, "HTTP/1.1 401 Unauthorized", True),
        (22, "403 Forbidden", True),
        (24, "Authorization failed.", True),
        (24, "", True),
        (22, "The response status is not successful. status=404", False),
        (22, "The response status is not successful. status=500", False),
        (6, "fake network error", False),
        (9, "Not enough disk space", False),
        (22, "status=4030 weird", False),
    ],
)
def test_direct_url_expiry_error_classification(code, message, expected):
    assert tasks_flow._is_direct_url_expiry_error(code, message) is expected


class _AutoRefreshAria2:
    def __init__(self, error_message: str, error_code: str = "22") -> None:
        self.error_message = error_message
        self.error_code = error_code
        self.added = []
        self.replaced = []
        self.removed = []

    async def ensure_running(self):
        return {"status": "running"}

    async def tell_status(self, gid):
        return {
            "status": "error",
            "totalLength": "100",
            "completedLength": "40",
            "downloadSpeed": "0",
            "errorMessage": self.error_message,
            "errorCode": self.error_code,
        }

    async def add_uri(self, **kwargs):
        self.added.append(kwargs)
        return "gid-refreshed"

    async def replace_uri(self, gid, url):
        self.replaced.append((gid, url))
        raise RuntimeError("gid gone")

    async def remove(self, gid):
        self.removed.append(gid)


def _auto_refresh_service(tmp_path, *, message: str, code: str = "22"):
    service = _service(tmp_path)
    service._refresh_lock = asyncio.Lock()
    service._aria2_path_index = None
    service.store.login.cookie = "UID=1; TEST=1"
    task = _task(tmp_path, provider="tianyi", gid="gid-old", progress=0.0)
    task.status = "active"
    service.store.tasks = [task]
    service.aria2 = _AutoRefreshAria2(message, code)
    return service, task


def test_refresh_auto_refreshes_expired_direct_url_once(tmp_path, monkeypatch):
    """aria2 报 403 时自动重取直链一次并恢复等待；同一进程不会再次自动重试。"""
    service, task = _auto_refresh_service(
        tmp_path, message="The response status is not successful. status=403"
    )

    async def _fake_token(cookie):
        return "token"

    async def _fake_url(cookie, token, share_id, file_id):
        return "https://api.cloud.189.cn/refreshed"

    monkeypatch.setattr(tasks_flow, "fetch_access_token", _fake_token)
    monkeypatch.setattr(tasks_flow, "fetch_download_url", _fake_url)

    asyncio.run(service.refresh_tasks(sync_aria2=True, persist=False))

    assert task.status == "waiting"
    assert task.gid == "gid-refreshed"
    assert task.error_reason == ""
    assert service._readd_attempts[task.task_id] == 1
    assert len(service.aria2.added) == 1
    assert service.aria2.added[0]["direct_url"] == "https://api.cloud.189.cn/refreshed"
    assert service.aria2.added[0]["out_name"] == "DemoGame.7z"

    # 第二次刷新：同一 gid 再报 403；_readd_attempts 已用掉，不再自动换链。
    asyncio.run(service.refresh_tasks(sync_aria2=True, persist=False))
    assert task.status == "error"
    assert "status=403" in task.error_reason
    assert len(service.aria2.added) == 1


@pytest.mark.parametrize(
    "message,code",
    [
        ("fake network error", "6"),
        ("The response status is not successful. status=404", "3"),
        ("Not enough disk space", "9"),
    ],
)
def test_refresh_does_not_auto_refresh_non_expiry_errors(tmp_path, monkeypatch, message, code):
    service, task = _auto_refresh_service(tmp_path, message=message, code=code)

    async def _should_not_fetch(*args, **kwargs):
        raise AssertionError("非直链过期错误不应重取直链")

    monkeypatch.setattr(tasks_flow, "fetch_access_token", _should_not_fetch)
    monkeypatch.setattr(tasks_flow, "fetch_download_url", _should_not_fetch)

    asyncio.run(service.refresh_tasks(sync_aria2=True, persist=False))

    assert task.status == "error"
    assert service.aria2.added == []
    assert service._readd_attempts == {}


def test_retry_failure_keeps_previous_progress(tmp_path, monkeypatch):
    """重试失败（无备用源）时不要把已有进度清零，保留进度供用户判断/诊断。"""
    service = _service(tmp_path)
    task = _task(tmp_path, provider="tianyi", gid="gid-old", progress=42.0)
    task.status = "error"
    service.store.tasks = [task]

    async def no_readd(item, **kwargs):
        return False

    async def no_fallback(task_id):
        raise ValueError("没有其他网盘源可用")

    monkeypatch.setattr(service, "_readd_task_download", no_readd)
    monkeypatch.setattr(service, "retry_task_with_fallback", no_fallback)

    with pytest.raises(RuntimeError, match="无可用备用源"):
        asyncio.run(service.retry_task(task.task_id))
    assert task.progress == 42.0
    assert task.install_status == "failed"


# ---------------------------------------------------------------------------
# 7) 复审 P2：RPC share_ctx 白名单脱敏 / 隔离回滚 / 路径防御 / 截断 warnings
# ---------------------------------------------------------------------------


def _rpc_plan_with_secrets():
    secrets_top = {
        "bdstoken": "SECRET-BDSTOKEN",
        "stoken": "SECRET-STOKEN",
        "pass_code_token": "SECRET-PASSTOKEN",
        "randsk": "SECRET-RANDSK",
        "sekey": "SECRET-SEKEY",
        "sign": "SECRET-SIGN",
        "timestamp": "SECRET-TIMESTAMP",
        "pwd": "SECRET-PWD",
        "passcode": "SECRET-PASSCODE",
        "ck": "SECRET-CK",
        "device_id": "SECRET-DEVICEID",
        "uk": "SECRET-UK",
        "surl": "SECRET-SURL",
        "refresh_token": "SECRET-REFRESH",
        "access_token": "SECRET-ACCESS",
        "authorization": "SECRET-AUTH",
        "cookie": "SECRET-COOKIE",
        "saved_fids": {"f1": "SECRET-SAVED"},
        "baidu_transfer_path": "/FreedeckTmp/SECRET-PATH",
        "_authorization": "SECRET-PRIVATE-AUTH",
        "_cookie": "SECRET-PRIVATE-COOKIE",
        "_credentials_updated": {"cookie": "SECRET-UPDATED-COOKIE"},
        "_refresh_token": "SECRET-PRIVATE-REFRESH",
        "_batch_transfer_attempted": True,
        "last_error": {"message": "SECRET-ERR"},
        "tls": {"mode": "SECRET-TLS"},
    }
    secret_file = {
        "share_fid_token": "SECRET-FID-TOKEN",
        "download_url": "https://dl.example/SECRET-SIGNED",
        "dlink": "https://dl.example/SECRET-DLINK",
        "pdir_fid": "SECRET-PDIR",
        "folder_id": "SECRET-FOLDER",
        "transfer_fs_id": "SECRET-TRANSFER",
        "transfer_path": "/SECRET-TRANSFER-PATH",
        "_authorization": "SECRET-FILE-AUTH",
    }
    share_ctx = {
        "provider": "baidu",
        "share_id": "123",
        "share_url": "https://pan.baidu.com/s/1abc",
        "canonical_url": "https://pan.baidu.com/s/1abc",
        "title": "Game",
        "total": 2,
        "pages": 1,
        "expires_at": 1800000000,
        "restored_fids": {"f1": "own-1"},
        "truncated": True,
        "files": {
            "f1": {
                "file_id": "f1",
                "name": "Game.7z",
                "size": 10,
                "is_folder": False,
                "path": "Game/Game.7z",
                "folder_path": "Game",
                "restored_fid": "own-1",
                **secret_file,
            }
        },
        **secrets_top,
    }
    plan = {
        "game_id": "b1",
        "game_title": "Game",
        "provider": "baidu",
        "can_install": True,
        "download_dir": "/tmp/dl",
        "install_dir": "/tmp/in",
        "share_ctx": share_ctx,
        "files": [{"file_id": "f1", "name": "Game.7z", "size": 10, "is_folder": False, "path": "Game/Game.7z"}],
        "warnings": ["分享已截断"],
    }
    return plan


def test_plan_for_rpc_share_ctx_uses_strict_whitelist(tmp_path):
    """prepare/start 的 plan.share_ctx 不得外发 bdstoken/stoken/randsk/sekey 等。"""
    service = _service(tmp_path)
    plan = _rpc_plan_with_secrets()
    original = json.dumps(plan["share_ctx"], ensure_ascii=False)

    safe = service._plan_for_rpc(plan)
    dumped = json.dumps(safe, ensure_ascii=False)

    assert "SECRET" not in dumped
    ctx = safe["share_ctx"]
    assert ctx["provider"] == "baidu"
    assert ctx["share_id"] == "123"
    assert ctx["expires_at"] == 1800000000
    assert ctx["restored_fids"] == {"f1": "own-1"}
    assert ctx["truncated"] is True
    assert ctx["files"]["f1"]["file_id"] == "f1"
    assert ctx["files"]["f1"]["path"] == "Game/Game.7z"
    assert ctx["files"]["f1"]["restored_fid"] == "own-1"
    for forbidden in (
        "bdstoken", "stoken", "pass_code_token", "randsk", "sekey", "sign",
        "timestamp", "pwd", "passcode", "ck", "device_id", "uk", "surl",
        "refresh_token", "access_token", "authorization", "cookie",
        "saved_fids", "baidu_transfer_path", "_authorization", "_cookie",
        "_credentials_updated", "_refresh_token", "last_error",
    ):
        assert forbidden not in ctx, forbidden
        assert forbidden not in ctx["files"]["f1"], forbidden
    # RPC 脱敏不应修改原始 plan/share_ctx（start_install 之后还要用它们建任务）。
    assert json.dumps(plan["share_ctx"], ensure_ascii=False) == original
    assert plan["share_ctx"]["bdstoken"] == "SECRET-BDSTOKEN"
    assert safe["warnings"] == ["分享已截断"]


def test_prepare_and_start_install_never_expose_share_ctx_secrets(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service._lock = asyncio.Lock()
    service._refresh_lock = asyncio.Lock()
    import copy

    async def _fake_build(**kwargs):
        return copy.deepcopy(_rpc_plan_with_secrets())

    async def _fake_create(**kwargs):
        return []

    async def _fake_refresh(**kwargs):
        return []

    monkeypatch.setattr(service, "_build_install_plan", _fake_build)
    monkeypatch.setattr(service, "_create_tasks_from_plan", _fake_create)
    monkeypatch.setattr(service, "refresh_tasks", _fake_refresh)

    prepared = asyncio.run(service.prepare_install(game_id="b1"))
    started = asyncio.run(service.start_install(game_id="b1"))
    for result in (prepared, started):
        dumped = json.dumps(result, ensure_ascii=False)
        assert "SECRET" not in dumped
        plan_data = result.get("plan") if isinstance(result.get("plan"), dict) else result
        assert plan_data["warnings"] == ["分享已截断"]
        ctx = plan_data["share_ctx"]
        assert ctx["expires_at"] == 1800000000
        assert ctx["files"]["f1"]["path"] == "Game/Game.7z"


def test_create_tasks_restores_quarantined_files_on_rollback(tmp_path, monkeypatch):
    """任一分卷失败回滚：已隔离的旧文件与 .aria2 控制文件要恢复，不能被建任务失败弄丢。"""
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="quark")
    plan["files"] = [
        {"file_id": "f1", "name": "A.7z", "path": "Dir/A.7z", "size": 10},
        {"file_id": "f2", "name": "B.7z", "path": "Dir/B.7z", "size": 20},
    ]
    dl = tmp_path / "dl"
    nested = dl / "Dir"
    nested.mkdir(parents=True, exist_ok=True)
    old_a = nested / "A.7z"
    old_a.write_bytes(b"OLD-A")
    (nested / "A.7z.aria2").write_bytes(b"OLD-A-CTRL")
    old_b = nested / "B.7z"
    old_b.write_bytes(b"OLD-B")

    class _FailSecondAria2:
        def __init__(self):
            self.added = []
            self.removed = []
            self.calls = 0

        async def ensure_running(self):
            return {"status": "running"}

        async def add_uri(self, **kwargs):
            self.added.append(kwargs)
            self.calls += 1
            if self.calls == 1:
                # 模拟 aria2 已开始写盘：留下 0 字节目标文件（回滚应覆盖回旧包）。
                target = nested / "A.7z"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"")
                return "gid-1"
            raise RuntimeError("second add failed")

        async def remove(self, gid):
            self.removed.append(gid)

    service.aria2 = _FailSecondAria2()

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return f"https://dl.quark.example/{file_id}"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)

    with pytest.raises(RuntimeError, match="second add failed"):
        asyncio.run(service._create_tasks_from_plan(plan=plan, split=4))

    assert old_a.read_bytes() == b"OLD-A"
    assert (nested / "A.7z.aria2").read_bytes() == b"OLD-A-CTRL"
    assert old_b.read_bytes() == b"OLD-B"
    assert service.aria2.removed == ["gid-1"]
    assert not list(nested.glob("*.freedeckcy-stale-*"))


def test_restore_quarantined_target_does_not_overwrite_new_data(tmp_path):
    import install_flow

    original = tmp_path / "Game.7z"
    backup = tmp_path / "Game.7z.freedeckcy-stale-1"
    original.write_bytes(b"NEW-DATA")
    backup.write_bytes(b"OLD-DATA")
    assert install_flow._restore_quarantined_target(str(original), str(backup)) is False
    assert original.read_bytes() == b"NEW-DATA"
    assert backup.read_bytes() == b"OLD-DATA"


def test_path_sanitizers_handle_malicious_file_id_and_segments():
    from download_selection import safe_download_file_name, safe_download_relative_path

    for file_id in ("../../../evil", "..", "/etc/passwd", "a/b", "..\\..\\evil", "", ".", "\x00.."):
        name = safe_download_file_name("", file_id)
        assert "/" not in name and "\\" not in name
        assert name not in {"", ".", ".."}
        rel = safe_download_relative_path("", file_id, f"../../../{file_id}/x.7z")
        assert not rel.startswith("/") and "\\" not in rel
        assert all(segment not in {"", ".", ".."} for segment in rel.split("/"))


def test_create_tasks_with_malicious_names_stays_inside_download_dir(tmp_path, monkeypatch):
    service = _service(tmp_path)
    plan = _plan(tmp_path, provider="quark")
    plan["files"] = [
        {"file_id": "../../../evil", "name": "..", "path": "../../../evil", "size": 1},
        {"file_id": "..", "name": "", "path": "a/../../b/../..", "size": 1},
        {"file_id": "f3", "name": "../../outside.7z", "path": "/tmp/outside.7z", "size": 1},
    ]
    service.aria2 = _RecordingAria2()

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/file"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=4))

    download_root = os.path.realpath(str(tmp_path / "dl"))
    for task in tasks:
        local_real = os.path.realpath(task.local_path)
        assert os.path.commonpath([download_root, local_real]) == download_root
        assert os.path.dirname(local_real) == download_root or local_real.startswith(download_root + os.sep)
        assert os.path.basename(local_real) not in {"", ".", ".."}
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path / "outside.7z").exists()


def test_build_install_plan_truncated_warnings(tmp_path, monkeypatch):
    """Quark share_ctx.truncated / Tianyi diagnostics.folders_truncated → plan.warnings。"""
    # Quark: share_ctx.truncated
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    quark_entry = SimpleNamespace(
        game_id="q1",
        title="Quark Game",
        down_url="https://pan.quark.cn/s/abc123",
        pwd="",
        openpath="Game/Game.7z",
        executable_name="",
        platform="pc",
    )
    service.catalog = SimpleNamespace(
        entries=[quark_entry],
        get_by_game_id=lambda game_id: quark_entry if str(game_id) == "q1" else None,
    )

    async def _resolve_quark(share_url, cookie):
        return (
            ResolvedShare(
                share_code="abc123",
                share_id="abc123",
                pwd="",
                files=[ResolvedFile(file_id="f1", name="Game.7z", size=10, is_folder=False, path="Game/Game.7z", folder_path="Game")],
            ),
            {
                "provider": "quark",
                "pwd_id": "abc123",
                "stoken": "SECRET-QUARK-STOKEN",
                "truncated": True,
                "files": [{"fid": "f1", "file_name": "Game.7z", "is_folder": False}],
                "saved_fids": {},
            },
        )

    monkeypatch.setattr("install_flow.resolve_quark_share", _resolve_quark)
    plan = asyncio.run(service._build_install_plan(game_id="q1"))
    assert plan["warnings"] and "截断" in plan["warnings"][0]
    assert "SECRET-QUARK-STOKEN" not in json.dumps(service._plan_for_rpc(plan), ensure_ascii=False)
    assert service._plan_for_rpc(plan)["warnings"] == plan["warnings"]
    assert service._plan_for_rpc(plan)["share_ctx"]["truncated"] is True

    # Tianyi: resolved.diagnostics.folders_truncated
    service2 = _service(tmp_path / "tianyi")
    (tmp_path / "tianyi" / "dl").mkdir(parents=True, exist_ok=True)
    tianyi_entry = SimpleNamespace(
        game_id="t1",
        title="Tianyi Game",
        down_url="https://cloud.189.cn/t/abc",
        pwd="",
        openpath="Game/Game.exe",
        executable_name="",
        platform="pc",
    )
    service2.catalog = SimpleNamespace(
        entries=[tianyi_entry],
        get_by_game_id=lambda game_id: tianyi_entry if str(game_id) == "t1" else None,
    )

    async def _login_ok():
        return True, "tester", ""

    service2.check_login_state = _login_ok  # type: ignore[assignment]

    async def _resolve_tianyi(share_url, cookie, *, target_name="", max_pages=40):
        return ResolvedShare(
            share_code="abc",
            share_id="share-1",
            pwd="",
            files=[ResolvedFile(file_id="f1", name="Game.exe", size=10, is_folder=False, path="Game/Game.exe", folder_path="Game")],
            diagnostics={"folders_truncated": True},
        )

    monkeypatch.setattr("install_flow.resolve_share", _resolve_tianyi)
    plan2 = asyncio.run(service2._build_install_plan(game_id="t1"))
    assert plan2["warnings"] and "目录过多" in plan2["warnings"][0]
