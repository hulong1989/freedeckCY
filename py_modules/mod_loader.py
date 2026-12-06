"""游戏 Mod 加载器检测 / 安装 / 原生 Mod 目录管理核心（纯 stdlib、可单元测试）。

本模块负责「本地游戏 Mod 加载器管理器」的纯文件系统核心逻辑，供上层服务
（Decky service / UI）调用：

- ``LOADERS``：内置加载器规格（BepInEx / MelonLoader / SMAPI / SKSE / ReShade），
  包含标识名、展示名、标记文件、原生 Mod 目录与是否支持原生启停；
- ``detect_loader``：根据游戏目录里的文件启发式判断运行时（Unity / Mono /
  IL2CPP）与已安装的加载器，给出候选、已安装列表与推荐加载器；
- ``install_loader``：从**用户提供的本地、已解压的加载器文件目录**复制安装；
  不下载、不执行；拒绝符号链接 / 路径穿越 / 覆盖非加载器文件；
- ``loader_mod_dir`` / ``classify_loader_files``：把加载器原生 Mod 目录与用户
  选择的 Mod 源文件映射出来，交给现有 ``mod_manager`` 使用；
- ``set_native_mod_enabled``：直接启停加载器原生 Mod（BepInEx/MelonLoader 的
  ``.dll`` ↔ ``.dll.disabled``，SMAPI/MelonLoader 的 ``Mods/<name>`` ↔
  ``Mods.disabled/<name>``）；ReShade / SKSE 不支持，返回 ``False``；
- ``remove_loader``：只卸载加载器自身的标记文件 / 目录，默认保留 Mod 目录；
- ``list_loader_backups``：只读列出 ``.freedeckcy-loader-backup/`` 下的安装备份
  （文件清单 / 大小 / 时间 / 推断的加载器类型），跳过符号链接与损坏备份；
- ``restore_loader_backup``：把一个安装备份安全恢复回游戏目录（覆盖前校验、
  失败 best effort 回滚；备份目录保留，可重复恢复）；
- ``scan_native_mods``：只读扫描加载器原生 Mod 目录，识别现有启用 / 禁用状态
  （``.dll`` ↔ ``.dll.disabled``、``Mods`` ↔ ``Mods.disabled``）；
  ReShade 不支持原生扫描（``supported=False``）；
- ``uninstall_loader``：``remove_loader`` 的便捷包装，返回
  ``{removed, kept_mods, message}``，默认保留 Mod 目录。

安全边界
--------
- 只做本地文件系统操作：**不联网、不下载、不执行任何加载器或 Mod 文件**；
- 所有写入都限定在 ``game_root`` 内，拒绝符号链接与 ``..`` 越界路径；
- 安装前先做完整预检（源树、目标路径、覆盖对象），避免安装到一半才发现
  不合法；被覆盖的加载器文件先备份到
  ``<game_root>/.freedeckcy-loader-backup/<timestamp>/``；
- 安装源必须是「已解压的目录」；压缩包路径会直接给出可读错误；
- 返回值全部为 JSON-safe 的 ``dict`` / ``list`` / ``str`` / ``bool`` / ``int``。

本模块不 import ``config`` / ``decky``，可在任意 Python 3.10+ 环境独立测试。

典型用法::

    info = detect_loader(game_root, game_title="Stardew Valley", appid="413150")
    if info["recommended"]:
        install_loader(game_root, info["recommended"], "/home/deck/Downloads/SMAPI")
    mod_info = classify_loader_files("/home/deck/Downloads/MyMod", "smapi")
    set_native_mod_enabled(game_root, "smapi", "Mods/MyMod", False)
    backups = list_loader_backups(game_root)
    if backups["items"]:
        restore_loader_backup(game_root, backups["items"][0]["id"])
    scan_native_mods(game_root, "smapi")         # 只读扫描 Mods/ 与 Mods.disabled/
    uninstall_loader(game_root, "smapi")         # 默认保留 Mods/
"""

from __future__ import annotations

import fnmatch
import glob as _glob
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("freedeckcy.mod_loader")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "LOADERS",
    "ModLoaderError",
    "BACKUP_DIR_NAME",
    "detect_loader",
    "install_loader",
    "list_loader_backups",
    "loader_mod_dir",
    "classify_loader_files",
    "restore_loader_backup",
    "scan_native_mods",
    "set_native_mod_enabled",
    "remove_loader",
    "uninstall_loader",
]

# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

BACKUP_DIR_NAME = ".freedeckcy-loader-backup"
"""安装加载器时，被覆盖文件的备份根目录（位于 game_root 下）。"""

MAX_SOURCE_FILES = 20000
"""单次安装允许的最大文件数（防止误选整个游戏目录）。"""

MAX_SOURCE_BYTES = 4 * 1024 ** 3
"""单次安装允许的最大总字节数（4 GiB）。"""

MAX_VERSION_PROBE_BYTES = 4 * 1024 ** 2
"""读取 DLL / 可执行文件内版本号时的最大读取字节数。"""

MAX_NAME = 100
"""展示名 / 版本号的最大长度。"""

MAX_PATH_LEN = 4096

MAX_NATIVE_MOD_ITEMS = 5000
"""``scan_native_mods`` 单次最多返回的原生 Mod 条目数（防误选巨大目录）。"""


# ---------------------------------------------------------------------------
# 加载器规格
# ---------------------------------------------------------------------------
#
# 每个条目的字段约定（都是公开契约，供上层 UI / 菜单直接读取）：
#
#   kind            内部标识（LOADERS 的 key，与 LOADERS[kind]["kind"] 一致）
#   display_name    展示名
#   marker_files    判定「已安装」的标记文件（相对 game_root，按优先级排列；
#                   支持 fnmatch 通配符，例如 skse64_*.dll）
#   mod_dir         原生 Mod 目录（相对 game_root，POSIX 分隔符）
#   native_disable  是否支持 set_native_mod_enabled（ReShade / SKSE 为 False）
#   platform        适用平台：unity / stardew / skyrim / universal
#
# 以下为内部实现字段，同样按只读约定暴露：
#   required_source_files  安装源目录里必须至少存在的关键文件
#   version_files          版本号探测顺序（文本/二进制均可，尽力而为）
#   disabled_mod_dir       原生启停时使用的禁用目录
#   mod_dir_aliases        兼容旧版布局的额外 Mod 目录
#   owned_dirs / owned_files / owned_globs
#                          加载器“自己的”目标路径：安装时只允许覆盖这些路径
#   remove_paths / remove_globs / protect_paths / prune_dirs
#                          卸载时删除 / 保留 / 顺手清理空目录的路径
#
# 注意：LOADERS 只描述事实，不做任何 I/O；所有字段均为 JSON-safe 值。

LOADERS: Dict[str, Dict[str, Any]] = {
    "beplinex": {
        "kind": "beplinex",
        "display_name": "BepInEx",
        "marker_files": [
            "BepInEx/core/BepInEx.dll",
            "BepInEx/core/BepInEx.Unity.IL2CPP.dll",
            "BepInEx/core/BepInEx.Unity.Mono.dll",
            "BepInEx/core/BepInEx.Preloader.dll",
            "BepInEx/version.txt",
            "doorstop_config.ini",
            "winhttp.dll",
        ],
        "required_source_files": [
            "BepInEx/core/BepInEx.dll",
            "BepInEx/core/BepInEx.Unity.IL2CPP.dll",
            "BepInEx/core/BepInEx.Unity.Mono.dll",
            "BepInEx/core/BepInEx.Preloader.dll",
            "BepInEx/version.txt",
            "doorstop_config.ini",
            "winhttp.dll",
        ],
        "version_files": [
            "BepInEx/version.txt",
            "BepInEx/core/version.txt",
            "BepInEx/core/BepInEx.dll",
            "BepInEx/core/BepInEx.Unity.IL2CPP.dll",
            "BepInEx/core/BepInEx.Unity.Mono.dll",
            "BepInEx/core/BepInEx.Preloader.dll",
            "version.txt",
        ],
        "mod_dir": "BepInEx/plugins",
        "disabled_mod_dir": "BepInEx/plugins.disabled",
        "mod_dir_aliases": [],
        "native_disable": True,
        "platform": "unity",
        "owned_dirs": ["BepInEx",],
        "owned_files": [
            "winhttp.dll",
            "doorstop_config.ini",
            ".doorstop_version",
        ],
        "owned_globs": [],
        "remove_paths": [
            "BepInEx/core",
            "BepInEx/config",
            "BepInEx/patchers",
            "BepInEx/monomod",
            "BepInEx/BepInEx.cfg",
            "BepInEx/LogOutput.log",
            "BepInEx/version.txt",
            "winhttp.dll",
            "doorstop_config.ini",
            ".doorstop_version",
        ],
        "remove_globs": [],
        "protect_paths": ["BepInEx/plugins", "BepInEx/plugins.disabled"],
        "prune_dirs": ["BepInEx",],
    },
    "melonloader": {
        "kind": "melonloader",
        "display_name": "MelonLoader",
        "marker_files": [
            "MelonLoader/MelonLoader.dll",
            "MelonLoader/net6/MelonLoader.dll",
            "MelonLoader/net35/MelonLoader.dll",
            "MelonLoader/version.txt",
            "dobby.dll",
            "version.dll",
        ],
        "required_source_files": [
            "MelonLoader/MelonLoader.dll",
            "MelonLoader/net6/MelonLoader.dll",
            "MelonLoader/net35/MelonLoader.dll",
            "MelonLoader/version.txt",
            "dobby.dll",
            "version.dll",
        ],
        "version_files": [
            "MelonLoader/version.txt",
            "MelonLoader/MelonLoader.dll",
            "MelonLoader/net6/MelonLoader.dll",
            "MelonLoader/net35/MelonLoader.dll",
            "version.txt",
        ],
        # MelonLoader 的原生 Mod 目录在游戏根目录（不是 MelonLoader/ 里）。
        "mod_dir": "Mods",
        "disabled_mod_dir": "Mods.disabled",
        "mod_dir_aliases": ["MelonLoader/Mods",],
        "native_disable": True,
        "platform": "unity",
        "owned_dirs": ["MelonLoader",],
        "owned_files": ["version.dll", "dobby.dll"],
        "owned_globs": [],
        "remove_paths": ["MelonLoader", "version.dll", "dobby.dll"],
        "remove_globs": [],
        "protect_paths": [
            "Mods",
            "Mods.disabled",
            "MelonLoader/Mods",
            "MelonLoader/Mods.disabled",
        ],
        "prune_dirs": ["MelonLoader",],
    },
    "smapi": {
        "kind": "smapi",
        "display_name": "SMAPI",
        "marker_files": [
            "StardewModdingAPI",
            "StardewModdingAPI.exe",
            "StardewModdingAPI.dll",
            "StardewModdingAPI.deps.json",
            "smapi-internal",
        ],
        "required_source_files": [
            "StardewModdingAPI",
            "StardewModdingAPI.exe",
            "StardewModdingAPI.dll",
            "StardewModdingAPI.deps.json",
            "smapi-internal",
        ],
        "version_files": [
            "StardewModdingAPI.deps.json",
            "StardewModdingAPI.exe",
            "StardewModdingAPI",
            "StardewModdingAPI.dll",
            "smapi-internal/version.txt",
        ],
        "mod_dir": "Mods",
        "disabled_mod_dir": "Mods.disabled",
        "mod_dir_aliases": [],
        "native_disable": True,
        "platform": "stardew",
        "owned_dirs": ["smapi-internal",],
        "owned_files": [
            "StardewModdingAPI",
            "StardewModdingAPI.exe",
            "StardewModdingAPI.dll",
            "StardewModdingAPI.deps.json",
            "StardewModdingAPI.runtimeconfig.json",
            "StardewModdingAPI.runtimeconfig.dev.json",
        ],
        "owned_globs": ["StardewModdingAPI.*",],
        "remove_paths": [
            "StardewModdingAPI",
            "StardewModdingAPI.exe",
            "StardewModdingAPI.dll",
            "StardewModdingAPI.deps.json",
            "StardewModdingAPI.runtimeconfig.json",
            "StardewModdingAPI.runtimeconfig.dev.json",
            "smapi-internal",
        ],
        "remove_globs": ["StardewModdingAPI.*",],
        "protect_paths": ["Mods", "Mods.disabled"],
        "prune_dirs": [],
    },
    "skse": {
        "kind": "skse",
        "display_name": "SKSE",
        "marker_files": [
            "skse64_loader.exe",
            "skse64_steam_loader.dll",
            "skse64_*.dll",
        ],
        "required_source_files": [
            "skse64_loader.exe",
            "skse64_steam_loader.dll",
            "skse64_*.dll",
        ],
        "version_files": ["skse64_loader.exe", "skse64_steam_loader.dll"],
        "mod_dir": "Data",
        "disabled_mod_dir": "",
        "mod_dir_aliases": [],
        "native_disable": False,
        "platform": "skyrim",
        "owned_dirs": ["Data/SKSE",],
        "owned_files": [],
        "owned_globs": [
            "skse64_loader.exe",
            "skse64_steam_loader.dll",
            "skse64_*.dll",
        ],
        "remove_paths": [
            "skse64_loader.exe",
            "skse64_steam_loader.dll",
            "Data/SKSE",
        ],
        "remove_globs": ["skse64_*.dll",],
        "protect_paths": ["Data/SKSE/Plugins", "Data/SKSE/Plugins.disabled"],
        "prune_dirs": [],
    },
    "reshade": {
        "kind": "reshade",
        "display_name": "ReShade",
        "marker_files": [
            "ReShade64.dll",
            "ReShade32.dll",
            "ReShade.ini",
            "dxgi.dll",
            "d3d11.dll",
        ],
        "required_source_files": [
            "ReShade64.dll",
            "ReShade32.dll",
            "ReShade.ini",
            "dxgi.dll",
            "d3d11.dll",
            "d3d12.dll",
        ],
        "version_files": [
            "ReShade.ini",
            "ReShade64.dll",
            "ReShade32.dll",
            "dxgi.dll",
            "d3d11.dll",
        ],
        "mod_dir": "reshade-shaders",
        "disabled_mod_dir": "",
        "mod_dir_aliases": [],
        "native_disable": False,
        "platform": "universal",
        "owned_dirs": ["reshade-shaders",],
        "owned_files": [
            "ReShade64.dll",
            "ReShade32.dll",
            "ReShade.ini",
            "ReShadePreset.ini",
            "dxgi.dll",
            "d3d11.dll",
            "d3d12.dll",
            "opengl32.dll",
            "vulkan-1.dll",
        ],
        "owned_globs": [],
        "remove_paths": [
            "ReShade64.dll",
            "ReShade32.dll",
            "ReShade.ini",
            "ReShadePreset.ini",
        ],
        "remove_globs": [],
        "protect_paths": ["reshade-shaders",],
        "prune_dirs": [],
    },
}

