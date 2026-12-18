"""scripts/check_store_compatibility.py 的离线测试。

全部用例在 pytest 的 tmp_path 里构造最小「兼容」仓库；不联网、不读写真实仓库。
只有在 `test_real_repo_passes` 等少数用例里才只读地对真实仓库跑一遍检查。
"""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_store_compatibility.py"

# 与 checker 期望保持一致（真实仓库的 URL）。
BANNER_URL = "https://raw.githubusercontent.com/hulong1989/freedeckCY/main/docs/store-banner.png"

BASE_LICENSE = """BSD 3-Clause License

Copyright (c) 2024-2026, freedeckCY contributors
Original Copyright (c) 2022-2024, Steam Deck Homebrew

All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS".
"""

BASE_README = """# freedeckCY

Fork of [Freedeck](https://github.com/panyiwei-home/Freedeck).
Source: https://github.com/hulong1989/freedeckCY

This project is licensed under BSD 3-Clause; see LICENSE.

Third-party notices: THIRD_PARTY_NOTICES.md
Store submission checklist: docs/STORE_SUBMISSION.md
"""

FLAT_MODULES = (
    "aria2_manager.py",
    "seven_zip_manager.py",
    "tianyi_client.py",
    "save_manifest.py",
    "tianyi_http.py",
    "catalog_flow.py",
    "game_catalog.py",
    "diagnostics_flow.py",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("check_store_compatibility", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def compat():
    return _load_module()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def make_png(width: int = 1280, height: int = 720, pad: int = 2048) -> bytes:
    """纯标准库构造合法 PNG（灰度 8-bit），默认带 padding 让文件 >1KB。"""
    raw = b"\x00" * (height * (width + 1))
    data = b"\x89PNG\r\n\x1a\n"
    data += _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
    data += _chunk(b"IDAT", zlib.compress(raw))
    if pad:
        data += _chunk(b"tEXt", b"Comment\x00" + b"x" * pad)
    data += _chunk(b"IEND", b"")
    return data


def _make_repo(
    root: Path,
    *,
    plugin: dict | None = None,
    package: dict | None = None,
    license_text: str = BASE_LICENSE,
    readme: str = BASE_README,
    gitignore: str = "node_modules/\ndefaults/runtime/\n",
    lockfile: str | None = "lockfileVersion: '9.0'\npackages: {}\n",
    with_banner: bool = True,
) -> Path:
    """构造满足所有文件级检查（除已知 policy WARN 外）的最小仓库。"""
    if plugin is None:
        plugin = {
            "name": "freedeckCY",
            "author": "Panyiwei",
            "flags": [],
            "api_version": 1,
            "publish": {
                "tags": ["downloader", "cloud", "utility"],
                "description": "Steam Deck 游戏库：云存档、模拟器与自动更新。",
                "image": BANNER_URL,
            },
        }
    if package is None:
        package = {
            "name": "freedeckcy",
            "version": "0.58.25",
            "license": "BSD-3-Clause",
            "scripts": {"build": "rollup -c"},
        }
    _write(root / "plugin.json", json.dumps(plugin, ensure_ascii=False))
    _write(root / "package.json", json.dumps(package, ensure_ascii=False))
    _write(root / "LICENSE", license_text)
    _write(root / "README.md", readme)
    _write(root / ".gitignore", gitignore)
    if lockfile is not None:
        _write(root / "pnpm-lock.yaml", lockfile)
    _write(root / "dist" / "index.js", "console.log('stub');\n")
    _write(root / "THIRD_PARTY_NOTICES.md", "third-party notices stub\n")
    _write(root / "docs" / "STORE_SUBMISSION.md", "store submission stub\n")
    if with_banner:
        (root / "docs").mkdir(parents=True, exist_ok=True)
        (root / "docs" / "store-banner.png").write_bytes(make_png())

    # 结构检查：无 backend/、有 node_fallback、无 defaults.txt。
    _write(root / "py_modules" / "store_paths.py", 'DEFAULTS_DIR = "defaults"\n')
    for name in FLAT_MODULES:
        _write(root / "py_modules" / name, "import store_paths  # stub\n")
    for name in ("tianyi_share_resolver.js", "tianyi_cloud_upload.js", "tianyi_cloud_upload.cjs"):
        _write(root / "py_modules" / "node_fallback" / name, "// stub\n")
    return root


def _rerun_json(compat, capsys, *args: str) -> tuple[int, dict]:
    code = compat.main(["--json", *args])
    out = capsys.readouterr().out
    payload = json.loads(out)
    return code, payload


def _statuses(compat, root: Path) -> dict[str, str]:
    return {r.id: r.status for r in compat.run_checks(root)}


def _ids(compat, root: Path) -> set[str]:
    return set(_statuses(compat, root))


# ---------------------------------------------------------------------------
# 基线：最小兼容仓库 & 真实仓库
# ---------------------------------------------------------------------------


def test_minimal_repo_passes_all_file_checks(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    results = compat.run_checks(root)
    summary = compat.summarize(results)
    assert summary["fail"] == 0, [r for r in results if r.status == "FAIL"]
    statuses = {r.id: r.status for r in results}
    for check_id in (
        "plugin_json",
        "plugin_metadata",
        "plugin_publish",
        "plugin_store_image",
        "store_banner",
        "package_json",
        "dist_index",
        "license_file",
        "license_consistent",
        "license_original_copyright",
        "readme_license_source",
        "readme_store_links",
        "gitignore",
        "pnpm_lockfile",
        "backend_layout",
        "defaults_placeholder",
        "flattened_defaults",
        "policy_secret_scan",
        "policy_privacy_scan",
        "policy_piracy",
        "store_docs",
    ):
        assert statuses[check_id] == "PASS", (check_id, [r for r in results if r.id == check_id])
    # 没有默认 runtime / 没有 .git 时，runtime 项只警告、不阻断。
    assert statuses["runtime_local"] == "WARN"
    assert statuses["store_build_runtime"] == "WARN"
    assert statuses["runtime_tracked"] == "WARN"
    # AI/LLM 是人工政策项：永远只警告。
    assert statuses["policy_ai_llm"] == "WARN"


def test_real_repo_passes_and_still_warns_policy(compat) -> None:
    """真实仓库（本次适配后的状态）文件级 0 FAIL；政策/运行时项仍为 WARN。"""
    results = compat.run_checks(REPO_ROOT)
    summary = compat.summarize(results)
    assert summary["fail"] == 0, [r for r in results if r.status == "FAIL"]
    statuses = {r.id: r.status for r in results}
    assert statuses["plugin_store_image"] == "PASS"
    assert statuses["store_banner"] == "PASS"
    assert statuses["backend_layout"] == "PASS"
    assert statuses["defaults_placeholder"] == "PASS"
    assert statuses["flattened_defaults"] == "PASS"
    assert statuses["policy_piracy"] == "WARN"
    assert statuses["policy_ai_llm"] == "WARN"
    assert statuses["policy_root_scan"] == "WARN"
    assert statuses["store_build_runtime"] == "WARN"
    assert 0 < summary["warn"] < 100


def test_all_check_ids_are_unique(compat) -> None:
    ids = [r.id for r in compat.run_checks(REPO_ROOT)]
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------------------
# plugin.json / banner
# ---------------------------------------------------------------------------


def test_plugin_api_version_must_be_1(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    data["api_version"] = 2
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    statuses = _statuses(compat, root)
    assert statuses["plugin_metadata"] == "FAIL"


@pytest.mark.parametrize("flag", ["root", "_root", "ROOT"])
def test_plugin_flags_must_not_request_root(compat, tmp_path: Path, flag: str) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    data["flags"] = [flag]
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    results = compat.run_checks(root)
    metadata = next(r for r in results if r.id == "plugin_metadata")
    assert metadata.status == "FAIL"
    assert "root" in metadata.detail
    assert compat.summarize(results)["fail"] >= 1


def test_plugin_missing_required_fields(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    data.pop("author")
    data["publish"].pop("tags")
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    statuses = _statuses(compat, root)
    assert statuses["plugin_metadata"] == "FAIL"
    assert statuses["plugin_publish"] == "FAIL"


def test_plugin_invalid_json_and_missing_file(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    (root / "plugin.json").write_text("{not json", encoding="utf-8")
    assert _statuses(compat, root)["plugin_json"] == "FAIL"

    (root / "plugin.json").unlink()
    statuses = _statuses(compat, root)
    assert statuses["plugin_json"] == "FAIL"
    assert "plugin_metadata" not in statuses  # 提前返回，不再重复报 FAIL


def test_plugin_image_url_must_match_banner(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    data["publish"]["image"] = "https://example.com/other.png"
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    statuses = _statuses(compat, root)
    assert statuses["plugin_store_image"] == "FAIL"
    assert statuses["plugin_publish"] == "PASS"

    data["publish"]["image"] = ""
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    statuses = _statuses(compat, root)
    assert statuses["plugin_publish"] == "FAIL"
    assert statuses["plugin_store_image"] == "FAIL"


def test_banner_missing_wrong_size_and_not_png(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    banner = root / "docs" / "store-banner.png"

    banner.write_bytes(make_png(640, 360))
    assert _statuses(compat, root)["store_banner"] == "FAIL"

    banner.write_bytes(b"this is not a png file at all")
    assert _statuses(compat, root)["store_banner"] == "FAIL"

    # 只有 PNG 签名 + IHDR 的 24 字节文件：尺寸对，但过小，应判失败。
    raw = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 1280, 720, 8, 0, 0, 0, 0)
    banner.write_bytes(raw)
    detail = next(r.detail for r in compat.run_checks(root) if r.id == "store_banner")
    assert "过小" in detail

    banner.unlink()
    assert _statuses(compat, root)["store_banner"] == "FAIL"


def test_banner_too_large_fails(compat, tmp_path: Path, monkeypatch) -> None:
    root = _make_repo(tmp_path / "repo")
    monkeypatch.setattr(compat, "BANNER_MAX_BYTES", 100)
    statuses = _statuses(compat, root)
    assert statuses["store_banner"] == "FAIL"


# ---------------------------------------------------------------------------
# package.json / LICENSE / README / dist
# ---------------------------------------------------------------------------


def test_package_requires_version_name_license_and_build_script(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    data["scripts"] = {}
    _write(root / "package.json", json.dumps(data, ensure_ascii=False))
    results = compat.run_checks(root)
    assert next(r for r in results if r.id == "package_json").status == "FAIL"

    data = {"name": "", "version": "1.0.0", "license": "BSD-3-Clause", "scripts": {"build": "x"}}
    _write(root / "package.json", json.dumps(data, ensure_ascii=False))
    assert _statuses(compat, root)["package_json"] == "FAIL"


def test_license_placeholder_and_mismatch_fail(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(
        root / "LICENSE",
        BASE_LICENSE.replace("2024-2026, freedeckCY contributors", "2024, Hypothetical Plugin Developer"),
    )
    assert _statuses(compat, root)["license_consistent"] == "FAIL"

    _write(root / "LICENSE", BASE_LICENSE)
    data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    data["license"] = "MIT"
    _write(root / "package.json", json.dumps(data, ensure_ascii=False))
    assert _statuses(compat, root)["license_consistent"] == "FAIL"

    (root / "LICENSE").unlink()
    statuses = _statuses(compat, root)
    assert statuses["license_file"] == "FAIL"
    assert statuses["license_consistent"] == "FAIL"


def test_license_missing_template_original_is_warning(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(root / "LICENSE", BASE_LICENSE.replace("Original Copyright (c) 2022-2024, Steam Deck Homebrew\n", ""))
    results = compat.run_checks(root)
    by_id = {r.id: r for r in results}
    assert by_id["license_original_copyright"].status == "WARN"
    assert compat.summarize(results)["fail"] == 0


def test_readme_requires_license_and_source_attribution(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(root / "README.md", "# freedeckCY\n\nNo attribution here.\n")
    results = compat.run_checks(root)
    assert next(r for r in results if r.id == "readme_license_source").status == "FAIL"

    # 有 license 但缺上游来源/仓库地址，也 FAIL。
    _write(root / "README.md", "Licensed under BSD 3-Clause, see LICENSE.\n")
    assert _statuses(compat, root)["readme_license_source"] == "FAIL"

    # license + 来源都有，但没链接新文档：只警告。
    _write(
        root / "README.md",
        "# freedeckCY\nFork of Freedeck. https://github.com/hulong1989/freedeckCY\nBSD 3-Clause, see LICENSE.\n",
    )
    results = compat.run_checks(root)
    assert next(r for r in results if r.id == "readme_license_source").status == "PASS"
    assert next(r for r in results if r.id == "readme_store_links").status == "WARN"
    assert compat.summarize(results)["fail"] == 0


def test_dist_missing_or_empty_fails(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    (root / "dist" / "index.js").write_text("", encoding="utf-8")
    assert _statuses(compat, root)["dist_index"] == "FAIL"
    (root / "dist" / "index.js").unlink()
    assert _statuses(compat, root)["dist_index"] == "FAIL"


# ---------------------------------------------------------------------------
# .gitignore / lockfile / 结构
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "node_modules/\n",
        "defaults/runtime/\n",
        "# comment\n",
        "",
    ],
)
def test_gitignore_missing_either_rule_fails(compat, tmp_path: Path, content: str) -> None:
    root = _make_repo(tmp_path / "repo", gitignore=content)
    assert _statuses(compat, root)["gitignore"] == "FAIL"


def test_gitignore_accepts_leading_slashes_and_comments(compat, tmp_path: Path) -> None:
    root = _make_repo(
        tmp_path / "repo",
        gitignore="# deps\n/node_modules/\n\n/ defaults is below\ndefaults/runtime\n",
    )
    assert _statuses(compat, root)["gitignore"] == "PASS"


def test_lockfile_must_exist_and_be_v9(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    assert _statuses(compat, root)["pnpm_lockfile"] == "PASS"

    _write(root / "pnpm-lock.yaml", "lockfileVersion: '6.0'\n")
    assert _statuses(compat, root)["pnpm_lockfile"] == "FAIL"

    (root / "pnpm-lock.yaml").unlink()
    assert _statuses(compat, root)["pnpm_lockfile"] == "FAIL"


def test_backend_dir_without_dockerfile_is_a_build_blocker(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(root / "backend" / "legacy.js", "// legacy\n")
    result = next(r for r in compat.run_checks(root) if r.id == "backend_layout")
    assert result.status == "FAIL"
    assert "Dockerfile" in result.detail
    assert "node_fallback" in result.detail

    _write(root / "backend" / "Dockerfile", "FROM scratch\n")
    result = next(r for r in compat.run_checks(root) if r.id == "backend_layout")
    assert result.status == "WARN"


def test_node_fallback_missing_is_warning(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    (root / "py_modules" / "node_fallback" / "tianyi_share_resolver.js").unlink()
    results = compat.run_checks(root)
    result = next(r for r in results if r.id == "backend_layout")
    assert result.status == "WARN"
    assert compat.summarize(results)["fail"] == 0


def test_defaults_placeholder_is_removed(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    assert _statuses(compat, root)["defaults_placeholder"] == "PASS"
    _write(root / "defaults" / "defaults.txt", "template placeholder\n")
    assert _statuses(compat, root)["defaults_placeholder"] == "FAIL"


def test_flattened_defaults_helper_and_modules_required(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    assert _statuses(compat, root)["flattened_defaults"] == "PASS"

    # 某个 defaults 资源读取模块不回退 → FAIL
    _write(root / "py_modules" / "aria2_manager.py", "print('no helper')\n")
    assert _statuses(compat, root)["flattened_defaults"] == "FAIL"

    _write(root / "py_modules" / "aria2_manager.py", "import store_paths  # stub\n")
    (root / "py_modules" / "store_paths.py").unlink()
    assert _statuses(compat, root)["flattened_defaults"] == "FAIL"


# ---------------------------------------------------------------------------
# 政策 / 隐私扫描：永远只是 WARN，不阻断退出码
# ---------------------------------------------------------------------------


def test_policy_piracy_is_warning_not_failure(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    readme = (root / "README.md").read_text(encoding="utf-8")
    _write(root / "README.md", readme + "\n本项目属于盗版资源分发。\n")
    results = compat.run_checks(root)
    assert next(r for r in results if r.id == "policy_piracy").status == "WARN"
    assert compat.summarize(results)["fail"] == 0


def test_policy_root_secret_privacy_scans_only_warn(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(
        root / "main.py",
        'import os\n'
        'subprocess.run(["sudo", "systemctl", "restart", "x"])\n'
        'TOKEN = "abcdef0123456789abcdef0123456789"\n'
        'HOME = "/home/alice/secret"\n'
        'MAIL = "alice@example.com"\n',
    )
    results = compat.run_checks(root)
    by_id = {r.id: r for r in results}
    assert by_id["policy_root_scan"].status == "WARN"
    assert by_id["policy_secret_scan"].status == "WARN"
    assert by_id["policy_privacy_scan"].status == "WARN"
    assert compat.summarize(results)["fail"] == 0
    assert "main.py" in by_id["policy_root_scan"].detail


def test_privacy_scan_allows_default_deck_paths(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(root / "main.py", 'DEFAULT_DIR = "/home/deck/Downloads"\n')
    assert _statuses(compat, root)["policy_privacy_scan"] == "PASS"

    _write(root / "main.py", 'DEFAULT_DIR = "/home/alice/Downloads"\n')
    assert _statuses(compat, root)["policy_privacy_scan"] == "WARN"


def test_policy_catalog_and_self_update_warnings(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    _write(
        root / "py_modules" / "config.py",
        '_BUILTIN_CATALOG_DATA = "AAAA"\nimport base64\nbase64.b64decode(_BUILTIN_CATALOG_DATA)\n',
    )
    _write(root / "py_modules" / "update_flow.py", 'LATEST = base + "/api/update/latest"\n')
    by_id = {r.id: r for r in compat.run_checks(root)}
    assert by_id["policy_catalog_transport"].status == "WARN"
    assert by_id["policy_self_update"].status == "WARN"
    assert compat.summarize(list(by_id.values()))["fail"] == 0


# ---------------------------------------------------------------------------
# CLI / --json / 退出码
# ---------------------------------------------------------------------------


def test_cli_json_output_shape(compat, tmp_path: Path, capsys) -> None:
    root = _make_repo(tmp_path / "repo")
    code, payload = _rerun_json(compat, capsys, "--repo", str(root))
    assert code == 0
    assert payload["repo"] == str(root.resolve())
    assert payload["ok"] is True
    assert payload["strict"] is False
    assert payload["summary"]["fail"] == 0
    assert payload["summary"]["pass"] + payload["summary"]["warn"] == len(payload["checks"])
    for item in payload["checks"]:
        assert set(item) == {"id", "category", "status", "detail"}
        assert item["status"] in {"PASS", "FAIL", "WARN"}


def test_cli_json_failure_exit_code_and_ok_false(compat, tmp_path: Path, capsys) -> None:
    root = _make_repo(tmp_path / "repo")
    data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    data["api_version"] = 3
    _write(root / "plugin.json", json.dumps(data, ensure_ascii=False))
    code, payload = _rerun_json(compat, capsys, "--repo", str(root))
    assert code == 1
    assert payload["ok"] is False
    assert payload["summary"]["fail"] >= 1


def test_cli_strict_turns_warning_into_exit_1(compat, tmp_path: Path, capsys) -> None:
    root = _make_repo(tmp_path / "repo")
    code, payload = _rerun_json(compat, capsys, "--repo", str(root), "--strict")
    assert code == 1
    assert payload["ok"] is False
    assert payload["summary"]["fail"] == 0
    assert payload["summary"]["warn"] > 0
    assert payload["strict"] is True


def test_cli_text_output_and_missing_repo(compat, tmp_path: Path, capsys) -> None:
    root = _make_repo(tmp_path / "repo")
    assert compat.main(["--repo", str(root)]) == 0
    out = capsys.readouterr().out
    assert "PASS [plugin_json]" in out
    assert "WARN [policy_ai_llm]" in out
    assert "汇总:" in out

    assert compat.main(["--repo", str(tmp_path / "does-not-exist")]) == 2
    assert "不存在" in capsys.readouterr().err


def test_docs_check_warns_when_new_docs_missing(compat, tmp_path: Path) -> None:
    root = _make_repo(tmp_path / "repo")
    (root / "docs" / "STORE_SUBMISSION.md").unlink()
    results = compat.run_checks(root)
    result = next(r for r in results if r.id == "store_docs")
    assert result.status == "WARN"
    assert compat.summarize(results)["fail"] == 0
