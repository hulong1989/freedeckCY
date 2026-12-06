"""模拟器环境修复中心：安装/BIOS/固件/keys/存档探测与修复计划（全离线）。

覆盖：
  - 全部支持平台的缺失 / 已安装状态（managed / env / flatpak / system）；
  - 注入 fake Flatpak（测试不访问真实 Flatpak、不执行任何命令、不写文件）；
  - BIOS / 固件 / keys 的缺失、已暂存未部署、已部署；
  - 存档目录探测，版本探测与版本不一致告警；
  - build_repair_plan 的安全动作（install / open / copy / write_config）；
  - 未知平台、非法路径、非法注入参数；
  - emulator_manager 导入失败时的内置回退表。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import emulator_health

# 平台 -> emulator_manager 状态目录名（复用运行时注册表；导入失败时回退）。
_STATE_KEY_FALLBACK = {
    "gba": "gba",
    "psp": "psp",
    "nds": "nds",
    "ps1": "duckstation",
    "fc": "mesen",
    "md": "mesen",
    "3ds": "azahar",
    "ps2": "pcsx2",
    "ps3": "rpcs3",
    "switch": "eden",
}

EXPECTED_PLATFORMS = (
    "pc",
    "gba",
    "psp",
    "nds",
    "ps1",
    "fc",
    "md",
    "3ds",
    "ps2",
    "ps3",
    "switch",
)

# (platform, emulator, bios_required, firmware_required, keys_required)
MISSING_CASES = (
    ("gba", "mGBA", False, False, False),
    ("psp", "PPSSPP", False, False, False),
    ("nds", "melonDS", False, False, False),
    ("ps1", "DuckStation", True, False, False),
    ("fc", "Mesen2", False, False, False),
    ("md", "Mesen2", False, False, False),
    ("3ds", "Azahar", False, True, False),
    ("ps2", "PCSX2", True, False, False),
    ("ps3", "RPCS3", False, True, False),
    ("switch", "Eden", False, True, True),
)


def _state_key(platform: str) -> str:
    try:
        import emulator_manager

        spec = emulator_manager.get_spec(platform)
    except Exception:  # pragma: no cover - 依赖缺失时用回退表
        spec = None
    key = str(getattr(spec, "state_key", "") or "").strip() if spec is not None else ""
    return key or _STATE_KEY_FALLBACK.get(platform, platform)


def _no_flatpak():
    return []


def _no_which(name):
    return None


class Env:
    """临时 HOME + freedeckCY 数据目录 + emulator 安装根的测试环境。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.send = root / "freedeckCY"
        self.emulators = self.send / "emulators"
        self.home.mkdir(parents=True, exist_ok=True)
        self.emulators.mkdir(parents=True, exist_ok=True)

    def kwargs(self, **overrides):
        values = {
            "flatpak_lister": _no_flatpak,
            "which": _no_which,
            "home": str(self.home),
            "send_dir": str(self.send),
            "env": {},
            "arch": "x86_64",
        }
        values.update(overrides)
        return values

    def install(self, platform: str, *, layout: str = "apprun", arch: str = "x86_64") -> Path:
        root = self.emulators / _state_key(platform) / arch
        root.mkdir(parents=True, exist_ok=True)
        if layout == "apprun":
            (root / "AppRun").write_text("#!/bin/sh\n", encoding="utf-8")
        elif layout == "squashfs":
            appdir = root / "squashfs-root"
            (appdir / "usr" / "bin").mkdir(parents=True, exist_ok=True)
            (appdir / "AppRun").write_text("#!/bin/sh\n", encoding="utf-8")
            (appdir / "usr" / "bin" / "emu").write_text("bin", encoding="utf-8")
        elif layout == "appimage":
            (root / f"{platform}-x86_64.AppImage").write_text("elf", encoding="utf-8")
        else:  # pragma: no cover - 参数错误直接失败
            raise AssertionError(f"未知 layout: {layout}")
        return root

    def home_file(self, relative: str, content: str = "x") -> Path:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def home_dir(self, relative: str) -> Path:
        path = self.home / relative
        path.mkdir(parents=True, exist_ok=True)
        return path

    def send_file(self, relative: str, content: str = "x") -> Path:
        path = self.send / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def send_dir(self, relative: str) -> Path:
        path = self.send / relative
        path.mkdir(parents=True, exist_ok=True)
        return path

    def snapshot(self):
        rows = []
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for name in filenames:
                path = os.path.join(dirpath, name)
                rows.append((path, os.path.getsize(path)))
        return sorted(rows)