_CANONICAL_ORDER: Tuple[str, ...] = ("beplinex", "melonloader", "smapi", "skse", "reshade")

_KIND_ALIASES: Dict[str, str] = {
    "beplinex": "beplinex",
    "bepinex": "beplinex",
    "bep": "beplinex",
    "melonloader": "melonloader",
    "melon_loader": "melonloader",
    "melon": "melonloader",
    "smapi": "smapi",
    "stardew": "smapi",
    "skse": "skse",
    "skyrim": "skse",
    "reshade": "reshade",
    "re_shade": "reshade",
}

# ReShade 允许改名成常见图形 API 代理 DLL；卸载时仅在“检测到 ReShade”时清理。
_RESHADE_PROXY_FILES: Tuple[str, ...] = (
    "dxgi.dll",
    "d3d11.dll",
    "d3d12.dll",
    "opengl32.dll",
    "vulkan-1.dll",
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_VERSION_CORE = r"\d{1,3}\.\d{1,3}\.\d{1,4}(?:\.\d{1,4})?"
_VERSION_RE = re.compile(r"(?<![\d.])(%s)(?![\d.])" % _VERSION_CORE)
_VERSION2_RE = re.compile(r"(?<![\d.])(\d{1,3}\.\d{1,3})(?![\d.])")
_VERSION_FULL_RE = re.compile(r"^\d{1,3}(?:\.\d{1,4}){1,3}$")
_JUNK_VERSIONS = frozenset(
    {"0.0.0", "0.0.0.0", "4.0.30319", "4.0.30319.0", "4.0.30319.1"}
)

# 各加载器版本号的“带上下文”匹配：优先于通用数字匹配，避免 DLL 里
# .NET runtime 版本等无关数字被误当成加载器版本。
_VERSION_CONTEXT: Dict[str, Tuple[re.Pattern, ...]] = {
    "beplinex": (
        re.compile(r"BepInEx[^\d]{0,64}(%s)" % _VERSION_CORE, re.IGNORECASE),
    ),
    "melonloader": (
        re.compile(r"MelonLoader[^\d]{0,64}(%s)" % _VERSION_CORE, re.IGNORECASE),
    ),
    "smapi": (
        re.compile(
            r"StardewModdingAPI[^\d]{0,48}(%s)" % _VERSION_CORE, re.IGNORECASE
        ),
        re.compile(r"\"version\"\s*:\s*\"(%s)\"" % _VERSION_CORE, re.IGNORECASE),
    ),
    "skse": (
        re.compile(r"(?<![\d.])(2\.\d{1,3}\.\d{1,3})(?![\d.])"),
    ),
    "reshade": (
        re.compile(r"(?:ReShade|Version)[^\d]{0,48}(%s)" % _VERSION_CORE, re.IGNORECASE),
    ),
}

_STARDEW_APPIDS = frozenset({"413150"})
_SKYRIM_APPIDS = frozenset({"489830", "72850", "611670", "611671", "611672"})

_STARDEW_FILES: Tuple[str, ...] = (
    "Stardew Valley.exe",
    "StardewValley.exe",
    "Stardew Valley.dll",
    "StardewValley.dll",
    "StardewModdingAPI",
    "StardewModdingAPI.exe",
    "StardewModdingAPI.dll",
    "StardewModdingAPI.deps.json",
    "smapi-internal",
)
_SKYRIM_FILES: Tuple[str, ...] = (
    "SkyrimSE.exe",
    "SkyrimSELauncher.exe",
    "SkyrimVR.exe",
    "Skyrim.esm",
    "Data/Skyrim.esm",
    "Data/SkyrimSE.exe",
    "skse64_loader.exe",
    "skse64_steam_loader.dll",
)

# 安装 / 移除 / 启停串行化，避免同一进程内并发操作互相踩踏。
_LOCK = threading.RLock()

_TMP_PREFIX = ".freedeckcy-loader-tmp-"


class ModLoaderError(ValueError):
    """加载器管理器可读错误（ValueError 子类，方便上层统一捕获）。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> str:
    """把 PathLike / str 统一成 str；None 等非法输入返回空串。"""
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except TypeError:
            return ""
    if not isinstance(value, str):
        return ""
    return value


def _short_text(value: Any, limit: int = MAX_NAME) -> str:
    """清理控制字符并截断的展示文本。"""
    text = _as_text(value)
    if not text:
        return ""
    text = _CONTROL_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _normalize_kind(value: Any) -> str:
    """校验并规范化加载器标识；接受大小写与常见别名（bepinex -> beplinex）。"""
    text = _as_text(value).strip().lower().replace("-", "_").replace(" ", "_")
    kind = _KIND_ALIASES.get(text)
    if kind is None:
        raise ModLoaderError(
            "未知的 Mod 加载器: %r（可选: %s）"
            % (value, "/".join(_CANONICAL_ORDER))
        )
    return kind


def _normalize_relpath(value: Any) -> str:
    """校验并规范化相对路径（统一用 ``/``）。

    拒绝：空路径、绝对路径、``..``、``.``、空段、反斜杠（Windows 分隔符 /
    转义风险）、NUL 与控制字符、Windows 盘符。
    """
    text = _as_text(value)
    if not text:
        raise ModLoaderError("路径不能为空")
    if "\x00" in text:
        raise ModLoaderError("路径包含 NUL")
    if "\\" in text:
        raise ModLoaderError("路径不允许包含反斜杠: %r" % text)
    if text.startswith("/"):
        raise ModLoaderError("不允许绝对路径: %r" % text)
    if len(text) >= 2 and text[1] == ":":
        raise ModLoaderError("不允许盘符路径: %r" % text)
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ModLoaderError("不允许越界路径: %r" % text)
    if _CONTROL_RE.search(text):
        raise ModLoaderError("路径包含控制字符")
    normalized = "/".join(parts)
    if len(normalized) > MAX_PATH_LEN:
        raise ModLoaderError("路径过长（最多 %d 字符）" % MAX_PATH_LEN)
    return normalized


def _normalize_bool(value: Any, default: bool = False) -> bool:
    """容忍 UI 传来的 "true"/"false"/0/1，统一成 bool。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "enable", "enabled"):
            return True
        if text in ("0", "false", "no", "off", "disable", "disabled", ""):
            return False
    return default


def _is_within(root_real: str, path: str) -> bool:
    """path 是否位于 root_real 内（两者都应是绝对真实路径）。"""
    try:
        return os.path.commonpath([root_real, path]) == root_real
    except ValueError:  # 不同盘符等
        return False


def _game_root_display(game_root: Any) -> str:
    """返回调用方视角的绝对路径（保留符号链接写法，不 realpath）。

    只用于**返回值**里的展示路径，方便上层与用户传入的路径直接比较；
    所有安全判断与文件操作仍使用 :func:`_require_game_root` 的真实路径。
    """
    text = _as_text(game_root)
    return os.path.abspath(os.path.expanduser(text))


def _require_game_root(game_root: Any) -> str:
    """game_root 必须是已存在的游戏目录；返回真实路径（解析符号链接）。"""
    text = _as_text(game_root)
    if not text.strip():
        raise ModLoaderError("game_root 不能为空")
    expanded = os.path.abspath(os.path.expanduser(text))
    real = os.path.realpath(expanded)
    if not os.path.isdir(real):
        raise ModLoaderError("游戏目录不存在或不是目录: %s" % text)
    return real


def _join_rel(root: str, relpath: str) -> str:
    """把已校验的相对路径拼到 root 下。"""
    return os.path.join(root, *relpath.split("/"))


def _relative_to(root: str, path: str) -> str:
    """把 root 下的路径转成 POSIX 相对路径。"""
    rel = os.path.relpath(path, root)
    return rel.replace(os.sep, "/")


def _safe_target(root_real: str, relpath: Any) -> str:
    """返回 root 内的安全目标路径；符号链接 / 越界 / 被文件占用的祖先均拒绝。

    注意：目标本身不存在是允许的（安装 / 新建目录场景）。
    """
    rel = _normalize_relpath(relpath)
    parts = rel.split("/")
    current = root_real
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ModLoaderError("拒绝符号链接路径: %s" % rel)
        if os.path.lexists(current) and not os.path.isdir(current):
            raise ModLoaderError("目标路径被非目录占用: %s" % rel)
    target = os.path.join(root_real, *parts)
    if os.path.islink(target):
        raise ModLoaderError("拒绝操作符号链接: %s" % rel)
    parent_real = os.path.realpath(os.path.dirname(target) or root_real)
    if not _is_within(root_real, parent_real):
        raise ModLoaderError("目标路径越界: %s" % rel)
    return target


