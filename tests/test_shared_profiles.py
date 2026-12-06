"""共享游戏启动配置（Web 1.10.0）后端测试。

覆盖：
- profile_share_client：URL/JSON 请求体、400 可读错误、403 封禁、网络失败 None、
  device_id 不透传、危险 env 二次过滤；
- game_profiles：危险 env key 过滤（PATH/HOME/... 与 LD_/PYTHON/... 前缀）；
- TianyiService：分享（默认不带 env / include_env / env_keys）、列表成功/离线、
  应用校验（game/platform/emulator）、默认不应用 env、显式 env、下载计数；
- main.py callable 返回形状与对象 payload。

全部使用 tmp_path + 假 aiohttp，不联网、不触碰真实 Decky/Steam 目录。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

import community_client
import config
import game_profiles
import main
import profile_share_client
import tianyi_service as svc_module
from game_catalog import GameCatalogEntry
from tianyi_service import TianyiService

SHARE_OK = {"ok": True, "id": "p1", "status": "pending", "message": "已提交审核"}
SERVER_BASE = "https://catalog.example.com"


# ---------------------------------------------------------------------------
# 假 aiohttp / 假 HTTP
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status: int = 200, payload=None, error=None):
        self.status = status
        self._payload = payload
        self._error = error

    async def json(self, content_type=None):
        if self._error is not None:
            raise self._error
        return self._payload


class _FakeRequest:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    def __init__(self, fake_aiohttp, **kwargs):
        self._fake = fake_aiohttp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def request(self, method, url, *, params=None, json=None):
        self._fake.calls.append(
            {"method": method, "url": url, "params": params, "json": json}
        )
        if isinstance(self._fake.response, Exception):
            raise self._fake.response
        return _FakeRequest(self._fake.response)


class _FakeAiohttp:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.session_kwargs = []

    def ClientTimeout(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def TCPConnector(self, **kwargs):
        return SimpleNamespace(**kwargs)

    def ClientSession(self, **kwargs):
        self.session_kwargs.append(kwargs)
        return _FakeSession(self, **kwargs)


def _install_fake(monkeypatch, response) -> _FakeAiohttp:
    fake = _FakeAiohttp(response)
    monkeypatch.setattr(profile_share_client, "aiohttp", fake)
    monkeypatch.setattr(profile_share_client, "build_tls_context", lambda: "test-ssl")
    return fake


# ---------------------------------------------------------------------------
# TianyiService / Plugin 夹具
# ---------------------------------------------------------------------------


class _FakePlugin:
    def __init__(self, downloads_dir):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59271

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


class _FakeCatalog:
    def __init__(self, entries=()):
        self.entries = list(entries)

    def get_by_game_id(self, game_id):
        for entry in self.entries:
            if str(entry.game_id) == str(game_id):
                return entry
        return None


def _entry(game_id: str = "g1", *, platform: str = "pc") -> GameCatalogEntry:
    return GameCatalogEntry(
        game_id=game_id,
        title=f"Game {game_id}",
        category_parent="",
        categories="",
        down_url="",
        pwd="",
        openpath="",
        size_bytes=1024,
        size_text="1 KB",
        platform=platform,
        executable_name="",
    )


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态文件落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    instance.catalog = _FakeCatalog([])
    instance.store.settings.catalog_url = "https://catalog.example.com/catalog.csv"
    return instance


@pytest.fixture()
def plugin(service):
    instance = main.Plugin()
    instance.tianyi_service = service
    return instance


def _seed_profile(service: TianyiService, game_id: str = "g1", **fields) -> dict:
    return game_profiles.upsert_profile(
        game_id,
        path=service._game_profiles_path(),
        **fields,
    )


def _patch_share(monkeypatch, response, captured: dict | None = None):
    async def fake_share(profile, device_id, base_url=""):
        if captured is not None:
            captured.update(profile=profile, device_id=device_id, base_url=base_url)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(profile_share_client, "share_profile", fake_share)


def _patch_fetch_game(monkeypatch, response, captured: dict | None = None):
    async def fake_fetch(game_id, base_url="", platform=""):
        if captured is not None:
            captured.update(game_id=game_id, base_url=base_url, platform=platform)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(profile_share_client, "fetch_game_profiles", fake_fetch)


def _patch_fetch_one(monkeypatch, response, captured: dict | None = None):
    async def fake_fetch(profile_id, base_url=""):
        if captured is not None:
            captured.update(profile_id=profile_id, base_url=base_url)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(profile_share_client, "fetch_shared_profile", fake_fetch)


def _patch_download(monkeypatch, response, captured: dict | None = None):
    async def fake_download(profile_id, device_id, base_url=""):
        if captured is not None:
            captured.update(profile_id=profile_id, device_id=device_id, base_url=base_url)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(profile_share_client, "download_profile", fake_download)


def _patch_report(monkeypatch, response, captured: dict | None = None):
    async def fake_report(profile_id, device_id, reason, base_url=""):
        if captured is not None:
            captured.update(
                profile_id=profile_id,
                device_id=device_id,
                reason=reason,
                base_url=base_url,
            )
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(profile_share_client, "report_profile", fake_report)


def _remote_profile(**overrides) -> dict:
    payload = {
        "ok": True,
        "id": "p1",
        "game_id": "g1",
        "platform": "pc",
        "emulator": "",
        "author": "分享者",
        "launch_args": "--windowed",
        "emulator_args": "",
        "env": {},
        "proton_tool": "none",
        "notes": "共享备注",
        "updated_at": 100,
        "downloads": 3,
    }
    payload.update(overrides)
    return payload


_LOCAL_VIEWS_KEYS = {
    "game_id",
    "platform",
    "emulator",
    "installed",
    "has_profile",
    "launch_args",
    "emulator_args",
    "env",
    "proton_tool",
    "notes",
    "updated_at",
    "applied",
    "requires_steam_restart",
    "message",
}
_SHARED_ITEM_KEYS = {
    "id",
    "game_id",
    "platform",
    "emulator",
    "author",
    "launch_args",
    "emulator_args",
    "env",
    "proton_tool",
    "notes",
    "updated_at",
    "downloads",
    "rating_avg",
    "rating_count",
    "my_rating",
    "compat_tags",
    "tested_app_version",
}


# ---------------------------------------------------------------------------
# profile_share_client
# ---------------------------------------------------------------------------


def test_share_profile_posts_whitelisted_body(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=SHARE_OK))
    profile = {
        "game_id": "g1",
        "platform": "PC",
        "emulator": "",
        "author": " 玩家 ",
        "launch_args": "--windowed",
        "emulator_args": "--fast",
        "env": {"SAFE": "1", "PATH": "/bin", "LD_PRELOAD": "x", "PYTHONPATH": "y"},
        "proton_tool": "none",
        "notes": "备注",
        # 以下字段不应透传到服务端
        "device_id": "leak-device",
        "install_path": "/tmp/game",
        "rom_path": "/tmp/game.rom",
    }

    result = asyncio.run(
        profile_share_client.share_profile(
            profile,
            "dev-1",
            base_url="https://catalog.example.com/catalog.csv",
        )
    )

    assert result == SHARE_OK
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{SERVER_BASE}/api/profiles/share"
    body = call["json"]
    assert set(body) == {
        "device_id",
        "game_id",
        "platform",
        "emulator",
        "author",
        "launch_args",
        "emulator_args",
        "env",
        "proton_tool",
        "notes",
    }
    assert body["device_id"] == "dev-1"
    assert body["game_id"] == "g1"
    assert body["platform"] == "pc"
    assert body["author"] == "玩家"
    assert body["env"] == {"SAFE": "1"}
    assert "device_id" not in {key for key in body if key != "device_id"}
    assert "install_path" not in body and "rom_path" not in body
    assert fake.session_kwargs[0]["timeout"].total == profile_share_client.REQUEST_TIMEOUT_SECONDS


def test_share_profile_400_raises_readable_error(monkeypatch):
    _install_fake(
        monkeypatch,
        _FakeResponse(status=400, payload={"ok": False, "message": "启动参数过长"}),
    )
    with pytest.raises(profile_share_client.ProfileShareError) as excinfo:
        asyncio.run(
            profile_share_client.share_profile(
                {"game_id": "g1"}, "dev-1", base_url="https://x.example"
            )
        )
    assert excinfo.value.status == 400
    assert excinfo.value.message == "启动参数过长"
    assert "启动参数过长" in str(excinfo.value)


def test_share_profile_403_raises_banned(monkeypatch):
    _install_fake(
        monkeypatch,
        _FakeResponse(status=403, payload={"ok": False, "message": "该设备已被限制发言"}),
    )
    with pytest.raises(community_client.CommunityBannedError) as excinfo:
        asyncio.run(
            profile_share_client.share_profile(
                {"game_id": "g1"}, "dev-1", base_url="https://x.example"
            )
        )
    assert excinfo.value.status == 403
    assert "限制发言" in str(excinfo.value)


def test_share_profile_network_error_returns_none(monkeypatch):
    _install_fake(monkeypatch, OSError("network down"))
    assert (
        asyncio.run(
            profile_share_client.share_profile(
                {"game_id": "g1"}, "dev-1", base_url="https://x.example"
            )
        )
        is None
    )
    # 参数缺失时直接返回 None，不发请求
    fake = _install_fake(monkeypatch, _FakeResponse(payload=SHARE_OK))
    assert asyncio.run(profile_share_client.share_profile({"game_id": ""}, "dev", base_url="https://x.example")) is None
    assert fake.calls == []


def test_fetch_game_profiles_url_params(monkeypatch):
    payload = {"ok": True, "items": [{"id": "p1"}], "total": 1}
    fake = _install_fake(monkeypatch, _FakeResponse(payload=payload))

    result = asyncio.run(
        profile_share_client.fetch_game_profiles(
            "g 1", base_url="https://catalog.example.com/catalog.csv", platform="GBA"
        )
    )

    assert result == payload
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{SERVER_BASE}/api/profiles/game/g%201"
    assert call["params"] == {"platform": "gba", "limit": "20"}
    assert call["json"] is None


def test_fetch_shared_profile_url_and_404(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload=_remote_profile()))
    result = asyncio.run(
        profile_share_client.fetch_shared_profile(
            "p/1", base_url="https://catalog.example.com/catalog.csv"
        )
    )
    assert result["id"] == "p1"
    assert fake.calls[0]["url"] == f"{SERVER_BASE}/api/profiles/p%2F1"

    _install_fake(monkeypatch, _FakeResponse(status=404, payload={"ok": False}))
    assert (
        asyncio.run(
            profile_share_client.fetch_shared_profile("missing", base_url="https://x.example")
        )
        is None
    )


def test_download_profile_posts_device_id(monkeypatch):
    fake = _install_fake(monkeypatch, _FakeResponse(payload={"ok": True, "downloads": 4}))
    result = asyncio.run(
        profile_share_client.download_profile(
            "p1", "dev-1", base_url="https://catalog.example.com/catalog.csv"
        )
    )
    assert result == {"ok": True, "downloads": 4}
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{SERVER_BASE}/api/profiles/p1/download"
    assert call["json"] == {"device_id": "dev-1"}


def test_report_profile_reason_is_cleaned(monkeypatch):
    fake = _install_fake(
        monkeypatch,
        _FakeResponse(payload={"ok": True, "message": "举报成功", "duplicate": False}),
    )
    result = asyncio.run(
        profile_share_client.report_profile(
            "p1",
            "dev-1",
            "  广告   内容  ",
            base_url="https://catalog.example.com/catalog.csv",
        )
    )
    assert result["message"] == "举报成功"
    call = fake.calls[0]
    assert call["url"] == f"{SERVER_BASE}/api/profiles/p1/report"
    assert call["json"] == {"device_id": "dev-1", "reason": "广告 内容"}

    # 空原因回退默认值
    fake_default = _install_fake(monkeypatch, _FakeResponse(payload={"ok": True}))
    asyncio.run(
        profile_share_client.report_profile(
            "p1", "dev", "   ", base_url="https://catalog.example.com/catalog.csv"
        )
    )
    assert fake_default.calls[0]["json"]["reason"] == "用户举报"


def test_invalid_payload_returns_none(monkeypatch):
    _install_fake(monkeypatch, _FakeResponse(payload={"ok": False, "message": "nope"}))
    assert (
        asyncio.run(
            profile_share_client.fetch_game_profiles("g1", base_url="https://x.example")
        )
        is None
    )
    _install_fake(monkeypatch, _FakeResponse(error=ValueError("bad json")))
    assert (
        asyncio.run(
            profile_share_client.fetch_game_profiles("g1", base_url="https://x.example")
        )
        is None
    )


# ---------------------------------------------------------------------------
# 危险 env 过滤
# ---------------------------------------------------------------------------


def test_dangerous_env_filtering():
    raw = {
        "PATH": "/usr/bin",
        "HOME": "/home/deck",
        "USER": "deck",
        "SHELL": "/bin/bash",
        "IFS": " ",
        "BASH_ENV": "/tmp/x",
        "ENV": "/tmp/y",
        "LD_PRELOAD": "evil.so",
        "LD_LIBRARY_PATH": "/tmp",
        "PYTHONPATH": "/tmp",
        "PYTHONHOME": "/tmp",
        "STEAM_COMPAT_DATA_PATH": "/tmp",
        "PROTON_LOG": "1",
        "WINEPREFIX": "/tmp",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "SAFE_KEY": "ok",
        "Game_Env": "value",
    }
    filtered = game_profiles.sanitize_env(raw)
    assert filtered == {"SAFE_KEY": "ok", "Game_Env": "value"}

    # 文本格式同样过滤，非法 key 丢弃
    text = "A=1\nPATH=/bin\nLD_PRELOAD=x\n1BAD=y\nB=two"
    assert game_profiles.sanitize_env(text) == {"A": "1", "B": "two"}

    assert game_profiles.is_dangerous_env_key("PATH") is True
    assert game_profiles.is_dangerous_env_key("pythonpath") is True
    assert game_profiles.is_dangerous_env_key("SAFE") is False
    assert game_profiles.is_safe_env_key("SAFE") is True
    assert game_profiles.is_safe_env_key("1BAD") is False
    assert game_profiles.is_safe_env_key("WINEARCH") is False


# ---------------------------------------------------------------------------
# TianyiService：分享
# ---------------------------------------------------------------------------


def test_share_default_excludes_env_and_uses_nickname(service, monkeypatch):
    _seed_profile(
        service,
        "g1",
        launch_args="--windowed",
        emulator_args="--fast",
        env={"SAFE": "1", "PATH": "/bin", "LD_PRELOAD": "x"},
        proton_tool="none",
        notes="本机备注",
    )
    service.store.settings.community_nickname = "玩家甲"
    captured: dict = {}
    _patch_share(monkeypatch, SHARE_OK, captured)

    data = asyncio.run(service.share_game_profile("g1"))

    assert data == {
        "id": "p1",
        "status": "pending",
        "message": "已提交审核",
        "game_id": "g1",
        "shared_env_keys": [],
        "author": "玩家甲",
    }
    payload = captured["profile"]
    assert payload["env"] == {}
    assert payload["author"] == "玩家甲"
    assert payload["launch_args"] == "--windowed"
    assert payload["emulator_args"] == "--fast"
    assert payload["proton_tool"] == "none"
    assert payload["notes"] == "本机备注"
    assert payload["platform"] == "pc"
    assert payload["emulator"] == ""
    assert captured["base_url"] == SERVER_BASE
    assert captured["device_id"]


def test_share_include_env_filters_dangerous(service, monkeypatch):
    _seed_profile(
        service,
        "g1",
        launch_args="--a",
        env={"SAFE": "1", "OTHER": "2", "PATH": "/bin"},
    )
    captured: dict = {}
    _patch_share(monkeypatch, SHARE_OK, captured)

    data = asyncio.run(service.share_game_profile("g1", include_env=True))

    assert captured["profile"]["env"] == {"SAFE": "1", "OTHER": "2"}
    assert data["shared_env_keys"] == ["SAFE", "OTHER"]


def test_share_explicit_env_keys_only(service, monkeypatch):
    _seed_profile(
        service,
        "g1",
        launch_args="--a",
        env={"A": "1", "B": "2", "PATH": "/bin"},
    )
    captured: dict = {}
    _patch_share(monkeypatch, SHARE_OK, captured)

    data = asyncio.run(service.share_game_profile("g1", env_keys=["B", "PATH", "MISSING"]))

    assert captured["profile"]["env"] == {"B": "2"}
    assert data["shared_env_keys"] == ["B"]


def test_share_notes_override_and_anonymous_author(service, monkeypatch):
    _seed_profile(service, "g1", launch_args="--a")
    captured: dict = {}
    _patch_share(monkeypatch, SHARE_OK, captured)

    data = asyncio.run(service.share_game_profile("g1", notes="用户备注"))

    assert captured["profile"]["notes"] == "用户备注"
    assert captured["profile"]["author"] == "匿名玩家"
    assert data["author"] == "匿名玩家"


def test_share_without_profile_raises(service):
    with pytest.raises(ValueError, match="没有可分享"):
        asyncio.run(service.share_game_profile("g1"))
    # 只有默认值的记录也不能分享
    game_profiles.upsert_profile("g1", path=service._game_profiles_path())
    with pytest.raises(ValueError, match="没有可分享"):
        asyncio.run(service.share_game_profile("g1"))


def test_share_validation_offline_and_banned_raise_value_error(service, monkeypatch):
    _seed_profile(service, "g1", launch_args="--a")

    _patch_share(monkeypatch, profile_share_client.ProfileShareError("启动参数过长", 400))
    with pytest.raises(ValueError, match="启动参数过长"):
        asyncio.run(service.share_game_profile("g1"))

    _patch_share(monkeypatch, None)
    with pytest.raises(ValueError, match="不可用"):
        asyncio.run(service.share_game_profile("g1"))

    _patch_share(monkeypatch, community_client.CommunityBannedError("该设备已被限制发言"))
    with pytest.raises(ValueError, match="限制发言"):
        asyncio.run(service.share_game_profile("g1"))


# ---------------------------------------------------------------------------
# TianyiService：列表
# ---------------------------------------------------------------------------


def test_list_success_filters_env_and_internal_fields(service, monkeypatch):
    remote = {
        "ok": True,
        "items": [
            _remote_profile(
                env={"SAFE": "1", "PATH": "/bin", "LD_PRELOAD": "x"},
                device_id="secret-device",
                install_path="/tmp/game",
            )
        ],
        "total": 9,
    }
    captured: dict = {}
    _patch_fetch_game(monkeypatch, remote, captured)

    data = asyncio.run(service.list_shared_game_profiles("g1", platform="PC"))

    assert data["source"] == "server"
    assert data["offline"] is False
    assert data["total"] == 9
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert set(item) == _SHARED_ITEM_KEYS
    assert item["env"] == {"SAFE": "1"}
    assert item["id"] == "p1"
    assert item["game_id"] == "g1"
    assert item["author"] == "分享者"
    assert item["downloads"] == 3
    assert captured == {"game_id": "g1", "base_url": SERVER_BASE, "platform": "pc"}


def test_list_offline_when_server_unavailable(service, monkeypatch):
    _patch_fetch_game(monkeypatch, None)
    data = asyncio.run(service.list_shared_game_profiles("g1"))
    assert data == {
        "items": [],
        "total": 0,
        "source": "server",
        "offline": True,
        "message": "共享配置服务不可用",
    }

    # 没有 base/device 时同样返回离线结构而不是抛异常
    async def _no_context():
        return None

    monkeypatch.setattr(service, "_community_request_context", _no_context)
    data = asyncio.run(service.list_shared_game_profiles("g1"))
    assert data["offline"] is True
    assert data["items"] == []


def test_profile_share_context_requires_base_and_device(service, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    service.store.settings.catalog_url = ""
    with pytest.raises(ValueError, match="共享配置服务不可用"):
        asyncio.run(service.profile_share_context())

    # base 存在但 device_id 不可用
    service.store.settings.catalog_url = "https://catalog.example.com/catalog.csv"
    monkeypatch.setattr(svc_module, "_community_get_device_id", lambda path: "")
    with pytest.raises(ValueError, match="共享配置服务不可用"):
        asyncio.run(service.profile_share_context())


def test_list_empty_game_id_raises(service):
    with pytest.raises(ValueError, match="game_id"):
        asyncio.run(service.list_shared_game_profiles(""))


# ---------------------------------------------------------------------------
# TianyiService：应用
# ---------------------------------------------------------------------------


def test_apply_default_does_not_apply_env_and_counts_download(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    remote = _remote_profile(
        env={"SAFE": "1", "PATH": "/bin"},
    )
    fetch_captured: dict = {}
    download_captured: dict = {}
    _patch_fetch_one(monkeypatch, remote, fetch_captured)
    _patch_download(monkeypatch, {"ok": True, "downloads": 1}, download_captured)

    data = asyncio.run(service.apply_shared_game_profile("g1", "p1"))

    assert fetch_captured == {"profile_id": "p1", "base_url": SERVER_BASE}
    assert data["shared_profile_id"] == "p1"
    assert data["author"] == "分享者"
    assert data["source"] == "server"
    assert data["game_id"] == "g1"
    assert data["has_profile"] is True
    assert data["launch_args"] == "--windowed"
    assert data["proton_tool"] == "none"
    assert data["notes"] == "共享备注"
    # 默认不应用共享 env
    assert data["env"] == {}
    assert set(data) == _LOCAL_VIEWS_KEYS | {"shared_profile_id", "author", "source"}
    # 已落盘：launch_args 写入、env 为空
    stored = game_profiles.get_profile("g1", path=service._game_profiles_path())
    assert stored["launch_args"] == "--windowed"
    assert stored["env"] == {}
    # download 计数 best-effort 上报，不透传 device_id 给渲染层
    assert download_captured["profile_id"] == "p1"
    assert download_captured["base_url"] == SERVER_BASE
    assert download_captured["device_id"]


def test_apply_default_env_keeps_local_env_untouched(service, monkeypatch):
    """默认不应用 env：本机已有 env 保持不变，共享的危险 env 也不会带入。"""
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _seed_profile(service, "g1", env={"LOCAL_KEEP": "1"})
    remote = _remote_profile(env={"SAFE": "1", "LD_PRELOAD": "evil.so"})
    _patch_fetch_one(monkeypatch, remote)
    _patch_download(monkeypatch, {"ok": True})

    data = asyncio.run(service.apply_shared_game_profile("g1", "p1"))

    assert data["env"] == {"LOCAL_KEEP": "1"}
    assert "SAFE" not in data["env"]
    assert "LD_PRELOAD" not in data["env"]
    stored = game_profiles.get_profile("g1", path=service._game_profiles_path())
    assert stored["env"] == {"LOCAL_KEEP": "1"}


def test_apply_explicit_env_keys_only_safe(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    remote = _remote_profile(
        env={"SAFE": "1", "OTHER": "2", "PATH": "/bin", "LD_PRELOAD": "x"}
    )
    _patch_fetch_one(monkeypatch, remote)
    _patch_download(monkeypatch, {"ok": True, "downloads": 2})

    data = asyncio.run(
        service.apply_shared_game_profile("g1", "p1", env_keys=["SAFE", "OTHER", "PATH"])
    )
    assert data["env"] == {"SAFE": "1", "OTHER": "2"}
    stored = game_profiles.get_profile("g1", path=service._game_profiles_path())
    assert stored["env"] == {"SAFE": "1", "OTHER": "2"}


def test_apply_happy_path_normalizes_platform_case(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _patch_fetch_one(monkeypatch, _remote_profile(platform="PC"))
    _patch_download(monkeypatch, {"ok": True})
    data = asyncio.run(service.apply_shared_game_profile("g1", "p1"))
    assert data["platform"] == "pc"


def test_apply_rejects_missing_remote_profile(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _patch_fetch_one(monkeypatch, None)
    with pytest.raises(ValueError, match="不存在"):
        asyncio.run(service.apply_shared_game_profile("g1", "p1"))


def test_apply_rejects_game_mismatch(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _patch_fetch_one(monkeypatch, _remote_profile(game_id="g2"))
    with pytest.raises(ValueError, match="游戏不匹配"):
        asyncio.run(service.apply_shared_game_profile("g1", "p1"))


def test_apply_rejects_platform_mismatch(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="gba")])
    _patch_fetch_one(monkeypatch, _remote_profile(platform="pc"))
    with pytest.raises(ValueError, match="平台不匹配"):
        asyncio.run(service.apply_shared_game_profile("g1", "p1"))


def test_apply_rejects_emulator_mismatch(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="gba")])
    _patch_fetch_one(monkeypatch, _remote_profile(platform="gba", emulator="retroarch"))
    with pytest.raises(ValueError, match="模拟器"):
        asyncio.run(service.apply_shared_game_profile("g1", "p1"))


def test_apply_accepts_emulator_when_both_nonempty_equal(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="gba")])
    _patch_fetch_one(
        monkeypatch,
        _remote_profile(platform="gba", emulator="mgba"),
    )
    _patch_download(monkeypatch, {"ok": True})
    data = asyncio.run(service.apply_shared_game_profile("g1", "p1"))
    assert data["emulator"] == "mgba"


def test_apply_requires_ids(service):
    with pytest.raises(ValueError, match="game_id"):
        asyncio.run(service.apply_shared_game_profile("", "p1"))
    with pytest.raises(ValueError, match="profile_id"):
        asyncio.run(service.apply_shared_game_profile("g1", ""))


def test_apply_download_failure_is_best_effort(service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _patch_fetch_one(monkeypatch, _remote_profile())
    _patch_download(monkeypatch, RuntimeError("count failed"))
    data = asyncio.run(service.apply_shared_game_profile("g1", "p1"))
    assert data["shared_profile_id"] == "p1"
    assert data["launch_args"] == "--windowed"


# ---------------------------------------------------------------------------
# TianyiService：举报
# ---------------------------------------------------------------------------


def test_report_shared_profile_success_and_failure(service, monkeypatch):
    captured: dict = {}
    _patch_report(
        monkeypatch,
        {"ok": True, "message": "举报成功", "duplicate": True},
        captured,
    )
    data = asyncio.run(service.report_shared_profile("p1", "  广告   "))

    assert data == {
        "profile_id": "p1",
        "reported": True,
        "message": "举报成功",
        "duplicate": True,
        "source": "server",
        "offline": False,
    }
    assert captured["profile_id"] == "p1"
    assert captured["reason"] == "广告"
    assert captured["base_url"] == SERVER_BASE
    assert captured["device_id"]

    _patch_report(monkeypatch, None)
    with pytest.raises(ValueError, match="举报失败"):
        asyncio.run(service.report_shared_profile("p1"))

    _patch_report(monkeypatch, community_client.CommunityBannedError())
    with pytest.raises(ValueError, match="限制发言"):
        asyncio.run(service.report_shared_profile("p1"))


# ---------------------------------------------------------------------------
# main.py callable
# ---------------------------------------------------------------------------


def test_callable_signatures():
    assert list(inspect.signature(main.Plugin.share_tianyi_game_profile).parameters) == [
        "self",
        "payload",
        "game_id",
        "include_env",
        "env_keys",
        "notes",
    ]
    assert list(inspect.signature(main.Plugin.list_tianyi_shared_profiles).parameters) == [
        "self",
        "payload",
        "game_id",
        "platform",
    ]
    assert list(inspect.signature(main.Plugin.apply_tianyi_shared_profile).parameters) == [
        "self",
        "payload",
        "game_id",
        "profile_id",
        "env_keys",
    ]
    assert list(inspect.signature(main.Plugin.report_tianyi_shared_profile).parameters) == [
        "self",
        "payload",
        "profile_id",
        "reason",
    ]


def test_share_callable_payload_and_error(plugin, service, monkeypatch):
    _seed_profile(service, "g1", launch_args="--a", env={"A": "1"})
    captured: dict = {}
    _patch_share(monkeypatch, SHARE_OK, captured)

    response = asyncio.run(
        plugin.share_tianyi_game_profile(
            payload={
                "game_id": "g1",
                "include_env": True,
                "env_keys": ["A"],
                "notes": "callable 备注",
            }
        )
    )
    assert response["status"] == "success"
    assert set(response["data"]) == {
        "id",
        "status",
        "message",
        "game_id",
        "shared_env_keys",
        "author",
    }
    assert response["data"]["shared_env_keys"] == ["A"]
    assert captured["profile"]["env"] == {"A": "1"}
    assert captured["profile"]["notes"] == "callable 备注"

    error = asyncio.run(plugin.share_tianyi_game_profile(payload={}))
    assert error["status"] == "error"
    assert error["data"] == {}
    assert "game_id" in error["message"]


def test_list_callable_offline_is_success(plugin, monkeypatch):
    _patch_fetch_game(monkeypatch, None)
    # 服务不可用时 callable 外层仍是 success，前端展示离线空列表
    async def _no_context():
        return None

    monkeypatch.setattr(plugin.tianyi_service, "_community_request_context", _no_context)
    response = asyncio.run(plugin.list_tianyi_shared_profiles(payload={"game_id": "g1"}))
    assert response["status"] == "success"
    assert response["data"]["offline"] is True
    assert response["data"]["items"] == []


def test_list_callable_success_payload_overrides(plugin, service, monkeypatch):
    captured: dict = {}
    _patch_fetch_game(monkeypatch, {"ok": True, "items": [], "total": 0}, captured)
    response = asyncio.run(
        plugin.list_tianyi_shared_profiles(payload={"game_id": "g1", "platform": "GBA"})
    )
    assert response["status"] == "success"
    assert set(response["data"]) == {"items", "total", "source", "offline"}
    assert response["data"]["offline"] is False
    assert captured["platform"] == "gba"


def test_apply_callable_payload(plugin, service, monkeypatch):
    service.catalog = _FakeCatalog([_entry("g1", platform="pc")])
    _patch_fetch_one(monkeypatch, _remote_profile(env={"SAFE": "1"}))
    download_captured: dict = {}
    _patch_download(monkeypatch, {"ok": True}, download_captured)

    response = asyncio.run(
        plugin.apply_tianyi_shared_profile(
            payload={"game_id": "g1", "profile_id": "p1", "env_keys": ["SAFE"]}
        )
    )
    assert response["status"] == "success"
    data = response["data"]
    assert data["shared_profile_id"] == "p1"
    assert data["source"] == "server"
    assert data["env"] == {"SAFE": "1"}
    assert download_captured["profile_id"] == "p1"

    error = asyncio.run(plugin.apply_tianyi_shared_profile(payload={"game_id": "g1"}))
    assert error["status"] == "error"
    assert "profile_id" in error["message"]


def test_report_callable_shape_and_error(plugin, monkeypatch):
    _patch_report(monkeypatch, {"ok": True, "message": "举报成功"})
    response = asyncio.run(
        plugin.report_tianyi_shared_profile(payload={"profile_id": "p1", "reason": "广告"})
    )
    assert response["status"] == "success"
    assert response["data"]["profile_id"] == "p1"
    assert response["data"]["reported"] is True

    _patch_report(monkeypatch, None)
    error = asyncio.run(plugin.report_tianyi_shared_profile(profile_id="p1"))
    assert error["status"] == "error"
    assert error["data"] == {}
