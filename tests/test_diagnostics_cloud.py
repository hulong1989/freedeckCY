"""诊断自检：云实现（FREEDECKCY_CLOUD_IMPL / 纯 Python 模块 / Node）检查。

校验点：
- 新增 check id=cloud_impl，沿用 {id,label,status,detail,fix} 五键，既有 check 不丢失；
- 环境变量 auto/python/node（含别名、非法值）都体现在 detail；
- 纯 Python 模块（cloud_crypto/tianyi_cloud_upload/tianyi_share_resolver）导入失败如实报告；
- auto/python 下缺 Node 只 warn（不 fail）；node 实现缺 Node 为 fail 且说明 node 要求；
- 自检重跑不影响既有 summary 统计；node 路径按 HOME -> ~ 脱敏。

所有用例都通过 monkeypatch 环境变量 / sys.modules / diagnostics_flow._find_cloud_node_binary
控制外部状态，不依赖网络、真实 Node 或真实云模块导入结果。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import types
from types import SimpleNamespace

import pytest

import diagnostics_flow
from tianyi_service import TianyiService
from tianyi_store import TianyiSettings, TianyiStateStore

# 新增 cloud_impl 之前的自检项；既有 id 必须保持稳定（UI/诊断包依赖）。
EXISTING_CHECK_IDS = {
    "plugin",
    "state_dir",
    "download_dir",
    "install_dir",
    "runtime_aria2",
    "runtime_7z",
    "runtime_node",
    "catalog",
    "steam",
    "storage",
    "baidu_qr",
    "tasks",
    "log",
}

CHECK_KEYS = {"id", "label", "status", "detail", "fix"}


def _build_service(tmp_path) -> TianyiService:
    """构造只读自检所需的最小 service（不联网、不碰真实 Steam 目录）。"""
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(tmp_path / "state.json"))
    service.store.settings = TianyiSettings(
        download_dir=str(tmp_path / "downloads"),
        install_dir=str(tmp_path / "installed"),
    )
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path), server_running=False, server_port=0)
    service.catalog = SimpleNamespace(
        entries=[object()],
        platform_counts=lambda: [{"value": "pc", "label": "PC", "count": 1}],
        cover_index_total=0,
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    return service


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """离线 service：Steam 根/日志尾部打桩，避免访问真实环境。"""
    monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")
    monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")
    return _build_service(tmp_path)


def _stub_cloud_modules(monkeypatch, missing=()) -> None:
    """monkeypatch 三个纯 Python 云模块的导入：

    - 默认注入空模块桩（保证“可导入”，不执行真实模块）；
    - missing 中的模块在 sys.modules 里置 None -> importlib.import_module 抛 ImportError，
      模拟插件包缺模块/依赖（真实 import 失败路径）。
    """
    missing_names = set(missing)
    for name in diagnostics_flow._CLOUD_PYTHON_MODULES:
        stub = None if name in missing_names else types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, stub)


def _set_node(monkeypatch, path) -> None:
    """monkeypatch node 解析：path 为 None 时模拟“找不到 node 运行时”。"""
    if path is None:
        monkeypatch.setattr(diagnostics_flow, "_find_cloud_node_binary", lambda root, arch: "")
        return
    monkeypatch.setattr(diagnostics_flow, "_find_cloud_node_binary", lambda root, arch: path)


def _run(service) -> dict:
    return asyncio.run(service.run_diagnostics(include_network=False))


def _cloud_check(result: dict) -> dict:
    matches = [item for item in result["checks"] if item["id"] == "cloud_impl"]
    assert len(matches) == 1, "cloud_impl 自检项应恰好一条"
    return matches[0]


def test_cloud_check_keeps_schema_and_existing_checks(service, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_CLOUD_IMPL", raising=False)
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, "/opt/node/bin/node")

    result = _run(service)
    checks = result["checks"]
    ids = [item["id"] for item in checks]
    assert len(ids) == len(set(ids)), "check id 不应重复"
    assert EXISTING_CHECK_IDS <= set(ids)
    check = _cloud_check(result)
    assert set(check) == CHECK_KEYS
    assert check["label"]
    # summary 必须覆盖全部 check（新增项计入，而不是被漏算）
    assert set(result["summary"]) == {"ok", "warn", "fail", "skip"}
    assert sum(result["summary"].values()) == len(checks)


@pytest.mark.parametrize(
    ("raw_env", "expected_impl"),
    [
        ("auto", "auto"),
        ("python", "python"),
        ("py", "python"),
        ("node", "node"),
        ("nonsense", "auto"),
        ("  ", "auto"),
    ],
)
def test_cloud_impl_env_is_reported(service, monkeypatch, raw_env, expected_impl):
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, "/opt/node/bin/node")
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", raw_env)

    check = _cloud_check(_run(service))
    assert f"FREEDECKCY_CLOUD_IMPL={expected_impl}" in check["detail"]


def test_default_env_reports_auto(service, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_CLOUD_IMPL", raising=False)
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, "/opt/node/bin/node")

    check = _cloud_check(_run(service))
    assert "FREEDECKCY_CLOUD_IMPL=auto" in check["detail"]
    assert "3/3" in check["detail"]
    assert check["status"] == "ok"


@pytest.mark.parametrize("impl", ["auto", "python"])
def test_missing_node_warns_not_fails_for_auto_and_python(service, monkeypatch, impl):
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, None)
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", impl)

    check = _cloud_check(_run(service))
    assert check["status"] == "warn", check
    assert "Node 不可用" in check["detail"]


def test_python_impl_with_node_available_is_ok(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "python")
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, "/opt/node/bin/node")

    check = _cloud_check(_run(service))
    assert check["status"] == "ok"
    assert "不使用 Node" in check["detail"]


def test_node_impl_reports_node_available(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "node")
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, "/opt/node/bin/node")

    check = _cloud_check(_run(service))
    assert check["status"] == "ok"
    assert "需要 Node" in check["detail"]
    assert "/opt/node/bin/node" in check["detail"]


def test_node_impl_without_node_fails_and_reports_requirement(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "node")
    _stub_cloud_modules(monkeypatch)
    _set_node(monkeypatch, None)

    check = _cloud_check(_run(service))
    assert check["status"] == "fail"
    assert "需要 Node" in check["detail"]
    assert "FREEDECKCY_NODE_BIN" in check["fix"]


def test_missing_python_module_is_reported(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    _stub_cloud_modules(monkeypatch, missing=("tianyi_share_resolver",))
    _set_node(monkeypatch, "/opt/node/bin/node")

    check = _cloud_check(_run(service))
    assert "2/3" in check["detail"]
    assert "tianyi_share_resolver" in check["detail"]
    # auto 可回退 Node：降级为 warn，并说明已回退
    assert check["status"] == "warn"
    assert "回退 Node" in check["detail"]


def test_auto_without_python_and_without_node_fails(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    _stub_cloud_modules(monkeypatch, missing=diagnostics_flow._CLOUD_PYTHON_MODULES)
    _set_node(monkeypatch, None)

    check = _cloud_check(_run(service))
    assert check["status"] == "fail"
    assert "0/3" in check["detail"]
    assert "无可用 Node" in check["detail"]


def test_python_impl_missing_modules_fails_even_with_node(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "python")
    _stub_cloud_modules(monkeypatch, missing=diagnostics_flow._CLOUD_PYTHON_MODULES)
    _set_node(monkeypatch, "/opt/node/bin/node")

    check = _cloud_check(_run(service))
    assert check["status"] == "fail"
    assert "不使用 Node" in check["detail"]


def test_cloud_check_redacts_node_path(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "node")
    _stub_cloud_modules(monkeypatch)
    home = os.path.expanduser("~")
    assert home and home != "/", "测试环境需要可脱敏的 HOME"
    node_path = os.path.join(home, "freedeckcy-node-test", "bin", "node")
    _set_node(monkeypatch, node_path)

    check = _cloud_check(_run(service))
    expected = "~" + node_path[len(home):]
    assert expected in check["detail"]
    assert home not in check["detail"]
    assert node_path not in check["detail"]


def test_all_three_python_cloud_modules_are_probed(service, monkeypatch):
    monkeypatch.setenv("FREEDECKCY_CLOUD_IMPL", "auto")
    _set_node(monkeypatch, "/opt/node/bin/node")
    seen = []

    def _fake_probe(name):
        seen.append(name)
        return True, ""

    monkeypatch.setattr(diagnostics_flow, "_probe_cloud_python_module", _fake_probe)
    _run(service)
    assert seen == list(diagnostics_flow._CLOUD_PYTHON_MODULES)
    assert set(seen) == {"cloud_crypto", "tianyi_cloud_upload", "tianyi_share_resolver"}


def test_find_cloud_node_binary_prefers_env_override(tmp_path, monkeypatch):
    fake_node = tmp_path / "bin" / "node"
    fake_node.parent.mkdir(parents=True)
    fake_node.write_text("", encoding="utf-8")
    fake_node.chmod(0o755)
    root = tmp_path / "plugin"
    bundled = root / "defaults" / "runtime" / "node" / "x86_64" / "bin" / "node"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("", encoding="utf-8")
    bundled.chmod(0o755)
    monkeypatch.setenv("FREEDECKCY_NODE_BIN", str(fake_node))

    assert diagnostics_flow._find_cloud_node_binary(str(root), "x86_64") == str(fake_node)


def test_find_cloud_node_binary_uses_bundled_runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_NODE_BIN", raising=False)
    root = tmp_path / "plugin"
    bundled = root / "defaults" / "runtime" / "node" / "aarch64" / "bin" / "node"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("", encoding="utf-8")
    bundled.chmod(0o755)

    assert diagnostics_flow._find_cloud_node_binary(str(root), "aarch64") == str(bundled)


def test_find_cloud_node_binary_falls_back_to_path(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_NODE_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)

    assert diagnostics_flow._find_cloud_node_binary(str(tmp_path), "x86_64") == "/usr/bin/node"


def test_find_cloud_node_binary_missing_returns_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_NODE_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert diagnostics_flow._find_cloud_node_binary(str(tmp_path), "x86_64") == ""


def test_real_cloud_crypto_module_probes_ok():
    """不 mock：cloud_crypto 为纯 stdlib 模块，正常情况下必定可导入。"""
    ok, error = diagnostics_flow._probe_cloud_python_module("cloud_crypto")
    assert ok is True
    assert error == ""


def test_probe_reports_missing_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "freedeckcy_probe_missing_module", None)
    ok, error = diagnostics_flow._probe_cloud_python_module("freedeckcy_probe_missing_module")
    assert ok is False
    assert error.startswith(("ImportError", "ModuleNotFoundError"))
    assert "freedeckcy_probe_missing_module" in error
