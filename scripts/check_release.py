#!/usr/bin/env python3
"""check_release.py - freedeckCY 发布前检查（tag 驱动发布的可验证门禁）。

本脚本只依赖 Python 标准库（Python 3.12 / Windows + Linux 均可运行），
在打 tag、触发 .github/workflows/release.yml 之前做一次可复现的本地预检：

  1. package.json 的 version 字段存在且非空；
  2. CHANGELOG 包含 '## v<version>'（优先 docs/CHANGELOG.md，仓库根 CHANGELOG.md 兜底）；
  3. README.md 包含当前版本号；
  4. dist/index.js 与 dist/index.js.map 存在且非空；
  5. src/index.tsx 的 mtime 不晚于 dist/index.js（只警告，不阻断发布）；
  6. defaults/runtime 下 x86_64 / aarch64 都带 aria2c、7zz、node
     （--skip-runtime 可跳过；CI 的 tag 预检不下载运行时，因此用该开关）；
  7. --zip 指定的发布包：顶层目录为 freedeckCY/，必需文件齐全，
     且不含 tests/、docs/、scripts/ 等不应进包的目录。

输出：每条检查一行 PASS / FAIL / WARN，警告不影响退出码。
退出码：0 全部通过（可有警告）；1 存在 FAIL 项；2 参数错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

# ---- 常量（与 scripts/package.sh、.github/workflows/release.yml 保持一致） ----
DEFAULT_REPO = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "freedeckCY"
ARCHES = ("x86_64", "aarch64")
# 运行时必需文件：相对 defaults/runtime 的路径模板（{arch} 会被替换）。
RUNTIME_REQUIRED = (
    "aria2/{arch}/aria2c",
    "7z/{arch}/7zz",
    "node/{arch}/bin/node",
)
DIST_FILES = ("dist/index.js", "dist/index.js.map")
# CHANGELOG 位置：规范路径为 docs/CHANGELOG.md，本仓库实际使用仓库根 CHANGELOG.md，两者都接受。
CHANGELOG_CANDIDATES = ("docs/CHANGELOG.md", "CHANGELOG.md")
# 发布 zip 内插件根下必需的文件。
ZIP_REQUIRED_FILES = ("plugin.json", "dist/index.js")
# 发布 zip 内不允许出现的目录（package.sh 的排除规则）。
ZIP_FORBIDDEN_PREFIXES = ("tests/", "docs/", "scripts/")

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_WARN = "WARN"


@dataclass
class CheckResult:
    """单条检查结果：check 为检查项 id，status 为 PASS/FAIL/WARN。"""

    check: str
    status: str
    detail: str = ""


def _display(path: Path, repo: Path) -> str:
    """把绝对路径显示成相对仓库的 POSIX 形式（失败时退回绝对路径）。"""
    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return str(path)


def _read_text(path: Path) -> str:
    """读取文本文件；兼容 UTF-8 BOM（package.json 带 BOM），编码错误用替换符兜底。"""
    return path.read_text(encoding="utf-8-sig", errors="replace")


def check_package_version(repo: Path) -> tuple[str | None, CheckResult]:
    """检查 package.json 的 version 字段，返回 (版本, 结果)。"""
    pkg = repo / "package.json"
    if not pkg.is_file():
        return None, CheckResult("package.json", STATUS_FAIL, f"未找到 {_display(pkg, repo)}")
    try:
        data = json.loads(_read_text(pkg))
    except (OSError, ValueError) as exc:
        return None, CheckResult("package.json", STATUS_FAIL, f"无法解析 {_display(pkg, repo)}: {exc}")
    if not isinstance(data, dict):
        return None, CheckResult("package.json", STATUS_FAIL, "package.json 顶层不是 JSON 对象")
    version = str(data.get("version") or "").strip()
    if not version:
        return None, CheckResult("package.json", STATUS_FAIL, "缺少非空的 version 字段")
    return version, CheckResult("package.json", STATUS_PASS, f"版本 {version}")


def check_changelog(repo: Path, version: str | None) -> CheckResult:
    """检查 CHANGELOG 含 '## v<version>' 标题。"""
    check = "changelog"
    if not version:
        return CheckResult(check, STATUS_FAIL, "无法读取 package.json 版本，无法校验 CHANGELOG")
    existing = [repo / rel for rel in CHANGELOG_CANDIDATES if (repo / rel).is_file()]
    if not existing:
        tried = "、".join(CHANGELOG_CANDIDATES)
        return CheckResult(check, STATUS_FAIL, f"未找到 CHANGELOG（尝试: {tried}）")
    pattern = re.compile(rf"^##\s+v{re.escape(version)}(?:\s|$)", re.MULTILINE)
    for path in existing:
        try:
            text = _read_text(path)
        except OSError:
            continue
        if pattern.search(text):
            return CheckResult(check, STATUS_PASS, f"{_display(path, repo)} 包含 '## v{version}'")
    names = "、".join(_display(path, repo) for path in existing)
    return CheckResult(check, STATUS_FAIL, f"{names} 中没有 '## v{version}' 标题")


def check_readme(repo: Path, version: str | None) -> CheckResult:
    """检查 README.md 含当前版本号。"""
    check = "readme"
    if not version:
        return CheckResult(check, STATUS_FAIL, "无法读取 package.json 版本，无法校验 README")
    readme = repo / "README.md"
    if not readme.is_file():
        return CheckResult(check, STATUS_FAIL, "未找到 README.md")
    try:
        text = _read_text(readme)
    except OSError as exc:
        return CheckResult(check, STATUS_FAIL, f"无法读取 README.md: {exc}")
    if version not in text:
        return CheckResult(check, STATUS_FAIL, f"README.md 未出现版本号 {version}")
    return CheckResult(check, STATUS_PASS, f"README.md 包含版本 {version}")


def check_dist(repo: Path) -> CheckResult:
    """检查 dist/index.js 与 dist/index.js.map 存在且非空。"""
    check = "dist"
    problems = []
    for rel in DIST_FILES:
        path = repo / rel
        if not path.is_file():
            problems.append(f"{rel}（不存在）")
        else:
            try:
                size = path.stat().st_size
            except OSError as exc:
                problems.append(f"{rel}（无法读取: {exc}）")
                continue
            if size <= 0:
                problems.append(f"{rel}（空文件）")
    if problems:
        return CheckResult(check, STATUS_FAIL, "；".join(problems))
    return CheckResult(check, STATUS_PASS, "dist/index.js 与 dist/index.js.map 均存在")


def check_dist_freshness(repo: Path) -> CheckResult:
    """检查 dist/index.js 是否比 src/index.tsx 新；旧了只警告，不阻断发布。"""
    check = "dist-freshness"
    source = repo / "src" / "index.tsx"
    bundle = repo / "dist" / "index.js"
    if not source.is_file() or not bundle.is_file():
        return CheckResult(check, STATUS_WARN, "缺少 src/index.tsx 或 dist/index.js，跳过新鲜度检查")
    try:
        source_mtime = source.stat().st_mtime
        bundle_mtime = bundle.stat().st_mtime
    except OSError as exc:
        return CheckResult(check, STATUS_WARN, f"无法读取 mtime，跳过新鲜度检查: {exc}")
    if source_mtime > bundle_mtime:
        return CheckResult(
            check,
            STATUS_WARN,
            "dist/index.js 比 src/index.tsx 旧，发布包可能是旧前端；请先 pnpm build 并提交 dist/",
        )
    return CheckResult(check, STATUS_PASS, "dist/index.js 不早于 src/index.tsx")


def check_runtime(repo: Path, *, allow_no_node: bool = False) -> list[CheckResult]:
    """检查两种架构的内置运行时二进制是否齐全。"""
    runtime = repo / "defaults" / "runtime"
    results = []
    for arch in ARCHES:
        check = f"runtime/{arch}"
        if not runtime.is_dir():
            results.append(
                CheckResult(
                    check,
                    STATUS_FAIL,
                    "未找到 defaults/runtime/（先执行 bash scripts/fetch_runtime.sh --arch all）",
                )
            )
            continue
        missing = []
        for template in RUNTIME_REQUIRED:
            if allow_no_node and template.startswith("node/"):
                continue
            rel = template.format(arch=arch)
            if not (runtime / rel).is_file():
                missing.append(rel)
        if missing:
            results.append(CheckResult(check, STATUS_FAIL, "缺少运行时文件: " + "、".join(missing)))
        else:
            detail = "aria2/aria2c、7z/7zz 齐全" + ("" if allow_no_node else "、node/bin/node 齐全")
            results.append(CheckResult(check, STATUS_PASS, detail))
    return results


def check_zip(zip_path: Path, *, allow_no_node: bool = False) -> list[CheckResult]:
    """检查发布 zip 的顶层目录、必需文件与排除目录。"""
    if not zip_path.is_file():
        return [CheckResult("zip", STATUS_FAIL, f"未找到发布包: {zip_path}")]
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = [name.replace("\\", "/") for name in archive.namelist()]
    except (zipfile.BadZipFile, OSError) as exc:
        return [CheckResult("zip", STATUS_FAIL, f"无法读取 zip: {zip_path}: {exc}")]
    names = [name for name in names if name and name != "/"]
    if not names:
        return [CheckResult("zip", STATUS_FAIL, "zip 为空文件")]

    results: list[CheckResult] = []
    prefixes = f"{PLUGIN_NAME}/"

    # 1) 顶层目录有且仅有 freedeckCY/（Decky 手动安装要求）。
    top_level = sorted({name.split("/", 1)[0] for name in names if name.split("/", 1)[0]})
    if top_level == [PLUGIN_NAME]:
        results.append(CheckResult("zip/top-level", STATUS_PASS, f"顶层目录为 {prefixes}"))
    else:
        results.append(
            CheckResult(
                "zip/top-level",
                STATUS_FAIL,
                f"顶层目录应仅有 {PLUGIN_NAME}/，实际: {', '.join(top_level)}",
            )
        )

    # 2) 必需文件：插件根文件 + 至少一种架构的完整运行时；发现多架构则每套都要齐全。
    archived = set(names)
    required: list[str] = [f"{prefixes}{rel}" for rel in ZIP_REQUIRED_FILES]
    active_templates = tuple(
        template for template in RUNTIME_REQUIRED
        if not (allow_no_node and template.startswith("node/"))
    )
    detected_arches = []
    for arch in ARCHES:
        if any(f"{prefixes}defaults/runtime/{template.format(arch=arch)}" in archived for template in active_templates):
            detected_arches.append(arch)
    for arch in detected_arches:
        for template in active_templates:
            required.append(f"{prefixes}defaults/runtime/{template.format(arch=arch)}")
    missing = [rel for rel in required if rel not in archived]
    if not detected_arches:
        missing.append("defaults/runtime/<arch>/{aria2c,7zz}" + ("" if allow_no_node else ",node") + "（未找到任何架构的运行时）")
    if missing:
        results.append(CheckResult("zip/required", STATUS_FAIL, "缺少必需条目: " + "、".join(missing)))
    else:
        arches = "、".join(detected_arches)
        results.append(CheckResult("zip/required", STATUS_PASS, f"必需文件齐全（运行时架构: {arches}）"))

    # 3) tests/、docs/、scripts/ 不允许进包。
    forbidden = [
        name
        for name in names
        if any(name.startswith(f"{prefixes}{prefix}") for prefix in ZIP_FORBIDDEN_PREFIXES)
    ]
    if forbidden:
        sample = "、".join(sorted(forbidden)[:5])
        more = f"（共 {len(forbidden)} 条）" if len(forbidden) > 5 else ""
        results.append(CheckResult("zip/forbidden", STATUS_FAIL, f"包含应排除的条目: {sample}{more}"))
    else:
        results.append(
            CheckResult("zip/forbidden", STATUS_PASS, "不含 tests/、docs/、scripts/（package.sh 排除规则）")
        )
    return results


def run_checks(
    repo: Path,
    zip_path: Path | None = None,
    *,
    skip_runtime: bool = False,
    allow_no_node: bool = False,
) -> tuple[list[CheckResult], str | None]:
    """依次执行全部检查，返回 (结果列表, package.json 版本)。"""
    results: list[CheckResult] = []
    version, version_result = check_package_version(repo)
    results.append(version_result)
    results.append(check_changelog(repo, version))
    results.append(check_readme(repo, version))
    results.append(check_dist(repo))
    results.append(check_dist_freshness(repo))
    if skip_runtime:
        results.append(CheckResult("runtime", STATUS_WARN, "已指定 --skip-runtime，跳过运行时检查"))
    else:
        results.extend(check_runtime(repo, allow_no_node=allow_no_node))
    if zip_path is not None:
        results.extend(check_zip(zip_path, allow_no_node=allow_no_node))
    return results, version


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="freedeckCY 发布前检查：版本/CHANGELOG/README/dist/运行时/发布 zip",
    )
    parser.add_argument(
        "--repo",
        default=str(DEFAULT_REPO),
        help=f"仓库根目录（默认脚本所在仓库: {DEFAULT_REPO}）",
    )
    parser.add_argument(
        "--zip",
        dest="zip_path",
        default=None,
        help="可选：检查已经打包好的发布 zip（顶层结构、必需文件、排除目录）",
    )
    parser.add_argument(
        "--skip-runtime",
        action="store_true",
        help="跳过 defaults/runtime 检查（CI tag 预检不下载运行时二进制时使用）",
    )
    parser.add_argument(
        "--allow-no-node",
        action="store_true",
        help="允许无 node 的运行时/发布 zip（v0.48.0+ 默认 Release 形态）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = Path(args.repo).expanduser().resolve()
    zip_path = Path(args.zip_path).expanduser().resolve() if args.zip_path else None

    print(f"[check_release] 仓库: {repo}")
    if zip_path is not None:
        print(f"[check_release] 发布包: {zip_path}")
    results, version = run_checks(
        repo, zip_path, skip_runtime=args.skip_runtime, allow_no_node=args.allow_no_node
    )
    for result in results:
        print(f"{result.status} [{result.check}] {result.detail}")
    passed = sum(1 for result in results if result.status == STATUS_PASS)
    failed = sum(1 for result in results if result.status == STATUS_FAIL)
    warned = sum(1 for result in results if result.status == STATUS_WARN)
    print(f"[check_release] 汇总: {passed} 通过 / {failed} 失败 / {warned} 警告")
    if failed:
        print("[check_release] FAIL 发布检查未通过，先修复上面的 FAIL 项再打 tag")
        return 1
    suffix = f"（版本 {version}）" if version else ""
    print(f"[check_release] PASS 发布检查通过{suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
