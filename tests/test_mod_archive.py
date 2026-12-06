"""Mod 压缩包安全检查与解压（mod_archive）测试。

覆盖：
- detect_format / is_supported / SUPPORTED_EXTENSIONS：魔数识别、扩展名兜底、
  大小写、缺失 / 目录 / 符号链接路径；
- inspect_archive：zip/tar 正常清单、root_prefix、空包、损坏包、路径穿越 /
  绝对路径 / 盘符、符号链接、加密 zip、重复条目、文件数 / 体积超限、分卷提示、
  7z/rar 通过 fake runner 的 ``7z l -slt`` 列表校验；
- extract_archive：zip/tar 真实临时包的安全解压、单顶层目录 source_root、
  反斜杠路径规范化、失败清理（含解压后复检失败）、目标目录保护；
- extract_archive 7z/rar：fake runner 模拟写文件、argv/cwd 约定、默认 subprocess
  调用（monkeypatch）、退出码 / 异常 / 符号链接 / 空结果 / 超限的清理；
- 所有成功返回值 JSON-safe，不联网、不执行包内文件、不触碰用户真实目录。

全部使用 pytest tmp_path。
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

import mod_archive as ma


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def assert_json_safe(value) -> None:
    """确保返回值可无损 JSON 序列化，且不含 bytes/Path/set/tuple。"""
    json.dumps(value, ensure_ascii=False)
    stack = [value]
    while stack:
        item = stack.pop()
        assert not isinstance(item, (bytes, bytearray, Path, set, tuple, frozenset))
        if isinstance(item, dict):
            for key, child in item.items():
                assert isinstance(key, str), f"非字符串 key: {key!r}"
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def write_bytes(path: Path, data) -> Path:
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def make_zip(path: Path, entries: dict, dirs=()) -> str:
    """按 {条目名: 内容} 建真实 zip；dirs 为显式目录条目。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for directory in dirs:
            info = zipfile.ZipInfo(str(directory).rstrip("/") + "/")
            info.external_attr = (stat.S_IFDIR | 0o755) << 16
            archive.writestr(info, b"")
        for name, data in entries.items():
            if isinstance(data, str):
                data = data.encode("utf-8")
            archive.writestr(str(name), data)
    return str(path)


def make_zip(path: Path, entries: dict, dirs=()) -> str:
    """按 {条目名: 内容} 建真实 zip；dirs 为显式目录条目。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for directory in dirs:
            info = zipfile.ZipInfo(str(directory).rstrip("/") + "/")
            info.external_attr = (stat.S_IFDIR | 0o755) << 16
            archive.writestr(info, b"")
        for name, data in entries.items():
            if isinstance(data, str):
                data = data.encode("utf-8")
            archive.writestr(str(name), data)
    return str(path)


def make_zip_raw(path: Path, entries) -> str:
    """entries 为 [(ZipInfo|str, bytes)]，用于构造重复条目 / 符号链接 / 加密标志。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return str(path)