def _codes(report):
    return {str(issue.get("code")): issue for issue in report.get("issues") or []}


def _types(plan):
    return [str(action.get("type")) for action in plan.get("actions") or []]


def _assert_issue_shape(report):
    for issue in report.get("issues") or []:
        assert set(issue) == {"code", "severity", "message", "fix"}
        assert issue["severity"] in {"error", "warning", "info"}
        assert issue["message"] and issue["fix"]


# ---------------------------------------------------------------------------
# 平台表 / 总体报告
# ---------------------------------------------------------------------------


def test_supported_platforms_contract():
    assert emulator_health.SUPPORTED_PLATFORMS == EXPECTED_PLATFORMS
    assert emulator_health.supported_platforms() == EXPECTED_PLATFORMS
    assert emulator_health.EMULATOR_PLATFORMS == EXPECTED_PLATFORMS[1:]


def test_platform_name_case_and_space_insensitive(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform(" GBA ", **env.kwargs())
    assert report["platform"] == "gba"
    assert report["emulator"] == "mGBA"


def test_check_all_default_platforms_and_totals(tmp_path):
    env = Env(tmp_path)
    result = emulator_health.check_all(**env.kwargs())
    assert [item["platform"] for item in result["items"]] == list(EXPECTED_PLATFORMS)
    assert result["totals"]["total"] == len(EXPECTED_PLATFORMS)
    assert result["totals"]["installed"] == 1  # 仅 pc 原生
    assert result["totals"]["ok"] == 1
    assert result["totals"]["needs_repair"] == len(EXPECTED_PLATFORMS) - 1
    assert result["totals"]["errors"] >= 10
    assert result["ok"] is False
    for item in result["items"]:
        _assert_issue_shape(item)
        assert {"platform", "emulator", "installed", "version", "method", "ok"} <= set(item)
        assert {"bios_required", "bios_present", "firmware_present", "keys_present"} <= set(item)
        assert {"save_dirs", "issues"} <= set(item)


def test_check_all_subset_preserves_order_and_dedupes(tmp_path):
    env = Env(tmp_path)
    result = emulator_health.check_all(["gba", "pc", "gba"], **env.kwargs())
    assert [item["platform"] for item in result["items"]] == ["gba", "pc"]
    assert result["ok"] is False


def test_check_all_empty_list_is_ok(tmp_path):
    env = Env(tmp_path)
    result = emulator_health.check_all([], **env.kwargs())
    assert result == {
        "ok": True,
        "items": [],
        "totals": {
            "total": 0,
            "ok": 0,
            "needs_repair": 0,
            "installed": 0,
            "missing": 0,
            "issues": 0,
            "errors": 0,
            "warnings": 0,
            "infos": 0,
        },
    }


def test_check_all_unknown_platform_raises_before_probing(tmp_path):
    env = Env(tmp_path)
    with pytest.raises(ValueError):
        emulator_health.check_all(["gba", "dreamcast"], **env.kwargs())


def test_pc_is_native_and_healthy(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform("pc", **env.kwargs())
    assert report["installed"] is True
    assert report["method"] == "native"
    assert report["ok"] is True
    assert report["issues"] == []
    assert report["version"] == ""
    assert report["emulator"] == ""
    assert report["bios_required"] is False
    assert report["bios_present"] is True
    assert report["save_dirs"] == []


@pytest.mark.parametrize("platform,emulator,bios_required,firmware_required,keys_required", MISSING_CASES)
def test_missing_platform_report(tmp_path, platform, emulator, bios_required, firmware_required, keys_required):
    env = Env(tmp_path)
    report = emulator_health.check_platform(platform, **env.kwargs())
    codes = _codes(report)
    assert report["platform"] == platform
    assert report["emulator"] == emulator
    assert report["installed"] is False
    assert report["method"] == ""
    assert report["version"] == ""
    assert report["ok"] is False
    assert report["bios_required"] is bios_required
    assert report["firmware_required"] is firmware_required
    assert report["keys_required"] is keys_required
    assert codes["emulator_missing"]["severity"] == "error"
    # 必需资产缺失时报告中给出对应问题；可选资产（NDS）不因未安装而报错。
    if bios_required:
        assert codes["bios_missing"]["severity"] == "error"
        assert report["bios_present"] is False
    if firmware_required:
        assert codes["firmware_missing"]["severity"] == "error"
        assert report["firmware_present"] is False
    if keys_required:
        assert codes["keys_missing"]["severity"] == "error"
        assert report["keys_present"] is False


def test_unknown_platform_raises_value_error(tmp_path):
    env = Env(tmp_path)
    for bad in ("dreamcast", "", "   ", "gba/../x", None, 123, b"gba", ["gba"]):
        with pytest.raises(ValueError):
            emulator_health.check_platform(bad, **env.kwargs())


# ---------------------------------------------------------------------------
# 安装探测：managed / env / flatpak / system
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform",
    ["gba", "psp", "nds", "ps1", "fc", "md", "3ds", "ps2", "ps3", "switch"],
)
def test_managed_install_detected(tmp_path, platform):
    env = Env(tmp_path)
    root = env.install(platform)
    report = emulator_health.check_platform(platform, **env.kwargs())
    assert report["installed"] is True
    assert report["method"] == "managed"
    assert report["install_path"] == str(root)
    assert "emulator_missing" not in _codes(report)


@pytest.mark.parametrize("layout", ["squashfs", "appimage"])
def test_managed_install_layouts_detected(tmp_path, layout):
    env = Env(tmp_path)
    env.install("gba", layout=layout)
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["installed"] is True
    assert report["method"] == "managed"


def test_direct_emulator_dir_argument(tmp_path):
    env = Env(tmp_path)
    root = env.install("ps1")
    report = emulator_health.check_platform("ps1", **env.kwargs(emulator_dir=str(root)))
    assert report["installed"] is True
    assert report["install_path"] == str(root)


def test_empty_directories_are_not_installed(tmp_path):
    env = Env(tmp_path)
    empty_root = tmp_path / "empty-emulators"
    empty_root.mkdir()
    report = emulator_health.check_platform("gba", **env.kwargs(emulator_dir=str(empty_root)))
    assert report["installed"] is False
    assert "emulator_missing" in _codes(report)


def test_install_root_does_not_false_positive_for_other_platforms(tmp_path):
    """emulators/ 根目录下只有各平台状态目录时，不能把根目录当某个平台的安装。"""
    env = Env(tmp_path)
    for platform in EXPECTED_PLATFORMS[1:]:
        (env.emulators / _state_key(platform) / "x86_64").mkdir(parents=True, exist_ok=True)
    result = emulator_health.check_all([p for p in EXPECTED_PLATFORMS if p != "pc"], **env.kwargs())
    assert result["totals"]["installed"] == 0
    assert result["totals"]["missing"] == len(EXPECTED_PLATFORMS) - 1


def test_env_override_detected(tmp_path):
    env = Env(tmp_path)
    binary = tmp_path / "custom" / "mgba"
    binary.parent.mkdir()
    binary.write_text("bin")
    report = emulator_health.check_platform(
        "gba",
        **env.kwargs(env={"FREEDECKCY_MGBA_BIN": str(binary)}),
    )
    assert report["installed"] is True
    assert report["method"] == "env"
    assert report["install_path"] == str(binary)
    assert report["version_source"] == "expected"


def test_env_override_invalid_warns_but_other_method_wins(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    report = emulator_health.check_platform(
        "gba",
        **env.kwargs(env={"FREEDECKCY_MGBA_BIN": str(tmp_path / "missing-bin")}),
    )
    assert report["installed"] is True
    assert report["method"] == "managed"
    issue = _codes(report)["env_override_missing"]
    assert issue["severity"] == "warning"
    assert report["ok"] is False


def test_flatpak_injection_detected(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.azahar_emu.Azahar"]),
    )
    assert report["installed"] is True
    assert report["method"] == "flatpak"
    assert report["install_path"] == ""
    assert report["flatpak_id"] == "org.azahar_emu.Azahar"


@pytest.mark.parametrize(
    "lister_result",
    [
        {"org.azahar_emu.Azahar": "2126.2"},
        ("org.other.App", "org.azahar_emu.Azahar"),
        "org.azahar_emu.Azahar",
    ],
)
def test_flatpak_lister_accepts_multiple_shapes(tmp_path, lister_result):
    env = Env(tmp_path)
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: lister_result),
    )
    assert report["installed"] is True
    assert report["method"] == "flatpak"


