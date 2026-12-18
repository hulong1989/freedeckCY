"""打包/运行时准备脚本的离线测试（P1.4：node 可选）。

覆盖 ``scripts/fetch_runtime.sh`` / ``scripts/package.sh`` / ``scripts/verify_runtime.sh`` /
``Makefile`` / 开发文档对 ``RUNTIME_ONLY``（及等价 ``--only``）的支持：

- 默认行为不变：不指定组件时仍下载/打包 aria2+7z+node；
- 显式指定时可按组件跳过 node（``--only aria2,7z`` / ``RUNTIME_ONLY=aria2,7z``）；
- package.sh 会从 zip 中移除未选中的运行时组件并裁剪 ``runtime-manifest.txt``；
- verify_runtime.sh 在跳过 node 时不再要求 node 二进制。

所有用例都不联网、不下载运行时：静态用例只读脚本文本；动态用例只跑
``--help`` / ``--dry-run`` / ``--self-test`` / ``make -n`` 以及用假仓库跑一次打包
（不触碰真实 ``defaults/runtime``，也不写入仓库）。没有 bash / make 的环境
（例如未装 Git Bash 的 Windows 开发机）会自动跳过对应动态用例。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
FETCH_RUNTIME = SCRIPTS / "fetch_runtime.sh"
PACKAGE = SCRIPTS / "package.sh"
VERIFY_RUNTIME = SCRIPTS / "verify_runtime.sh"
MAKEFILE = REPO_ROOT / "Makefile"

BASH = shutil.which("bash")
MAKE = shutil.which("make")
PYTHON3 = shutil.which("python3")

REQUIRES_BASH = pytest.mark.skipif(
    BASH is None, reason="需要 bash 才能做脚本级冒烟（Linux CI/Git Bash 提供）"
)
REQUIRES_MAKE = pytest.mark.skipif(MAKE is None, reason="需要 make 验证 Makefile 接线")
REQUIRES_PYTHON3_AND_BASH = pytest.mark.skipif(
    BASH is None or PYTHON3 is None,
    reason="fetch_runtime.sh --self-test 需要 bash + python3",
)
# 端到端打包冒烟需要 Linux 工具链（zip/file）；Windows 的 MSYS 路径/缺 zip 会引入噪声，
# 由 Linux CI 覆盖（GitHub Actions ubuntu-latest）。
REQUIRES_LINUX_BASH = pytest.mark.skipif(
    BASH is None or not sys.platform.startswith("linux"),
    reason="端到端打包冒烟只在 Linux/CI 运行",
)


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    # 继承的 RUNTIME_ONLY 会污染默认行为断言，统一剔除后再按用例注入。
    env = {key: value for key, value in os.environ.items() if key != "RUNTIME_ONLY"}
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        env=_clean_env(extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _bash(script: Path, *args: str, extra_env: dict[str, str] | None = None,
          cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return _run([BASH, str(script), *args], cwd=cwd, extra_env=extra_env)


def _plan_components(stdout: str) -> list[str]:
    """从 fetch_runtime.sh --dry-run 的 ``PLAN`` 行解析组件列表。"""
    match = re.search(r"^PLAN .*components=(.*?) dest=", stdout, flags=re.MULTILINE)
    assert match is not None, f"未找到 PLAN 输出: {stdout!r}"
    return match.group(1).split()


def _make_recipe(text: str, target: str) -> str:
    """取 Makefile 某 target 的 recipe 文本（以 tab 开头的连续行）。"""
    lines = text.splitlines()
    try:
        start = lines.index(target)
    except ValueError:  # pragma: no cover - 仅用于断言信息
        raise AssertionError(f"Makefile 缺少 target: {target}") from None
    recipe: list[str] = []
    for line in lines[start + 1:]:
        if line.startswith("\t"):
            recipe.append(line)
        elif not line.strip():
            continue
        else:
            break
    assert recipe, f"Makefile target 没有 recipe: {target}"
    return "\n".join(recipe)


# ---------------------------------------------------------------------------
# 静态检查：脚本/文档确实声明并接线了组件选择（不执行任何命令）
# ---------------------------------------------------------------------------


def test_fetch_runtime_declares_only_runtime_only_and_dry_run() -> None:
    text = _read("scripts/fetch_runtime.sh")
    assert "--only" in text
    assert "RUNTIME_ONLY" in text
    assert "RUNTIME_ONLY_INPUT" in text
    assert "--dry-run" in text
    # 默认仍是全部三个组件（P1.4 不改变默认下载行为）。
    assert "SELECTED=(aria2 7z node)" in text
    # --only 与 RUNTIME_ONLY 共用同一归一化实现。
    assert "split_components" in text


def test_makefile_wires_runtime_only_and_keeps_default() -> None:
    text = _read("Makefile")
    assert re.search(r"^RUNTIME_ONLY\s*\?=", text, flags=re.MULTILINE)
    assert "RUNTIME_ONLY_FLAG" in text

    runtime_recipe = _make_recipe(text, "runtime:")
    assert "fetch_runtime.sh" in runtime_recipe
    assert "$(RUNTIME_ONLY_FLAG)" in runtime_recipe
    # recipe 里不能写死 --only，否则默认行为会被改变。
    assert "--only" not in runtime_recipe

    package_recipe = _make_recipe(text, "package:")
    assert "package.sh" in package_recipe
    assert 'RUNTIME_ONLY="$(RUNTIME_ONLY)"' in package_recipe
    assert "--only" not in package_recipe

    droiddeck_recipe = _make_recipe(text, "package-droiddeck:")
    assert 'RUNTIME_ONLY="$(RUNTIME_ONLY)"' in droiddeck_recipe


def test_package_declares_runtime_only_and_pruning() -> None:
    text = _read("scripts/package.sh")
    assert "RUNTIME_ONLY" in text
    assert "--only" in text
    # 默认组件全集仍包含 node（默认行为不变）。
    assert "RUNTIME_ALL_COMPONENTS=(aria2 7z node)" in text
    # 组件选择 + 从 staging 裁剪 + 清单同步裁剪。
    assert "runtime_component_enabled" in text
    assert "排除运行时组件" in text
    assert "_staged_manifest" in text
    assert "裁剪" in text


def test_verify_runtime_declares_node_optional() -> None:
    text = _read("scripts/verify_runtime.sh")
    assert "RUNTIME_ONLY" in text
    assert "--only" in text
    assert "component_enabled" in text
    assert "跳过 Node.js" in text


@pytest.mark.parametrize("relative", ["docs/DEVELOPMENT.md", "docs/DEVELOPMENT.en.md"])
def test_development_docs_document_runtime_only(relative: str) -> None:
    text = _read(relative)
    assert "RUNTIME_ONLY=aria2,7z" in text
    assert "--only aria2,7z" in text
    assert "make runtime RUNTIME_ONLY=aria2,7z" in text
    assert "make package RUNTIME_ONLY=aria2,7z" in text
    # 文档必须写明默认行为不变。
    if "en.md" in relative:
        assert "default behavior is unchanged" in text
    else:
        assert "默认行为不变" in text


# ---------------------------------------------------------------------------
# 脚本级冒烟（不联网、不下载）
# ---------------------------------------------------------------------------


@REQUIRES_BASH
def test_shell_syntax_check() -> None:
    for script in (FETCH_RUNTIME, PACKAGE, VERIFY_RUNTIME):
        result = _run([str(BASH), "-n", str(script)])
        assert result.returncode == 0, f"{script.name} 语法错误: {result.stderr}"


@REQUIRES_BASH
def test_fetch_runtime_help_mentions_component_selection() -> None:
    result = _bash(FETCH_RUNTIME, "--help")
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "--only" in output
    assert "RUNTIME_ONLY" in output
    assert "--dry-run" in output


@pytest.mark.parametrize(
    ("args", "extra_env", "expected"),
    [
        # 默认：三个组件全下（默认行为不变）。
        (("--arch", "x86_64"), None, ["aria2", "7z", "node"]),
        # --only / RUNTIME_ONLY 均支持逗号与空格分隔。
        (("--arch", "x86_64", "--only", "aria2,7z"), None, ["aria2", "7z"]),
        (("--arch", "x86_64", "--only", "aria2 7z"), None, ["aria2", "7z"]),
        (("--arch", "x86_64", "--only", "node"), None, ["node"]),
        # 重复 --only 追加组件。
        (
            ("--arch", "x86_64", "--only", "aria2", "--only", "7z"),
            None,
            ["aria2", "7z"],
        ),
        (
            ("--arch", "x86_64"),
            {"RUNTIME_ONLY": "aria2,7z"},
            ["aria2", "7z"],
        ),
        # 命令行 --only 优先于环境变量。
        (
            ("--arch", "x86_64", "--only", "aria2"),
            {"RUNTIME_ONLY": "node"},
            ["aria2"],
        ),
    ],
)
@REQUIRES_BASH
def test_fetch_runtime_dry_run_component_selection(
    args: tuple[str, ...],
    extra_env: dict[str, str] | None,
    expected: list[str],
) -> None:
    result = _bash(FETCH_RUNTIME, "--dry-run", *args, extra_env=extra_env)
    assert result.returncode == 0, result.stderr
    assert _plan_components(result.stdout) == expected


@REQUIRES_BASH
def test_fetch_runtime_rejects_unknown_component_without_download() -> None:
    result = _bash(FETCH_RUNTIME, "--only", "nope", "--dry-run")
    assert result.returncode != 0
    assert "只接受" in (result.stdout + result.stderr)


@REQUIRES_PYTHON3_AND_BASH
def test_fetch_runtime_self_test_includes_component_parsing() -> None:
    result = _bash(FETCH_RUNTIME, "--self-test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "组件选择" in result.stdout


@REQUIRES_BASH
def test_package_help_and_fast_component_rejection() -> None:
    help_result = _bash(PACKAGE, "--help")
    assert help_result.returncode == 0, help_result.stderr
    assert "RUNTIME_ONLY" in help_result.stdout
    assert "--only" in help_result.stdout

    bad = _bash(PACKAGE, "--only", "nope")
    assert bad.returncode != 0
    assert "只接受" in (bad.stdout + bad.stderr)


@REQUIRES_BASH
def test_verify_runtime_self_test_passes() -> None:
    result = _bash(VERIFY_RUNTIME, "--self-test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "全部通过" in result.stdout
    assert "跳过 node" in result.stdout


# ---------------------------------------------------------------------------
# Makefile 接线（make -n 只打印命令，不执行下载/打包）
# ---------------------------------------------------------------------------


@REQUIRES_MAKE
def test_make_dry_run_default_runtime_downloads_all() -> None:
    result = _run([str(MAKE), "-n", "runtime"])
    assert result.returncode == 0, result.stderr
    assert "fetch_runtime.sh" in result.stdout
    assert "--only" not in result.stdout


@REQUIRES_MAKE
def test_make_dry_run_runtime_only_skips_node() -> None:
    result = _run([str(MAKE), "-n", "runtime", "RUNTIME_ONLY=aria2,7z"])
    assert result.returncode == 0, result.stderr
    assert "fetch_runtime.sh" in result.stdout
    assert "--only" in result.stdout and "aria2,7z" in result.stdout


@REQUIRES_MAKE
def test_make_dry_run_package_forwards_runtime_only() -> None:
    result = _run([str(MAKE), "-n", "package", "RUNTIME_ONLY=aria2,7z"])
    assert result.returncode == 0, result.stderr
    assert "package.sh" in result.stdout
    assert 'RUNTIME_ONLY="aria2,7z"' in result.stdout


# ---------------------------------------------------------------------------
# package.sh 端到端：假仓库里打一次包，验证 node 可被排除且默认仍包含
# ---------------------------------------------------------------------------


def _write_fake_elf(path: Path) -> None:
    """写一个 ``file`` 能识别成 x86-64 ELF 的最小占位文件（不执行）。"""
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # ELFDATA2LSB
    header[6] = 1  # EV_CURRENT
    header[16:18] = struct.pack("<H", 2)  # ET_EXEC
    header[18:20] = struct.pack("<H", 62)  # EM_X86_64
    header[20:24] = struct.pack("<I", 1)  # e_version
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))


def _build_fake_repo(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    for name in ("package.sh", "zip_dir.py"):
        shutil.copy2(SCRIPTS / name, root / "scripts" / name)
    (root / "dist").mkdir()
    (root / "py_modules").mkdir()
    (root / "py_modules" / "node_fallback").mkdir()
    (root / "main.py").write_text("print('fake')\n", encoding="utf-8")
    (root / "plugin.json").write_text('{"name": "freedeckCY"}\n', encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"name": "freedeckCY", "version": "9.9.9"}), encoding="utf-8"
    )
    (root / "dist" / "index.js").write_text("console.log(1);\n", encoding="utf-8")
    (root / "py_modules" / "aria2_manager.py").write_text("X = 1\n", encoding="utf-8")
    for js_name in (
        "tianyi_share_resolver.js",
        "tianyi_cloud_upload.js",
        "tianyi_cloud_upload.cjs",
    ):
        (root / "py_modules" / "node_fallback" / js_name).write_text("// fake\n", encoding="utf-8")

    runtime = root / "defaults" / "runtime"
    for relative in ("aria2/x86_64/aria2c", "7z/x86_64/7zz", "node/x86_64/bin/node"):
        _write_fake_elf(runtime / relative)
    (runtime / "7z" / "x86_64" / "License.txt").write_text("license\n", encoding="utf-8")
    (runtime / "node" / "x86_64" / "LICENSE").write_text("license\n", encoding="utf-8")
    (runtime / "runtime-manifest.txt").write_text(
        "# freedeckCY runtime manifest\naria2=1.37.0\n7z=26.06\nnode=24.22.3\n",
        encoding="utf-8",
    )
    return root


def _pack_fake_repo(tmp_path: Path, out_dir: str, extra_env: dict[str, str] | None) -> Path:
    fake = _build_fake_repo(tmp_path / "fakerepo")
    # 用假仓库里的脚本副本运行，REPO_ROOT 才会指向假仓库（不碰真实 defaults/runtime）。
    result = _bash(
        fake / "scripts" / "package.sh",
        "--out-dir",
        out_dir,
        cwd=fake,
        extra_env=extra_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    zips = sorted((fake / out_dir).glob("*.zip"))
    assert len(zips) == 1, f"期望恰好一个 zip，实际: {zips}"
    return zips[0]


@REQUIRES_LINUX_BASH
def test_package_runtime_only_excludes_node_from_zip(tmp_path: Path) -> None:
    zip_path = _pack_fake_repo(tmp_path, "out-only", {"RUNTIME_ONLY": "aria2,7z"})
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        manifest = archive.read(
            "freedeckCY/defaults/runtime/runtime-manifest.txt"
        ).decode("utf-8")
    assert "freedeckCY/defaults/runtime/aria2/x86_64/aria2c" in names
    assert "freedeckCY/defaults/runtime/7z/x86_64/7zz" in names
    assert not any(name.startswith("freedeckCY/defaults/runtime/node/") for name in names)
    # 清单同步裁剪：不再声明未打包的 node。
    assert "node=" not in manifest
    assert "aria2=1.37.0" in manifest and "7z=26.06" in manifest
    assert (zip_path.with_name(zip_path.name + ".sha256")).is_file()


@REQUIRES_LINUX_BASH
def test_package_default_still_includes_node(tmp_path: Path) -> None:
    zip_path = _pack_fake_repo(tmp_path, "out-all", None)
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        manifest = archive.read(
            "freedeckCY/defaults/runtime/runtime-manifest.txt"
        ).decode("utf-8")
    assert "freedeckCY/defaults/runtime/node/x86_64/bin/node" in names
    assert "node=24.22.3" in manifest
    # v0.58.25 Store 适配：Node 回退从 backend/ 迁到 py_modules/node_fallback/。
    # backend/ 存在但无 Dockerfile 会让 Decky CLI 0.0.7 直接拒绝构建。
    assert "freedeckCY/py_modules/node_fallback/tianyi_share_resolver.js" in names
    assert "freedeckCY/py_modules/node_fallback/tianyi_cloud_upload.js" in names
    assert not any(name.startswith("freedeckCY/backend/") for name in names)


def test_release_workflow_defaults_to_node_free_package() -> None:
    """v0.48.0 Release 默认打无 node 包；本地 make runtime 默认行为保持不变。"""
    repo = Path(__file__).resolve().parent.parent
    workflow = (repo / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "RUNTIME_ONLY: aria2,7z" in workflow
    assert "--only aria2,7z" in workflow
    assert "v0.48.0 Release 不应包含 node 运行时" in workflow
    # 不再把 node 列为必需 zip 条目
    assert "freedeckCY/defaults/runtime/node/${{ matrix.arch }}/bin/node" not in workflow