def patch_zip_encrypted(path: Path) -> str:
    """把 zip 的 local/central 目录标志位打上“加密”位（0x1）。"""
    data = bytearray(Path(path).read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while True:
            index = data.find(signature, start)
            if index < 0:
                break
            flags = int.from_bytes(data[index + offset:index + offset + 2], "little") | 0x1
            data[index + offset:index + offset + 2] = flags.to_bytes(2, "little")
            start = index + 4
    Path(path).write_bytes(bytes(data))
    return str(path)


def make_tar(path: Path, members, data: dict | None = None) -> str:
    """members 为 TarInfo 列表；普通文件内容从 data[name] 取。"""
    data = data or {}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for member in members:
            if member.isreg():
                payload = data.get(member.name, b"")
                if isinstance(payload, str):
                    payload = payload.encode("utf-8")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            else:
                archive.addfile(member)
    return str(path)


def tar_info(name: str, *, kind=tarfile.REGTYPE, linkname: str = "", mode=0o644) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.type = kind
    info.mode = mode
    info.linkname = linkname
    return info


def tar_dir(name: str, mode=0o755) -> tarfile.TarInfo:
    info = tar_info(name, kind=tarfile.DIRTYPE, mode=mode)
    return info


def make_archive(tmp_path: Path, name: str, payload: bytes = b"") -> Path:
    return write_bytes(tmp_path / name, payload)


# 7z/rar 测试桩 -------------------------------------------------------------


def runner_creating(
    files: dict,
    *,
    returncode: int = 0,
    stderr: bytes = b"",
    calls=None,
    list_returncode: int = 0,
    list_stdout: str | None = None,
):
    """fake runner：``l`` 返回与 files 一致的列表；``x`` 往 cwd 写文件。

    解压阶段内部会先 inspect（``l``），因此桩必须同时支持两种动作；默认列表
    由 ``files`` 自动生成，也可用 ``list_stdout`` 覆盖。
    """
    listing = (
        list_stdout
        if list_stdout is not None
        else slt_listing(
            [
                {
                    "path": name,
                    "size": len(data.encode("utf-8"))
                    if isinstance(data, str)
                    else len(data),
                }
                for name, data in files.items()
            ]
        )
    )

    def _runner(argv, cwd):
        if calls is not None:
            calls.append((list(argv), cwd))
        action = str(argv[1]) if len(argv) > 1 else ""
        if action == "l":
            return subprocess.CompletedProcess(
                argv, list_returncode, stdout=listing.encode("utf-8"), stderr=b""
            )
        if returncode == 0:
            for relative, data in files.items():
                if isinstance(data, str):
                    data = data.encode("utf-8")
                target = Path(cwd) / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        return subprocess.CompletedProcess(argv, returncode, stdout=b"", stderr=stderr)

    return _runner


def runner_returning(*, returncode: int = 0, stdout: str = "", stderr: str = "", calls=None):
    """fake runner：只返回 stdout/stderr，不写文件。"""

    def _runner(argv, cwd):
        if calls is not None:
            calls.append((list(argv), cwd))
        return subprocess.CompletedProcess(
            argv, returncode, stdout=stdout.encode("utf-8"), stderr=stderr.encode("utf-8")
        )

    return _runner


def runner_raising(exc: BaseException):
    def _runner(argv, cwd):
        raise exc

    return _runner


def slt_listing(entries, archive_path: str = "/tmp/example.7z") -> str:
    """构造形如 ``7z l -slt`` 的输出文本。"""
    lines = [
        "7-Zip 23.01 (x64) : Copyright (c) 1999-2023 Igor Pavlov : 2023-06-20",
        "",
        f"Listing archive: {archive_path}",
        "",
        "--",
        f"Path = {archive_path}",
        "Type = 7z",
        "Physical Size = 4096",
        "Headers Size = 256",
        "",
        "----------",
    ]
    for entry in entries:
        lines.append(f"Path = {entry['path']}")
        lines.append(f"Size = {entry.get('size', 0)}")
        lines.append(f"Attributes = {entry.get('attributes', 'A_ -rw-r--r--')}")
        lines.append("Encrypted = " + ("+" if entry.get("encrypted") else "-"))
        lines.append("Method = LZMA2:24")
        if entry.get("link") is not None:
            lines.append(f"Symbolic Link = {entry['link']}")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 常量 / 格式识别
# ---------------------------------------------------------------------------


def test_supported_extensions_exact():
    assert ma.SUPPORTED_EXTENSIONS == {
        ".zip",
        ".7z",
        ".rar",
        ".tar",
        ".tar.gz",
        ".tgz",
    }


@pytest.mark.parametrize(
    "name",
    ["a.zip", "a.ZIP", "b.7z", "c.rar", "d.tar", "e.tar.gz", "f.TGZ"],
)
def test_is_supported_true(name):
    assert ma.is_supported(name) is True


@pytest.mark.parametrize(
    "name",
    ["a.txt", "a.gz", "archive.tar.bz2", "game.7z.001", "noext", "", None, 42],
)
def test_is_supported_false(name):
    assert ma.is_supported(name) is False


def test_detect_format_by_magic(tmp_path):
    cases = {
        "zip.bin": b"PK\x03\x04rest",
        "empty_zip.bin": b"PK\x05\x06" + b"\x00" * 18,
        "seven.bin": b"7z\xbc\xaf\x27\x1c" + b"rest",
        "rar4.bin": b"Rar!\x1a\x07\x00" + b"rest",
        "rar5.bin": b"Rar!\x1a\x07\x01\x00" + b"rest",
        "gzip.bin": b"\x1f\x8b\x08" + b"rest",
    }
    expected = {
        "zip.bin": "zip",
        "empty_zip.bin": "zip",
        "seven.bin": "7z",
        "rar4.bin": "rar",
        "rar5.bin": "rar",
        "gzip.bin": "tar",
    }
    for name, payload in cases.items():
        path = write_bytes(tmp_path / name, payload)
        assert ma.detect_format(path) == expected[name], name


def test_detect_format_real_tar_and_gzip(tmp_path):
    tar_path = make_tar(
        tmp_path / "real.tar.gz", [tar_info("a.txt")], {"a.txt": b"hello"}
    )
    assert ma.detect_format(tar_path) == "tar"
    # 改了扩展名也能按内容识别
    renamed = tmp_path / "renamed.bin"
    renamed.write_bytes(Path(tar_path).read_bytes())
    assert ma.detect_format(renamed) == "tar"


def test_detect_format_extension_fallback_for_corrupt(tmp_path):
    assert ma.detect_format(write_bytes(tmp_path / "bad.zip", b"garbage")) == "zip"
    assert ma.detect_format(write_bytes(tmp_path / "bad.tar.gz", b"garbage")) == "tar"
    assert ma.detect_format(write_bytes(tmp_path / "bad.7z", b"garbage")) == "7z"
    assert ma.detect_format(write_bytes(tmp_path / "bad.rar", b"garbage")) == "rar"


def test_detect_format_unknown_and_missing(tmp_path):
    assert ma.detect_format(write_bytes(tmp_path / "x.bin", b"nothing")) is None
    assert ma.detect_format(tmp_path / "missing.zip") is None
    assert ma.detect_format(tmp_path) is None
    target = write_bytes(tmp_path / "target.zip", b"PK\x03\x04rest")
    link = tmp_path / "link.zip"
    os.symlink(target, link)
    assert ma.detect_format(link) is None
    assert ma.detect_format(None) is None
    assert ma.detect_format(42) is None


@pytest.mark.parametrize(
    "name",
    ["game.7z.001", "game.zip.001", "game.part1.rar", "game.part2.rar", "game.r00", "game.z01"],
)
def test_looks_like_multi_volume_true(name):
    assert ma.looks_like_multi_volume(name) is True


@pytest.mark.parametrize("name", ["game.7z", "game.rar", "game.zip", "game.tar.gz", "x.txt"])
def test_looks_like_multi_volume_false(name):
    assert ma.looks_like_multi_volume(name) is False


# ---------------------------------------------------------------------------
# inspect_archive：zip
# ---------------------------------------------------------------------------


def test_inspect_zip_basic(tmp_path):
    path = make_zip(
        tmp_path / "mod.zip",
        {"Mod/a.txt": b"hello", "Mod/b/c.bin": b"\x00\x01"},
    )
    result = ma.inspect_archive(path)

    assert result["format"] == "zip"
    assert result["file_count"] == 2
    assert result["total_size"] == 7
    assert result["root_prefix"] == "Mod"
    assert result["entries"] == [
        {"name": "Mod/a.txt", "size": 5},
        {"name": "Mod/b/c.bin", "size": 2},
    ]
    assert result["warnings"] == []
    assert_json_safe(result)


def test_inspect_zip_flat_root_prefix_empty(tmp_path):
    path = make_zip(tmp_path / "flat.zip", {"a.txt": b"x", "b/c.txt": b"y"})
    result = ma.inspect_archive(path)
    assert result["root_prefix"] == ""
    assert [entry["name"] for entry in result["entries"]] == ["a.txt", "b/c.txt"]


def test_inspect_zip_multiple_roots_root_prefix_empty(tmp_path):
    path = make_zip(tmp_path / "multi.zip", {"modA/a.txt": b"x", "modB/b.txt": b"y"})
    assert ma.inspect_archive(path)["root_prefix"] == ""


def test_inspect_zip_explicit_directory_entry_ignored(tmp_path):
    path = make_zip(
        tmp_path / "dir.zip",
        {"Mod/a.txt": b"x"},
        dirs=["Mod/"],
    )
    result = ma.inspect_archive(path)
    assert result["file_count"] == 1
    assert result["entries"] == [{"name": "Mod/a.txt", "size": 1}]
    assert result["root_prefix"] == "Mod"


def test_inspect_zip_backslash_names_normalized_with_warning(tmp_path):
    path = make_raw_zip_backslash(tmp_path / "win.zip")
    result = ma.inspect_archive(path)
    assert result["entries"] == [{"name": "Mod/sub/a.txt", "size": 2}]
    assert result["warnings"]
    assert any("反斜杠" in warning for warning in result["warnings"])


def make_raw_zip_backslash(path: Path) -> str:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Mod\\sub\\a.txt", b"ok")
    return str(path)


@pytest.mark.parametrize(
    "bad_name",
    ["../evil.txt", "/abs/evil.txt", "C:/evil.txt", "C:\\evil.txt", "..\\evil.txt", "a/../../evil.txt"],
)
def test_inspect_zip_rejects_unsafe_paths(tmp_path, bad_name):
    path = make_zip_raw(tmp_path / "bad.zip", [(bad_name, b"evil")])
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(path)


def test_inspect_zip_rejects_symlink_entry(tmp_path):
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    path = make_zip_raw(tmp_path / "symlink.zip", [(info, b"/etc/passwd")])
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "符号链接" in str(excinfo.value)


def test_inspect_zip_rejects_encrypted(tmp_path):
    path = make_zip(tmp_path / "plain.zip", {"a.txt": b"secret"})
    patch_zip_encrypted(Path(path))
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "加密" in str(excinfo.value)


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_inspect_zip_rejects_duplicate_entries(tmp_path):
    path = make_zip_raw(
        tmp_path / "dup.zip",
        [(zipfile.ZipInfo("a.txt"), b"one"), (zipfile.ZipInfo("a.txt"), b"two")],
    )
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "重复" in str(excinfo.value)


def test_inspect_zip_rejects_empty(tmp_path):
    path = tmp_path / "empty.zip"
    with zipfile.ZipFile(path, "w"):
        pass
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "空" in str(excinfo.value)


def test_inspect_zip_rejects_corrupt(tmp_path):
    path = write_bytes(tmp_path / "corrupt.zip", b"this is not a zip file")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "损坏" in str(excinfo.value)


def test_inspect_zip_count_limit(tmp_path):
    path = make_zip(tmp_path / "many.zip", {f"f{i}.txt": b"x" for i in range(6)})
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path, max_files=5)
    assert "上限" in str(excinfo.value)
    # 恰好等于上限时可以
    assert ma.inspect_archive(path, max_files=6)["file_count"] == 6


