"""Mod 高级功能后端接线集成测试。

覆盖（全部离线、tmp_path、monkeypatch，不联网、不触碰真实 Decky/Steam/用户目录）：

- 5 个新 callable：存在性 / 协程 / 参数签名 / payload 解析 / ``{status,message,data}``
  外壳 / service 未初始化时的错误外壳；
- 压缩包全格式：zip / tar.gz 真实安装；7z/rar 用 fake runner 验证安全检查 + 解压安装；
  无 7z 时返回可读错误（提示安装 7-Zip 或改用 zip/文件夹）；路径穿越等错误不崩；
  临时解压目录成功/失败都会清理；
- 元数据：安装前 mod_metadata.read_metadata、name/version 为空时用高置信度元数据
  填充、元数据 0600 原子写入 ``<mods_root>/<game_id>/metadata/<mod_id>.json``
  （绝不写游戏目录）、list_game_mods 合并 author/description/dependencies/
  loader/kind/confidence/warnings、损坏元数据文件被安全跳过；
- 依赖：get_game_mod_dependencies 返回 ``{ok,missing,mismatched,cycles,order,
  warnings}``；缺失依赖 / 循环依赖 / 版本拓扑顺序 / 禁用 Mod 只作 available；
  依赖问题只进 warnings 不阻断安装；
- 加载器：detect_loader 候选/已安装/推荐/mod_dir；install_game_mod_loader
  支持目录与 zip、loader_kind 别名（bepinex → beplinex）、未知加载器报可读错误；
- 游戏更新：安装时 read_game_state + record_state 记录基准；伪造 Steam
  appmanifest 后修改 buildid，check_game_mod_game_updates 报告 updated /
  previous / current / changed_fields / message；appid 优先取安装记录；
- 打开目录：复用 _launch_external，先创建 ``<mods_root>/<game_id>/mods``，
  返回 ``{path}``；非法 game_id 不崩。
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import main
import mod_archive
import mod_game_state
import mod_metadata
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
    """记录 callable 调用的 service 方法与参数。"""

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


def _write(path, data) -> Path:
    """写文件（自动建父目录），返回 Path。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(str(data), encoding="utf-8")
    return target


def _real(path) -> str:
    return os.path.realpath(str(path))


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


def _make_zip(path, entries) -> Path:
    """生成普通 zip；entries = {arcname: str|bytes}。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return target


def _make_tar_gz(path, entries) -> Path:
    """生成 tar.gz；entries = {arcname: str|bytes}。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w:gz") as archive:
        for name, data in entries.items():
            payload = data.encode("utf-8") if isinstance(data, str) else data
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(payload))
    return target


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
        "UniqueID": unique_id or f"Test.{name}",
        "EntryDll": "Demo.dll",
    }
    if dependencies:
        payload["Dependencies"] = dependencies
    return json.dumps(payload)


def _mod_source(
    tmp_path,
    folder: str,
    *,
    name: str,
    unique_id: str,
    version: str = "1.0.0",
    dependencies=None,
    author: str = "Test Author",
    extra_files=None,
) -> Path:
    """构造一个带 SMAPI manifest 的 Mod 源目录。"""
    root = Path(tmp_path) / folder
    _write(
        root / "manifest.json",
        _smapimanifest(
            name,
            version=version,
            unique_id=unique_id,
            author=author,
            dependencies=dependencies,
        ),
    )
    _write(root / "data.txt", f"from-{folder}")
    for relative, data in (extra_files or {}).items():
        _write(root / relative, data)
    return root


def _acf_text(
    appid: str = "413150",
    *,
    installdir: str = "Demo Game",
    buildid: str = "111",
    last_updated: int = 1700000000,
) -> str:
    return (
        '"AppState"\n'
        "{\n"
        f'\t"appid"\t\t"{appid}"\n'
        f'\t"installdir"\t\t"{installdir}"\n'
        f'\t"buildid"\t\t"{buildid}"\n'
        f'\t"LastUpdated"\t\t"{last_updated}"\n'
        '\t"SizeOnDisk"\t\t"1000"\n'
        "}\n"
    )


# ---------------------------------------------------------------------------
# fake 7z runner
# ---------------------------------------------------------------------------


def _slt_listing(entries) -> str:
    """构造 7z l -slt 列表输出（entries = {相对路径: bytes}）。"""
    lines = [
        "7-Zip 23.01 (x64) : Copyright (c) 1999-2023 Igor Pavlov : 2023-06-20",
        "",
        "Listing archive: fake.7z",
        "",
        "--",
        "Path = fake.7z",
        "Type = 7z",
        "Physical Size = 4096",
        "Headers Size = 256",
        "",
        "----------",
    ]
    for name, data in entries.items():
        size = len(data.encode("utf-8")) if isinstance(data, str) else len(data)
        lines.extend(
            [
                "Path = " + str(name).replace("\\", "/"),
                "Size = %d" % size,
                "Attributes = A",
                "Folder = -",
                "",
            ]
        )
    return "\n".join(lines) + "\n"


