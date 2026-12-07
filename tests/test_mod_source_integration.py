"""从 URL 安装 Mod 的后端集成测试（全部离线：mock aiohttp / 本地 aiohttp test server）。

覆盖：

- callable ``install_tianyi_game_mod_from_url``：存在性 / 协程 / 参数签名 /
  payload 解析（dict 与字符串 URL）/ ``{status,message,data}`` 外壳 /
  service 未初始化 / service 抛错的错误外壳 / 默认 priority；
- URL 校验：空 URL、非 URL、http、ftp、localhost、私网 IP、userinfo、非 443
  端口、非 .zip、路径穿越段等全部在下载前给可读 ValueError，且不发起任何下载；
- 下载：mock aiohttp 成功下载 zip → mod_archive 解压 → mod_metadata →
  mod_manager install_from_directory → metadata sidecar → 依赖告警；本地
  aiohttp test server 走真实 aiohttp 客户端完成同样的安装链路；
- 安全：下载 URL 仅 https / 拒绝本机私网 / 拒绝 userinfo / 拒绝非 443 端口；
  手动跟随重定向（≤3 跳，逐跳仅 https）；超时 total 300s / sock 60s 配置；
  流式写盘实时 ≤2GB（测试用 monkeypatch 调小上限）；下载临时目录 0700、
  压缩包临时文件 0600；成功/失败都清理临时目录；
- 失败：非 2xx、超时、超大（Content-Length 预检 + 流式累计）、空内容、
  非压缩包内容、网络错误、非 https 重定向、重定向过多、重定向缺 Location
  都是可读 ValueError，且不留下临时目录 / 不产生半安装 Mod；
- Thunderstore：页面 URL（latest）自动推导下载地址、带版本页面 URL、
  下载页 URL；download_url 缺失时服务层兜底构造、缺版本时提示需要版本；
- sidecar / list：``source`` 记录 kind/url/page_url/namespace/name/version/
  community/sha256/downloaded_at，list_game_mods 合并 source 并返回
  依赖 warnings；游戏目录不被写入（只在 <mods_root> 下写元数据）。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

import config
import main
import mod_source
import tianyi_service as svc_module
import mod_install_flow
import mods_flow
from tianyi_service import TianyiInstalledGame, TianyiService


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


class _FakePlugin:
    """只提供 TianyiService 初始化所需的插件属性。"""

    def __init__(self, downloads_dir: Path):
        self.downloads_dir = str(downloads_dir)
        self.server_running = False
        self.server_port = 59273

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


class _RecordingService:
    """记录 callable 调用参数的 service 替身。"""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"message": "ok", "method": name}

        return _invoke


class _FailingService:
    """所有 service 方法都抛 ValueError，用来验证错误外壳。"""

    def __init__(self, message: str = "boom"):
        self.message = message

    def __getattr__(self, name):
        async def _invoke(*args, **kwargs):
            raise ValueError(self.message)

        return _invoke


def _write(path: Path, data) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(str(data), encoding="utf-8")
    return target


def _zip_bytes(entries) -> bytes:
    """生成 zip 字节；entries = {arcname: str|bytes}。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            payload = data.encode("utf-8") if isinstance(data, str) else data
            archive.writestr(name, payload)
    return buffer.getvalue()


def _smapimanifest(
    name: str,
    *,
    version: str = "1.0.0",
    unique_id: str = "",
    author: str = "Test Author",
    description: str = "A test mod",
    dependencies=None,
) -> str:
    payload = {
        "Name": name,
        "Author": author,
        "Version": version,
        "Description": description,
        "UniqueID": unique_id or f"Test.{name.replace(' ', '')}",
        "EntryDll": "Demo.dll",
    }
    if dependencies:
        payload["Dependencies"] = dependencies
    return json.dumps(payload)


def _mod_zip(
    *,
    name: str = "Cool Mod",
    version: str = "2.0.0",
    unique_id: str = "Author.CoolMod",
    dependencies=None,
    folder: str = "CoolMod",
) -> bytes:
    """一个带 SMAPI manifest 的合法 Mod zip。"""
    return _zip_bytes(
        {
            f"{folder}/manifest.json": _smapimanifest(
                name,
                version=version,
                unique_id=unique_id,
                dependencies=dependencies,
            ),
            f"{folder}/data.txt": "hello-mod",
        }
    )


def _add_installed(
    service: TianyiService,
    install_path,
    *,
    game_id: str = "game-1",
    title: str = "Demo Game",
    steam_app_id: int = 0,
) -> TianyiInstalledGame:
    """写入一条已安装记录（install_path 需要真实存在）。"""
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": title,
            "install_path": str(install_path),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
            "steam_app_id": steam_app_id,
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


