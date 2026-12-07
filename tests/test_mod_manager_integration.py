"""Mod 管理器后端接线集成测试。

覆盖：
- 10 个 callable：存在性 / 协程 / 参数签名 / 安全默认值 / ``{status,message,data}`` 外壳；
- payload 对象优先解析（game_id/source_path/name/version/priority/enabled）与字符串兜底；
- 游戏未安装（无记录 / 记录目录已不存在）时全部 service 方法抛可读 ValueError，
  callable 返回 ``status=error`` + 可读 message；
- Mods 根目录固定为 ``<config.DECKY_SEND_DIR>/mod_manager``；
- zip 安全解压：拒绝 ``..`` 越界、绝对路径、符号链接、超大数量/体积、损坏包、空包；
  7z/rar 明确拒绝并提示「请解压为 zip 或选择文件夹」；解压临时目录无论成功失败都清理；
- 真实 ``py_modules/mod_manager.py``：安装（目录 / zip）→ list → 禁用 → 卸载 → 恢复原版；
- set_priority / uninstall / restore_vanilla / profile 参数与返回值透传；
- 核心模块抛出的异常统一转成可读 ValueError（callable 里 status=error）。

全部使用 ``tmp_path`` + monkeypatch：不联网、不触碰真实 Decky / Steam / 用户目录。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import stat
import tempfile
import zipfile
from pathlib import Path

import pytest

import config
import main
import mod_manager
import tianyi_service as svc_module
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
        self.server_port = 59271

    async def set_download_dir(self, path: str):
        self.downloads_dir = path
        return {"status": "success", "path": path}


class _RecordingService:
    """记录 callable 实际调用的 service 方法与参数（位置/关键字都记录）。"""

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


def _mods_root(tmp_path) -> str:
    """测试环境里的 Mods 根目录（config.DECKY_SEND_DIR 已被 fixture 指向 tmp）。"""
    return os.path.join(str(tmp_path / "state"), "mod_manager")


def _add_installed(
    service: TianyiService,
    install_path,
    *,
    game_id: str = "game-1",
    title: str = "Demo Game",
) -> TianyiInstalledGame:
    """写入一条已安装记录；install_path 不要求已存在（用于未安装场景）。"""
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": title,
            "install_path": str(install_path),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _stub_mod_function(monkeypatch, func_name: str, result=None, error=None):
    """把真实 mod_manager 的某个函数换成记录调用的同步桩。"""
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        if error is not None:
            raise error
        if result is None:
            return {"message": "ok"}
        return dict(result) if isinstance(result, dict) else result

    monkeypatch.setattr(mod_manager, func_name, fake, raising=False)
    return calls


def _make_zip(path, entries) -> Path:
    """生成普通 zip；entries = [(arcname, text), ...]。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return target


def _make_symlink_zip(path, arcname: str = "link", target: str = "../../outside") -> Path:
    """生成带符号链接条目的 zip（external_attr 标记为 S_IFLNK）。"""
    target_path = Path(path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target_path, "w") as archive:
        info = zipfile.ZipInfo(arcname)
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, target)
    return target_path


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """全离线 TianyiService：状态/下载/Mods 目录都落在 tmp_path。"""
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


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名 / 外壳
# ---------------------------------------------------------------------------

_MOD_CALLABLE_SIGNATURES = {
    "list_tianyi_game_mods": ["self", "payload", "game_id"],
    "install_tianyi_game_mod": [
        "self",
        "payload",
        "game_id",
        "source_path",
        "name",
        "version",
        "priority",
    ],
    "set_tianyi_game_mod_enabled": ["self", "payload", "game_id", "mod_id", "enabled"],
    "set_tianyi_game_mod_priority": ["self", "payload", "game_id", "mod_id", "priority"],
    "uninstall_tianyi_game_mod": ["self", "payload", "game_id", "mod_id"],
    "restore_tianyi_game_mods_vanilla": ["self", "payload", "game_id"],
    "list_tianyi_game_mod_profiles": ["self", "payload", "game_id"],
    "create_tianyi_game_mod_profile": ["self", "payload", "game_id", "name"],
    "apply_tianyi_game_mod_profile": ["self", "payload", "game_id", "name"],
    "delete_tianyi_game_mod_profile": ["self", "payload", "game_id", "name"],
}

