"""文件夹分享展开后的计划/建任务/落盘回归测试（离线）。

覆盖本轮文件夹分享修复：
- 解析器返回 folder 条目 + 带 path/folder_path 的递归叶子时，PS3 目录目标（openpath=CH097）
  按目录前缀收集全部叶子，只选该目录、不选兄弟目录；
- PC 文件夹分享（无 file_ids）下载全部叶子，相对路径用于唯一落盘名，同名基名不冲突；
- 旧解析器只返回 folder 时，夸克用 walker 幂等展开；已有叶子时不重复调用 walker；
- `_create_tasks_from_plan` 的 out/local_path 保留子目录，`_readd_task_download` 的 out_name
  也从 local_path 反推相对路径；非压缩包安装复制保留相对目录。
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

import download_selection
import install_flow
import install_post_flow
from game_catalog import GameCatalogEntry
from tianyi_client import ResolvedFile, ResolvedShare, TianyiApiError
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore, TianyiTaskRecord

QUARK_COOKIE = "__puus=demo-puus; __pus=demo-pus; __uid=1000"


def _service(tmp_path) -> TianyiService:
    service = TianyiService.__new__(TianyiService)
    service.plugin_dir = str(tmp_path)
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path / "Downloads"))
    (tmp_path / "Downloads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Games").mkdir(parents=True, exist_ok=True)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "Downloads"),
        install_dir=str(tmp_path / "Games"),
    )
    service.catalog = SimpleNamespace(entries=[], get_by_game_id=lambda game_id: None)
    service._invalidate_panel_cache = lambda **kwargs: None
    service._readd_attempts = {}
    service._task_sync_misses = {}
    service._post_process_failures = {}
    service._post_process_jobs = {}

    async def _login_ok():
        return True, "tester", ""

    service.check_login_state = _login_ok  # type: ignore[assignment]
    return service


def _entry(**overrides) -> GameCatalogEntry:
    values = dict(
        game_id="g1",
        title="Folder Game",
        category_parent="",
        categories="动作冒险",
        down_url="https://cloud.189.cn/t/folder",
        pwd="",
        openpath="CH097",
        size_bytes=0,
        size_text="",
        platform="ps3",
    )
    values.update(overrides)
    return GameCatalogEntry(**values)


def _catalog(entry: GameCatalogEntry) -> SimpleNamespace:
    return SimpleNamespace(
        entries=[entry],
        get_by_game_id=lambda game_id: entry if str(entry.game_id) == str(game_id) else None,
    )


def _ps3_files() -> list[ResolvedFile]:
    return [
        ResolvedFile(file_id="folder-ch097", name="CH097", size=0, is_folder=True, path="CH097"),
        ResolvedFile(
            file_id="leaf-eboot",
            name="EBOOT.BIN",
            size=100,
            is_folder=False,
            path="CH097/PS3_GAME/USRDIR/EBOOT.BIN",
            folder_path="CH097/PS3_GAME/USRDIR",
        ),
        ResolvedFile(
            file_id="leaf-iso",
            name="Game.iso",
            size=500,
            is_folder=False,
            path="CH097/Game.iso",
            folder_path="CH097",
        ),
        ResolvedFile(file_id="folder-ch098", name="CH098", size=0, is_folder=True, path="CH098"),
        ResolvedFile(
            file_id="leaf-other",
            name="Other.iso",
            size=999,
            is_folder=False,
            path="CH098/Other.iso",
            folder_path="CH098",
        ),
    ]


@pytest.mark.parametrize("openpath", ["CH097", "CH097/"])
def test_emulator_folder_target_collects_only_descendants(tmp_path, monkeypatch, openpath):
    """PS3 openpath=CH097（或带尾斜杠）→ 选中 CH097 下全部叶子，不选 CH098。"""
    service = _service(tmp_path)
    service.catalog = _catalog(_entry(openpath=openpath))
    calls = {}

    async def _resolve(share_url, cookie, *, target_name="", max_pages=40):
        calls["target_name"] = target_name
        return ResolvedShare(
            share_code="code",
            share_id="share-1",
            pwd="",
            files=list(_ps3_files()),
        )

    monkeypatch.setattr(install_flow, "resolve_share", _resolve)
    monkeypatch.setattr(
        install_flow,
        "emulator_status",
        lambda platform, plugin_dir: {"available": True, "source": "local", "command": "/bin/true"},
    )

    plan = asyncio.run(service._build_install_plan(game_id="g1"))

    assert calls["target_name"] == "CH097"
    assert {item["file_id"] for item in plan["files"]} == {"leaf-eboot", "leaf-iso"}
    assert {item["name"] for item in plan["files"]} == {"EBOOT.BIN", "Game.iso"}
    assert {item["path"] for item in plan["files"]} == {
        "CH097/PS3_GAME/USRDIR/EBOOT.BIN",
        "CH097/Game.iso",
    }
    assert plan["required_download_bytes"] == 600
    assert plan["openpath"] == openpath
    assert plan["rom_target"] == "CH097"


def test_emulator_folder_target_no_openpath_returns_clear_error(tmp_path, monkeypatch):
    """只有 folder 且无法展开/没有叶子时，报明确的文件夹错误而不是模糊的“未找到文件”。"""
    service = _service(tmp_path)
    service.catalog = _catalog(_entry(openpath="", title="PS3 Game"))
    monkeypatch.setattr(
        install_flow,
        "resolve_share",
        lambda *args, **kwargs: _async_return(
            ResolvedShare(
                share_code="code",
                share_id="share-1",
                pwd="",
                files=[ResolvedFile(file_id="f1", name="CH097", size=0, is_folder=True, path="CH097")],
            )
        ),
    )
    monkeypatch.setattr(
        install_flow,
        "emulator_status",
        lambda platform, plugin_dir: {"available": True, "source": "local", "command": "/bin/true"},
    )

    with pytest.raises(TianyiApiError) as excinfo:
        asyncio.run(service._build_install_plan(game_id="g1"))
    assert "未获取到可下载文件" in str(excinfo.value) or "无法自动识别 ROM" in str(excinfo.value)


async def _async_return(value):
    return value


def test_pc_folder_share_plan_and_task_keeps_relative_paths(tmp_path, monkeypatch):
    """PC 文件夹分享：全部叶子进计划；嵌套路径用于唯一 out/local_path。"""
    service = _service(tmp_path)
    service.store.login.cookie = "UID=test"
    service.catalog = _catalog(
        _entry(
            game_id="pc-folder",
            title="Darksiders III",
            openpath="Darksiders III/Launch Darksiders III",
            platform="pc",
        )
    )
    files = [
        ResolvedFile(
            file_id="folder",
            name="Darksiders III",
            size=0,
            is_folder=True,
            path="Darksiders III",
        ),
        ResolvedFile(
            file_id="exe",
            name="Launch Darksiders III",
            size=300,
            is_folder=False,
            path="Darksiders III/Launch Darksiders III",
            folder_path="Darksiders III",
        ),
        ResolvedFile(
            file_id="pak",
            name="data.pak",
            size=700,
            is_folder=False,
            path="Darksiders III/data/data.pak",
            folder_path="Darksiders III/data",
        ),
        ResolvedFile(
            file_id="other",
            name="readme.txt",
            size=50,
            is_folder=False,
            path="Other/readme.txt",
            folder_path="Other",
        ),
    ]

    async def _resolve(share_url, cookie, *, target_name="", max_pages=40):
        return ResolvedShare(share_code="code", share_id="share-1", pwd="", files=list(files))

    monkeypatch.setattr(install_flow, "resolve_share", _resolve)
    plan = asyncio.run(service._build_install_plan(game_id="pc-folder"))

    assert {item["file_id"] for item in plan["files"]} == {"exe", "pak", "other"}
    assert plan["required_download_bytes"] == 1050
    assert {item["path"] for item in plan["files"]} == {
        "Darksiders III/Launch Darksiders III",
        "Darksiders III/data/data.pak",
        "Other/readme.txt",
    }

    # 预置旧同名文件，确认新建任务前会被隔离（相对路径同样适用）。
    stale_exe = tmp_path / "Downloads" / "Darksiders III" / "Launch Darksiders III"
    stale_exe.parent.mkdir(parents=True, exist_ok=True)
    stale_exe.write_bytes(b"OLD")
    added = []

    class _FakeAria2:
        async def ensure_running(self):
            return {"status": "running"}

        async def add_uri(self, **kwargs):
            added.append(kwargs)
            return f"gid-{len(added)}"

    service.aria2 = _FakeAria2()

    async def _fake_token(cookie):
        return "token"

    async def _fake_direct(cookie, token, share_id, file_id):
        return f"https://example.com/{file_id}"

    monkeypatch.setattr(install_flow, "fetch_access_token", _fake_token)
    monkeypatch.setattr(install_flow, "fetch_download_url", _fake_direct)

    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=8))

    assert len(tasks) == 3
    by_id = {task.file_id: task for task in tasks}
    assert by_id["exe"].file_name == "Launch Darksiders III"
    assert by_id["exe"].local_path == str(stale_exe)
    assert by_id["pak"].local_path == str(tmp_path / "Downloads" / "Darksiders III" / "data" / "data.pak")
    assert by_id["other"].local_path == str(tmp_path / "Downloads" / "Other" / "readme.txt")
    out_names = {call["out_name"] for call in added}
    assert out_names == {
        "Darksiders III/Launch Darksiders III",
        "Darksiders III/data/data.pak",
        "Other/readme.txt",
    }
    assert not stale_exe.exists(), "旧文件应在 addUri 前被隔离"
    assert list((tmp_path / "Downloads").glob("**/Launch Darksiders III.freedeckcy-stale-*"))


def test_same_basename_different_dirs_do_not_collide(tmp_path, monkeypatch):
    """不同子目录同名文件用相对路径区分，不再触发同名冲突。"""
    service = _service(tmp_path)
    service.store.login.cookie = "UID=test"
    service.catalog = _catalog(
        _entry(game_id="pc-dup", title="Dup", openpath="A/data.bin", platform="pc")
    )

    async def _resolve(share_url, cookie, *, target_name="", max_pages=40):
        return ResolvedShare(
            share_code="code",
            share_id="share-1",
            pwd="",
            files=[
                ResolvedFile(file_id="a", name="data.bin", size=10, is_folder=False, path="A/data.bin", folder_path="A"),
                ResolvedFile(file_id="b", name="data.bin", size=20, is_folder=False, path="B/data.bin", folder_path="B"),
            ],
        )

    monkeypatch.setattr(install_flow, "resolve_share", _resolve)
    plan = asyncio.run(service._build_install_plan(game_id="pc-dup"))
    assert {item["path"] for item in plan["files"]} == {"A/data.bin", "B/data.bin"}

    added = []

    class _FakeAria2:
        async def ensure_running(self):
            return {"status": "running"}

        async def add_uri(self, **kwargs):
            added.append(kwargs)
            return f"gid-{len(added)}"

    service.aria2 = _FakeAria2()

    async def _fake_token(cookie):
        return "token"

    async def _fake_direct(cookie, token, share_id, file_id):
        return f"https://example.com/{file_id}"

    monkeypatch.setattr(install_flow, "fetch_access_token", _fake_token)
    monkeypatch.setattr(install_flow, "fetch_download_url", _fake_direct)
    tasks = asyncio.run(service._create_tasks_from_plan(plan=plan, split=4))

    assert len(tasks) == 2
    assert len({task.local_path for task in tasks}) == 2
    assert {call["out_name"] for call in added} == {"A/data.bin", "B/data.bin"}


def test_quark_folder_only_resolved_uses_walker_fallback_once(tmp_path, monkeypatch):
    """旧解析器只返回 folder 时用夸克 walker 展开；有叶子时绝不重复调用 walker。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    service.catalog = _catalog(
        _entry(
            game_id="q-folder",
            title="Sakura Wars",
            down_url="https://pan.quark.cn/s/abc123",
            openpath="Sakura Wars",
            platform="pc",
        )
    )
    folder_only = [
        ResolvedFile(file_id="root-folder", name="Sakura Wars", size=0, is_folder=True, path="Sakura Wars")
    ]
    walker_calls = []

    async def _resolve(share_url, cookie):
        return (
            ResolvedShare(share_code="abc123", share_id="abc123", pwd="", files=list(folder_only)),
            {
                "provider": "quark",
                "pwd_id": "abc123",
                "stoken": "st",
                "files": [{"fid": "root-folder", "file_name": "Sakura Wars", "is_folder": True}],
                "saved_fids": {},
            },
        )

    async def _walk(cookie, share_ctx, *, max_depth=8, max_files=1000):
        walker_calls.append((cookie, max_depth, max_files))
        return [
            {
                "fid": "part1",
                "file_name": "Sakura Wars.part01.rar",
                "size": 1000,
                "is_folder": False,
                "share_fid_token": "tok1",
                "pdir_fid": "root-folder",
                "relative_path": "Sakura Wars/Sakura Wars.part01.rar",
            },
            {
                "fid": "part2",
                "file_name": "Sakura Wars.part02.rar",
                "size": 2000,
                "is_folder": False,
                "share_fid_token": "tok2",
                "pdir_fid": "root-folder",
                "relative_path": "Sakura Wars/Sakura Wars.part02.rar",
            },
        ]

    monkeypatch.setattr(install_flow, "resolve_quark_share", _resolve)
    monkeypatch.setattr(download_selection, "walk_quark_share_files", _walk)

    plan = asyncio.run(service._build_install_plan(game_id="q-folder"))
    assert walker_calls == [(QUARK_COOKIE, 12, 2000)]
    assert {item["file_id"] for item in plan["files"]} == {"part1", "part2"}
    assert {item["path"] for item in plan["files"]} == {
        "Sakura Wars/Sakura Wars.part01.rar",
        "Sakura Wars/Sakura Wars.part02.rar",
    }
    # walker 结果合并回 share_ctx["files"]，后续直链/转存能按 fid 找到条目。
    ctx_fids = {str(item.get("fid")) for item in plan["share_ctx"]["files"]}
    assert {"part1", "part2"} <= ctx_fids
    assert plan["required_download_bytes"] == 3000

    # 已有叶子时不再调用 walker（幂等，不重复请求）。
    walker_calls.clear()
    with_leaf = list(folder_only) + [
        ResolvedFile(
            file_id="part1",
            name="Sakura Wars.part01.rar",
            size=1000,
            is_folder=False,
            path="Sakura Wars/Sakura Wars.part01.rar",
            folder_path="Sakura Wars",
        )
    ]

    async def _resolve_with_leaf(share_url, cookie):
        return (
            ResolvedShare(share_code="abc123", share_id="abc123", pwd="", files=list(with_leaf)),
            {"provider": "quark", "pwd_id": "abc123", "stoken": "st", "files": [], "saved_fids": {}},
        )

    monkeypatch.setattr(install_flow, "resolve_quark_share", _resolve_with_leaf)
    plan2 = asyncio.run(service._build_install_plan(game_id="q-folder"))
    assert walker_calls == []
    assert [item["file_id"] for item in plan2["files"]] == ["part1"]


