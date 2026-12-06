"""local_import（本地 ROM/游戏导入中心纯后端）单元测试。

全部离线：使用 tmp_path 临时目录，不联网、不依赖 Decky 运行时、不读写用户目录。
覆盖点：
  - 扩展名/目录名平台识别（含 .iso/.cue/.chd/.bin 多候选消歧、压缩包、.rvz）；
  - 目录扫描（嵌套/深度上限/隐藏与系统目录/符号链接/文件数上限/权限错误）；
  - 标题清洗与目录匹配（game_id 精确、括号/版本/区号、中英文别名、平台加权）；
  - 去重（ROM 路径 / 规范化标题 / Steam appid / 多碟不误杀）；
  - 导入计划输出（字段、totals、errors、JSON-safe、截断、路径安全）；
  - plan_to_install_records（只转换不写盘、跳过重复/不支持项、稳定 local id）；
  - 纯标准库约束（import 本模块不会拉进 decky / emulator_manager / config）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import local_import
from local_import import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_FILES,
    DUPLICATE_ROM_PATH,
    DUPLICATE_STEAM_APPID,
    DUPLICATE_TITLE,
    MATCH_THRESHOLD,
    REASON_MATCHED,
    REASON_UNMATCHED,
    REASON_UNSUPPORTED,
    SUPPORTED_PLATFORMS,
    EmulatorInfo,
    build_import_plan,
    dedupe_local,
    detect_emulator,
    detect_platform,
    extract_title,
    identify_file,
    match_catalog,
    plan_to_install_records,
    scan_roots,
)

# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------


def _real(path) -> str:
    """与 scan_roots 一致的 realpath（macOS tmp_path 可能带 /var -> /private/var 链接）。"""
    return os.path.realpath(str(path))


def _write(path: Path, data: bytes = b"x" * 16) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _entry(game_id: str = "1", title: str = "Game", platform: str = "gba", **extra):
    """目录条目（dict 形式，兼容 GameCatalogEntry 字段名）。"""
    entry = {"game_id": game_id, "title": title, "platform": platform, "steam_appid": 0}
    entry.update(extra)
    return entry


def _install(game_id: str = "installed-1", title: str = "Installed", **extra):
    """已安装记录（dict 形式，兼容 TianyiInstalledGame 字段名）。"""
    record = {
        "game_id": game_id,
        "game_title": title,
        "install_path": "",
        "source_path": "",
        "status": "installed",
        "size_bytes": 0,
        "steam_app_id": 0,
        "platform": "pc",
        "emulator": "",
        "rom_path": "",
    }
    record.update(extra)
    return record


@pytest.fixture()
def rom_tree(tmp_path: Path) -> Path:
    """基础 ROM 目录树。"""
    root = tmp_path / "roms"
    _write(root / "gba" / "Pokemon Emerald (USA).gba")
    _write(root / "gba" / "notes.txt")
    _write(root / "psp" / "Portable Adventure.iso")
    _write(root / "ps2" / "Console Quest.iso")
    _write(root / "ps1" / "Legacy Saga (Disc 1).cue")
    _write(root / "ps1" / "Legacy Saga (Disc 1).bin")
    _write(root / "ps1" / "Legacy Saga (Disc 2).cue")
    _write(root / "ps1" / "Legacy Saga (Disc 2).bin")
    _write(root / "archive" / "Pack.zip")
    _write(root / "unsupported" / "Wii Game.rvz")
    _write(root / "docs" / "readme.txt")
    _write(root / ".git" / "evil.gba")
    return root


# ---------------------------------------------------------------------------
# 模块约束
# ---------------------------------------------------------------------------


def test_module_import_is_pure_stdlib(repo_root: Path) -> None:
    """import local_import 不应拉入 decky / emulator_manager / config（纯后端）。"""
    code = (
        "import sys\n"
        "sys.path.insert(0, 'py_modules')\n"
        "import local_import\n"
        "assert 'decky' not in sys.modules, 'local_import must not import decky'\n"
        "assert 'emulator_manager' not in sys.modules, 'emulator_manager must be lazy'\n"
        "assert 'config' not in sys.modules, 'local_import must not import config'\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_supported_platforms_exact_set() -> None:
    assert set(SUPPORTED_PLATFORMS) == {
        "gba",
        "psp",
        "nds",
        "ps1",
        "fc",
        "md",
        "3ds",
        "ps2",
        "ps3",
        "switch",
        "pc",
    }
    assert len(SUPPORTED_PLATFORMS) == 11


# ---------------------------------------------------------------------------
# 平台识别：扩展名
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Pokemon.gba", "gba"),
        ("Pokemon.agb", "gba"),
        ("Tetris.gb", "gba"),
        ("Tetris.gbc", "gba"),
        ("Game.cso", "psp"),
        ("Game.pbp", "psp"),
        ("Game.nds", "nds"),
        ("Game.dsi", "nds"),
        ("Game.nes", "fc"),
        ("Game.fds", "fc"),
        ("Game.sfc", "fc"),
        ("Game.smc", "fc"),
        ("Sonic.md", "md"),
        ("Sonic.gen", "md"),
        ("Sonic.smd", "md"),
        ("Game.3ds", "3ds"),
        ("Game.cia", "3ds"),
        ("Game.cci", "3ds"),
        ("Game.pkg", "ps3"),
        ("Game.self", "ps3"),
        ("Game.nsp", "switch"),
        ("Game.xci", "switch"),
        ("Pack.zip", "pc"),
        ("Pack.7z", "pc"),
        ("Game.txt", ""),
        ("Game.part", ""),
        ("Game.tmp", ""),
        ("Game.crdownload", ""),
    ],
)
def test_extension_platform_detection(filename: str, expected: str) -> None:
    assert detect_platform(f"/roms/library/{filename}") == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Game.iso", "ps2"),  # 多候选默认 PS2
        ("Game.cue", "ps1"),
        ("Game.chd", "ps1"),
        ("Game.bin", "md"),
        ("Game.pbp", "psp"),
        ("Game.elf", "psp"),
    ],
)
def test_ambiguous_extension_defaults(filename: str, expected: str) -> None:
    assert detect_platform(f"/roms/flat/{filename}") == expected


def test_directory_name_hints_resolve_ambiguous_extensions(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    cases = {
        "PSP Games/Game.iso": "psp",
        "PS2/Game.iso": "ps2",
        "PS3/Game.iso": "ps3",
        "PlayStation/Game.iso": "ps1",
        "PS1/Game.chd": "ps1",
        "PS2/Game.chd": "ps2",
        "Mega Drive/Roms/Game.bin": "md",
        "Nintendo Switch/Game.iso": "ps2",  # 提示不属于 .iso 候选 -> 回落默认
    }
    for relative, expected in cases.items():
        path = root / relative
        assert detect_platform(str(path), root=str(root)) == expected, relative


def test_root_basename_and_filename_hints(tmp_path: Path) -> None:
    # 根目录本身叫 "PS2 Games" 时，直接放里面的 .iso 也应识别为 ps2
    root = tmp_path / "PS2 Games"
    iso = _write(root / "Some Game.iso")
    assert detect_platform(str(iso), root=str(root)) == "ps2"
    # 文件名里的平台提示也能消歧
    hinted = str(tmp_path / "unknown" / "Game (PSP).iso")
    assert detect_platform(hinted) == "psp"


def test_bin_uses_cue_sibling(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    bin_path = _write(root / "flat" / "Racing.bin")
    assert detect_platform(str(bin_path)) == "md"
    assert detect_platform(str(bin_path), siblings=["racing.cue"]) == "ps1"
    ps2_dir = root / "PS2"
    ps2_bin = _write(ps2_dir / "Racing.bin")
    assert detect_platform(str(ps2_bin), root=str(root), siblings=["racing.cue"]) == "ps2"


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("GBA/Pokemon.zip", "gba"),
        ("Switch/Mario.7z", "switch"),
        ("Mega Drive/Sonic.zip", "md"),
        ("flat/Pack.zip", "pc"),
    ],
)
def test_archive_platform_from_directory_name(tmp_path: Path, relative: str, expected: str) -> None:
    root = tmp_path / "roms"
    path = root / relative
    assert detect_platform(str(path), root=str(root)) == expected


def test_rvz_is_recognized_but_unsupported() -> None:
    info = identify_file("/roms/wii/Zelda.rvz")
    assert info["recognized"] is True
    assert info["platform"] == ""
    assert info["supported"] is False
    assert info["platform_candidates"] == []
    assert info["emulator"] == ""
    # 非游戏扩展名完全不应识别
    assert identify_file("/roms/wii/notes.txt")["recognized"] is False


def test_identify_file_reports_known_platform(tmp_path: Path) -> None:
    path = _write(tmp_path / "roms" / "gba" / "Pokemon Emerald (USA).gba")
    info = identify_file(str(path), root=str(tmp_path / "roms"))
    assert info["platform"] == "gba"
    assert info["supported"] is True
    assert info["title"] == "Pokemon Emerald"
    assert info["emulator"] == "mgba"
    assert info["emulator_name"]
    json.dumps(info)  # JSON-safe


# ---------------------------------------------------------------------------
# 标题清洗
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Pokemon_Emerald (USA) [Rev 1].gba", "Pokemon Emerald"),
        ("Chrono Trigger (Japan) v1.2.sfc", "Chrono Trigger"),
        ("Pokemon.Emerald.USA.gba", "Pokemon Emerald"),
        ("Final Fantasy VII (Disc 2).cue", "Final Fantasy VII (Disc 2)"),
        ("Dr. Mario (USA).nes", "Dr. Mario"),
        ("Sonic the Hedgehog - (Europe).md", "Sonic the Hedgehog"),
        ("Pokemon Emerald.gba", "Pokemon Emerald"),
        ("", ""),
    ],
)
def test_extract_title(raw: str, expected: str) -> None:
    assert extract_title(raw) == expected


def test_extract_title_handles_paths() -> None:
    assert extract_title("/roms/gba/Pokemon Emerald (USA).gba") == "Pokemon Emerald"
    assert extract_title("C:\\roms\\ps2\\Shadow (Europe).iso") == "Shadow"


# ---------------------------------------------------------------------------
# 目录扫描
# ---------------------------------------------------------------------------


def test_scan_roots_nested_sorted_and_fields(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    first = _write(root / "a.gba", b"a" * 10)
    second = _write(root / "sub" / "b.nes", b"b" * 20)
    third = _write(root / "sub" / "deeper" / "c.sfc", b"c" * 30)

    files = scan_roots([str(root)])

    assert [item["path"] for item in files] == sorted(
        [_real(first), _real(second), _real(third)]
    )
    by_name = {item["name"]: item for item in files}
    assert by_name["a.gba"]["extension"] == ".gba"
    assert by_name["a.gba"]["size_bytes"] == 10
    assert by_name["a.gba"]["root"] == _real(root)
    assert all(item["mtime"] >= 0 for item in files)
    json.dumps(files)  # JSON-safe


def test_scan_roots_respects_max_depth(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    _write(root / "level0.gba")
    _write(root / "a" / "level1.gba")
    _write(root / "a" / "b" / "level2.gba")

    depth0 = {item["name"] for item in scan_roots([str(root)], max_depth=0)}
    depth1 = {item["name"] for item in scan_roots([str(root)], max_depth=1)}
    default_depth = {item["name"] for item in scan_roots([str(root)])}

    assert depth0 == {"level0.gba"}
    assert depth1 == {"level0.gba", "level1.gba"}
    assert {"level0.gba", "level1.gba", "level2.gba"} <= default_depth
    assert DEFAULT_MAX_DEPTH >= 2


def test_scan_roots_skips_hidden_system_dirs_and_ignored_files(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    _write(root / ".git" / "x.gba")
    _write(root / ".hidden" / "x.gba")
    _write(root / "__MACOSX" / "x.gba")
    _write(root / "System Volume Information" / "x.gba")
    _write(root / "#recycle" / "x.gba")
    _write(root / "@eaDir" / "x.gba")
    _write(root / ".hidden_file.gba")
    _write(root / ".DS_Store")
    _write(root / "Thumbs.db")
    _write(root / "Game.gba.part")
    _write(root / "Game.tmp")
    _write(root / "ok.gba")

    names = {item["name"] for item in scan_roots([str(root)])}

    assert names == {"ok.gba"}


def test_scan_roots_does_not_follow_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    evil = _write(outside / "evil.gba")
    root = tmp_path / "roms"
    good = _write(root / "good.gba")
    try:
        os.symlink(str(evil), str(root / "link.gba"))
        os.symlink(str(outside), str(root / "linked_dir"))
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持符号链接")

    files = scan_roots([str(root)])
    assert [item["path"] for item in files] == [_real(good)]


def test_scan_roots_overlapping_roots_dedupe(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    rom = _write(root / "sub" / "game.gba")
    files = scan_roots([str(root), str(root / "sub")])
    assert [item["path"] for item in files] == [_real(rom)]


def test_scan_roots_accepts_single_string_root(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    rom = _write(root / "game.gba")
    assert [item["path"] for item in scan_roots(str(root))] == [_real(rom)]


def test_scan_roots_file_limit(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    for index in range(15):
        _write(root / f"game_{index:02d}.gba", bytes([index]) * 4)

    files = scan_roots([str(root)], max_files=5)
    assert len(files) == 5
    assert [item["path"] for item in files] == sorted(item["path"] for item in files)
    assert DEFAULT_MAX_FILES > 5

    plan = build_import_plan([str(root)], [], [], max_files=5)
    assert plan["truncated"] is True
    assert plan["totals"]["files"] == 5
    assert any(error["code"] == "file_limit_reached" for error in plan["errors"])


def test_scan_roots_time_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "roms"
    _write(root / "game.gba")
    calls = {"count": 0}

    def fake_monotonic() -> float:
        calls["count"] += 1
        return 0.0 if calls["count"] == 1 else 999.0

    monkeypatch.setattr(local_import, "_monotonic", fake_monotonic)
    plan = build_import_plan([str(root)], [], [])

    assert plan["items"] == []
    assert plan["truncated"] is True
    assert any(error["code"] == "time_limit_reached" for error in plan["errors"])


def test_scan_roots_missing_or_file_root(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    a_file = _write(tmp_path / "not_a_dir.gba")

    assert scan_roots([str(missing)]) == []
    assert scan_roots([str(a_file)]) == []

    missing_plan = build_import_plan([str(missing)], [], [])
    assert missing_plan["items"] == []
    assert [error["code"] for error in missing_plan["errors"]] == ["missing_root"]

    file_plan = build_import_plan([str(a_file)], [], [])
    assert [error["code"] for error in file_plan["errors"]] == ["not_directory"]


def test_scan_roots_rejects_filesystem_root() -> None:
    plan = build_import_plan([os.sep], [], [])
    assert plan["items"] == []
    assert any(error["code"] == "unsafe_root" for error in plan["errors"])


def test_scan_roots_permission_error_is_best_effort(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受目录权限位限制")
    root = tmp_path / "roms"
    _write(root / "good.gba")
    locked = root / "locked"
    _write(locked / "hidden.gba")
    os.chmod(locked, 0o000)
    try:
        plan = build_import_plan([str(root)], [], [])
    finally:
        os.chmod(locked, 0o755)

    assert plan["totals"]["candidates"] == 1
    assert plan["items"][0]["title"] == "good"
    assert any(error["code"] == "permission_denied" for error in plan["errors"])


# ---------------------------------------------------------------------------
# 标题匹配
# ---------------------------------------------------------------------------


def test_match_catalog_game_id_exact() -> None:
    entries = [
        _entry(game_id="abc-123", title="Some Game", platform="pc"),
        _entry(game_id="other", title="Some Game", platform="pc"),
    ]
    result = match_catalog(entries, "ABC-123")
    assert len(result) == 1
    assert result[0]["game_id"] == "abc-123"
    assert result[0]["confidence"] == 1.0
    assert result[0]["match_type"] == "game_id"


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("The Legend of Zelda - A Link to the Past (USA) v1.0", "The Legend of Zelda: A Link to the Past"),
        ("pokemon emerald", "Pokémon Emerald"),
        ("Mario Kart - Super Circuit (EUR) (Rev A)", "Mario Kart: Super Circuit"),
        ("Final Fantasy VII (Disc 1)", "Final Fantasy VII"),
    ],
)
def test_match_catalog_normalizes_title(query: str, title: str) -> None:
    entries = [_entry(game_id="hit", title=title, platform="gba")]
    result = match_catalog(entries, query)
    assert result, f"{query!r} 未匹配 {title!r}"
    assert result[0]["game_id"] == "hit"
    assert result[0]["confidence"] >= 0.95


def test_match_catalog_cn_en_alias() -> None:
    entries = [_entry(game_id="zelda", title="塞尔达传说/zelda", platform="gba")]
    assert match_catalog(entries, "zelda")[0]["game_id"] == "zelda"
    assert match_catalog(entries, "塞尔达传说")[0]["game_id"] == "zelda"


def test_match_catalog_contains_and_threshold() -> None:
    entries = [_entry(game_id="pk", title="Pokemon Emerald", platform="gba")]
    result = match_catalog(entries, "Pokemon Emerald Version")
    assert result[0]["match_type"] == "contains"
    assert 0.8 <= result[0]["confidence"] <= 0.95

    # 泛化标题 "Game" 不应命中 "Another Game"（包含匹配需要 ≥50% 占比）
    false_positive = match_catalog([_entry(game_id="x", title="Another Game")], "Game")
    assert false_positive == []

    # 无关标题低于阈值
    assert match_catalog(entries, "Halo 3") == []
    assert MATCH_THRESHOLD > 0.5


def test_match_catalog_platform_weighting() -> None:
    entries = [
        _entry(game_id="gba-1", title="Shared Title", platform="gba"),
        _entry(game_id="pc-1", title="Shared Title", platform="pc"),
    ]
    result = match_catalog(entries, "Shared Title", platform="gba")
    assert [hit["game_id"] for hit in result] == ["gba-1", "pc-1"]
    assert result[0]["platform_match"] is True
    assert result[0]["confidence"] > result[1]["confidence"]


def test_match_catalog_limit_and_json_safe() -> None:
    entries = [
        _entry(game_id="id-0", title="Game 0", platform="gba"),
        _entry(game_id="id-1", title="Game 0 Extra", platform="gba"),
        _entry(game_id="id-2", title="Game 0 Deluxe Edition", platform="gba"),
    ]
    result = match_catalog(entries, "Game 0", limit=2)
    assert len(result) == 2
    assert result[0]["game_id"] == "id-0"
    assert result[0]["confidence"] == 1.0
    json.dumps(result)


def test_match_catalog_accepts_game_catalog_dataclass() -> None:
    from game_catalog import GameCatalogEntry

    entry = GameCatalogEntry(
        game_id="catalog-1",
        title="Test GBA Game",
        category_parent="",
        categories="",
        down_url="",
        pwd="",
        openpath="Test GBA Game.zip",
        size_bytes=1024,
        size_text="1 KB",
        platform="gba",
    )
    result = match_catalog([entry], "Test GBA Game (USA)")
    assert result[0]["game_id"] == "catalog-1"
    assert result[0]["platform"] == "gba"


# ---------------------------------------------------------------------------
# 模拟器
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform_name", "adapter", "name"),
    [
        ("gba", "mgba", "mGBA"),
        ("psp", "ppsspp", "PPSSPP"),
        ("nds", "melonds", "melonDS"),
        ("ps1", "duckstation", "DuckStation"),
        ("fc", "mesen", "Mesen2"),
        ("md", "mesen", "Mesen2"),
        ("3ds", "azahar", "Azahar"),
        ("ps2", "pcsx2", "PCSX2"),
        ("ps3", "rpcs3", "RPCS3"),
        ("switch", "eden", "Eden"),
    ],
)
def test_detect_emulator_known_platform(platform_name: str, adapter: str, name: str) -> None:
    info = detect_emulator(platform_name)
    assert isinstance(info, EmulatorInfo)
    assert info.platform == platform_name
    assert info.adapter == adapter
    assert info.name == name
    assert info.source in {"emulator_manager", "builtin"}
    assert "{rom}" in info.launch_args
    assert info.rom_extensions
    json.dumps(info.to_dict())


def test_detect_emulator_pc_unknown_and_alias() -> None:
    pc = detect_emulator("pc")
    assert pc is not None
    assert pc.adapter == "pc"
    assert pc.name == "PC"
    assert pc.launch_args == ()
    assert detect_emulator("wii") is None
    assert detect_emulator("") is None
    assert detect_emulator(None) is None
    assert detect_emulator("psx").platform == "ps1"
    assert detect_emulator("ns").platform == "switch"


def test_detect_emulator_falls_back_without_emulator_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    # 模拟 emulator_manager 不可导入：模块应回退到内置静态表且字段命名一致。
    monkeypatch.setitem(sys.modules, "emulator_manager", None)
    info = detect_emulator("gba")
    assert info is not None
    assert info.adapter == "mgba"
    assert info.name == "mGBA"
    assert info.source == "builtin"
    assert "{rom}" in info.launch_args


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


def test_dedupe_by_rom_path(tmp_path: Path) -> None:
    rom = _write(tmp_path / "roms" / "Pokemon.gba")
    jobs = [{"path": str(rom), "title": "Pokemon"}]
    installed = [_install(game_id="old-pokemon", title="Pokemon", rom_path=str(rom))]

    result = dedupe_local(jobs, installed, [])
    assert len(result) == 1
    assert result[0]["duplicate"] is True
    assert result[0]["duplicate_reason"] == DUPLICATE_ROM_PATH
    assert result[0]["duplicate_of"] == "installed:old-pokemon"
    # 原始 job 不被就地修改
    assert "duplicate" not in jobs[0]


def test_dedupe_by_normalized_title(tmp_path: Path) -> None:
    installed = [_install(game_id="pokemon", title="Pokemon Emerald (USA)")]
    jobs = [{"path": str(tmp_path / "other" / "Pokemon_Emerald_v1.0.gba"), "title": "Pokemon Emerald"}]

    result = dedupe_local(jobs, installed, [])
    assert result[0]["duplicate"] is True
    assert result[0]["duplicate_reason"] == DUPLICATE_TITLE
    assert result[0]["duplicate_of"] == "installed:pokemon"


def test_dedupe_by_steam_appid(tmp_path: Path) -> None:
    installed = [_install(game_id="steam-game", title="Different Name", steam_app_id=12345)]
    jobs = [{"path": str(tmp_path / "x.gba"), "title": "Another Name", "steam_appid": 12345}]
    assert dedupe_local(jobs, installed, [])[0]["duplicate_reason"] == DUPLICATE_STEAM_APPID

    shortcuts = [{"app_name": "Shortcut Name", "exe": "", "appid": 67890}]
    jobs = [{"path": str(tmp_path / "y.gba"), "title": "Yet Another", "steam_appid": 67890}]
    result = dedupe_local(jobs, [], shortcuts)
    assert result[0]["duplicate_reason"] == DUPLICATE_STEAM_APPID
    assert result[0]["duplicate_of"] == "shortcut:67890"


def test_dedupe_shortcut_path_and_title(tmp_path: Path) -> None:
    rom = _write(tmp_path / "roms" / "Zelda.gba")
    shortcuts = [{"app_name": "The Legend of Zelda", "exe": str(rom), "appid": 1}]
    by_path = dedupe_local([{"path": str(rom), "title": "Different"}], [], shortcuts)
    assert by_path[0]["duplicate_reason"] == DUPLICATE_ROM_PATH

    by_title = dedupe_local([{"path": str(tmp_path / "elsewhere.gba"), "title": "The Legend of Zelda (USA)"}], [], shortcuts)
    assert by_title[0]["duplicate_reason"] == DUPLICATE_TITLE


def test_dedupe_multi_disc_same_game_not_duplicate(tmp_path: Path) -> None:
    jobs = [
        {"path": str(tmp_path / "roms" / "FF7 (Disc 1).cue"), "title": "Final Fantasy VII (Disc 1)"},
        {"path": str(tmp_path / "roms" / "FF7 (Disc 2).cue"), "title": "Final Fantasy VII (Disc 2)"},
    ]
    result = dedupe_local(jobs, [], [])
    assert [item["duplicate"] for item in result] == [False, False]


def test_dedupe_intra_batch_and_tolerant_inputs(tmp_path: Path) -> None:
    jobs = [
        {"path": str(tmp_path / "a.gba"), "title": "Sonic the Hedgehog"},
        {"path": str(tmp_path / "b.gba"), "title": "Sonic the Hedgehog (USA)"},
    ]
    result = dedupe_local(jobs, [], [])
    assert result[0]["duplicate"] is False
    assert result[1]["duplicate"] is True
    assert result[1]["duplicate_reason"] == DUPLICATE_TITLE

    assert dedupe_local(None) == []
    assert dedupe_local([], [{"game_id": "g"}], []) == []
    # 支持 dataclass / SimpleNamespace 形式的已安装记录
    record = SimpleNamespace(game_id="legacy-1", game_title="Sonic the Hedgehog", rom_path="", steam_app_id=0)
    tolerated = dedupe_local([{"title": "Sonic the Hedgehog"}], [record], [])
    assert tolerated[0]["duplicate"] is True
    json.dumps(tolerated)


# ---------------------------------------------------------------------------
# 导入计划
# ---------------------------------------------------------------------------


def _plan_for(rom_tree: Path, catalog=None, installed=None, **kwargs):
    return build_import_plan(
        [str(rom_tree)],
        catalog
        if catalog is not None
        else [
            _entry("gba-pokemon", "Pokémon Emerald", "gba"),
            _entry("ps2-quest", "Console Quest", "ps2"),
        ],
        installed
        if installed is not None
        else [_install("old-pokemon", "Pokemon Emerald", rom_path=str(rom_tree / "gba" / "Pokemon Emerald (USA).gba"))],
        **kwargs,
    )


def _items_by_name(plan) -> dict:
    return {os.path.basename(item["path"]).casefold(): item for item in plan["items"]}


def test_build_import_plan_basic_fields_and_totals(rom_tree: Path) -> None:
    plan = _plan_for(rom_tree)
    items = _items_by_name(plan)

    required = {
        "path",
        "title",
        "platform",
        "emulator",
        "matched_game_id",
        "match_confidence",
        "duplicate",
        "reason",
    }
    for item in plan["items"]:
        assert required <= set(item)
        assert item["path"] == _real(item["path"])
        assert isinstance(item["duplicate"], bool)
    assert [item["path"] for item in plan["items"]] == sorted(item["path"] for item in plan["items"])

    pokemon = items["pokemon emerald (usa).gba"]
    assert pokemon["platform"] == "gba"
    assert pokemon["emulator"] == "mgba"
    assert pokemon["matched_game_id"] == "gba-pokemon"
    assert pokemon["match_confidence"] == 1.0
    assert pokemon["duplicate"] is True
    assert pokemon["reason"] == "duplicate_rom_path"
    assert pokemon["duplicate_of"].startswith("installed:")

    quest = items["console quest.iso"]
    assert quest["platform"] == "ps2"
    assert quest["emulator"] == "pcsx2"
    assert quest["matched_game_id"] == "ps2-quest"
    assert quest["reason"] == REASON_MATCHED
    assert quest["duplicate"] is False

    psp = items["portable adventure.iso"]
    assert psp["platform"] == "psp"
    assert psp["matched_game_id"] == ""
    assert psp["reason"] == REASON_UNMATCHED

    pack = items["pack.zip"]
    assert pack["platform"] == "pc"
    assert pack["archive"] is True
    assert pack["supported"] is True

    rvz = items["wii game.rvz"]
    assert rvz["platform"] == ""
    assert rvz["emulator"] == ""
    assert rvz["supported"] is False
    assert rvz["reason"] == REASON_UNSUPPORTED

    # .bin 与同名 .cue 属于同一碟：cue 优先，bin 记为重复；多碟不被误杀
    assert items["legacy saga (disc 1).cue"]["duplicate"] is False
    assert items["legacy saga (disc 2).cue"]["duplicate"] is False
    assert items["legacy saga (disc 1).bin"]["reason"] == "duplicate_title"
    assert items["legacy saga (disc 2).bin"]["reason"] == "duplicate_title"

    # 非游戏文件与隐藏目录被跳过
    assert "notes.txt" not in items
    assert "readme.txt" not in items
    assert "evil.gba" not in items
    assert plan["errors"] == []
    assert plan["truncated"] is False

    totals = plan["totals"]
    assert totals["files"] == 11
    assert totals["candidates"] == 9
    assert totals["duplicates"] == 3
    assert totals["unsupported"] == 1
    assert totals["importable"] == 5
    assert totals["matched"] == 2
    assert totals["unmatched"] == 6
    assert totals["total_bytes"] == 5 * 16
    json.dumps(plan)  # 整个计划 JSON-safe


def test_build_import_plan_duplicate_steam_appid(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    _write(root / "Appid Game.zip")
    catalog = [_entry("cat-appid", "Appid Game", "pc", steam_appid=999)]
    installed = [_install("steam-installed", "Totally Different", steam_app_id=999)]

    plan = build_import_plan([str(root)], catalog, installed)
    item = plan["items"][0]
    assert item["matched_game_id"] == "cat-appid"
    assert item["steam_appid"] == 999
    assert item["duplicate"] is True
    assert item["reason"] == "duplicate_steam_appid"


def test_build_import_plan_duplicate_game_id(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    _write(root / "Installed Quest.gba")
    catalog = [_entry("cat-quest", "Installed Quest", "gba")]
    installed = [_install("cat-quest", "Different Localized Title")]

    plan = build_import_plan([str(root)], catalog, installed)
    item = plan["items"][0]
    assert item["matched_game_id"] == "cat-quest"
    assert item["duplicate"] is True
    assert item["reason"] == "duplicate_game_id"


def test_build_import_plan_empty_and_missing_roots(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    empty_plan = build_import_plan([str(empty)], [], [])
    assert empty_plan["items"] == []
    assert empty_plan["errors"] == []
    assert empty_plan["totals"] == {
        "files": 0,
        "candidates": 0,
        "importable": 0,
        "duplicates": 0,
        "unsupported": 0,
        "matched": 0,
        "unmatched": 0,
        "total_bytes": 0,
    }

    assert build_import_plan([], [], [])["items"] == []
    missing_plan = build_import_plan([str(tmp_path / "missing")], [], [])
    assert missing_plan["items"] == []
    assert [error["code"] for error in missing_plan["errors"]] == ["missing_root"]


def test_build_import_plan_does_not_follow_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    evil = _write(outside / "evil.gba")
    root = tmp_path / "roms"
    _write(root / "good.gba")
    try:
        os.symlink(str(evil), str(root / "evil.gba"))
        os.symlink(str(outside), str(root / "linked"))
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持符号链接")

    plan = build_import_plan([str(root)], [], [])
    names = {os.path.basename(item["path"]) for item in plan["items"]}
    assert names == {"good.gba"}
    assert _real(evil) not in {item["path"] for item in plan["items"]}


# ---------------------------------------------------------------------------
# 计划 -> 安装记录
# ---------------------------------------------------------------------------


def test_plan_to_install_records_only_supported_and_not_duplicate(rom_tree: Path) -> None:
    plan = _plan_for(rom_tree)
    items = _items_by_name(plan)
    records = plan_to_install_records(plan)

    assert len(records) == plan["totals"]["importable"]
    by_path = {record["source_path"]: record for record in records}
    assert _real(rom_tree / "gba" / "Pokemon Emerald (USA).gba") not in by_path  # 重复项跳过
    assert _real(rom_tree / "unsupported" / "Wii Game.rvz") not in by_path  # 不支持项跳过

    quest = by_path[items["console quest.iso"]["path"]]
    assert quest["game_id"] == "ps2-quest"
    assert quest["game_title"] == "Console Quest"
    assert quest["platform"] == "ps2"
    assert quest["emulator"] == "pcsx2"
    assert quest["rom_path"] == _real(rom_tree / "ps2" / "Console Quest.iso")
    assert quest["install_path"] == ""
    assert quest["status"] == "planned"
    assert quest["source"] == "local_import"
    assert quest["matched_game_id"] == "ps2-quest"

    pack = by_path[items["pack.zip"]["path"]]
    assert pack["rom_path"] == ""  # 压缩包由安装层解包后再定位 ROM
    assert pack["source_path"] == _real(rom_tree / "archive" / "Pack.zip")
    assert pack["emulator"] == ""

    json.dumps(records)


def test_plan_to_install_records_stable_local_id_and_no_filesystem_writes(tmp_path: Path) -> None:
    root = tmp_path / "roms"
    _write(root / "Mystery ROM.gba")
    plan = build_import_plan([str(root)], [], [])
    before_listing = sorted(os.listdir(root))
    before_plan = json.dumps(plan, sort_keys=True)

    first = plan_to_install_records(plan)
    second = plan_to_install_records(plan)

    assert len(first) == 1
    assert first[0]["game_id"].startswith("local-")
    assert first[0]["game_id"] == second[0]["game_id"]  # 同一路径 game_id 稳定
    assert first[0]["matched_game_id"] == ""
    assert first[0]["rom_path"] == _real(root / "Mystery ROM.gba")
    assert sorted(os.listdir(root)) == before_listing  # 不写盘
    assert json.dumps(plan, sort_keys=True) == before_plan  # 不修改输入计划


def test_plan_to_install_records_tolerates_bad_input() -> None:
    assert plan_to_install_records(None) == []
    assert plan_to_install_records({}) == []
    assert plan_to_install_records({"items": "not-a-list"}) == []

    malformed = {
        "items": [
            "not-a-dict",
            {"path": "", "platform": "gba", "supported": True, "duplicate": False},
            {"path": "/x.gba", "platform": "", "supported": True, "duplicate": False},
            {"path": "/y.gba", "platform": "gba", "supported": True, "duplicate": True},
            {"path": "/z.gba", "platform": "gba", "supported": False, "duplicate": False},
            {"path": "/ok.gba", "platform": "gba", "supported": True, "duplicate": False},
        ]
    }
    records = plan_to_install_records(malformed)
    assert len(records) == 1
    assert records[0]["rom_path"] == _real("/ok.gba")
    assert records[0]["game_id"].startswith("local-")
    json.dumps(records)


def test_plan_to_install_records_are_consumable_by_store(rom_tree: Path) -> None:
    """安装层可直接用 TianyiInstalledGame.from_dict 消费计划记录（字段命名兼容）。"""
    from tianyi_store import TianyiInstalledGame

    records = plan_to_install_records(_plan_for(rom_tree))
    assert records
    for record in records:
        game = TianyiInstalledGame.from_dict(record)
        assert game.game_id == record["game_id"]
        assert game.game_title == record["game_title"]
        assert game.platform == record["platform"]
        assert game.status == "planned"
        assert game.source_path == record["source_path"]