_MOD_CALLABLE_SERVICE_METHODS = {
    "list_tianyi_game_mods": "list_game_mods",
    "install_tianyi_game_mod": "install_game_mod",
    "set_tianyi_game_mod_enabled": "set_game_mod_enabled",
    "set_tianyi_game_mod_priority": "set_game_mod_priority",
    "uninstall_tianyi_game_mod": "uninstall_game_mod",
    "restore_tianyi_game_mods_vanilla": "restore_vanilla_game_mods",
    "list_tianyi_game_mod_profiles": "list_game_mod_profiles",
    "create_tianyi_game_mod_profile": "create_game_mod_profile",
    "apply_tianyi_game_mod_profile": "apply_game_mod_profile",
    "delete_tianyi_game_mod_profile": "delete_game_mod_profile",
}

_MOD_CALLABLE_PAYLOADS = {
    "list_tianyi_game_mods": {"game_id": "game-1"},
    "install_tianyi_game_mod": {
        "game_id": "game-1",
        "source_path": "/tmp/does-not-matter.zip",
        "name": "Demo",
        "version": "1.2.3",
        "priority": 180,
    },
    "set_tianyi_game_mod_enabled": {"game_id": "game-1", "mod_id": "mod-1", "enabled": False},
    "set_tianyi_game_mod_priority": {"game_id": "game-1", "mod_id": "mod-1", "priority": 150},
    "uninstall_tianyi_game_mod": {"game_id": "game-1", "mod_id": "mod-1"},
    "restore_tianyi_game_mods_vanilla": {"game_id": "game-1"},
    "list_tianyi_game_mod_profiles": {"game_id": "game-1"},
    "create_tianyi_game_mod_profile": {"game_id": "game-1", "name": "profile-1"},
    "apply_tianyi_game_mod_profile": {"game_id": "game-1", "name": "profile-1"},
    "delete_tianyi_game_mod_profile": {"game_id": "game-1", "name": "profile-1"},
}


def test_mod_callables_exist_as_coroutines():
    for name in _MOD_CALLABLE_SIGNATURES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_mod_callable_signatures_and_safe_defaults():
    for name, expected in _MOD_CALLABLE_SIGNATURES.items():
        assert list(inspect.signature(getattr(main.Plugin, name)).parameters) == expected, name

    install_params = inspect.signature(main.Plugin.install_tianyi_game_mod).parameters
    assert install_params["payload"].default is None
    assert install_params["game_id"].default == ""
    assert install_params["source_path"].default == ""
    assert install_params["name"].default == ""
    assert install_params["version"].default == ""
    assert install_params["priority"].default == 100  # 默认优先级 100

    enabled_params = inspect.signature(main.Plugin.set_tianyi_game_mod_enabled).parameters
    assert enabled_params["enabled"].default is True  # 新装 Mod 默认启用
    priority_params = inspect.signature(main.Plugin.set_tianyi_game_mod_priority).parameters
    assert priority_params["priority"].default == 100
    for callable_name in (
        "uninstall_tianyi_game_mod",
        "list_tianyi_game_mods",
        "restore_tianyi_game_mods_vanilla",
        "list_tianyi_game_mod_profiles",
    ):
        assert inspect.signature(getattr(main.Plugin, callable_name)).parameters["payload"].default is None


def test_mod_callables_forward_payload_and_keep_outer_shape():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    for callable_name, payload in _MOD_CALLABLE_PAYLOADS.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        method_name, args, kwargs = recorder.calls[-1]
        assert method_name == _MOD_CALLABLE_SERVICE_METHODS[callable_name]
        assert args or kwargs, callable_name


def test_mod_callables_error_outer_shape():
    instance = main.Plugin()
    instance.tianyi_service = _FailingService("模块爆炸")

    for callable_name, payload in _MOD_CALLABLE_PAYLOADS.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "error", callable_name
        assert response["message"] == "模块爆炸", callable_name
        assert response["data"] == {}, callable_name