def test_inspect_zip_size_limit_declared_size(tmp_path):
    # 高压缩率 3 MiB 零字节：声明解压后大小 3 MiB，压缩后很小。
    path = make_zip(tmp_path / "bomb.zip", {"bomb.bin": b"\x00" * (3 * 1024 * 1024)})
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path, max_bytes=1024 * 1024)
    assert "上限" in str(excinfo.value)


def test_inspect_rejects_unsupported_and_missing(tmp_path):
    unsupported = write_bytes(tmp_path / "a.txt", b"x")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(unsupported)
    assert "不支持" in str(excinfo.value)

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(tmp_path / "nope.zip")
    assert "不存在" in str(excinfo.value)

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(tmp_path)
    assert "不是普通文件" in str(excinfo.value)


def test_inspect_rejects_symlink_archive_path(tmp_path):
    target = make_zip(tmp_path / "real.zip", {"a.txt": b"x"})
    link = tmp_path / "link.zip"
    os.symlink(target, link)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(link)
    assert "符号链接" in str(excinfo.value)


@pytest.mark.parametrize("name", ["game.7z.001", "game.part1.rar", "game.zip.001"])
def test_inspect_rejects_multi_volume_with_hint(tmp_path, name):
    payload = b"7z\xbc\xaf\x27\x1c" if name.startswith("game.7z") else b"Rar!\x1a\x07\x00"
    path = make_archive(tmp_path, name, payload)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "分卷" in str(excinfo.value)


def test_inspect_invalid_limits(tmp_path):
    path = make_zip(tmp_path / "mod.zip", {"a.txt": b"x"})
    with pytest.raises(ValueError):
        ma.inspect_archive(path, max_files=0)
    with pytest.raises(ValueError):
        ma.inspect_archive(path, max_bytes=-1)
    with pytest.raises(ValueError):
        ma.inspect_archive(path, max_files="many")
    with pytest.raises(ValueError):
        ma.inspect_archive(path, max_bytes=object())


# ---------------------------------------------------------------------------
# inspect_archive：tar
# ---------------------------------------------------------------------------


def test_inspect_tar_basic(tmp_path):
    path = make_tar(
        tmp_path / "mod.tar.gz",
        [tar_dir("Mod"), tar_dir("Mod/sub"), tar_info("Mod/a.txt"), tar_info("Mod/sub/b.bin")],
        {"Mod/a.txt": b"hello", "Mod/sub/b.bin": b"\x00\x01"},
    )
    result = ma.inspect_archive(path)
    assert result["format"] == "tar"
    assert result["file_count"] == 2
    assert result["total_size"] == 7
    assert result["root_prefix"] == "Mod"
    assert result["entries"] == [
        {"name": "Mod/a.txt", "size": 5},
        {"name": "Mod/sub/b.bin", "size": 2},
    ]
    assert result["warnings"] == []
    assert_json_safe(result)


def test_inspect_tar_dot_root_entry_ignored(tmp_path):
    source = tmp_path / "source"
    write_bytes(source / "a.txt", b"x")
    archive_path = tmp_path / "dot.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(str(source), arcname=".")
    result = ma.inspect_archive(archive_path)
    assert result["entries"] == [{"name": "a.txt", "size": 1}]
    assert result["root_prefix"] == ""


@pytest.mark.parametrize(
    "bad_name",
    ["../evil.txt", "/abs/evil.txt", "C:/evil.txt", "C:\\evil.txt", "a/../../evil.txt"],
)
def test_inspect_tar_rejects_unsafe_paths(tmp_path, bad_name):
    path = make_tar(tmp_path / "bad.tar.gz", [tar_info(bad_name)], {bad_name: b"evil"})
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(path)


