"""模拟器环境修复中心（纯后端模块，不依赖 Decky，不执行下载/修复）。

职责：
  - 检查各平台模拟器的安装状态、版本、BIOS / 固件 / keys 与存档目录；
  - 生成结构化健康报告（平台逐项）与修复建议（安全动作描述，仅返回不执行）。

支持的平台：pc / gba / psp / nds / ps1 / fc / md / 3ds / ps2 / ps3 / switch。
其中 pc 为原生 PC 游戏（Steam/Proton），不需要模拟器，恒为健康。

设计原则：
  - **只读探测**：不下载、不解压、不启动模拟器、不写任何文件；`build_repair_plan`
    只返回“可以做什么”，由调用方（Decky 前端 / 服务层）决定是否执行。
  - **可复用现有约定**：平台规格优先复用 `emulator_manager.get_spec()`（导入失败
    时回退到本模块内置表）；BIOS/固件/keys 的部署目录与 `emulator_setup.py` 的
    约定保持一致（PS1 DuckStation、PS2 PCSX2、NDS melonDS、3DS Azahar sysdata、
    PS3 RPCS3 dev_flash、Switch Eden keys/registered）；存档目录与
    `emulator_saves.py` 的 STANDARD_SAVE_DIRS / PORTABLE_SUBDIRS 保持一致。
  - **可注入探测**：`flatpak_lister` / `path_exists` / `list_dir` / `which` / `env`
    等均可注入，测试不需要访问真实 Flatpak、真实 HOME 或真实模拟器目录。
  - **路径校验**：所有对外路径经过展开与规范化；未知平台、非法路径抛 ValueError。

报告字段（check_platform 返回 dict）：
  platform, emulator, installed, version, method, bios_required, bios_present,
  firmware_present, keys_present, save_dirs, issues, ok
以及辅助字段：
  save_dirs_expected, install_path, flatpak_id, bios_dir, firmware_dir, keys_dir,
  version_source, version_expected, arch, asset_dirs

issues 每项形如 {"code", "severity", "message", "fix"}，severity ∈
{"error", "warning", "info"}；`ok` 仅当不存在 error / warning 时为 True（info 不
影响健康结论，例如“存档目录尚未生成”）。

`build_repair_plan(report)` 接受单个平台报告、`check_all()` 聚合报告或报告列表，
返回形如 {"safe": True, "ok": ..., "actions": [...], "manual_steps": [...]} 的
计划；动作类型：install_emulator / open_directory / copy_bios / copy_firmware /
copy_keys / write_config，全部为描述性对象（带 "safe": True），不会被执行。
"""

from __future__ import annotations

import logging
import os
import platform as _os_platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "SUPPORTED_PLATFORMS",
    "EMULATOR_PLATFORMS",
    "check_platform",
    "check_all",
    "build_repair_plan",
    "validate_path",
    "supported_platforms",
]

try:  # 插件运行时一定有 config；单独测试/导入失败时退化为内置路径。
    import config as _config
except Exception:  # pragma: no cover - 仅在异常环境触发
    _config = None  # type: ignore[assignment]

try:  # 平台注册表；导入失败时使用下方 _PROFILES 内置回退表。
    import emulator_manager as _emulator_manager
except Exception:  # pragma: no cover - 仅在异常环境触发
    _emulator_manager = None  # type: ignore[assignment]

_LOGGER = getattr(_config, "logger", None) or logging.getLogger(__name__)

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

PC_PLATFORM = "pc"
EMULATOR_PLATFORMS: Tuple[str, ...] = (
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
SUPPORTED_PLATFORMS: Tuple[str, ...] = (PC_PLATFORM,) + EMULATOR_PLATFORMS

_MAX_LISTED_DIRS = 32
_ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2")

# 与 emulator_setup.py 保持一致的部署文件名约定。
NDS_BIOS_NAMES = ("bios7.bin", "bios9.bin", "dsi_bios7.bin", "dsi_bios9.bin")
NDS_FIRMWARE_NAMES = ("firmware.bin", "dsi_firmware.bin")
SWITCH_KEY_SUFFIXES = (".keys", ".key")

# 与 emulator_saves.py 保持一致的存档目录约定。
STANDARD_SAVE_DIRS: Dict[str, Tuple[str, ...]] = {
    "gba": (
        "~/.local/share/mgba/saves",
        "~/.config/mgba/saves",
        "~/.var/app/io.mgba.mGBA/data/mgba/saves",
    ),
    "psp": (
        "~/.local/share/ppsspp/PSP/SAVEDATA",
        "~/.config/ppsspp/PSP/SAVEDATA",
        "~/.var/app/org.ppsspp.PPSSPP/config/ppsspp/PSP/SAVEDATA",
        "~/.var/app/org.ppsspp.PPSSPP/data/ppsspp/PSP/SAVEDATA",
    ),
    "nds": (
        "~/.local/share/melonDS/saves",
        "~/.config/melonDS/saves",
    ),
    "ps1": (
        "~/.local/share/duckstation/memcards",
        "~/.var/app/org.duckstation.DuckStation/data/duckstation/memcards",
    ),
    "fc": (
        "~/.local/share/Mesen2/Saves",
        "~/.config/Mesen2/Saves",
        "~/.local/share/mesen2/Saves",
    ),
    "md": (
        "~/.local/share/Mesen2/Saves",
        "~/.config/Mesen2/Saves",
        "~/.local/share/mesen2/Saves",
    ),
    "ps2": (
        "~/.local/share/PCSX2/memcards",
        "~/.config/PCSX2/memcards",
        "~/.var/app/net.pcsx2.PCSX2/config/PCSX2/memcards",
    ),
    "ps3": (
        "~/.config/rpcs3/dev_hdd0/home",
        "~/.local/share/rpcs3/dev_hdd0/home",
    ),
    "switch": (
        "~/.local/share/eden/nand/user/save",
        "~/.local/share/eden/saves",
    ),
    "3ds": (
        "~/.local/share/azahar-emu/sdmc",
        "~/.local/share/azahar-emu/nand/user/save",
        "~/.local/share/azahar/sdmc",
        "~/.local/share/azahar/nand/user/save",
        "~/.var/app/org.azahar_emu.Azahar/data/azahar-emu/sdmc",
        "~/.var/app/org.azahar_emu.Azahar/data/azahar-emu/nand/user/save",
        "~/.var/app/org.azahar_emu.Azahar/data/azahar/sdmc",
    ),
}

PORTABLE_SAVE_SUBDIRS: Dict[str, Tuple[str, ...]] = {
    "gba": ("saves",),
    "psp": ("memstick/PSP/SAVEDATA",),
    "nds": ("saves",),
    "ps1": ("memcards",),
    "fc": ("Saves", "saves"),
    "md": ("Saves", "saves"),
    "ps2": ("memcards",),
    "ps3": ("dev_hdd0/home",),
    "switch": ("nand/user/save", "saves"),
    "3ds": ("sdmc",),
}

# 与 emulator_setup.py 一致的 3DS 用户数据根目录（Azahar/Citra/Flatpak）。
_3DS_DATA_ROOTS: Tuple[str, ...] = (
    "~/.local/share/azahar-emu",
    "~/.local/share/azahar",
    "~/.local/share/citra-emu",
    "~/.var/app/org.azahar_emu.Azahar/data/azahar-emu",
    "~/.var/app/org.azahar_emu.Azahar/data/azahar",
)

_PS1_DEPLOY_DIRS: Tuple[str, ...] = (
    "~/.local/share/duckstation/bios",
    "~/.var/app/org.duckstation.DuckStation/data/duckstation/bios",
)
_PS2_DEPLOY_DIRS: Tuple[str, ...] = (
    "~/.local/share/PCSX2/bios",
    "~/.config/PCSX2/bios",
    "~/.var/app/net.pcsx2.PCSX2/config/PCSX2/bios",
)
_PS3_DEV_FLASH_DIRS: Tuple[str, ...] = (
    "~/.config/rpcs3/dev_flash",
    "~/.local/share/rpcs3/dev_flash",
    "~/.var/app/net.rpcs3.RPCS3/config/rpcs3/dev_flash",
)
_SWITCH_EDEN_KEYS_DIR = "~/.local/share/eden/keys"
_SWITCH_EDEN_REGISTERED_DIR = "~/.local/share/eden/nand/system/Contents/registered"
_NDS_DATA_DIRS: Tuple[str, ...] = ("~/.local/share/melonDS",)

# 通过 freedeckCY portable 目录写入的配置（相对模拟器安装根目录）。
_PORTABLE_CONFIG_FILES: Dict[str, Tuple[str, ...]] = {
    "gba": ("portable.ini", "qt.ini"),
    "psp": ("portable.txt", "memstick/PSP/SYSTEM/ppsspp.ini"),
    "ps1": ("portable.txt", "portable_data/settings/settings.ini"),
    "ps2": ("portable.ini", "inis/PCSX2.ini"),
}

# 由 emulator_manager.EmuSpec 动态补全；这里是导入失败时的回退表。
@dataclass(frozen=True)
class _PlatformProfile:
    platform: str
    emulator: str
    adapter: str
    version: str
    flatpak_id: str = ""
    env_var: str = ""
    state_key: str = ""
    bios_required: bool = False
    firmware_required: bool = False
    keys_required: bool = False
    bios_kind: str = ""  # ps1 | ps2 | nds
    firmware_kind: str = ""  # 3ds | ps3 | switch | nds
    keys_kind: str = ""  # switch
    setup_required: bool = False
    arch_support: Tuple[str, ...] = ("x86_64", "aarch64")
    system_commands: Tuple[str, ...] = ()
    save_dirs: Tuple[str, ...] = ()
    portable_saves: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "arch_support", tuple(self.arch_support))
        object.__setattr__(self, "system_commands", tuple(self.system_commands))
        object.__setattr__(self, "save_dirs", tuple(self.save_dirs))
        object.__setattr__(self, "portable_saves", tuple(self.portable_saves))


