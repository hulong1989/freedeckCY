"""Python 3.14 / SteamOS 3.9.8 后端兼容性回归契约。

背景（2026-12-18）：
- Decky Loader 4.0.0（2026-12-16）自带 Python 3.14.8，其 backend pyproject 声明
  ``python>=3.10,<3.15``、``aiohttp ^3.10.11``（poetry.lock 锁定 3.14.5）；
- SteamOS 3.9.8（2026-12-09 最新稳定）上插件后端运行在 Decky 自带 Python 中，
  不依赖 SteamOS 系统 Python；
- 本仓库原来只按 Python 3.12 测试，3.14 实测发现 ``asyncio.iscoroutinefunction``
  已弃用（3.16 移除），且 Decky 4.0 锁定的 aiohttp 3.14.5 对同步路由 handler 与
  字符串 app key 发出弃用告警。这里把修复点钉成离线回归：

1. CI ``python`` job 与 Release ``test`` job 同时覆盖 3.12 基线 + 3.14 运行时；
2. 生产/测试/脚本不 import 3.14 已移除的标准库模块，也不使用 3.14 移除或已弃用的 API；
3. aiohttp 路由全部是协程 handler、app state 用 ``web.AppKey``（3.14.5 无弃用告警）；
4. tarfile 解压显式传 ``filter="data"``（3.14 默认过滤已改为 data）；
5. SteamOS 的 ``/run/user/<uid>`` 会话路径由解析出的目标用户 uid 推导，并走
   runuser / systemctl --user 重启 Steam（不写死 ``/home/deck`` 或旧版路径）。
"""

from __future__ import annotations

import ast
import inspect
import warnings
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = ROOT / ".github" / "workflows"
PYTHON_SOURCE_ROOTS = (ROOT / "py_modules", ROOT / "tests", ROOT / "scripts")

# 3.12/3.13/3.14 陆续从标准库移除的模块（PEP 594 dead batteries、distutils、imp 等）。
REMOVED_STDLIB_MODULES = frozenset(
    {
        "aifc",
        "asynchat",
        "asyncore",
        "audioop",
        "binhex",
        "cgi",
        "cgitb",
        "chunk",
        "crypt",
        "distutils",
        "formatter",
        "imghdr",
        "imp",
        "lib2to3",
        "macpath",
        "mailcap",
        "msilib",
        "nis",
        "nntplib",
        "ossaudiodev",
        "parser",
        "pipes",
        "pkg_resources",
        "smtpd",
        "sndhdr",
        "spwd",
        "sunau",
        "symbol",
        "telnetlib",
        "uu",
        "xdrlib",
    }
)

# 3.14 移除 / 行为变化 / 已弃用（3.16 移除）的 API，按 import 后的完整点分名匹配。
REMOVED_OR_BROKEN_APIS = frozenset(
    {
        # asyncio: 3.14 移除 child watcher 体系，get_event_loop 不再隐式创建 loop；
        # iscoroutinefunction 与 policy 体系 3.14 弃用、3.16 移除。
        "asyncio.get_event_loop",
        "asyncio.get_child_watcher",
        "asyncio.set_child_watcher",
        "asyncio.AbstractChildWatcher",
        "asyncio.FastChildWatcher",
        "asyncio.MultiLoopChildWatcher",
        "asyncio.PidfdChildWatcher",
        "asyncio.SafeChildWatcher",
        "asyncio.ThreadedChildWatcher",
        "asyncio.iscoroutinefunction",
        "asyncio.get_event_loop_policy",
        "asyncio.set_event_loop_policy",
        "asyncio.AbstractEventLoopPolicy",
        "asyncio.DefaultEventLoopPolicy",
        "asyncio.coroutine",
        # 3.14 移除
        "pkgutil.get_loader",
        "pkgutil.find_loader",
        "ast.Str",
        "ast.Bytes",
        "ast.Num",
        "ast.NameConstant",
        "ast.Ellipsis",
        "urllib.parse.Quoter",
        "urllib.request.URLopener",
        "urllib.request.FancyURLopener",
        "sqlite3.version",
        "sqlite3.version_info",
        "typing.io",
        "typing.re",
    }
)

WORKFLOW_MATRIX_CASES = (("ci.yml", "python"), ("release.yml", "test"))


def _python_sources() -> list[Path]:
    files = [ROOT / "main.py"]
    for root in PYTHON_SOURCE_ROOTS:
        files.extend(sorted(root.rglob("*.py")))
    return files