@pytest.mark.parametrize(
    "member",
    [
        tar_info("link", kind=tarfile.SYMTYPE, linkname="/etc/passwd"),
        tar_info("link", kind=tarfile.LNKTYPE, linkname="target"),
        tar_info("fifo", kind=tarfile.FIFOTYPE),
    ],
)
def test_inspect_tar_rejects_link_and_special(tmp_path, member):
    path = make_tar(tmp_path / "bad.tar.gz", [member])
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(path)


def test_inspect_tar_rejects_empty_and_corrupt(tmp_path):
    empty = tmp_path / "empty.tar.gz"
    with tarfile.open(empty, "w:gz"):
        pass
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(empty)
    assert "空" in str(excinfo.value)

    corrupt = write_bytes(tmp_path / "corrupt.tar.gz", b"not a tar file")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(corrupt)
    assert "损坏" in str(excinfo.value)


def test_inspect_tar_limits(tmp_path):
    members = [tar_info(f"f{i}.txt") for i in range(3)]
    path = make_tar(
        tmp_path / "mod.tar.gz", members, {member.name: b"12345" for member in members}
    )
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(path, max_files=2)
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(path, max_bytes=10)


def test_inspect_tar_rejects_duplicate_entries(tmp_path):
    members = [tar_info("a.txt"), tar_info("a.txt")]
    path = make_tar(tmp_path / "dup.tar.gz", members, {"a.txt": b"x"})
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(path)
    assert "重复" in str(excinfo.value)


# ---------------------------------------------------------------------------
# inspect_archive：7z / rar（fake runner 列表）
# ---------------------------------------------------------------------------


def test_inspect_7z_listing_via_runner(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    listing = slt_listing(
        [
            {"path": "Mod", "size": 0, "attributes": "D_ drwxr-xr-x"},
            {"path": "Mod/a.txt", "size": 5},
            {"path": "Mod/sub/b.bin", "size": 2},
        ],
        archive_path=str(archive),
    )
    result = ma.inspect_archive(archive, runner=runner_returning(stdout=listing))

    assert result["format"] == "7z"
    assert result["file_count"] == 2
    assert result["total_size"] == 7
    assert result["root_prefix"] == "Mod"
    assert result["entries"] == [
        {"name": "Mod/a.txt", "size": 5},
        {"name": "Mod/sub/b.bin", "size": 2},
    ]
    assert_json_safe(result)


def test_inspect_rar_listing_via_runner(tmp_path):
    archive = make_archive(tmp_path, "mod.rar", b"Rar!\x1a\x07\x00" + b"fake")
    listing = slt_listing([{"path": "a.txt", "size": 3}], archive_path=str(archive))
    result = ma.inspect_archive(archive, runner=runner_returning(stdout=listing))
    assert result["format"] == "rar"
    assert result["entries"] == [{"name": "a.txt", "size": 3}]
    assert result["root_prefix"] == ""


def test_inspect_7z_runner_receives_list_command(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    calls = []
    runner = runner_returning(
        stdout=slt_listing([{"path": "a.txt", "size": 1}], archive_path=str(archive)),
        calls=calls,
    )
    ma.inspect_archive(archive, runner=runner)
    argv, cwd = calls[0]
    assert argv[0] == "7z"
    assert "l" in argv and "-slt" in argv
    assert argv[-1] == str(archive)
    assert cwd == str(tmp_path)


def test_inspect_7z_rejects_encrypted_listing(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    listing = slt_listing([{"path": "a.txt", "size": 1, "encrypted": True}])
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout=listing))
    assert "加密" in str(excinfo.value)


def test_inspect_7z_rejects_symlink_listing(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    listing = slt_listing(
        [{"path": "link", "size": 10, "attributes": "L_ lrwxrwxrwx", "link": "/etc/passwd"}]
    )
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout=listing))
    assert "符号链接" in str(excinfo.value)


def test_inspect_7z_rejects_unsafe_listing_path(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    listing = slt_listing([{"path": "../evil.txt", "size": 1}])
    with pytest.raises(ma.ArchiveError):
        ma.inspect_archive(archive, runner=runner_returning(stdout=listing))


def test_inspect_7z_rejects_empty_and_unparsable_listing(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout=slt_listing([])))
    assert "空" in str(excinfo.value)

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout="not a 7z listing"))
    assert "无法" in str(excinfo.value)


def test_inspect_7z_without_tool_or_runner_readable_error(tmp_path, monkeypatch):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    monkeypatch.setattr(ma, "_find_seven_zip", lambda: "")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive)
    assert "7z" in str(excinfo.value)


def test_inspect_7z_failed_listing_reports_exit_code(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    runner = runner_returning(returncode=2, stderr="Cannot open encrypted archive")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner)
    assert "退出码" in str(excinfo.value)
    assert "Cannot open encrypted archive" in str(excinfo.value)


# ---------------------------------------------------------------------------
# extract_archive：zip
# ---------------------------------------------------------------------------


def test_extract_zip_flat(tmp_path):
    archive = make_zip(
        tmp_path / "mod.zip", {"a.txt": b"hello", "dir/b.txt": b"world"}
    )
    dest = tmp_path / "out"
    result = ma.extract_archive(archive, dest)

    assert result["format"] == "zip"
    assert result["source_root"] == str(dest)
    assert result["files"] == ["a.txt", "dir/b.txt"]
    assert result["skipped"] == []
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert (dest / "dir" / "b.txt").read_bytes() == b"world"
    assert_json_safe(result)


def test_extract_zip_single_top_directory_source_root(tmp_path):
    archive = make_zip(
        tmp_path / "mod.zip",
        {"Mod/a.txt": b"a", "Mod/sub/b.txt": b"b"},
        dirs=["Mod/"],
    )
    dest = tmp_path / "out"
    result = ma.extract_archive(archive, dest)

    assert result["source_root"] == str(dest / "Mod")
    assert result["files"] == ["Mod/a.txt", "Mod/sub/b.txt"]
    assert (dest / "Mod" / "sub" / "b.txt").read_bytes() == b"b"