def _ensure_dir_under(root_real: str, relpath: Any) -> str:
    """在 root 内安全创建目录（含父目录），返回绝对路径。"""
    target = _safe_target(root_real, relpath)
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        raise ModLoaderError("无法创建目录 %s: %s" % (relpath, exc)) from exc
    if os.path.islink(target) or not os.path.isdir(target):
        raise ModLoaderError("无法安全创建目录: %s" % relpath)
    if not _is_within(root_real, os.path.realpath(target)):
        raise ModLoaderError("目录越界: %s" % relpath)
    return target


def _lexists(root: str, relpath: str) -> bool:
    """root/relpath 是否存在（不跟随最终符号链接本身）。"""
    return os.path.lexists(_join_rel(root, _normalize_relpath(relpath)))


def _root_exists(root: str, relpath: str) -> bool:
    """root/relpath 是否存在（目录/文件均可）。"""
    return os.path.exists(_join_rel(root, _normalize_relpath(relpath)))


def _read_regular_limited(path: str, limit: int) -> bytes:
    """只读地读取普通文件前 ``limit`` 字节；符号链接 / 非普通文件 / 失败返回 b""。"""
    if os.path.islink(path) or not os.path.isfile(path):
        return b""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return b""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return b""
        remaining = min(int(info.st_size), limit)
        chunks: List[bytes] = []
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return b""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _copy_regular_file(src: str, dst: str) -> int:
    """把普通文件原子复制到 dst，返回字节数；拒绝符号链接 / 特殊文件。"""
    if os.path.islink(src):
        raise ModLoaderError("拒绝符号链接: %s" % src)
    try:
        info = os.lstat(src)
    except OSError as exc:
        raise ModLoaderError("源文件不存在或不可读: %s (%s)" % (src, exc)) from exc
    if not stat.S_ISREG(info.st_mode):
        raise ModLoaderError("源不是普通文件: %s" % src)

    parent = os.path.dirname(dst) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=parent)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out_handle:
            in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                in_fd = os.open(src, in_flags)
            except OSError as exc:
                raise ModLoaderError("无法打开源文件: %s (%s)" % (src, exc)) from exc
            with os.fdopen(in_fd, "rb") as in_handle:
                while True:
                    chunk = in_handle.read(1024 * 1024)
                    if not chunk:
                        break
                    out_handle.write(chunk)
                    written += len(chunk)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        try:
            os.chmod(tmp_path, stat.S_IMODE(info.st_mode))
        except OSError:
            pass
        os.replace(tmp_path, dst)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return written


def _remove_fs_entry(path: str) -> None:
    """删除文件 / 目录 / 符号链接本身（不跟随符号链接）。"""
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
        os.unlink(path)
        return
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=False)
        return
    if os.path.lexists(path):
        os.unlink(path)


# ---------------------------------------------------------------------------
# 版本号探测
# ---------------------------------------------------------------------------


def _clean_version(value: Any) -> str:
    """校验版本号字符串；明显是无关数字时返回空串。"""
    text = _as_text(value).strip().strip(".")
    if not text or len(text) > 32:
        return ""
    if not _VERSION_FULL_RE.match(text):
        return ""
    if text in _JUNK_VERSIONS or text.startswith("4.0.30319"):
        return ""
    if set(text) <= {"0", "."}:
        return ""
    return text


def _extract_version(data: bytes, kind: str) -> str:
    """从文本 / 二进制内容中尽力提取加载器版本号。"""
    if not data:
        return ""
    texts: List[str] = []
    try:
        texts.append(data.decode("utf-8", "ignore"))
    except Exception:  # pragma: no cover - decode 不抛错，仅防御
        pass
    try:
        texts.append(data.decode("latin-1"))
    except Exception:  # pragma: no cover
        pass
    if b"\x00" in data:
        try:
            texts.append(data.decode("utf-16-le", "ignore"))
        except Exception:  # pragma: no cover
            pass

    for pattern in _VERSION_CONTEXT.get(kind, ()):
        for text in texts:
            match = pattern.search(text)
            if match:
                version = _clean_version(match.group(1))
                if version:
                    return version
    for text in texts:
        for match in _VERSION_RE.finditer(text):
            version = _clean_version(match.group(1))
            if version:
                return version
    for text in texts:
        for match in _VERSION2_RE.finditer(text):
            version = _clean_version(match.group(1))
            if version and version not in ("1.0", "2.0", "3.0", "4.0", "5.0", "6.0"):
                return version
    return ""


def _detect_version(game_root: str, kind: str) -> str:
    """按 version_files 顺序探测已安装加载器版本；失败返回空串。"""
    spec = LOADERS[kind]
    for rel in spec.get("version_files", ()):
        path = _join_rel(game_root, rel)
        data = _read_regular_limited(path, MAX_VERSION_PROBE_BYTES)
        if not data:
            continue
        version = _extract_version(data, kind)
        if version:
            return version
    return ""


def _find_marker(game_root: str, spec: Dict[str, Any]) -> str:
    """返回第一个命中的标记文件相对路径（支持通配符）；未安装返回空串。"""
    for pattern in spec.get("marker_files", ()):
        rel = _as_text(pattern).replace(os.sep, "/")
        if not rel:
            continue
        if any(char in rel for char in "*?["):
            matches = sorted(_glob.glob(_join_rel(game_root, rel)))
            for match in matches:
                try:
                    if not _is_within(game_root, os.path.realpath(match)):
                        continue
                    return _relative_to(game_root, match)
                except (OSError, ValueError):
                    continue
            continue
        try:
            if os.path.exists(_join_rel(game_root, rel)):
                return _normalize_relpath(rel)
        except (OSError, ValueError):
            continue
    return ""


def _loader_installed(game_root: str, kind: str) -> bool:
    return bool(_find_marker(game_root, LOADERS[kind]))


# ---------------------------------------------------------------------------
# 运行时 / 游戏类型启发式
# ---------------------------------------------------------------------------


def _runtime_hints(game_root: str) -> Dict[str, bool]:
    """根据文件判断 Unity / Mono / IL2CPP。"""
    unity = False
    mono = False
    il2cpp = False

    def exists(rel: str) -> bool:
        return os.path.exists(_join_rel(game_root, rel))

    if (
        exists("UnityPlayer.dll")
        or exists("UnityPlayer.so")
        or exists("UnityPlayer.dylib")
        or exists("UnityCrashHandler64.exe")
        or exists("UnityCrashHandler32.exe")
    ):
        unity = True
    if (
        exists("GameAssembly.dll")
        or exists("GameAssembly.so")
        or exists("GameAssembly.dylib")
    ):
        unity = True
        il2cpp = True
    if exists("MonoBleedingEdge") or exists("Mono"):
        unity = True
        mono = True

    try:
        with os.scandir(game_root) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        if not name.endswith("_Data"):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if exists(name + "/il2cpp_data") or exists(name + "/il2cpp"):
            unity = True
            il2cpp = True
        if exists(name + "/Managed/Assembly-CSharp.dll"):
            unity = True
            mono = True
        if (
            exists(name + "/globalgamemanagers")
            or exists(name + "/globalgamemanagers.assets")
            or exists(name + "/resources.assets")
            or exists(name + "/Managed")
        ):
            unity = True
    if exists("il2cpp_data"):
        unity = True
        il2cpp = True

    if il2cpp:
        # IL2CPP 与 Mono 互斥；以 IL2CPP 证据为准。
        mono = False
    elif unity:
        # 没有 GameAssembly / IL2CPP 证据的 Unity 游戏即 Mono 后端。
        mono = True
    return {
        "unity": bool(unity),
        "mono": bool(mono),
        "il2cpp": bool(il2cpp),
    }


def _appid_text(value: Any) -> str:
    """把 Steam AppID（可能是 int / str）统一成去空白字符串。"""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else ""
    return _as_text(value).strip()


def _title_hint(title: str, appid: str) -> Tuple[bool, bool]:
    """根据标题 / Steam AppID 判断 Stardew Valley / Skyrim。"""
    lower = _as_text(title).strip().lower()
    appid_text = _appid_text(appid)
    stardew = "stardew" in lower or appid_text in _STARDEW_APPIDS
    skyrim = (
        "skyrim" in lower
        or "elder scrolls" in lower
        or appid_text in _SKYRIM_APPIDS
    )
    return stardew, skyrim


def _stardew_hint(game_root: str, title: str, appid: str) -> bool:
    stardew, _ = _title_hint(title, appid)
    if stardew:
        return True
    for rel in _STARDEW_FILES:
        if os.path.exists(_join_rel(game_root, rel)):
            return True
    return False


def _skyrim_hint(game_root: str, title: str, appid: str) -> bool:
    _, skyrim = _title_hint(title, appid)
    if skyrim:
        return True
    for rel in _SKYRIM_FILES:
        if os.path.exists(_join_rel(game_root, rel)):
            return True
    return False


def _game_evidence(game_root: str) -> bool:
    """目录里是否有任何文件/子目录（空目录不算“游戏”）。"""
    try:
        with os.scandir(game_root) as iterator:
            for entry in iterator:
                if entry.name == BACKUP_DIR_NAME:
                    continue
                return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# 公开：检测
# ---------------------------------------------------------------------------


def _candidate_reason(
    kind: str,
    runtime: Dict[str, bool],
    stardew: bool,
    skyrim: bool,
    installed: bool,
    marker: str,
    version: str,
) -> str:
    name = LOADERS[kind]["display_name"]
    if installed:
        text = "已安装 %s" % name
        if version:
            text += " %s" % version
        if marker:
            text += "（%s）" % marker
        return text
    if kind == "beplinex":
        if runtime["il2cpp"]:
            return "检测到 Unity IL2CPP 运行时，BepInEx 6 支持 IL2CPP 游戏的 Mod 加载"
        if runtime["mono"]:
            return "检测到 Unity Mono 运行时，BepInEx 是最通用的 Unity Mod 加载器"
        return "Unity 游戏可安装 BepInEx 加载 Mod"
    if kind == "melonloader":
        return "MelonLoader 是 Unity Mod 加载器，可作为 BepInEx 的替代方案"
    if kind == "smapi":
        return "Stardew Valley 应使用 SMAPI 加载 Mod"
    if kind == "skse":
        return "Skyrim 应使用 SKSE 加载扩展类 Mod"
    if kind == "reshade":
        if runtime["unity"] or stardew or skyrim:
            return "ReShade 是通用画面后处理加载器，可叠加在游戏原有加载器之上"
        return "未检测到 Unity 运行时；ReShade 仍可用于任意游戏的画面后处理"
    return ""


def _build_candidate(
    game_root: str,
    kind: str,
    runtime: Dict[str, bool],
    stardew: bool,
    skyrim: bool,
) -> Dict[str, Any]:
    spec = LOADERS[kind]
    marker = _find_marker(game_root, spec)
    installed = bool(marker)
    version = _detect_version(game_root, kind) if installed else ""
    return {
        "kind": kind,
        "name": spec["display_name"],
        "installed": installed,
        "version": version,
        "marker": marker,
        "mod_dir": spec["mod_dir"],
        "recommended": False,
        "reason": _candidate_reason(
            kind, runtime, stardew, skyrim, installed, marker, version
        ),
    }