def test_mod_callable_payload_parsing_details():
    """payload 字段逐一透传：install 的元数据、enabled 布尔归一化、字符串兜底。"""
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    # install：payload 覆盖位置参数，priority 原样交给 service 校验。
    asyncio.run(
        instance.install_tianyi_game_mod(
            payload={
                "game_id": "game-9",
                "source_path": "/mods/demo",
                "name": "Demo",
                "version": "2.0",
                "priority": "180",
            },
            game_id="ignored",
            source_path="/ignored",
        )
    )
    method_name, _args, kwargs = recorder.calls[-1]
    assert method_name == "install_game_mod"
    assert kwargs == {
        "game_id": "game-9",
        "source_path": "/mods/demo",
        "name": "Demo",
        "version": "2.0",
        "priority": "180",
    }

    # enabled：前端可能传字符串，callable 侧归一化成 bool。
    asyncio.run(
        instance.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-9", "mod_id": "mod-9", "enabled": "false"}
        )
    )
    method_name, _args, kwargs = recorder.calls[-1]
    assert method_name == "set_game_mod_enabled"
    assert kwargs["enabled"] is False
    assert kwargs["game_id"] == "game-9"
    assert kwargs["mod_id"] == "mod-9"

    # 字符串 payload 作为 game_id 兜底。
    asyncio.run(instance.list_tianyi_game_mods(payload="game-9"))
    method_name, args, _kwargs = recorder.calls[-1]
    assert method_name == "list_game_mods"
    assert args == ("game-9",)


# ---------------------------------------------------------------------------
# 2) 游戏未安装 / 安装目录不存在
# ---------------------------------------------------------------------------

_MOD_SERVICE_CALLS = (
    ("list_game_mods", {"game_id": "game-1"}),
    ("install_game_mod", {"game_id": "game-1", "source_path": "/tmp/mod"}),
    ("set_game_mod_enabled", {"game_id": "game-1", "mod_id": "mod-1"}),
    ("set_game_mod_priority", {"game_id": "game-1", "mod_id": "mod-1", "priority": 120}),
    ("uninstall_game_mod", {"game_id": "game-1", "mod_id": "mod-1"}),
    ("restore_vanilla_game_mods", {"game_id": "game-1"}),
    ("list_game_mod_profiles", {"game_id": "game-1"}),
    ("create_game_mod_profile", {"game_id": "game-1", "name": "p1"}),
    ("apply_game_mod_profile", {"game_id": "game-1", "name": "p1"}),
    ("delete_game_mod_profile", {"game_id": "game-1", "name": "p1"}),
)


def test_service_requires_installed_game(service):
    """没有安装记录时，所有 Mod 方法都先给出同一句可读错误。"""
    for method_name, kwargs in _MOD_SERVICE_CALLS:
        with pytest.raises(ValueError, match="游戏未安装或安装目录不存在"):
            asyncio.run(getattr(service, method_name)(**kwargs))


def test_service_rejects_missing_install_directory(service, tmp_path):
    """安装记录还在但目录已被删掉（SD 卡拔掉等）同样视为未安装。"""
    _add_installed(service, tmp_path / "gone")
    for method_name, kwargs in _MOD_SERVICE_CALLS:
        with pytest.raises(ValueError, match="游戏未安装或安装目录不存在"):
            asyncio.run(getattr(service, method_name)(**kwargs))


def test_callable_returns_readable_error_when_game_not_installed(plugin, tmp_path):
    response = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "missing"}))
    assert response["status"] == "error"
    assert response["message"] == "游戏未安装或安装目录不存在"
    assert response["data"] == {}

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "missing", "source_path": str(tmp_path / "mod")}
        )
    )
    assert response["status"] == "error"
    assert "游戏未安装" in response["message"]


def test_service_rejects_empty_game_id(plugin):
    response = asyncio.run(plugin.list_tianyi_game_mods(payload={}))
    assert response["status"] == "error"
    assert response["message"] == "game_id is empty"


def test_mods_root_is_under_decky_send_dir(service, tmp_path):
    assert service._mods_root() == _mods_root(tmp_path)
    assert service._mods_root().endswith(os.path.join("freedeckCY", "mod_manager")) or os.path.isabs(
        service._mods_root()
    )


# ---------------------------------------------------------------------------
# 3) zip 安全解压 / 7z、rar 拒绝
# ---------------------------------------------------------------------------