def test_extract_zip_backslash_paths_normalized(tmp_path):
    archive = make_raw_zip_backslash(tmp_path / "win.zip")
    dest = tmp_path / "out"
    result = ma.extract_archive(archive, dest)
    assert result["source_root"] == str(dest / "Mod")
    assert result["files"] == ["Mod/sub/a.txt"]
    assert (dest / "Mod" / "sub" / "a.txt").read_bytes() == b"ok"


@pytest.mark.parametrize(
    "bad_name",
    ["../evil.txt", "/abs/evil.txt", "C:/evil.txt", "a/../../evil.txt"],
)
def test_extract_zip_rejects_unsafe_paths_and_cleans(tmp_path, bad_name):
    archive = make_zip_raw(tmp_path / "bad.zip", [(bad_name, b"evil")])
    dest = tmp_path / "out"
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(archive, dest)
    assert dest.is_dir()
    assert list(dest.iterdir()) == []
    assert not (tmp_path / "evil.txt").exists()


def test_extract_zip_rejects_symlink_and_encrypted(tmp_path):
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    symlink_archive = make_zip_raw(tmp_path / "symlink.zip", [(info, b"/etc/passwd")])
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(symlink_archive, tmp_path / "out1")

    plain = make_zip(tmp_path / "plain.zip", {"a.txt": b"x"})
    encrypted = tmp_path / "encrypted.zip"
    encrypted.write_bytes(Path(plain).read_bytes())
    patch_zip_encrypted(encrypted)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(encrypted, tmp_path / "out2")
    assert "加密" in str(excinfo.value)


def test_extract_zip_rejects_empty_corrupt_and_limits(tmp_path):
    empty_archive = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_archive, "w"):
        pass
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(empty_archive, tmp_path / "out1")

    corrupt = write_bytes(tmp_path / "corrupt.zip", b"garbage")
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(corrupt, tmp_path / "out2")

    many = make_zip(tmp_path / "many.zip", {f"f{i}.txt": b"x" for i in range(4)})
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(many, tmp_path / "out3", max_files=3)

    big = make_zip(tmp_path / "big.zip", {"big.bin": b"\x00" * (2 * 1024 * 1024)})
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(big, tmp_path / "out4", max_bytes=1024 * 1024)


def test_extract_zip_failure_after_writing_cleans_new_dest(tmp_path, monkeypatch):
    archive = make_zip(tmp_path / "mod.zip", {"Mod/a.txt": b"hello"})
    dest = tmp_path / "out"

    def boom(_dest, _file_limit, _byte_limit):
        raise ma.ArchiveError("解压后校验失败")

    monkeypatch.setattr(ma, "_scan_extracted", boom)
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(archive, dest)
    assert dest.is_dir()
    assert list(dest.iterdir()) == []


def test_extract_zip_failure_preserves_preexisting_dest_content(tmp_path, monkeypatch):
    archive = make_zip(tmp_path / "mod.zip", {"Mod/a.txt": b"hello"})
    dest = tmp_path / "out"
    dest.mkdir()
    sentinel = dest / "keep.txt"
    sentinel.write_bytes(b"keep")

    def boom(_dest, _file_limit, _byte_limit):
        raise ma.ArchiveError("解压后校验失败")

    monkeypatch.setattr(ma, "_scan_extracted", boom)
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(archive, dest)
    assert sentinel.read_bytes() == b"keep"
    assert not (dest / "Mod").exists()


def test_extract_zip_creates_nested_dest_and_accepts_path_objects(tmp_path):
    archive = make_zip(tmp_path / "mod.zip", {"a.txt": b"hello"})
    dest = tmp_path / "nested" / "deeper" / "out"
    result = ma.extract_archive(archive, dest)
    assert result["source_root"] == str(dest)
    assert (dest / "a.txt").read_bytes() == b"hello"


def test_extract_rejects_bad_dest(tmp_path):
    archive = make_zip(tmp_path / "mod.zip", {"a.txt": b"x"})
    file_dest = write_bytes(tmp_path / "not_a_dir", b"x")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, file_dest)
    assert "不是目录" in str(excinfo.value)

    link_dest = tmp_path / "link_dest"
    os.symlink(tmp_path / "real_dest", link_dest)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, link_dest)
    assert "符号链接" in str(excinfo.value)


def test_extract_rejects_multi_volume_and_unsupported(tmp_path):
    volume = make_archive(tmp_path, "game.7z.001", b"7z\xbc\xaf\x27\x1c")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(volume, tmp_path / "out1")
    assert "分卷" in str(excinfo.value)

    unsupported = write_bytes(tmp_path / "a.txt", b"x")
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(unsupported, tmp_path / "out2")


def test_extract_rejects_symlink_archive_path(tmp_path):
    target = make_zip(tmp_path / "real.zip", {"a.txt": b"x"})
    link = tmp_path / "link.zip"
    os.symlink(target, link)
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(link, tmp_path / "out")


# ---------------------------------------------------------------------------
# extract_archive：tar
# ---------------------------------------------------------------------------


def test_extract_tar_basic(tmp_path):
    path = make_tar(
        tmp_path / "mod.tar.gz",
        [tar_dir("Mod"), tar_info("Mod/a.txt"), tar_info("Mod/sub/b.bin")],
        {"Mod/a.txt": b"hello", "Mod/sub/b.bin": b"\x00\x01"},
    )
    dest = tmp_path / "out"
    result = ma.extract_archive(path, dest)

    assert result["format"] == "tar"
    assert result["source_root"] == str(dest / "Mod")
    assert result["files"] == ["Mod/a.txt", "Mod/sub/b.bin"]
    assert (dest / "Mod" / "a.txt").read_bytes() == b"hello"
    assert (dest / "Mod" / "sub" / "b.bin").read_bytes() == b"\x00\x01"
    assert_json_safe(result)


def test_extract_tar_flat_and_dot_root(tmp_path):
    source = tmp_path / "source"
    write_bytes(source / "a.txt", b"x")
    archive_path = tmp_path / "dot.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(str(source), arcname=".")
    dest = tmp_path / "out"
    result = ma.extract_archive(archive_path, dest)
    assert result["source_root"] == str(dest)
    assert result["files"] == ["a.txt"]
    assert (dest / "a.txt").read_bytes() == b"x"