def detect_loader(
    game_root: Any,
    *,
    game_title: str = "",
    appid: Any = "",
) -> Dict[str, Any]:
    """检测游戏适用的 Mod 加载器。

    参数
    ----
    game_root:
        游戏根目录（必须已存在）。只读，不会写入任何文件。
    game_title / appid:
        可选提示：标题含 "Stardew Valley" / "Skyrim" 或 AppID 为
        413150 / 489830 等时，会给出对应 SMAPI / SKSE 候选。

    返回
    ----
    ``{"unity": bool, "mono": bool, "il2cpp": bool,
       "candidates": [{kind, name, installed, version, marker, mod_dir,
                        recommended, reason}],
       "installed": [kind, ...],
       "recommended": kind | None,
       "mod_dir": 推荐加载器的原生 Mod 目录绝对路径 | ""}``

    - ``candidates`` 里始终包含 ReShade（任何游戏都可用于画面后处理）；
      Unity 游戏额外包含 BepInEx / MelonLoader，Stardew / Skyrim 额外包含
      SMAPI / SKSE；已安装但平台不匹配的加载器也会列出；
    - 推荐顺序：标题匹配且已安装 > 其它已安装 > 标题匹配 > Unity(BepInEx)
      > 非 Unity 游戏的 ReShade；
    - ``candidate["mod_dir"]`` 是相对 ``game_root`` 的 POSIX 路径，
      顶层 ``mod_dir`` 是推荐加载器的绝对路径（与 ``loader_mod_dir`` 一致）。
    """
    root = _require_game_root(game_root)
    title = _as_text(game_title).strip()
    appid_text = _appid_text(appid)
    runtime = _runtime_hints(root)
    stardew = _stardew_hint(root, title, appid_text)
    skyrim = _skyrim_hint(root, title, appid_text)
    evidence = _game_evidence(root)

    kinds: List[str] = []
    if runtime["unity"]:
        kinds.extend(["beplinex", "melonloader"])
    if stardew:
        kinds.append("smapi")
    if skyrim:
        kinds.append("skse")
    kinds.append("reshade")
    for kind in _CANONICAL_ORDER:
        if kind not in kinds and _loader_installed(root, kind):
            kinds.append(kind)
    kinds = [kind for kind in _CANONICAL_ORDER if kind in kinds]

    candidates = [
        _build_candidate(root, kind, runtime, stardew, skyrim) for kind in kinds
    ]
    installed = [
        candidate["kind"] for candidate in candidates if candidate["installed"]
    ]
    installed = [kind for kind in _CANONICAL_ORDER if kind in installed]

    if stardew and "smapi" in installed:
        recommended: Optional[str] = "smapi"
    elif skyrim and "skse" in installed:
        recommended = "skse"
    elif installed:
        recommended = installed[0]
    elif stardew:
        recommended = "smapi"
    elif skyrim:
        recommended = "skse"
    elif runtime["unity"]:
        recommended = "beplinex"
    elif evidence:
        recommended = "reshade"
    else:
        recommended = None

    for candidate in candidates:
        candidate["recommended"] = candidate["kind"] == recommended
    candidates.sort(
        key=lambda candidate: (
            0 if candidate["recommended"] else 1,
            _CANONICAL_ORDER.index(candidate["kind"]),
        )
    )

    mod_dir = ""
    if recommended is not None:
        mod_dir = _join_rel(
            _game_root_display(game_root), LOADERS[recommended]["mod_dir"]
        )

    return {
        "unity": runtime["unity"],
        "mono": runtime["mono"],
        "il2cpp": runtime["il2cpp"],
        "candidates": candidates,
        "installed": installed,
        "recommended": recommended,
        "mod_dir": mod_dir,
    }


def loader_mod_dir(game_root: Any, loader_kind: Any) -> str:
    """返回加载器原生 Mod 目录的绝对路径（不创建目录）。

    返回值沿用调用方传入 ``game_root`` 的绝对路径写法（不解析符号链接），
    方便与 UI 里的路径直接比较；目录不要求已经存在。
    """
    _require_game_root(game_root)
    kind = _normalize_kind(loader_kind)
    return _join_rel(_game_root_display(game_root), LOADERS[kind]["mod_dir"])


# ---------------------------------------------------------------------------
# 公开：Mod 源文件归类（交给 mod_manager）
# ---------------------------------------------------------------------------


def _require_source_dir(source_dir: Any) -> str:
    """loader 源目录必须是已存在、非符号链接的目录。"""
    text = _as_text(source_dir)
    if not text.strip():
        raise ModLoaderError("source_dir 不能为空")
    absolute = os.path.abspath(os.path.expanduser(text))
    if os.path.islink(absolute):
        raise ModLoaderError("loader 源目录不能是符号链接: %s" % text)
    if not os.path.exists(absolute):
        raise ModLoaderError("loader 源目录不存在: %s" % text)
    if not os.path.isdir(absolute):
        raise ModLoaderError(
            "loader 源目录不是目录（请先把压缩包解压后再选择）: %s" % text
        )
    real = os.path.realpath(absolute)
    if not os.path.isdir(real):
        raise ModLoaderError("loader 源目录不可用: %s" % text)
    return real


def _pattern_exists(base: str, pattern: str) -> bool:
    """base 下是否存在匹配 pattern 的文件 / 目录（pattern 为常量，支持通配符）。"""
    rel = _as_text(pattern).replace(os.sep, "/")
    if not rel:
        return False
    if any(char in rel for char in "*?["):
        return bool(_glob.glob(_join_rel(base, rel)))
    return os.path.exists(_join_rel(base, rel))


def _source_has_required(base: str, spec: Dict[str, Any]) -> bool:
    for pattern in spec.get("required_source_files", ()):
        if _pattern_exists(base, pattern):
            return True
    return False


def _scan_source_files(base: str) -> List[Tuple[str, int]]:
    """扫描 loader 源目录，返回 [(相对 POSIX 路径, 字节数)]，按路径排序。

    拒绝：符号链接、非普通文件、越界路径、文件数 / 总字节超限。
    """
    files: List[Tuple[str, int]] = []
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            full_path = os.path.join(dirpath, dirname)
            if dirname == "__MACOSX":
                # macOS 解压产生的元数据目录，不安装。
                dirnames.remove(dirname)
                continue
            if os.path.islink(full_path):
                rel = _relative_to(base, full_path)
                raise ModLoaderError("loader 源目录包含符号链接，拒绝安装: %s" % rel)
        for filename in filenames:
            if filename == ".DS_Store":
                continue
            full_path = os.path.join(dirpath, filename)
            rel_raw = _relative_to(base, full_path)
            try:
                rel = _normalize_relpath(rel_raw)
            except ModLoaderError:
                raise ModLoaderError("loader 源目录包含非法路径: %r" % rel_raw)
            try:
                info = os.lstat(full_path)
            except OSError as exc:
                raise ModLoaderError("无法读取源文件 %s: %s" % (rel, exc)) from exc
            if stat.S_ISLNK(info.st_mode):
                raise ModLoaderError("loader 源目录包含符号链接，拒绝安装: %s" % rel)
            if not stat.S_ISREG(info.st_mode):
                raise ModLoaderError("loader 源目录包含非普通文件: %s" % rel)
            total_bytes += int(info.st_size)
            files.append((rel, int(info.st_size)))
            if len(files) > MAX_SOURCE_FILES:
                raise ModLoaderError(
                    "loader 源目录文件数超过上限 %d" % MAX_SOURCE_FILES
                )
            if total_bytes > MAX_SOURCE_BYTES:
                raise ModLoaderError(
                    "loader 源目录总大小超过上限 %d 字节" % MAX_SOURCE_BYTES
                )
    if not files:
        raise ModLoaderError("loader 源目录为空")
    files.sort(key=lambda item: item[0])
    return files


def _resolve_loader_source(source_real: str, spec: Dict[str, Any]) -> str:
    """定位真正的加载器文件根（兼容压缩包解压后多一层同名目录）。"""
    if _source_has_required(source_real, spec):
        return source_real
    try:
        with os.scandir(source_real) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        raise ModLoaderError("无法读取 loader 源目录: %s" % exc) from exc
    subdirs = [
        entry.path
        for entry in entries
        if entry.is_dir(follow_symlinks=False)
        and not entry.is_symlink()
        and _source_has_required(entry.path, spec)
    ]
    if len(subdirs) == 1:
        return subdirs[0]
    raise ModLoaderError(
        "源目录不是有效的 %s 安装包：缺少关键文件（如 %s）"
        % (
            spec["display_name"],
            " / ".join(spec.get("required_source_files", ())[:3]),
        )
    )


