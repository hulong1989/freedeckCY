"""scripts/check_release.py 的离线测试。

全部用例只在 pytest 的 tmp_path 里构造假仓库 / 假 zip，不联网、不读写真实仓库、
不依赖 Windows / Linux 特定路径；覆盖版本、CHANGELOG、README、dist、运行时、
发布 zip 结构与排除目录等检查，以及 --repo / --zip 参数行为。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_release.py"

# 固定 mtime，避免依赖当前时间；dist 比 src 新 60 秒（正常发布状态）。
BASE_TS = 1_700_000_000.0
ARCHES = ("x86_64", "aarch64")
RUNTIME_FILES = (
    "aria2/{arch}/aria2c",
    "7z/{arch}/7zz",
    "node/{arch}/bin/node",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("check_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 的字符串注解需要能从 sys.modules 找到定义模块，动态加载时先注册。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_repo(
    root: Path,
    version: str = "1.2.3",
    *,
    archs: tuple[str, ...] = ARCHES,
    with_runtime: bool = True,
    with_sourcemap: bool = True,
    changelog: str | None = None,
    readme: str | None = None,
) -> Path:
    """构造一个满足全部发布条件的最小仓库；参数用于制造各类失败场景。"""
    _write(root / "package.json", json.dumps({"name": "freedeckcy", "version": version}))
    if changelog is None:
        changelog = f"# Changelog\n\n## v{version}\n\n- 发布\n"
    _write(root / "CHANGELOG.md", changelog)
    if readme is None:
        readme = f"# 项目\n\n当前版本 **{version}**。\n"
    _write(root / "README.md", readme)
    _write(root / "dist" / "index.js", "console.log('dist');\n")
    if with_sourcemap:
        _write(root / "dist" / "index.js.map", "{}\n")
    _write(root / "src" / "index.tsx", "// src\n")
    if with_runtime:
        for arch in archs:
            for template in RUNTIME_FILES:
                _write(root / "defaults" / "runtime" / template.format(arch=arch), "bin\n")
    os.utime(root / "src" / "index.tsx", (BASE_TS, BASE_TS))
    os.utime(root / "dist" / "index.js", (BASE_TS + 60, BASE_TS + 60))
    return root


def _zip_entries(
    *,
    top: str = "freedeckCY",
    archs: tuple[str, ...] = ("x86_64",),
    forbidden: tuple[str, ...] = (),
) -> dict[str, bytes]:
    """构造发布 zip 的条目表；默认是单架构 x86_64 的合法包。"""
    entries: dict[str, bytes] = {
        f"{top}/": b"",
        f"{top}/plugin.json": b"{}",
        f"{top}/main.py": b"# main\n",
        f"{top}/dist/index.js": b"console.log(1);\n",
    }
    for arch in archs:
        entries[f"{top}/defaults/runtime/aria2/{arch}/aria2c"] = b"bin\n"
        entries[f"{top}/defaults/runtime/7z/{arch}/7zz"] = b"bin\n"
        entries[f"{top}/defaults/runtime/node/{arch}/bin/node"] = b"bin\n"
    for rel in forbidden:
        entries[f"{top}/{rel}"] = b"leak\n"
    return entries


def _write_zip(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _run(module, capsys, *args: str) -> tuple[int, str]:
    code = module.main(list(args))
    captured = capsys.readouterr()
    return code, captured.out


def _run_zip(module, capsys, repo: Path, zip_path: Path) -> tuple[int, str]:
    return _run(module, capsys, "--repo", str(repo), "--zip", str(zip_path))


# ---- 基础行为 -----------------------------------------------------------------


def test_default_repo_is_repository_root():
    module = _load_module()
    assert module.DEFAULT_REPO == REPO_ROOT


def test_clean_repo_passes(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 0
    assert "FAIL" not in out
    assert "PASS [package.json] 版本 1.2.3" in out
    assert "PASS [runtime/x86_64]" in out
    assert "PASS [runtime/aarch64]" in out
    assert "发布检查通过" in out


def test_result_lines_use_pass_prefix_per_check(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    _, out = _run(module, capsys, "--repo", str(repo))
    for check in (
        "[package.json]",
        "[changelog]",
        "[readme]",
        "[dist]",
        "[dist-freshness]",
        "[runtime/x86_64]",
        "[runtime/aarch64]",
    ):
        assert f"PASS {check}" in out


# ---- package.json / CHANGELOG / README ---------------------------------------


def test_package_json_with_utf8_bom_accepted(tmp_path, capsys):
    """真实仓库 package.json 带 UTF-8 BOM，检查脚本必须兼容。"""
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    package_json = repo / "package.json"
    package_json.write_bytes(b"\xef\xbb\xbf" + package_json.read_bytes())
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 0
    assert "PASS [package.json] 版本 1.2.3" in out


def test_missing_version_field_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    _write(repo / "package.json", json.dumps({"name": "freedeckcy"}))
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [package.json]" in out
    assert "version" in out


def test_broken_package_json_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    _write(repo / "package.json", "{not json")
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [package.json]" in out
    assert "FAIL [changelog]" in out


def test_docs_changelog_layout_accepted(tmp_path, capsys):
    """规范路径 docs/CHANGELOG.md 也应被接受（真实仓库使用根 CHANGELOG.md）。"""
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    (repo / "CHANGELOG.md").unlink()
    _write(repo / "docs" / "CHANGELOG.md", "# 变更\n\n## v1.2.3\n")
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 0
    assert "PASS [changelog] docs/CHANGELOG.md" in out


def test_changelog_without_current_version_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo", changelog="# Changelog\n\n## v1.2.2\n")
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [changelog]" in out
    assert "## v1.2.3" in out


def test_readme_missing_version_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo", readme="# 项目\n\n没有版本号。\n")
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [readme]" in out


# ---- dist / 前端产物 ----------------------------------------------------------


def test_dist_missing_sourcemap_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo", with_sourcemap=False)
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [dist]" in out
    assert "dist/index.js.map" in out


def test_stale_dist_is_warning_only(tmp_path, capsys):
    """src 比 dist 新只警告（WARN），不阻断发布。"""
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    os.utime(repo / "src" / "index.tsx", (BASE_TS + 600, BASE_TS + 600))
    os.utime(repo / "dist" / "index.js", (BASE_TS, BASE_TS))
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 0
    assert "WARN [dist-freshness]" in out
    assert "发布检查通过" in out


# ---- defaults/runtime ---------------------------------------------------------


def test_runtime_missing_component_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    (repo / "defaults" / "runtime" / "node" / "aarch64" / "bin" / "node").unlink()
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [runtime/aarch64]" in out
    assert "node/aarch64/bin/node" in out
    assert "PASS [runtime/x86_64]" in out


def test_runtime_directory_missing_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo", with_runtime=False)
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 1
    assert "FAIL [runtime/x86_64]" in out
    assert "FAIL [runtime/aarch64]" in out
    assert "fetch_runtime.sh" in out


def test_skip_runtime_allows_missing_runtime_directory(tmp_path, capsys):
    """CI tag 预检不下载 defaults/runtime，用 --skip-runtime 跳过并只警告。"""
    module = _load_module()
    repo = _make_repo(tmp_path / "repo", with_runtime=False)
    code, out = _run(module, capsys, "--repo", str(repo), "--skip-runtime")
    assert code == 0
    assert "WARN [runtime]" in out
    assert "跳过运行时检查" in out
    assert "FAIL" not in out
    assert "发布检查通过" in out


# ---- --zip 发布包检查 ---------------------------------------------------------


def test_zip_single_arch_passes(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", _zip_entries())
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 0
    assert "PASS [zip/top-level]" in out
    assert "PASS [zip/required]" in out
    assert "PASS [zip/forbidden]" in out


def test_zip_universal_with_both_arches_passes(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    entries = _zip_entries(archs=("x86_64", "aarch64"))
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3-universal.zip", entries)
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 0
    assert "PASS [zip/required]" in out
    assert "x86_64、aarch64" in out


def test_zip_without_runtime_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", _zip_entries(archs=()))
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 1
    assert "FAIL [zip/required]" in out
    assert "未找到任何架构的运行时" in out


def test_zip_partial_second_arch_fails(tmp_path, capsys):
    """zip 里出现第二种架构的任意运行时文件，就必须该架构三件套齐全。"""
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    entries = _zip_entries(archs=("x86_64", "aarch64"))
    entries.pop("freedeckCY/defaults/runtime/7z/aarch64/7zz")
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", entries)
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 1
    assert "FAIL [zip/required]" in out
    assert "7z/aarch64/7zz" in out


def test_zip_missing_required_entry_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    entries = _zip_entries()
    entries.pop("freedeckCY/dist/index.js")
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", entries)
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 1
    assert "FAIL [zip/required]" in out
    assert "dist/index.js" in out


def test_zip_forbidden_directories_fail(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    entries = _zip_entries(forbidden=("tests/test_main.py", "docs/README.md", "scripts/package.sh"))
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", entries)
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 1
    assert "FAIL [zip/forbidden]" in out
    assert "tests/test_main.py" in out


def test_zip_wrong_top_level_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    zip_path = _write_zip(tmp_path / "pkg" / "freedeckCY-v1.2.3.zip", _zip_entries(top="OtherPlugin"))
    code, out = _run_zip(module, capsys, repo, zip_path)
    assert code == 1
    assert "FAIL [zip/top-level]" in out
    assert "OtherPlugin" in out


def test_zip_corrupt_file_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    corrupt = tmp_path / "pkg" / "corrupt.zip"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(b"not a zip file")
    code, out = _run_zip(module, capsys, repo, corrupt)
    assert code == 1
    assert "FAIL [zip]" in out
    assert "无法读取 zip" in out


def test_zip_missing_path_fails(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    code, out = _run_zip(module, capsys, repo, tmp_path / "nope" / "freedeckCY-v1.2.3.zip")
    assert code == 1
    assert "FAIL [zip]" in out
    assert "未找到发布包" in out


# ---- --repo 参数 --------------------------------------------------------------


def test_repo_flag_ignores_current_working_directory(tmp_path, capsys, monkeypatch):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    code, out = _run(module, capsys, "--repo", str(repo))
    assert code == 0
    assert "发布检查通过" in out
    assert str(repo) in out

def _node_free_zip_entries(*, top: str = "freedeckCY") -> dict[str, bytes]:
    entries = _zip_entries(top=top)
    return {
        name: data
        for name, data in entries.items()
        if "/defaults/runtime/node/" not in name
    }


def test_zip_allow_no_node_accepts_node_free_package(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    zip_path = _write_zip(tmp_path / "no-node.zip", _node_free_zip_entries())
    code, out = _run(module, capsys, "--repo", str(repo), "--zip", str(zip_path), "--skip-runtime", "--allow-no-node")
    assert code == 0, out
    assert "zip/required" in out


def test_zip_without_allow_no_node_rejects_node_free_package(tmp_path, capsys):
    module = _load_module()
    repo = _make_repo(tmp_path / "repo")
    zip_path = _write_zip(tmp_path / "no-node.zip", _node_free_zip_entries())
    code, out = _run(module, capsys, "--repo", str(repo), "--zip", str(zip_path), "--skip-runtime")
    assert code == 1
    assert "缺少必需条目" in out