@pytest.mark.parametrize(
    "bad_name",
    ["../evil.txt", "/abs/evil.txt", "C:/evil.txt", "a/../../evil.txt"],
)
def test_extract_tar_rejects_unsafe_paths_and_cleans(tmp_path, bad_name):
    path = make_tar(tmp_path / "bad.tar.gz", [tar_info(bad_name)], {bad_name: b"evil"})
    dest = tmp_path / "out"
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(path, dest)
    assert dest.is_dir()
    assert list(dest.iterdir()) == []
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.parametrize(
    "member",
    [
        tar_info("link", kind=tarfile.SYMTYPE, linkname="/etc/passwd"),
        tar_info("link", kind=tarfile.LNKTYPE, linkname="target"),
        tar_info("fifo", kind=tarfile.FIFOTYPE),
    ],
)
def test_extract_tar_rejects_links_and_special(tmp_path, member):
    path = make_tar(tmp_path / "bad.tar.gz", [member])
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(path, tmp_path / "out")


def test_extract_tar_rejects_empty_and_corrupt(tmp_path):
    empty = tmp_path / "empty.tar.gz"
    with tarfile.open(empty, "w:gz"):
        pass
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(empty, tmp_path / "out1")

    corrupt = write_bytes(tmp_path / "corrupt.tar.gz", b"garbage")
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(corrupt, tmp_path / "out2")


def test_extract_tar_limits(tmp_path):
    members = [tar_info(f"f{i}.txt") for i in range(3)]
    path = make_tar(path_safe(tmp_path / "mod.tar.gz"), members, {m.name: b"12345" for m in members})
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(path, tmp_path / "out", max_files=2)


def path_safe(value: Path) -> Path:
    """占位辅助：保证构建 tar 时父目录存在。"""
    value.parent.mkdir(parents=True, exist_ok=True)
    return value


# ---------------------------------------------------------------------------
# extract_archive：7z / rar（fake runner）
# ---------------------------------------------------------------------------


def test_extract_7z_fake_runner_creates_files(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    calls = []
    runner = runner_creating(
        {"Mod/a.txt": b"hello", "Mod/sub/b.bin": b"\x00\x01"}, calls=calls
    )
    result = ma.extract_archive(archive, dest, runner=runner)

    assert result["format"] == "7z"
    assert result["source_root"] == str(dest / "Mod")
    assert result["files"] == ["Mod/a.txt", "Mod/sub/b.bin"]
    # 先 l（inspect）再 x（解压）；解压的 cwd 是目标目录。
    actions = [call[0][1] for call in calls]
    assert actions == ["l", "x"]
    list_argv, list_cwd = calls[0]
    assert list_argv[:3] == ["7z", "l", "-slt"]
    assert list_cwd == str(tmp_path)
    extract_argv, extract_cwd = calls[1]
    assert extract_argv[:3] == ["7z", "x", "-y"]
    assert f"-o{dest}" in extract_argv
    assert extract_argv[-1] == str(archive)
    assert extract_cwd == str(dest)
    assert_json_safe(result)


def test_extract_rar_fake_runner(tmp_path):
    archive = make_archive(tmp_path, "mod.rar", b"Rar!\x1a\x07\x00" + b"fake")
    dest = tmp_path / "out"
    runner = runner_creating({"a.txt": b"data"})
    result = ma.extract_archive(archive, dest, runner=runner)
    assert result["format"] == "rar"
    assert result["source_root"] == str(dest)
    assert result["files"] == ["a.txt"]
    assert (dest / "a.txt").read_bytes() == b"data"


def test_extract_7z_runner_none_return_means_success(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    writer = runner_creating({"a.txt": b"x"})

    def runner(argv, cwd):
        result = writer(argv, cwd)
        if str(argv[1]) == "l":
            return result
        return None

    result = ma.extract_archive(archive, tmp_path / "out", runner=runner)
    assert result["files"] == ["a.txt"]


def test_extract_7z_runner_failure_reports_and_cleans(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    # inspect 成功，解压写了一半后失败：必须清理本次写入。
    runner = runner_creating(
        {"partial.txt": b"x"}, returncode=2, stderr=b"Wrong password?"
    )
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner)
    message = str(excinfo.value)
    assert "退出码" in message
    assert "Wrong password?" in message
    assert dest.is_dir()
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize(
    "exc, expected",
    [
        (FileNotFoundError("7z missing"), "未找到 7z"),
        (OSError("cannot exec"), "无法执行"),
        (RuntimeError("boom"), "失败"),
    ],
)
def test_extract_7z_runner_exception_readable(tmp_path, exc, expected):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, tmp_path / "out", runner=runner_raising(exc))
    assert expected in str(excinfo.value)


def test_extract_7z_missing_tool_readable_error(tmp_path, monkeypatch):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    monkeypatch.setattr(ma, "_find_seven_zip", lambda: "")
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest)
    assert "7z" in str(excinfo.value)
    # 没有写任何东西：目标目录都不应该被创建
    assert not dest.exists()


def test_extract_7z_empty_result_rejected_and_cleaned(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    # inspect 阶段就发现空包：解压前拒绝，目标目录不会被创建。
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner_returning(stdout=slt_listing([])))
    assert "空" in str(excinfo.value)
    assert not dest.exists()


