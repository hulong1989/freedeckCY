"""Steam 游戏安装/更新状态核心（mod_game_state）测试。

覆盖：
- find_steam_libraries：原生 / Flatpak 风格库根、extra_roots、新版嵌套 VDF、
  旧版平铺 VDF、config 位置、多库、去重、缺失库、损坏 VDF、HOME 注入、只读；
- find_appmanifest：字段/类型、多库、首个库优先、缺失键、大小写、无 AppState
  包裹、损坏 ACF、未知/非法 appid、appid 规范化、installdir 安全校验；
- resolve_game_root：正常拼接、子目录、非法 installdir / 参数不逃逸；
- read_game_state：完整状态、缺 manifest、缺游戏目录、自动反推库、空 game_root、
  非法输入、Path 输入、版本 key 稳定性、JSON-safe；
- snapshot：字段提取、默认值、显式 version_key、派生 version_key、类型强制；
- record/load：往返、多游戏、覆盖、权限 0600/0700、原子写失败保护、无临时文件、
  损坏 JSON 回退、并发 RLock、JSON-safe、非法参数；
- check_updated：首次、无变化、buildid/last_updated 变化、未知不误报；
- list_updated_games：dict / list / pairs / 单个 state 输入、顺序、去重。

全部使用 pytest tmp_path，不联网、不触碰用户真实 Steam / HOME 目录。
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import threading
from pathlib import Path

import pytest

import mod_game_state as mgs

APPID = 123456
APPID2 = 654321
BUILDID = "1000"
LAST_UPDATED = 1700000000


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def write_acf(
    steamapps,
    appid=APPID,
    *,
    installdir="GameOne",
    buildid=BUILDID,
    last_updated=str(LAST_UPDATED),
    size="1024",
    extra=None,
    wrapper="AppState",
):
    """写一个 appmanifest_<appid>.acf；值为 None 的字段直接省略（模拟缺失键）。"""
    steamapps = Path(steamapps)
    steamapps.mkdir(parents=True, exist_ok=True)
    fields = {
        "appid": str(appid),
        "name": "Game One",
        "StateFlags": "4",
        "installdir": installdir,
        "buildid": buildid,
        "LastUpdated": last_updated,
        "SizeOnDisk": size,
    }
    if extra:
        fields.update(extra)
    body = "".join(
        '\t"{0}"\t\t"{1}"\n'.format(key, value)
        for key, value in fields.items()
        if value is not None
    )
    text = body if wrapper is None else '"{0}"\n{{\n{1}}}\n'.format(wrapper, body)
    path = steamapps / "appmanifest_{0}.acf".format(int(appid))
    path.write_text(text, encoding="utf-8")
    return path


def make_library(
    base,
    name="SteamLibrary",
    *,
    appid=APPID,
    installdir="GameOne",
    buildid=BUILDID,
    last_updated=str(LAST_UPDATED),
    size="1024",
    create_game=True,
    extra=None,
):
    """建一个含 steamapps + appmanifest 的库，返回库目录。"""
    library = Path(base) / name
    steamapps = library / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    if create_game and installdir:
        (steamapps / "common" / installdir).mkdir(parents=True, exist_ok=True)
    write_acf(
        steamapps,
        appid,
        installdir=installdir,
        buildid=buildid,
        last_updated=last_updated,
        size=size,
        extra=extra,
    )
    return library


def write_library_folders(root, libraries, *, legacy=False, subdir="steamapps"):
    """写 libraryfolders.vdf（新版嵌套 / 旧版平铺）。"""
    target = Path(root) / subdir / "libraryfolders.vdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    if legacy:
        entries = [
            '\t"{0}"\t\t"{1}"\n'.format(index, library)
            for index, library in enumerate(libraries, start=1)
        ]
        text = (
            '"LibraryFolders"\n{\n'
            '\t"TimeNextStatsReport"\t\t"1700000000"\n'
            '\t"ContentStatsID"\t\t"9000000000"\n'
            + "".join(entries)
            + "}\n"
        )
    else:
        entries = []
        for index, library in enumerate(libraries):
            entries.append(
                '\t"{0}"\n\t{{\n'
                '\t\t"path"\t\t"{1}"\n'
                '\t\t"label"\t\t""\n'
                '\t\t"apps"\n\t\t{{\n'
                '\t\t\t"228980"\t\t"12345"\n'
                '\t\t}}\n'
                "\t}}\n".format(index, library)
            )
        text = '"libraryfolders"\n{\n' + "".join(entries) + "}\n"
    target.write_text(text, encoding="utf-8")
    return target


def tree_snapshot(root):
    """递归记录目录下所有路径（用于验证只读）。"""
    root = Path(root)
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def native(home):
    root = home / ".steam" / "steam"
    (root / "steamapps").mkdir(parents=True)
    return root


@pytest.fixture
def sd_library(tmp_path):
    library = tmp_path / "sdcard" / "SteamLibrary"
    (library / "steamapps").mkdir(parents=True)
    return library


# ---------------------------------------------------------------------------
# find_steam_libraries
# ---------------------------------------------------------------------------


def test_find_steam_libraries_empty_home(tmp_path):
    empty = tmp_path / "empty-home"
    empty.mkdir()
    assert mgs.find_steam_libraries(home=empty) == []


def test_find_steam_libraries_returns_native_root(home, native):
    assert mgs.find_steam_libraries(home=home) == [str(native)]


def test_find_steam_libraries_returns_local_share_root(home):
    root = home / ".local" / "share" / "Steam"
    (root / "steamapps").mkdir(parents=True)
    assert mgs.find_steam_libraries(home=home) == [str(root)]


def test_find_steam_libraries_modern_libraryfolders(home, native, sd_library):
    write_library_folders(native, [native, sd_library])
    assert mgs.find_steam_libraries(home=home) == [str(native), str(sd_library)]


def test_find_steam_libraries_legacy_flat_format(home, native, sd_library):
    write_library_folders(native, [sd_library], legacy=True)
    libraries = mgs.find_steam_libraries(home=home)
    assert libraries == [str(native), str(sd_library)]


def test_find_steam_libraries_config_location_fallback(home, native, sd_library):
    # 新版 Steam 把 libraryfolders.vdf 放在 config/ 下。
    write_library_folders(native, [sd_library], subdir="config")
    assert mgs.find_steam_libraries(home=home) == [str(native), str(sd_library)]


def test_find_steam_libraries_extra_roots(home, native, tmp_path):
    extra = tmp_path / "flatpak-steam"
    (extra / "steamapps").mkdir(parents=True)
    libraries = mgs.find_steam_libraries(home=home, extra_roots=[extra])
    assert libraries == [str(native), str(extra)]


def test_find_steam_libraries_extra_roots_single_value(home, native, tmp_path):
    extra = tmp_path / "custom-steam"
    (extra / "steamapps").mkdir(parents=True)
    assert mgs.find_steam_libraries(home=home, extra_roots=str(extra)) == [
        str(native),
        str(extra),
    ]
    # PathLike 也接受
    assert mgs.find_steam_libraries(
        home=home, extra_roots=Path(extra)
    ) == [str(native), str(extra)]


def test_find_steam_libraries_ignores_missing_and_non_library_roots(home, native):
    # 没有 steamapps 的目录不是库；extra_roots 里的不存在路径也忽略。
    (home / ".local" / "share" / "Steam").mkdir(parents=True)
    assert mgs.find_steam_libraries(
        home=home, extra_roots=["/definitely/not/here"]
    ) == [str(native)]


def test_find_steam_libraries_corrupt_vdf_does_not_crash(home, native):
    (native / "steamapps" / "libraryfolders.vdf").write_bytes(
        b'"libraryfolders" { { \x00\x01 "0" "broken'
    )
    assert mgs.find_steam_libraries(home=home) == [str(native)]


def test_find_steam_libraries_skips_missing_listed_path(home, native, sd_library):
    missing = home / "gone"
    write_library_folders(native, [missing, sd_library])
    libraries = mgs.find_steam_libraries(home=home)
    assert libraries == [str(native), str(sd_library)]
    assert str(missing) not in libraries


def test_find_steam_libraries_keeps_existing_vdf_entry(home, native, tmp_path):
    # VDF 显式登记的已存在目录直接保留（即使暂时没 steamapps，后续查找会跳过）。
    listed = tmp_path / "listed-without-steamapps"
    listed.mkdir()
    write_library_folders(native, [listed])
    assert mgs.find_steam_libraries(home=home) == [str(native), str(listed)]
    # 该目录没有 appmanifest，find_appmanifest 只返回 None，不崩溃
    assert mgs.find_appmanifest(APPID, [str(listed)]) is None


def test_find_steam_libraries_dedupes_entries(home, native, sd_library):
    write_library_folders(native, [sd_library, sd_library, native])
    assert mgs.find_steam_libraries(home=home) == [str(native), str(sd_library)]


def test_find_steam_libraries_default_home_from_env(home, native, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    assert mgs.find_steam_libraries() == [str(native)]


def test_find_steam_libraries_accepts_path_home(home, native):
    assert mgs.find_steam_libraries(home=Path(home)) == [str(native)]


def test_find_steam_libraries_is_read_only(home, native, sd_library):
    write_library_folders(native, [sd_library])
    before = tree_snapshot(home)
    mgs.find_steam_libraries(home=home)
    mgs.find_steam_libraries(home=home, extra_roots=[sd_library])
    assert tree_snapshot(home) == before


# ---------------------------------------------------------------------------
# find_appmanifest
# ---------------------------------------------------------------------------


def test_find_appmanifest_fields_and_types(tmp_path):
    library = make_library(tmp_path, "lib")
    manifest = mgs.find_appmanifest(APPID, [str(library)])

    assert manifest is not None
    assert set(manifest) == {
        "path",
        "library",
        "installdir",
        "buildid",
        "last_updated",
        "size",
    }
    assert manifest["path"] == str(
        library / "steamapps" / "appmanifest_{0}.acf".format(APPID)
    )
    assert manifest["library"] == str(library)
    assert manifest["installdir"] == "GameOne"
    assert manifest["buildid"] == "1000"
    assert manifest["last_updated"] == LAST_UPDATED
    assert isinstance(manifest["last_updated"], int)
    assert manifest["size"] == 1024
    assert isinstance(manifest["size"], int)


def test_find_appmanifest_missing_returns_none(tmp_path):
    library = make_library(tmp_path, "lib")
    assert mgs.find_appmanifest(APPID2, [str(library)]) is None
    # 空库
    empty = tmp_path / "empty-lib"
    (empty / "steamapps").mkdir(parents=True)
    assert mgs.find_appmanifest(APPID, [str(empty)]) is None


@pytest.mark.parametrize(
    "appid",
    [None, "", "   ", "abc", "../1", "1/2", "-1", 0, "0", "1.5", True, {}, [1]],
)
def test_find_appmanifest_rejects_invalid_appid(tmp_path, appid):
    library = make_library(tmp_path, "lib")
    assert mgs.find_appmanifest(appid, [str(library)]) is None


def test_find_appmanifest_normalizes_appid(tmp_path):
    library = make_library(tmp_path, "lib")
    assert mgs.find_appmanifest(int(APPID), [str(library)])["buildid"] == BUILDID
    assert mgs.find_appmanifest("  {0}  ".format(APPID), [str(library)]) is not None
    # 前导零归一化到 appmanifest_123456.acf
    assert mgs.find_appmanifest("000123456", [str(library)])["buildid"] == BUILDID


def test_find_appmanifest_searches_all_libraries(tmp_path):
    first = make_library(tmp_path / "a", "lib")
    second = make_library(tmp_path / "b", "lib", buildid="2000")
    # APPID 只存在于第二个库
    other = make_library(tmp_path / "c", "lib", appid=APPID2)
    assert mgs.find_appmanifest(APPID, [str(other), str(second)])["buildid"] == "2000"
    assert mgs.find_appmanifest(APPID, [str(other), str(second)])["library"] == str(
        second
    )
    # first 库没有该 appid，但整体不应报错
    assert mgs.find_appmanifest(APPID, [str(first), str(second)]) is not None


def test_find_appmanifest_prefers_first_library(tmp_path):
    first = make_library(tmp_path / "a", "lib", buildid="111")
    second = make_library(tmp_path / "b", "lib", buildid="222")
    manifest = mgs.find_appmanifest(APPID, [str(first), str(second)])
    assert manifest["buildid"] == "111"
    assert manifest["library"] == str(first)


def test_find_appmanifest_missing_keys_use_defaults(tmp_path):
    library = make_library(tmp_path, "lib", create_game=False)
    write_acf(
        library / "steamapps",
        extra={
            "installdir": None,
            "buildid": None,
            "LastUpdated": None,
            "SizeOnDisk": None,
        },
    )
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    assert manifest is not None
    assert manifest["installdir"] == ""
    assert manifest["buildid"] == ""
    assert manifest["last_updated"] == 0
    assert manifest["size"] == 0


def test_find_appmanifest_is_case_insensitive_and_handles_no_wrapper(tmp_path):
    library = make_library(tmp_path, "lib")
    steamapps = library / "steamapps"
    (steamapps / "appmanifest_{0}.acf".format(APPID)).write_text(
        '"appstate"\n{\n'
        '\t"InstallDir"\t\t"CaseGame"\n'
        '\t"BuildID"\t\t"777"\n'
        '\t"lastupdated"\t\t"1600000000"\n'
        '\t"sizeondisk"\t\t"2048"\n'
        "}\n",
        encoding="utf-8",
    )
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    assert manifest["installdir"] == "CaseGame"
    assert manifest["buildid"] == "777"
    assert manifest["last_updated"] == 1600000000
    assert manifest["size"] == 2048

    # 没有 AppState 包裹的平铺 ACF
    (steamapps / "appmanifest_{0}.acf".format(APPID)).write_text(
        '"installdir"\t"FlatGame"\n"buildid"\t"888"\n', encoding="utf-8"
    )
    flat = mgs.find_appmanifest(APPID, [str(library)])
    assert flat["installdir"] == "FlatGame"
    assert flat["buildid"] == "888"


def test_find_appmanifest_parses_comments_and_tabs(tmp_path):
    library = make_library(tmp_path, "lib")
    acf = library / "steamapps" / "appmanifest_{0}.acf".format(APPID)
    acf.write_text(
        '"AppState"\n{\n'
        "\t// 注释行\n"
        '\t"installdir"\t\t"Commented"\n'
        '\t"buildid"\t\t"999"\n'
        "\t// LastUpdated 是 Steam 写入的时间戳\n"
        '\t"LastUpdated"\t\t"1500000000"\n'
        "}\n",
        encoding="utf-8",
    )
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    assert manifest["installdir"] == "Commented"
    assert manifest["buildid"] == "999"
    assert manifest["last_updated"] == 1500000000


@pytest.mark.parametrize(
    "content",
    [b"", b"garbage without any structure", b'"AppState" { { "buildid"'],
)
def test_find_appmanifest_corrupt_acf_does_not_crash(tmp_path, content):
    library = make_library(tmp_path, "lib", create_game=False)
    acf = library / "steamapps" / "appmanifest_{0}.acf".format(APPID)
    acf.write_bytes(content)
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    # 文件存在但内容损坏：返回带默认值的记录（不崩溃、不误读版本号）
    assert manifest is not None
    assert manifest["buildid"] == ""
    assert manifest["last_updated"] == 0
    assert manifest["size"] == 0
    assert manifest["installdir"] == ""


@pytest.mark.parametrize(
    "installdir",
    ["../../etc", "/absolute/game", "..", "a/../../b", "C:\\Games\\X"],
)
def test_find_appmanifest_sanitizes_unsafe_installdir(tmp_path, installdir):
    library = make_library(tmp_path, "lib", installdir=installdir, create_game=False)
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    assert manifest is not None
    assert manifest["installdir"] == ""
    assert mgs.resolve_game_root(manifest, str(library)) is None


def test_find_appmanifest_sanitizes_backslash_installdir(tmp_path):
    library = make_library(tmp_path, "lib", create_game=False)
    acf = library / "steamapps" / "appmanifest_{0}.acf".format(APPID)
    # VDF 里反斜杠要写成 \\，解析后是 ..\\..\\evil，仍按 Windows 分隔符拒绝
    acf.write_text(
        '"AppState"\n{\n'
        '\t"installdir"\t\t"..\\\\..\\\\evil"\n'
        '\t"buildid"\t\t"123"\n'
        '}\n',
        encoding="utf-8",
    )
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    assert manifest["installdir"] == ""
    assert manifest["buildid"] == "123"
    assert mgs.resolve_game_root(manifest, str(library)) is None


def test_find_appmanifest_size_fallback_key(tmp_path):
    library = make_library(tmp_path, "lib", size="8192")
    write_acf(
        library / "steamapps",
        size=None,
        extra={"SizeOnDisk": None, "size": "8192"},
    )
    assert mgs.find_appmanifest(APPID, [str(library)])["size"] == 8192


def test_find_appmanifest_invalid_libraries_argument():
    for libraries in (None, [], "", 123, [None], [b"\x00"]):
        assert mgs.find_appmanifest(APPID, libraries) is None


def test_find_appmanifest_accepts_path_library(tmp_path):
    library = make_library(tmp_path, "lib")
    manifest = mgs.find_appmanifest(APPID, [Path(library)])
    assert manifest is not None
    assert manifest["library"] == str(library)


# ---------------------------------------------------------------------------
# resolve_game_root
# ---------------------------------------------------------------------------


def test_resolve_game_root_basic(tmp_path):
    library = tmp_path / "lib"
    root = mgs.resolve_game_root({"installdir": "GameOne"}, str(library))
    assert root == str(library / "steamapps" / "common" / "GameOne")


def test_resolve_game_root_nested_installdir(tmp_path):
    library = tmp_path / "lib"
    root = mgs.resolve_game_root({"installdir": "Sub/Game"}, str(library))
    assert root == str(library / "steamapps" / "common" / "Sub" / "Game")


def test_resolve_game_root_accepts_manifest_from_finder(tmp_path):
    library = make_library(tmp_path, "lib")
    manifest = mgs.find_appmanifest(APPID, [str(library)])
    root = mgs.resolve_game_root(manifest, str(library))
    assert root == str(library / "steamapps" / "common" / "GameOne")
    assert os.path.isdir(root)


@pytest.mark.parametrize(
    "manifest, library",
    [
        (None, "/lib"),
        ({}, "/lib"),
        ({"installdir": ""}, "/lib"),
        ({"installdir": None}, "/lib"),
        ({"installdir": 123}, "/lib"),
        ({"installdir": "Game"}, ""),
        ({"installdir": "Game"}, None),
        ({"installdir": "/abs"}, "/lib"),
        ({"installdir": "../up"}, "/lib"),
        ({"installdir": "a\\..\\b"}, "/lib"),
        ({"installdir": "C:/evil"}, "/lib"),
        ({"installdir": "Game\x00Name"}, "/lib"),
        ({"installdir": "Game\nName"}, "/lib"),
        ("not-a-mapping", "/lib"),
    ],
)
def test_resolve_game_root_invalid_inputs(manifest, library):
    assert mgs.resolve_game_root(manifest, library) is None


def test_resolve_game_root_never_escapes_library(tmp_path):
    library = tmp_path / "lib"
    library.mkdir()
    malicious = [
        "../outside",
        "..",
        "a/../../../outside",
        "....//....//outside",
        "/tmp/outside",
    ]
    for installdir in malicious:
        root = mgs.resolve_game_root({"installdir": installdir}, str(library))
        if root is not None:
            assert os.path.commonpath([root, str(library)]) == str(library)
            assert ".." not in Path(root).parts


# ---------------------------------------------------------------------------
# read_game_state
# ---------------------------------------------------------------------------


def test_read_game_state_full(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(str(game_root), APPID, [str(library)])

    assert set(state) == {
        "appid",
        "game_root",
        "exists",
        "buildid",
        "last_updated",
        "appmanifest",
        "version_key",
    }
    assert state["appid"] == str(APPID)
    assert state["game_root"] == str(game_root)
    assert state["exists"] is True
    assert state["buildid"] == BUILDID
    assert state["last_updated"] == LAST_UPDATED
    assert state["version_key"] == "build={0};updated={1}".format(
        BUILDID, LAST_UPDATED
    )
    assert state["appmanifest"]["installdir"] == "GameOne"
    assert json.dumps(state)  # JSON-safe


def test_read_game_state_missing_manifest(tmp_path):
    library = tmp_path / "lib"
    (library / "steamapps" / "common" / "GameOne").mkdir(parents=True)
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(str(game_root), APPID, [str(library)])

    assert state["exists"] is True
    assert state["appid"] == str(APPID)
    assert state["buildid"] == ""
    assert state["last_updated"] == 0
    assert state["version_key"] == ""
    assert state["appmanifest"] is None


def test_read_game_state_missing_game_dir(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = library / "steamapps" / "common" / "NotInstalled"
    state = mgs.read_game_state(str(game_root), APPID, [str(library)])

    assert state["exists"] is False
    assert state["game_root"] == str(game_root)
    # manifest 还在 -> buildid 仍可读（用于提示 Mod 失效）
    assert state["buildid"] == BUILDID


def test_read_game_state_infers_library_from_game_root(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(str(game_root), APPID)
    assert state["buildid"] == BUILDID
    assert state["appmanifest"] is not None
    assert state["appmanifest"]["library"] == str(library)


def test_read_game_state_resolves_root_from_manifest(tmp_path):
    library = make_library(tmp_path, "lib")
    state = mgs.read_game_state("", APPID, [str(library)])
    assert state["game_root"] == str(
        library / "steamapps" / "common" / "GameOne"
    )
    assert state["exists"] is True
    assert state["buildid"] == BUILDID


def test_read_game_state_unknown_appid_does_not_crash(tmp_path):
    library = make_library(tmp_path, "lib")
    state = mgs.read_game_state("", "not-an-appid", [str(library)])
    assert state["appid"] == ""
    assert state["buildid"] == ""
    assert state["version_key"] == ""
    assert state["appmanifest"] is None


def test_read_game_state_invalid_inputs_do_not_crash():
    for game_root, appid, libraries in [
        (None, None, None),
        ("", "", []),
        (123, {}, "x"),
        ("/does/not/exist", APPID, None),
        ("a\x00b", APPID, ["/tmp"]),
    ]:
        state = mgs.read_game_state(game_root, appid, libraries)
        assert isinstance(state, dict)
        assert json.dumps(state)


def test_read_game_state_normalizes_appid_and_path_inputs(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(game_root, int(APPID), [library])
    assert state["appid"] == str(APPID)
    assert state["game_root"] == str(game_root)


def test_read_game_state_version_key_stable_and_changes(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = str(library / "steamapps" / "common" / "GameOne")

    first = mgs.read_game_state(game_root, APPID, [str(library)])
    second = mgs.read_game_state(game_root, APPID, [str(library)])
    assert first["version_key"] == second["version_key"]

    write_acf(library / "steamapps", buildid="2000", last_updated="1800000000")
    changed = mgs.read_game_state(game_root, APPID, [str(library)])
    assert changed["version_key"] != first["version_key"]
    assert changed["buildid"] == "2000"


def test_read_game_state_last_updated_only(tmp_path):
    library = make_library(tmp_path, "lib", buildid=None)
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(str(game_root), APPID, [str(library)])
    assert state["buildid"] == ""
    assert state["last_updated"] == LAST_UPDATED
    assert state["version_key"] == "build=;updated={0}".format(LAST_UPDATED)


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def test_snapshot_from_game_state(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = library / "steamapps" / "common" / "GameOne"
    state = mgs.read_game_state(str(game_root), APPID, [str(library)])
    snap = mgs.snapshot(state)
    assert set(snap) == {"buildid", "last_updated", "version_key"}
    assert snap["buildid"] == BUILDID
    assert snap["last_updated"] == LAST_UPDATED
    assert snap["version_key"] == state["version_key"]


@pytest.mark.parametrize("state", [None, [], "x", 1, object()])
def test_snapshot_invalid_state_defaults(state):
    assert mgs.snapshot(state) == {
        "buildid": "",
        "last_updated": 0,
        "version_key": "",
    }


def test_snapshot_preserves_explicit_version_key():
    snap = mgs.snapshot(
        {"buildid": "1", "last_updated": 2, "version_key": "custom-key"}
    )
    assert snap["version_key"] == "custom-key"


def test_snapshot_derives_version_key():
    snap = mgs.snapshot({"buildid": "7", "last_updated": "9"})
    assert snap == {
        "buildid": "7",
        "last_updated": 9,
        "version_key": "build=7;updated=9",
    }


def test_snapshot_coerces_non_json_values():
    snap = mgs.snapshot(
        {"buildid": 42, "last_updated": " 170 ", "version_key": object()}
    )
    assert snap == {
        "buildid": "42",
        "last_updated": 170,
        "version_key": "build=42;updated=170",
    }
    assert json.dumps(snap)
    # 负数 / 非数字回退 0
    assert mgs.snapshot({"last_updated": -5})["last_updated"] == 0
    assert mgs.snapshot({"last_updated": "abc"})["last_updated"] == 0


# ---------------------------------------------------------------------------
# record_state / load_state
# ---------------------------------------------------------------------------


def test_record_and_load_roundtrip(tmp_path):
    state_dir = tmp_path / "state"
    state = {"buildid": BUILDID, "last_updated": LAST_UPDATED}
    recorded = mgs.record_state(state_dir, "game-1", state)
    assert recorded == {
        "buildid": BUILDID,
        "last_updated": LAST_UPDATED,
        "version_key": "build={0};updated={1}".format(BUILDID, LAST_UPDATED),
    }
    assert mgs.load_state(state_dir, "game-1") == recorded


def test_record_state_writes_expected_json_structure(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "game-1", {"buildid": "5", "last_updated": 6})
    data = json.loads((state_dir / mgs.STATE_FILE_NAME).read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["games"]["game-1"] == {
        "buildid": "5",
        "last_updated": 6,
        "version_key": "build=5;updated=6",
    }
    assert list(state_dir.iterdir()) == [state_dir / mgs.STATE_FILE_NAME]


def test_load_state_unknown_game_returns_none(tmp_path):
    state_dir = tmp_path / "state"
    assert mgs.load_state(state_dir, "nobody") is None
    mgs.record_state(state_dir, "game-1", {"buildid": "1"})
    assert mgs.load_state(state_dir, "nobody") is None


def test_load_state_invalid_inputs(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "game-1", {"buildid": "1"})
    assert mgs.load_state(state_dir, "") is None
    assert mgs.load_state(state_dir, None) is None
    assert mgs.load_state(state_dir, "game-1\x00evil") is None
    assert mgs.load_state(None, "game-1") is None
    assert mgs.load_state("", "game-1") is None


def test_record_state_invalid_arguments(tmp_path):
    with pytest.raises(ValueError):
        mgs.record_state(None, "game-1", {})
    with pytest.raises(ValueError):
        mgs.record_state("", "game-1", {})
    with pytest.raises(ValueError):
        mgs.record_state(tmp_path / "state", "", {})


def test_record_state_multiple_games(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1", "last_updated": 10})
    mgs.record_state(state_dir, "b", {"buildid": "2", "last_updated": 20})
    assert mgs.load_state(state_dir, "a")["buildid"] == "1"
    assert mgs.load_state(state_dir, "b")["buildid"] == "2"


def test_record_state_overwrites_existing(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1", "last_updated": 10})
    mgs.record_state(state_dir, "a", {"buildid": "2", "last_updated": 20})
    loaded = mgs.load_state(state_dir, "a")
    assert loaded["buildid"] == "2"
    assert loaded["last_updated"] == 20


def test_record_state_accepts_path_and_numeric_game_id(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, 123, {"buildid": "1"})
    assert mgs.load_state(state_dir, "123")["buildid"] == "1"
    assert mgs.load_state(Path(state_dir), 123)["buildid"] == "1"


def test_record_state_permissions(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1"})
    assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o700
    assert (
        stat.S_IMODE(os.stat(state_dir / mgs.STATE_FILE_NAME).st_mode) == 0o600
    )


def test_record_state_json_safe_with_weird_state(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir,
        "a",
        {
            "buildid": Path("/some/path"),
            "last_updated": object(),
            "version_key": {"nested": ["x"]},
            "extra": {1, 2, 3},
        },
    )
    loaded = mgs.load_state(state_dir, "a")
    assert loaded == {"buildid": "", "last_updated": 0, "version_key": ""}
    json.loads((state_dir / mgs.STATE_FILE_NAME).read_text(encoding="utf-8"))


def test_load_state_returns_copy(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1", "last_updated": 2})
    first = mgs.load_state(state_dir, "a")
    first["buildid"] = "hacked"
    first["last_updated"] = 999
    assert mgs.load_state(state_dir, "a")["buildid"] == "1"


def test_load_state_recomputes_missing_version_key(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / mgs.STATE_FILE_NAME).write_text(
        json.dumps(
            {"version": 1, "games": {"a": {"buildid": "5", "last_updated": 6}}}
        ),
        encoding="utf-8",
    )
    loaded = mgs.load_state(state_dir, "a")
    assert loaded["version_key"] == "build=5;updated=6"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{not json",
        "[]",
        '"just a string"',
        "null",
        json.dumps({"version": 1, "games": []}),
        json.dumps({"version": 1, "games": {"a": "bad"}}),
        json.dumps({"version": 1}),
    ],
)
def test_load_state_corrupt_store_returns_none(tmp_path, content):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / mgs.STATE_FILE_NAME).write_text(content, encoding="utf-8")
    assert mgs.load_state(state_dir, "a") is None
    # 损坏后仍可恢复写入
    mgs.record_state(state_dir, "a", {"buildid": "9", "last_updated": 10})
    assert mgs.load_state(state_dir, "a")["buildid"] == "9"


def test_record_state_atomic_write_failure_preserves_old_file(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1", "last_updated": 10})
    target = state_dir / mgs.STATE_FILE_NAME
    before = target.read_bytes()

    def boom(*args, **kwargs):
        raise RuntimeError("replace failed")

    monkeypatch.setattr(mgs.os, "replace", boom)
    with pytest.raises(RuntimeError):
        mgs.record_state(state_dir, "a", {"buildid": "2", "last_updated": 20})

    assert target.read_bytes() == before
    assert mgs.load_state(state_dir, "a")["buildid"] == "1"
    leftovers = [path.name for path in state_dir.iterdir() if path.name != target.name]
    assert leftovers == []


def test_record_state_no_temp_files_after_success(tmp_path):
    state_dir = tmp_path / "state"
    for index in range(3):
        mgs.record_state(state_dir, "g{0}".format(index), {"buildid": str(index)})
    assert sorted(path.name for path in state_dir.iterdir()) == [mgs.STATE_FILE_NAME]


def test_record_state_thread_safe(tmp_path):
    state_dir = tmp_path / "state"
    count = 12

    def worker(index):
        mgs.record_state(
            state_dir,
            "game-{0}".format(index),
            {"buildid": str(index), "last_updated": index},
        )

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    for index in range(count):
        loaded = mgs.load_state(state_dir, "game-{0}".format(index))
        assert loaded is not None
        assert loaded["buildid"] == str(index)
    json.loads((state_dir / mgs.STATE_FILE_NAME).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# check_updated
# ---------------------------------------------------------------------------


def test_check_updated_first_record_not_updated(tmp_path):
    state_dir = tmp_path / "state"
    current = {"buildid": "1", "last_updated": 10}
    result = mgs.check_updated(state_dir, "a", current)
    assert result["updated"] is False
    assert result["previous"] is None
    assert result["current"] == {
        "buildid": "1",
        "last_updated": 10,
        "version_key": "build=1;updated=10",
    }
    assert result["changed_fields"] == []
    json.dumps(result)


def test_check_updated_same_state_not_updated(tmp_path):
    state_dir = tmp_path / "state"
    state = {"buildid": BUILDID, "last_updated": LAST_UPDATED}
    mgs.record_state(state_dir, "a", state)
    result = mgs.check_updated(state_dir, "a", state)
    assert result["updated"] is False
    assert result["changed_fields"] == []
    assert result["previous"] == result["current"]


def test_check_updated_buildid_change(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    result = mgs.check_updated(
        state_dir, "a", {"buildid": "2000", "last_updated": LAST_UPDATED}
    )
    assert result["updated"] is True
    assert result["previous"]["buildid"] == "1000"
    assert result["current"]["buildid"] == "2000"
    assert result["changed_fields"] == ["buildid", "version_key"]


def test_check_updated_last_updated_change(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    result = mgs.check_updated(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED + 500}
    )
    assert result["updated"] is True
    assert result["changed_fields"] == ["last_updated", "version_key"]


def test_check_updated_both_fields_change(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    result = mgs.check_updated(
        state_dir, "a", {"buildid": "2000", "last_updated": LAST_UPDATED + 1}
    )
    assert result["updated"] is True
    assert result["changed_fields"] == [
        "buildid",
        "last_updated",
        "version_key",
    ]


def test_check_updated_unknown_current_not_flagged(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    # 例如游戏被卸载 / 库未挂载：没有可比对的版本信息，不误报“已更新”
    result = mgs.check_updated(state_dir, "a", {})
    assert result["updated"] is False
    assert result["previous"]["buildid"] == "1000"
    assert result["current"]["version_key"] == ""
    assert result["changed_fields"] == ["buildid", "last_updated", "version_key"]


def test_check_updated_unknown_previous_not_flagged(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {})
    result = mgs.check_updated(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    assert result["updated"] is False
    assert result["previous"]["version_key"] == ""
    assert result["changed_fields"] == [
        "buildid",
        "last_updated",
        "version_key",
    ]


def test_check_updated_last_updated_only_game(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "", "last_updated": 100})
    result = mgs.check_updated(state_dir, "a", {"last_updated": 200})
    assert result["updated"] is True
    assert "last_updated" in result["changed_fields"]


def test_check_updated_custom_version_key(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir,
        "a",
        {"buildid": "1", "last_updated": 1, "version_key": "custom-1"},
    )
    result = mgs.check_updated(
        state_dir,
        "a",
        {"buildid": "1", "last_updated": 1, "version_key": "custom-2"},
    )
    assert result["updated"] is True
    assert result["changed_fields"] == ["version_key"]


def test_check_updated_invalid_game_id(tmp_path):
    state_dir = tmp_path / "state"
    result = mgs.check_updated(state_dir, "", {"buildid": "1"})
    assert result["updated"] is False
    assert result["previous"] is None


def test_check_updated_previous_is_copy(tmp_path):
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, "a", {"buildid": "1", "last_updated": 2})
    result = mgs.check_updated(state_dir, "a", {"buildid": "2", "last_updated": 3})
    result["previous"]["buildid"] = "hacked"
    result["current"]["buildid"] = "hacked"
    assert mgs.load_state(state_dir, "a")["buildid"] == "1"


# ---------------------------------------------------------------------------
# list_updated_games
# ---------------------------------------------------------------------------


@pytest.fixture
def recorded(tmp_path):
    """预置 a/b 两个游戏的记录；a 版本未变、b 版本已变。"""
    state_dir = tmp_path / "state"
    mgs.record_state(
        state_dir, "a", {"buildid": "1000", "last_updated": LAST_UPDATED}
    )
    mgs.record_state(
        state_dir, "b", {"buildid": "2000", "last_updated": LAST_UPDATED}
    )
    game_states = {
        "a": {"buildid": "1000", "last_updated": LAST_UPDATED},
        "b": {"buildid": "3000", "last_updated": LAST_UPDATED},
    }
    return state_dir, game_states


def test_list_updated_games(recorded):
    state_dir, game_states = recorded
    assert mgs.list_updated_games(state_dir, game_states) == ["b"]


def test_list_updated_games_empty(recorded):
    state_dir, _ = recorded
    assert mgs.list_updated_games(state_dir, None) == []
    assert mgs.list_updated_games(state_dir, {}) == []
    assert mgs.list_updated_games(state_dir, []) == []


def test_list_updated_games_preserves_input_order(recorded):
    state_dir, game_states = recorded
    ordered = {"b": game_states["b"], "a": game_states["a"]}
    assert mgs.list_updated_games(state_dir, ordered) == ["b"]


def test_list_updated_games_ignores_unknown(recorded):
    state_dir, game_states = recorded
    game_states = dict(game_states)
    game_states["never-recorded"] = {"buildid": "999", "last_updated": 1}
    assert mgs.list_updated_games(state_dir, game_states) == ["b"]


def test_list_updated_games_list_of_states(recorded):
    state_dir, _ = recorded
    game_states = [
        {"game_id": "a", "buildid": "1000", "last_updated": LAST_UPDATED},
        {"game_id": "b", "buildid": "3000", "last_updated": LAST_UPDATED},
    ]
    assert mgs.list_updated_games(state_dir, game_states) == ["b"]


def test_list_updated_games_pairs(recorded):
    state_dir, game_states = recorded
    pairs = list(game_states.items())
    assert mgs.list_updated_games(state_dir, pairs) == ["b"]
    # 重复 id 只返回一次
    duplicated = [pairs[1], pairs[1]]
    assert mgs.list_updated_games(state_dir, duplicated) == ["b"]


def test_list_updated_games_single_state_mapping(tmp_path):
    library = make_library(tmp_path, "lib")
    game_root = str(library / "steamapps" / "common" / "GameOne")
    state = mgs.read_game_state(game_root, APPID, [str(library)])
    state_dir = tmp_path / "state"
    mgs.record_state(state_dir, str(APPID), state)

    write_acf(library / "steamapps", buildid="2000", last_updated="1800000000")
    current = mgs.read_game_state(game_root, APPID, [str(library)])
    result = mgs.list_updated_games(state_dir, current)
    assert result == [str(APPID)]
    assert json.dumps(result)


# ---------------------------------------------------------------------------
# 模块属性
# ---------------------------------------------------------------------------


def test_module_exports():
    expected = {
        "find_steam_libraries",
        "find_appmanifest",
        "resolve_game_root",
        "read_game_state",
        "snapshot",
        "record_state",
        "load_state",
        "check_updated",
        "list_updated_games",
    }
    assert expected.issubset(set(mgs.__all__))
    for name in expected:
        assert callable(getattr(mgs, name))


def test_module_has_no_network_or_runtime_imports():
    source = inspect.getsource(mgs)
    import_lines = [
        line.strip()
        for line in source.splitlines()
        if line.strip().startswith(("import ", "from "))
    ]
    for line in import_lines:
        assert line not in (
            "import config",
            "import decky",
            "import vdf",
        ), line
        for forbidden in ("socket", "urllib", "requests", "aiohttp", "http.client"):
            assert forbidden not in line