def test_env_override_pointing_to_directory_is_invalid(tmp_path):
    env = Env(tmp_path)
    directory = tmp_path / "custom-bin"
    directory.mkdir()
    report = emulator_health.check_platform(
        "gba",
        **env.kwargs(env={"FREEDECKCY_MGBA_BIN": str(directory)}),
    )
    assert report["installed"] is False
    assert _codes(report)["env_override_missing"]["severity"] == "warning"


def test_flatpak_lister_other_apps_do_not_match(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.example.Unrelated"]),
    )
    assert report["installed"] is False
    assert report["method"] == ""


def test_flatpak_lister_unknown_or_broken_does_not_crash(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform("gba", **env.kwargs(flatpak_lister=lambda: None))
    assert report["installed"] is False

    def _boom():
        raise RuntimeError("flatpak 不可用")

    report = emulator_health.check_platform("gba", **env.kwargs(flatpak_lister=_boom))
    assert report["installed"] is False
    assert "emulator_missing" in _codes(report)


def test_no_real_flatpak_or_subprocess_access(tmp_path, monkeypatch):
    env = Env(tmp_path)
    called = []

    def _forbidden(*args, **kwargs):  # pragma: no cover - 被调用即失败
        called.append((args, kwargs))
        raise AssertionError("测试不应访问真实 Flatpak / 子进程")

    monkeypatch.setattr(emulator_health.subprocess, "run", _forbidden)
    monkeypatch.setattr(emulator_health, "_default_flatpak_lister", _forbidden)
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.azahar_emu.Azahar"]),
    )
    plan = emulator_health.build_repair_plan(report)
    assert report["installed"] is True
    assert plan["safe"] is True
    assert called == []


