#!/usr/bin/env python3
"""verify_no_node_package.py - 无 node 插件 zip 的结构校验 + 解压后离线纯 Python 冒烟。

P1.4「去掉 Node 依赖」的 CI 门禁（.github/workflows/ci.yml 的 package-no-node job）：
先用 ``RUNTIME_ONLY=aria2,7z bash scripts/package.sh`` 打出不含 node 运行时的 zip，
再用本脚本完成两段检查：

  1. zip 结构：顶层只有 freedeckCY/；plugin.json / main.py / package.json /
     dist/index.js 以及纯 Python 云实现模块 cloud_crypto、tianyi_cloud_upload、
     tianyi_share_resolver 都在包内且非空；包内没有 defaults/runtime/node 条目。
  2. 离线冒烟：把 zip 解压到临时目录，在「PATH 中没有 node 且 FREEDECKCY_NODE_BIN
     指向不存在路径」的子进程里，以解压后插件的 py_modules 为搜索路径导入上述模块，
     并验证 tianyi_cloud_upload.run_action 对未知 action 返回错误信封、分享解析
     对空链接返回错误信封（两者都不联网、不依赖 node）。

只依赖标准库；插件自身的运行期依赖 aiohttp 由调用方解释器提供（CI 在冒烟前单独
安装），脚本本身不联网、不写仓库文件。

用法：
    python3 scripts/verify_no_node_package.py --zip dist-artifacts/freedeckCY-v0.51.0.zip

退出码：0 全部通过；1 任一检查失败；2 参数/环境错误（如找不到 Python 解释器）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

PLUGIN_NAME = "freedeckCY"
PLUGIN_PREFIX = f"{PLUGIN_NAME}/"
# zip 内必须存在的条目：Decky 安装所需的根文件 + 无 node 构建依赖的纯 Python 云实现。
REQUIRED_ENTRIES = (
    f"{PLUGIN_PREFIX}plugin.json",
    f"{PLUGIN_PREFIX}main.py",
    f"{PLUGIN_PREFIX}package.json",
    f"{PLUGIN_PREFIX}dist/index.js",
    f"{PLUGIN_PREFIX}py_modules/cloud_crypto.py",
    f"{PLUGIN_PREFIX}py_modules/tianyi_cloud_upload.py",
    f"{PLUGIN_PREFIX}py_modules/tianyi_share_resolver.py",
)
# 无 node 构建不允许出现的运行时组件（package.sh 按 RUNTIME_ONLY/--only 裁剪）。
NODE_RUNTIME_ENTRY = f"{PLUGIN_PREFIX}defaults/runtime/node"
SMOKE_TIMEOUT_SECONDS = 60

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"

# 在解压后的插件目录内执行：环境里应当没有 node，模块只能走纯 Python 实现。
# 失败断言应直接抛异常（退出码非 0），父进程据此报 FAIL。
SMOKE_CODE = r'''
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

plugin_root = Path(os.environ["FREEDECKCY_SMOKE_PLUGIN_ROOT"]).resolve()
expected_modules_dir = plugin_root / "py_modules"

# 1) 冒烟环境确认没有 node：PATH 里找不到，显式覆盖也指向不存在的路径。
node_on_path = shutil.which("node")
assert node_on_path is None, "PATH 中不应有 node，实际: %s" % node_on_path
node_override = os.environ.get("FREEDECKCY_NODE_BIN", "")
assert node_override, "应通过 FREEDECKCY_NODE_BIN 指向不存在的 node"
assert not os.path.exists(node_override), "FREEDECKCY_NODE_BIN 不应存在: %s" % node_override

# 2) 纯 Python 云实现模块必须能从解压后的插件导入（无 node 依赖）。
import cloud_crypto
import tianyi_cloud_upload
import tianyi_share_resolver

modules = (cloud_crypto, tianyi_cloud_upload, tianyi_share_resolver)
for module in modules:
    origin = Path(module.__file__).resolve()
    assert origin.is_relative_to(expected_modules_dir), (
        "%s 不是从解压后的插件导入: %s" % (module.__name__, origin)
    )

# 3) 纯标准库密码学原语可用（离线固定向量）。
assert cloud_crypto.md5_hex("") == "d41d8cd98f00b204e9800998ecf8427e"

# 4) run_action 未知 action：返回错误信封（不联网、不依赖 node）。
envelope = asyncio.run(tianyi_cloud_upload.run_action({"action": "freedeckcy-invalid-action"}))
assert isinstance(envelope, dict), envelope
assert envelope.get("ok") is False, envelope
assert "不支持的 action" in str(envelope.get("error") or ""), envelope
diagnostics = envelope.get("diagnostics") or {}
assert diagnostics.get("error_type") == "CloudUploadError", envelope

# 5) 分享解析模块离线兜底：链接解析 + 空链接错误信封（不联网）。
link = tianyi_share_resolver.parse_share_url("https://cloud.189.cn/t/AbCd1234")
assert link.share_code == "AbCd1234" and link.host == "cloud.189.cn", link
share_env = asyncio.run(tianyi_share_resolver.resolve_share_result("", "cookie"))
assert share_env.get("ok") is False and share_env.get("error") == "share_url_empty", share_env

print(json.dumps(
    {
        "ok": True,
        "python": sys.version.split()[0],
        "node_on_path": node_on_path,
        "modules": {module.__name__: str(Path(module.__file__).resolve()) for module in modules},
    },
    ensure_ascii=False,
))
'''


@dataclass
class CheckResult:
    """单条检查结果：check 为检查项 id，status 为 PASS/FAIL。"""

    check: str
    status: str
    detail: str = ""


def _pass(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_PASS, detail)


def _fail(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_FAIL, detail)


# ---------------------------------------------------------------------------
# zip 结构检查
# ---------------------------------------------------------------------------


def _read_zip_entries(zip_path: Path) -> dict[str, zipfile.ZipInfo]:
    """读取 zip 条目：键统一成 POSIX 风格路径（兼容 Windows 工具写出的反斜杠）。"""
    with zipfile.ZipFile(zip_path) as archive:
        entries: dict[str, zipfile.ZipInfo] = {}
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if name:
                entries.setdefault(name, info)
    return entries


def _check_top_level(entries: dict[str, zipfile.ZipInfo]) -> CheckResult:
    check = "zip/top-level"
    top_level = sorted({name.split("/", 1)[0] for name in entries if name.split("/", 1)[0]})
    if top_level == [PLUGIN_NAME]:
        return _pass(check, f"顶层目录仅有 {PLUGIN_PREFIX}")
    return _fail(check, f"顶层目录应仅有 {PLUGIN_PREFIX}，实际: {', '.join(top_level) or '(空)'}")


def _check_required_entries(entries: dict[str, zipfile.ZipInfo]) -> CheckResult:
    check = "zip/required"
    missing = [rel for rel in REQUIRED_ENTRIES if rel not in entries]
    empty = [rel for rel in REQUIRED_ENTRIES if rel in entries and entries[rel].file_size <= 0]
    if missing or empty:
        parts: list[str] = []
        if missing:
            parts.append("缺少: " + "、".join(missing))
        if empty:
            parts.append("为空: " + "、".join(empty))
        return _fail(check, "；".join(parts))
    return _pass(check, f"必需条目齐全（{len(REQUIRED_ENTRIES)} 个文件，含纯 Python 云模块与 dist/index.js）")


def _check_no_node_runtime(entries: dict[str, zipfile.ZipInfo]) -> CheckResult:
    check = "zip/no-node-runtime"
    node_entries = sorted(
        name for name in entries if name == NODE_RUNTIME_ENTRY or name.startswith(f"{NODE_RUNTIME_ENTRY}/")
    )
    if node_entries:
        sample = "、".join(node_entries[:5]) + ("……" if len(node_entries) > 5 else "")
        return _fail(check, f"不应包含 node 运行时条目（RUNTIME_ONLY=aria2,7z）: {sample}")
    runtime_entries = [name for name in entries if name.startswith(f"{PLUGIN_PREFIX}defaults/runtime/")]
    if runtime_entries:
        return _pass(check, f"defaults/runtime 中已排除 node 组件（其余运行时条目 {len(runtime_entries)} 个）")
    return _pass(check, "zip 不含 defaults/runtime（CI 不下载运行时），且不含 defaults/runtime/node")


def check_zip(zip_path: Path) -> tuple[list[CheckResult], bool]:
    """执行 zip 结构检查，返回 (结果列表, 是否全部通过)。"""
    if not zip_path.is_file():
        return [_fail("zip", f"未找到插件 zip: {zip_path}")], False
    try:
        entries = _read_zip_entries(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        return [_fail("zip", f"无法读取 zip: {zip_path}: {exc}")], False
    if not [name for name in entries if not name.endswith("/")]:
        return [_fail("zip", "zip 内没有任何文件条目")], False
    results = [
        _check_top_level(entries),
        _check_required_entries(entries),
        _check_no_node_runtime(entries),
    ]
    return results, all(result.status == STATUS_PASS for result in results)


# ---------------------------------------------------------------------------
# 解压 + 离线冒烟
# ---------------------------------------------------------------------------


def _validate_zip_names(archive: zipfile.ZipFile) -> None:
    """拒绝绝对路径 / 盘符 / .. 越界条目，避免解压写出到目标目录之外。"""
    for info in archive.infolist():
        name = info.filename.replace("\\", "/")
        if not name:
            continue
        path = Path(name)
        if name.startswith("/") or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"zip 含非法/越界路径: {name!r}")
        if path.parts and path.parts[0].endswith(":"):
            raise ValueError(f"zip 含非法盘符路径: {name!r}")


def extract_plugin(zip_path: Path, destination: Path) -> Path:
    """把 zip 解压到 destination，返回插件根目录（destination/freedeckCY）。"""
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        _validate_zip_names(archive)
        archive.extractall(destination)
    plugin_root = destination / PLUGIN_NAME
    if not (plugin_root / "py_modules").is_dir():
        raise ValueError(f"解压后缺少插件 py_modules/: {plugin_root / 'py_modules'}")
    return plugin_root


def _node_free_path(python_exe: Path) -> str:
    """构造不含 node 的 PATH：解释器目录 + 常见系统目录，跳过含 node 可执行文件的目录。"""
    candidates: list[Path] = [python_exe.parent]
    for raw in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        candidates.append(Path(raw))
    entries: list[str] = []
    for directory in candidates:
        if not directory.is_dir():
            continue
        if (directory / "node").exists() or (directory / "node.exe").exists():
            continue
        text = str(directory)
        if text not in entries:
            entries.append(text)
    return os.pathsep.join(entries)


def _smoke_env(python_exe: Path, plugin_root: Path, extract_root: Path) -> dict[str, str]:
    """构造冒烟子进程环境：无 node；解压后的 py_modules 优先于其他搜索路径。"""
    py_modules = plugin_root / "py_modules"
    inherited = [part for part in os.environ.get("PYTHONPATH", "").split(os.pathsep) if part.strip()]
    # 沿用调用方的额外搜索路径（如本地 .pydeps 里的 aiohttp），但插件 py_modules 优先；
    # 子进程会断言模块来源必须是解压后的 py_modules，因此不会误测到仓库里的副本。
    pythonpath = [str(py_modules)]
    pythonpath.extend(part for part in inherited if Path(part).resolve() != py_modules.resolve())
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "FREEDECKCY_NODE_BIN")}
    env.update(
        {
            "PATH": _node_free_path(python_exe),
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "PYTHONDONTWRITEBYTECODE": "1",
            "FREEDECKCY_NODE_BIN": str(extract_root / "missing-node-bin"),
            "FREEDECKCY_SMOKE_PLUGIN_ROOT": str(plugin_root),
        }
    )
    return env


def _smoke_payload(stdout: str) -> dict[str, object] | None:
    """取子进程 stdout 最后一行 JSON（冒烟成功时只打印一行 JSON）。"""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def run_offline_smoke(plugin_root: Path, extract_root: Path, python_exe: Path) -> CheckResult:
    check = "smoke/offline-python"
    if not (plugin_root / "py_modules").is_dir():
        return _fail(check, f"解压后缺少 py_modules/: {plugin_root / 'py_modules'}")
    command = [str(python_exe), "-X", "utf8", "-c", SMOKE_CODE]
    try:
        completed = subprocess.run(
            command,
            cwd=str(plugin_root),
            env=_smoke_env(python_exe, plugin_root, extract_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SMOKE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return _fail(check, f"离线冒烟超过 {SMOKE_TIMEOUT_SECONDS}s 未结束（可能尝试联网或依赖 node）")
    except OSError as exc:
        return _fail(check, f"无法启动冒烟子进程: {exc}")
    if completed.returncode != 0:
        tail = (completed.stdout + completed.stderr).strip().splitlines()[-15:]
        return _fail(check, "离线冒烟失败（退出码 %d）:\n    %s" % (completed.returncode, "\n    ".join(tail)))
    payload = _smoke_payload(completed.stdout)
    if payload is None or payload.get("ok") is not True:
        return _fail(check, "离线冒烟输出缺少 ok=true 的 JSON: %s" % completed.stdout.strip()[:500])
    python_version = str(payload.get("python") or "?")
    module_count = len(payload.get("modules") or {})
    return _pass(
        check,
        f"解压后插件内离线冒烟通过（Python {python_version}；{module_count} 个模块；"
        "PATH 无 node；未知 action 返回错误信封）",
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="校验 RUNTIME_ONLY=aria2,7z 的无 node 插件 zip，并在解压目录内跑离线纯 Python 冒烟",
    )
    parser.add_argument(
        "--zip",
        dest="zip_path",
        required=True,
        help="bash scripts/package.sh 生成的插件 zip（如 dist-artifacts/freedeckCY-v0.51.0.zip）",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help=f"离线冒烟使用的 Python 解释器（默认当前解释器: {sys.executable}）",
    )
    return parser


def _resolve_python(value: str) -> Path | None:
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    found = shutil.which(value)
    return Path(found).resolve() if found else None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    zip_path = Path(args.zip_path).expanduser().resolve()
    python_exe = _resolve_python(args.python)
    print(f"[verify_no_node] 插件 zip: {zip_path}")
    if python_exe is None:
        print(f"[verify_no_node] FAIL [env/python] 找不到可用的 Python 解释器: {args.python}")
        return 2
    print(f"[verify_no_node] 冒烟解释器: {python_exe}")

    results, structure_ok = check_zip(zip_path)
    for result in results:
        print(f"{result.status} [{result.check}] {result.detail}")
    if not structure_ok:
        print("[verify_no_node] 汇总: zip 结构检查未通过，跳过解压后的离线冒烟")
        return 1

    extract_root = Path(tempfile.mkdtemp(prefix="freedeckcy-no-node-"))
    keep_extract = False
    try:
        try:
            plugin_root = extract_plugin(zip_path, extract_root)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            keep_extract = True
            print(f"{STATUS_FAIL} [zip/extract] 解压失败: {exc}")
            print(f"[verify_no_node] 汇总: 解压失败；保留临时目录便于排查: {extract_root}")
            return 1
        smoke = run_offline_smoke(plugin_root, extract_root, python_exe)
        print(f"{smoke.status} [{smoke.check}] {smoke.detail}")
        if smoke.status != STATUS_PASS:
            keep_extract = True
            print(f"[verify_no_node] 汇总: 离线冒烟未通过；保留临时目录便于排查: {extract_root}")
            return 1
    finally:
        # 通过时清理临时解压目录；失败时保留（上面已打印路径）供排查。
        if not keep_extract:
            shutil.rmtree(extract_root, ignore_errors=True)

    print("[verify_no_node] 汇总: 全部通过（无 node 包结构 + 解压后离线纯 Python 冒烟）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
