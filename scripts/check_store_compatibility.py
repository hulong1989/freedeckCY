#!/usr/bin/env python3
"""check_store_compatibility.py - FreedeckCY 的 Decky Plugin Store 上架前文件级自检。

只依赖 Python 标准库，可在开发机 / CI 上直接运行：

    python3 scripts/check_store_compatibility.py
    python3 scripts/check_store_compatibility.py --json
    python3 scripts/check_store_compatibility.py --strict   # WARN 也当失败

它检查的是「可以离线核对的提交材料」：plugin.json / package.json 元数据、publish.image
与 1280x720 banner、LICENSE 与占位版权、README 的 license/来源、dist、.gitignore、
pnpm-lock、运行时缺口，以及 root / 凭据 / 隐私 / 政策类线索。

**它不能替代人工审核**：版权内容是否被 Store 接受、AI/LLM 条款如何适用、运行时方案 A/B
选哪个、许可证是否满足 GPL/LGPL 义务等，都需要人工确认；脚本通过只表示文件级检查通过。
当前已知政策阻断与上架清单见 docs/STORE_SUBMISSION.md。

退出码：
  0  没有 FAIL（可以有 WARN；默认情况下政策项只警告）
  1  存在 FAIL，或使用了 --strict 且存在 WARN
  2  参数 / 仓库路径错误
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_REPO = Path(__file__).resolve().parent.parent

# 与 plugin.json / assets/store-banner.png / docs/STORE_SUBMISSION.md 保持一致。
EXPECTED_BANNER_URL = "https://raw.githubusercontent.com/hulong1989/freedeckCY/main/docs/store-banner.png"
BANNER_REL = "docs/store-banner.png"
BANNER_WIDTH = 1280
BANNER_HEIGHT = 720
BANNER_MIN_BYTES = 1024
BANNER_WARN_BYTES = 2 * 1024 * 1024
BANNER_MAX_BYTES = 4 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_WARN = "WARN"

# 运行时二进制（只用于「本地是否已下载」的提示，不是 Store 构建的输入）。
RUNTIME_REQUIRED = (
    "aria2/x86_64/aria2c",
    "aria2/aarch64/aria2c",
    "7z/x86_64/7zz",
    "7z/aarch64/7zz",
)

# README 里如果出现这些词，说明项目自己声明了盗版/版权风险 —— 只警告，不阻断脚本。
PIRACY_TERMS = ("盗版", "piracy", "pirated", "warez")

# LICENSE 占位版权检测（大小写不敏感）。命中即 FAIL。
LICENSE_PLACEHOLDERS = (
    "hypothetical plugin developer",
    "example plugin developer",
    "your name",
    "placeholder copyright",
    "todo: replace",
)

# SPDX id → LICENSE 文本里应出现的特征。未列出的 SPDX 用「id 去符号后出现」兜底。
LICENSE_MARKERS = {
    "BSD-3-Clause": ("bsd 3 clause", "redistribution and use in source and binary forms"),
    "MIT": ("mit license", "permission is hereby granted"),
    "Apache-2.0": ("apache license", "version 2.0"),
    "GPL-2.0": ("gnu general public license", "version 2"),
    "GPL-2.0-only": ("gnu general public license", "version 2"),
    "GPL-2.0-or-later": ("gnu general public license", "version 2"),
    "GPL-3.0": ("gnu general public license", "version 3"),
    "LGPL-2.1": ("gnu lesser general public license", "version 2.1"),
}

# 扫描「随插件发布」的代码（不含 tests/docs/dist 等，避免把测试夹具与文档示例当硬编码）。
SCAN_TARGETS = ("main.py", "py_modules", "src", "defaults/tianyi_library_ui")
# Store 构建会把 defaults/ 内容铺平到插件根；这些模块读取 defaults 资源，必须通过 store_paths 回退。
FLATTENED_DEFAULTS_MODULES = (
    "aria2_manager.py",
    "seven_zip_manager.py",
    "tianyi_client.py",
    "save_manifest.py",
    "tianyi_http.py",
    "catalog_flow.py",
    "game_catalog.py",
    "diagnostics_flow.py",
)
SCAN_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh"}
SCAN_EXCLUDE_DIRS = {
    "__pycache__",
    "node_modules",
    ".venv",
    ".pydeps",
    ".tmp",
    ".git",
    "dist",
    "dist-artifacts",
    "tests",
    "docs",
    "assets",
}

ROOT_PATTERNS = (
    ("sudo", re.compile(r"\bsudo\b")),
    ("pkexec", re.compile(r"\bpkexec\b")),
    ("doas", re.compile(r"\bdoas\b")),
    ("euid/setuid", re.compile(r"\bos\.(?:geteuid|seteuid|setuid|setreuid)\b")),
    ("chmod 777", re.compile(r"\b0o?777\b")),
    ("chown", re.compile(r"\bchown\b")),
)
SECRET_PATTERNS = (
    (
        "key/token literal",
        re.compile(
            r"(?i)(?:api[_-]?key|client[_-]?secret|secret|token|password|passwd|BDUSS|STOKEN)"
            r"\s*[=:]\s*[\"'][A-Za-z0-9_\-+/=.]{16,}[\"']"
        ),
    ),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    ("bearer literal", re.compile(r"(?i)Authorization[\"']?\s*[:=]\s*[\"']Bearer\s+[A-Za-z0-9._\-]{20,}")),
)
PRIVACY_PATTERNS = (
    ("home path", re.compile(r"(?:^|[\s'\"(=])(?:/home/|/Users/)([A-Za-z0-9._-]+)/")),
    ("Windows user path", re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}([^\\\"'\s]+)")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
)
# Steam Deck 默认用户名与示例名不算隐私硬编码。
PRIVACY_USER_ALLOWLIST = {
    "deck",
    "root",
    "steam",
    "user",
    "username",
    "example",
    "exampleuser",
    "old",
    "test",
    "runner",
    "ubuntu",
    "foo",
    "bar",
}
HIT_EXAMPLES = 5


@dataclass(frozen=True)
class CheckResult:
    """单条检查结果：id 稳定，status 为 PASS / FAIL / WARN。"""

    id: str
    category: str
    status: str
    detail: str


def _read_text(path: Path) -> str | None:
    """读取 UTF-8 文本（兼容 BOM）；不存在 / 读失败返回 None。"""
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _load_json(path: Path) -> tuple[object | None, str | None]:
    """读取 JSON 文件；返回 (数据, 错误信息)。"""
    text = _read_text(path)
    if text is None:
        return None, f"未找到 {path.name}"
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, f"{path.name} 不是合法 JSON: {exc}"


def _is_http_url(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    """只用标准库读 PNG IHDR 的宽高；不是 PNG / 损坏则返回 None。"""
    if len(data) < 24 or data[:8] != PNG_SIGNATURE:
        return None
    if data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _git_tracked(repo: Path, pathspec: str) -> list[str] | None:
    """返回 git ls-files 的结果；非 git 仓库 / git 不可用返回 None。"""
    git = shutil.which("git")
    if not git or not (repo / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            [git, "-C", str(repo), "ls-files", "--", pathspec],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _gitignore_ignores(text: str, rel_path: str) -> bool:
    """简化版 .gitignore 判断：支持精确路径、父目录、开头/结尾斜杠和简单 glob。"""
    rel = rel_path.strip("/")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        pattern = line.lstrip("/").rstrip("/")
        if not pattern:
            continue
        if pattern == rel or rel.startswith(pattern + "/"):
            return True
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, pattern + "/**"):
            return True
    return False


# --------------------------------------------------------------------------
# 元数据 / 构建产物
# --------------------------------------------------------------------------


def check_plugin(repo: Path) -> list[CheckResult]:
    """plugin.json：必需字段、api_version=1、flags 无 root、publish 三项与 banner。"""
    results: list[CheckResult] = []
    data, error = _load_json(repo / "plugin.json")
    if error or not isinstance(data, dict):
        detail = error or "plugin.json 顶层不是 JSON 对象"
        return [CheckResult("plugin_json", "metadata", STATUS_FAIL, detail)]
    results.append(CheckResult("plugin_json", "metadata", STATUS_PASS, "plugin.json 存在且为合法 JSON 对象"))

    issues: list[str] = []
    for field in ("name", "author"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"{field} 必须是非空字符串")
    api_version = data.get("api_version")
    if isinstance(api_version, bool) or api_version != 1:
        issues.append(f"api_version 必须为 1（当前: {api_version!r}）")
    flags = data.get("flags")
    if not isinstance(flags, list):
        issues.append("flags 必须是数组（当前缺失或不是数组）")
    else:
        bad_flags = [f for f in flags if not isinstance(f, str)]
        if bad_flags:
            issues.append("flags 只能包含字符串")
        root_flags = [f for f in flags if isinstance(f, str) and f.strip().lower().lstrip("_") == "root"]
        if root_flags:
            issues.append(f"flags 含 root（{root_flags!r}）：本项目不应请求 root 权限")
    if issues:
        results.append(CheckResult("plugin_metadata", "metadata", STATUS_FAIL, "；".join(issues)))
    else:
        results.append(
            CheckResult(
                "plugin_metadata",
                "metadata",
                STATUS_PASS,
                f"name={data.get('name')!r}，author={data.get('author')!r}，api_version=1，flags=[]（无 root）",
            )
        )

    publish_issues: list[str] = []
    publish = data.get("publish")
    if not isinstance(publish, dict):
        publish_issues.append("缺少 publish 对象")
    else:
        tags = publish.get("tags")
        if not isinstance(tags, list) or not tags or not all(isinstance(t, str) and t.strip() for t in tags):
            publish_issues.append("publish.tags 必须是非空字符串数组")
        description = publish.get("description")
        if not isinstance(description, str) or not description.strip():
            publish_issues.append("publish.description 必须是非空字符串")
        image = publish.get("image")
        if not _is_http_url(image):
            publish_issues.append("publish.image 必须是非空的 http(s) URL")
    if publish_issues:
        results.append(CheckResult("plugin_publish", "metadata", STATUS_FAIL, "；".join(publish_issues)))
    else:
        results.append(
            CheckResult(
                "plugin_publish",
                "metadata",
                STATUS_PASS,
                f"publish.tags={publish['tags']!r}，description {len(publish['description'])} 字，image URL 合法",
            )
        )

    image = publish.get("image") if isinstance(publish, dict) else None
    if image == EXPECTED_BANNER_URL:
        results.append(
            CheckResult("plugin_store_image", "metadata", STATUS_PASS, "publish.image 指向仓库内 docs/store-banner.png 的 main 分支 raw URL")
        )
    else:
        results.append(
            CheckResult(
                "plugin_store_image",
                "metadata",
                STATUS_FAIL,
                f"publish.image 应为 {EXPECTED_BANNER_URL}（当前: {image!r}）",
            )
        )

    results.append(_check_banner(repo))
    return results


def _check_banner(repo: Path) -> CheckResult:
    path = repo / BANNER_REL
    if not path.is_file():
        return CheckResult("store_banner", "metadata", STATUS_FAIL, f"未找到 {BANNER_REL}")
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            header = handle.read(24)
    except OSError as exc:
        return CheckResult("store_banner", "metadata", STATUS_FAIL, f"无法读取 {BANNER_REL}: {exc}")
    dims = _png_dimensions(header)
    if dims is None:
        return CheckResult("store_banner", "metadata", STATUS_FAIL, f"{BANNER_REL} 不是有效 PNG（缺少 PNG 签名 / IHDR）")
    width, height = dims
    if (width, height) != (BANNER_WIDTH, BANNER_HEIGHT):
        return CheckResult(
            "store_banner",
            "metadata",
            STATUS_FAIL,
            f"{BANNER_REL} 尺寸为 {width}x{height}，要求 {BANNER_WIDTH}x{BANNER_HEIGHT}",
        )
    if size < BANNER_MIN_BYTES:
        return CheckResult("store_banner", "metadata", STATUS_FAIL, f"{BANNER_REL} 仅 {size} 字节，过小（可能为占位图）")
    if size > BANNER_MAX_BYTES:
        return CheckResult("store_banner", "metadata", STATUS_FAIL, f"{BANNER_REL} 为 {size} 字节，超过 {BANNER_MAX_BYTES} 字节上限")
    if size > BANNER_WARN_BYTES:
        return CheckResult(
            "store_banner", "metadata", STATUS_WARN, f"{BANNER_REL} 1280x720 PNG，但 {size} 字节偏大（>2 MiB），建议压缩"
        )
    return CheckResult(
        "store_banner", "metadata", STATUS_PASS, f"{BANNER_REL} 为 1280x720 PNG，{size} 字节（{size / 1024:.1f} KiB）"
    )


def check_package(repo: Path) -> tuple[list[CheckResult], dict | None]:
    """package.json：version/name/license/scripts.build 必须齐全。"""
    data, error = _load_json(repo / "package.json")
    if error or not isinstance(data, dict):
        return [CheckResult("package_json", "build", STATUS_FAIL, error or "package.json 顶层不是 JSON 对象")], None
    issues: list[str] = []
    for field in ("name", "version", "license"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"{field} 必须是非空字符串")
    scripts = data.get("scripts")
    if not isinstance(scripts, dict) or not isinstance(scripts.get("build"), str) or not scripts["build"].strip():
        issues.append("scripts.build 必须是非空字符串")
    if issues:
        return [CheckResult("package_json", "build", STATUS_FAIL, "；".join(issues))], data
    return (
        [
            CheckResult(
                "package_json",
                "build",
                STATUS_PASS,
                f"name={data['name']!r}，version={data['version']!r}，license={data['license']!r}，scripts.build={scripts['build']!r}",
            )
        ],
        data,
    )


def check_dist(repo: Path) -> CheckResult:
    path = repo / "dist" / "index.js"
    if not path.is_file():
        return CheckResult("dist_index", "build", STATUS_FAIL, "未找到 dist/index.js（Store CI 会重建，但仓库应有可用的构建产物）")
    size = path.stat().st_size
    if size <= 0:
        return CheckResult("dist_index", "build", STATUS_FAIL, "dist/index.js 为空文件")
    return CheckResult("dist_index", "build", STATUS_PASS, f"dist/index.js 存在，{size} 字节")


def check_lockfile(repo: Path) -> CheckResult:
    text = _read_text(repo / "pnpm-lock.yaml")
    if text is None:
        return CheckResult("pnpm_lockfile", "build", STATUS_FAIL, "未找到 pnpm-lock.yaml（Store CI 需要 lockfile 做可复现构建）")
    match = re.search(r"^lockfileVersion:\s*['\"]?([0-9][0-9.]*)['\"]?\s*$", text, re.MULTILINE)
    if not match:
        return CheckResult("pnpm_lockfile", "build", STATUS_FAIL, "无法从 pnpm-lock.yaml 识别 lockfileVersion")
    version = match.group(1)
    if not version.startswith("9"):
        return CheckResult(
            "pnpm_lockfile",
            "build",
            STATUS_FAIL,
            f"pnpm-lock.yaml lockfileVersion={version}；Store CI（pnpm 9.4.0）要求 9.x",
        )
    return CheckResult("pnpm_lockfile", "build", STATUS_PASS, f"pnpm-lock.yaml 存在，lockfileVersion {version}")


def check_structure(repo: Path) -> list[CheckResult]:
    """结构项：不能有会被 CLI 误当成 custom backend 的 backend/；不能留模板 defaults.txt。"""
    results: list[CheckResult] = []
    backend = repo / "backend"
    node_fallback = repo / "py_modules" / "node_fallback"
    fallback_files = ("tianyi_share_resolver.js", "tianyi_cloud_upload.js", "tianyi_cloud_upload.cjs")
    missing_fallback = [name for name in fallback_files if not (node_fallback / name).is_file()]

    if backend.exists():
        if (backend / "Dockerfile").is_file():
            results.append(
                CheckResult(
                    "backend_layout",
                    "structure",
                    STATUS_WARN,
                    "检测到 backend/ + Dockerfile：Decky CLI 会按 custom backend 构建；确认这是有意的，并准备 Preview 通道测试",
                )
            )
        else:
            results.append(
                CheckResult(
                    "backend_layout",
                    "structure",
                    STATUS_FAIL,
                    "backend/ 存在但无 backend/Dockerfile：Decky CLI 0.0.7 的 find_custom_backend 直接报错，"
                    "`decky plugin build` 会失败；本插件是 Python backend + Node 回退，应把 JS 回退移到 "
                    "py_modules/node_fallback/ 并删除 backend/",
                )
            )
    elif missing_fallback:
        results.append(
            CheckResult(
                "backend_layout",
                "structure",
                STATUS_WARN,
                f"无 backend/，但 py_modules/node_fallback/ 缺少 {', '.join(missing_fallback)}；Node 回退可能不可用（不影响 Store 构建）",
            )
        )
    else:
        results.append(
            CheckResult(
                "backend_layout",
                "structure",
                STATUS_PASS,
                "无 backend/（不会触发 CLI custom backend 校验）；Node 回退在 py_modules/node_fallback/（3 个文件齐全）",
            )
        )

    placeholder = repo / "defaults" / "defaults.txt"
    if placeholder.exists():
        results.append(
            CheckResult(
                "defaults_placeholder",
                "structure",
                STATUS_FAIL,
                "defaults/defaults.txt 仍在：这是模板占位文件，store review wiki 明确要求删除；它还会被 CLI 打进 zip",
            )
        )
    else:
        results.append(
            CheckResult("defaults_placeholder", "structure", STATUS_PASS, "未发现模板占位 defaults/defaults.txt")
        )
    return results


def check_flattened_defaults(repo: Path) -> CheckResult:
    """Store 源码构建会把 defaults/ 内容铺平到插件根，确认 defaults 资源查找有回退。"""
    helper = repo / "py_modules" / "store_paths.py"
    if not helper.is_file():
        return CheckResult(
            "flattened_defaults",
            "structure",
            STATUS_FAIL,
            "未找到 py_modules/store_paths.py：Store 构建会把 defaults/ 铺平到插件根，资源查找将失败（见 docs/STORE_SUBMISSION.md §6）",
        )
    missing: list[str] = []
    for name in FLATTENED_DEFAULTS_MODULES:
        text = _read_text(repo / "py_modules" / name)
        if text is None or "store_paths" not in text:
            missing.append(name)
    if missing:
        return CheckResult(
            "flattened_defaults",
            "structure",
            STATUS_FAIL,
            f"以下模块未通过 store_paths 兼容 Store 扁平布局: {', '.join(missing)}",
        )
    return CheckResult(
        "flattened_defaults",
        "structure",
        STATUS_PASS,
        f"py_modules/store_paths.py 存在，{len(FLATTENED_DEFAULTS_MODULES)} 个 defaults 资源读取模块均兼容扁平布局",
    )


# --------------------------------------------------------------------------
# 许可证 / README
# --------------------------------------------------------------------------


def _license_matches(spdx: str, text: str) -> bool:
    normalized = text.casefold().replace("_", " ").replace("-", " ")
    markers = LICENSE_MARKERS.get(spdx)
    if markers:
        return all(marker in normalized for marker in markers)
    token = spdx.casefold().replace("-", " ").replace("_", " ")
    return bool(token) and token in normalized


def check_license(repo: Path, pkg: dict | None) -> list[CheckResult]:
    """LICENSE 存在、与 package.json license 一致、不是模板占位版权。"""
    path = repo / "LICENSE"
    if not path.is_file():
        return [
            CheckResult("license_file", "license", STATUS_FAIL, "未找到 LICENSE（Store 要求 LICENSE 或 LICENSE.MD）"),
            CheckResult("license_consistent", "license", STATUS_FAIL, "LICENSE 缺失，无法校验版权与许可证一致性"),
            CheckResult("license_original_copyright", "license", STATUS_WARN, "LICENSE 缺失，无法确认是否保留 Decky 模板原始版权"),
        ]

    text = _read_text(path) or ""
    results = [CheckResult("license_file", "license", STATUS_PASS, "LICENSE 存在")]
    issues: list[str] = []

    placeholder_hits = [item for item in LICENSE_PLACEHOLDERS if item in text.casefold()]
    if placeholder_hits:
        issues.append(f"LICENSE 仍含占位版权: {placeholder_hits!r}")
    if not re.search(r"Copyright\s*\(c\)\s*\d{4}", text, re.IGNORECASE):
        issues.append("LICENSE 未找到 `Copyright (c) <年份>` 版权行")

    spdx = pkg.get("license") if isinstance(pkg, dict) else None
    if not isinstance(spdx, str) or not spdx.strip():
        issues.append("package.json 缺少 license，无法与 LICENSE 比对")
    elif not _license_matches(spdx.strip(), text):
        issues.append(f"package.json license={spdx!r} 与 LICENSE 文本不匹配")
    if issues:
        results.append(CheckResult("license_consistent", "license", STATUS_FAIL, "；".join(issues)))
    else:
        results.append(
            CheckResult(
                "license_consistent",
                "license",
                STATUS_PASS,
                f"package.json license={spdx!r} 与 LICENSE 一致，版权行非占位",
            )
        )

    if "steam deck homebrew" in text.casefold() or "original copyright" in text.casefold():
        results.append(
            CheckResult(
                "license_original_copyright",
                "license",
                STATUS_PASS,
                "LICENSE 保留 Decky 插件模板原始版权声明（Steam Deck Homebrew）",
            )
        )
    else:
        results.append(
            CheckResult(
                "license_original_copyright",
                "license",
                STATUS_WARN,
                "未发现 Decky 模板原始版权声明；Store 要求保留模板原 LICENSE 的版权行",
            )
        )
    return results


def check_readme(repo: Path) -> list[CheckResult]:
    """README 必须有 license 与来源（fork 上游 / 仓库地址），并链接新增声明。"""
    text = _read_text(repo / "README.md")
    if text is None:
        return [CheckResult("readme_license_source", "readme", STATUS_FAIL, "未找到 README.md")]
    issues: list[str] = []
    has_license = "LICENSE" in text and re.search(r"BSD[\s-]?3[\s-]?Clause", text, re.IGNORECASE) is not None
    if not has_license:
        issues.append("README 未同时提到 LICENSE 与 BSD 3-Clause")
    lowered = text.casefold()
    has_source = (
        "github.com/hulong1989/freedeckcy" in lowered
        and "freedeck" in lowered
        and ("fork" in lowered or "衍生" in text)
    )
    if not has_source:
        issues.append("README 未标明仓库地址与 Freedeck 上游 fork 来源")
    if issues:
        results = [CheckResult("readme_license_source", "readme", STATUS_FAIL, "；".join(issues))]
    else:
        results = [
            CheckResult(
                "readme_license_source",
                "readme",
                STATUS_PASS,
                "README 引用 LICENSE / BSD 3-Clause，并标明仓库地址与 Freedeck 上游 fork 来源",
            )
        ]

    missing_links = [name for name in ("THIRD_PARTY_NOTICES.md", "docs/STORE_SUBMISSION.md") if name not in text]
    if missing_links:
        results.append(
            CheckResult(
                "readme_store_links",
                "readme",
                STATUS_WARN,
                f"README 未链接: {', '.join(missing_links)}（建议在「许可」小节补一句）",
            )
        )
    else:
        results.append(
            CheckResult("readme_store_links", "readme", STATUS_PASS, "README 已链接 THIRD_PARTY_NOTICES.md 与 docs/STORE_SUBMISSION.md")
        )
    return results


# --------------------------------------------------------------------------
# 仓库卫生 / 运行时
# --------------------------------------------------------------------------


def check_gitignore(repo: Path) -> CheckResult:
    text = _read_text(repo / ".gitignore")
    if text is None:
        return CheckResult("gitignore", "repo", STATUS_FAIL, "未找到 .gitignore")
    missing = [rel for rel in ("node_modules", "defaults/runtime") if not _gitignore_ignores(text, rel)]
    if missing:
        return CheckResult("gitignore", "repo", STATUS_FAIL, f".gitignore 未忽略: {', '.join(missing)}")
    return CheckResult("gitignore", "repo", STATUS_PASS, ".gitignore 已忽略 node_modules/ 与 defaults/runtime/")


def check_runtime(repo: Path) -> list[CheckResult]:
    """运行时：本地是否齐全、许可证文本、是否被 git 跟踪，以及 Store 构建的缺口（只 WARN）。"""
    results: list[CheckResult] = []
    runtime = repo / "defaults" / "runtime"
    tracked = _git_tracked(repo, "defaults/runtime")
    ignored = _gitignore_ignores(_read_text(repo / ".gitignore") or "", "defaults/runtime")

    missing = [rel for rel in RUNTIME_REQUIRED if not (runtime / rel).is_file()]
    if not runtime.is_dir():
        results.append(
            CheckResult(
                "runtime_local",
                "runtime",
                STATUS_WARN,
                "本地未下载 defaults/runtime；可运行 bash scripts/fetch_runtime.sh --only aria2,7z（不影响 Store 文件级检查）",
            )
        )
    elif missing:
        results.append(
            CheckResult(
                "runtime_local",
                "runtime",
                STATUS_WARN,
                f"本地 defaults/runtime 缺少 {len(missing)} 个文件: {', '.join(missing[:4])}；可运行 scripts/fetch_runtime.sh 补全",
            )
        )
    else:
        results.append(
            CheckResult(
                "runtime_local",
                "runtime",
                STATUS_PASS,
                "本地 defaults/runtime 含 x86_64/aarch64 的 aria2c 与 7zz（仅本地验证；默认未入 git）",
            )
        )

    if not runtime.is_dir():
        results.append(
            CheckResult("runtime_license_texts", "runtime", STATUS_WARN, "未发现本地 defaults/runtime，跳过第三方许可证文本检查")
        )
    else:
        license_issues: list[str] = []
        for arch in ("x86_64", "aarch64"):
            seven = runtime / "7z" / arch
            if (seven / "7zz").is_file() and not (seven / "License.txt").is_file():
                license_issues.append(f"7z/{arch} 缺 License.txt")
            node = runtime / "node" / arch
            if (node / "bin" / "node").is_file() and not (node / "LICENSE").is_file():
                license_issues.append(f"node/{arch} 缺 LICENSE")
        aria2_license = any(
            p.is_file() and re.search(r"licen[sc]e|copying", p.name, re.IGNORECASE)
            for p in (runtime / "aria2").rglob("*")
        ) if (runtime / "aria2").is_dir() else False
        if not aria2_license:
            license_issues.append("aria2 目录未随附 GPL/OpenSSL 例外许可证文本（Release 分发前必须补）")
        if license_issues:
            results.append(CheckResult("runtime_license_texts", "runtime", STATUS_WARN, "；".join(license_issues)))
        else:
            results.append(
                CheckResult("runtime_license_texts", "runtime", STATUS_PASS, "7z License.txt / node LICENSE 与 aria2 许可证文本齐备")
            )

    if tracked is None:
        results.append(
            CheckResult("runtime_tracked", "runtime", STATUS_WARN, "非 git 仓库或 git 不可用，无法确认 defaults/runtime 是否被跟踪")
        )
    elif tracked:
        results.append(
            CheckResult(
                "runtime_tracked",
                "runtime",
                STATUS_WARN,
                f"defaults/runtime 有 {len(tracked)} 个文件被 git 跟踪：若采用方案 A，请确认来源、许可证与 SHA 已说明",
            )
        )
    else:
        results.append(
            CheckResult("runtime_tracked", "runtime", STATUS_PASS, "git 未跟踪 defaults/runtime 下任何文件（符合当前 .gitignore）")
        )

    if tracked:
        results.append(
            CheckResult(
                "store_build_runtime",
                "runtime",
                STATUS_PASS,
                "defaults/runtime 已入 git：Store 源码构建会包含运行时（方案 A，待人工确认许可证/来源/SHA）",
            )
        )
    else:
        results.append(
            CheckResult(
                "store_build_runtime",
                "runtime",
                STATUS_WARN,
                "Store CI 只 checkout git 子模块：defaults/runtime 未入库 → Store 构建包不含 aria2c/7zz → 下载/解压不可用；"
                "需选方案 A（入库并附来源/许可证）或 B（首次使用自动下载，未实现），见 docs/STORE_SUBMISSION.md §6",
            )
        )
    # ignored 参与 store_build_runtime 的判断说明；保留读取以便未来扩展到别的路径。
    _ = ignored
    return results


# --------------------------------------------------------------------------
# 代码线索扫描（全部只 WARN，不因误报阻断）
# --------------------------------------------------------------------------


def _iter_scan_files(repo: Path):
    for target in SCAN_TARGETS:
        path = repo / target
        if path.is_file():
            yield path
        elif path.is_dir():
            for child in sorted(path.rglob("*")):
                if any(part in SCAN_EXCLUDE_DIRS for part in child.parts):
                    continue
                if child.is_file() and child.suffix.lower() in SCAN_EXTENSIONS:
                    yield child


def _scan_lines(repo: Path, patterns) -> list[str]:
    """返回 `rel:line: 命中标签` 列表（同一行重复命中只记一次）。"""
    hits: list[str] = []
    for path in _iter_scan_files(repo):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = path.relative_to(repo).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            labels = [label for label, pattern in patterns if pattern.search(line)]
            if labels:
                hits.append(f"{rel}:{lineno} [{'/'.join(labels)}]")
    return hits


def _summarize_hits(hits: list[str]) -> str:
    shown = "; ".join(hits[:HIT_EXAMPLES])
    more = f"（另有 {len(hits) - HIT_EXAMPLES} 处）" if len(hits) > HIT_EXAMPLES else ""
    return f"{len(hits)} 处: {shown}{more}"


def check_policy_scans(repo: Path) -> list[CheckResult]:
    results: list[CheckResult] = []

    root_hits = _scan_lines(repo, ROOT_PATTERNS)
    if root_hits:
        results.append(
            CheckResult(
                "policy_root_scan",
                "policy",
                STATUS_WARN,
                "发现提权 / root 相关代码线索（只警告，需人工确认；plugin.json flags 必须保持无 root）：" + _summarize_hits(root_hits),
            )
        )
    else:
        results.append(CheckResult("policy_root_scan", "policy", STATUS_PASS, "随包代码未发现 sudo/pkexec/euid 等 root 相关线索"))

    secret_hits = _scan_lines(repo, SECRET_PATTERNS)
    if secret_hits:
        results.append(
            CheckResult("policy_secret_scan", "policy", STATUS_WARN, "发现疑似硬编码凭据（只警告，需人工核实）: " + _summarize_hits(secret_hits))
        )
    else:
        results.append(CheckResult("policy_secret_scan", "policy", STATUS_PASS, "随包代码未发现疑似硬编码 token / 私钥"))

    privacy_hits: list[str] = []
    for path in _iter_scan_files(repo):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = path.relative_to(repo).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pattern in PRIVACY_PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                if label in {"home path", "Windows user path"} and match.group(1) in PRIVACY_USER_ALLOWLIST:
                    continue
                privacy_hits.append(f"{rel}:{lineno} [{label}]")
                break
    if privacy_hits:
        results.append(
            CheckResult(
                "policy_privacy_scan",
                "policy",
                STATUS_WARN,
                "发现疑似个人路径 / 邮箱硬编码（只警告，需人工确认是否应改为配置项）: " + _summarize_hits(privacy_hits),
            )
        )
    else:
        results.append(
            CheckResult("policy_privacy_scan", "policy", STATUS_PASS, "随包代码未发现个人 home 路径 / 邮箱硬编码（已排除 /home/deck 等默认用户名）")
        )

    config_text = _read_text(repo / "py_modules" / "config.py") or ""
    if "_BUILTIN_CATALOG_DATA" in config_text and "b64decode" in config_text:
        results.append(
            CheckResult(
                "policy_catalog_transport",
                "policy",
                STATUS_WARN,
                "内置目录地址经 base64/XOR 编码存放在 py_modules/config.py：Store 禁止故意混淆，审核会要求说明；"
                "默认地址还是明文 HTTP，建议提交前改为 HTTPS 直配或向维护者说明",
            )
        )
    else:
        results.append(
            CheckResult("policy_catalog_transport", "policy", STATUS_PASS, "未发现以编码方式隐藏的内置目录地址")
        )

    update_text = _read_text(repo / "py_modules" / "update_flow.py") or ""
    if "/api/update/latest" in update_text:
        results.append(
            CheckResult(
                "policy_self_update",
                "policy",
                STATUS_WARN,
                "存在插件内自更新（优先自有服务器 /api/update/latest，Ed25519 验签 + SHA256，回退 GitHub Release）："
                "Store 安装后可能被自有更新包覆盖，需向审核说明签名校验与 Store 更新的关系",
            )
        )
    else:
        results.append(CheckResult("policy_self_update", "policy", STATUS_PASS, "未发现插件内自更新流程"))

    readme = _read_text(repo / "README.md") or ""
    piracy_hits = [term for term in PIRACY_TERMS if term.casefold() in readme.casefold()]
    if piracy_hits:
        results.append(
            CheckResult(
                "policy_piracy",
                "policy",
                STATUS_WARN,
                f"README 自述涉及盗版资源分发（命中: {', '.join(piracy_hits)}）：Store 极可能据此拒绝；"
                "提交 PR 前必须先取得维护者明确政策确认，且不得为过审删除该声明（docs/STORE_SUBMISSION.md §8）",
            )
        )
    else:
        results.append(
            CheckResult("policy_piracy", "policy", STATUS_PASS, "README 未见盗版自述（仍不能替代人工内容合规确认）")
        )

    results.append(
        CheckResult(
            "policy_ai_llm",
            "policy",
            STATUS_WARN,
            "Store wiki 明文拒绝 LLM-based 插件；PR 模板要求勾选 “Generative AI was NOT used to write a majority of the code I am submitting.” "
            "需人工如实确认（脚本无法判定），见 docs/STORE_SUBMISSION.md §8",
        )
    )
    return results


def check_docs(repo: Path) -> CheckResult:
    missing = [
        rel
        for rel in ("THIRD_PARTY_NOTICES.md", "docs/STORE_SUBMISSION.md")
        if not (repo / rel).is_file() or (repo / rel).stat().st_size == 0
    ]
    if missing:
        return CheckResult("store_docs", "docs", STATUS_WARN, f"缺少上架文档: {', '.join(missing)}")
    return CheckResult("store_docs", "docs", STATUS_PASS, "THIRD_PARTY_NOTICES.md 与 docs/STORE_SUBMISSION.md 存在")


# --------------------------------------------------------------------------
# 汇总 / CLI
# --------------------------------------------------------------------------


def run_checks(repo: Path) -> list[CheckResult]:
    """运行全部检查，返回有序结果列表。"""
    results: list[CheckResult] = []
    results.extend(check_plugin(repo))
    package_results, pkg = check_package(repo)
    results.extend(package_results)
    results.append(check_dist(repo))
    results.extend(check_license(repo, pkg))
    results.extend(check_readme(repo))
    results.append(check_gitignore(repo))
    results.append(check_lockfile(repo))
    results.extend(check_structure(repo))
    results.append(check_flattened_defaults(repo))
    results.extend(check_runtime(repo))
    results.extend(check_policy_scans(repo))
    results.append(check_docs(repo))
    return results


def summarize(results: list[CheckResult]) -> dict[str, int]:
    summary = {STATUS_PASS.lower(): 0, STATUS_FAIL.lower(): 0, STATUS_WARN.lower(): 0}
    for result in results:
        key = result.status.lower()
        if key in summary:
            summary[key] += 1
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="FreedeckCY 的 Decky Plugin Store 上架前文件级自检（不替代人工审核）",
        epilog=(
            "退出码: 0=无 FAIL（可有 WARN）；1=有 FAIL，或 --strict 下有 WARN；2=参数/路径错误。"
            " 详细上架清单与政策阻断见 docs/STORE_SUBMISSION.md。"
        ),
    )
    parser.add_argument("--repo", default=str(DEFAULT_REPO), help=f"仓库根目录（默认: {DEFAULT_REPO}）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出机器可读的 JSON")
    parser.add_argument("--strict", action="store_true", help="把 WARN 也当作失败（退出码 1）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        print(f"[store-check] 仓库目录不存在: {repo}", file=sys.stderr)
        return 2

    results = run_checks(repo)
    summary = summarize(results)
    ok = summary["fail"] == 0 and not (args.strict and summary["warn"] > 0)

    if args.as_json:
        payload = {
            "repo": str(repo),
            "strict": bool(args.strict),
            "ok": ok,
            "summary": summary,
            "checks": [
                {"id": r.id, "category": r.category, "status": r.status, "detail": r.detail} for r in results
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    print(f"[store-check] repo: {repo}")
    for result in results:
        print(f"{result.status:<4} [{result.id}] {result.detail}")
    print(
        f"[store-check] 汇总: {summary['pass']} PASS / {summary['warn']} WARN / {summary['fail']} FAIL"
        + ("（--strict: WARN 视为失败）" if args.strict else "")
    )
    if not ok:
        if summary["fail"]:
            print("[store-check] FAIL: 有阻断项，先修复上面的 FAIL")
        else:
            print("[store-check] FAIL（--strict）: 存在 WARN")
        return 1
    print(
        "[store-check] PASS: 文件级检查通过。WARN 中的政策/许可/运行时项仍需人工确认；"
        "本脚本不代表 Store 审核通过（见 docs/STORE_SUBMISSION.md）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