def test_install_rejects_zip_parent_traversal(installed, service, tmp_path):
    archive = _make_zip(tmp_path / "evil.zip", [("../evil.txt", "pwn")])
    with pytest.raises(ValueError, match="越界路径"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_zip_absolute_path(installed, service, tmp_path):
    archive = _make_zip(tmp_path / "abs.zip", [("/etc/evil.txt", "pwn")])
    with pytest.raises(ValueError, match="越界路径"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_zip_symlink(installed, service, tmp_path):
    archive = _make_symlink_zip(tmp_path / "link.zip")
    with pytest.raises(ValueError, match="符号链接"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_bad_zip(installed, service, tmp_path):
    archive = _write(tmp_path / "bad.zip", b"this is not a zip")
    with pytest.raises(ValueError, match="无效或已损坏"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_empty_zip(installed, service, tmp_path):
    archive = _make_zip(tmp_path / "empty.zip", [])
    with pytest.raises(ValueError, match="压缩包为空"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_too_many_zip_files(installed, service, tmp_path, monkeypatch):
    monkeypatch.setattr(mods_flow, "MOD_ZIP_MAX_FILES", 1)
    archive = _make_zip(tmp_path / "many.zip", [("a.txt", "a"), ("b.txt", "b")])
    with pytest.raises(ValueError, match="文件数超过上限"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_zip_total_size(installed, service, tmp_path, monkeypatch):
    monkeypatch.setattr(mods_flow, "MOD_ZIP_MAX_BYTES", 8)
    archive = _make_zip(tmp_path / "big.zip", [("a.txt", "0123456789")])
    with pytest.raises(ValueError, match="体积超过上限"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


@pytest.mark.parametrize("file_name", ["mod.7z", "mod.rar", "mod.part1.rar", "mod.7z.001"])
def test_install_rejects_7z_and_rar_with_readable_hint(installed, service, tmp_path, file_name):
    archive = _write(tmp_path / file_name, b"compressed")
    with pytest.raises(ValueError, match="请解压为 zip 或选择文件夹"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_callable_7z_error_is_readable(installed, plugin, tmp_path):
    """callable 层同样拿到可读提示（不会变成裸异常/空 message）。"""
    archive = _write(tmp_path / "mod.7z", b"compressed")
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "error"
    assert "请解压为 zip 或选择文件夹" in response["message"]
    assert response["data"] == {}


def test_install_rejects_unknown_file_format(installed, service, tmp_path):
    archive = _write(tmp_path / "mod.tar", b"tar-data")
    with pytest.raises(ValueError, match="请解压为 zip 或选择文件夹"):
        asyncio.run(service.install_game_mod("game-1", str(archive)))


def test_install_rejects_missing_source(installed, service, tmp_path):
    with pytest.raises(ValueError, match="Mod 来源不存在"):
        asyncio.run(service.install_game_mod("game-1", str(tmp_path / "nope")))


def test_install_rejects_empty_source_argument(installed, service):
    with pytest.raises(ValueError, match="请选择 Mod 文件夹或 zip 压缩包"):
        asyncio.run(service.install_game_mod("game-1", ""))


def test_prepare_mod_source_extracts_zip_and_directory(service, tmp_path):
    archive = _make_zip(
        tmp_path / "ok.zip",
        [("data.txt", "modded"), ("docs/readme.md", "hello")],
    )
    source_dir, temp_dir = service._prepare_mod_source(str(archive))
    try:
        assert temp_dir and os.path.isdir(temp_dir)
        assert _real(source_dir).startswith(_real(temp_dir))
        assert (Path(source_dir) / "data.txt").read_text(encoding="utf-8") == "modded"
        assert (Path(source_dir) / "docs" / "readme.md").read_text(encoding="utf-8") == "hello"
    finally:
        if temp_dir:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    mod_dir = tmp_path / "plain-mod"
    _write(mod_dir / "data.txt", "plain")
    source_dir, temp_dir = service._prepare_mod_source(str(mod_dir))
    assert temp_dir == ""  # 目录来源不做临时解压，也绝不清理用户目录
    assert source_dir == _real(mod_dir)


def test_zip_temp_directory_cleaned_after_failed_install(installed, service, tmp_path, monkeypatch):
    """解压失败也要清理临时目录（不能把半个包留在 /tmp）。"""
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(svc_module.tempfile, "mkdtemp", recording_mkdtemp)
    archive = _make_zip(tmp_path / "evil.zip", [("../escape.txt", "x")])

    with pytest.raises(ValueError):
        asyncio.run(service.install_game_mod("game-1", str(archive)))
    assert created, "应创建过临时解压目录"
    assert all(not os.path.exists(path) for path in created)


def test_zip_source_dir_handed_to_core_module_and_cleaned(
    installed, service, plugin, game_root, tmp_path, monkeypatch
):
    """合法 zip：解压结果交给 install_from_directory，调用结束后临时目录删除。"""
    archive = _make_zip(tmp_path / "ok.zip", [("data.txt", "modded"), ("readme.md", "hi")])
    seen = {}

    def fake_install(mods_root, game_id, game_root_arg, source_dir, **kwargs):
        seen["mods_root"] = mods_root
        seen["game_id"] = game_id
        seen["game_root"] = game_root_arg
        seen["source_dir"] = source_dir
        seen["files"] = sorted(os.listdir(source_dir))
        seen["kwargs"] = kwargs
        return {"mod": {"id": "zip-mod"}, "conflicts": [], "message": "已安装"}

    monkeypatch.setattr(mod_manager, "install_from_directory", fake_install)

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )

    assert response["status"] == "success", response
    data = response["data"]
    assert seen["mods_root"] == _mods_root(tmp_path)
    assert seen["game_id"] == "game-1"
    assert seen["game_root"] == _real(game_root)
    assert "data.txt" in seen["files"] and "readme.md" in seen["files"]
    # 无 manifest 的扁平压缩包：用压缩包 stem（ok.zip → ok）兜底名称，
    # 而不是临时解压目录名 "source"。
    assert seen["kwargs"] == {"name": "ok", "version": "", "priority": 100, "enabled": True}
    assert data["mod"] == {"id": "zip-mod"}
    assert data["conflicts"] == []
    assert data["message"] == "已安装"
    assert data["game_root"] == _real(game_root)
    assert "可执行代码" in data["warning"]
    # 安装返回后临时解压目录已清理。
    assert not os.path.exists(seen["source_dir"])


# ---------------------------------------------------------------------------
# 4) 核心模块异常 → 可读 ValueError / callable 错误外壳
# ---------------------------------------------------------------------------


def test_core_module_error_is_wrapped_as_value_error(installed, service, monkeypatch):
    _stub_mod_function(monkeypatch, "list_mods", error=RuntimeError("boom"))
    with pytest.raises(ValueError, match="读取 Mod 列表失败：boom"):
        asyncio.run(service.list_game_mods("game-1"))


def test_core_module_value_error_keeps_readable_message(installed, service, monkeypatch):
    _stub_mod_function(monkeypatch, "set_enabled", error=ValueError("非法 mod_id"))
    with pytest.raises(ValueError, match="非法 mod_id"):
        asyncio.run(service.set_game_mod_enabled("game-1", "bad", True))


def test_missing_core_function_is_readable(installed, service, monkeypatch):
    monkeypatch.setattr(mod_manager, "set_priority", None)
    with pytest.raises(ValueError, match="Mod 管理器接口不可用"):
        asyncio.run(service.set_game_mod_priority("game-1", "mod-1", 120))


def test_callable_surfaces_core_module_error(installed, plugin, monkeypatch):
    _stub_mod_function(monkeypatch, "list_mods", error=RuntimeError("读取失败"))
    response = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert response["status"] == "error"
    assert "读取失败" in response["message"]
    assert response["data"] == {}


# ---------------------------------------------------------------------------
# 5) 参数 / 返回值透传（priority、uninstall、restore、profile）
# ---------------------------------------------------------------------------


def test_install_priority_and_metadata_passthrough(installed, service, plugin, game_root, tmp_path, monkeypatch):
    calls = _stub_mod_function(
        monkeypatch,
        "install_from_directory",
        {"mod": {"id": "m1"}, "conflicts": [{"path": "data.txt"}], "message": "installed"},
    )
    mod_dir = tmp_path / "DemoMod"
    _write(mod_dir / "data.txt", "modded")

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={
                "game_id": "game-1",
                "source_path": str(mod_dir),
                "name": "Demo",
                "version": "2.0",
                "priority": 180,
            }
        )
    )

    assert response["status"] == "success", response
    args, kwargs = calls[0]
    assert args[0] == _mods_root(tmp_path)
    assert args[1] == "game-1"
    assert args[2] == _real(game_root)
    assert args[3] == _real(mod_dir)
    assert kwargs == {"name": "Demo", "version": "2.0", "priority": 180, "enabled": True}
    assert response["data"]["mod"] == {"id": "m1"}
    assert response["data"]["conflicts"] == [{"path": "data.txt"}]


def test_set_enabled_passthrough(installed, service, plugin, game_root, tmp_path, monkeypatch):
    calls = _stub_mod_function(
        monkeypatch,
        "set_enabled",
        {"mod": {"id": "m1", "enabled": False}, "conflicts": [], "message": "已禁用"},
    )
    response = asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": "m1", "enabled": False}
        )
    )
    assert response["status"] == "success", response
    assert response["message"] == "已禁用"
    args, kwargs = calls[0]
    assert args == (_mods_root(tmp_path), "game-1", _real(game_root), "m1", False)
    assert kwargs == {}


def test_set_priority_passthrough_and_int_coercion(installed, service, plugin, game_root, tmp_path, monkeypatch):
    calls = _stub_mod_function(
        monkeypatch,
        "set_priority",
        {"mod": {"id": "m1", "priority": 150}, "conflicts": [], "message": "已更新"},
    )
    response = asyncio.run(
        plugin.set_tianyi_game_mod_priority(
            payload={"game_id": "game-1", "mod_id": "m1", "priority": "150"}
        )
    )
    assert response["status"] == "success", response
    args, _kwargs = calls[0]
    assert args == (_mods_root(tmp_path), "game-1", _real(game_root), "m1", 150)


def test_set_priority_rejects_non_numeric(installed, service):
    with pytest.raises(ValueError, match="priority 必须是整数"):
        asyncio.run(service.set_game_mod_priority("game-1", "m1", "high"))


def test_uninstall_and_restore_passthrough(installed, service, plugin, game_root, tmp_path, monkeypatch):
    uninstall_calls = _stub_mod_function(
        monkeypatch, "uninstall_mod", {"mod": None, "conflicts": [], "message": "已卸载"}
    )
    response = asyncio.run(
        plugin.uninstall_tianyi_game_mod(payload={"game_id": "game-1", "mod_id": "m1"})
    )
    assert response["status"] == "success", response
    args, _kwargs = uninstall_calls[0]
    assert args == (_mods_root(tmp_path), "game-1", _real(game_root), "m1")

    restore_calls = _stub_mod_function(
        monkeypatch, "restore_vanilla", {"restored": ["data.txt"], "message": "已恢复原版"}
    )
    response = asyncio.run(
        plugin.restore_tianyi_game_mods_vanilla(payload={"game_id": "game-1"})
    )
    assert response["status"] == "success", response
    assert response["message"] == "已恢复原版"
    args, _kwargs = restore_calls[0]
    assert args == (_mods_root(tmp_path), "game-1", _real(game_root))


def test_profile_operations_passthrough(installed, service, plugin, game_root, tmp_path, monkeypatch):
    list_calls = _stub_mod_function(
        monkeypatch,
        "list_profiles",
        {"profiles": {"p1": {"mod_ids": []}}, "active_profile": "p1"},
    )
    response = asyncio.run(plugin.list_tianyi_game_mod_profiles(payload={"game_id": "game-1"}))
    assert response["status"] == "success", response
    assert response["data"]["profiles"] == {"p1": {"mod_ids": []}}
    assert response["data"]["active_profile"] == "p1"
    args, _kwargs = list_calls[0]
    assert args == (_mods_root(tmp_path), "game-1")

    create_calls = _stub_mod_function(
        monkeypatch, "create_profile", {"profile": {"name": "p1"}, "message": "已创建"}
    )
    response = asyncio.run(
        plugin.create_tianyi_game_mod_profile(payload={"game_id": "game-1", "name": "p1"})
    )
    assert response["status"] == "success", response
    assert response["message"] == "已创建"
    args, _kwargs = create_calls[0]
    assert args == (_mods_root(tmp_path), "game-1", "p1")

    apply_calls = _stub_mod_function(
        monkeypatch, "apply_profile", {"applied": ["m1"], "conflicts": [], "message": "已应用"}
    )
    response = asyncio.run(
        plugin.apply_tianyi_game_mod_profile(payload={"game_id": "game-1", "name": "p1"})
    )
    assert response["status"] == "success", response
    args, _kwargs = apply_calls[0]
    assert args == (_mods_root(tmp_path), "game-1", _real(game_root), "p1")

    delete_calls = _stub_mod_function(
        monkeypatch, "delete_profile", {"profiles": {}, "message": "已删除"}
    )
    response = asyncio.run(
        plugin.delete_tianyi_game_mod_profile(payload={"game_id": "game-1", "name": "p1"})
    )
    assert response["status"] == "success", response
    args, _kwargs = delete_calls[0]
    assert args == (_mods_root(tmp_path), "game-1", "p1")


def test_profile_name_required(installed, service):
    for method_name in (
        "create_game_mod_profile",
        "apply_game_mod_profile",
        "delete_game_mod_profile",
    ):
        with pytest.raises(ValueError, match="配置名称不能为空"):
            asyncio.run(getattr(service, method_name)("game-1", "  "))


def test_callable_profile_name_error_shell(installed, plugin):
    response = asyncio.run(
        plugin.create_tianyi_game_mod_profile(payload={"game_id": "game-1"})
    )
    assert response["status"] == "error"
    assert "配置名称不能为空" in response["message"]


def test_set_enabled_requires_mod_id(installed, service):
    with pytest.raises(ValueError, match="mod_id is empty"):
        asyncio.run(service.set_game_mod_enabled("game-1", ""))
    with pytest.raises(ValueError, match="mod_id is empty"):
        asyncio.run(service.uninstall_game_mod("game-1", "  "))


# ---------------------------------------------------------------------------
# 6) 真实 mod_manager 模块：安装 → list → 禁用 → 卸载 → 恢复原版
# ---------------------------------------------------------------------------


def _manifest_path(tmp_path, mod_id: str, game_id: str = "game-1") -> Path:
    return Path(_mods_root(tmp_path)) / game_id / "mods" / mod_id / "manifest.json"


def test_real_module_install_list_toggle_uninstall(installed, plugin, game_root, tmp_path):
    mod_dir = tmp_path / "DemoMod"
    _write(mod_dir / "data.txt", "modded")
    _write(mod_dir / "readme.md", "hello mod")

    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={
                "game_id": "game-1",
                "source_path": str(mod_dir),
                "name": "DemoMod",
                "version": "1.0",
            }
        )
    )
    assert response["status"] == "success", response
    data = response["data"]
    assert data["game_root"] == _real(game_root)
    mod = data["mod"]
    mod_id = str(mod["id"])
    assert mod_id
    assert mod["name"] == "DemoMod"
    assert mod["version"] == "1.0"
    assert data["conflicts"] == []
    assert _manifest_path(tmp_path, mod_id).is_file()
    # 原版文件被备份，游戏内文件被 Mod 覆盖。
    original = Path(_mods_root(tmp_path)) / "game-1" / "originals" / "data.txt"
    assert original.read_text(encoding="utf-8") == "vanilla"
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "modded"

    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert listed["status"] == "success", listed
    listed_data = listed["data"]
    assert listed_data["game_root"] == _real(game_root)
    assert isinstance(listed_data["conflicts"], list)
    assert isinstance(listed_data["profiles"], dict)
    assert "active_profile" in listed_data
    items = {item["id"]: item for item in listed_data["items"]}
    assert mod_id in items
    item = items[mod_id]
    assert item["enabled"] is True
    assert item["priority"] == 100
    assert item["name"] == "DemoMod"
    assert isinstance(item["files"], list) and item["files"]
    assert item["game_id"] == "game-1"

    # 禁用：游戏文件回到原版。
    disabled = asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": mod_id, "enabled": False}
        )
    )
    assert disabled["status"] == "success", disabled
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "vanilla"
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert {item["id"]: item["enabled"] for item in listed["data"]["items"]}[mod_id] is False

    # 重新启用：再次覆盖。
    enabled = asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": mod_id, "enabled": True}
        )
    )
    assert enabled["status"] == "success", enabled
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "modded"

    # 卸载：文件还原、manifest 清理、列表不再包含。
    removed = asyncio.run(
        plugin.uninstall_tianyi_game_mod(payload={"game_id": "game-1", "mod_id": mod_id})
    )
    assert removed["status"] == "success", removed
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "vanilla"
    assert not _manifest_path(tmp_path, mod_id).exists()
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert mod_id not in [item["id"] for item in listed["data"]["items"]]