def _parse(path: Path) -> ast.AST:
    # 个别历史文件（如 py_modules/__init__.py）带 UTF-8 BOM，ast.parse 前需用 utf-8-sig 读入。
    return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """把 import 绑定的名字映射回 ``模块.属性`` 形式的完整点分名。"""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                # ``import urllib.parse`` 绑定的是顶层 ``urllib``，不是 ``urllib.parse``。
                aliases[bound] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _dotted_name(node: ast.AST, aliases: dict[str, str]) -> str | None:
    attrs: list[str] = []
    while isinstance(node, ast.Attribute):
        attrs.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    base = aliases.get(node.id, node.id)
    return ".".join([base, *reversed(attrs)])


def _removed_module_imports(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in REMOVED_STDLIB_MODULES:
                    found.append((top, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue
            top = node.module.split(".")[0]
            if top in REMOVED_STDLIB_MODULES:
                found.append((top, node.lineno))
    return found


def _removed_api_uses(tree: ast.AST) -> list[tuple[str, int]]:
    aliases = _import_aliases(tree)
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        dotted: str | None = None
        if isinstance(node, ast.Attribute):
            dotted = _dotted_name(node, aliases)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            dotted = aliases.get(node.id)
        if dotted in REMOVED_OR_BROKEN_APIS:
            found.append((dotted, getattr(node, "lineno", 0)))
    return found


def _format_violations(violations: list[tuple[Path, str, int]]) -> list[str]:
    return [f"{path.relative_to(ROOT)}:{lineno}: {name}" for path, name, lineno in violations]


# ---------------------------------------------------------------------------
# 1. CI / Release 矩阵：3.12 基线 + 3.14 运行时
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("workflow_name", "job_id"), WORKFLOW_MATRIX_CASES)
def test_workflow_python_matrix_covers_312_and_314(workflow_name: str, job_id: str) -> None:
    workflow = yaml.safe_load((WORKFLOW_DIR / workflow_name).read_text(encoding="utf-8"))
    job = workflow["jobs"][job_id]

    assert job["strategy"]["matrix"]["python-version"] == ["3.12", "3.14"]
    assert job["strategy"]["fail-fast"] is False
    assert "matrix.python-version" in job["name"]

    setup_steps = [
        step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert len(setup_steps) == 1
    setup_with = setup_steps[0]["with"]
    assert setup_with["python-version"] == "${{ matrix.python-version }}"
    assert setup_with["cache"] == "pip"
    assert setup_with["cache-dependency-path"] == "requirements-dev.txt"


@pytest.mark.parametrize(("workflow_name", "job_id"), WORKFLOW_MATRIX_CASES)
def test_workflow_lint_runs_once_on_312_baseline(workflow_name: str, job_id: str) -> None:
    workflow = yaml.safe_load((WORKFLOW_DIR / workflow_name).read_text(encoding="utf-8"))
    job = workflow["jobs"][job_id]

    lint_steps = [step for step in job["steps"] if "ruff check" in str(step.get("run", ""))]
    assert len(lint_steps) == 1
    assert lint_steps[0].get("if") == "matrix.python-version == '3.12'"
    lint_run = str(lint_steps[0]["run"])
    assert "mypy" in lint_run

    # 3.14 也要真实跑 pytest 与 compileall，而不是只做 lint。
    for keyword in ("pytest -q", "compileall"):
        matching = [step for step in job["steps"] if keyword in str(step.get("run", ""))]
        assert matching, f"{workflow_name}:{job_id} 缺少 {keyword} 步骤"
        assert all(not step.get("if") for step in matching)


def test_release_still_gated_on_test_job_and_tag_trigger() -> None:
    workflow = yaml.safe_load((WORKFLOW_DIR / "release.yml").read_text(encoding="utf-8"))
    # test 现在是 3.12/3.14 矩阵；package 仍 needs test + ui，即 3.14 是发布硬门禁。
    assert workflow["jobs"]["package"]["needs"] == ["test", "ui"]
    # 发布语义 / tag 规则保持不变（release.yml 的 "on" 带引号，按字符串解析）。
    assert workflow["on"]["push"]["tags"] == ["v*"]


# ---------------------------------------------------------------------------
# 2. 静态审计：3.14 已移除模块 / 移除或弃用 API
# ---------------------------------------------------------------------------


def test_no_removed_stdlib_modules_imported() -> None:
    violations: list[tuple[Path, str, int]] = []
    for path in _python_sources():
        for name, lineno in _removed_module_imports(_parse(path)):
            violations.append((path, name, lineno))
    assert _format_violations(violations) == []


def test_no_removed_or_deprecated_314_apis_used() -> None:
    violations: list[tuple[Path, str, int]] = []
    for path in _python_sources():
        for name, lineno in _removed_api_uses(_parse(path)):
            violations.append((path, name, lineno))
    assert _format_violations(violations) == []


# ---------------------------------------------------------------------------
# 3. aiohttp 3.14（Decky 4.0 锁定版本）用法回归
# ---------------------------------------------------------------------------


def test_aiohttp_routes_use_coroutine_handlers() -> None:
    """aiohttp 3.14 起注册同步 handler 会报 “Bare functions are deprecated”。"""
    from aiohttp import web

    import server_manager

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = web.Application()
        server_manager.setup_main_server_routes(app, object())
        routes = [route for route in app.router.routes() if getattr(route, "resource", None)]

    assert routes, "未注册任何 aiohttp 路由"
    bad = [
        f"{route.method} {route.resource.canonical} -> {route.handler!r}"
        for route in routes
        if not inspect.iscoroutinefunction(route.handler)
    ]
    assert bad == []
    bare_warnings = [str(item.message) for item in caught if "Bare functions" in str(item.message)]
    assert bare_warnings == []


def test_plugin_app_state_uses_app_key_without_warning() -> None:
    """aiohttp 3.14 对字符串 app key 发 NotAppKeyWarning，改用 web.AppKey。"""
    from aiohttp import web

    import server_manager

    key = server_manager._PLUGIN_STATE_KEY
    assert isinstance(key, web.AppKey)
    assert "plugin_state" in repr(key)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = web.Application()
        app[key] = object()

    assert [str(item.message) for item in caught if "AppKey" in type(item.message).__name__] == []


# ---------------------------------------------------------------------------
# 4. tarfile：3.14 默认解压过滤改为 data，必须显式声明
# ---------------------------------------------------------------------------


def test_tar_extraction_passes_explicit_data_filter() -> None:
    source = (ROOT / "py_modules" / "install_post_flow.py").read_text(encoding="utf-8-sig")
    tree = ast.parse(source)
    safe_extract = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_safe_extract_tar"
    )
    filters: list[object] = []
    for node in ast.walk(safe_extract):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "extractall":
            for keyword in node.keywords:
                if keyword.arg == "filter" and isinstance(keyword.value, ast.Constant):
                    filters.append(keyword.value.value)
    assert "data" in filters, "tarfile.extractall 必须显式传 filter='data'"


# ---------------------------------------------------------------------------
# 5. SteamOS 3.9.8：/run/user/<uid> 会话路径随目标用户 uid 变化
# ---------------------------------------------------------------------------


def _patch_restart_steam_env(monkeypatch: pytest.MonkeyPatch, *, current_uid: int) -> list:
    import main

    monkeypatch.setattr(
        main,
        "resolve_runtime_user",
        lambda: {"name": "deck", "uid": 1000, "home": "/home/deck", "source": "test"},
    )
    monkeypatch.setattr(main.os, "geteuid", lambda: current_uid)
    monkeypatch.setattr(main.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(main.os.path, "isfile", lambda path: True)

    calls: list = []

    class _Completed:
        returncode = 0
        stdout = ""

    def _fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return _Completed()

    monkeypatch.setattr(main.subprocess, "run", _fake_run)
    return calls


def test_restart_steam_as_deck_user_uses_uid_runtime_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    import main

    calls = _patch_restart_steam_env(monkeypatch, current_uid=1000)

    result = main.Plugin()._restart_steam_best_effort()

    assert result["ok"] is True
    assert result["method"] == "systemctl-user"
    assert result["uid"] == 1000
    command, kwargs = calls[0]
    assert command[0].endswith("/systemctl")
    assert command[1:] == ["--user", "restart", "steam-launcher.service"]
    env = kwargs["env"]
    assert env["HOME"] == "/home/deck"
    assert env["USER"] == "deck"
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"


def test_restart_steam_from_root_switches_to_target_user_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main

    calls = _patch_restart_steam_env(monkeypatch, current_uid=0)

    result = main.Plugin()._restart_steam_best_effort()

    assert result["ok"] is True
    assert result["method"] == "runuser"
    command, kwargs = calls[0]
    assert command[:3] == ["/usr/bin/runuser", "-u", "deck"]
    assert command[3] == "--"
    assert "XDG_RUNTIME_DIR=/run/user/1000" in command
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus" in command
    assert "HOME=/home/deck" in command
    # 父进程（root）环境只用于 runuser 本身，不代表目标会话的环境。
    assert isinstance(kwargs["env"], dict)