def classify_loader_files(source_dir: Any, loader_kind: Any) -> Dict[str, Any]:
    """把 Mod 源文件归类到加载器原生 Mod 目录，供 ``mod_manager`` 使用。

    返回::

        {"loader_kind": "smapi",
         "plugin_dir": "Mods",                 # 相对 game_root，POSIX 路径
         "mod_files": ["MyMod/manifest.json", ...],  # 相对 source_dir
         "skipped": [{"path": ..., "reason": "symlink"}],  # 跳过的条目
         "message": "..."}

    - ``mod_files`` 是源目录里应安装到 ``game_root/<plugin_dir>/`` 的文件；
    - 符号链接 / 特殊文件会被跳过（不跟随），不会进入安装列表；
    - 该函数只读，不复制、不创建任何文件。
    """
    kind = _normalize_kind(loader_kind)
    spec = LOADERS[kind]
    source_real = _require_source_dir(source_dir)

    files: List[str] = []
    skipped: List[Dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(
        source_real, topdown=True, followlinks=False
    ):
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            full_path = os.path.join(dirpath, dirname)
            if os.path.islink(full_path):
                skipped.append(
                    {"path": _relative_to(source_real, full_path), "reason": "symlink"}
                )
                dirnames.remove(dirname)
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel_raw = _relative_to(source_real, full_path)
            try:
                rel = _normalize_relpath(rel_raw)
            except ModLoaderError:
                skipped.append({"path": _short_text(rel_raw, 200), "reason": "unsafe_path"})
                continue
            try:
                info = os.lstat(full_path)
            except OSError:
                skipped.append({"path": rel, "reason": "unreadable"})
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append({"path": rel, "reason": "symlink"})
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped.append({"path": rel, "reason": "not_regular"})
                continue
            files.append(rel)
    if not files:
        raise ModLoaderError("Mod 源目录为空或不包含可安装的普通文件")
    files.sort()
    skipped.sort(key=lambda item: item["path"])
    plugin_dir = spec["mod_dir"]
    return {
        "loader_kind": kind,
        "plugin_dir": plugin_dir,
        "mod_files": files,
        "skipped": skipped,
        "message": "已归类 %d 个 Mod 文件到 %s" % (len(files), plugin_dir),
    }


# ---------------------------------------------------------------------------
# 公开：安装
# ---------------------------------------------------------------------------


def _is_under_relpath(relpath: str, prefix: str) -> bool:
    return relpath == prefix or relpath.startswith(prefix + "/")


def _is_protected_install_path(kind: str, relpath: str) -> bool:
    """安装时不允许覆盖 Mod 目录里的已有文件。"""
    spec = LOADERS[kind]
    for prefix in (spec["mod_dir"], spec.get("disabled_mod_dir", "")):
        if prefix and _is_under_relpath(relpath, prefix):
            return True
    return False


def _is_owned_install_path(kind: str, relpath: str) -> bool:
    """目标路径是否属于该加载器自己的文件（允许覆盖并备份）。"""
    spec = LOADERS[kind]
    for prefix in spec.get("owned_dirs", ()):
        if prefix and _is_under_relpath(relpath, prefix):
            return True
    for name in spec.get("owned_files", ()):
        if relpath == name:
            return True
    for pattern in spec.get("owned_globs", ()):
        if fnmatch.fnmatch(relpath, pattern):
            return True
    return False


def _timestamp_dir(base: str) -> str:
    """生成 base 下唯一的 ``YYYYmmdd-HHMMSS`` 时间戳目录（不创建）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    candidate = os.path.join(base, stamp)
    attempt = 0
    while os.path.lexists(candidate):
        attempt += 1
        candidate = os.path.join(base, "%s-%d" % (stamp, attempt))
    return candidate


def _rollback_install(
    game_root: str,
    created_files: List[str],
    backups: List[Tuple[str, str]],
) -> None:
    """安装失败时尽力回滚：恢复被覆盖文件、删除新建文件。"""
    for target, backup in backups:
        try:
            if os.path.lexists(backup) and not os.path.islink(backup):
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                os.replace(backup, target)
        except OSError:
            logger.warning("回滚备份失败: %s -> %s", backup, target)
    for target in reversed(created_files):
        try:
            if os.path.lexists(target) and not os.path.islink(target):
                os.unlink(target)
        except OSError:
            logger.warning("回滚删除失败: %s", target)


def install_loader(
    game_root: Any,
    loader_kind: Any,
    source_dir: Any,
) -> Dict[str, Any]:
    """把已解压的加载器文件目录安装进游戏目录。

    参数
    ----
    game_root:
        已存在的游戏根目录。
    loader_kind:
        ``LOADERS`` 里的加载器标识（beplinex/melonloader/smapi/skse/reshade）。
    source_dir:
        用户提供的、**已解压**的加载器文件目录；必须是目录（压缩包会报错）。

    行为
    ----
    - 校验源目录确实是目标加载器的安装包（关键文件存在）；
    - 完整预检所有目标路径后才开始写入：拒绝符号链接、路径穿越、
      覆盖 Mod 目录文件、覆盖非加载器文件；
    - 被覆盖的加载器文件先备份到
      ``<game_root>/.freedeckcy-loader-backup/<timestamp>/``；
    - 安装完成后创建加载器原生 Mod 目录（若不存在）；
    - 不执行加载器、不联网、不下载；只读源目录。

    返回::

        {"kind": "beplinex", "installed": True, "version": "5.4.23.2",
         "copied_files": ["BepInEx/core/BepInEx.dll", ...],
         "backup_dir": "<绝对路径>" | "",
         "message": "..."}
    """
    with _LOCK:
        root = _require_game_root(game_root)
        kind = _normalize_kind(loader_kind)
        spec = LOADERS[kind]
        source_real = _require_source_dir(source_dir)
        if source_real == root:
            raise ModLoaderError("loader 源目录不能是游戏目录本身")
        if _is_within(root, source_real):
            raise ModLoaderError(
                "loader 源目录不能位于游戏目录内部，请解压到游戏目录之外再安装"
            )

        source_base = _resolve_loader_source(source_real, spec)
        files = _scan_source_files(source_base)

        # ---- 预检：目标路径安全 + 覆盖对象合法性 -------------------------
        backup_rels: List[str] = []
        destinations: List[Tuple[str, str, str]] = []  # (rel, source, dest)
        for rel, _size in files:
            dest = _safe_target(root, rel)
            source_path = _join_rel(source_base, rel)
            if os.path.lexists(dest):
                if os.path.isdir(dest):
                    raise ModLoaderError("目标已存在且是目录，拒绝覆盖: %s" % rel)
                if _is_protected_install_path(kind, rel):
                    raise ModLoaderError(
                        "拒绝覆盖 Mod 目录中的已有文件: %s（请用 mod_manager 管理 Mod）"
                        % rel
                    )
                if not _is_owned_install_path(kind, rel):
                    raise ModLoaderError(
                        "拒绝覆盖非 %s 加载器文件: %s"
                        % (spec["display_name"], rel)
                    )
                backup_rels.append(rel)
            destinations.append((rel, source_path, dest))

        # 加载器原生 Mod 目录也要提前确认安全（存在时必须是普通目录、不能是符号链接）。
        if spec.get("mod_dir"):
            mod_target = _safe_target(root, spec["mod_dir"])
            if os.path.lexists(mod_target) and not os.path.isdir(mod_target):
                raise ModLoaderError(
                    "加载器 Mod 目录被非目录占用: %s" % spec["mod_dir"]
                )

        # ---- 备份被覆盖文件 ---------------------------------------------
        backup_dir = ""
        backup_pairs: List[Tuple[str, str]] = []
        if backup_rels:
            backup_root = _ensure_dir_under(root, BACKUP_DIR_NAME)
            backup_dir = _timestamp_dir(backup_root)
            try:
                os.makedirs(backup_dir, exist_ok=False)
                for rel in backup_rels:
                    backup_target = os.path.join(backup_dir, *rel.split("/"))
                    _copy_regular_file(_join_rel(root, rel), backup_target)
                    backup_pairs.append((_join_rel(root, rel), backup_target))
            except BaseException:
                shutil.rmtree(backup_dir, ignore_errors=True)
                raise

        # ---- 复制 --------------------------------------------------------
        created_files: List[str] = []
        try:
            for rel, source_path, dest in destinations:
                existed = os.path.lexists(dest)
                _copy_regular_file(source_path, dest)
                if not existed:
                    created_files.append(dest)
            # 让用户拿到的加载器目录可直接放 Mod。
            if spec.get("mod_dir"):
                _ensure_dir_under(root, spec["mod_dir"])
        except BaseException:
            _rollback_install(root, created_files, backup_pairs)
            raise

        version = _detect_version(root, kind)
        copied_files = sorted(rel for rel, _source, _dest in destinations)
        display_backup_dir = ""
        if backup_dir:
            display_backup_dir = _join_rel(
                _game_root_display(game_root),
                BACKUP_DIR_NAME + "/" + os.path.basename(backup_dir),
            )
        message = "已安装 %s" % spec["display_name"]
        if version:
            message += " %s" % version
        message += "，复制 %d 个文件" % len(copied_files)
        if display_backup_dir:
            message += "，已备份 %d 个被覆盖文件" % len(backup_pairs)
        logger.info(
            "install_loader kind=%s copied=%d backups=%d", kind, len(copied_files), len(backup_pairs)
        )
        return {
            "kind": kind,
            "installed": True,
            "version": version,
            "copied_files": copied_files,
            "backup_dir": display_backup_dir,
            "message": message,
        }


# ---------------------------------------------------------------------------
# 公开：原生 Mod 启停
# ---------------------------------------------------------------------------


def _parse_toggle_input(game_root: str, raw_path: Any) -> Tuple[str, str]:
    """把用户传入的 Mod 路径解析成 (相对 game_root 的 POSIX 路径, 命中的目录前缀)。

    命中的目录前缀为加载器 ``mod_dir`` 或 ``disabled_mod_dir``；如果用户只给
    了 Mod 名（如 ``MyMod`` / ``MyMod.dll``），返回空前缀。
    """
    text = _as_text(raw_path)
    if not text.strip():
        raise ModLoaderError("mod_path 不能为空")
    expanded = os.path.expanduser(text)
    if os.path.isabs(expanded):
        absolute_text = os.path.abspath(expanded)
        if os.path.islink(absolute_text):
            raise ModLoaderError("拒绝操作符号链接: %s" % text)
        # game_root 在内部是真实路径；这里同样 realpath，兼容调用方传入
        # 带符号链接的 Steam 库路径。
        absolute = os.path.realpath(absolute_text)
        rel = os.path.relpath(absolute, game_root)
        rel_posix = rel.replace(os.sep, "/")
        if rel_posix == ".." or rel_posix.startswith("../"):
            raise ModLoaderError("Mod 路径不在游戏目录内: %s" % text)
        text = rel_posix
    rel = _normalize_relpath(text)
    return rel, ""


def _toggle_dir_pairs(kind: str) -> List[Tuple[str, str]]:
    """返回该加载器所有 (Mod 目录, 禁用目录) 组合；主目录优先。"""
    spec = LOADERS[kind]
    pairs: List[Tuple[str, str]] = []
    primary = spec.get("mod_dir", "")
    disabled = spec.get("disabled_mod_dir", "") or (primary + ".disabled" if primary else "")
    if primary:
        pairs.append((primary, disabled))
    for alias in spec.get("mod_dir_aliases", ()):
        if alias:
            pairs.append((alias, alias + ".disabled"))
    return pairs


def _strip_mod_prefix(
    relpath: str, kind: str
) -> Tuple[str, Optional[Tuple[str, str]]]:
    """若路径带有加载器 Mod 目录前缀则剥掉，返回 (剩余逻辑路径, 命中的目录对)。"""
    for pair in _toggle_dir_pairs(kind):
        for prefix in pair:
            if prefix and relpath.startswith(prefix + "/"):
                return relpath[len(prefix) + 1 :], pair
    return relpath, None


def _safe_toggle_join(game_root: str, relpath: str) -> str:
    """校验并返回启停目标路径（拒绝符号链接 / 越界）。"""
    return _safe_target(game_root, relpath)


def _toggle_file_suffix(
    game_root: str,
    enabled_rel: str,
    disabled_rel: str,
    enable: bool,
) -> Optional[bool]:
    """文件式启停：``x.dll`` ↔ ``x.dll.disabled``；不适用返回 None。"""
    if enable:
        source_rel, target_rel = disabled_rel, enabled_rel
        source = _safe_toggle_join(game_root, source_rel)
        if not os.path.lexists(source):
            return None
        if os.path.islink(source) or not os.path.isfile(source):
            return None
        target = _safe_toggle_join(game_root, target_rel)
        if os.path.lexists(target):
            raise ModLoaderError("启用目标已存在，拒绝覆盖: %s" % target_rel)
        os.replace(source, target)
        return True
    source_rel, target_rel = enabled_rel, disabled_rel
    source = _safe_toggle_join(game_root, source_rel)
    if not os.path.lexists(source):
        return None
    if os.path.islink(source) or not os.path.isfile(source):
        return None
    target = _safe_toggle_join(game_root, target_rel)
    if os.path.lexists(target):
        raise ModLoaderError("禁用目标已存在，拒绝覆盖: %s" % target_rel)
    os.replace(source, target)
    return True


def _toggle_move_entry(
    game_root: str,
    enabled_rel: str,
    disabled_rel: str,
    enable: bool,
) -> Optional[bool]:
    """目录式启停：``Mods/<name>`` ↔ ``Mods.disabled/<name>``。"""
    source_rel, target_rel = (
        (disabled_rel, enabled_rel) if enable else (enabled_rel, disabled_rel)
    )
    source = _safe_toggle_join(game_root, source_rel)
    if not os.path.lexists(source):
        return None
    if os.path.islink(source):
        raise ModLoaderError("拒绝操作符号链接: %s" % source_rel)
    target = _safe_toggle_join(game_root, target_rel)
    if os.path.lexists(target):
        raise ModLoaderError("目标已存在，拒绝覆盖: %s" % target_rel)
    target_parent = os.path.dirname(target)
    os.makedirs(target_parent, exist_ok=True)
    os.replace(source, target)
    return True


def set_native_mod_enabled(
    game_root: Any,
    loader_kind: Any,
    mod_path: Any,
    enabled: Any,
) -> bool:
    """直接启停加载器原生 Mod（用于加载器自己管理 Mod 目录的场景）。

    - BepInEx / MelonLoader：``<mod>.dll`` ↔ ``<mod>.dll.disabled``（文件），
      目录形式的 Mod 则移动到 ``<mod_dir>.disabled/``；
    - SMAPI：``Mods/<name>`` ↔ ``Mods.disabled/<name>``（文件或目录均可）；
    - ReShade / SKSE：不支持原生启停，直接返回 ``False``（不报错、不改文件）。

    ``mod_path`` 可以是绝对路径、相对 ``game_root`` 的路径，或相对原生 Mod
    目录的路径（``MyMod.dll`` / ``MyMod``）。路径必须位于 ``game_root`` 内，
    不允许符号链接与 ``..`` 越界。返回 ``True`` 表示操作成功或状态已符合预期，
    找不到 Mod 时抛 ``ModLoaderError``。
    """
    with _LOCK:
        root = _require_game_root(game_root)
        kind = _normalize_kind(loader_kind)
        spec = LOADERS[kind]
        if not spec.get("native_disable"):
            return False
        want_enabled = _normalize_bool(enabled, default=True)

        rel, _hinted_pair = _parse_toggle_input(root, mod_path)
        logical, prefix_pair = _strip_mod_prefix(rel, kind)
        if logical in ("", ".", ".."):
            raise ModLoaderError("mod_path 缺少 Mod 名称")
        logical = _normalize_relpath(logical)
        pairs = _toggle_dir_pairs(kind)
        if prefix_pair is not None and prefix_pair in pairs:
            pairs = [prefix_pair] + [pair for pair in pairs if pair != prefix_pair]

        # 文件式（.dll.disabled）优先用于 BepInEx / MelonLoader；
        # 目录式（Mods.disabled/<name>）优先用于 SMAPI。
        file_first = kind in ("beplinex", "melonloader")
        core = (
            logical[: -len(".disabled")]
            if logical.endswith(".disabled") and len(logical) > len(".disabled")
            else logical
        )
        candidates: List[Tuple[str, str, str]] = []
        for mod_dir, disabled_dir in pairs:
            move = (mod_dir + "/" + logical, disabled_dir + "/" + logical)
            suffix = (mod_dir + "/" + core, mod_dir + "/" + core + ".disabled")
            if file_first:
                candidates.extend([("file", suffix[0], suffix[1]), ("move", move[0], move[1])])
            else:
                candidates.extend([("move", move[0], move[1]), ("file", suffix[0], suffix[1])])

        already = False
        for style, enabled_rel, disabled_rel in candidates:
            if want_enabled:
                should_exist, source_rel = enabled_rel, disabled_rel
            else:
                should_exist, source_rel = disabled_rel, enabled_rel
            source_abs = _safe_toggle_join(root, source_rel)
            if os.path.lexists(source_abs):
                if style == "file":
                    result = _toggle_file_suffix(
                        root, enabled_rel, disabled_rel, want_enabled
                    )
                else:
                    result = _toggle_move_entry(
                        root, enabled_rel, disabled_rel, want_enabled
                    )
                if result:
                    return True
                continue
            if os.path.lexists(_safe_toggle_join(root, should_exist)):
                already = True
        if already:
            return True
        state = "启用" if want_enabled else "禁用"
        raise ModLoaderError("找不到要%s的 Mod: %s" % (state, _as_text(mod_path)))


# ---------------------------------------------------------------------------
# 公开：移除加载器
# ---------------------------------------------------------------------------


def _remove_loader_entry(
    game_root: str,
    relpath: str,
    removed: List[str],
    warnings: List[str],
) -> bool:
    """安全删除游戏目录内的一个条目（不跟随符号链接 / 不越界）。"""
    rel = _normalize_relpath(relpath)
    target = _join_rel(game_root, rel)
    if not os.path.lexists(target):
        return False
    try:
        parent_real = os.path.realpath(os.path.dirname(target) or game_root)
        if not _is_within(game_root, parent_real):
            warnings.append("跳过越界路径: %s" % rel)
            return False
        if os.path.islink(target):
            # 只删符号链接本身，绝不跟随到外部目标。
            os.unlink(target)
            removed.append(rel)
            return True
        _remove_fs_entry(target)
        removed.append(rel)
        return True
    except OSError as exc:
        warnings.append("删除失败 %s: %s" % (rel, exc))
        return False


def _remove_with_protection(
    game_root: str,
    relpath: str,
    protected: Tuple[str, ...],
    remove_mods: bool,
    removed: List[str],
    warnings: List[str],
) -> None:
    """删除 relpath；当它是受保护 Mod 路径的祖先时，只删非受保护子项。"""
    rel = _normalize_relpath(relpath)
    target = _join_rel(game_root, rel)
    if not os.path.lexists(target):
        return
    protected_descendants = [
        item for item in protected if item != rel and item.startswith(rel + "/")
    ]
    if protected_descendants and not remove_mods:
        if not os.path.isdir(target) or os.path.islink(target):
            _remove_loader_entry(game_root, rel, removed, warnings)
            return
        try:
            children = sorted(os.listdir(target))
        except OSError as exc:
            warnings.append("无法读取目录 %s: %s" % (rel, exc))
            return
        for child in children:
            child_rel = rel + "/" + child
            if any(
                item == child_rel or item.startswith(child_rel + "/")
                for item in protected
            ):
                _remove_with_protection(
                    game_root, child_rel, protected, remove_mods, removed, warnings
                )
            else:
                _remove_loader_entry(game_root, child_rel, removed, warnings)
        try:
            if os.path.isdir(target) and not os.listdir(target):
                os.rmdir(target)
                removed.append(rel)
        except OSError:
            pass
        return
    if any(item == rel or rel.startswith(item + "/") for item in protected) and not remove_mods:
        return
    _remove_loader_entry(game_root, rel, removed, warnings)


def _prune_empty_dirs(
    game_root: str,
    prune_dirs: Iterable[str],
    removed: List[str],
    warnings: List[str],
) -> None:
    for rel in prune_dirs:
        rel_norm = _normalize_relpath(rel)
        target = _join_rel(game_root, rel_norm)
        if not os.path.isdir(target) or os.path.islink(target):
            continue
        try:
            if not os.listdir(target):
                os.rmdir(target)
                removed.append(rel_norm)
        except OSError as exc:
            warnings.append("清理空目录失败 %s: %s" % (rel_norm, exc))


def remove_loader(
    game_root: Any,
    loader_kind: Any,
    *,
    remove_mods: bool = False,
) -> Dict[str, Any]:
    """移除加载器自身文件；默认保留 Mod 目录。

    - 只删除 ``LOADERS`` 声明的加载器标记文件 / 目录（含卸载时识别出的
      ReShade 代理 DLL），不会删除游戏本体文件或 Mod；
    - ``remove_mods=True`` 时一并删除该加载器的原生 Mod 目录
      （BepInEx/plugins、Mods、reshade-shaders 等）；
    - 加载器未安装时是幂等的：返回空 ``removed``，不报错；
    - 返回::

        {"kind": "beplinex", "installed": bool(移除后是否仍检测到),
         "removed": ["BepInEx/core", ...], "kept": ["BepInEx/plugins"],
         "remove_mods": false, "message": "..."}
    """
    with _LOCK:
        root = _require_game_root(game_root)
        kind = _normalize_kind(loader_kind)
        spec = LOADERS[kind]
        want_mods = _normalize_bool(remove_mods, default=False)
        protected: Tuple[str, ...] = tuple(spec.get("protect_paths", ()))

        removed: List[str] = []
        warnings: List[str] = []
        installed_before = _loader_installed(root, kind)
        if not installed_before:
            return {
                "kind": kind,
                "installed": False,
                "removed": [],
                "kept": [
                    rel for rel in protected if _root_exists(root, rel)
                ],
                "remove_mods": want_mods,
                "message": "未检测到 %s，无需移除" % spec["display_name"],
            }

        remove_paths = list(spec.get("remove_paths", ()))
        remove_globs = list(spec.get("remove_globs", ()))
        if kind == "reshade":
            # 只有确实检测到 ReShade 时才清理改名后的代理 DLL，避免误删游戏文件。
            for proxy in _RESHADE_PROXY_FILES:
                if _root_exists(root, proxy) and proxy not in remove_paths:
                    remove_paths.append(proxy)

        for rel in remove_paths:
            _remove_with_protection(
                root, rel, protected, want_mods, removed, warnings
            )
        for pattern in remove_globs:
            for match in sorted(_glob.glob(_join_rel(root, pattern))):
                try:
                    real = os.path.realpath(match)
                except OSError:
                    continue
                if not _is_within(root, real):
                    warnings.append("跳过越界路径: %s" % match)
                    continue
                _remove_with_protection(
                    root, _relative_to(root, match), protected, want_mods, removed, warnings
                )
        if want_mods:
            for rel in protected:
                _remove_with_protection(
                    root, rel, (), True, removed, warnings
                )
        _prune_empty_dirs(root, spec.get("prune_dirs", ()), removed, warnings)

        removed_unique: List[str] = []
        seen = set()
        for rel in removed:
            if rel not in seen:
                seen.add(rel)
                removed_unique.append(rel)
        removed_unique.sort()
        kept = [rel for rel in protected if _root_exists(root, rel)]
        after_installed = _loader_installed(root, kind)
        message = "已移除 %s（删除 %d 项）" % (
            spec["display_name"],
            len(removed_unique),
        )
        if kept and not want_mods:
            message += "，保留 %d 个 Mod 目录" % len(kept)
        if warnings:
            message += "；%d 个警告" % len(warnings)
        logger.info(
            "remove_loader kind=%s removed=%d kept=%d", kind, len(removed_unique), len(kept)
        )
        return {
            "kind": kind,
            "installed": after_installed,
            "removed": removed_unique,
            "kept": kept,
            "remove_mods": want_mods,
            "message": message,
            "warnings": warnings,
        }


# ---------------------------------------------------------------------------
# 公开：安装备份浏览 / 恢复
# ---------------------------------------------------------------------------
#
# ``install_loader`` 把被覆盖的加载器文件备份到
# ``<game_root>/.freedeckcy-loader-backup/<timestamp>/``，目录名即备份 ID。
# 下面两个 API 让上层 UI 能列出并恢复这些备份；全部相对路径均为 POSIX 风格，
# 返回值 JSON-safe。

_BACKUP_ID_RE = re.compile(r"^(\d{8}-\d{6})(?:-(\d+))?$")
"""备份目录名（``YYYYmmdd-HHMMSS``，同秒重复时带 ``-N`` 后缀）。"""


def _backup_created(name: str, path: str) -> Tuple[float, str]:
    """返回备份的 (排序时间戳, 本地 ISO 时间字符串)。

    优先从目录名解析（install_loader 生成的目录名就是本地时间），
    解析失败时退化为目录 mtime；都失败时返回 ``(0.0, "")``。
    """
    match = _BACKUP_ID_RE.match(name)
    if match:
        try:
            parsed = time.strptime(match.group(1), "%Y%m%d-%H%M%S")
            stamp = time.mktime(parsed)
            return stamp, time.strftime("%Y-%m-%dT%H:%M:%S", parsed)
        except (OverflowError, OSError, ValueError):
            pass
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        stamp = 0.0
    try:
        return stamp, time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stamp))
    except (OverflowError, OSError, ValueError):  # pragma: no cover - 平台时间异常
        return 0.0, ""


def _scan_backup_files(backup_dir: str) -> Tuple[List[Tuple[str, int]], List[str]]:
    """只读扫描一个备份目录，返回 ``([(相对 POSIX 路径, 字节数)], warnings)``。

    不跟随符号链接，跳过非普通文件与非法路径；单个备份文件数 / 总字节数
    超过安装上限时视为损坏备份（返回空清单，由调用方跳过）。
    """
    files: List[Tuple[str, int]] = []
    warnings: List[str] = []
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(
        backup_dir, topdown=True, followlinks=False
    ):
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            full_path = os.path.join(dirpath, dirname)
            if os.path.islink(full_path):
                dirnames.remove(dirname)
                warnings.append(
                    "跳过备份中的符号链接目录: %s"
                    % _short_text(_relative_to(backup_dir, full_path), 200)
                )
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel_raw = _relative_to(backup_dir, full_path)
            if os.path.islink(full_path):
                warnings.append(
                    "跳过备份中的符号链接: %s" % _short_text(rel_raw, 200)
                )
                continue
            try:
                info = os.lstat(full_path)
            except OSError:
                warnings.append(
                    "跳过无法读取的备份文件: %s" % _short_text(rel_raw, 200)
                )
                continue
            if not stat.S_ISREG(info.st_mode):
                warnings.append(
                    "跳过备份中的非普通文件: %s" % _short_text(rel_raw, 200)
                )
                continue
            try:
                rel = _normalize_relpath(rel_raw)
            except ModLoaderError:
                warnings.append(
                    "跳过备份中的非法路径: %r" % _short_text(rel_raw, 200)
                )
                continue
            files.append((rel, int(info.st_size)))
            total_bytes += int(info.st_size)
            if len(files) > MAX_SOURCE_FILES or total_bytes > MAX_SOURCE_BYTES:
                warnings.append(
                    "备份文件数 / 总大小超过上限，视为损坏备份: %s"
                    % _short_text(os.path.basename(backup_dir), 200)
                )
                return [], warnings
    files.sort(key=lambda item: item[0])
    return files, warnings


def _infer_backup_loader_kind(rels: Iterable[str]) -> str:
    """根据备份文件的路径归属推断加载器类型；无法推断返回空串。"""
    rel_list = list(rels)
    best_kind = ""
    best_score = 0
    for kind in _CANONICAL_ORDER:
        score = 0
        for rel in rel_list:
            try:
                if _is_owned_install_path(kind, rel):
                    score += 1
            except (KeyError, ValueError):  # pragma: no cover - 防御
                continue
        if score > best_score:
            best_kind, best_score = kind, score
    return best_kind


def list_loader_backups(game_root: Any) -> Dict[str, Any]:
    """只读列出游戏目录下的加载器安装备份，按创建时间新→旧排序。

    扫描 ``<game_root>/.freedeckcy-loader-backup/`` 的单层子目录（目录名即
    ``id``）；不跟随符号链接，损坏 / 空备份会跳过并写入 ``warnings``。

    返回::

        {"items": [{"id": "20261206-123456",
                    "path": "<backup_dir 绝对路径>",
                    "created_at": "2026-12-06T12:34:56",   # 本地时间 ISO
                    "files": ["winhttp.dll", ...],          # 相对备份目录
                    "file_count": 1,
                    "size_bytes": 123,
                    "loader_kind": "beplinex" | ""}],
         "total": 1,
         "backup_dir": "<game_root>/.freedeckcy-loader-backup" | "",
         "warnings": ["..."]}

    ``game_root`` 不存在 / 不是目录时抛 ``ModLoaderError``；备份根目录不存在时
    返回空列表（幂等，不报错）。函数只读，不创建 / 修改任何文件。
    """
    root = _require_game_root(game_root)
    display_root = _game_root_display(game_root)
    backup_root = os.path.join(root, BACKUP_DIR_NAME)
    display_backup_root = _join_rel(display_root, BACKUP_DIR_NAME)
    warnings: List[str] = []
    if not os.path.lexists(backup_root):
        return {
            "items": [],
            "total": 0,
            "backup_dir": "",
            "warnings": warnings,
        }
    if os.path.islink(backup_root) or not os.path.isdir(backup_root):
        warnings.append(
            "备份根目录不是普通目录（可能是符号链接），已跳过: %s" % BACKUP_DIR_NAME
        )
        return {
            "items": [],
            "total": 0,
            "backup_dir": display_backup_root,
            "warnings": warnings,
        }
    try:
        with os.scandir(backup_root) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError as exc:
        warnings.append("无法读取备份目录: %s" % exc)
        return {
            "items": [],
            "total": 0,
            "backup_dir": display_backup_root,
            "warnings": warnings,
        }

    staged: List[Tuple[float, str, Dict[str, Any]]] = []
    for entry in entries:
        name = entry.name
        if not name or name.startswith("."):
            # 跳过隐藏项（.DS_Store / 未来可能出现的内部暂存目录）。
            continue
        entry_path = entry.path
        try:
            is_link = entry.is_symlink()
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            warnings.append("跳过无法读取的备份项: %s" % _short_text(name, 200))
            continue
        if is_link:
            warnings.append("跳过符号链接备份: %s" % _short_text(name, 200))
            continue
        if not is_dir:
            warnings.append("跳过非目录备份项: %s" % _short_text(name, 200))
            continue
        files, file_warnings = _scan_backup_files(entry_path)
        warnings.extend(
            "%s: %s" % (_short_text(name, 100), item) for item in file_warnings
        )
        if not files:
            warnings.append("跳过空或损坏的备份: %s" % _short_text(name, 200))
            continue
        stamp, created_at = _backup_created(name, entry_path)
        rels = [rel for rel, _size in files]
        size_bytes = sum(size for _rel, size in files)
        staged.append(
            (
                stamp,
                name,
                {
                    "id": name,
                    "path": _join_rel(display_backup_root, name),
                    "created_at": created_at,
                    "files": rels,
                    "file_count": len(rels),
                    "size_bytes": int(size_bytes),
                    "loader_kind": _infer_backup_loader_kind(rels),
                },
            )
        )
    staged.sort(key=lambda item: (item[0], item[1]), reverse=True)
    items = [item for _stamp, _name, item in staged]
    logger.info(
        "list_loader_backups root=%s backups=%d warnings=%d",
        root,
        len(items),
        len(warnings),
    )
    return {
        "items": items,
        "total": len(items),
        "backup_dir": display_backup_root,
        "warnings": warnings,
    }


def _normalize_backup_id(value: Any) -> str:
    """校验备份 ID：必须是不含路径分隔符的单层目录名，且不能是隐藏目录。"""
    text = _as_text(value)
    if not text or not text.strip():
        raise ModLoaderError("backup_id 不能为空")
    text = text.strip()
    if text in (".", "..") or text.startswith("."):
        raise ModLoaderError("非法备份 ID: %r" % text)
    if _CONTROL_RE.search(text) or "\\" in text:
        raise ModLoaderError("非法备份 ID（含控制字符或反斜杠）: %r" % text)
    if os.path.isabs(text) or (len(text) >= 2 and text[1] == ":"):
        raise ModLoaderError("非法备份 ID（不允许绝对路径）: %r" % text)
    if (
        "/" in text
        or os.sep in text
        or (os.altsep is not None and os.altsep in text)
        or os.path.basename(text) != text
    ):
        raise ModLoaderError("非法备份 ID（不允许路径分隔符）: %r" % text)
    if len(text) > MAX_NAME:
        raise ModLoaderError("备份 ID 过长（最多 %d 字符）" % MAX_NAME)
    return text


def restore_loader_backup(
    game_root: Any,
    backup_id: Any,
    *,
    loader_kind: str = "",
) -> Dict[str, Any]:
    """把一个安装备份安全恢复回游戏目录。

    - ``backup_id`` 必须单层（如 ``"20261206-123456"``）；绝对路径、``..``、
      隐藏目录、含分隔符的 ID 一律拒绝；
    - 备份根 / 备份目录必须是 ``game_root`` 内的普通目录（拒绝符号链接与
      越界 realpath）；备份中的符号链接 / 特殊文件跳过并 warning；
    - 所有目标相对路径先用 ``_safe_target`` 预检（拒绝符号链接祖先、越界、
      目标被目录占用），预检全部通过后才开始复制；
    - 复制中途失败时 best effort 回滚：已覆盖文件用临时副本还原，新建文件删除；
    - 覆盖目标前不额外备份（安装时的备份目录本身会**保留**，可重复恢复 /
      幂等）；返回的 ``restored_files`` 是相对 ``game_root`` 的 POSIX 路径；
    - 只写 ``game_root`` 内的文件，不联网、不执行任何文件。

    返回::

        {"backup_id": "20261206-123456",
         "restored_files": ["winhttp.dll", ...],
         "backup_dir": "<game_root>/.freedeckcy-loader-backup/20261206-123456",
         "loader_kind": "beplinex" | "",
         "message": "...",
         "warnings": [...]}

    ``loader_kind`` 为空时自动从备份文件推断；传入时必须是指定加载器标识，
    与推断结果不一致仅记 warning（不阻止恢复）。
    """
    with _LOCK:
        root = _require_game_root(game_root)
        display_root = _game_root_display(game_root)
        bid = _normalize_backup_id(backup_id)
        backup_root = os.path.join(root, BACKUP_DIR_NAME)
        display_backup_root = _join_rel(display_root, BACKUP_DIR_NAME)
        if not os.path.lexists(backup_root):
            raise ModLoaderError("备份目录不存在: %s" % BACKUP_DIR_NAME)
        if os.path.islink(backup_root) or not os.path.isdir(backup_root):
            raise ModLoaderError(
                "备份根目录不是普通目录（可能是符号链接），拒绝恢复: %s"
                % BACKUP_DIR_NAME
            )
        backup_root_real = os.path.realpath(backup_root)
        if not _is_within(root, backup_root_real):
            raise ModLoaderError("备份根目录越界: %s" % BACKUP_DIR_NAME)

        backup_dir = os.path.join(backup_root, bid)
        if not os.path.lexists(backup_dir):
            raise ModLoaderError("备份不存在: %s" % bid)
        if os.path.islink(backup_dir) or not os.path.isdir(backup_dir):
            raise ModLoaderError("备份不是普通目录，拒绝恢复: %s" % bid)
        backup_real = os.path.realpath(backup_dir)
        if not _is_within(backup_root_real, backup_real):
            raise ModLoaderError("备份路径越界: %s" % bid)

        files, warnings = _scan_backup_files(backup_real)
        if not files:
            raise ModLoaderError("备份为空或已损坏，无法恢复: %s" % bid)
        rels = [rel for rel, _size in files]

        inferred = _infer_backup_loader_kind(rels)
        kind = ""
        hint = _as_text(loader_kind).strip()
        if hint:
            kind = _normalize_kind(loader_kind)
            if inferred and inferred != kind:
                warnings.append(
                    "备份推断类型为 %s，与传入的 %s 不一致，仍按传入类型恢复"
                    % (inferred, kind)
                )
        elif inferred:
            kind = inferred

        # ---- 预检：全部目标路径安全，且不会被目录占用 --------------------
        plans: List[Tuple[str, str, str]] = []
        for rel, _size in files:
            if rel == BACKUP_DIR_NAME or rel.startswith(BACKUP_DIR_NAME + "/"):
                raise ModLoaderError("拒绝把备份恢复到备份目录内: %s" % rel)
            dest = _safe_target(root, rel)
            if os.path.isdir(dest):
                raise ModLoaderError("恢复目标被目录占用，拒绝覆盖: %s" % rel)
            plans.append((rel, _join_rel(backup_real, rel), dest))

        # ---- 复制（失败 best effort 回滚） ------------------------------
        stash_root = tempfile.mkdtemp(prefix=_TMP_PREFIX, dir=root)
        overwritten: List[Tuple[str, str]] = []
        created: List[str] = []
        try:
            for rel, source_path, dest in plans:
                if os.path.lexists(dest):
                    stash_path = os.path.join(stash_root, *rel.split("/"))
                    _copy_regular_file(dest, stash_path)
                    overwritten.append((dest, stash_path))
                else:
                    created.append(dest)
                _copy_regular_file(source_path, dest)
        except BaseException:
            for dest, stash_path in reversed(overwritten):
                try:
                    _copy_regular_file(stash_path, dest)
                except (OSError, ModLoaderError) as exc:
                    warnings.append(
                        "回滚失败 %s: %s"
                        % (_short_text(_relative_to(root, dest), 200), exc)
                    )
            for dest in reversed(created):
                try:
                    if os.path.lexists(dest) and not os.path.isdir(dest):
                        os.unlink(dest)
                except OSError:
                    warnings.append(
                        "回滚删除失败: %s"
                        % _short_text(_relative_to(root, dest), 200)
                    )
            raise
        finally:
            shutil.rmtree(stash_root, ignore_errors=True)

        restored_files = sorted(rels)
        display_backup_dir = _join_rel(display_backup_root, bid)
        message = "已从备份 %s 恢复 %d 个文件" % (bid, len(restored_files))
        if kind:
            message += "（%s）" % LOADERS[kind]["display_name"]
        logger.info(
            "restore_loader_backup id=%s kind=%s files=%d",
            bid,
            kind,
            len(restored_files),
        )
        return {
            "backup_id": bid,
            "restored_files": restored_files,
            "backup_dir": display_backup_dir,
            "loader_kind": kind,
            "message": message,
            "warnings": warnings,
        }


# ---------------------------------------------------------------------------
# 公开：原生 Mod 扫描（只读）
# ---------------------------------------------------------------------------

_NATIVE_DLL_SUFFIXES = (".dll", ".dll.disabled")


def _recursive_size(path: str) -> int:
    """目录内普通文件字节和（不跟随符号链接，读取失败的文件跳过）。"""
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not os.path.islink(os.path.join(dirpath, name))
        )
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            try:
                if os.path.islink(full_path):
                    continue
                info = os.lstat(full_path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += int(info.st_size)
    return total


def _native_scan_dirs(kind: str) -> List[Tuple[str, str]]:
    """返回该加载器需要扫描的 (Mod 目录, 禁用目录) 组合（均为相对 game_root）。"""
    if kind == "skse":
        return [("Data/SKSE/Plugins", "")]
    pairs: List[Tuple[str, str]] = []
    for mod_dir, disabled_dir in _toggle_dir_pairs(kind):
        if mod_dir:
            pairs.append((mod_dir, disabled_dir or ""))
    return pairs


def _native_item_allowed(kind: str, is_dir: bool, name: str) -> bool:
    """原生扫描的条目过滤：BepInEx/MelonLoader/SKSE 收目录与 DLL；SMAPI 只收目录。"""
    if is_dir:
        # SMAPI / MelonLoader 支持目录式 Mod；BepInEx / SKSE 的目录也视为一组 Mod。
        return True
    if kind == "smapi":
        return False
    lowered = name.lower()
    return lowered.endswith(_NATIVE_DLL_SUFFIXES)


def _scan_native_dir(
    root: str,
    display_root: str,
    kind: str,
    scan_rel: str,
    enabled: bool,
    items: List[Dict[str, Any]],
    warnings: List[str],
) -> bool:
    """扫描一个 Mod 目录并把条目追加到 ``items``；返回是否因数量上限被截断。"""
    scan_abs = _join_rel(root, scan_rel)
    if not os.path.lexists(scan_abs):
        return False
    if os.path.islink(scan_abs):
        warnings.append("跳过符号链接 Mod 目录: %s" % scan_rel)
        return False
    if not os.path.isdir(scan_abs):
        warnings.append("Mod 目录被非目录占用: %s" % scan_rel)
        return False
    try:
        with os.scandir(scan_abs) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError as exc:
        warnings.append("无法读取 Mod 目录 %s: %s" % (scan_rel, exc))
        return False
    for entry in entries:
        name = entry.name
        if not name or name.startswith("."):
            # .DS_Store / 隐藏文件不是 Mod。
            continue
        try:
            if entry.is_symlink():
                warnings.append(
                    "跳过符号链接 Mod 条目: %s/%s"
                    % (scan_rel, _short_text(name, 200))
                )
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            warnings.append(
                "跳过无法读取的 Mod 条目: %s/%s"
                % (scan_rel, _short_text(name, 200))
            )
            continue
        if not _native_item_allowed(kind, is_dir, name):
            continue
        rel = scan_rel + "/" + name
        try:
            rel = _normalize_relpath(rel)
        except ModLoaderError:
            warnings.append(
                "跳过非法 Mod 路径: %s/%s" % (scan_rel, _short_text(name, 200))
            )
            continue
        if is_dir:
            size_bytes = _recursive_size(entry.path)
        else:
            try:
                info = os.lstat(entry.path)
            except OSError:
                warnings.append(
                    "跳过无法读取的 Mod: %s/%s"
                    % (scan_rel, _short_text(name, 200))
                )
                continue
            if not stat.S_ISREG(info.st_mode):
                warnings.append(
                    "跳过非普通文件 Mod: %s/%s"
                    % (scan_rel, _short_text(name, 200))
                )
                continue
            size_bytes = int(info.st_size)
        is_disabled_suffix = (not is_dir) and name.lower().endswith(
            ".disabled"
        )
        display_name = (
            name[: -len(".disabled")] if is_disabled_suffix else name
        )
        items.append(
            {
                "name": display_name,
                "path": rel,
                "abs_path": _join_rel(display_root, rel),
                "kind": "dir" if is_dir else "file",
                "enabled": bool(enabled and not is_disabled_suffix),
                "size_bytes": int(size_bytes),
                "is_dir": bool(is_dir),
            }
        )
        if len(items) >= MAX_NATIVE_MOD_ITEMS:
            warnings.append(
                "原生 Mod 数量超过上限 %d，已截断" % MAX_NATIVE_MOD_ITEMS
            )
            return True
    return False


def scan_native_mods(game_root: Any, loader_kind: Any) -> Dict[str, Any]:
    """只读扫描加载器原生 Mod 目录，识别启用 / 禁用状态。

    各加载器的扫描范围与启停约定：

    - BepInEx：``BepInEx/plugins`` 中的目录与 ``.dll``（``plugins.disabled``
      里的目录视为禁用；``*.dll.disabled`` 视为禁用文件）；
    - MelonLoader：``Mods`` 中的目录与 ``.dll``（``Mods.disabled`` /
      ``MelonLoader/Mods`` 等布局同样识别）；
    - SMAPI：``Mods`` 的子目录（``Mods.disabled`` 中为禁用）；
    - SKSE：``Data/SKSE/Plugins`` 中的目录与 ``.dll``（无原生禁用约定）；
    - ReShade：不支持原生 Mod 扫描，返回 ``supported=False``、空 ``items``。

    返回::

        {"loader_kind": "beplinex",
         "loader_name": "BepInEx",
         "mod_dir": "<game_root>/BepInEx/plugins",   # 绝对路径
         "supported": True,
         "items": [{"name": "MyMod.dll",          # 显示名（去掉 .disabled）
                    "path": "BepInEx/plugins/MyMod.dll",  # 相对 game_root
                    "abs_path": "<绝对路径>",
                    "kind": "file" | "dir",
                    "is_dir": False,
                    "enabled": True,
                    "size_bytes": 123}],
         "enabled_count": 1,
         "disabled_count": 5,
         "message": "...",
         "warnings": [...]}

    - ``path`` 是相对 ``game_root`` 的 POSIX 路径（禁用条目也会带上
      ``Mods.disabled`` / ``.disabled`` 真实路径），可直接回传给
      ``set_native_mod_enabled``；``abs_path`` 是绝对路径；
    - 目录的 ``size_bytes`` 是递归普通文件字节和；符号链接不跟随、不计数；
    - 加载器未安装 / Mod 目录不存在时是幂等的：``supported=True``、``items=[]``；
    - 只读，不创建 / 修改任何文件；未知加载器抛 ``ModLoaderError``。
    """
    root = _require_game_root(game_root)
    kind = _normalize_kind(loader_kind)
    display_root = _game_root_display(game_root)
    spec = LOADERS[kind]
    if kind == "reshade":
        return {
            "loader_kind": kind,
            "loader_name": spec["display_name"],
            "mod_dir": "",
            "supported": False,
            "items": [],
            "enabled_count": 0,
            "disabled_count": 0,
            "message": "ReShade 不支持原生 Mod 启停扫描",
            "warnings": [],
        }

    pairs = _native_scan_dirs(kind)
    items: List[Dict[str, Any]] = []
    warnings: List[str] = []
    scanned_dirs = 0
    truncated = False
    for mod_dir, disabled_dir in pairs:
        for scan_rel, enabled in ((mod_dir, True), (disabled_dir, False)):
            if not scan_rel:
                continue
            if not os.path.lexists(_join_rel(root, scan_rel)):
                continue
            scanned_dirs += 1
            if _scan_native_dir(
                root, display_root, kind, scan_rel, enabled, items, warnings
            ):
                truncated = True
                break
        if truncated:
            break

    items.sort(key=lambda item: (item["name"].lower(), item["path"]))
    enabled_count = sum(1 for item in items if item["enabled"])
    disabled_count = len(items) - enabled_count
    primary = pairs[0][0] if pairs else ""
    mod_dir_text = _join_rel(display_root, primary) if primary else ""
    if items:
        message = "在 %s 中找到 %d 个 Mod（启用 %d / 禁用 %d）" % (
            primary,
            len(items),
            enabled_count,
            disabled_count,
        )
    elif scanned_dirs:
        message = "%s 目录为空或没有可识别的 Mod" % primary
    else:
        message = "未找到 %s 的原生 Mod 目录（可能未安装加载器）" % spec[
            "display_name"
        ]
    logger.info(
        "scan_native_mods kind=%s items=%d enabled=%d",
        kind,
        len(items),
        enabled_count,
    )
    return {
        "loader_kind": kind,
        "loader_name": spec["display_name"],
        "mod_dir": mod_dir_text,
        "supported": True,
        "items": items,
        "enabled_count": enabled_count,
        "disabled_count": disabled_count,
        "message": message,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 公开：卸载加载器（remove_loader 的便捷包装）
# ---------------------------------------------------------------------------


def uninstall_loader(
    game_root: Any,
    loader_kind: Any,
    *,
    remove_mods: bool = False,
) -> Dict[str, Any]:
    """卸载加载器（``remove_loader`` 的便捷包装），默认保留 Mod 目录。

    - ``removed`` / ``kept_mods`` 都是相对 ``game_root`` 的 POSIX 路径列表；
      ``kept_mods`` 即 ``remove_loader`` 返回的 ``kept``（默认卸载时保留的
      原生 Mod 目录）；
    - ``remove_mods=True`` 时一并删除原生 Mod 目录（含用户 Mod），否则保留；
    - 加载器未安装时幂等：``removed=[]``，不报错；
    - 未知加载器 / 非法游戏目录抛 ``ModLoaderError``；
    - 只做本地文件删除，不联网、不执行任何文件。

    返回::

        {"loader_kind": "smapi",
         "removed": ["StardewModdingAPI", "smapi-internal", ...],
         "kept_mods": ["Mods"],
         "remove_mods": False,
         "installed": False,          # 卸载后是否仍检测到该加载器
         "message": "...",
         "warnings": [...]}
    """
    with _LOCK:
        root = _require_game_root(game_root)
        kind = _normalize_kind(loader_kind)
        result = remove_loader(root, kind, remove_mods=remove_mods)
    removed = list(result.get("removed", []))
    kept_mods = list(result.get("kept", []))
    message = result.get("message", "")
    logger.info(
        "uninstall_loader kind=%s removed=%d kept_mods=%d",
        kind,
        len(removed),
        len(kept_mods),
    )
    return {
        "loader_kind": kind,
        "removed": removed,
        "kept_mods": kept_mods,
        "remove_mods": bool(result.get("remove_mods", remove_mods)),
        "installed": bool(result.get("installed", False)),
        "message": message,
        "warnings": list(result.get("warnings", [])),
    }
