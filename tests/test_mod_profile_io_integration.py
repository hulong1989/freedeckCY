"""Mod 配置档案导出/导入后端接线集成测试。

覆盖（全部离线：``tmp_path`` + ``monkeypatch``，不联网、不触碰真实 Decky / Steam /
用户目录）：

- 4 个 callable：存在性 / 协程 / 参数签名 / 安全默认值 / payload 解析
  （``path`` / ``output_path`` 别名、字符串 payload）/ ``{status,message,data}``
  外壳 / service 未初始化与异常时的错误外壳；
- 导出：默认写下载目录（``freedeckCY-mod-profile-<safe_game>-<时间>.json``）、
  显式绝对路径、文件的 0600 权限 / size / sha256 / JSON 结构、导出内容不含本机
  绝对路径（Mod 的 manifest ``source`` 路径不会泄漏）；空 profile_name 用当前
  active_profile、无 Profile 时用当前 enabled 集合生成默认名；非法路径（相对 /
  父目录缺失 / 符号链接 / 非 .json / 目录）、未安装游戏、不存在的 Profile 都给出
  可读错误；
- 检查：inspect 摘要（schema/game_id/game_title/profile_name/mod_count/
  created_at/warnings + path）、只读不应用；坏 JSON / 超过 1MB / 符号链接 /
  非 .json / 目录 / 不存在文件都是可读错误；
- 计划：真实 ``mod_manager`` 安装 2 个 Mod + profile 后导出 → matched/actions
  一一对应；跨机器 id 变化时按 name+version 匹配；卸载后 missing；伪造外部 id +
  版本变化 → version_mismatch；坏 JSON / 不支持的 schema / 未安装游戏可读错误；
- 应用：按 actions 调现有 ``set_game_mod_enabled`` / ``set_game_mod_priority``，
  恢复启用状态与优先级；文档里 enabled=false 的条目会被禁用；missing /
  version_mismatch 不阻断且跳过；单个 Mod 失败只进 errors 不影响其它 Mod；
  不创建/改写 Profile 档案；未安装游戏 / 坏文件可读错误；
- ``py_modules/mod_profile_io.py`` 真实模块可本地导入。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import stat
from pathlib import Path

import pytest

import config
import main
import mod_profile_io
import tianyi_service as svc_module
from tianyi_service import TianyiInstalledGame, TianyiService

GAME_ID = "game-1"
GAME_TITLE = "Demo Game"
DEFAULT_PROFILE = "fps"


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


def _mods_root(tmp_path) -> str:
    """测试环境里的 Mods 根目录（config.DECKY_SEND_DIR 已指向 tmp）。"""
    return os.path.join(str(tmp_path / "state"), "mod_manager")


def _add_installed(service: TianyiService, install_path, *, game_id: str = GAME_ID):
    """写入一条已安装游戏记录（安装目录真实存在）。"""
    record = TianyiInstalledGame.from_dict(
        {
            "game_id": game_id,
            "game_title": GAME_TITLE,
            "install_path": str(install_path),
            "source_path": "",
            "platform": "pc",
            "status": "installed",
        }
    )
    service.store.installed_games.append(record)
    service.store.save()
    return record


def _make_mod_source(root, name: str) -> Path:
    """生成一个最小 Mod 源目录（文件名互不冲突，避免部署冲突干扰断言）。"""
    source = Path(root) / f"src-{name}"
    _write(source / f"{name.lower()}.txt", f"{name}-content")
    return source


def _install_mod(
    service: TianyiService,
    root,
    name: str,
    version: str = "1.0.0",
    priority: int = 100,
    *,
    game_id: str = GAME_ID,
) -> str:
    """通过 service 真实安装一个 Mod，返回 mod_id。"""
    source = _make_mod_source(root, name)
    result = asyncio.run(
        service.install_game_mod(
            game_id,
            str(source),
            name=name,
            version=version,
            priority=priority,
        )
    )
    return str(result["mod"]["id"])


def _run_export(plugin, **payload):
    """调用导出 callable 并断言成功，返回 data。"""
    response = asyncio.run(plugin.export_tianyi_game_mod_profile(payload=payload))
    assert response["status"] == "success", response
    return response["data"]


def _run_inspect(plugin, path: str):
    return asyncio.run(plugin.inspect_tianyi_game_mod_profile(payload={"path": path}))


def _run_plan(plugin, path: str):
    return asyncio.run(
        plugin.plan_tianyi_game_mod_profile_import(
            payload={"game_id": GAME_ID, "path": path}
        )
    )


def _run_apply(plugin, path: str):
    return asyncio.run(
        plugin.apply_tianyi_game_mod_profile_import(
            payload={"game_id": GAME_ID, "path": path}
        )
    )


def _load_document(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _save_document(path, document) -> Path:
    return _write(path, json.dumps(document, ensure_ascii=False, indent=2))


def _exported_mod(document: dict, name: str) -> dict:
    for entry in document["profile"]["mods"]:
        if entry.get("name") == name:
            return entry
    raise AssertionError(f"导出文档里没有 Mod: {name}")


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


@pytest.fixture()
def two_mods(service, installed, game_root, tmp_path):
    """真实安装 2 个 Mod（AlphaMod priority=100 / BetaMod priority=50），
    并创建、应用（→ active_profile）名为 ``fps`` 的 Profile。"""
    alpha = _install_mod(service, tmp_path, "AlphaMod", version="1.0.0", priority=100)
    beta = _install_mod(service, tmp_path, "BetaMod", version="2.0.0", priority=50)
    created = asyncio.run(service.create_game_mod_profile(GAME_ID, DEFAULT_PROFILE))
    assert created["mod_ids"] == [alpha, beta]
    applied = asyncio.run(service.apply_game_mod_profile(GAME_ID, DEFAULT_PROFILE))
    assert applied["active_profile"] == DEFAULT_PROFILE
    return {"alpha": alpha, "beta": beta, "game_root": game_root}


# ---------------------------------------------------------------------------
# 1) callable 形状 / 签名 / 外壳
# ---------------------------------------------------------------------------

_PROFILE_CALLABLES = {
    "export_tianyi_game_mod_profile": [
        "self",
        "payload",
        "game_id",
        "profile_name",
        "output_path",
    ],
    "inspect_tianyi_game_mod_profile": ["self", "payload", "path"],
    "plan_tianyi_game_mod_profile_import": ["self", "payload", "game_id", "path"],
    "apply_tianyi_game_mod_profile_import": ["self", "payload", "game_id", "path"],
}


def test_profile_callables_exist_as_coroutines():
    for name in _PROFILE_CALLABLES:
        func = getattr(main.Plugin, name, None)
        assert func is not None, name
        assert inspect.iscoroutinefunction(func), name


def test_profile_callable_signatures_and_safe_defaults():
    for name, expected in _PROFILE_CALLABLES.items():
        assert (
            list(inspect.signature(getattr(main.Plugin, name)).parameters) == expected
        ), name

    export_params = inspect.signature(
        main.Plugin.export_tianyi_game_mod_profile
    ).parameters
    assert export_params["payload"].default is None
    assert export_params["game_id"].default == ""
    assert export_params["profile_name"].default == ""
    assert export_params["output_path"].default == ""

    for name in (
        "inspect_tianyi_game_mod_profile",
        "plan_tianyi_game_mod_profile_import",
        "apply_tianyi_game_mod_profile_import",
    ):
        params = inspect.signature(getattr(main.Plugin, name)).parameters
        assert params["payload"].default is None
        assert params["path"].default == ""
    for name in (
        "plan_tianyi_game_mod_profile_import",
        "apply_tianyi_game_mod_profile_import",
    ):
        assert inspect.signature(getattr(main.Plugin, name)).parameters[
            "game_id"
        ].default == ""


_PROFILE_CALLABLE_CASES = {
    "export_tianyi_game_mod_profile": (
        {"game_id": GAME_ID, "profile_name": DEFAULT_PROFILE, "output_path": "/tmp/a.json"},
        "export_game_mod_profile",
        {"game_id": GAME_ID, "profile_name": DEFAULT_PROFILE, "output_path": "/tmp/a.json"},
    ),
    "inspect_tianyi_game_mod_profile": (
        {"path": "/tmp/a.json"},
        "inspect_game_mod_profile_file",
        {"path": "/tmp/a.json"},
    ),
    "plan_tianyi_game_mod_profile_import": (
        {"game_id": GAME_ID, "path": "/tmp/a.json"},
        "plan_game_mod_profile_import",
        {"game_id": GAME_ID, "path": "/tmp/a.json"},
    ),
    "apply_tianyi_game_mod_profile_import": (
        {"game_id": GAME_ID, "path": "/tmp/a.json"},
        "apply_game_mod_profile_import",
        {"game_id": GAME_ID, "path": "/tmp/a.json"},
    ),
}


def test_profile_callables_forward_payload_and_keep_outer_shape():
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    for callable_name, (payload, method_name, expected) in _PROFILE_CALLABLE_CASES.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "success", callable_name
        called_method, _args, kwargs = recorder.calls[-1]
        assert called_method == method_name, callable_name
        assert kwargs == expected, callable_name
        assert response["data"] == {"message": "ok", "method": method_name}


def test_profile_callable_payload_path_aliases():
    """payload 同时支持 path / output_path 别名与字符串 payload。"""
    recorder = _RecordingService()
    instance = main.Plugin()
    instance.tianyi_service = recorder

    asyncio.run(
        instance.export_tianyi_game_mod_profile(
            payload={"game_id": "game-9", "path": "/tmp/alias.json"}
        )
    )
    assert recorder.calls[-1][2]["output_path"] == "/tmp/alias.json"
    assert recorder.calls[-1][2]["game_id"] == "game-9"

    asyncio.run(
        instance.inspect_tianyi_game_mod_profile(
            payload={"output_path": "/tmp/inspect-alias.json"}
        )
    )
    assert recorder.calls[-1][2]["path"] == "/tmp/inspect-alias.json"

    asyncio.run(
        instance.plan_tianyi_game_mod_profile_import(
            payload={"game_id": "game-9", "output_path": "/tmp/plan-alias.json"}
        )
    )
    assert recorder.calls[-1][2] == {
        "game_id": "game-9",
        "path": "/tmp/plan-alias.json",
    }

    # 字符串 payload 依次落到 path / output_path。
    asyncio.run(instance.inspect_tianyi_game_mod_profile(payload="/tmp/string.json"))
    assert recorder.calls[-1][2]["path"] == "/tmp/string.json"
    asyncio.run(instance.export_tianyi_game_mod_profile(payload="/tmp/out.json"))
    assert recorder.calls[-1][2]["output_path"] == "/tmp/out.json"
    asyncio.run(
        instance.apply_tianyi_game_mod_profile_import(payload="/tmp/apply.json")
    )
    assert recorder.calls[-1][2]["path"] == "/tmp/apply.json"


def test_profile_callables_error_outer_shape():
    instance = main.Plugin()
    instance.tianyi_service = _FailingService("模块爆炸")

    for callable_name, (payload, _method, _expected) in _PROFILE_CALLABLE_CASES.items():
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert set(response) == {"status", "message", "data"}, callable_name
        assert response["status"] == "error", callable_name
        assert response["message"] == "模块爆炸", callable_name
        assert response["data"] == {}, callable_name


def test_profile_callables_require_initialized_service():
    instance = main.Plugin()
    cases = [
        ("export_tianyi_game_mod_profile", {"game_id": GAME_ID}),
        ("inspect_tianyi_game_mod_profile", {"path": "/tmp/a.json"}),
        ("plan_tianyi_game_mod_profile_import", {"game_id": GAME_ID, "path": "/tmp/a.json"}),
        ("apply_tianyi_game_mod_profile_import", {"game_id": GAME_ID, "path": "/tmp/a.json"}),
    ]
    for callable_name, payload in cases:
        response = asyncio.run(getattr(instance, callable_name)(payload=payload))
        assert response["status"] == "error", callable_name
        assert "未初始化" in response["message"], callable_name
        assert response["data"] == {}, callable_name


# ---------------------------------------------------------------------------
# 2) 导出
# ---------------------------------------------------------------------------


def test_export_active_profile_writes_private_json(tmp_path, two_mods, plugin):
    alpha, beta = two_mods["alpha"], two_mods["beta"]
    data = _run_export(plugin, game_id=GAME_ID)

    assert set(data) == {
        "path",
        "size_bytes",
        "sha256",
        "profile_name",
        "mod_count",
        "message",
    }
    assert data["profile_name"] == DEFAULT_PROFILE
    assert data["mod_count"] == 2
    path = Path(data["path"])
    assert os.path.isabs(data["path"])
    assert path.is_file()
    # 默认落在下载目录，文件名带安全的 game_id 与时间戳。
    assert Path(data["path"]).parent == tmp_path / "Downloads"
    assert re.fullmatch(
        r"freedeckCY-mod-profile-game-1-\d{8}-\d{6}\.json", path.name
    ), path.name

    raw = path.read_bytes()
    assert data["size_bytes"] == len(raw) == path.stat().st_size
    assert data["sha256"] == hashlib.sha256(raw).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    document = json.loads(raw.decode("utf-8"))
    assert document["schema"] == 1
    assert document["game_id"] == GAME_ID
    assert document["game_title"] == GAME_TITLE
    assert isinstance(document["created_at"], int) and document["created_at"] > 0
    assert document["profile"]["name"] == DEFAULT_PROFILE
    exported = {entry["id"]: entry for entry in document["profile"]["mods"]}
    assert set(exported) == {alpha, beta}
    assert all(entry["enabled"] is True for entry in exported.values())

    # 导出内容不能含本机绝对路径（manifest 的 source 源目录路径必须被脱敏）。
    text = raw.decode("utf-8")
    assert str(tmp_path) not in text
    assert str(two_mods["game_root"]) not in text
    assert _mods_root(tmp_path) not in text
    assert os.path.expanduser("~") not in text
    for entry in document["profile"]["mods"]:
        source = entry.get("source")
        if isinstance(source, dict):
            for value in source.values():
                assert not (isinstance(value, str) and value.startswith("/"))


def test_export_explicit_profile_and_output_path(tmp_path, two_mods, plugin):
    exports = tmp_path / "exports"
    exports.mkdir()
    output = exports / "fps-share.json"

    data = _run_export(
        plugin,
        game_id=GAME_ID,
        profile_name=DEFAULT_PROFILE,
        output_path=str(output),
    )
    assert os.path.realpath(data["path"]) == os.path.realpath(output)
    assert output.is_file()
    document = _load_document(output)
    assert document["profile"]["name"] == DEFAULT_PROFILE
    assert data["mod_count"] == len(document["profile"]["mods"]) == 2
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_export_default_name_from_enabled_set(service, installed, plugin, tmp_path):
    """无 Profile 时用当前 enabled 集合生成默认名，只导出已启用的 Mod。"""
    alpha = _install_mod(service, tmp_path, "AlphaMod")
    beta = _install_mod(service, tmp_path, "BetaMod")
    disabled = asyncio.run(service.set_game_mod_enabled(GAME_ID, beta, False))
    assert disabled["mod"]["enabled"] is False

    data = _run_export(plugin, game_id=GAME_ID)
    assert data["profile_name"]
    assert "当前配置" in data["profile_name"]
    assert "/" not in data["profile_name"] and "\\" not in data["profile_name"]
    assert data["mod_count"] == 1
    document = _load_document(data["path"])
    assert [entry["id"] for entry in document["profile"]["mods"]] == [alpha]
    assert document["profile"]["name"] == data["profile_name"]


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("relative", "绝对路径"),
        ("missing-parent", "目录不存在"),
        ("symlink", "符号链接"),
        ("wrong-extension", ".json"),
        ("directory", "目录"),
    ],
)
def test_export_rejects_unsafe_output_path(two_mods, plugin, tmp_path, kind, expected):
    if kind == "relative":
        output = "profile.json"
    elif kind == "missing-parent":
        output = str(tmp_path / "no-such-dir" / "profile.json")
    elif kind == "symlink":
        target = tmp_path / "link.json"
        os.symlink(str(tmp_path / "real-target.json"), str(target))
        output = str(target)
    elif kind == "wrong-extension":
        output = str(tmp_path / "profile.txt")
    else:
        directory = tmp_path / "profile.json"
        directory.mkdir()
        output = str(directory)

    response = asyncio.run(
        plugin.export_tianyi_game_mod_profile(
            payload={"game_id": GAME_ID, "output_path": output}
        )
    )
    assert response["status"] == "error", response
    assert expected in response["message"], response
    assert response["data"] == {}


def test_export_rejects_unknown_profile(two_mods, plugin):
    response = asyncio.run(
        plugin.export_tianyi_game_mod_profile(
            payload={"game_id": GAME_ID, "profile_name": "not-exists"}
        )
    )
    assert response["status"] == "error", response
    assert "Profile 不存在" in response["message"]
    assert response["data"] == {}


def test_export_requires_installed_game(plugin):
    response = asyncio.run(
        plugin.export_tianyi_game_mod_profile(payload={"game_id": "no-such-game"})
    )
    assert response["status"] == "error", response
    assert "未安装" in response["message"]


# ---------------------------------------------------------------------------
# 3) 检查（inspect）
# ---------------------------------------------------------------------------


def test_inspect_exported_file_returns_summary(two_mods, plugin, tmp_path):
    exported = _run_export(plugin, game_id=GAME_ID)
    response = _run_inspect(plugin, path=exported["path"])

    assert response["status"] == "success", response
    data = response["data"]
    assert data["path"] == exported["path"]
    assert data["ok"] is True
    assert data["schema"] == 1
    assert data["game_id"] == GAME_ID
    assert data["game_title"] == GAME_TITLE
    assert data["profile_name"] == DEFAULT_PROFILE
    assert data["mod_count"] == 2
    assert isinstance(data["created_at"], int) and data["created_at"] > 0
    assert isinstance(data["warnings"], list)
    assert response["message"]
    # 摘要只含 path（供 UI 定位文件），不泄漏 Mods / 游戏根目录等内部路径。
    serialized = json.dumps(data, ensure_ascii=False)
    assert _mods_root(tmp_path) not in serialized
    assert str(two_mods["game_root"]) not in serialized


def test_inspect_rejects_bad_files(two_mods, plugin, tmp_path):
    exported = _run_export(plugin, game_id=GAME_ID)
    valid_path = Path(exported["path"])

    bad_json = _write(tmp_path / "bad.json", "{not-json")
    big = _write(tmp_path / "big.json", "x" * (1024 * 1024 + 16))
    wrong_extension = _write(tmp_path / "profile.txt", valid_path.read_text())
    symlink = tmp_path / "link.json"
    os.symlink(str(valid_path), str(symlink))
    directory = tmp_path / "dir.json"
    directory.mkdir()

    cases = [
        (str(tmp_path / "missing.json"), "不存在"),
        (str(bad_json), "JSON"),
        (str(big), "1MB"),
        (str(wrong_extension), ".json"),
        (str(symlink), "符号链接"),
        (str(directory), "普通文件"),
    ]
    for path, expected in cases:
        response = _run_inspect(plugin, path=path)
        assert response["status"] == "error", (path, response)
        assert expected in response["message"], (path, response)
        assert response["data"] == {}, path


def test_inspect_accepts_relative_path(service, installed, plugin, monkeypatch, tmp_path):
    """inspect 不要求游戏已安装：只做安全只读检查（相对路径按 cwd 归一）。"""
    exported = _run_export(plugin, game_id=GAME_ID)
    monkeypatch.chdir(tmp_path)
    response = _run_inspect(plugin, path=os.path.relpath(exported["path"], tmp_path))
    assert response["status"] == "success", response
    assert response["data"]["ok"] is True


# ---------------------------------------------------------------------------
# 4) 导入计划（plan）
# ---------------------------------------------------------------------------


def test_plan_matched_all(two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    response = _run_plan(plugin, path=exported["path"])

    assert response["status"] == "success", response
    data = response["data"]
    assert set(data) == {"path", "plan"}
    assert data["path"] == exported["path"]
    plan = data["plan"]
    assert set(plan) == {
        "matched",
        "missing",
        "version_mismatch",
        "unknown",
        "actions",
        "warnings",
    }
    assert plan["missing"] == []
    assert plan["version_mismatch"] == []
    assert len(plan["matched"]) == 2
    assert len(plan["actions"]) == 2
    assert {item["local_id"] for item in plan["matched"]} == {
        two_mods["alpha"],
        two_mods["beta"],
    }
    for matched, action in zip(plan["matched"], plan["actions"]):
        assert action["local_id"] == matched["local_id"]
        assert action["enabled"] is True
        assert isinstance(action["priority"], int)
    assert response["message"]


def test_plan_matches_by_name_when_local_ids_differ(two_mods, plugin):
    """跨机器导入：导出文档里的 id 与本地不同，仍按 name+version 匹配。"""
    exported = _run_export(plugin, game_id=GAME_ID)
    document = _load_document(exported["path"])
    for index, entry in enumerate(document["profile"]["mods"]):
        entry["id"] = f"external-{index}"
    doc_path = _save_document(exported["path"], document)

    response = _run_plan(plugin, path=str(doc_path))
    assert response["status"] == "success", response
    plan = response["data"]["plan"]
    assert len(plan["matched"]) == 2
    assert {item["local_id"] for item in plan["matched"]} == {
        two_mods["alpha"],
        two_mods["beta"],
    }
    assert plan["missing"] == []
    assert plan["version_mismatch"] == []


def test_plan_reports_missing_after_uninstall(service, two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    asyncio.run(service.uninstall_game_mod(GAME_ID, two_mods["beta"]))

    response = _run_plan(plugin, path=exported["path"])
    assert response["status"] == "success", response
    plan = response["data"]["plan"]
    assert [item["name"] for item in plan["missing"]] == ["BetaMod"]
    assert len(plan["matched"]) == 1
    assert plan["matched"][0]["local_id"] == two_mods["alpha"]
    assert len(plan["actions"]) == 1


def test_plan_reports_version_mismatch(two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    document = _load_document(exported["path"])
    entry = _exported_mod(document, "BetaMod")
    entry["id"] = "external-beta"
    entry["version"] = "9.9.9"
    doc_path = _save_document(exported["path"], document)

    response = _run_plan(plugin, path=str(doc_path))
    assert response["status"] == "success", response
    plan = response["data"]["plan"]
    assert len(plan["version_mismatch"]) == 1
    mismatch = plan["version_mismatch"][0]
    assert mismatch["name"] == "BetaMod"
    assert mismatch["version"] == "9.9.9"
    assert mismatch["local_version"] == "2.0.0"
    assert mismatch["matched"] is False
    assert [item["local_id"] for item in plan["matched"]] == [two_mods["alpha"]]


def test_plan_rejects_bad_document(two_mods, plugin, tmp_path):
    exported = _run_export(plugin, game_id=GAME_ID)
    bad_json = _write(tmp_path / "bad.json", "{oops")
    response = _run_plan(plugin, path=str(bad_json))
    assert response["status"] == "error", response
    assert "JSON" in response["message"] or "不可用" in response["message"]

    document = _load_document(exported["path"])
    document["schema"] = 999
    bad_schema = _save_document(tmp_path / "bad-schema.json", document)
    response = _run_plan(plugin, path=str(bad_schema))
    assert response["status"] == "error", response
    assert "schema" in response["message"]

    missing = _run_plan(plugin, path=str(tmp_path / "missing.json"))
    assert missing["status"] == "error"
    assert "不存在" in missing["message"]


def test_plan_requires_installed_game(plugin, tmp_path):
    document = {
        "schema": 1,
        "game_id": GAME_ID,
        "game_title": GAME_TITLE,
        "created_at": 1,
        "app_version": "",
        "profile": {"name": DEFAULT_PROFILE, "mods": []},
    }
    path = _write(tmp_path / "empty.json", json.dumps(document))
    response = _run_plan(plugin, path=str(path))
    assert response["status"] == "error", response
    assert "未安装" in response["message"]


# ---------------------------------------------------------------------------
# 5) 应用导入（apply）
# ---------------------------------------------------------------------------


def test_apply_restores_enabled_state_and_priority(service, two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    # 人为打乱当前状态：禁用 alpha、把 beta 优先级改高。
    asyncio.run(service.set_game_mod_enabled(GAME_ID, two_mods["alpha"], False))
    asyncio.run(service.set_game_mod_priority(GAME_ID, two_mods["beta"], 250))

    response = _run_apply(plugin, path=exported["path"])
    assert response["status"] == "success", response
    data = response["data"]
    assert set(data) >= {
        "path",
        "matched",
        "missing",
        "version_mismatch",
        "actions",
        "errors",
        "warnings",
        "message",
    }
    assert data["path"] == exported["path"]
    assert data["errors"] == []
    assert data["missing"] == []
    assert data["version_mismatch"] == []
    assert len(data["matched"]) == 2
    enabled_actions = {
        item["mod_id"] for item in data["actions"] if item["action"] == "enabled"
    }
    assert two_mods["alpha"] in enabled_actions
    priority_actions = {
        item["mod_id"]: item for item in data["actions"] if item["action"] == "priority"
    }
    assert priority_actions[two_mods["beta"]]["priority"] == 50

    listed = asyncio.run(service.list_game_mods(GAME_ID))
    items = {item["id"]: item for item in listed["items"]}
    assert items[two_mods["alpha"]]["enabled"] is True
    assert items[two_mods["beta"]]["enabled"] is True
    assert items[two_mods["beta"]]["priority"] == 50
    # 重新启用后文件重新部署到游戏目录。
    assert (two_mods["game_root"] / "alphamod.txt").is_file()


def test_apply_can_disable_mods_from_document(service, two_mods, plugin):
    """文档里 enabled=false 的条目会被禁用（不只处理启用）。"""
    exported = _run_export(plugin, game_id=GAME_ID)
    document = _load_document(exported["path"])
    _exported_mod(document, "BetaMod")["enabled"] = False
    doc_path = _save_document(exported["path"], document)

    response = _run_apply(plugin, path=str(doc_path))
    assert response["status"] == "success", response
    data = response["data"]
    assert data["errors"] == []
    disabled = [item for item in data["actions"] if item["action"] == "disabled"]
    assert [item["mod_id"] for item in disabled] == [two_mods["beta"]]

    items = {
        item["id"]: item
        for item in asyncio.run(service.list_game_mods(GAME_ID))["items"]
    }
    assert items[two_mods["beta"]]["enabled"] is False
    assert items[two_mods["alpha"]]["enabled"] is True
    # 禁用后部署文件被还原（beta 的文件从游戏目录消失）。
    assert not (two_mods["game_root"] / "betamod.txt").exists()


def test_apply_skips_missing_and_version_mismatch(service, two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    document = _load_document(exported["path"])
    entry = _exported_mod(document, "BetaMod")
    entry["id"] = "external-beta"
    entry["version"] = "9.9.9"
    doc_path = _save_document(exported["path"], document)
    # alpha 本地卸载 → missing；beta 版本不同 → version_mismatch。
    asyncio.run(service.uninstall_game_mod(GAME_ID, two_mods["alpha"]))

    response = _run_apply(plugin, path=str(doc_path))
    assert response["status"] == "success", response
    data = response["data"]
    assert data["matched"] == []
    assert data["actions"] == []
    assert data["errors"] == []
    assert [item["name"] for item in data["missing"]] == ["AlphaMod"]
    assert [item["name"] for item in data["version_mismatch"]] == ["BetaMod"]
    assert any("跳过" in warning for warning in data["warnings"])
    assert "跳过" in data["message"]


def test_apply_per_mod_error_does_not_block_others(service, two_mods, plugin, monkeypatch):
    exported = _run_export(plugin, game_id=GAME_ID)
    # 制造需要变更的当前状态：两个都禁用，alpha 优先级也改掉。
    asyncio.run(service.set_game_mod_enabled(GAME_ID, two_mods["alpha"], False))
    asyncio.run(service.set_game_mod_enabled(GAME_ID, two_mods["beta"], False))
    asyncio.run(service.set_game_mod_priority(GAME_ID, two_mods["alpha"], 220))

    real_set_enabled = service.set_game_mod_enabled

    async def flaky_set_enabled(game_id, mod_id, enabled=True):
        if mod_id == two_mods["beta"]:
            raise ValueError("模拟启用失败")
        return await real_set_enabled(game_id, mod_id, enabled)

    monkeypatch.setattr(service, "set_game_mod_enabled", flaky_set_enabled)

    response = _run_apply(plugin, path=exported["path"])
    assert response["status"] == "success", response
    data = response["data"]
    assert len(data["errors"]) == 1
    assert "BetaMod" in data["errors"][0] and "模拟启用失败" in data["errors"][0]
    assert "1 项失败" in data["message"]
    enabled_actions = {
        item["mod_id"] for item in data["actions"] if item["action"] == "enabled"
    }
    assert enabled_actions == {two_mods["alpha"]}
    items = {
        item["id"]: item
        for item in asyncio.run(service.list_game_mods(GAME_ID))["items"]
    }
    assert items[two_mods["alpha"]]["enabled"] is True
    assert items[two_mods["alpha"]]["priority"] == 100
    assert items[two_mods["beta"]]["enabled"] is False


def test_apply_does_not_write_profiles(service, two_mods, plugin):
    exported = _run_export(plugin, game_id=GAME_ID)
    before = asyncio.run(service.list_game_mod_profiles(GAME_ID))
    asyncio.run(service.set_game_mod_enabled(GAME_ID, two_mods["alpha"], False))

    response = _run_apply(plugin, path=exported["path"])
    assert response["status"] == "success", response
    after = asyncio.run(service.list_game_mod_profiles(GAME_ID))
    assert set(after["profiles"]) == set(before["profiles"])
    assert after["active_profile"] == before["active_profile"] == DEFAULT_PROFILE


def test_apply_requires_installed_game(service, plugin, tmp_path):
    document = {
        "schema": 1,
        "game_id": GAME_ID,
        "game_title": GAME_TITLE,
        "created_at": 1,
        "app_version": "",
        "profile": {"name": DEFAULT_PROFILE, "mods": []},
    }
    path = _write(tmp_path / "empty.json", json.dumps(document))
    response = _run_apply(plugin, path=str(path))
    assert response["status"] == "error", response
    assert "未安装" in response["message"]


def test_apply_rejects_bad_file(installed, plugin, service, tmp_path):
    bad = _write(tmp_path / "bad.json", "{not-json")
    response = _run_apply(plugin, path=str(bad))
    assert response["status"] == "error", response
    assert "JSON" in response["message"] or "不可用" in response["message"]
    assert response["data"] == {}

    missing = _run_apply(plugin, path=str(tmp_path / "missing.json"))
    assert missing["status"] == "error"
    assert "不存在" in missing["message"]


# ---------------------------------------------------------------------------
# 6) 离线约束：真实核心模块加载路径
# ---------------------------------------------------------------------------


def test_profile_io_module_is_locally_importable():
    assert mod_profile_io.__file__
    assert svc_module.TianyiService._mod_profile_io_module() is mod_profile_io
    # 导出/导入链路只读写本地文件：模块不暴露任何网络入口。
    for name in (
        "build_export_document",
        "write_export",
        "inspect_export",
        "plan_import",
        "sanitize_profile_name",
    ):
        assert callable(getattr(mod_profile_io, name)), name