def test_extract_7z_rejects_symlink_created_by_tool(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    entries = {"Mod/a.txt": b"x"}
    lister = runner_creating(entries)

    def runner(argv, cwd):
        if str(argv[1]) == "l":
            return lister(argv, cwd)
        target = Path(cwd) / "Mod" / "a.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        os.symlink("/etc/passwd", Path(cwd) / "escape_link")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner)
    assert "符号链接" in str(excinfo.value)
    assert list(dest.iterdir()) == []


def test_extract_7z_top_level_limits_are_checked_before_writing(tmp_path):
    """条目数 / 声明体积超限在 inspect 阶段拒绝，不会先解压再复检。"""
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")

    count_dest = tmp_path / "out_count"
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(
            archive,
            count_dest,
            runner=runner_creating({"a.txt": b"1", "b.txt": b"2", "c.txt": b"3"}),
            max_files=2,
        )
    assert "上限" in str(excinfo.value)
    assert not count_dest.exists()

    size_dest = tmp_path / "out_size"
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(
            archive,
            size_dest,
            runner=runner_creating({"big.bin": b"x" * 4096}),
            max_bytes=1024,
        )
    assert "上限" in str(excinfo.value)
    assert not size_dest.exists()


def test_extract_7z_default_subprocess_runner(tmp_path, monkeypatch):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    calls = []
    listing = slt_listing([{"path": "Mod/a.txt", "size": 5}], str(archive))

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        if "l" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=listing.encode("utf-8"), stderr=b""
            )
        cwd = kwargs.get("cwd")
        target = Path(cwd) / "Mod" / "a.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"hello")
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(ma.shutil, "which", lambda name: "/opt/7z" if name == "7z" else None)
    monkeypatch.setattr(ma.subprocess, "run", fake_run)

    result = ma.extract_archive(archive, dest)
    assert result["format"] == "7z"
    assert result["source_root"] == str(dest / "Mod")
    assert [call[0][1] for call in calls] == ["l", "x"]
    extract_argv, extract_kwargs = calls[1]
    assert extract_argv == ["/opt/7z", "x", "-y", f"-o{dest}", str(archive)]
    assert extract_kwargs.get("cwd") == str(dest)
    assert extract_kwargs.get("check") is False
    # 默认 runner 带 300 秒超时，避免 7z 卡死。
    assert extract_kwargs.get("timeout") == 300
    assert calls[0][1].get("timeout") == 300


# ---------------------------------------------------------------------------
# 综合：返回 JSON-safe、不越界写入
# ---------------------------------------------------------------------------


def test_all_success_returns_json_safe(tmp_path):
    zip_path = make_zip(tmp_path / "mod.zip", {"Mod/a.txt": b"x"})
    tar_path = make_tar(tmp_path / "mod.tar.gz", [tar_info("a.txt")], {"a.txt": b"y"})
    seven_path = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")

    for inspected in (
        ma.inspect_archive(zip_path),
        ma.inspect_archive(tar_path),
        ma.inspect_archive(
            seven_path,
            runner=runner_returning(
                stdout=slt_listing([{"path": "a.txt", "size": 1}], str(seven_path))
            ),
        ),
    ):
        assert_json_safe(inspected)

    for extracted in (
        ma.extract_archive(zip_path, tmp_path / "z"),
        ma.extract_archive(tar_path, tmp_path / "t"),
        ma.extract_archive(
            seven_path, tmp_path / "s", runner=runner_creating({"a.txt": b"z"})
        ),
    ):
        assert_json_safe(extracted)


def test_extract_never_writes_outside_dest(tmp_path):
    archive = make_zip(tmp_path / "mod.zip", {"Mod/a.txt": b"x"})
    dest = tmp_path / "out"
    result = ma.extract_archive(archive, dest)
    for relative in result["files"]:
        resolved = (dest / relative).resolve()
        assert str(resolved).startswith(str(dest.resolve()) + os.sep)


def test_extract_7z_skipped_is_empty_list(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    result = ma.extract_archive(
        archive, tmp_path / "out", runner=runner_creating({"a.txt": b"x"})
    )
    assert result["skipped"] == []


@pytest.mark.parametrize("kind", ["int", "tuple"])
def test_extract_7z_runner_alternate_return_types(tmp_path, kind):
    """runner 返回整数退出码 / (退出码, stdout, stderr) 元组也按约定处理。"""
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    listing = slt_listing([{"path": "a.txt", "size": 1}], str(archive))

    def runner(argv, cwd):
        if str(argv[1]) == "l":
            return (0, listing.encode("utf-8"), b"")
        target = Path(cwd) / "a.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        if kind == "int":
            return 0
        return (0, b"", b"")

    result = ma.extract_archive(archive, dest, runner=runner)
    assert result["format"] == "7z"
    assert result["files"] == ["a.txt"]


# ---------------------------------------------------------------------------
# P2-2 条目物化 DoS：tar 流式 / zip 轻量计数 / 7z inspect 上限
# ---------------------------------------------------------------------------


def test_inspect_tar_streams_and_rejects_too_many_entries(tmp_path, monkeypatch):
    """1 万条目 tar + max_files=100 流式快速失败，不再调用 getmembers()。"""
    path = tmp_path / "many.tar"
    with tarfile.open(path, "w") as archive:
        for index in range(10_000):
            info = tarfile.TarInfo(name=f"f{index:05d}.txt")
            info.size = 0
            archive.addfile(info)

    def forbidden_getmembers(*args, **kwargs):
        raise AssertionError("tar 检查不应调用 getmembers()")

    monkeypatch.setattr(
        tarfile.TarFile, "getmembers", forbidden_getmembers, raising=False
    )
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(str(path), max_files=100)
    assert "上限" in str(excinfo.value)

    dest = tmp_path / "out"
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(str(path), dest, max_files=100)
    assert "上限" in str(excinfo.value)


def test_inspect_zip_uses_central_directory_precheck(tmp_path, monkeypatch):
    """zip 复用打开时已有的条目列表做长度预检，不额外调用 infolist()。"""
    small = make_zip(tmp_path / "small.zip", {f"f{i}.txt": b"x" for i in range(3)})

    def forbidden_infolist(*args, **kwargs):
        raise AssertionError("zip 检查不应调用 infolist()")

    monkeypatch.setattr(zipfile.ZipFile, "infolist", forbidden_infolist, raising=False)
    assert ma.inspect_archive(small)["file_count"] == 3

    many = make_zip(tmp_path / "many.zip", {f"f{i}.txt": b"x" for i in range(1000)})
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(many, max_files=100)
    assert "上限" in str(excinfo.value)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(many, tmp_path / "out", max_files=100)
    assert "上限" in str(excinfo.value)


def test_parse_7z_listing_stops_at_max_items():
    text = slt_listing([{"path": f"f{i}.txt", "size": 0} for i in range(500)])
    has_separator, items = ma._parse_7z_listing(text, max_items=5)
    assert has_separator is True
    assert len(items) == 5


def test_inspect_7z_rejects_huge_listing_at_entry_limit(tmp_path):
    archive = make_archive(tmp_path, "many.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    entries = [{"path": f"f{i}.txt", "size": 1} for i in range(5000)]
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(
            archive,
            runner=runner_returning(stdout=slt_listing(entries)),
            max_files=10,
        )
    assert "上限" in str(excinfo.value)


def test_inspect_7z_directory_entries_count_toward_limit(tmp_path):
    archive = make_archive(tmp_path, "dirs.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    entries = [
        {"path": "Mod", "size": 0, "attributes": "D_ drwxr-xr-x"},
        {"path": "Mod/sub", "size": 0, "attributes": "D_ drwxr-xr-x"},
        {"path": "Mod/a.txt", "size": 1},
    ]
    listing = slt_listing(entries)
    # 2 个目录 + 1 个文件：max_files=2 时目录也占条目预算。
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout=listing), max_files=2)
    assert "上限" in str(excinfo.value)
    result = ma.inspect_archive(archive, runner=runner_returning(stdout=listing), max_files=3)
    assert result["file_count"] == 1
    assert result["entries"] == [{"name": "Mod/a.txt", "size": 1}]