def test_real_module_install_from_zip(installed, plugin, game_root, tmp_path):
    archive = _make_zip(
        tmp_path / "Demo.zip",
        [("data.txt", "zipped-content"), ("docs/readme.md", "hello")],
    )
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(archive)}
        )
    )
    assert response["status"] == "success", response
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "zipped-content"
    # 未传 name 时由核心模块按来源推断（至少要是非空字符串）。
    assert str(response["data"]["mod"]["name"]).strip()
    assert response["data"]["mod"]["enabled"] is True
    assert response["data"]["mod"]["priority"] == 100


def test_real_module_restore_vanilla(installed, plugin, game_root, tmp_path):
    mod_dir = tmp_path / "DemoMod"
    _write(mod_dir / "data.txt", "modded")
    response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(mod_dir), "name": "DemoMod"}
        )
    )
    assert response["status"] == "success", response
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "modded"

    restored = asyncio.run(
        plugin.restore_tianyi_game_mods_vanilla(payload={"game_id": "game-1"})
    )
    assert restored["status"] == "success", restored
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "vanilla"
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert listed["status"] == "success"
    # 恢复原版后不应再有启用的 Mod（可能保留已安装记录）。
    assert all(item["enabled"] is False for item in listed["data"]["items"])


def test_real_module_priority_decides_winner(installed, plugin, game_root, tmp_path):
    """两个 Mod 覆盖同一文件：priority 大者赢，调整后重新部署。"""
    low_mod = tmp_path / "LowMod"
    _write(low_mod / "data.txt", "low")
    high_mod = tmp_path / "HighMod"
    _write(high_mod / "data.txt", "high")

    low = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={
                "game_id": "game-1",
                "source_path": str(low_mod),
                "name": "LowMod",
                "priority": 100,
            }
        )
    )
    assert low["status"] == "success", low
    low_id = low["data"]["mod"]["id"]
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "low"

    high = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={
                "game_id": "game-1",
                "source_path": str(high_mod),
                "name": "HighMod",
                "priority": 200,
            }
        )
    )
    assert high["status"] == "success", high
    high_id = high["data"]["mod"]["id"]
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "high"
    # 覆盖同一路径会出现在冲突列表里。
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    conflicts = listed["data"]["conflicts"]
    assert any("data.txt" in str(conflict.get("path", "")) for conflict in conflicts)

    # 把 HighMod 降权：LowMod 变成胜者。
    lowered = asyncio.run(
        plugin.set_tianyi_game_mod_priority(
            payload={"game_id": "game-1", "mod_id": high_id, "priority": 10}
        )
    )
    assert lowered["status"] == "success", lowered
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "low"

    # 再提回最高：HighMod 重新覆盖。
    raised = asyncio.run(
        plugin.set_tianyi_game_mod_priority(
            payload={"game_id": "game-1", "mod_id": high_id, "priority": 500}
        )
    )
    assert raised["status"] == "success", raised
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "high"
    assert low_id