def test_readd_uses_relative_out_name_for_nested_tasks(tmp_path, monkeypatch):
    """重试/补下时 aria2 out 必须回推为相对 download_dir 的路径，不能只写 basename。"""
    service = _service(tmp_path)
    service.store.quark_login.cookie = QUARK_COOKIE
    recorded = {}

    class _FakeAria2:
        async def replace_uri(self, gid, url):
            raise RuntimeError("gid gone")

        async def add_uri(self, **kwargs):
            recorded.update(kwargs)
            return "gid-new"

    service.aria2 = _FakeAria2()
    task = TianyiTaskRecord(
        task_id="nested-task",
        gid="gid-old",
        game_id="g1",
        game_title="Folder Game",
        share_code="abc",
        share_id="abc",
        file_id="part1",
        file_name="Sakura Wars.part01.rar",
        download_dir=str(tmp_path / "Downloads"),
        local_path=str(tmp_path / "Downloads" / "Sakura Wars" / "Sakura Wars.part01.rar"),
        status="error",
        progress=0.0,
        speed=0,
        provider="quark",
        share_ctx={"provider": "quark", "pwd_id": "abc", "stoken": "st", "saved_fids": {}},
    )

    async def _fake_direct(share_ctx, file_id, file_name=""):
        return "https://dl.quark.example/refreshed"

    monkeypatch.setattr(service, "_fetch_quark_direct_url", _fake_direct)
    ok = asyncio.run(service._readd_task_download(task, consume_attempt=False))

    assert ok is True
    assert recorded["out_name"] == "Sakura Wars/Sakura Wars.part01.rar"
    assert recorded["download_dir"] == str(tmp_path / "Downloads")
    assert task.gid == "gid-new"


def test_install_payload_preserves_relative_non_archive_path(tmp_path):
    """非压缩包复制到安装目录时保留相对子目录，避免多碟/文件夹资源被拍平。"""
    service = _service(tmp_path)
    downloads = tmp_path / "Downloads"
    nested = downloads / "Game" / "Disc1" / "track.bin"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_bytes(b"disc-data")
    target = tmp_path / "Games" / "Game"
    target.mkdir(parents=True, exist_ok=True)
    task = TianyiTaskRecord(
        task_id="install-1",
        gid="gid-1",
        game_id="g1",
        game_title="Game",
        share_code="c",
        share_id="s",
        file_id="f1",
        file_name="track.bin",
        download_dir=str(downloads),
        local_path=str(nested),
        status="complete",
        progress=100.0,
        speed=0,
    )

    async def _settled(paths, **kwargs):
        return True, ""

    service._wait_payload_settled = _settled  # type: ignore[assignment]
    ok, message = asyncio.run(service._install_payload(task, str(target)))
    assert ok is True, message
    # target_dir 已按 openpath 首段 "Game" 命名，去掉重复的一层，保留 Disc1 子目录。
    assert (target / "Disc1" / "track.bin").read_bytes() == b"disc-data"