def _fake_7z_runner(entries, calls=None):
    """fake 7z：``l`` 返回列表；``x`` 把 entries 写进 cwd。"""

    def _runner(argv, cwd):
        if calls is not None:
            calls.append((list(argv), cwd))
        action = str(argv[1]) if len(argv) > 1 else ""
        if action == "l":
            return subprocess.CompletedProcess(
                argv, 0, stdout=_slt_listing(entries).encode("utf-8"), stderr=b""
            )
        for relative, data in entries.items():
            payload = data.encode("utf-8") if isinstance(data, str) else data
            target = Path(cwd) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    return _runner


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态/下载目录都落在 tmp_path。"""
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
    """临时游戏根目录，带一个原版游戏文件。"""
    root = tmp_path / "Game"
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "data.txt", "vanilla")
    return root


@pytest.fixture()
def installed(service, game_root):
    """已安装游戏记录（安装目录真实存在）。"""
    _add_installed(service, game_root)
    return game_root


@pytest.fixture()
def steam_game(tmp_path):
    """伪造 Steam 库：steamapps/common/Demo Game + appmanifest。"""
    steam_root = tmp_path / "Steam"
    game_root = steam_root / "steamapps" / "common" / "Demo Game"
    game_root.mkdir(parents=True, exist_ok=True)
    _write(game_root / "data.txt", "vanilla")
    _write(steam_root / "steamapps" / "appmanifest_413150.acf", _acf_text())
    return steam_root, game_root


def _install_mod(service_or_plugin, game_id: str, source: Path, **overrides):
    """通过 callable 安装 Mod 并返回 data（断言成功）。"""
    payload = {"game_id": game_id, "source_path": str(source)}
    payload.update(overrides)
    func = getattr(service_or_plugin, "install_tianyi_game_mod", None)
    if func is not None:
        response = asyncio.run(func(payload=payload))
        assert response["status"] == "success", response
        return response["data"]
    return asyncio.run(service_or_plugin.install_game_mod(game_id, str(source), **overrides))


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名 / 外壳
# ---------------------------------------------------------------------------

_ADVANCED_CALLABLES = {
    "get_tianyi_game_mod_loader": ["self", "payload", "game_id"],
    "install_tianyi_game_mod_loader": [
        "self",
        "payload",
        "game_id",
        "loader_kind",
        "source_path",
    ],
    "get_tianyi_game_mod_dependencies": ["self", "payload", "game_id"],
    "check_tianyi_game_mod_game_updates": ["self", "payload", "game_id"],
    "open_tianyi_game_mod_folder": ["self", "payload", "game_id"],
}

_ADVANCED_SERVICE_METHODS = {
    "get_tianyi_game_mod_loader": "get_game_mod_loader",
    "install_tianyi_game_mod_loader": "install_game_mod_loader",
    "get_tianyi_game_mod_dependencies": "get_game_mod_dependencies",
    "check_tianyi_game_mod_game_updates": "check_game_mod_game_updates",
    "open_tianyi_game_mod_folder": "open_game_mod_folder",
}

_ADVANCED_PAYLOADS = {
    "get_tianyi_game_mod_loader": {"game_id": "game-1"},
    "install_tianyi_game_mod_loader": {
        "game_id": "game-1",
        "loader_kind": "bepinex",
        "source_path": "/tmp/loader-pack",
    },
    "get_tianyi_game_mod_dependencies": {"game_id": "game-1"},
    "check_tianyi_game_mod_game_updates": {"game_id": "game-1"},
    "open_tianyi_game_mod_folder": {"game_id": "game-1"},
}


def test_advanced_callables_exist_as_coroutines():
    for name in _ADVANCED_CALLABLES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_advanced_callable_signatures_and_defaults():
    for name, expected in _ADVANCED_CALLABLES.items():
        assert list(inspect.signature(getattr(main.Plugin, name)).parameters) == expected, name
    loader_params = inspect.signature(main.Plugin.install_tianyi_game_mod_loader).parameters
    assert loader_params["payload"].default is None
    assert loader_params["game_id"].default == ""
    assert loader_params["loader_kind"].default == ""
    assert loader_params["source_path"].default == ""


def _forwarded_game_id(args, kwargs):
    """callable 既可能把 game_id 作为位置参数，也可能作为关键字参数。"""
    if "game_id" in kwargs:
        return kwargs["game_id"]
    return args[0] if args else None


def test_advanced_callables_forward_payload_keep_outer_shape():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    for callable_name, payload in _ADVANCED_PAYLOADS.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        method_name, args, kwargs = recorder.calls[-1]
        assert method_name == _ADVANCED_SERVICE_METHODS[callable_name]
        assert _forwarded_game_id(args, kwargs) == "game-1"
    # 安装加载器额外转发 loader_kind / source_path。
    loader_calls = [
        call for call in recorder.calls if call[0] == "install_game_mod_loader"
    ]
    assert len(loader_calls) == 1
    _method, _args, loader_kwargs = loader_calls[0]
    assert loader_kwargs["loader_kind"] == "bepinex"
    assert loader_kwargs["source_path"] == "/tmp/loader-pack"


def test_advanced_callable_string_payload_fallback():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    for callable_name in _ADVANCED_CALLABLES:
        asyncio.run(getattr(instance, callable_name)(payload="game-9"))
        _method, args, kwargs = recorder.calls[-1]
        assert _forwarded_game_id(args, kwargs) == "game-9", callable_name


def test_advanced_callables_error_outer_shape():
    instance = main.Plugin()
    instance.tianyi_service = _FailingService("模块爆炸")
    for callable_name in _ADVANCED_CALLABLES:
        response = asyncio.run(getattr(instance, callable_name)(payload={"game_id": "g"}))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "error", callable_name
        assert response["message"] == "模块爆炸", callable_name
        assert response["data"] == {}, callable_name


def test_advanced_callables_require_service():
    instance = main.Plugin()
    for callable_name in _ADVANCED_CALLABLES:
        response = asyncio.run(getattr(instance, callable_name)(payload={"game_id": "g"}))
        assert response["status"] == "error"
        assert "天翼服务未初始化" in response["message"]


def test_advanced_callables_empty_payload_do_not_crash():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder
    for callable_name in _ADVANCED_CALLABLES:
        response = asyncio.run(getattr(instance, callable_name)(payload={}))
        assert set(response) == {"status", "message", "data"}, callable_name


# ---------------------------------------------------------------------------
# 2) 压缩包全格式安装 + 元数据
# ---------------------------------------------------------------------------


def test_install_zip_writes_metadata_and_returns_dependencies(plugin, installed, game_root, tmp_path):
    archive = _make_zip(
        tmp_path / "Advanced.zip",
        {
            "manifest.json": _smapimanifest(
                "Advanced Demo", version="2.3.4", unique_id="Test.Advanced"
            ),
            "data.txt": "zipped-advanced",
        },
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    # 旧字段保持
    assert data["game_root"] == _real(game_root)
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "zipped-advanced"
    # 新增字段：metadata / metadata_file / dependencies / warnings
    assert data["metadata"]["name"] == "Advanced Demo"
    assert data["metadata"]["version"] == "2.3.4"
    assert data["metadata"]["unique_id"] == "Test.Advanced"
    assert data["dependencies"]["ok"] is True
    assert isinstance(data["warnings"], list)

    metadata_file = Path(data["metadata_file"])
    assert metadata_file.is_file()
    assert metadata_file.name == f"{data['mod']['id']}.json"
    assert metadata_file.parent.name == "metadata"
    assert metadata_file.parent.parent.name == "game-1"
    # 文件 0600、JSON 可解析
    assert stat.S_IMODE(metadata_file.stat().st_mode) == 0o600
    stored = json.loads(metadata_file.read_text(encoding="utf-8"))
    assert stored["game_id"] == "game-1"
    assert stored["mod_id"] == data["mod"]["id"]
    assert stored["author"] == "Test Author"
    # 元数据只写 Mod 管理器目录，绝不写游戏目录
    assert not (game_root / "metadata").exists()
    assert str(metadata_file).startswith(_real(Path(plugin.tianyi_service._mods_root())))
    # 安装结果 JSON-safe
    json.dumps(response, ensure_ascii=False)


def test_install_zip_metadata_fills_empty_name_and_version(plugin, installed, game_root, tmp_path):
    archive = _make_zip(
        tmp_path / "Fill.zip",
        {
            "manifest.json": _smapimanifest(
                "Filled Mod", version="9.8.7", unique_id="Test.Filled"
            ),
            "data.txt": "filled",
        },
    )
    data = _install_mod(plugin, "game-1", archive)
    assert data["mod"]["name"] == "Filled Mod"
    assert data["mod"]["version"] == "9.8.7"


def test_install_directory_name_fills_empty_name_and_version(plugin, installed, tmp_path):
    """用户直接选的目录名有含义：没有 manifest 时用目录名/版本兜底。"""
    source = tmp_path / "CoolMod-1.2.3"
    _write(source / "data.txt", "dir-named-mod")
    data = _install_mod(plugin, "game-1", source)
    assert data["mod"]["name"] == "CoolMod"
    assert data["mod"]["version"] == "1.2.3"


def test_install_explicit_name_and_version_override_metadata(plugin, installed, tmp_path):
    archive = _make_zip(
        tmp_path / "Override.zip",
        {
            "manifest.json": _smapimanifest(
                "Metadata Name", version="1.1.1", unique_id="Test.Override"
            ),
            "data.txt": "override",
        },
    )
    data = _install_mod(plugin, "game-1", archive, name="Custom Name", version="3.0")
    assert data["mod"]["name"] == "Custom Name"
    assert data["mod"]["version"] == "3.0"


def test_install_tar_gz_source(plugin, installed, game_root, tmp_path):
    archive = _make_tar_gz(
        tmp_path / "TarMod.tar.gz",
        {
            "manifest.json": _smapimanifest(
                "Tar Mod", version="0.5.0", unique_id="Test.Tar"
            ),
            "data.txt": "tar-installed",
        },
    )
    data = _install_mod(plugin, "game-1", archive)
    assert data["metadata"]["name"] == "Tar Mod"
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "tar-installed"
    assert data["dependencies"]["ok"] is True


@pytest.mark.parametrize("file_name", ["Fake.7z", "Fake.rar"])
def test_install_7z_rar_with_fake_runner(
    plugin, installed, game_root, tmp_path, monkeypatch, file_name
):
    magic = b"7z\xbc\xaf\x27\x1c" if file_name.endswith(".7z") else b"Rar!\x1a\x07\x00"
    archive = _write(tmp_path / file_name, magic + b"fake")
    entries = {
        "SampleMod/manifest.json": _smapimanifest(
            "Seven Zip Mod", version="1.2.3", unique_id="Test.7z"
        ),
        "SampleMod/data.txt": "7z-installed",
    }
    calls = []
    runner = _fake_7z_runner(entries, calls=calls)
    monkeypatch.setattr(plugin.tianyi_service, "_mod_archive_runner", lambda: runner)

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["metadata"]["name"] == "Seven Zip Mod"
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "7z-installed"
    # l（inspect）+ x（extract）都走了 fake runner
    actions = [call[0][1] for call in calls if len(call[0]) > 1]
    assert "l" in actions and "x" in actions
    json.dumps(response, ensure_ascii=False)


@pytest.mark.parametrize("file_name", ["NoTool.7z", "NoTool.rar"])
def test_install_7z_rar_without_tool_returns_readable_error(
    service, plugin, installed, tmp_path, monkeypatch, file_name
):
    magic = b"7z\xbc\xaf\x27\x1c" if file_name.endswith(".7z") else b"Rar!\x1a\x07\x00"
    archive = _write(tmp_path / file_name, magic + b"fake")
    # 模拟系统与插件内置 7z 都不可用
    monkeypatch.setattr(service, "_mod_archive_runner", lambda: None)
    monkeypatch.setattr(mod_archive, "_find_seven_zip", lambda: "")

    with pytest.raises(ValueError) as excinfo:
        asyncio.run(service.install_game_mod("game-1", str(archive)))
    message = str(excinfo.value)
    assert message
    assert "7z" in message.lower() or "7-Zip" in message
    assert "请解压为 zip 或选择文件夹" in message

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "error"
    assert response["data"] == {}
    assert response["message"]


def test_install_archive_path_traversal_error_is_readable(plugin, installed, tmp_path):
    archive = _make_zip(tmp_path / "evil.zip", {"../evil.txt": "pwn"})
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "error"
    assert "越界" in response["message"] or "穿越" in response["message"]
    assert response["data"] == {}


def test_install_archive_temp_dirs_cleaned(plugin, installed, tmp_path, monkeypatch):
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(svc_module.tempfile, "mkdtemp", recording_mkdtemp)

    good = _make_zip(tmp_path / "ok.zip", {"data.txt": "ok"})
    assert _install_mod(plugin, "game-1", good)
    assert created, "应创建过临时解压目录"
    assert all(not os.path.exists(path) for path in created)

    created.clear()
    bad = _make_zip(tmp_path / "bad2.zip", {"../escape.txt": "x"})
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(bad)}
        )
    )
    assert response["status"] == "error"
    assert created, "失败路径也应创建过临时目录"
    assert all(not os.path.exists(path) for path in created)


def test_install_directory_source_keeps_user_directory(plugin, installed, tmp_path):
    source = _mod_source(tmp_path, "PlainDir", name="Plain Dir", unique_id="Test.Plain")
    data = _install_mod(plugin, "game-1", source)
    assert data["metadata"]["name"] == "Plain Dir"
    assert Path(source).is_dir()  # 用户目录绝不被清理


# ---------------------------------------------------------------------------
# 3) list_game_mods 元数据合并
# ---------------------------------------------------------------------------


def test_list_game_mods_merges_metadata(plugin, installed, tmp_path):
    source = _mod_source(
        tmp_path,
        "ListMod",
        name="List Mod",
        unique_id="Test.List",
        dependencies=[{"UniqueID": "Test.Absent", "IsRequired": False}],
        author="Some Author",
    )
    installed_data = _install_mod(plugin, "game-1", source)
    mod_id = installed_data["mod"]["id"]

    response = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert response["status"] == "success", response
    items = {item["id"]: item for item in response["data"]["items"]}
    item = items[mod_id]
    assert item["author"] == "Some Author"
    assert item["description"] == "A test mod"
    assert item["loader"] == "smapi"
    assert item["kind"] == "code-mod"
    assert item["confidence"] == 0.95
    assert isinstance(item["warnings"], list)
    assert item["dependencies"] == [
        {"id": "Test.Absent", "version": "", "required": False}
    ]


def test_list_game_mods_recovers_corrupt_metadata_from_files_dir(plugin, installed, tmp_path):
    """损坏的 sidecar 视为缺失：从 mods/<id>/files 惰性重读并回写修复。"""
    source = _mod_source(tmp_path, "CorruptMod", name="Corrupt Mod", unique_id="Test.Corrupt")
    data = _install_mod(plugin, "game-1", source)
    mod_id = data["mod"]["id"]
    metadata_file = Path(data["metadata_file"])
    metadata_file.write_text("{not-valid-json", encoding="utf-8")

    response = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert response["status"] == "success", response
    item = {item["id"]: item for item in response["data"]["items"]}[mod_id]
    # files/ 里保留了源目录的 manifest.json，惰性重读后可恢复元数据。
    assert item["author"] == "Test Author"
    assert item["name"] == "Corrupt Mod"
    # best-effort 回写 sidecar：损坏文件被修复成合法 JSON。
    repaired = json.loads(metadata_file.read_text(encoding="utf-8"))
    assert repaired["mod_id"] == mod_id
    assert repaired["unique_id"] == "Test.Corrupt"
    assert stat.S_IMODE(metadata_file.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# 4) 依赖校验（缺失 / 循环 / 顺序 / 禁用）
# ---------------------------------------------------------------------------


def _install_dependency_pair(
    plugin, tmp_path, *, a_deps=None, b_deps=None
):
    """安装 unique_id 为 Test.A / Test.B 的两个 Mod，返回安装结果。"""
    source_a = _mod_source(
        tmp_path, "DepA", name="Dep A", unique_id="Test.A", dependencies=a_deps
    )
    source_b = _mod_source(
        tmp_path, "DepB", name="Dep B", unique_id="Test.B", dependencies=b_deps
    )
    data_a = _install_mod(plugin, "game-1", source_a)
    data_b = _install_mod(plugin, "game-1", source_b)
    return data_a, data_b


def test_install_reports_missing_dependencies_without_blocking(plugin, installed, tmp_path):
    source = _mod_source(
        tmp_path,
        "MissingDep",
        name="Missing Dep",
        unique_id="Test.MissingDep",
        dependencies=[
            {"UniqueID": "Test.NotInstalled", "MinimumVersion": "1.0.0", "IsRequired": True}
        ],
    )
    data = _install_mod(plugin, "game-1", source)
    dependencies = data["dependencies"]
    assert dependencies["ok"] is False
    assert {item["id"] for item in dependencies["missing"]} == {"Test.NotInstalled"}
    assert dependencies["warnings"]
    assert data["warnings"]
    # 安装本身成功（warnings 不阻断）
    assert (Path(installed) / "data.txt").read_text(encoding="utf-8") == "from-MissingDep"


def test_get_game_mod_dependencies_missing(plugin, installed, tmp_path):
    _install_dependency_pair(
        plugin,
        tmp_path,
        a_deps=None,
        b_deps=[
            {"UniqueID": "Test.Unknown", "MinimumVersion": "2.0.0", "IsRequired": True}
        ],
    )
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    for key in ("ok", "missing", "mismatched", "cycles", "order", "warnings"):
        assert key in data
    assert data["ok"] is False
    assert {item["id"] for item in data["missing"]} == {"Test.Unknown"}
    assert data["cycles"] == []
    assert data["message"]


def test_get_game_mod_dependencies_cycle(plugin, installed, tmp_path):
    _install_dependency_pair(
        plugin,
        tmp_path,
        a_deps=[{"UniqueID": "Test.B", "IsRequired": True}],
        b_deps=[{"UniqueID": "Test.A", "IsRequired": True}],
    )
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["ok"] is False
    assert data["cycles"]
    cycle = data["cycles"][0]
    assert "Test.A" in cycle and "Test.B" in cycle
    assert cycle[0] == cycle[-1]  # 闭合路径


def test_get_game_mod_dependencies_order_and_ok(plugin, installed, tmp_path):
    _install_dependency_pair(
        plugin,
        tmp_path,
        a_deps=None,
        b_deps=[{"UniqueID": "Test.A", "MinimumVersion": "1.0.0", "IsRequired": True}],
    )
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    data = response["data"]
    assert data["ok"] is True
    order = data["order"]
    assert order.index("Test.A") < order.index("Test.B")
    assert set(data["enabled_mod_ids"]) == {"Test.A", "Test.B"}


def test_get_game_mod_dependencies_version_mismatch(plugin, installed, tmp_path):
    source_a = _mod_source(tmp_path, "VerA", name="Ver A", unique_id="Test.VerA", version="1.0.0")
    source_b = _mod_source(
        tmp_path,
        "VerB",
        name="Ver B",
        unique_id="Test.VerB",
        dependencies=[{"UniqueID": "Test.VerA", "MinimumVersion": "9.0.0", "IsRequired": True}],
    )
    _install_mod(plugin, "game-1", source_a)
    _install_mod(plugin, "game-1", source_b)
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    data = response["data"]
    assert data["ok"] is False
    assert data["mismatched"]
    entry = data["mismatched"][0]
    assert entry["id"] == "Test.VerA"
    assert entry["actual"] == "1.0.0"


def test_get_game_mod_dependencies_disabled_mod_is_available(plugin, installed, tmp_path):
    data_a, _data_b = _install_dependency_pair(
        plugin,
        tmp_path,
        a_deps=None,
        b_deps=[{"UniqueID": "Test.A", "IsRequired": True}],
    )
    mod_a_id = data_a["mod"]["id"]
    disabled = asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": mod_a_id, "enabled": False}
        )
    )
    assert disabled["status"] == "success", disabled

    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    data = response["data"]
    assert data["enabled_mod_ids"] == ["Test.B"]
    assert "Test.A" in data["disabled_mod_ids"]
    assert data["ok"] is True  # 已安装（禁用）的 A 仍可作为 available 满足依赖


def test_get_game_mod_dependencies_requires_installed_game(plugin):
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "missing-game"})
    )
    assert response["status"] == "error"
    assert "游戏未安装" in response["message"]


def test_get_game_mod_dependencies_all_ok_without_mods(plugin, installed):
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success"
    assert response["data"]["ok"] is True
    assert response["data"]["order"] == []


# ---------------------------------------------------------------------------
# 5) 加载器检测 / 安装
# ---------------------------------------------------------------------------


def _make_unity_game(game_root: Path) -> None:
    _write(game_root / "UnityPlayer.dll", b"MZ")
    _write(game_root / "Demo_Data" / "Managed" / "Assembly-CSharp.dll", b"MZ")


def _loader_source(tmp_path) -> Path:
    root = tmp_path / "BepInExPack"
    _write(root / "BepInEx" / "core" / "BepInEx.dll", b"MZfake")
    _write(root / "BepInEx" / "version.txt", "5.4.23.2")
    return root


def test_get_game_mod_loader_detects_unity(plugin, installed, game_root):
    _make_unity_game(game_root)
    response = asyncio.run(
        plugin.get_tianyi_game_mod_loader(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["unity"] is True
    assert data["recommended"] == "beplinex"
    assert "beplinex" in [candidate["kind"] for candidate in data["candidates"]]
    assert data["mod_dir"].endswith(os.path.join("BepInEx", "plugins"))
    assert data["installed"] == []
    assert data["game_root"] == _real(game_root)
    assert data["message"]


def test_install_game_mod_loader_from_directory_alias(plugin, installed, game_root, tmp_path):
    source = _loader_source(tmp_path)
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "bepinex",  # 别名：核心模块规范化为 beplinex
                "source_path": str(source),
            }
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["kind"] == "beplinex"
    assert data["installed"] is True
    assert data["version"] == "5.4.23.2"
    assert (game_root / "BepInEx" / "core" / "BepInEx.dll").is_file()
    assert (game_root / "BepInEx" / "plugins").is_dir()
    assert data["game_root"] == _real(game_root)
    assert data["game_id"] == "game-1"


def test_get_game_mod_loader_after_install(plugin, installed, game_root, tmp_path):
    asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "source_path": str(_loader_source(tmp_path)),
            }
        )
    )
    data = asyncio.run(
        plugin.get_tianyi_game_mod_loader(payload={"game_id": "game-1"})
    )["data"]
    assert "beplinex" in data["installed"]
    candidate = {item["kind"]: item for item in data["candidates"]}["beplinex"]
    assert candidate["installed"] is True
    assert candidate["version"] == "5.4.23.2"


def test_install_game_mod_loader_from_zip(plugin, installed, game_root, tmp_path):
    archive = _make_zip(
        tmp_path / "bepinex.zip",
        {
            "BepInEx/core/BepInEx.dll": b"MZfake",
            "BepInEx/version.txt": "5.4.23.2",
            "doorstop_config.ini": "[General]",
        },
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "source_path": str(archive),
            }
        )
    )
    assert response["status"] == "success", response
    assert (game_root / "BepInEx" / "core" / "BepInEx.dll").is_file()
    assert (game_root / "doorstop_config.ini").is_file()


def test_install_game_mod_loader_from_zip_single_top_dir(plugin, installed, game_root, tmp_path):
    """zip 只有一个顶层目录（如只打包 BepInEx 文件夹）时回退到解压根目录重试。"""
    archive = _make_zip(
        tmp_path / "bepinex-only.zip",
        {
            "BepInEx/core/BepInEx.dll": b"MZfake",
            "BepInEx/version.txt": "5.4.23.2",
        },
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "source_path": str(archive),
            }
        )
    )
    assert response["status"] == "success", response
    assert (game_root / "BepInEx" / "core" / "BepInEx.dll").is_file()


def test_install_game_mod_loader_invalid_kind_is_readable(plugin, installed, game_root, tmp_path):
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "not-a-loader",
                "source_path": str(_loader_source(tmp_path)),
            }
        )
    )
    assert response["status"] == "error"
    assert "未知的 Mod 加载器" in response["message"]
    assert not (game_root / "BepInEx").exists()


def test_install_game_mod_loader_missing_source(plugin, installed, tmp_path):
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={
                "game_id": "game-1",
                "loader_kind": "beplinex",
                "source_path": str(tmp_path / "missing-loader"),
            }
        )
    )
    assert response["status"] == "error"
    assert "加载器来源不存在" in response["message"]


def test_install_game_mod_loader_requires_kind(plugin, installed, tmp_path):
    response = asyncio.run(
        plugin.install_tianyi_game_mod_loader(
            payload={"game_id": "game-1", "source_path": str(_loader_source(tmp_path))}
        )
    )
    assert response["status"] == "error"
    assert "loader_kind 不能为空" in response["message"]


# ---------------------------------------------------------------------------
# 6) 游戏更新检测
# ---------------------------------------------------------------------------


def test_install_records_game_version_and_detects_update(
    service, plugin, steam_game, tmp_path, monkeypatch
):
    steam_root, game_root = steam_game
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(service, game_root, game_id="413150")
    source = _mod_source(tmp_path, "UpdateMod", name="Update Mod", unique_id="Test.Update")

    install_response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "413150", "source_path": str(source)}
        )
    )
    assert install_response["status"] == "success", install_response
    install_data = install_response["data"]
    # 数字 game_id + 真实 appmanifest：确认后作为 AppID 来源。
    assert install_data["appid"] == "413150"
    assert install_data["appid_source"] == "game_id"

    state_root = service._game_mod_state_root()
    recorded = mod_game_state.load_state(state_root, "413150")
    assert recorded is not None
    assert recorded["buildid"] == "111"
    assert "build=111" in recorded["version_key"]
    assert Path(state_root, "game_state.json").is_file()
    # 记录只写 Mod 管理器目录，不写游戏目录
    assert not (game_root / "game_state").exists()

    first = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "413150"})
    )
    assert first["status"] == "success", first
    first_data = first["data"]
    assert first_data["updated"] is False
    assert first_data["previous"]["version_key"] == recorded["version_key"]
    assert first_data["current"]["version_key"] == recorded["version_key"]
    assert first_data["changed_fields"] == []
    assert "未变化" in first_data["message"] or "未" in first_data["message"]
    assert first_data["appid_source"] == "game_id"

    # 游戏更新：buildid / LastUpdated 变化
    _write(steam_root / "steamapps" / "appmanifest_413150.acf", _acf_text(buildid="222", last_updated=1700000200))
    second = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "413150"})
    )
    assert second["status"] == "success", second
    second_data = second["data"]
    assert second_data["updated"] is True
    assert second_data["previous"]["buildid"] == "111"
    assert second_data["current"]["buildid"] == "222"
    assert "buildid" in second_data["changed_fields"]
    assert "version_key" in second_data["changed_fields"]
    assert "更新" in second_data["message"]
    assert second_data["appid"] == "413150"


def test_check_game_updates_without_previous_record(
    service, plugin, steam_game, monkeypatch
):
    steam_root, game_root = steam_game
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(service, game_root, game_id="413150")
    response = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "413150"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["updated"] is False
    assert data["previous"] is None
    assert data["current"]["version_key"]
    assert "尚未记录" in data["message"]
    assert data["appid"] == "413150"
    assert data["appid_source"] == "game_id"


def test_check_game_updates_uses_installed_record_steam_app_id(
    service, plugin, steam_game, tmp_path, monkeypatch
):
    steam_root, game_root = steam_game
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(service, game_root, game_id="game-1", steam_app_id=413150)
    source = _mod_source(tmp_path, "AppIdMod", name="AppID Mod", unique_id="Test.AppId")
    install_data = _install_mod(plugin, "game-1", source)
    assert install_data["appid"] == "413150"
    assert install_data["appid_source"] == "record"

    response = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["appid"] == "413150"
    assert data["appid_source"] == "record"
    assert data["previous"] is not None
    assert "build=111" in data["previous"]["version_key"]


def test_check_game_updates_unknown_version_message(plugin, installed, tmp_path):
    """没有 Steam 版本信息时记录为空快照，检测只提示未知、不误报更新。"""
    source = _mod_source(
        tmp_path, "NoSteamMod", name="No Steam Mod", unique_id="Test.NoSteam"
    )
    _install_mod(plugin, "game-1", source)
    response = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["updated"] is False
    assert data["previous"] is not None
    assert "未知" in data["message"]
    assert data["appid"] == ""
    assert data["appid_source"] == "unknown"


def test_check_game_updates_requires_installed_game(plugin):
    response = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": "missing"})
    )
    assert response["status"] == "error"
    assert "游戏未安装" in response["message"]


# ---------------------------------------------------------------------------
# 7) 打开 Mod 目录
# ---------------------------------------------------------------------------


def test_open_game_mod_folder_creates_and_opens(plugin, service, monkeypatch):
    opened = []
    monkeypatch.setattr(mod_install_flow, "_launch_external", lambda path: opened.append(path))
    response = asyncio.run(
        plugin.open_tianyi_game_mod_folder(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    data = response["data"]
    expected = os.path.join(service._mods_root(), "game-1", "mods")
    assert data["path"] == expected
    assert data["opened"] is True
    assert os.path.isdir(expected)
    assert opened == [expected]


def test_open_game_mod_folder_existing_directory(plugin, service, monkeypatch):
    folder = Path(service._mods_root()) / "game-1" / "mods"
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod_install_flow, "_launch_external", lambda path: None)
    response = asyncio.run(
        plugin.open_tianyi_game_mod_folder(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success"
    assert Path(response["data"]["path"]).is_dir()


def test_open_game_mod_folder_rejects_bad_game_id(plugin, monkeypatch):
    monkeypatch.setattr(mod_install_flow, "_launch_external", lambda path: None)
    for bad in ("", "  ", "../evil", "a/b", "C:\\evil"):
        response = asyncio.run(
            plugin.open_tianyi_game_mod_folder(payload={"game_id": bad})
        )
        assert response["status"] == "error", bad
        assert response["message"]


def test_open_game_mod_folder_file_occupied(plugin, service, monkeypatch):
    monkeypatch.setattr(mod_install_flow, "_launch_external", lambda path: None)
    target = Path(service._mods_root()) / "game-1" / "mods"
    target.parent.mkdir(parents=True, exist_ok=True)
    _write(target, "not-a-directory")
    response = asyncio.run(
        plugin.open_tianyi_game_mod_folder(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "Mod 目录被文件占用" in response["message"]


# ---------------------------------------------------------------------------
# 8) 核心模块异常 / 边界：不崩溃、外壳完整
# ---------------------------------------------------------------------------


def test_dependency_core_error_is_readable(plugin, installed, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("依赖内核爆炸")

    monkeypatch.setattr(mod_metadata, "validate_dependencies", boom, raising=False)
    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "校验 Mod 依赖失败：依赖内核爆炸" in response["message"]


def test_install_dependency_check_failure_does_not_block(plugin, installed, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("依赖内核爆炸")

    monkeypatch.setattr(mod_metadata, "validate_dependencies", boom, raising=False)
    source = _mod_source(tmp_path, "DepBoom", name="Dep Boom", unique_id="Test.DepBoom")
    data = _install_mod(plugin, "game-1", source)
    assert data["mod"]["name"] == "Dep Boom"
    assert data["dependencies"]["ok"] is True
    assert any("依赖分析失败" in warning for warning in data["dependencies"]["warnings"])


def test_installed_game_required_by_new_methods(plugin):
    for callable_name, payload in (
        ("get_tianyi_game_mod_loader", {"game_id": "missing"}),
        ("install_tianyi_game_mod_loader", {"game_id": "missing", "loader_kind": "beplinex", "source_path": "/x"}),
        ("get_tianyi_game_mod_dependencies", {"game_id": "missing"}),
        ("check_tianyi_game_mod_game_updates", {"game_id": "missing"}),
    ):
        response = asyncio.run(getattr(plugin, callable_name)(payload=payload))
        assert response["status"] == "error", callable_name
        assert "游戏未安装" in response["message"], callable_name
        assert response["data"] == {}, callable_name


def test_install_empty_source_argument_is_readable(plugin, installed):
    response = asyncio.run(
        plugin.install_tianyi_game_mod(payload={"game_id": "game-1", "source_path": ""})
    )
    assert response["status"] == "error"
    assert "请选择 Mod 文件夹" in response["message"]


def test_install_missing_source_is_readable(plugin, installed, tmp_path):
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(tmp_path / "nope")}
        )
    )
    assert response["status"] == "error"
    assert "Mod 来源不存在" in response["message"]


def test_install_metadata_module_missing_is_readable(service, installed, tmp_path, monkeypatch):
    """元数据核心模块不可用时安装应报可读错误（不抛出裸 ImportError）。"""
    source = _mod_source(
        tmp_path, "MetaBroken", name="Meta Broken", unique_id="Test.MetaBroken"
    )

    def broken(cls):
        raise ValueError("Mod 元数据核心模块不可用")

    monkeypatch.setattr(
        svc_module.TianyiService, "_mod_metadata_module", classmethod(broken)
    )
    with pytest.raises(ValueError, match="Mod 元数据核心模块不可用"):
        asyncio.run(service.install_game_mod("game-1", str(source)))


# ---------------------------------------------------------------------------
# 8) P2-1 真实 Steam AppID：快捷方式 AppID / 数字 game_id 不误用
# ---------------------------------------------------------------------------


def _check_updates(plugin, game_id: str = "game-1"):
    response = asyncio.run(
        plugin.check_tianyi_game_mod_game_updates(payload={"game_id": game_id})
    )
    assert response["status"] == "success", response
    return response["data"]


def test_game_appid_ignores_shortcut_appid_without_manifest(
    service, plugin, steam_game, tmp_path, monkeypatch
):
    """Steam 快捷方式 AppID（本机库里没有对应 appmanifest）不能当真实 AppID。"""
    steam_root, game_root = steam_game
    # 临时库里只有 413150 的真实 appmanifest，没有快捷方式 AppID 的。
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(
        service, game_root, game_id="shortcut-game", steam_app_id=2147483000
    )

    source = _mod_source(
        tmp_path, "ShortcutMod", name="Shortcut Mod", unique_id="Test.Shortcut"
    )
    data = _install_mod(plugin, "shortcut-game", source)
    assert data["appid"] == ""
    assert data["appid_source"] == "unknown"

    updates = _check_updates(plugin, game_id="shortcut-game")
    assert updates["updated"] is False
    assert updates["appid"] == ""
    assert updates["appid_source"] == "unknown"
    assert updates["source"] == "unknown"
    assert "未知" in updates["message"]


def test_game_appid_ignores_numeric_game_id_without_manifest(
    service, plugin, game_root, tmp_path, monkeypatch
):
    """任意数字 game_id 只有在真实 appmanifest 存在时才算 Steam AppID。"""
    _add_installed(service, game_root, game_id="413150")
    monkeypatch.setattr(mod_game_state, "find_steam_libraries", lambda *a, **k: [])
    source = _mod_source(
        tmp_path, "NumericMod", name="Numeric Mod", unique_id="Test.Numeric"
    )
    data = _install_mod(plugin, "413150", source)
    assert data["appid"] == ""
    assert data["appid_source"] == "unknown"
    updates = _check_updates(plugin, game_id="413150")
    assert updates["updated"] is False
    assert updates["appid_source"] == "unknown"


def test_game_appid_prefers_catalog_entry_over_record(
    service, plugin, steam_game, tmp_path, monkeypatch
):
    """catalog 的 steam_appid 是真实 AppID，优先于安装记录里的 appid。"""
    steam_root, game_root = steam_game
    _write(steam_root / "steamapps" / "appmanifest_730.acf", _acf_text(appid="730"))
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(service, game_root, game_id="game-1", steam_app_id=999999)
    monkeypatch.setattr(
        service,
        "_catalog_entry_for_game",
        lambda game_id: SimpleNamespace(steam_appid=730),
    )
    source = _mod_source(
        tmp_path, "CatalogMod", name="Catalog Mod", unique_id="Test.Catalog"
    )
    data = _install_mod(plugin, "game-1", source)
    assert data["appid"] == "730"
    assert data["appid_source"] == "catalog"

    updates = _check_updates(plugin)
    assert updates["appid"] == "730"
    assert updates["appid_source"] == "catalog"
    assert updates["previous"] is not None
    assert "build=111" in updates["previous"]["version_key"]


def test_game_appid_source_field_for_loader(plugin, installed, monkeypatch):
    monkeypatch.setattr(mod_game_state, "find_steam_libraries", lambda *a, **k: [])
    response = asyncio.run(
        plugin.get_tianyi_game_mod_loader(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    assert response["data"]["appid"] == ""
    assert response["data"]["appid_source"] == "unknown"


def test_check_updates_reads_appmanifest_via_steam_libraries(
    service, plugin, steam_game, tmp_path, monkeypatch
):
    """安装目录不在 steamapps/common 下时，也必须用真实库列表读到 appmanifest。"""
    steam_root, _steam_game_root = steam_game
    outside_root = tmp_path / "Elsewhere" / "Game"
    outside_root.mkdir(parents=True, exist_ok=True)
    _write(outside_root / "data.txt", "vanilla")
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    _add_installed(service, outside_root, game_id="game-1", steam_app_id=413150)

    source = _mod_source(
        tmp_path, "LibraryMod", name="Library Mod", unique_id="Test.Library"
    )
    data = _install_mod(plugin, "game-1", source)
    assert data["appid"] == "413150"
    assert data["appid_source"] == "record"

    updates = _check_updates(plugin)
    assert updates["appid"] == "413150"
    assert updates["appid_source"] == "record"
    assert updates["previous"] is not None
    assert "build=111" in updates["previous"]["version_key"]
    assert updates["current"]["buildid"] == "111"
    assert updates["updated"] is False


# ---------------------------------------------------------------------------
# 9) P2-3 压缩包名作为最低优先级名称候选（不能把 source 当名字）
# ---------------------------------------------------------------------------


def test_flat_zip_without_metadata_uses_archive_stem_name(
    plugin, installed, game_root, tmp_path
):
    """无 manifest / README 的扁平 zip：name 用压缩包 stem，而不是临时目录 source。"""
    archive = _make_zip(tmp_path / "CoolMod-1.2.zip", {"data.txt": "flat-mod"})
    data = _install_mod(plugin, "game-1", archive)
    assert data["mod"]["name"] == "CoolMod-1.2"
    assert data["mod"]["name"] != "source"
    assert data["mod"]["version"] == ""
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "flat-mod"

    response = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert response["status"] == "success", response
    assert response["data"]["items"][0]["name"] == "CoolMod-1.2"


def test_single_top_dir_zip_keeps_inner_folder_name(plugin, installed, tmp_path):
    """压缩包自带唯一顶层目录时仍用目录名（压缩包 stem 只做最低优先级兜底）。"""
    archive = _make_zip(
        tmp_path / "Package.zip", {"InnerMod-2.0/data.txt": "nested-mod"}
    )
    data = _install_mod(plugin, "game-1", archive)
    assert data["mod"]["name"] == "InnerMod-2.0"


def test_tar_archive_stem_name_fallback(plugin, installed, tmp_path):
    archive = _make_tar_gz(tmp_path / "TarCool-0.9.tar.gz", {"data.txt": "tar-flat"})
    data = _install_mod(plugin, "game-1", archive)
    assert data["mod"]["name"] == "TarCool-0.9"


# ---------------------------------------------------------------------------
# 10) P2-4 旧 Mod 无 metadata sidecar：从 files/ 惰性读取 + 依赖图去重
# ---------------------------------------------------------------------------


def test_dependencies_read_files_dir_when_sidecar_missing(plugin, installed, tmp_path):
    """删除 sidecar（模拟旧版安装）后，依赖仍能从 files/ 里的 manifest 恢复。"""
    data_a = _install_mod(
        plugin,
        "game-1",
        _mod_source(tmp_path, "LegacyA", name="Legacy A", unique_id="Test.A"),
    )
    data_b = _install_mod(
        plugin,
        "game-1",
        _mod_source(
            tmp_path,
            "LegacyB",
            name="Legacy B",
            unique_id="Test.B",
            dependencies=[{"UniqueID": "Test.A", "MinimumVersion": "1.0.0", "IsRequired": True}],
        ),
    )
    mod_id_a = data_a["mod"]["id"]
    mod_id_b = data_b["mod"]["id"]
    metadata_dir = Path(data_a["metadata_file"]).parent
    for data in (data_a, data_b):
        Path(data["metadata_file"]).unlink()

    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    result = response["data"]
    assert result["ok"] is True, result
    assert result["missing"] == []
    mods = {mod["id"]: mod for mod in result["mods"]}
    assert mods["Test.A"]["mod_id"] == mod_id_a
    assert mods["Test.B"]["mod_id"] == mod_id_b
    dependencies = mods["Test.B"]["dependencies"]
    assert len(dependencies) == 1
    assert dependencies[0]["id"] == "Test.A"
    assert dependencies[0]["required"] is True
    assert dependencies[0]["version"]
    # best-effort 回写 sidecar：两个缺失的 sidecar 都被原子修复（0600）。
    for mod_id in (mod_id_a, mod_id_b):
        sidecar = metadata_dir / f"{mod_id}.json"
        assert sidecar.is_file()
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
        assert json.loads(sidecar.read_text(encoding="utf-8"))["mod_id"] == mod_id

    # list_game_mods 走同一套惰性读取：元数据字段（依赖 / 作者）也要合并进列表。
    listed = asyncio.run(
        plugin.list_tianyi_game_mods(payload={"game_id": "game-1"})
    )
    assert listed["status"] == "success", listed
    items = {item["id"]: item for item in listed["data"]["items"]}
    assert items[mod_id_a]["author"] == "Test Author"
    assert items[mod_id_b]["dependencies"] == [
        {"id": "Test.A", "version": "1.0.0", "required": True}
    ]


def test_dependency_graph_dedupes_same_unique_id_prefers_enabled(
    service, plugin, installed, tmp_path
):
    """同一 unique_id 的启用/禁用副本去重时保留启用节点。"""
    data_a = _install_mod(
        plugin,
        "game-1",
        _mod_source(tmp_path, "DupA", name="Dup A", unique_id="Test.Dup"),
    )
    data_b = _install_mod(
        plugin,
        "game-1",
        _mod_source(tmp_path, "DupB", name="Dup B", unique_id="Test.Dup"),
    )
    mod_id_a = data_a["mod"]["id"]
    mod_id_b = data_b["mod"]["id"]
    assert mod_id_a != mod_id_b
    disable = asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": mod_id_a, "enabled": False}
        )
    )
    assert disable["status"] == "success", disable

    response = asyncio.run(
        plugin.get_tianyi_game_mod_dependencies(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    result = response["data"]
    nodes = [mod for mod in result["mods"] if mod["id"] == "Test.Dup"]
    assert len(nodes) == 1
    assert nodes[0]["mod_id"] == mod_id_b
    assert nodes[0]["enabled"] is True
    assert result["enabled_mod_ids"] == ["Test.Dup"]
    assert result["disabled_mod_ids"] == []


# ---------------------------------------------------------------------------
# 11) P3 卸载 Mod 时删除 metadata sidecar
# ---------------------------------------------------------------------------


def test_uninstall_game_mod_removes_metadata_sidecar(plugin, installed, tmp_path):
    data = _install_mod(
        plugin,
        "game-1",
        _mod_source(tmp_path, "UninstallMe", name="Uninstall Me", unique_id="Test.Uninstall"),
    )
    mod_id = data["mod"]["id"]
    sidecar = Path(data["metadata_file"])
    assert sidecar.is_file()

    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod(
            payload={"game_id": "game-1", "mod_id": mod_id}
        )
    )
    assert response["status"] == "success", response
    assert response["data"]["metadata_removed"] is True
    assert not sidecar.exists()
    assert not sidecar.parent.exists() or not any(sidecar.parent.iterdir())


def test_uninstall_missing_mod_keeps_other_sidecars(plugin, installed, tmp_path):
    data = _install_mod(
        plugin,
        "game-1",
        _mod_source(tmp_path, "KeepMe", name="Keep Me", unique_id="Test.Keep"),
    )
    sidecar = Path(data["metadata_file"])
    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod(
            payload={"game_id": "game-1", "mod_id": "not-installed"}
        )
    )
    assert response["status"] == "error"
    assert sidecar.is_file()


# ---------------------------------------------------------------------------
# 12) P2-2 插件内置 7z runner 同样带 300 秒超时
# ---------------------------------------------------------------------------


def test_mod_archive_runner_passes_tool_timeout(service, monkeypatch):
    class _SevenZipManager:
        @staticmethod
        def _resolve_binary_path() -> str:
            return "/opt/7zz"

    service.seven_zip = _SevenZipManager()
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(svc_module.subprocess, "run", fake_run)
    runner = service._mod_archive_runner()
    assert runner is not None
    runner(["7z", "l", "-slt", "mod.7z"], None)

    assert calls[0][0][0] == "/opt/7zz"
    assert calls[0][1]["timeout"] == mods_flow.MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS
    assert calls[0][1]["timeout"] == 300
    assert calls[0][1]["check"] is False


def test_mod_game_appid_unbound_only_uses_manifest_confirmed(
    steam_game, monkeypatch
):
    """无绑定调用（旧写法）也只把 appmanifest 确认过的 AppID 当真实 AppID。"""
    steam_root, _game_root = steam_game
    monkeypatch.setattr(
        mod_game_state, "find_steam_libraries", lambda *a, **k: [str(steam_root)]
    )
    plain_record = SimpleNamespace(game_id="game-1", steam_app_id=0)
    record_appid = SimpleNamespace(game_id="game-1", steam_app_id=413150)
    shortcut_record = SimpleNamespace(game_id="shortcut-game", steam_app_id=2147483000)

    # 数字 game_id / record appid 能在临时库找到 appmanifest 才算数。
    assert TianyiService._mod_game_appid(plain_record, "413150") == "413150"
    assert TianyiService._mod_game_appid(record_appid, "game-1") == "413150"
    # 快捷方式 AppID / 未确认的数字 game_id 一律返回空串。
    assert TianyiService._mod_game_appid(shortcut_record, "shortcut-game") == ""
    assert TianyiService._mod_game_appid(plain_record, "888888") == ""