# ---------------------------------------------------------------------------
# fake aiohttp（离线下载链路，不访问互联网）
# ---------------------------------------------------------------------------


class _FakeContent:
    def __init__(self, chunks=None, *, error=None):
        self._chunks = list(chunks or [])
        self._error = error

    async def iter_chunked(self, size_bytes):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error


class _FakeResponse:
    def __init__(self, *, status=200, headers=None, chunks=None, error=None, reason=""):
        self.status = status
        self.headers = dict(headers or {})
        self.reason = reason
        self.content = _FakeContent(chunks, error=error)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeRequestContext:
    def __init__(self, response: _FakeResponse):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, responses, *, raises=None):
        self._responses = [
            item if isinstance(item, _FakeResponse) else _FakeResponse(**item)
            for item in responses
        ]
        self._raises = raises
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.requests.append((str(url), dict(kwargs)))
        if self._raises is not None:
            raise self._raises
        if not self._responses:
            raise AssertionError("意外的下载请求")
        return _FakeRequestContext(self._responses.pop(0))


@pytest.fixture()
def patch_session(monkeypatch):
    """把 tianyi_service 里用到的 aiohttp.ClientSession 换成 fake。"""

    def _patch(*responses, raises=None):
        session = _FakeSession(list(responses), raises=raises)
        monkeypatch.setattr(
            svc_module.aiohttp, "ClientSession", lambda *args, **kwargs: session
        )
        return session

    return _patch


def _forbid_network(monkeypatch) -> None:
    """非法 URL 测试用：一旦真的发起下载就失败。"""

    def _boom(*args, **kwargs):
        raise AssertionError("非法 URL 不应发起任何网络请求")

    monkeypatch.setattr(svc_module.aiohttp, "ClientSession", _boom)