def test_system_binary_detected(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform(
        "psp",
        **env.kwargs(which=lambda name: "/usr/bin/ppsspp" if name == "ppsspp" else None),
    )
    assert report["installed"] is True
    assert report["method"] == "system"
    assert report["install_path"] == "/usr/bin/ppsspp"


# ---------------------------------------------------------------------------
# BIOS / 固件 / keys
# ---------------------------------------------------------------------------


def test_ps1_bios_missing_error_and_open_dir_plan(tmp_path):
    env = Env(tmp_path)
    env.install("ps1")
    report = emulator_health.check_platform("ps1", **env.kwargs())
    issue = _codes(report)["bios_missing"]
    assert issue["severity"] == "error"
    assert report["bios_present"] is False
    assert report["ok"] is False
    plan = emulator_health.build_repair_plan(report)
    open_dirs = [action for action in plan["actions"] if action["type"] == "open_directory"]
    assert open_dirs and open_dirs[0]["path"] == str(env.send / "bios" / "ps1")
    assert plan["requires_user_files"] is True
    assert all(step for step in plan["manual_steps"])


def test_ps1_bios_staged_not_deployed_copy_plan(tmp_path):
    env = Env(tmp_path)
    env.install("ps1")
    env.send_file("bios/ps1/scph5501.bin", "bios")
    report = emulator_health.check_platform("ps1", **env.kwargs())
    assert report["bios_present"] is True
    issue = _codes(report)["bios_not_deployed"]
    assert issue["severity"] == "warning"
    assert report["ok"] is False
    plan = emulator_health.build_repair_plan(report)
    copy_actions = [action for action in plan["actions"] if action["type"] == "copy_bios"]
    assert len(copy_actions) == 1
    targets = copy_actions[0]["targets"]
    assert str(env.home / ".local/share/duckstation/bios") in targets


def test_ps1_bios_deployed_ok(tmp_path):
    env = Env(tmp_path)
    env.install("ps1")
    env.home_file(".local/share/duckstation/bios/scph5501.bin")
    report = emulator_health.check_platform("ps1", **env.kwargs())
    codes = _codes(report)
    assert report["bios_present"] is True
    assert "bios_missing" not in codes
    assert "bios_not_deployed" not in codes
    assert report["ok"] is True


def test_ps2_bios_deployed_ok(tmp_path):
    env = Env(tmp_path)
    env.install("ps2")
    env.home_file(".local/share/PCSX2/bios/scph-70012.bin")
    report = emulator_health.check_platform("ps2", **env.kwargs())
    assert report["bios_present"] is True
    assert "bios_missing" not in _codes(report)


def test_nds_optional_bios_missing_is_info(tmp_path):
    env = Env(tmp_path)
    env.install("nds")
    report = emulator_health.check_platform("nds", **env.kwargs())
    codes = _codes(report)
    assert report["bios_required"] is False
    assert codes["bios_missing"]["severity"] == "info"
    assert codes["firmware_missing"]["severity"] == "info"
    assert report["ok"] is True  # info 不影响健康结论


def test_nds_bios_and_firmware_deployed(tmp_path):
    env = Env(tmp_path)
    env.install("nds")
    env.home_file(".local/share/melonDS/bios7.bin")
    env.home_file(".local/share/melonDS/bios9.bin")
    env.home_file(".local/share/melonDS/firmware.bin")
    report = emulator_health.check_platform("nds", **env.kwargs())
    assert report["bios_present"] is True
    assert report["firmware_present"] is True
    assert "bios_missing" not in _codes(report)


def test_3ds_firmware_missing_error(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.azahar_emu.Azahar"]),
    )
    assert report["installed"] is True
    assert report["firmware_present"] is False
    assert _codes(report)["firmware_missing"]["severity"] == "error"
    assert report["ok"] is False
    plan = emulator_health.build_repair_plan(report)
    assert "open_directory" in _types(plan)
    assert str(env.send / "bios" / "3ds") in [action.get("path") for action in plan["actions"]]


def test_3ds_firmware_deployed_sysdata_ok(tmp_path):
    env = Env(tmp_path)
    env.home_file(".local/share/azahar-emu/sysdata/aes_keys.txt")
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.azahar_emu.Azahar"]),
    )
    assert report["firmware_present"] is True
    assert "firmware_missing" not in _codes(report)
    assert report["ok"] is True