def _profile(**kwargs: Any) -> _PlatformProfile:
    return _PlatformProfile(**kwargs)


_PROFILES: Dict[str, _PlatformProfile] = {
    PC_PLATFORM: _profile(
        platform=PC_PLATFORM,
        emulator="",
        adapter="",
        version="",
        arch_support=(),
    ),
    "gba": _profile(
        platform="gba",
        emulator="mGBA",
        adapter="mgba",
        version="0.10.5",
        flatpak_id="io.mgba.mGBA",
        env_var="FREEDECKCY_MGBA_BIN",
        system_commands=("mgba", "mgba-qt"),
        save_dirs=STANDARD_SAVE_DIRS["gba"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["gba"],
    ),
    "psp": _profile(
        platform="psp",
        emulator="PPSSPP",
        adapter="ppsspp",
        version="v1.20.4",
        flatpak_id="org.ppsspp.PPSSPP",
        env_var="FREEDECKCY_PPSSPP_BIN",
        system_commands=("ppsspp", "PPSSPP", "ppsspp-sdl"),
        save_dirs=STANDARD_SAVE_DIRS["psp"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["psp"],
    ),
    "nds": _profile(
        platform="nds",
        emulator="melonDS",
        adapter="melonds",
        version="1.1",
        env_var="FREEDECKCY_MELONDS_BIN",
        state_key="nds",
        bios_kind="nds",
        firmware_kind="nds",
        system_commands=("melonds", "melonDS"),
        save_dirs=STANDARD_SAVE_DIRS["nds"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["nds"],
    ),
    "ps1": _profile(
        platform="ps1",
        emulator="DuckStation",
        adapter="duckstation",
        version="latest",
        flatpak_id="org.duckstation.DuckStation",
        env_var="FREEDECKCY_DUCKSTATION_BIN",
        bios_required=True,
        bios_kind="ps1",
        system_commands=("duckstation", "DuckStation", "duckstation-qt"),
        save_dirs=STANDARD_SAVE_DIRS["ps1"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["ps1"],
    ),
    "fc": _profile(
        platform="fc",
        emulator="Mesen2",
        adapter="mesen",
        version="2.1.1",
        env_var="FREEDECKCY_MESEN_BIN",
        state_key="mesen",
        system_commands=("Mesen", "mesen"),
        save_dirs=STANDARD_SAVE_DIRS["fc"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["fc"],
    ),
    "md": _profile(
        platform="md",
        emulator="Mesen2",
        adapter="mesen",
        version="2.1.1",
        env_var="FREEDECKCY_MESEN_BIN",
        state_key="mesen",
        system_commands=("Mesen", "mesen"),
        save_dirs=STANDARD_SAVE_DIRS["md"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["md"],
    ),
    "3ds": _profile(
        platform="3ds",
        emulator="Azahar",
        adapter="azahar",
        version="2126.2",
        flatpak_id="org.azahar_emu.Azahar",
        env_var="FREEDECKCY_AZAHAR_BIN",
        firmware_required=True,
        firmware_kind="3ds",
        setup_required=True,
        arch_support=("x86_64",),
        system_commands=("azahar", "Azahar"),
        save_dirs=STANDARD_SAVE_DIRS["3ds"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["3ds"],
    ),
    "ps2": _profile(
        platform="ps2",
        emulator="PCSX2",
        adapter="pcsx2",
        version="v2.8.2",
        flatpak_id="net.pcsx2.PCSX2",
        env_var="FREEDECKCY_PCSX2_BIN",
        bios_required=True,
        bios_kind="ps2",
        arch_support=("x86_64",),
        system_commands=("pcsx2", "PCSX2"),
        save_dirs=STANDARD_SAVE_DIRS["ps2"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["ps2"],
    ),
    "ps3": _profile(
        platform="ps3",
        emulator="RPCS3",
        adapter="rpcs3",
        version="build-8d6b42e78adae5cc4685b45ecf2f370273e91810",
        flatpak_id="net.rpcs3.RPCS3",
        env_var="FREEDECKCY_RPCS3_BIN",
        firmware_required=True,
        firmware_kind="ps3",
        setup_required=True,
        arch_support=("x86_64",),
        system_commands=("rpcs3", "RPCS3"),
        save_dirs=STANDARD_SAVE_DIRS["ps3"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["ps3"],
    ),
    "switch": _profile(
        platform="switch",
        emulator="Eden",
        adapter="eden",
        version="v0.2.1",
        env_var="FREEDECKCY_EDEN_BIN",
        firmware_required=True,
        firmware_kind="switch",
        keys_required=True,
        keys_kind="switch",
        setup_required=True,
        system_commands=("eden", "Eden"),
        save_dirs=STANDARD_SAVE_DIRS["switch"],
        portable_saves=PORTABLE_SAVE_SUBDIRS["switch"],
    ),
}


# ---------------------------------------------------------------------------
# 注入探测层
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Probe:
    exists: Callable[[str], bool]
    isdir: Callable[[str], bool]
    list_dir: Callable[[str], Sequence[str]]
    which: Callable[[str], Optional[str]]
    home: str
    send_dir: str
    emulator_base: str
    env: Mapping[str, str]
    arch: str
    flatpak_apps: Optional[Tuple[str, ...]]
    pure: bool  # 未注入任何探测函数：允许回退到 emulator_manager 的只读探测


@dataclass(frozen=True)
class _InstallState:
    installed: bool
    method: str
    install_path: str
    env_present: bool = False
    env_value: str = ""
    env_bad: bool = False


@dataclass(frozen=True)
class _AssetState:
    required: bool
    present: bool
    staged: bool
    deployed: bool
    copyable: bool
    source_dir: str
    target_dirs: Tuple[str, ...]


def supported_platforms() -> Tuple[str, ...]:
    """返回本模块支持的平台（含 pc），顺序稳定。"""
    return SUPPORTED_PLATFORMS


def _normalize_platform(platform: Any) -> str:
    if isinstance(platform, bytes) or not isinstance(platform, str):
        raise ValueError(f"未知平台: {platform!r}（支持: {', '.join(SUPPORTED_PLATFORMS)}）")
    key = platform.strip().lower()
    if not key or key not in _PROFILES:
        raise ValueError(f"未知平台: {platform!r}（支持: {', '.join(SUPPORTED_PLATFORMS)}）")
    return key


def validate_path(
    path: Any,
    *,
    must_exist: bool = False,
    base_dir: Any = None,
) -> str:
    """校验并规范化路径：展开 `~`、转绝对路径、拒绝空值/非字符串/NUL。

    `must_exist=True` 时要求路径存在；`base_dir` 非空时要求路径位于该目录内
    （用于防止越界读写）。校验失败抛 ValueError。
    """
    if path is None:
        raise ValueError("路径不能为空")
    if isinstance(path, bytes):
        raise ValueError("路径必须是字符串或 os.PathLike，不能是 bytes")
    try:
        raw = os.fspath(path)
    except TypeError as exc:
        raise ValueError(f"路径必须是字符串或 os.PathLike: {path!r}") from exc
    if not isinstance(raw, str):
        raise ValueError(f"路径必须是字符串或 os.PathLike: {path!r}")
    raw = raw.strip()
    if not raw:
        raise ValueError("路径不能为空")
    if "\x00" in raw:
        raise ValueError("路径包含非法字符 NUL")
    absolute = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
    if must_exist and not os.path.exists(absolute):
        raise ValueError(f"路径不存在: {raw}")
    if base_dir is not None:
        try:
            base_raw = os.fspath(base_dir)
        except TypeError as exc:
            raise ValueError(f"base_dir 必须是字符串或 os.PathLike: {base_dir!r}") from exc
        if not isinstance(base_raw, str):
            raise ValueError(f"base_dir 必须是字符串或 os.PathLike: {base_dir!r}")
        base = os.path.realpath(os.path.expanduser(base_raw))
        real = os.path.realpath(absolute)
        if real != base and not real.startswith(base.rstrip(os.sep) + os.sep):
            raise ValueError(f"路径越界（不在 {base} 内）: {raw}")
    return absolute


def _require_callable(name: str, value: Any) -> None:
    if value is not None and not callable(value):
        raise ValueError(f"{name} 必须是可调用对象")


def _validate_inputs(
    *,
    emulator_dir: Any,
    flatpak_lister: Any,
    path_exists: Any,
    path_isdir: Any,
    list_dir: Any,
    which: Any,
    home: Any,
    send_dir: Any,
    env: Any,
    arch: Any,
) -> None:
    for name, value in (
        ("flatpak_lister", flatpak_lister),
        ("path_exists", path_exists),
        ("path_isdir", path_isdir),
        ("list_dir", list_dir),
        ("which", which),
    ):
        _require_callable(name, value)
    for name, value in (("home", home), ("send_dir", send_dir), ("emulator_dir", emulator_dir)):
        if value is not None:
            resolved = validate_path(value)
            if os.path.exists(resolved) and not os.path.isdir(resolved):
                raise ValueError(f"{name} 必须是目录: {resolved}")
    if env is not None and not isinstance(env, Mapping):
        raise ValueError("env 必须是字符串到字符串的映射（Mapping）")
    if arch is not None:
        if isinstance(arch, bytes) or not isinstance(arch, str) or not arch.strip():
            raise ValueError(f"arch 必须是非空字符串: {arch!r}")


def _expand_home(probe: _Probe, template: str) -> str:
    raw = str(template or "").strip()
    if not raw:
        return ""
    if raw == "~":
        return probe.home
    if raw.startswith("~/"):
        return os.path.normpath(os.path.join(probe.home, raw[2:]))
    return os.path.normpath(os.path.abspath(raw))


def _expand_user_path(raw: str, home: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text == "~":
        return home
    if text.startswith("~/"):
        return os.path.normpath(os.path.join(home, text[2:]))
    return os.path.normpath(os.path.abspath(text))


def _safe_expand(raw: Any, home: str) -> str:
    try:
        text = os.fspath(raw)
    except TypeError:
        return ""
    if not isinstance(text, str):
        return ""
    text = text.strip()
    if not text or "\x00" in text:
        return ""
    return _expand_user_path(text, home)


def _exists(probe: _Probe, path: str) -> bool:
    if not path:
        return False
    try:
        return bool(probe.exists(path))
    except Exception as exc:  # 注入函数出错时视为不存在，绝不让报告生成失败
        _LOGGER.warning("emulator_health: path_exists 探测失败 %s: %s", path, exc)
        return False


def _list_names(probe: _Probe, path: str) -> Tuple[str, ...]:
    if not path:
        return ()
    try:
        entries = probe.list_dir(path)
    except Exception as exc:
        _LOGGER.warning("emulator_health: list_dir 探测失败 %s: %s", path, exc)
        return ()
    if not entries:
        return ()
    names: List[str] = []
    try:
        source = list(entries)
    except TypeError:
        return ()
    for entry in source[:_MAX_LISTED_DIRS * 8]:
        try:
            name = os.fspath(entry)
        except TypeError:
            continue
        if not isinstance(name, str):
            continue
        name = name.strip().rstrip("/\\")
        if not name:
            continue
        names.append(os.path.basename(name))
    return tuple(names)


def _is_dir(probe: _Probe, path: str) -> bool:
    if not _exists(probe, path):
        return False
    try:
        return bool(probe.isdir(path))
    except Exception as exc:
        _LOGGER.warning("emulator_health: path_isdir 探测失败 %s: %s", path, exc)
        return False


def _has_entries(probe: _Probe, path: str) -> bool:
    if not _is_dir(probe, path):
        return False
    return bool(_list_names(probe, path))


def _dir_has_names(probe: _Probe, path: str, predicate: Callable[[str], bool]) -> bool:
    for name in _list_names(probe, path):
        try:
            if predicate(name):
                return True
        except Exception:
            continue
    return False


def _staging_names(probe: _Probe, source_dir: str) -> Tuple[str, ...]:
    names = list(_list_names(probe, source_dir))
    if source_dir:
        names.extend(_list_names(probe, os.path.join(source_dir, "_extracted")))
    return tuple(names)


def _default_list_dir(path: str) -> Tuple[str, ...]:
    try:
        return tuple(sorted(os.listdir(path)))
    except OSError:
        return ()


def _default_flatpak_lister() -> Optional[Tuple[str, ...]]:
    binary = shutil.which("flatpak")
    if not binary:
        return None
    try:
        result = subprocess.run(
            [binary, "list", "--app", "--columns=application"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    if int(getattr(result, "returncode", 1) or 0) != 0:
        return None
    text = (getattr(result, "stdout", b"") or b"").decode("utf-8", "replace")
    apps = tuple(line.strip() for line in text.splitlines() if line.strip())
    return apps


_FLATPAK_CACHE: Dict[str, Any] = {"at": -1e9, "value": None}


def _cached_flatpak_lister(max_age: float = 30.0) -> Optional[Tuple[str, ...]]:
    now = time.monotonic()
    if now - float(_FLATPAK_CACHE.get("at", -1e9)) < max_age:
        return _FLATPAK_CACHE.get("value")
    value = _default_flatpak_lister()
    _FLATPAK_CACHE["at"] = now
    _FLATPAK_CACHE["value"] = value
    return value


def _normalize_flatpak_apps(value: Any) -> Optional[Tuple[str, ...]]:
    if value is None:
        return None
    raw: Iterable[Any]
    if isinstance(value, str):
        raw = (value,)
    elif isinstance(value, Mapping):
        raw = value.keys()
    else:
        try:
            raw = list(value)
        except TypeError:
            return None
    apps: List[str] = []
    for item in raw:
        try:
            text = str(item or "").strip()
        except Exception:
            continue
        if text and text not in apps:
            apps.append(text)
    return tuple(apps)


def _resolve_flatpak_apps(lister: Callable[[], Any]) -> Optional[Tuple[str, ...]]:
    try:
        raw = lister()
    except Exception as exc:
        _LOGGER.warning("emulator_health: Flatpak 列表获取失败（按未知处理）: %s", exc)
        return None
    return _normalize_flatpak_apps(raw)


def _resolve_arch(arch: Any) -> str:
    if arch is not None:
        machine = str(arch or "").strip().lower()
    elif _emulator_manager is not None:
        try:
            machine = str(_emulator_manager.runtime_arch() or "").strip().lower()
        except Exception:
            machine = ""
    else:
        machine = ""
    if not machine:
        machine = str(_os_platform.machine() or "").strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "arm64": "aarch64",
        "armv8": "aarch64",
    }
    return aliases.get(machine, machine)


def _resolve_send_dir(home: str, home_overridden: bool, send_dir: Any) -> str:
    if send_dir is not None:
        return validate_path(send_dir)
    if not home_overridden:
        configured = getattr(_config, "DECKY_SEND_DIR", "") if _config is not None else ""
        if configured:
            try:
                return validate_path(configured)
            except ValueError:
                pass
    return os.path.join(home, ".local", "share", "freedeckCY")


def _build_probe(
    *,
    emulator_dir: Any,
    flatpak_lister: Any,
    path_exists: Any,
    path_isdir: Any,
    list_dir: Any,
    which: Any,
    home: Any,
    send_dir: Any,
    env: Any,
    arch: Any,
) -> _Probe:
    home_overridden = home is not None
    home_path = validate_path(home) if home_overridden else str(os.path.expanduser("~"))
    send_path = _resolve_send_dir(home_path, home_overridden, send_dir)
    if emulator_dir is not None:
        emulator_base = validate_path(emulator_dir)
    else:
        emulator_base = os.path.join(send_path, "emulators")

    lister = flatpak_lister if flatpak_lister is not None else _cached_flatpak_lister
    env_map: Mapping[str, str]
    if env is None:
        env_map = os.environ
    else:
        env_map = {str(key): str(value) for key, value in dict(env).items()}

    injected = any(
        value is not None
        for value in (
            emulator_dir,
            flatpak_lister,
            path_exists,
            path_isdir,
            list_dir,
            which,
            home,
            send_dir,
            env,
            arch,
        )
    )
    return _Probe(
        exists=path_exists if path_exists is not None else os.path.exists,
        isdir=path_isdir if path_isdir is not None else os.path.isdir,
        list_dir=list_dir if list_dir is not None else _default_list_dir,
        which=which if which is not None else shutil.which,
        home=home_path,
        send_dir=send_path,
        emulator_base=emulator_base,
        env=env_map,
        arch=_resolve_arch(arch),
        flatpak_apps=_resolve_flatpak_apps(lister),
        pure=(not injected) and _emulator_manager is not None,
    )


# ---------------------------------------------------------------------------
# 平台规格（优先 emulator_manager，回退内置表）
# ---------------------------------------------------------------------------


def _version_from_spec(spec: Any, fallback: str) -> str:
    try:
        tag = str(getattr(spec, "download_base", "") or "").rstrip("/").rsplit("/", 1)[-1]
    except Exception:
        return fallback
    tag = tag.strip()
    return tag or fallback


def _get_profile(platform: Any) -> _PlatformProfile:
    key = _normalize_platform(platform)
    base = _PROFILES[key]
    if key == PC_PLATFORM or _emulator_manager is None:
        return base
    try:
        spec = _emulator_manager.get_spec(key)
    except Exception:
        spec = None
    if spec is None:
        return base
    try:
        updates: Dict[str, Any] = {}
        if getattr(spec, "name", ""):
            updates["emulator"] = str(spec.name)
        if getattr(spec, "adapter", ""):
            updates["adapter"] = str(spec.adapter)
        if getattr(spec, "env_var", ""):
            updates["env_var"] = str(spec.env_var)
        if getattr(spec, "flatpak_id", ""):
            updates["flatpak_id"] = str(spec.flatpak_id)
        state_key = str(getattr(spec, "state_key", "") or "").strip()
        if state_key:
            updates["state_key"] = state_key
        if bool(getattr(spec, "bios_required", False)):
            updates["bios_required"] = True
        if bool(getattr(spec, "setup_required", False)):
            updates["setup_required"] = True
        updates["version"] = _version_from_spec(spec, base.version)
        assets = getattr(spec, "assets", None)
        if isinstance(assets, Mapping) and assets:
            updates["arch_support"] = tuple(str(key) for key in assets.keys())
        return replace(base, **updates)
    except Exception as exc:  # 规格补全失败不影响内置回退
        _LOGGER.warning("emulator_health: 读取 %s 的 EmulatorSpec 失败: %s", key, exc)
        return base


# ---------------------------------------------------------------------------
# 安装状态探测
# ---------------------------------------------------------------------------

_INSTALL_MARKERS = {
    "apprun",
    "squashfs-root",
    "usr",
    "portable.txt",
    "portable.ini",
    "qt.ini",
    "memstick",
}
_EXECUTABLE_NAMES = {
    "mgba",
    "mgba-qt",
    "ppsspp",
    "melonds",
    "duckstation",
    "duckstation-qt",
    "mesen",
    "azahar",
    "pcsx2",
    "rpcs3",
    "eden",
}


def _looks_like_install_dir(probe: _Probe, path: str) -> bool:
    """判断目录是否像已解包/安装的模拟器（空目录、无效目录返回 False）。

    关键点：`emulators/` 根目录下的 duckstation/eden 等“状态目录”也是目录名，
    不能只凭名字当可执行文件 —— 同名项必须确认不是目录，避免把安装根目录
    误判成某个平台的安装。
    """
    if not _is_dir(probe, path):
        return False
    names = _list_names(probe, path)
    if not names:
        return False
    for name in names:
        lower = name.lower()
        full = os.path.join(path, name)
        is_dir = _is_dir(probe, full)
        if is_dir:
            if lower in {"usr", "memstick", "squashfs-root"}:
                return True
            continue
        if lower in _INSTALL_MARKERS:
            return True
        if lower.endswith(".appimage") or lower in _EXECUTABLE_NAMES:
            return True
    # AppImage 解包后真正可执行文件在 squashfs-root/ 内（或 Mesen 一类 zip 的子目录里）。
    for name in names:
        full = os.path.join(path, name)
        if not _is_dir(probe, full):
            continue
        lower = name.lower()
        if lower == "squashfs-root":
            sub = _list_names(probe, full)
            if any(item.lower() in {"apprun", "usr"} for item in sub):
                return True
            if _list_names(probe, os.path.join(full, "usr", "bin")):
                return True
            continue
        for entry in _list_names(probe, full):
            entry_lower = entry.lower()
            if entry_lower in _EXECUTABLE_NAMES or entry_lower.endswith(".appimage") or entry_lower == "apprun":
                return True
    return False


def _managed_candidates(profile: _PlatformProfile, probe: _Probe) -> Tuple[str, ...]:
    base = probe.emulator_base
    if not base:
        return ()
    rows: List[str] = [base]
    key = profile.state_key or profile.platform
    rows.append(os.path.join(base, key, probe.arch))
    rows.append(os.path.join(base, key))
    if profile.platform == "gba":  # 旧版 mGBA 解包目录：emulators/<arch>/
        rows.append(os.path.join(base, probe.arch))
    unique: List[str] = []
    for row in rows:
        if row and row not in unique:
            unique.append(os.path.normpath(row))
    return tuple(unique)


def _detect_install(profile: _PlatformProfile, probe: _Probe) -> _InstallState:
    env_present = False
    env_value = ""
    if profile.env_var:
        raw_env = probe.env.get(profile.env_var, "") if probe.env else ""
        env_value = str(raw_env or "").strip()
        if env_value:
            expanded = _safe_expand(env_value, probe.home)
            if expanded and _exists(probe, expanded) and not _is_dir(probe, expanded):
                return _InstallState(True, "env", expanded, True, env_value, False)
            env_present = True
    env_bad = env_present  # 环境变量已设置但路径无效：即使其它方式安装成功也要提示

    if profile.flatpak_id and probe.flatpak_apps is not None:
        wanted = profile.flatpak_id.strip()
        if wanted in probe.flatpak_apps:
            return _InstallState(True, "flatpak", "", env_present, env_value, env_bad)

    for candidate in _managed_candidates(profile, probe):
        if _looks_like_install_dir(probe, candidate):
            return _InstallState(True, "managed", candidate, env_present, env_value, env_bad)

    if probe.pure:
        try:
            spec = _emulator_manager.get_spec(profile.platform)  # type: ignore[union-attr]
            command = _emulator_manager.installed_command(spec) if spec is not None else None
        except Exception:
            command = None
        if command:
            install_path = os.path.dirname(os.path.realpath(os.path.expanduser(str(command))))
            return _InstallState(True, "managed", install_path, env_present, env_value, env_bad)

    for name in profile.system_commands:
        try:
            found = probe.which(name)
        except Exception:
            found = None
        if found:
            return _InstallState(True, "system", str(found), env_present, env_value, env_bad)

    return _InstallState(False, "", "", env_present, env_value, env_bad)


# ---------------------------------------------------------------------------
# BIOS / 固件 / keys 探测
# ---------------------------------------------------------------------------


def _bios_target_dirs(profile: _PlatformProfile, probe: _Probe) -> Tuple[str, ...]:
    if profile.bios_kind == "ps1":
        return tuple(_expand_home(probe, item) for item in _PS1_DEPLOY_DIRS)
    if profile.bios_kind == "ps2":
        return tuple(_expand_home(probe, item) for item in _PS2_DEPLOY_DIRS)
    if profile.bios_kind == "nds":
        return tuple(_expand_home(probe, item) for item in _NDS_DATA_DIRS)
    return ()


def _detect_bios(
    profile: _PlatformProfile,
    probe: _Probe,
    install: _InstallState,
) -> Optional[_AssetState]:
    kind = profile.bios_kind
    if not kind:
        return None
    source_dir = os.path.join(probe.send_dir, "bios", profile.platform)
    names = _staging_names(probe, source_dir)
    targets = list(_bios_target_dirs(profile, probe))
    if install.method == "managed" and install.install_path:
        # melonDS 直接读取安装根目录；PS1/PS2 portable 布局则是 <根>/bios。
        if kind == "nds":
            targets.insert(0, install.install_path)
        else:
            targets.append(os.path.join(install.install_path, "bios"))
    dedup: List[str] = []
    for target in targets:
        if target and target not in dedup:
            dedup.append(target)
    targets = tuple(dedup)

    if kind == "nds":
        wanted = {name.lower() for name in NDS_BIOS_NAMES}
        staged = any(name.lower() in wanted for name in names)
        deployed = _any_dir_has_name(probe, targets, wanted)
    else:  # ps1 / ps2：bios 目录里任意 .bin/.rom
        staged = any(_suffix_in(name, (".bin", ".rom")) for name in names)
        deployed = _any_dir_has_suffix(probe, targets, (".bin", ".rom"))
    return _AssetState(
        required=bool(profile.bios_required),
        present=bool(staged or deployed),
        staged=bool(staged),
        deployed=bool(deployed),
        copyable=bool(staged),
        source_dir=source_dir,
        target_dirs=targets,
    )


def _firmware_target_dirs(
    profile: _PlatformProfile,
    probe: _Probe,
    install: _InstallState,
) -> Tuple[str, ...]:
    kind = profile.firmware_kind
    if kind == "3ds":
        roots = [_expand_home(probe, template) for template in _3DS_DATA_ROOTS]
        return tuple(os.path.join(root, "sysdata") for root in roots)
    if kind == "ps3":
        return tuple(_expand_home(probe, template) for template in _PS3_DEV_FLASH_DIRS)
    if kind == "switch":
        return (_expand_home(probe, _SWITCH_EDEN_REGISTERED_DIR),)
    if kind == "nds":
        dirs = [_expand_home(probe, template) for template in _NDS_DATA_DIRS]
        if install.method == "managed" and install.install_path:
            dirs.insert(0, install.install_path)
        return tuple(dirs)
    return ()


def _detect_firmware(
    profile: _PlatformProfile,
    probe: _Probe,
    install: _InstallState,
) -> Optional[_AssetState]:
    kind = profile.firmware_kind
    if not kind:
        return None
    source_dir = os.path.join(probe.send_dir, "bios", profile.platform)
    names = _staging_names(probe, source_dir)
    targets = _firmware_target_dirs(profile, probe, install)

    if kind == "3ds":
        roots = [_expand_home(probe, template) for template in _3DS_DATA_ROOTS]
        deployed = any(
            _has_entries(probe, os.path.join(root, "sysdata"))
            or _has_entries(probe, os.path.join(root, "nand"))
            for root in roots
        )
        sysdata_dir = os.path.join(source_dir, "sysdata")
        has_sysdata = _has_entries(probe, sysdata_dir)
        has_user_tree = any(
            _has_entries(probe, os.path.join(source_dir, name))
            for name in ("nand", "sdmc")
        )
        archives = [name for name in names if _suffix_in(name, _ARCHIVE_SUFFIXES)]
        loose = [name for name in names if "." in name and not _suffix_in(name, _ARCHIVE_SUFFIXES)]
        staged = bool(has_sysdata or has_user_tree or archives or loose)
        copyable = bool(has_sysdata or has_user_tree or loose)
    elif kind == "ps3":
        deployed = any(_has_entries(probe, target) for target in targets)
        pups = any(_suffix_in(name, (".pup",)) for name in names)
        staged = bool(pups)
        copyable = False  # PUP 必须由 RPCS3 安装，不能直接复制
    elif kind == "switch":
        deployed = any(_has_entries(probe, target) for target in targets)
        ncas = any(_suffix_in(name, (".nca",)) for name in names)
        archives = any(_suffix_in(name, _ARCHIVE_SUFFIXES) for name in names)
        staged = bool(ncas or archives)
        copyable = bool(ncas)
    else:  # nds
        wanted = {name.lower() for name in NDS_FIRMWARE_NAMES}
        staged = any(name.lower() in wanted for name in names)
        deployed = _any_dir_has_name(probe, targets, wanted)
        copyable = staged

    return _AssetState(
        required=bool(profile.firmware_required),
        present=bool(staged or deployed),
        staged=bool(staged),
        deployed=bool(deployed),
        copyable=bool(copyable),
        source_dir=source_dir,
        target_dirs=targets,
    )


def _detect_keys(
    profile: _PlatformProfile,
    probe: _Probe,
    install: _InstallState,
) -> Optional[_AssetState]:
    if profile.keys_kind != "switch":
        return None
    source_dir = os.path.join(probe.send_dir, "bios", profile.platform)
    names = _staging_names(probe, source_dir)
    target = _expand_home(probe, _SWITCH_EDEN_KEYS_DIR)
    staged = any(_suffix_in(name, SWITCH_KEY_SUFFIXES) for name in names)
    deployed = _any_dir_has_suffix(probe, (target,), SWITCH_KEY_SUFFIXES)
    return _AssetState(
        required=bool(profile.keys_required),
        present=bool(staged or deployed),
        staged=bool(staged),
        deployed=bool(deployed),
        copyable=bool(staged),
        source_dir=source_dir,
        target_dirs=(target,),
    )


def _suffix_in(name: str, suffixes: Sequence[str]) -> bool:
    lower = str(name or "").lower()
    return any(lower.endswith(suffix) for suffix in suffixes)


def _any_dir_has_name(probe: _Probe, dirs: Sequence[str], wanted: set) -> bool:
    for directory in dirs:
        if _dir_has_names(probe, directory, lambda name: name.lower() in wanted):
            return True
    return False


def _any_dir_has_suffix(probe: _Probe, dirs: Sequence[str], suffixes: Sequence[str]) -> bool:
    for directory in dirs:
        if _dir_has_names(probe, directory, lambda name: _suffix_in(name, suffixes)):
            return True
    return False


# ---------------------------------------------------------------------------
# 版本 / 配置 / 存档目录
# ---------------------------------------------------------------------------

_VERSION_FILES = ("version.txt", ".freedeckcy-version", "VERSION")
_SEMVER_RE = re.compile(r"^v?(\d+(?:\.\d+){0,3})", re.IGNORECASE)


def _read_installed_version(probe: _Probe, install: _InstallState) -> str:
    if install.method != "managed" or not install.install_path:
        return ""
    for name in _VERSION_FILES:
        path = os.path.join(install.install_path, name)
        if not _exists(probe, path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(4096)
        except Exception:
            continue
        first = text.strip().splitlines()[0].strip() if text.strip() else ""
        if first and len(first) <= 80:
            return first
    return ""


def _parse_semver(value: Any) -> Optional[Tuple[int, ...]]:
    match = _SEMVER_RE.match(str(value or "").strip())
    if not match:
        return None
    parts = [int(piece) for piece in match.group(1).split(".")]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def _expected_save_dirs(
    profile: _PlatformProfile,
    probe: _Probe,
    install: _InstallState,
) -> Tuple[str, ...]:
    rows: List[str] = []
    for template in profile.save_dirs:
        expanded = _expand_home(probe, template)
        if expanded:
            rows.append(expanded)
    if install.method == "managed" and install.install_path:
        for sub in profile.portable_saves:
            rows.append(os.path.normpath(os.path.join(install.install_path, sub)))
    unique: List[str] = []
    for row in rows:
        if row and row not in unique:
            unique.append(row)
    return tuple(unique)


def _missing_config_files(profile: _PlatformProfile, probe: _Probe, install: _InstallState) -> Tuple[str, ...]:
    if install.method != "managed" or not install.install_path:
        return ()
    wanted = _PORTABLE_CONFIG_FILES.get(profile.platform, ())
    missing: List[str] = []
    for relative in wanted:
        path = os.path.normpath(os.path.join(install.install_path, relative))
        if not _exists(probe, path):
            missing.append(path)
    return tuple(missing)


# ---------------------------------------------------------------------------
# 健康报告
# ---------------------------------------------------------------------------


def _issue(code: str, severity: str, message: str, fix: str) -> Dict[str, str]:
    return {"code": code, "severity": severity, "message": message, "fix": fix}


def _pc_report(profile: _PlatformProfile, probe: _Probe) -> Dict[str, Any]:
    return {
        "platform": profile.platform,
        "emulator": "",
        "installed": True,
        "version": "",
        "method": "native",
        "bios_required": False,
        "firmware_required": False,
        "keys_required": False,
        "setup_required": False,
        "bios_present": True,
        "firmware_present": True,
        "keys_present": True,
        "save_dirs": [],
        "save_dirs_expected": [],
        "issues": [],
        "ok": True,
        "install_path": "",
        "flatpak_id": "",
        "bios_dir": "",
        "firmware_dir": "",
        "keys_dir": "",
        "version_source": "",
        "version_expected": "",
        "arch": probe.arch,
        "asset_dirs": {},
        "config_missing": [],
    }


def _asset_dirs_payload(states: Mapping[str, Optional[_AssetState]]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    for label, state in states.items():
        if state is None:
            continue
        payload[label] = {
            "required": state.required,
            "present": state.present,
            "staged": state.staged,
            "deployed": state.deployed,
            "copyable": state.copyable,
            "source": state.source_dir,
            "targets": list(state.target_dirs),
        }
    return payload


def check_platform(
    platform: str,
    *,
    emulator_dir: Any = None,
    flatpak_lister: Any = None,
    path_exists: Any = None,
    path_isdir: Any = None,
    list_dir: Any = None,
    which: Any = None,
    home: Any = None,
    send_dir: Any = None,
    env: Any = None,
    arch: Any = None,
) -> Dict[str, Any]:
    """检查单个平台的模拟器环境，返回健康报告字典（只读，不修复）。

    参数：
      platform: 平台名（见 SUPPORTED_PLATFORMS，大小写不敏感）。
      emulator_dir: 模拟器安装根目录；默认 `<send_dir>/emulators`。可传单个平台
        的安装根目录（目录本身像模拟器安装时会直接识别）。
      flatpak_lister: 可调用对象，返回已安装 Flatpak app id 的可迭代对象/映射；
        返回 None 表示无法获取（未知），返回空序列表示“没有已安装的 Flatpak”。
      path_exists / path_isdir / list_dir / which: 路径/目录探测注入；默认只读本机文件系统。
      home / send_dir: 覆盖用户目录与 freedeckCY 数据目录（测试用）。
      env: 覆盖环境变量映射（默认 os.environ，用于读取 FREEDECKCY_*_BIN）。
      arch: 覆盖当前架构（默认 runtime_arch / platform.machine）。

    未知平台、非法路径会抛 ValueError。
    """
    profile = _get_profile(platform)
    _validate_inputs(
        emulator_dir=emulator_dir,
        flatpak_lister=flatpak_lister,
        path_exists=path_exists,
        path_isdir=path_isdir,
        list_dir=list_dir,
        which=which,
        home=home,
        send_dir=send_dir,
        env=env,
        arch=arch,
    )
    if profile.platform == PC_PLATFORM:
        probe = _Probe(
            exists=path_exists or os.path.exists,
            isdir=path_isdir or os.path.isdir,
            list_dir=list_dir or _default_list_dir,
            which=which or shutil.which,
            home=str(os.path.expanduser("~")) if home is None else validate_path(home),
            send_dir="",
            emulator_base="",
            env={},
            arch=_resolve_arch(arch),
            flatpak_apps=None,
            pure=False,
        )
        return _pc_report(profile, probe)

    probe = _build_probe(
        emulator_dir=emulator_dir,
        flatpak_lister=flatpak_lister,
        path_exists=path_exists,
        path_isdir=path_isdir,
        list_dir=list_dir,
        which=which,
        home=home,
        send_dir=send_dir,
        env=env,
        arch=arch,
    )
    install = _detect_install(profile, probe)
    bios = _detect_bios(profile, probe, install)
    firmware = _detect_firmware(profile, probe, install)
    keys = _detect_keys(profile, probe, install)

    issues: List[Dict[str, str]] = []
    arch_supported = (not profile.arch_support) or (probe.arch in profile.arch_support)
    if not arch_supported and not install.installed:
        issues.append(
            _issue(
                "arch_unsupported",
                SEVERITY_WARNING,
                f"当前架构（{probe.arch}）没有 {profile.emulator} 官方包",
                "可尝试系统包管理器或 Flatpak 安装该模拟器",
            )
        )
    if not install.installed:
        issues.append(
            _issue(
                "emulator_missing",
                SEVERITY_ERROR,
                f"未检测到 {profile.emulator}（{profile.platform.upper()} 模拟器）",
                f"在游戏库安装 {profile.platform.upper()} 游戏时会自动安装，或手动安装 {profile.emulator} 后刷新",
            )
        )
    if install.env_bad:
        issues.append(
            _issue(
                "env_override_missing",
                SEVERITY_WARNING,
                f"环境变量 {profile.env_var} 指向的路径不存在：{install.env_value}",
                f"修正或删除 {profile.env_var}，让其指向可执行的 {profile.emulator}",
            )
        )

    for label, state in (("bios", bios), ("firmware", firmware), ("keys", keys)):
        if state is None:
            continue
        if not state.present and (state.required or install.installed):
            severity = SEVERITY_ERROR if state.required else SEVERITY_INFO
            issues.append(
                _issue(
                    f"{label}_missing",
                    severity,
                    f"未检测到 {profile.emulator} {label.upper()}",
                    _missing_asset_fix(profile, label, state.source_dir),
                )
            )
        elif state.present and not state.deployed and (state.required or install.installed):
            severity = SEVERITY_WARNING if state.required else SEVERITY_INFO
            fix = (
                f"点击修复复制到模拟器目录（{state.target_dirs[0]}）"
                if state.copyable and state.target_dirs
                else _missing_asset_fix(profile, label, state.source_dir)
            )
            issues.append(
                _issue(
                    f"{label}_not_deployed",
                    severity,
                    f"检测到 {label.upper()} 文件但尚未部署到 {profile.emulator} 使用的目录",
                    fix,
                )
            )

    save_expected = _expected_save_dirs(profile, probe, install)
    save_dirs = [path for path in save_expected if _is_dir(probe, path)]
    if install.installed and not save_dirs:
        issues.append(
            _issue(
                "save_dir_missing",
                SEVERITY_INFO,
                "尚未发现模拟器存档目录",
                "启动一次模拟器并保存游戏后，存档目录会自动生成",
            )
        )

    detected_version = _read_installed_version(probe, install)
    version_expected = profile.version
    if install.installed:
        version = detected_version or version_expected
        version_source = "detected" if detected_version else ("expected" if version_expected else "unknown")
    else:
        version = ""
        version_source = ""

    if install.installed and detected_version and version_expected:
        found = _parse_semver(detected_version)
        expected = _parse_semver(version_expected)
        if found is not None and expected is not None and found != expected:
            issues.append(
                _issue(
                    "version_mismatch",
                    SEVERITY_WARNING,
                    f"检测到 {profile.emulator} 版本 {detected_version}，与预期 {version_expected} 不一致",
                    "重新安装该模拟器以更新到 freedeckCY 适配的版本",
                )
            )

    ok = not any(issue["severity"] in (SEVERITY_ERROR, SEVERITY_WARNING) for issue in issues)
    assets = _asset_dirs_payload({"bios": bios, "firmware": firmware, "keys": keys})
    config_missing = list(_missing_config_files(profile, probe, install))
    return {
        "platform": profile.platform,
        "emulator": profile.emulator,
        "installed": bool(install.installed),
        "version": version,
        "method": install.method,
        "bios_required": bool(profile.bios_required),
        "firmware_required": bool(profile.firmware_required),
        "keys_required": bool(profile.keys_required),
        "setup_required": bool(profile.setup_required),
        "bios_present": _asset_present(bios, bool(profile.bios_required)),
        "firmware_present": _asset_present(firmware, bool(profile.firmware_required)),
        "keys_present": _asset_present(keys, bool(profile.keys_required)),
        "save_dirs": save_dirs,
        "save_dirs_expected": list(save_expected),
        "issues": issues,
        "ok": ok,
        "install_path": install.install_path,
        "flatpak_id": profile.flatpak_id,
        "bios_dir": os.path.join(probe.send_dir, "bios", profile.platform) if bios else "",
        "firmware_dir": os.path.join(probe.send_dir, "bios", profile.platform) if firmware else "",
        "keys_dir": os.path.join(probe.send_dir, "bios", profile.platform) if keys else "",
        "version_source": version_source,
        "version_expected": version_expected,
        "arch": probe.arch,
        "asset_dirs": assets,
        "config_missing": config_missing,
    }


def _asset_present(state: Optional[_AssetState], required: bool) -> bool:
    if state is None:
        # 该平台没有这种资产：未要求视为已满足（与 emulator_status 的约定一致）。
        return not required
    return bool(state.present)


def _missing_asset_fix(profile: _PlatformProfile, label: str, source_dir: str) -> str:
    hints = {
        ("bios", "ps1"): "把 scph*.bin 放到 BIOS 目录",
        ("bios", "ps2"): "把 PS2 BIOS（scph*.bin 等）放到 BIOS 目录",
        ("bios", "nds"): "把 bios7.bin / bios9.bin 放到 BIOS 目录（可选）",
        ("firmware", "3ds"): "把 Azahar/Citra 的 sysdata（或含 nand/、sdmc/ 的目录/压缩包）放到固件目录",
        ("firmware", "ps3"): "把 PS3UPDAT.PUP 放到固件目录，并在 RPCS3 中安装",
        ("firmware", "switch"): "把 Switch 固件（含 .nca 的目录或压缩包）放到固件目录",
        ("firmware", "nds"): "把 firmware.bin 放到固件目录（可选）",
        ("keys", "switch"): "把 prod.keys / title.keys 放到 keys 目录",
    }
    hint = hints.get((label, profile.platform), f"把 {label} 文件放到对应目录")
    suffix = f"：{source_dir}" if source_dir else ""
    return hint + suffix


def check_all(
    platforms: Any = None,
    *,
    emulator_dir: Any = None,
    flatpak_lister: Any = None,
    path_exists: Any = None,
    path_isdir: Any = None,
    list_dir: Any = None,
    which: Any = None,
    home: Any = None,
    send_dir: Any = None,
    env: Any = None,
    arch: Any = None,
) -> Dict[str, Any]:
    """检查多个平台（默认全部支持平台），返回 {ok, items, totals}。"""
    if platforms is None:
        requested: List[Any] = list(SUPPORTED_PLATFORMS)
    elif isinstance(platforms, (str, bytes)):
        requested = [platforms]
    else:
        try:
            requested = list(platforms)
        except TypeError as exc:
            raise ValueError("platforms 必须是平台名或平台名序列") from exc

    normalized: List[str] = []
    for name in requested:
        key = _normalize_platform(name)
        if key not in normalized:
            normalized.append(key)

    # 同一次 check_all 内 Flatpak 列表只读取一次（注入的 lister 也只调用一次）。
    shared_lister: Any = flatpak_lister
    if flatpak_lister is not None:
        cache: Dict[str, Any] = {"done": False, "value": None}

        def _memoized_lister() -> Any:
            if not cache["done"]:
                cache["value"] = _normalize_flatpak_apps(flatpak_lister())
                cache["done"] = True
            return cache["value"]

        shared_lister = _memoized_lister

    items: List[Dict[str, Any]] = []
    for key in normalized:
        items.append(
            check_platform(
                key,
                emulator_dir=emulator_dir,
                flatpak_lister=shared_lister,
                path_exists=path_exists,
                path_isdir=path_isdir,
                list_dir=list_dir,
                which=which,
                home=home,
                send_dir=send_dir,
                env=env,
                arch=arch,
            )
        )

    severity_counts = {SEVERITY_ERROR: 0, SEVERITY_WARNING: 0, SEVERITY_INFO: 0}
    for item in items:
        for issue in item.get("issues") or []:
            severity = str(issue.get("severity") or "")
            if severity in severity_counts:
                severity_counts[severity] += 1
    ok_count = sum(1 for item in items if item.get("ok"))
    installed_count = sum(1 for item in items if item.get("installed"))
    totals = {
        "total": len(items),
        "ok": ok_count,
        "needs_repair": len(items) - ok_count,
        "installed": installed_count,
        "missing": len(items) - installed_count,
        "issues": sum(severity_counts.values()),
        "errors": severity_counts[SEVERITY_ERROR],
        "warnings": severity_counts[SEVERITY_WARNING],
        "infos": severity_counts[SEVERITY_INFO],
    }
    return {"ok": ok_count == len(items), "items": items, "totals": totals}


# ---------------------------------------------------------------------------
# 修复计划（只描述动作，不执行）
# ---------------------------------------------------------------------------

_ACTION_SAFE = {"safe": True}


def _action(kind: str, **payload: Any) -> Dict[str, Any]:
    action: Dict[str, Any] = {"type": kind}
    action.update(payload)
    action.update(_ACTION_SAFE)
    return action


def _dedupe_actions(actions: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for action in actions:
        key = (
            str(action.get("type") or ""),
            str(action.get("path") or ""),
            str(action.get("source") or ""),
            tuple(action.get("targets") or ()),
            tuple(action.get("paths") or ()),
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(action)
    return rows


def _dedupe_strings(values: Iterable[str]) -> List[str]:
    rows: List[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in rows:
            rows.append(text)
    return rows


def _action_targets(info: Any) -> Tuple[str, ...]:
    if not isinstance(info, Mapping):
        return ()
    targets = info.get("targets")
    if not isinstance(targets, (list, tuple)):
        return ()
    rows: List[str] = []
    for target in targets:
        text = str(target or "").strip()
        if text and text not in rows:
            rows.append(text)
    return tuple(rows)


def _plan_for_report(report: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(report, Mapping):
        raise ValueError("修复计划需要平台健康报告（dict）")
    platform = report.get("platform")
    profile = _get_profile(platform)
    issues = report.get("issues") or []
    if not isinstance(issues, (list, tuple)):
        raise ValueError("报告的 issues 字段必须是列表")
    codes: Dict[str, Mapping[str, Any]] = {}
    for issue in issues:
        if isinstance(issue, Mapping):
            code = str(issue.get("code") or "").strip()
            if code and code not in codes:
                codes[code] = issue

    if profile.platform == PC_PLATFORM:
        return {
            "platform": PC_PLATFORM,
            "emulator": "",
            "safe": True,
            "ok": bool(report.get("ok", True)),
            "actions": [],
            "manual_steps": [],
            "requires_user_files": False,
            "summary": "PC 游戏原生运行，无需模拟器修复",
        }

    emulator = str(report.get("emulator") or profile.emulator)
    actions: List[Dict[str, Any]] = []
    manual_steps: List[str] = []
    install_action = _action(
        "install_emulator",
        platform=profile.platform,
        emulator=emulator,
        label=f"安装 / 更新 {emulator}",
        detail="通过 freedeckCY 游戏库安装该平台游戏时自动安装，或手动安装后重新体检",
    )

    def add_issue_step(issue: Mapping[str, Any]) -> None:
        fix = str(issue.get("fix") or "").strip()
        if fix:
            manual_steps.append(fix)

    if "emulator_missing" in codes:
        actions.append(dict(install_action))
        add_issue_step(codes["emulator_missing"])
    if "arch_unsupported" in codes:
        add_issue_step(codes["arch_unsupported"])
    if "env_override_missing" in codes:
        add_issue_step(codes["env_override_missing"])

    asset_dirs = report.get("asset_dirs")
    if not isinstance(asset_dirs, Mapping):
        asset_dirs = {}

    def asset_source(label: str, fallback_key: str) -> str:
        info = asset_dirs.get(label) if isinstance(asset_dirs, Mapping) else None
        source = ""
        if isinstance(info, Mapping):
            source = str(info.get("source") or "").strip()
        if not source:
            source = str(report.get(fallback_key) or "").strip()
        return source

    def add_open_dir(label: str, fallback_key: str, message: str) -> None:
        source = asset_source(label, fallback_key)
        if source:
            actions.append(
                _action(
                    "open_directory",
                    platform=profile.platform,
                    path=source,
                    label=message,
                )
            )

    bios_info = asset_dirs.get("bios") if isinstance(asset_dirs, Mapping) else None
    firmware_info = asset_dirs.get("firmware") if isinstance(asset_dirs, Mapping) else None
    keys_info = asset_dirs.get("keys") if isinstance(asset_dirs, Mapping) else None

    if "bios_missing" in codes:
        add_open_dir("bios", "bios_dir", "打开 BIOS 放置目录")
        add_issue_step(codes["bios_missing"])
    if "bios_not_deployed" in codes:
        source = asset_source("bios", "bios_dir")
        targets = _action_targets(bios_info)
        if isinstance(bios_info, Mapping) and bios_info.get("copyable") and source and targets:
            actions.append(
                _action(
                    "copy_bios",
                    platform=profile.platform,
                    source=source,
                    targets=list(targets),
                    label=f"复制 BIOS 到 {emulator} 目录",
                )
            )
        else:
            add_open_dir("bios", "bios_dir", "打开 BIOS 放置目录")
        add_issue_step(codes["bios_not_deployed"])

    if "firmware_missing" in codes:
        add_open_dir("firmware", "firmware_dir", "打开固件放置目录")
        add_issue_step(codes["firmware_missing"])
    if "firmware_not_deployed" in codes:
        source = asset_source("firmware", "firmware_dir")
        targets = _action_targets(firmware_info)
        if isinstance(firmware_info, Mapping) and firmware_info.get("copyable") and source and targets:
            actions.append(
                _action(
                    "copy_firmware",
                    platform=profile.platform,
                    source=source,
                    targets=list(targets),
                    label=f"部署 {emulator} 固件",
                )
            )
        else:
            add_open_dir("firmware", "firmware_dir", "打开固件目录（按模拟器提示安装）")
        add_issue_step(codes["firmware_not_deployed"])

    if "keys_missing" in codes:
        add_open_dir("keys", "keys_dir", "打开 keys 放置目录")
        add_issue_step(codes["keys_missing"])
    if "keys_not_deployed" in codes:
        source = asset_source("keys", "keys_dir")
        targets = _action_targets(keys_info)
        if isinstance(keys_info, Mapping) and keys_info.get("copyable") and source and targets:
            actions.append(
                _action(
                    "copy_keys",
                    platform=profile.platform,
                    source=source,
                    targets=list(targets),
                    label=f"复制 keys 到 {emulator} 数据目录",
                )
            )
        else:
            add_open_dir("keys", "keys_dir", "打开 keys 放置目录")
        add_issue_step(codes["keys_not_deployed"])

    if "version_mismatch" in codes:
        actions.append(dict(install_action, reason="version_mismatch"))
        add_issue_step(codes["version_mismatch"])
    if "save_dir_missing" in codes:
        add_issue_step(codes["save_dir_missing"])

    config_missing = report.get("config_missing")
    if isinstance(config_missing, (list, tuple)) and config_missing:
        config_paths = _dedupe_strings(str(path or "") for path in config_missing)
        if config_paths:
            actions.append(
                _action(
                    "write_config",
                    platform=profile.platform,
                    paths=config_paths,
                    optional=True,
                    label=f"写入 {emulator} 便携配置（全屏 / BIOS 搜索目录）",
                )
            )

    actions = _dedupe_actions(actions)
    requires_user_files = any(
        code in codes
        for code in (
            "bios_missing",
            "bios_not_deployed",
            "firmware_missing",
            "firmware_not_deployed",
            "keys_missing",
            "keys_not_deployed",
        )
    )
    ok = bool(report.get("ok", not actions))
    if not actions and ok:
        summary = "环境正常，无需修复"
    elif ok:
        summary = "环境正常，可执行可选配置动作"
    elif not report.get("installed"):
        summary = f"{emulator} 未安装，可先安装再体检"
    else:
        summary = f"发现 {len(issues)} 项检查结果，可按动作安全修复"
    return {
        "platform": profile.platform,
        "emulator": emulator,
        "safe": True,
        "ok": ok,
        "actions": actions,
        "manual_steps": _dedupe_strings(manual_steps),
        "requires_user_files": requires_user_files,
        "summary": summary,
    }


def build_repair_plan(report: Any) -> Dict[str, Any]:
    """根据健康报告生成修复计划（只返回动作描述，不执行任何操作）。

    接受三种输入：
      - `check_platform()` 返回的单平台报告 -> 单平台计划；
      - `check_all()` 返回的聚合报告（含 items）-> 聚合计划；
      - 报告列表 -> 聚合计划。
    未知平台/格式非法抛 ValueError。
    """
    if isinstance(report, (list, tuple)):
        return _aggregate_plan(list(report))
    if not isinstance(report, Mapping):
        raise ValueError("修复计划需要健康报告（dict / list）")
    items = report.get("items")
    if isinstance(items, (list, tuple)):
        return _aggregate_plan(list(items), totals=report.get("totals"))
    return _plan_for_report(report)


def _aggregate_plan(
    reports: Sequence[Any],
    totals: Any = None,
) -> Dict[str, Any]:
    plans: List[Dict[str, Any]] = []
    for row in reports:
        if not isinstance(row, Mapping):
            raise ValueError("报告列表中的每一项都必须是 dict")
        plans.append(_plan_for_report(row))
    actions: List[Dict[str, Any]] = []
    manual_steps: List[str] = []
    for plan in plans:
        actions.extend(plan.get("actions") or [])
        manual_steps.extend(plan.get("manual_steps") or [])
    actions = _dedupe_actions(actions)
    ok = all(bool(plan.get("ok")) for plan in plans) if plans else True
    result: Dict[str, Any] = {
        "safe": True,
        "ok": ok,
        "actions": actions,
        "items": plans,
        "manual_steps": _dedupe_strings(manual_steps),
        "requires_user_files": any(bool(plan.get("requires_user_files")) for plan in plans),
        "summary": (
            "全部平台环境正常，无需修复"
            if ok
            else f"{sum(1 for plan in plans if not plan.get('ok'))} 个平台需要处理"
        ),
    }
    if isinstance(totals, Mapping):
        result["totals"] = dict(totals)
    return result