@pytest.fixture()
def tracked_temp(monkeypatch):
    """记录 tempfile.mkdtemp 创建的所有目录，用于断言成功/失败都清理干净。"""
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def _recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(svc_module.tempfile, "mkdtemp", _recording_mkdtemp)
    return created


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态 / 下载目录都落在 tmp_path。"""
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DEFAULT_CATALOG_CSV_URL", "")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    instance = TianyiService(_FakePlugin(downloads))
    asyncio.run(instance.initialize())
    return instance


@pytest.fixture()
def plugin(service):
    instance = main.Plugin()
    instance.tianyi_service = service
    return instance


@pytest.fixture()
def game_root(tmp_path) -> Path:
    root = tmp_path / "Game"
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "data.txt", "vanilla")
    return root


@pytest.fixture()
def installed(service, game_root):
    _add_installed(service, game_root)
    return game_root


DIRECT_URL = "https://cdn.example.com/mods/CoolMod-1.2.zip"


# ---------------------------------------------------------------------------
# 1) callable 形状 / 外壳 / payload 解析
# ---------------------------------------------------------------------------


def test_callable_exists_is_coroutine_and_signature():
    assert hasattr(main.Plugin, "install_tianyi_game_mod_from_url")
    func = main.Plugin.install_tianyi_game_mod_from_url
    assert inspect.iscoroutinefunction(func)
    params = inspect.signature(func).parameters
    assert list(params)[:5] == ["self", "payload", "game_id", "url", "priority"]
    assert params["url"].default == ""
    assert params["priority"].default == 100


def test_callable_payload_dict_delegates_and_returns_shell(plugin):
    recording = _RecordingService()
    plugin.tianyi_service = recording
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={
                "game_id": "game-9",
                "url": "https://example.com/a.zip",
                "priority": 150,
            }
        )
    )
    assert response["status"] == "success"
    assert response["data"] == {"message": "ok", "method": "install_game_mod_from_url"}
    method, _args, kwargs = recording.calls[0]
    assert method == "install_game_mod_from_url"
    assert kwargs == {
        "game_id": "game-9",
        "url": "https://example.com/a.zip",
        "priority": 150,
    }


def test_callable_string_payload_is_url(plugin):
    recording = _RecordingService()
    plugin.tianyi_service = recording
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            "https://example.com/a.zip", game_id="game-3"
        )
    )
    assert response["status"] == "success"
    _method, _args, kwargs = recording.calls[0]
    assert kwargs["game_id"] == "game-3"
    assert kwargs["url"] == "https://example.com/a.zip"
    assert kwargs["priority"] == 100  # 默认 priority


def test_callable_service_uninitialized_returns_error_shell(plugin):
    plugin.tianyi_service = None
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response == {
        "status": "error",
        "message": "天翼服务未初始化",
        "data": {},
    }


def test_callable_service_error_returns_error_shell(plugin):
    plugin.tianyi_service = _FailingService("下载 Mod 失败：HTTP 500")
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "error"
    assert response["message"] == "下载 Mod 失败：HTTP 500"
    assert response["data"] == {}


def test_callable_uninstalled_game_returns_error_shell(plugin):
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "missing-game", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "error"
    assert "未安装" in response["message"]
    assert response["data"] == {}


# ---------------------------------------------------------------------------
# 2) URL 校验：非法输入在下载前被拒绝（真实 mod_source 参与）
# ---------------------------------------------------------------------------


_INVALID_URL_CASES = [
    ("", ("请提供", "地址")),
    ("   ", ("请提供", "地址")),
    ("not-a-url", ("协议", "https", "链接")),
    ("ftp://example.com/mod.zip", ("协议", "https")),
    ("http://example.com/mod.zip", ("https", "拒绝")),
    ("https://localhost/mod.zip", ("本机", "localhost")),
    ("https://127.0.0.1/mod.zip", ("本机", "私有")),
    ("https://10.1.2.3/mod.zip", ("私有", "本机")),
    ("https://user:pw@example.com/mod.zip", ("用户名", "密码")),
    ("https://example.com:8443/mod.zip", ("端口", "443")),
    ("https://example.com/mod.7z", ("zip", "Thunderstore")),
    ("https://example.com/a.zip/../b.zip", ("路径", "点段", "分隔符")),
]


@pytest.mark.parametrize("url,keywords", _INVALID_URL_CASES)
def test_invalid_urls_rejected_before_download(
    service, installed, monkeypatch, url, keywords
):
    _forbid_network(monkeypatch)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.install_game_mod_from_url("game-1", url))
    message = str(excinfo.value)
    assert message.strip()
    assert "Traceback" not in message
    lowered = message.lower()
    assert any(str(keyword).lower() in lowered for keyword in keywords), message


def test_invalid_url_callable_returns_readable_error(plugin, installed, monkeypatch):
    _forbid_network(monkeypatch)
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": "http://example.com/mod.zip"}
        )
    )
    assert response["status"] == "error"
    assert response["data"] == {}
    assert "https" in response["message"].lower() or "仅支持" in response["message"]


def test_service_parse_delegates_to_mod_source(service, installed, monkeypatch):
    """服务层必须通过 mod_source.parse_source_url 解析，且 allow_hosts=None。"""
    calls = []
    real_parse = mod_source.parse_source_url

    def _spy(url, **kwargs):
        calls.append((url, kwargs))
        return real_parse(url, **kwargs)

    monkeypatch.setattr(mod_source, "parse_source_url", _spy)
    _forbid_network(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(service.install_game_mod_from_url("game-1", "http://x/a.zip"))
    assert calls
    assert calls[0][0] == "http://x/a.zip"
    assert calls[0][1].get("allow_direct") is True
    assert calls[0][1].get("allow_hosts") is None


# ---------------------------------------------------------------------------
# 3) 下载 URL 二次校验 / Thunderstore 下载地址兜底
# ---------------------------------------------------------------------------


def _parsed(**overrides) -> dict:
    base = {
        "ok": True,
        "kind": "direct",
        "normalized": "https://cdn.example.com/a.zip",
        "download_url": "https://cdn.example.com/a.zip",
        "page_url": "",
        "host": "cdn.example.com",
        "filename": "a.zip",
        "namespace": "",
        "name": "",
        "version": "",
        "community": "",
        "warnings": [],
        "error": "",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "download_url,keywords",
    [
        ("", ("地址",)),
        ("http://cdn.example.com/a.zip", ("https",)),
        ("https://localhost/a.zip", ("本机", "私有")),
        ("https://127.0.0.1/a.zip", ("本机", "私有")),
        ("https://cdn.example.com:8443/a.zip", ("端口", "443")),
        ("https://user:pw@cdn.example.com/a.zip", ("用户名", "密码")),
    ],
)
def test_download_url_must_be_https_and_public(
    service, installed, monkeypatch, download_url, keywords
):
    monkeypatch.setattr(
        service, "_parse_mod_source_url", lambda url, **kwargs: _parsed(download_url="")
    )
    monkeypatch.setattr(
        service,
        "_resolve_mod_download_url",
        lambda parsed: download_url,
    )
    _forbid_network(monkeypatch)
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.install_game_mod_from_url("game-1", "https://x/a.zip"))
    message = str(excinfo.value)
    assert any(str(keyword).lower() in message.lower() for keyword in keywords), message


def test_resolve_download_url_constructs_thunderstore(service):
    parsed = _parsed(
        kind="thunderstore",
        normalized="https://thunderstore.io/package/Author/CoolMod/",
        download_url="",
        page_url="https://thunderstore.io/package/Author/CoolMod/",
        host="thunderstore.io",
        namespace="Author",
        name="CoolMod",
        version="1.2.3",
    )
    assert service._resolve_mod_download_url(parsed) == (
        "https://thunderstore.io/package/download/Author/CoolMod/1.2.3/"
    )


def test_resolve_download_url_thunderstore_missing_version_raises(service):
    parsed = _parsed(
        kind="thunderstore",
        download_url="",
        namespace="Author",
        name="CoolMod",
        version="",
    )
    with pytest.raises(ValueError) as excinfo:
        service._resolve_mod_download_url(parsed)
    assert "版本" in str(excinfo.value)


def test_resolve_download_url_direct_missing_raises(service):
    with pytest.raises(ValueError):
        service._resolve_mod_download_url(_parsed(download_url=""))


def test_thunderstore_missing_download_url_is_constructed_before_download(
    plugin, installed, patch_session, monkeypatch
):
    """防御性兜底：parse 返回 thunderstore 但没有 download_url 时服务层构造。"""
    monkeypatch.setattr(
        plugin.tianyi_service,
        "_parse_mod_source_url",
        lambda url, **kwargs: _parsed(
            kind="thunderstore",
            normalized="https://thunderstore.io/package/Author/CoolMod/",
            download_url="",
            page_url="https://thunderstore.io/package/Author/CoolMod/",
            host="thunderstore.io",
            filename="Author-CoolMod-1.2.3.zip",
            namespace="Author",
            name="CoolMod",
            version="1.2.3",
        ),
    )
    payload = _mod_zip()
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": "https://thunderstore.io/package/Author/CoolMod/"}
        )
    )
    assert response["status"] == "success", response
    assert session.requests[0][0] == (
        "https://thunderstore.io/package/download/Author/CoolMod/1.2.3/"
    )
    assert response["data"]["source"]["kind"] == "thunderstore"
    assert response["data"]["source"]["version"] == "1.2.3"


# ---------------------------------------------------------------------------
# 4) 成功链路：mock aiohttp 下载 zip → 安全检查 → 安装 → sidecar / list 合并
# ---------------------------------------------------------------------------


def test_install_from_url_mock_session_success(
    plugin, installed, patch_session, tracked_temp
):
    payload = _mod_zip(
        name="Cool Mod", version="2.0.0", dependencies=["Author.CoreMod"]
    )
    expected_sha = hashlib.sha256(payload).hexdigest()
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload[:97], payload[97:]],
        }
    )

    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL, "priority": 120}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]

    # 只发起一次下载请求，且禁用 aiohttp 自动重定向（服务层自己限制 3 跳）。
    assert len(session.requests) == 1
    requested_url, request_kwargs = session.requests[0]
    assert requested_url == DIRECT_URL
    assert request_kwargs.get("allow_redirects") is False

    # mod / metadata / 依赖 / source / download / message / warning 字段齐全。
    assert data["mod"]["name"] == "Cool Mod"
    assert data["mod"]["version"] == "2.0.0"
    assert data["mod"]["priority"] == 120
    assert data["mod"]["enabled"] is True
    assert data["metadata"]["name"] == "Cool Mod"
    assert data["metadata"]["loader"] == "smapi"
    assert data["metadata"]["dependencies"] == [
        {"id": "Author.CoreMod", "version": "", "required": True}
    ]
    assert data["dependencies"]["ok"] is False
    assert {item["id"] for item in data["dependencies"]["missing"]} == {
        "Author.CoreMod"
    }
    assert data["dependencies"]["warnings"]
    assert data["warnings"]  # 缺失依赖只告警，不阻断安装
    assert data["warning"] == mod_install_flow.MOD_EXECUTABLE_WARNING
    assert data["game_root"] == os.path.realpath(str(installed))
    assert "下载并安装" in data["message"]

    assert data["source"]["kind"] == "direct"
    assert data["source"]["url"] == DIRECT_URL
    assert data["source"]["page_url"] == ""
    assert data["source"]["sha256"] == expected_sha
    assert isinstance(data["source"]["downloaded_at"], int)
    assert data["download"] == {
        "size_bytes": len(payload),
        "sha256": expected_sha,
        "filename": "CoolMod-1.2.zip",
    }

    # metadata sidecar：0600、包含 source 摘要、存放在 <mods_root>/<game_id>/metadata。
    metadata_file = Path(data["metadata_file"])
    assert metadata_file.is_file()
    assert metadata_file.parent == Path(
        plugin.tianyi_service._game_mod_metadata_dir("game-1")
    )
    assert oct(metadata_file.stat().st_mode & 0o777) == "0o600"
    sidecar = json.loads(metadata_file.read_text(encoding="utf-8"))
    assert sidecar["source"] == data["source"]
    assert sidecar["dependencies"] == data["metadata"]["dependencies"]

    # list_game_mods 合并 source。
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert listed["status"] == "success", listed
    items = {item["id"]: item for item in listed["data"]["items"]}
    item = items[data["mod"]["id"]]
    assert item["source"]["kind"] == "direct"
    assert item["source"]["sha256"] == expected_sha
    assert item["source"]["url"] == DIRECT_URL
    assert {
        "kind",
        "url",
        "page_url",
        "namespace",
        "name",
        "version",
        "community",
        "sha256",
        "downloaded_at",
    } <= set(item["source"])

    # 所有临时目录（下载 + 解压）成功后都被清理。
    assert tracked_temp
    assert all(not os.path.exists(path) for path in tracked_temp)


def test_install_from_url_local_aiohttp_server_success(
    plugin, installed, monkeypatch, tracked_temp
):
    """本地 aiohttp test server：真实 aiohttp 客户端 + 流式下载 + 安装全链路。"""
    payload = _mod_zip(name="Local Mod", version="3.1.4")
    expected_sha = hashlib.sha256(payload).hexdigest()
    service = plugin.tianyi_service
    monkeypatch.setattr(mods_flow, "MOD_URL_DOWNLOAD_ALLOW_HTTP", True)

    def _fake_parse(url, **kwargs):
        return _parsed(
            normalized=url,
            download_url=url,
            host="127.0.0.1",
            filename="local-mod.zip",
        )

    monkeypatch.setattr(service, "_parse_mod_source_url", _fake_parse)

    async def _scenario():
        app = web.Application()

        async def _handler(request):
            return web.Response(body=payload, content_type="application/zip")

        app.router.add_get("/mods/local-mod.zip", _handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = runner.addresses[0][1]
            url = f"http://127.0.0.1:{port}/mods/local-mod.zip"
            result = await service.install_game_mod_from_url("game-1", url)
            return url, result
        finally:
            await runner.cleanup()

    url, result = asyncio.run(_scenario())
    assert result["mod"]["name"] == "Local Mod"
    assert result["mod"]["version"] == "3.1.4"
    assert result["source"]["url"] == url
    assert result["download"]["size_bytes"] == len(payload)
    assert result["download"]["sha256"] == expected_sha
    assert tracked_temp
    assert all(not os.path.exists(path) for path in tracked_temp)


def test_install_from_url_uses_filename_and_metadata_name_fallback(
    plugin, installed, patch_session
):
    """直链没有 Thunderstore 名称：用 manifest 名称 / 压缩包名兜底，不用临时目录名。"""
    payload = _zip_bytes(
        {
            "ModRoot/manifest.json": _smapimanifest("Manifest Name", version="1.1.1"),
            "ModRoot/data.txt": "x",
        }
    )
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/octet-stream"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={
                "game_id": "game-1",
                "url": "https://cdn.example.com/some-dir/Fancy-Pack.zip",
            }
        )
    )
    assert response["status"] == "success", response
    assert response["data"]["mod"]["name"] == "Manifest Name"
    assert response["data"]["download"]["filename"] == "Fancy-Pack.zip"


def test_install_from_url_without_metadata_uses_filename_stem(
    plugin, installed, patch_session
):
    payload = _zip_bytes({"data.txt": "plain files, no manifest"})
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={
                "game_id": "game-1",
                "url": "https://cdn.example.com/Plain-Pack-1.0.zip",
            }
        )
    )
    assert response["status"] == "success", response
    assert response["data"]["mod"]["name"] == "Plain-Pack-1.0"


# ---------------------------------------------------------------------------
# 5) Thunderstore 页面 URL 推导（真实 mod_source + mock 下载）
# ---------------------------------------------------------------------------


def test_install_from_thunderstore_latest_page_url(
    plugin, installed, patch_session
):
    page_url = "https://thunderstore.io/c/riskofrain2/p/Author/CoolMod/"
    payload = _mod_zip(name="CoolMod", version="2.0.0")
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": page_url}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert session.requests[0][0] == (
        "https://thunderstore.io/package/download/Author/CoolMod/latest/"
    )
    assert data["source"]["kind"] == "thunderstore"
    assert data["source"]["version"] == "latest"
    assert data["source"]["namespace"] == "Author"
    assert data["source"]["name"] == "CoolMod"
    assert data["source"]["community"] == "riskofrain2"
    assert data["source"]["page_url"] == page_url
    assert data["source"]["url"] == page_url
    # "latest" 是来源占位版本；Mod manifest 版本来自元数据而不是 latest。
    assert data["mod"]["version"] == "2.0.0"
    assert any("latest" in warning for warning in data["warnings"])


def test_install_from_thunderstore_versioned_page_url(
    plugin, installed, patch_session
):
    page_url = "https://thunderstore.io/c/riskofrain2/p/Author/CoolMod/versions/1.2.3/"
    payload = _mod_zip(name="CoolMod", version="1.2.3")
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": page_url}
        )
    )
    assert response["status"] == "success", response
    assert session.requests[0][0] == (
        "https://thunderstore.io/package/download/Author/CoolMod/1.2.3/"
    )
    data = response["data"]
    assert data["source"]["version"] == "1.2.3"
    assert data["source"]["community"] == "riskofrain2"
    assert data["mod"]["version"] == "1.2.3"


def test_install_from_thunderstore_download_page_url(
    plugin, installed, patch_session
):
    download_page = "https://thunderstore.io/package/download/Author/CoolMod/1.2.3/"
    payload = _mod_zip(name="CoolMod", version="1.2.3")
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": download_page}
        )
    )
    assert response["status"] == "success", response
    assert session.requests[0][0] == download_page
    data = response["data"]
    assert data["download"]["filename"] == "Author-CoolMod-1.2.3.zip"
    assert data["source"]["page_url"].startswith(
        "https://thunderstore.io/package/Author/CoolMod/"
    )


# ---------------------------------------------------------------------------
# 6) 下载失败：非 2xx / 超时 / 超大 / 空内容 / 网络错误 / 非法内容
# ---------------------------------------------------------------------------


def _expect_failure_cleans_temp(service, tracked_temp, *, message_keywords=()):
    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.install_game_mod_from_url("game-1", DIRECT_URL))
    message = str(excinfo.value)
    assert message.strip()
    if message_keywords:
        assert any(
            str(keyword).lower() in message.lower() for keyword in message_keywords
        ), message
    assert tracked_temp
    assert all(not os.path.exists(path) for path in tracked_temp)
    # 没有产生半安装 Mod。
    listed = asyncio.run(service.list_game_mods("game-1"))
    assert listed["items"] == []
    return message


def test_download_non_2xx_raises_readable_error(
    service, installed, patch_session, tracked_temp
):
    patch_session({"status": 404, "headers": {}, "reason": "Not Found"})
    message = _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("404",)
    )
    assert "Not Found" in message


def test_download_server_error_raises_readable_error(
    service, installed, patch_session, tracked_temp
):
    patch_session({"status": 503, "headers": {}, "reason": "Service Unavailable"})
    _expect_failure_cleans_temp(service, tracked_temp, message_keywords=("503",))


def test_download_timeout_raises_readable_error(
    service, installed, patch_session, tracked_temp
):
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [b"PK\x03\x04partial"],
            "error": asyncio.TimeoutError(),
        }
    )
    _expect_failure_cleans_temp(service, tracked_temp, message_keywords=("超时",))


def test_download_network_error_raises_readable_error(
    service, installed, patch_session, tracked_temp
):
    patch_session(raises=aiohttp.ClientError("connection reset"))
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("下载 Mod 失败",)
    )


def test_download_disk_error_is_readable(
    service, installed, patch_session, tracked_temp
):
    """磁盘写入失败也转成可读 ValueError，而不是裸 OSError。"""
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [b"PK\x03\x04partial"],
            "error": OSError("No space left on device"),
        }
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("下载 Mod 失败", "保存临时文件")
    )


def test_download_too_large_streaming_raises(
    service, installed, patch_session, tracked_temp, monkeypatch
):
    monkeypatch.setattr(mods_flow, "MOD_URL_MAX_DOWNLOAD_BYTES", 64)
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [b"x" * 40, b"y" * 40],
        }
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("上限",)
    )


def test_download_too_large_content_length_precheck(
    service, installed, patch_session, tracked_temp, monkeypatch
):
    monkeypatch.setattr(mods_flow, "MOD_URL_MAX_DOWNLOAD_BYTES", 64)
    session = patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip", "Content-Length": "4096"},
            "chunks": [],
        }
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("上限",)
    )
    # Content-Length 预检在读取响应体之前就失败：仍算一次请求，但不写盘。
    assert len(session.requests) == 1


def test_download_empty_content_raises(
    service, installed, patch_session, tracked_temp
):
    patch_session(
        {"status": 200, "headers": {"Content-Type": "application/zip"}, "chunks": []}
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("空",)
    )


def test_download_invalid_archive_content_raises(
    service, installed, patch_session, tracked_temp
):
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [b"this is definitely not a zip archive"],
        }
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("压缩包", "无效")
    )


def test_download_wrong_content_type_only_warns(
    plugin, installed, patch_session, tracked_temp
):
    """content-type 非 zip/octet-stream 只告警，不拒绝（以内容为准）。"""
    payload = _mod_zip()
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert any("text/html" in warning for warning in data["warnings"])
    assert all(not os.path.exists(path) for path in tracked_temp)


# ---------------------------------------------------------------------------
# 7) 重定向安全（手动跟随、逐跳仅 https、最多 3 次）
# ---------------------------------------------------------------------------


def test_redirect_is_followed_and_final_url_used(
    plugin, installed, patch_session, tracked_temp
):
    payload = _mod_zip()
    redirected = "https://cdn2.example.com/mods/CoolMod-1.2.zip"
    session = patch_session(
        {"status": 302, "headers": {"Location": redirected}},
        {"status": 200, "headers": {"Content-Type": "application/zip"}, "chunks": [payload]},
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "success", response
    assert [request[0] for request in session.requests] == [DIRECT_URL, redirected]
    assert all(
        request[1].get("allow_redirects") is False for request in session.requests
    )
    assert all(not os.path.exists(path) for path in tracked_temp)


def test_redirect_chain_three_hops_allowed(plugin, installed, patch_session):
    payload = _mod_zip()
    urls = [f"https://cdn{i}.example.com/mod.zip" for i in range(1, 4)]
    session = patch_session(
        {"status": 301, "headers": {"Location": urls[0]}},
        {"status": 302, "headers": {"Location": urls[1]}},
        {"status": 307, "headers": {"Location": urls[2]}},
        {"status": 200, "headers": {"Content-Type": "application/zip"}, "chunks": [payload]},
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "success", response
    assert len(session.requests) == 4


def test_redirect_chain_too_many_raises(service, installed, patch_session, tracked_temp):
    responses = [
        {"status": 302, "headers": {"Location": f"https://cdn{i}.example.com/mod.zip"}}
        for i in range(1, 5)
    ]
    patch_session(*responses)
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("重定向", "上限")
    )


def test_redirect_to_non_https_is_rejected(
    service, installed, patch_session, tracked_temp
):
    patch_session(
        {"status": 302, "headers": {"Location": "http://evil.example.com/mod.zip"}}
    )
    message = _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("https",)
    )
    assert "重定向" in message


def test_redirect_to_localhost_is_rejected(
    service, installed, patch_session, tracked_temp
):
    patch_session(
        {"status": 302, "headers": {"Location": "https://127.0.0.1/mod.zip"}}
    )
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("本机", "私有")
    )


def test_redirect_without_location_raises(
    service, installed, patch_session, tracked_temp
):
    patch_session({"status": 302, "headers": {}})
    _expect_failure_cleans_temp(
        service, tracked_temp, message_keywords=("重定向", "目标地址")
    )


# ---------------------------------------------------------------------------
# 8) 下载临时目录 / 文件权限 + 大小常量（缺陷级断言）
# ---------------------------------------------------------------------------


def test_download_temp_dir_and_file_permissions(service, patch_session):
    payload = b"PK\x03\x04fake-bytes-for-permission-check"
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/octet-stream"},
            "chunks": [payload],
        }
    )
    info = asyncio.run(service._download_mod_archive(DIRECT_URL))
    try:
        assert os.path.isdir(info["temp_dir"])
        assert oct(os.stat(info["temp_dir"]).st_mode & 0o777) == "0o700"
        assert oct(os.stat(info["path"]).st_mode & 0o777) == "0o600"
        assert info["size_bytes"] == len(payload)
        assert info["sha256"] == hashlib.sha256(payload).hexdigest()
        assert info["filename"] == "CoolMod-1.2.zip"
    finally:
        shutil.rmtree(info["temp_dir"], ignore_errors=True)


def test_download_limits_are_sane():
    assert mods_flow.MOD_URL_MAX_DOWNLOAD_BYTES == 2 * 1024 * 1024 * 1024
    assert mods_flow.MOD_URL_DOWNLOAD_TIMEOUT_SECONDS == 300
    assert mods_flow.MOD_URL_DOWNLOAD_SOCK_TIMEOUT_SECONDS == 60
    assert mods_flow.MOD_URL_DOWNLOAD_MAX_REDIRECTS == 3
    assert mods_flow.MOD_URL_MAX_CONCURRENT_DOWNLOADS >= 1


def test_validate_download_url_normalizes_fragment(service):
    url = "https://cdn.example.com/a.zip#frag"
    assert service._validate_mod_download_url(url) == "https://cdn.example.com/a.zip"


# ---------------------------------------------------------------------------
# 9) metadata source 清洗 / list 合并（防御侧）
# ---------------------------------------------------------------------------


def test_sanitize_mod_source_filters_dangerous_fields():
    clean = TianyiService._sanitize_mod_source(
        {
            "kind": "weird",
            "url": "javascript:alert(1)",
            "page_url": "https://thunderstore.io/package/A/B/",
            "namespace": "A",
            "name": "B",
            "version": "1.0.0",
            "community": "",
            "sha256": "NOT-A-SHA",
            "downloaded_at": 1700000000.9,
            "extra": "ignored",
        }
    )
    assert clean["kind"] == "direct"  # 未知 kind 归一为 direct
    assert clean["url"] == ""  # 非 http(s) 来源被清空
    assert clean["page_url"] == "https://thunderstore.io/package/A/B/"
    assert clean["sha256"] == ""  # 非法 sha256 被清空
    assert clean["downloaded_at"] == 1700000000
    assert "extra" not in clean
    # 固定字段齐全（UI 可以直接读取，无需判 undefined）。
    for key in (
        "kind",
        "url",
        "page_url",
        "namespace",
        "name",
        "version",
        "community",
        "sha256",
        "downloaded_at",
    ):
        assert key in clean
    # 空 source dict 不当作来源（避免旧数据出现空 source）。
    assert TianyiService._sanitize_mod_source({}) == {}
    assert TianyiService._sanitize_mod_source("D:/mods/x") == {}


def test_sanitize_mod_metadata_keeps_source_dict_drops_string():
    base = {"name": "X", "source": "D:/mods/x"}
    assert "source" not in TianyiService._sanitize_mod_metadata(base)
    with_source = {
        "name": "X",
        "source": {
            "kind": "thunderstore",
            "url": "https://thunderstore.io/package/A/B/",
            "sha256": "a" * 64,
            "downloaded_at": 1700000000,
        },
    }
    clean = TianyiService._sanitize_mod_metadata(with_source)
    assert clean["source"]["kind"] == "thunderstore"
    assert clean["source"]["sha256"] == "a" * 64


# ---------------------------------------------------------------------------
# 10) 完整性：sidecar 只写在 mods_root 下、source_key 稳定去重
# ---------------------------------------------------------------------------


def test_url_install_metadata_sidecar_lives_outside_game_directory(
    plugin, installed, patch_session
):
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [_mod_zip()],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "success", response
    metadata_file = Path(response["data"]["metadata_file"])
    game_real = os.path.realpath(str(installed))
    metadata_real = os.path.realpath(str(metadata_file))
    # sidecar 绝不写进游戏目录。
    assert os.path.commonpath([game_real, metadata_real]) != game_real
    assert "mod_manager" in metadata_real


def test_mod_source_source_key_is_stable_for_duplicate_detection():
    """同一来源重复安装可用 mod_source.source_key 稳定去重。"""
    first = mod_source.parse_source_url(DIRECT_URL)
    assert first["ok"] is True and first["kind"] == "direct"
    key = mod_source.source_key(DIRECT_URL)
    assert key == "direct:cdn.example.com/mods/CoolMod-1.2.zip"
    # 查询串不影响 direct source_key（签名参数不参与去重），页面/下载页同 key。
    assert mod_source.source_key(DIRECT_URL + "?sig=abc") == key
    download_page = "https://thunderstore.io/package/download/Author/CoolMod/1.2.3/"
    page = "https://thunderstore.io/c/riskofrain2/p/Author/CoolMod/versions/1.2.3/"
    assert mod_source.source_key(download_page) == mod_source.source_key(page)


# ---------------------------------------------------------------------------
# 11) 依赖 / 元数据返回结构
# ---------------------------------------------------------------------------


def test_url_install_returns_dependency_warnings_only(
    plugin, installed, patch_session
):
    payload = _mod_zip(dependencies=["Author.MissingOne", "Author.MissingTwo"])
    patch_session(
        {
            "status": 200,
            "headers": {"Content-Type": "application/zip"},
            "chunks": [payload],
        }
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_from_url(
            payload={"game_id": "game-1", "url": DIRECT_URL}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["dependencies"]["ok"] is False
    assert {item["id"] for item in data["dependencies"]["missing"]} == {
        "Author.MissingOne",
        "Author.MissingTwo",
    }
    for key in ("ok", "missing", "mismatched", "cycles", "order", "warnings"):
        assert key in data["dependencies"]
    # 依赖缺失只告警不阻断：Mod 已安装且启用。
    assert data["mod"]["enabled"] is True
    assert data["warnings"]