def test_3ds_staged_sysdata_copy_plan(tmp_path):
    env = Env(tmp_path)
    env.send_file("bios/3ds/sysdata/aes_keys.txt")
    report = emulator_health.check_platform(
        "3ds",
        **env.kwargs(flatpak_lister=lambda: ["org.azahar_emu.Azahar"]),
    )
    assert report["firmware_present"] is True
    assert _codes(report)["firmware_not_deployed"]["severity"] == "warning"
    plan = emulator_health.build_repair_plan(report)
    copies = [action for action in plan["actions"] if action["type"] == "copy_firmware"]
    assert len(copies) == 1
    assert str(env.home / ".local/share/azahar-emu/sysdata") in copies[0]["targets"]


def test_ps3_firmware_deployed_dev_flash_ok(tmp_path):
    env = Env(tmp_path)
    env.install("ps3")
    env.home_file(".config/rpcs3/dev_flash/vsh/module/vsh.self")
    report = emulator_health.check_platform("ps3", **env.kwargs())
    assert report["firmware_present"] is True
    assert "firmware_missing" not in _codes(report)
    assert report["ok"] is True


def test_ps3_staged_pup_requires_manual_install(tmp_path):
    env = Env(tmp_path)
    env.install("ps3")
    env.send_file("bios/ps3/PS3UPDAT.PUP")
    report = emulator_health.check_platform("ps3", **env.kwargs())
    assert report["firmware_present"] is True
    assert "firmware_not_deployed" in _codes(report)
    plan = emulator_health.build_repair_plan(report)
    # PUP 不能直接复制，只能打开目录 + 手动在 RPCS3 安装
    assert "copy_firmware" not in _types(plan)
    assert "open_directory" in _types(plan)


def test_switch_missing_keys_and_firmware(tmp_path):
    env = Env(tmp_path)
    env.install("switch")
    report = emulator_health.check_platform("switch", **env.kwargs())
    codes = _codes(report)
    assert report["firmware_present"] is False
    assert report["keys_present"] is False
    assert codes["firmware_missing"]["severity"] == "error"
    assert codes["keys_missing"]["severity"] == "error"
    plan = emulator_health.build_repair_plan(report)
    assert plan["requires_user_files"] is True
    assert any("prod.keys" in step for step in plan["manual_steps"])


def test_switch_deployed_firmware_and_keys_ok(tmp_path):
    env = Env(tmp_path)
    env.install("switch")
    env.home_file(".local/share/eden/nand/system/Contents/registered/firmware.nca")
    env.home_file(".local/share/eden/keys/prod.keys")
    report = emulator_health.check_platform("switch", **env.kwargs())
    assert report["firmware_present"] is True
    assert report["keys_present"] is True
    assert set(_codes(report)) <= {"save_dir_missing"}
    assert report["ok"] is True