def test_inspect_7z_rejects_oversized_stdout(tmp_path, monkeypatch):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    monkeypatch.setattr(ma, "MAX_TOOL_STDOUT_BYTES", 64)
    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.inspect_archive(archive, runner=runner_returning(stdout="x" * 200))
    assert "输出超过上限" in str(excinfo.value)


def test_default_runner_sets_tool_timeout(monkeypatch):
    assert ma.TOOL_TIMEOUT_SECONDS == 300
    assert ma.MAX_TOOL_STDOUT_BYTES == 64 * 1024 * 1024
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(ma.subprocess, "run", fake_run)
    ma._default_runner(["7z", "l"], None)
    assert calls[0][1]["timeout"] == 300
    assert calls[0][1]["stdin"] is subprocess.DEVNULL


def test_extract_7z_timeout_is_readable(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")

    def runner(argv, cwd):
        raise subprocess.TimeoutExpired(cmd=list(argv), timeout=300)

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, tmp_path / "out", runner=runner)
    assert "超时" in str(excinfo.value)


# ---------------------------------------------------------------------------
# P2-5 7z/rar 解压纵深防护
# ---------------------------------------------------------------------------


def test_extract_7z_internal_inspect_rejects_unsafe_listing(tmp_path):
    """调用方不 inspect 也没关系：extract 内部强制检查，越界路径解压前拒绝。"""
    archive = make_archive(tmp_path, "evil.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    listing = slt_listing([{"path": "../evil.txt", "size": 5}])
    with pytest.raises(ma.ArchiveError):
        ma.extract_archive(archive, dest, runner=runner_returning(stdout=listing))
    assert not dest.exists()


def test_extract_7z_rejects_ancestor_escape_and_cleans(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    lister = runner_creating({"a.txt": b"x"})

    def runner(argv, cwd):
        if str(argv[1]) == "l":
            return lister(argv, cwd)
        Path(cwd, "a.txt").write_bytes(b"x")
        Path(cwd).parent.joinpath("escaped.txt").write_bytes(b"evil")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner)
    assert "越界" in str(excinfo.value)
    assert not (tmp_path / "escaped.txt").exists()
    assert list(dest.iterdir()) == []


def test_extract_7z_rejects_extra_file_not_in_listing(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    lister = runner_creating({"a.txt": b"x"})

    def runner(argv, cwd):
        if str(argv[1]) == "l":
            return lister(argv, cwd)
        Path(cwd, "a.txt").write_bytes(b"x")
        Path(cwd, "extra.txt").write_bytes(b"evil")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner)
    assert "清单之外" in str(excinfo.value)
    assert list(dest.iterdir()) == []


def test_extract_7z_rejects_missing_listed_file(tmp_path):
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    lister = runner_creating({"a.txt": b"x", "b.txt": b"y"})

    def runner(argv, cwd):
        if str(argv[1]) == "l":
            return lister(argv, cwd)
        Path(cwd, "a.txt").write_bytes(b"x")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(ma.ArchiveError) as excinfo:
        ma.extract_archive(archive, dest, runner=runner)
    assert "缺少" in str(excinfo.value)
    assert list(dest.iterdir()) == []


def test_extract_7z_directory_entries_ignored_in_result_comparison(tmp_path):
    """inspect 清单里的目录条目与解压后的目录允许存在，只比较普通文件集合。"""
    archive = make_archive(tmp_path, "mod.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    entries = [
        {"path": "Mod", "size": 0, "attributes": "D_ drwxr-xr-x"},
        {"path": "Mod/a.txt", "size": 1},
    ]
    result = ma.extract_archive(
        archive,
        tmp_path / "out",
        runner=runner_creating({"Mod/a.txt": b"x"}, list_stdout=slt_listing(entries)),
    )
    assert result["files"] == ["Mod/a.txt"]


# ---------------------------------------------------------------------------
# P3 解压过滤 macOS 垃圾条目
# ---------------------------------------------------------------------------


def test_inspect_and_extract_filter_macos_junk_zip(tmp_path):
    archive = make_zip(
        tmp_path / "junk.zip",
        {
            "__MACOSX/._a.txt": b"junk",
            ".DS_Store": b"junk",
            "Mod/a.txt": b"ok",
        },
    )
    inspected = ma.inspect_archive(archive)
    assert [entry["name"] for entry in inspected["entries"]] == ["Mod/a.txt"]

    dest = tmp_path / "out"
    result = ma.extract_archive(archive, dest)
    assert result["files"] == ["Mod/a.txt"]
    assert not (dest / "__MACOSX").exists()
    assert not (dest / ".DS_Store").exists()
    assert (dest / "Mod" / "a.txt").read_bytes() == b"ok"


def test_extract_7z_filters_macos_junk(tmp_path):
    archive = make_archive(tmp_path, "junk.7z", b"7z\xbc\xaf\x27\x1c" + b"fake")
    dest = tmp_path / "out"
    entries = {
        "__MACOSX/._a.txt": b"junk",
        ".DS_Store": b"junk",
        "Mod/a.txt": b"ok",
    }
    result = ma.extract_archive(archive, dest, runner=runner_creating(entries))
    assert result["files"] == ["Mod/a.txt"]
    assert not (dest / "__MACOSX").exists()
    assert not (dest / ".DS_Store").exists()
    assert (dest / "Mod" / "a.txt").read_bytes() == b"ok"