def test_real_module_profiles_roundtrip(installed, plugin, game_root, tmp_path):
    """create → list → apply → delete 的真实核心模块闭环。"""
    mod_dir = tmp_path / "DemoMod"
    _write(mod_dir / "data.txt", "modded")
    installed_response = asyncio.run(
        plugin.install_tianyi_game_mod(
            payload={"game_id": "game-1", "source_path": str(mod_dir), "name": "DemoMod"}
        )
    )
    assert installed_response["status"] == "success", installed_response
    mod_id = installed_response["data"]["mod"]["id"]

    created = asyncio.run(
        plugin.create_tianyi_game_mod_profile(
            payload={"game_id": "game-1", "name": "全部启用"}
        )
    )
    assert created["status"] == "success", created
    listed = asyncio.run(plugin.list_tianyi_game_mod_profiles(payload={"game_id": "game-1"}))
    assert listed["status"] == "success", listed
    assert "全部启用" in listed["data"]["profiles"]

    # 禁用后应用档案，应恢复档案里的启用状态。
    asyncio.run(
        plugin.set_tianyi_game_mod_enabled(
            payload={"game_id": "game-1", "mod_id": mod_id, "enabled": False}
        )
    )
    applied = asyncio.run(
        plugin.apply_tianyi_game_mod_profile(
            payload={"game_id": "game-1", "name": "全部启用"}
        )
    )
    assert applied["status"] == "success", applied
    listed = asyncio.run(plugin.list_tianyi_game_mods(payload={"game_id": "game-1"}))
    assert {item["id"]: item["enabled"] for item in listed["data"]["items"]}[mod_id] is True
    assert (game_root / "data.txt").read_text(encoding="utf-8") == "modded"

    deleted = asyncio.run(
        plugin.delete_tianyi_game_mod_profile(
            payload={"game_id": "game-1", "name": "全部启用"}
        )
    )
    assert deleted["status"] == "success", deleted
    listed = asyncio.run(plugin.list_tianyi_game_mod_profiles(payload={"game_id": "game-1"}))
    assert "全部启用" not in listed["data"]["profiles"]


# ---------------------------------------------------------------------------
# 7) 离线约束：真实核心模块加载路径
# ---------------------------------------------------------------------------


def test_core_module_is_locally_importable():
    assert mod_manager.__file__
    assert svc_module.TianyiService._mod_manager_module() is mod_manager