def test_switch_staged_nca_copy_firmware_plan(tmp_path):
    env = Env(tmp_path)
    env.install("switch")
    env.home_file(".local/share/eden/keys/prod.keys")
    env.send_file("bios/switch/firmware.nca")
    report = emulator_health.check_platform("switch", **env.kwargs())
    assert "firmware_not_deployed" in _codes(report)
    plan = emulator_health.build_repair_plan(report)
    copies = [action for action in plan["actions"] if action["type"] == "copy_firmware"]
    assert copies and str(env.home / ".local/share/eden/nand/system/Contents/registered") in copies[0]["targets"]


def test_switch_staged_keys_copy_keys_plan(tmp_path):
    env = Env(tmp_path)
    env.install("switch")
    env.home_file(".local/share/eden/nand/system/Contents/registered/firmware.nca")
    env.send_file("bios/switch/prod.keys")
    report = emulator_health.check_platform("switch", **env.kwargs())
    assert report["keys_present"] is True
    assert "keys_not_deployed" in _codes(report)
    plan = emulator_health.build_repair_plan(report)
    copies = [action for action in plan["actions"] if action["type"] == "copy_keys"]
    assert copies and str(env.home / ".local/share/eden/keys") in copies[0]["targets"]


def test_bios_present_true_when_not_required(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["bios_required"] is False
    assert report["bios_present"] is True
    assert report["firmware_present"] is True
    assert report["keys_present"] is True


# ---------------------------------------------------------------------------
# 版本 / 存档目录 / 便携配置
# ---------------------------------------------------------------------------


def test_version_expected_without_version_file(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["version"] == "0.10.5"
    assert report["version_source"] == "expected"
    assert report["version_expected"] == "0.10.5"
    assert "version_mismatch" not in _codes(report)


def test_version_detected_and_mismatch_warns(tmp_path):
    env = Env(tmp_path)
    root = env.install("gba")
    (root / "version.txt").write_text("0.9.0\n", encoding="utf-8")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["version"] == "0.9.0"
    assert report["version_source"] == "detected"
    assert _codes(report)["version_mismatch"]["severity"] == "warning"
    assert report["ok"] is False
    plan = emulator_health.build_repair_plan(report)
    installs = [action for action in plan["actions"] if action["type"] == "install_emulator"]
    assert installs and installs[0].get("reason") == "version_mismatch"


def test_version_detected_matching_no_warning(tmp_path):
    env = Env(tmp_path)
    root = env.install("gba")
    (root / ".freedeckcy-version").write_text("v0.10.5", encoding="utf-8")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["version"] == "v0.10.5"
    assert report["version_source"] == "detected"
    assert "version_mismatch" not in _codes(report)


def test_save_dirs_detected(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    saves = env.home_dir(".local/share/mgba/saves")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert str(saves) in report["save_dirs"]
    assert "save_dir_missing" not in _codes(report)
    assert report["save_dirs_expected"]


def test_save_dir_missing_is_info_only(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    report = emulator_health.check_platform("gba", **env.kwargs())
    issue = _codes(report)["save_dir_missing"]
    assert issue["severity"] == "info"
    assert report["save_dirs"] == []
    assert report["ok"] is True


def test_empty_save_dir_counts_as_existing(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    saves = env.home / ".local/share/mgba/saves"
    saves.mkdir(parents=True)
    assert saves.is_dir() and not any(saves.iterdir())
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert str(saves) in report["save_dirs"]
    assert "save_dir_missing" not in _codes(report)


def test_portable_config_missing_write_plan(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["config_missing"]
    plan = emulator_health.build_repair_plan(report)
    writes = [action for action in plan["actions"] if action["type"] == "write_config"]
    assert len(writes) == 1
    assert writes[0]["optional"] is True
    assert any(path.endswith("qt.ini") for path in writes[0]["paths"])


def test_portable_config_present_no_write_action(tmp_path):
    env = Env(tmp_path)
    root = env.install("gba")
    (root / "portable.ini").write_text("", encoding="utf-8")
    (root / "qt.ini").write_text("[General]\n", encoding="utf-8")
    env.home_dir(".local/share/mgba/saves")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["config_missing"] == []
    assert report["ok"] is True
    plan = emulator_health.build_repair_plan(report)
    assert "write_config" not in _types(plan)
    assert plan["actions"] == []


# ---------------------------------------------------------------------------
# 修复计划
# ---------------------------------------------------------------------------


def test_repair_plan_missing_install_action(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform("gba", **env.kwargs())
    plan = emulator_health.build_repair_plan(report)
    assert plan["safe"] is True
    assert plan["ok"] is False
    assert plan["platform"] == "gba"
    assert _types(plan) == ["install_emulator"]
    assert all(action["safe"] is True for action in plan["actions"])
    assert plan["requires_user_files"] is False


def test_repair_plan_aggregate_from_check_all(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    env.home_dir(".local/share/mgba/saves")
    result = emulator_health.check_all(["pc", "gba"], **env.kwargs())
    plan = emulator_health.build_repair_plan(result)
    assert plan["safe"] is True
    assert plan["ok"] is True  # gba 只剩可选便携配置动作，健康结论正常
    assert len(plan["items"]) == 2
    assert [item["platform"] for item in plan["items"]] == ["pc", "gba"]
    assert "totals" in plan
    assert all(action["safe"] is True for action in plan["actions"])


def test_repair_plan_accepts_report_list(tmp_path):
    env = Env(tmp_path)
    reports = [emulator_health.check_platform("gba", **env.kwargs())]
    plan = emulator_health.build_repair_plan(reports)
    assert plan["safe"] is True
    assert len(plan["items"]) == 1
    assert "install_emulator" in _types(plan)


def test_repair_plan_ok_report_has_no_required_actions(tmp_path):
    env = Env(tmp_path)
    root = env.install("gba")
    (root / "portable.ini").write_text("", encoding="utf-8")
    (root / "qt.ini").write_text("", encoding="utf-8")
    env.home_dir(".local/share/mgba/saves")
    report = emulator_health.check_platform("gba", **env.kwargs())
    assert report["ok"] is True
    plan = emulator_health.build_repair_plan(report)
    assert plan["ok"] is True
    assert plan["actions"] == []
    assert plan["summary"] == "环境正常，无需修复"


def test_repair_plan_pc(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform("pc", **env.kwargs())
    plan = emulator_health.build_repair_plan(report)
    assert plan["platform"] == "pc"
    assert plan["ok"] is True
    assert plan["actions"] == []


def test_repair_plan_invalid_input_raises():
    with pytest.raises(ValueError):
        emulator_health.build_repair_plan("not-a-report")
    with pytest.raises(ValueError):
        emulator_health.build_repair_plan({})
    with pytest.raises(ValueError):
        emulator_health.build_repair_plan({"platform": "dreamcast", "issues": []})
    with pytest.raises(ValueError):
        emulator_health.build_repair_plan({"platform": "gba", "issues": "bad"})
    with pytest.raises(ValueError):
        emulator_health.build_repair_plan([{"platform": "dreamcast", "issues": []}])


# ---------------------------------------------------------------------------
# 路径校验 / 入参校验 / 回退
# ---------------------------------------------------------------------------


def test_validate_path_normalizes(tmp_path):
    raw = str(tmp_path / "a" / ".." / "b")
    resolved = emulator_health.validate_path(raw)
    assert os.path.isabs(resolved)
    assert resolved == str(tmp_path / "b")


def test_validate_path_errors(tmp_path):
    for bad in (None, "", "   ", b"/tmp/x", 123, object(), "bad\x00path"):
        with pytest.raises(ValueError):
            emulator_health.validate_path(bad)
    with pytest.raises(ValueError):
        emulator_health.validate_path(str(tmp_path / "missing"), must_exist=True)


def test_validate_path_base_dir_containment(tmp_path):
    base = tmp_path / "base"
    inside = base / "child"
    inside.mkdir(parents=True)
    assert emulator_health.validate_path(str(inside), base_dir=str(base)) == str(inside)
    with pytest.raises(ValueError):
        emulator_health.validate_path(str(tmp_path / "outside"), base_dir=str(base))


def test_check_platform_rejects_invalid_injections(tmp_path):
    env = Env(tmp_path)
    with pytest.raises(ValueError):
        emulator_health.check_platform("gba", **env.kwargs(flatpak_lister=123))
    with pytest.raises(ValueError):
        emulator_health.check_platform("gba", **env.kwargs(path_exists="not-callable"))
    with pytest.raises(ValueError):
        emulator_health.check_platform("gba", **env.kwargs(env=["BAD"]))
    with pytest.raises(ValueError):
        emulator_health.check_platform("gba", **env.kwargs(arch=""))
    emulator_file = tmp_path / "not-a-dir"
    emulator_file.write_text("x")
    with pytest.raises(ValueError):
        emulator_health.check_platform("gba", **env.kwargs(emulator_dir=str(emulator_file)))


def test_check_platform_handles_probe_errors(tmp_path):
    env = Env(tmp_path)

    def _broken(path):
        raise OSError("probe failed")

    def _broken_list(path):
        raise OSError("list failed")

    report = emulator_health.check_platform(
        "gba",
        **env.kwargs(path_exists=_broken, path_isdir=_broken, list_dir=_broken_list),
    )
    assert report["installed"] is False
    assert report["ok"] is False
    assert "emulator_missing" in _codes(report)


def test_import_fallback_without_emulator_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(emulator_health, "_emulator_manager", None)
    env = Env(tmp_path)
    for platform, emulator, bios_required, firmware_required, keys_required in MISSING_CASES:
        report = emulator_health.check_platform(platform, **env.kwargs())
        assert report["emulator"] == emulator
        assert report["bios_required"] is bios_required
        assert report["firmware_required"] is firmware_required
        assert report["keys_required"] is keys_required
    result = emulator_health.check_all(**env.kwargs())
    assert result["totals"]["total"] == len(EXPECTED_PLATFORMS)
    assert result["totals"]["installed"] == 1


def test_report_is_json_serializable(tmp_path):
    env = Env(tmp_path)
    result = emulator_health.check_all(["pc", "ps1", "switch"], **env.kwargs())
    text = json.dumps(result, ensure_ascii=False, sort_keys=True)
    assert '"platform": "pc"' in text
    plan = emulator_health.build_repair_plan(result)
    json.dumps(plan, ensure_ascii=False)


def test_checks_are_read_only(tmp_path):
    env = Env(tmp_path)
    root = env.install("ps1")
    (root / "version.txt").write_text("2.0", encoding="utf-8")
    env.send_file("bios/ps1/scph5501.bin")
    before = env.snapshot()
    report = emulator_health.check_platform("ps1", **env.kwargs())
    plan = emulator_health.build_repair_plan(report)
    result = emulator_health.check_all(**env.kwargs())
    after = env.snapshot()
    assert before == after
    assert plan["safe"] is True
    assert result["totals"]["total"] == len(EXPECTED_PLATFORMS)


# ---------------------------------------------------------------------------
# 其他边缘情况
# ---------------------------------------------------------------------------


def test_check_all_accepts_generator_flatpak_lister(tmp_path):
    env = Env(tmp_path)

    def _lister():
        yield "org.azahar_emu.Azahar"

    result = emulator_health.check_all(["gba", "3ds"], **env.kwargs(flatpak_lister=_lister))
    by_platform = {item["platform"]: item for item in result["items"]}
    assert by_platform["3ds"]["installed"] is True
    assert by_platform["3ds"]["method"] == "flatpak"
    assert by_platform["gba"]["installed"] is False


def test_flatpak_lister_called_once_per_check_all(tmp_path):
    env = Env(tmp_path)
    calls = []

    def _lister():
        calls.append(1)
        return ["org.azahar_emu.Azahar"]

    emulator_health.check_all(**env.kwargs(flatpak_lister=_lister))
    assert len(calls) == 1


def test_arch_unsupported_warning(tmp_path):
    env = Env(tmp_path)
    report = emulator_health.check_platform("3ds", **env.kwargs(arch="aarch64"))
    issue = _codes(report)["arch_unsupported"]
    assert issue["severity"] == "warning"
    assert "aarch64" in issue["message"]


def test_check_all_mixed_health_totals(tmp_path):
    env = Env(tmp_path)
    env.install("gba")
    env.home_dir(".local/share/mgba/saves")
    env.install("ps1")  # 缺 BIOS
    result = emulator_health.check_all(["pc", "gba", "ps1"], **env.kwargs())
    assert result["totals"]["total"] == 3
    assert result["totals"]["installed"] == 3
    assert result["totals"]["ok"] == 2
    assert result["totals"]["needs_repair"] == 1
    assert result["totals"]["errors"] >= 1
    plan = emulator_health.build_repair_plan(result)
    assert plan["safe"] is True
    assert plan["ok"] is False
