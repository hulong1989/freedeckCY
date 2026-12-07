# -*- coding: utf-8 -*-
"""云存档恢复 plan/apply 与清单/路径纯函数离线单元测试。

与 ``tests/sim/test_cloud_save_sim.py``（真实 TianyiService + 假云盘的全模拟链路）
互补，本文件只测"不覆盖用户真实存档"的安全部分：

- ``save_manifest``：标题/SteamID 匹配、``when`` 条件、占位符展开与去重；
- 云存档版本名时间解析/格式化、game-key 生成；
- 路径规范化/去重/Proton 相对路径推断/目录越界判断；
- ``plan_cloud_save_restore`` / ``apply_cloud_save_restore``：用
  ``FakeCloudSaveService``（继承真实 ``TianyiService``、不跑 ``__init__``）替换
  云盘下载、目标解析与状态落盘，真实执行计划生成、冲突统计、覆盖前备份、
  失败时已恢复计数与 playtime 合并容错。

刻意不覆盖（依赖真实状态，另行由 tests/sim 覆盖）：真实 7z 解压、天翼云下载、
``TianyiStore`` 持久化。本文件所有文件读写都落在 ``tmp_path`` 下。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

import config
import save_manifest
from tianyi_client import TianyiApiError
from tianyi_service import TianyiService

try:  # 目录越界 helper 属于阶段 1A 的拆分目标，保留两处兼容导入。
    from tianyi_service import _is_within_dir
except ImportError:  # pragma: no cover - 仅在 helper 已迁移且未 re-export 时走到
    from service_common import _is_within_dir

#: 与 tianyi_service.CLOUD_SAVE_DATE_FORMAT 一致；不直接 import 常量，
#: 避免云存档域拆分时把测试绑死在模块位置上。
_VERSION_TIME_FORMAT = "%Y%m%d_%H%M%S"


# ---------------------------------------------------------------------------
# 公共 fixture：纯函数空壳 service / manifest 清单 / 隔离的 Decky 数据目录
# ---------------------------------------------------------------------------


@pytest.fixture()
def service() -> TianyiService:
    """绕过 ``__init__`` 的空壳实例，只用于调用无状态的 helper。"""
    return TianyiService.__new__(TianyiService)


@pytest.fixture()
def isolated_send_dir(tmp_path: Path, monkeypatch) -> Path:
    """把恢复备份目录隔离到 ``tmp_path``，绝不写用户真实 ~/.local/share。"""
    send_dir = tmp_path / "decky-send"
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(send_dir))
    return send_dir


def _reset_manifest_cache(monkeypatch) -> None:
    """重置 ``save_manifest`` 的进程内清单缓存，避免用例间串数据。"""
    monkeypatch.setattr(save_manifest, "_MANIFEST_DATA", None)
    monkeypatch.setattr(save_manifest, "_MANIFEST_PATH", "")
    monkeypatch.setattr(save_manifest, "_TITLE_INDEX", {})
    monkeypatch.setattr(save_manifest, "_STEAM_INDEX", {})


_SAMPLE_MANIFEST: Dict[str, Any] = {
    "Title One": {"steam": {"id": 123456}, "files": {}},
    "Test Game": {"files": {"<winSavedGames>/TestGame/save.dat": {}}},
    "Another/Game": {"steam": {"id": 654321}, "files": {}},
}


@pytest.fixture()
def loaded_manifest(tmp_path: Path, monkeypatch) -> Dict[str, Any]:
    """写一份临时 JSON 清单并走真实 ``load_manifest`` 建索引。"""
    _reset_manifest_cache(monkeypatch)
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(_SAMPLE_MANIFEST, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("FREEDECKCY_LUDUSAVI_MANIFEST", str(manifest_file))
    data = save_manifest.load_manifest()
    assert data, "临时清单必须能被 load_manifest 读入"
    return data


# ---------------------------------------------------------------------------
# save_manifest：标题规范化 / 匹配 / when 条件 / 占位符展开
# ---------------------------------------------------------------------------


def test_manifest_normalize_title() -> None:
    assert save_manifest.normalize_title("Game: Title (2020)!") == "gametitle2020"
    assert save_manifest.normalize_title("测试 游戏 / Test") == "测试游戏test"
    assert save_manifest.normalize_title("  ") == ""
    assert save_manifest.normalize_title(None) == ""


def test_manifest_match_by_steam_id_and_titles(loaded_manifest: Dict[str, Any]) -> None:
    data = loaded_manifest

    # Steam AppID 优先命中，且返回清单里的原始条目。
    key, info = save_manifest.match_manifest(data, app_id=123456)
    assert key == "Title One"
    assert info is data["Title One"]

    # 标题匹配会先 normalize（大小写/符号/空格不影响）。
    assert save_manifest.match_manifest(data, titles=["test  game!!"])[0] == "Test Game"
    # 标题按 [/|｜丨] 拆段后逐段匹配。
    assert save_manifest.match_manifest(data, titles=["完全不同的标题/Another Game"])[0] == "Another/Game"
    # AppID 命中时优先于标题。
    assert save_manifest.match_manifest(data, titles=["Test Game"], app_id=654321)[0] == "Another/Game"

    # 空清单 / 不存在的标题都返回 ("", {})。
    assert save_manifest.match_manifest(data, titles=["No Such Game"]) == ("", {})
    assert save_manifest.match_manifest({}, titles=["Test Game"]) == ("", {})


@pytest.mark.parametrize(
    ("suffix", "use_gzip"),
    [("manifest.json", False), ("manifest.json.gz", True)],
)
def test_manifest_load_from_json_or_gz(
    tmp_path: Path, monkeypatch, suffix: str, use_gzip: bool
) -> None:
    """``load_manifest`` 同时支持明文 JSON 与随包分发的 gzip 清单。"""
    _reset_manifest_cache(monkeypatch)
    payload = {"压缩包游戏": {"steam": {"id": 777}, "files": {}}}
    target = tmp_path / suffix
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if use_gzip:
        target.write_bytes(gzip.compress(raw))
    else:
        target.write_bytes(raw)
    monkeypatch.setenv("FREEDECKCY_LUDUSAVI_MANIFEST", str(target))

    loaded = save_manifest.load_manifest()
    assert loaded == payload
    # 同名路径第二次调用命中进程内缓存，返回同一对象。
    assert save_manifest.load_manifest() is loaded
    assert save_manifest.match_manifest(loaded, app_id=777)[0] == "压缩包游戏"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ({}, True),
        ({"when": []}, True),
        ({"when": [{"os": "linux"}]}, False),
        ({"when": [{"os": "mac"}]}, False),
        ({"when": [{"os": "linux"}, {"os": "windows"}]}, True),
        ({"when": [{"os": ""}]}, True),
    ],
)
def test_manifest_when_allows_proton(value, expected: bool) -> None:
    assert save_manifest._when_allows_proton(value) is expected


def test_manifest_resolve_paths_placeholders_glob_and_dedup(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    install = tmp_path / "install"
    install.mkdir()
    user = prefix / "drive_c" / "users" / "steamuser"
    appdata_game = user / "AppData" / "Roaming" / "GameCfg"
    appdata_game.mkdir(parents=True)
    appdata_cfg = appdata_game / "settings.ini"
    appdata_cfg.write_text("[cfg]", encoding="utf-8")
    save_dir = user / "Documents" / "GameSave"
    save_dir.mkdir(parents=True)
    slot1 = save_dir / "slot1.sav"
    slot2 = save_dir / "slot2.sav"
    slot1.write_bytes(b"1")
    slot2.write_bytes(b"2")
    saved_game = user / "Saved Games" / "Game"
    saved_game.mkdir(parents=True)
    saved_file = saved_game / "save.dat"
    saved_file.write_bytes(b"saved")
    base_cfg = install / "config.ini"
    base_cfg.write_bytes(b"base")

    info = {
        "files": {
            "<winAppData>/GameCfg/settings.ini": {},
            # 同一 realpath 的第二种写法：必须被去重。
            "<winLocalAppData>/../Roaming/GameCfg/settings.ini": {},
            "<winDocuments>/GameSave/*.sav": {},
            # 只声明 os:linux 的条目在 Proton 下跳过。
            "<winSavedGames>/Game/save.dat": {"when": [{"os": "linux"}]},
            # 未知占位符 / 不存在的路径都跳过。
            "<unknown>/missing.bin": {},
            "<winDocuments>/GameSave/not-there.sav": {},
            "<base>/config.ini": {},
        }
    }
    paths = save_manifest.resolve_manifest_paths(
        info, prefix_dir=str(prefix), install_dir=str(install)
    )
    resolved = {os.path.realpath(path) for path in paths}
    assert os.path.realpath(str(appdata_cfg)) in resolved
    assert os.path.realpath(str(slot1)) in resolved
    assert os.path.realpath(str(slot2)) in resolved
    assert os.path.realpath(str(base_cfg)) in resolved
    # when 条件不满足，不能把 <winSavedGames> 的路径带出来。
    assert os.path.realpath(str(saved_file)) not in resolved
    # 两个模板指向同一 realpath 时只保留一份。
    assert [os.path.realpath(path) for path in paths].count(os.path.realpath(str(appdata_cfg))) == 1
    assert {os.path.basename(path) for path in paths} == {
        "settings.ini",
        "slot1.sav",
        "slot2.sav",
        "config.ini",
    }
    # 空 prefix / install 直接返回空列表。
    assert save_manifest.resolve_manifest_paths(info, prefix_dir="", install_dir=str(install)) == []
    assert save_manifest.resolve_manifest_paths(info, prefix_dir=str(prefix), install_dir="") == []
    assert save_manifest.resolve_manifest_paths({}, prefix_dir=str(prefix), install_dir=str(install)) == []


# ---------------------------------------------------------------------------
# 云存档版本名 / 时间 / game-key
# ---------------------------------------------------------------------------


def _expected_version_ts(stem: str) -> int:
    return int(time.mktime(time.strptime(stem, _VERSION_TIME_FORMAT)))


def test_parse_cloud_save_version_timestamp(service: TianyiService) -> None:
    expected = _expected_version_ts("20260115_123456")
    assert expected > 0
    assert service._parse_cloud_save_version_timestamp("20260115_123456") == expected
    assert service._parse_cloud_save_version_timestamp("20260115_123456.7z") == expected
    assert service._parse_cloud_save_version_timestamp("  20260115_123456.7Z  ") == expected


@pytest.mark.parametrize(
    "version_name",
    [
        "",
        "   ",
        None,
        "abc",
        "20260115_123456 extra",
        "2026-01-15_12-34-56",
        "20260115_12345",
        "20260115_1234567",
        "20260115_123456.7z.bak",
        "20261340_123456",
        "20260115_250000",
    ],
)
def test_parse_cloud_save_version_timestamp_invalid(
    service: TianyiService, version_name
) -> None:
    assert service._parse_cloud_save_version_timestamp(version_name) == 0


@pytest.mark.parametrize(
    ("timestamp", "fallback", "expected"),
    [
        (1768490096, "fallback", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1768490096))),
        ("1768490096", "fallback", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1768490096))),
        (0, "fallback", "fallback"),
        (-100, "fallback", "fallback"),
        (None, "fallback", "fallback"),
        ("abc", "fallback", "fallback"),
        (None, None, ""),
    ],
)
def test_format_cloud_save_version_time(service: TianyiService, timestamp, fallback, expected: str) -> None:
    assert service._format_cloud_save_version_time(timestamp, fallback) == expected


def test_build_cloud_save_game_key(service: TianyiService) -> None:
    assert service._build_cloud_save_game_key("Game: 01!", "任意标题") == "game_01"
    assert service._build_cloud_save_game_key("", "My Game") == "my_game"
    # game_id / game_title 都为空：退化为带时间戳的稳定前缀。
    fallback = service._build_cloud_save_game_key("", "")
    assert fallback.startswith("game_")
    assert int(fallback[len("game_"):]) > 0


# ---------------------------------------------------------------------------
# 路径规范化 / 去重 / Proton 相对路径 / 目录越界
# ---------------------------------------------------------------------------


def test_normalize_dir_path_and_existing_dir(tmp_path: Path, service: TianyiService) -> None:
    directory = tmp_path / "saves"
    directory.mkdir()
    assert service._normalize_dir_path("   ") == ""
    assert service._normalize_dir_path(str(directory) + os.sep) == os.path.realpath(str(directory))
    assert service._normalize_dir_path(os.path.join(str(directory), "..", "other")) == os.path.realpath(
        str(tmp_path / "other")
    )
    assert service._normalize_dir_path("~") == os.path.realpath(os.path.expanduser("~"))

    assert service._normalize_existing_dir(str(directory)) == os.path.realpath(str(directory))
    assert service._normalize_existing_dir(str(tmp_path / "missing")) == ""
    file_path = directory / "save.dat"
    file_path.write_bytes(b"x")
    assert service._normalize_existing_dir(str(file_path)) == ""


def test_dedupe_paths_compacts_and_filters(tmp_path: Path, service: TianyiService) -> None:
    root = tmp_path / "root"
    child = root / "child"
    other = tmp_path / "other"
    child.mkdir(parents=True)
    other.mkdir()

    # 重复项 + 被子目录覆盖 + 空字符串：只保留父目录。
    compacted = service._dedupe_paths(
        [str(child), str(root), str(child), "", str(root) + os.sep]
    )
    assert compacted == [os.path.realpath(str(root))]

    # 互不覆盖的目录都保留；require_existing=True 过滤掉不存在的路径。
    kept = service._dedupe_paths(
        [str(root), str(other), str(tmp_path / "missing")], require_existing=True
    )
    assert {os.path.realpath(path) for path in kept} == {
        os.path.realpath(str(root)),
        os.path.realpath(str(other)),
    }
    assert service._dedupe_existing_paths([str(tmp_path / "missing")]) == []

    # 上限 24 条（CLOUD_SAVE_MAX_SOURCE_PATHS），避免一次上传打包过多目录。
    many = tmp_path / "many"
    many.mkdir()
    candidates: List[str] = []
    for index in range(26):
        directory = many / f"d{index:02d}"
        directory.mkdir()
        candidates.append(str(directory))
    capped = service._dedupe_paths(candidates)
    assert len(capped) == 24


@pytest.mark.parametrize(
    ("source_path", "archive_rel_path", "expected"),
    [
        (
            "/prefix/drive_c/users/steamuser/Documents/My Games/Demo/save.dat",
            "",
            "Documents/My Games/Demo/save.dat",
        ),
        (
            "/prefix/drive_c/users/steamuser/AppData/Roaming/Demo/save.dat",
            "",
            "AppData/Roaming/Demo/save.dat",
        ),
        (
            "/prefix/drive_c/users/steamuser/Saved Games/Demo/x.sav",
            "",
            "Saved Games/Demo/x.sav",
        ),
        # source_path 无法推断时回退 archive_rel_path。
        ("/prefix/drive_c/ProgramData/Demo", "AppData/Local/Demo/config.ini", "AppData/Local/Demo/config.ini"),
        ("/prefix/drive_c/ProgramData/Demo", "", ""),
        ("", "", ""),
    ],
)
def test_extract_proton_relative_path(
    service: TianyiService, source_path: str, archive_rel_path: str, expected: str
) -> None:
    assert (
        service._extract_proton_relative_path(
            source_path=source_path, archive_rel_path=archive_rel_path
        )
        == expected
    )


def test_is_within_dir_boundaries(tmp_path: Path) -> None:
    base = tmp_path / "a" / "b"
    base.mkdir(parents=True)
    child = base / "child"
    child.mkdir()
    # startswith 陷阱：/a/bc 不是 /a/b 的子路径。
    sibling = tmp_path / "a" / "bc"
    sibling.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    assert _is_within_dir(str(base), str(base)) is True
    assert _is_within_dir(str(child), str(base)) is True
    assert _is_within_dir(str(child / "save.dat"), str(base)) is True
    assert _is_within_dir(str(sibling), str(base)) is False
    assert _is_within_dir(os.path.join(str(base), "..", "outside"), str(base)) is False
    assert _is_within_dir(str(outside), str(base)) is False
    assert _is_within_dir("", str(base)) is False


# ---------------------------------------------------------------------------
# plan / apply 测试替身
# ---------------------------------------------------------------------------


class _FakeStore:
    """只实现 plan/apply 用到的 store 协作面。"""

    def __init__(self) -> None:
        self.login = type("Login", (), {"cookie": "UID=fake-cookie"})()
        self.installed_games: List[Any] = []
        self.last_results: List[Dict[str, Any]] = []
        self.save_calls = 0

    def set_cloud_save_restore_last_result(self, payload: Dict[str, Any]) -> None:
        self.last_results.append(dict(payload))

    def save(self) -> None:
        self.save_calls += 1


class FakeCloudSaveService(TianyiService):
    """plan/apply 的假 service：真实业务方法 + 假云盘下载/目标解析/状态落盘。

    不调用 ``TianyiService.__init__``，因此不会创建真实 store、aria2 或网络客户端；
    ``plan_cloud_save_restore`` / ``apply_cloud_save_restore`` 仍执行生产代码。
    """

    def __init__(
        self,
        tmp_path: Path,
        *,
        entries: Sequence[Dict[str, Any]],
        extract_dir: Path,
        manifest: Optional[Dict[str, Any]] = None,
        compat_user_dir: str = "",
        target_candidates: Sequence[str] = (),
        login_ok: bool = True,
    ) -> None:
        self.store = _FakeStore()
        self._cloud_save_restore_lock = asyncio.Lock()
        self._cloud_save_restore_plan: Dict[str, Any] = {}
        self._cloud_save_restore_state: Dict[str, Any] = {}
        self.tmp_path = Path(tmp_path)
        self.extract_dir = Path(extract_dir)
        self.manifest = dict(manifest or {})
        self.entries = [dict(item) for item in entries]
        self.compat_user_dir = str(compat_user_dir or "")
        self.target_candidates = [str(item) for item in target_candidates]
        self.login_ok = bool(login_ok)

        self.download_calls: List[Dict[str, Any]] = []
        self.state_updates: List[Dict[str, Any]] = []
        self.cleanup_calls: List[str] = []
        self.target_calls: List[Dict[str, Any]] = []
        self.emulator_plan_calls: List[Dict[str, Any]] = []
        self.playtime_calls: List[Dict[str, Any]] = []
        self.prune_calls = 0
        self.playtime_error: Optional[Exception] = None

        # 假下载结果：只含 plan 需要的字段，不产生真实归档/解压。
        self.bundle: Dict[str, Any] = {
            "temp_dir": str(self.tmp_path / "restore-temp"),
            "archive_path": str(self.tmp_path / "restore-temp" / "version.7z"),
            "extract_dir": str(self.extract_dir),
            "manifest": self.manifest,
            "entries": self.entries,
            "version_name": "20260115_123456.7z",
            "game_key": "demo",
        }

    # -- 被替换的协作面 -------------------------------------------------
    async def check_login_state(self):
        return (self.login_ok, "fake-user", "ok" if self.login_ok else "未登录")

    async def _download_and_extract_cloud_restore_version(
        self, *, cookie: str, game_key: str, version_name: str
    ) -> Dict[str, Any]:
        self.download_calls.append(
            {"cookie": cookie, "game_key": game_key, "version_name": version_name}
        )
        return dict(self.bundle)

    def _resolve_current_compat_user_dir(self, game_id: str) -> str:
        return self.compat_user_dir

    def _resolve_cloud_restore_target_candidates(self, **kwargs) -> Dict[str, Any]:
        self.target_calls.append(dict(kwargs))
        return {"candidates": list(self.target_candidates), "diagnostics": {}}

    async def _plan_emulator_save_restore(self, **kwargs) -> Dict[str, Any]:
        self.emulator_plan_calls.append(dict(kwargs))
        return {
            "accepted": True,
            "reason": "",
            "plan_id": "emu-plan",
            "restorable_files": len(kwargs.get("entries") or []),
        }

    async def _set_cloud_save_restore_state(self, **patch: Any) -> Dict[str, Any]:
        self.state_updates.append(dict(patch))
        self._cloud_save_restore_state.update(patch)
        return dict(self._cloud_save_restore_state)

    async def _clear_cloud_save_restore_plan(self) -> None:
        plan = dict(self._cloud_save_restore_plan or {})
        self._cloud_save_restore_plan = {}
        self._cleanup_cloud_save_temp_paths(list(plan.get("temp_paths") or []))

    def _cleanup_cloud_save_temp_paths(self, temp_paths: Sequence[str]) -> None:
        self.cleanup_calls.extend(str(item) for item in list(temp_paths or []))

    async def _merge_cloud_restore_playtime(self, **kwargs) -> Dict[str, Any]:
        self.playtime_calls.append(dict(kwargs))
        if self.playtime_error is not None:
            raise self.playtime_error
        return {"merged": True, "reason": "", "message": "已合并云端游玩时长"}

    def _prune_cloud_save_backups(self, keep: int = 10) -> None:
        self.prune_calls += 1


_DOCS_SAVE_REL = os.path.join("drive_c", "users", "steamuser", "Documents", "My Games", "DemoGame")


def _make_demo_service(
    tmp_path: Path,
    *,
    with_conflict: bool = False,
    manifest: Optional[Dict[str, Any]] = None,
    login_ok: bool = True,
):
    """构造带一个 PC 存档项的假 service；返回 (service, compat, extract, 目标文件)。"""
    compat = tmp_path / "compat"
    compat.mkdir(parents=True, exist_ok=True)
    extract = tmp_path / "extract"
    extract.mkdir(parents=True, exist_ok=True)
    cloud_file = extract / "DemoGame" / "save.dat"
    cloud_file.parent.mkdir(parents=True, exist_ok=True)
    cloud_file.write_bytes(b"cloud-v2")

    entry = {
        "entry_id": "e1",
        "entry_name": "DemoGame",
        "archive_rel_path": "DemoGame",
        "source_path": str(compat / _DOCS_SAVE_REL),
    }
    target_file = compat / "Documents" / "My Games" / "DemoGame" / "save.dat"
    if with_conflict:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(b"local-v1")

    service = FakeCloudSaveService(
        tmp_path,
        entries=[entry],
        extract_dir=extract,
        manifest=manifest if manifest is not None else {"playtime": {"seconds": 120}},
        compat_user_dir=str(compat),
        login_ok=login_ok,
    )
    return service, compat, extract, target_file


async def _plan(service: FakeCloudSaveService, **overrides) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "game_id": "demo-1",
        "game_key": "demo",
        "game_title": "Demo Game",
        "version_name": "20260115_123456.7z",
        "selected_entry_ids": [],
    }
    params.update(overrides)
    return await service.plan_cloud_save_restore(**params)


async def _apply(service: FakeCloudSaveService, plan_id: str, confirm: bool = False) -> Dict[str, Any]:
    return await service.apply_cloud_save_restore(plan_id=plan_id, confirm_overwrite=confirm)


# ---------------------------------------------------------------------------
# plan_cloud_save_restore
# ---------------------------------------------------------------------------


def test_plan_infers_target_from_manifest_path(tmp_path: Path, isolated_send_dir: Path) -> None:
    async def scenario() -> None:
        service, compat, _extract, target_file = _make_demo_service(tmp_path)

        plan = await _plan(service)
        assert plan["accepted"] is True, plan
        assert plan["selected_target_dir"] == str(compat)
        assert plan["selected_entry_ids"] == ["e1"]
        assert plan["restorable_files"] == 1
        assert plan["restorable_entries"] == 1
        # 没有已存在的同名存档 → 不需要用户确认覆盖。
        assert plan["requires_confirmation"] is False
        assert plan["conflict_count"] == 0
        assert len(service.download_calls) == 1

        # 计划内部保存 copy_pairs：源在解压目录，目标由 manifest source_path 推断。
        stored = service._cloud_save_restore_plan
        assert stored["game_id"] == "demo-1"
        src, dst = stored["copy_pairs"][0]
        assert _is_within_dir(src, str(_extract)) is True
        assert os.path.normcase(os.path.realpath(dst)) == os.path.normcase(str(target_file))

        # 再次规划会清掉旧计划的临时目录。
        first_plan_id = plan["plan_id"]
        second = await _plan(service)
        assert second["accepted"] is True
        assert second["plan_id"] != first_plan_id
        assert service.bundle["temp_dir"] in service.cleanup_calls
        assert len(service.download_calls) == 2

    asyncio.run(scenario())


def test_plan_filters_selected_entries_and_rejects_escape(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        compat = tmp_path / "compat"
        compat.mkdir()
        extract = tmp_path / "extract"
        extract.mkdir()
        # 正常项：归档内目录层 + 可恢复文件。
        good_file = extract / "Good" / "save.dat"
        good_file.parent.mkdir()
        good_file.write_bytes(b"good")
        # 逃逸项：archive_rel_path 用 ../ 指向解压目录之外，必须被拒绝。
        escaped_file = tmp_path / "escaped.txt"
        escaped_file.write_bytes(b"must-not-restore")

        good_entry = {
            "entry_id": "good",
            "entry_name": "Good",
            "archive_rel_path": "Good",
            "source_path": str(compat / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Good"),
        }
        escape_entry = {
            "entry_id": "escape",
            "entry_name": "escape",
            "archive_rel_path": "../escaped.txt",
            "source_path": "",
        }
        unselected_entry = {
            "entry_id": "other",
            "entry_name": "Other",
            "archive_rel_path": "Other",
            "source_path": str(compat / "drive_c" / "users" / "steamuser" / "Saved Games" / "Other"),
        }
        service = FakeCloudSaveService(
            tmp_path,
            entries=[good_entry, escape_entry, unselected_entry],
            extract_dir=extract,
            target_candidates=[str(tmp_path / "target")],
        )

        plan = await _plan(service, selected_entry_ids=["good", "escape"])
        assert plan["accepted"] is True, plan
        assert plan["selected_entry_ids"] == ["good", "escape"]
        assert plan["restorable_files"] == 1
        assert [item["entry_id"] for item in plan["available_entries"]] == ["good", "escape", "other"]
        stored = service._cloud_save_restore_plan
        assert [item["entry_id"] for item in stored["plan_items"]] == ["good"]
        # 逃逸文件（真实存在）也绝不能进入复制计划。
        assert all(
            os.path.normcase(src) != os.path.normcase(str(escaped_file))
            for src, _dst in stored["copy_pairs"]
        )

    asyncio.run(scenario())


def test_plan_counts_conflicts_and_requires_confirmation(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, _compat, _extract, target_file = _make_demo_service(tmp_path, with_conflict=True)
        plan = await _plan(service)
        assert plan["accepted"] is True, plan
        assert plan["requires_confirmation"] is True
        assert plan["conflict_count"] == 1
        assert [os.path.normcase(item) for item in plan["conflict_samples"]] == [
            os.path.normcase(os.path.realpath(str(target_file)))
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["not_found", "selection_required"])
def test_plan_target_resolution_failures(
    tmp_path: Path, isolated_send_dir: Path, case: str
) -> None:
    async def scenario() -> None:
        extract = tmp_path / "extract"
        extract.mkdir()
        entry = {"entry_id": "e1", "entry_name": "DemoGame", "archive_rel_path": "DemoGame", "source_path": ""}
        if case == "not_found":
            service = FakeCloudSaveService(tmp_path, entries=[entry], extract_dir=extract)
        else:
            service = FakeCloudSaveService(
                tmp_path,
                entries=[entry],
                extract_dir=extract,
                target_candidates=[str(tmp_path / "target-a"), str(tmp_path / "target-b")],
            )

        plan = await _plan(service)
        assert plan["accepted"] is False
        if case == "not_found":
            assert plan["reason"] == "target_not_found"
            assert plan["target_candidates"] == []
        else:
            assert plan["reason"] == "target_selection_required"
            assert len(plan["target_candidates"]) == 2
        # 失败/待选择路径也要清理已下载解压的临时目录。
        assert service.bundle["temp_dir"] in service.cleanup_calls

    asyncio.run(scenario())


def test_plan_requires_login_and_version(tmp_path: Path) -> None:
    async def scenario() -> None:
        extract = tmp_path / "extract"
        extract.mkdir()
        service = FakeCloudSaveService(
            tmp_path, entries=[], extract_dir=extract, login_ok=False
        )
        with pytest.raises(TianyiApiError, match="未登录"):
            await _plan(service)

        service.login_ok = True
        with pytest.raises(TianyiApiError, match="版本"):
            await _plan(service, version_name="")
        # 两个校验都在下载之前完成，不能产生副作用。
        assert service.download_calls == []

    asyncio.run(scenario())


def test_plan_dispatches_emulator_strategy(tmp_path: Path) -> None:
    async def scenario() -> None:
        extract = tmp_path / "extract"
        extract.mkdir()
        entries = [{"entry_id": "e1", "entry_name": "PSP", "archive_rel_path": "", "source_path": ""}]
        service = FakeCloudSaveService(
            tmp_path,
            entries=entries,
            extract_dir=extract,
            manifest={"source_strategy": "emulator_saves"},
        )
        plan = await _plan(service)
        assert plan["plan_id"] == "emu-plan"
        assert len(service.emulator_plan_calls) == 1
        assert service.emulator_plan_calls[0]["selected_ids"] == ["e1"]
        # 非模拟器路径的 copy plan 不应被调用（返回的是模拟器分支结果）。
        assert service._cloud_save_restore_plan == {}

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# apply_cloud_save_restore
# ---------------------------------------------------------------------------


def test_plan_then_apply_roundtrip(tmp_path: Path, isolated_send_dir: Path) -> None:
    async def scenario() -> None:
        service, _compat, _extract, target_file = _make_demo_service(tmp_path)
        plan = await _plan(service)
        assert plan["requires_confirmation"] is False

        result = await _apply(service, plan["plan_id"])
        assert result["status"] == "success", result
        assert result["restored_files"] == 1
        assert result["restored_entries"] == 1
        assert result["backed_up_files"] == 0
        assert result["results"][0]["status"] == "restored"
        # playtime 从 manifest 传进合并逻辑（合并实现由真实代码之外的 _merge 负责）。
        assert service.playtime_calls[0]["manifest_playtime"]["seconds"] == 120
        assert result["diagnostics"]["playtime_merge"]["merged"] is True

        # 目标文件被真实写入（仅落在 tmp_path 下）。
        assert target_file.read_bytes() == b"cloud-v2"
        # 没有旧存档 → 不备份、不裁剪。
        assert not isolated_send_dir.exists()
        assert service.prune_calls == 0
        # 最后一次结果持久化 + 计划清理。
        assert service.store.last_results[-1]["status"] == "success"
        assert service._cloud_save_restore_plan == {}

    asyncio.run(scenario())


def test_apply_cancels_without_confirmation_then_backs_up_on_confirm(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, _compat, _extract, target_file = _make_demo_service(tmp_path, with_conflict=True)

        plan = await _plan(service)
        assert plan["requires_confirmation"] is True
        cancelled = await _apply(service, plan["plan_id"], confirm=False)
        assert cancelled["status"] == "cancelled"
        assert cancelled["reason"] == "user_cancelled"
        assert cancelled["restored_files"] == 0
        # 未确认时绝对不能动本地存档。
        assert target_file.read_bytes() == b"local-v1"
        assert service.store.last_results[-1]["status"] == "cancelled"

        # 重新规划并确认覆盖：旧内容先备份，再写入云端内容。
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"], confirm=True)
        assert result["status"] == "success", result
        assert result["backed_up_files"] == 1
        assert result["restored_files"] == 1
        assert result["backup_suffix"].startswith("cloud-save-")
        assert target_file.read_bytes() == b"cloud-v2"

        backup_dir = Path(result["backup_dir"])
        backup_files = [path for path in backup_dir.rglob("*") if path.is_file()]
        assert [path.read_bytes() for path in backup_files] == [b"local-v1"]
        # 备份命名带时间戳后缀，便于人工回溯。
        assert backup_files[0].name.endswith("_save.dat")
        assert service.prune_calls == 1

    asyncio.run(scenario())


def test_apply_partial_failure_counts_restored_and_rejects_unknown_plan(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        extract = tmp_path / "extract"
        extract.mkdir()
        service = FakeCloudSaveService(tmp_path, entries=[], extract_dir=extract)

        src_ok = tmp_path / "src" / "ok.bin"
        src_ok.parent.mkdir()
        src_ok.write_bytes(b"new")
        src_missing = tmp_path / "src" / "missing.bin"
        dst_ok = tmp_path / "dst" / "ok.bin"
        dst_missing = tmp_path / "dst" / "missing.bin"
        service._cloud_save_restore_plan = {
            "plan_id": "plan-partial",
            "copy_pairs": [[str(src_ok), str(dst_ok)], [str(src_missing), str(dst_missing)]],
            "plan_items": [{"entry_id": "e1", "entry_name": "DemoGame", "file_count": 2}],
            "requires_confirmation": False,
            "target_dir": str(tmp_path / "dst"),
            "game_id": "demo-1",
            "game_key": "demo",
            "game_title": "Demo Game",
            "version_name": "20260115_123456.7z",
            "selected_entry_ids": ["e1"],
            "manifest_playtime": {},
        }

        result = await _apply(service, "plan-partial", confirm=False)
        assert result["status"] == "failed"
        assert result["reason"] == "apply_failed"
        # 失败时如实上报"已经恢复的 1 个文件"。
        assert result["restored_files"] == 1
        assert "1/2" in result["message"]
        assert dst_ok.read_bytes() == b"new"
        assert not dst_missing.exists()
        assert service.store.last_results[-1]["status"] == "failed"
        # 失败后 finally 也会清理计划。
        assert service._cloud_save_restore_plan == {}

        # 计划不存在 / plan_id 为空都直接报错，不触碰文件。
        with pytest.raises(TianyiApiError, match="恢复计划"):
            await _apply(service, "not-exist", confirm=True)
        with pytest.raises(TianyiApiError, match="plan_id"):
            await service.apply_cloud_save_restore(plan_id="  ", confirm_overwrite=True)

    asyncio.run(scenario())


def test_apply_tolerates_playtime_merge_failure(tmp_path: Path, isolated_send_dir: Path) -> None:
    async def scenario() -> None:
        extract = tmp_path / "extract"
        extract.mkdir()
        service = FakeCloudSaveService(tmp_path, entries=[], extract_dir=extract)
        src = tmp_path / "src.bin"
        src.write_bytes(b"cloud")
        dst = tmp_path / "target" / "save.bin"
        service._cloud_save_restore_plan = {
            "plan_id": "plan-playtime",
            "copy_pairs": [[str(src), str(dst)]],
            "plan_items": [],
            "requires_confirmation": False,
            "target_dir": str(tmp_path / "target"),
            "game_id": "demo-1",
            "game_key": "demo",
            "game_title": "Demo Game",
            "version_name": "20260115_123456.7z",
            "selected_entry_ids": [],
            "manifest_playtime": {"seconds": 60},
        }
        service.playtime_error = RuntimeError("playtime boom")

        result = await _apply(service, "plan-playtime", confirm=False)
        # playtime 合并失败不影响存档恢复成功，但要在 diagnostics 里留痕。
        assert result["status"] == "success", result
        assert dst.read_bytes() == b"cloud"
        assert result["diagnostics"]["playtime_merge"]["reason"] == "playtime_merge_failed"

    asyncio.run(scenario())
