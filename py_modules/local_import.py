"""本地 ROM / 游戏导入中心（纯后端）。

给「本地导入」集成层提供可测试的扫描 / 平台识别 / 目录匹配 / 去重 / 导入计划 API。
本模块的设计约束：

1. **零运行时依赖**：只用 Python 标准库，不 import ``decky`` / ``config`` /
   ``aiohttp``；可以在 pytest、命令行工具里脱离 Decky 运行时直接使用。
   ``emulator_manager`` 只在 ``detect_emulator`` 里延迟导入，import 失败时使用
   内置回退表（字段命名与 ``emulator_manager.get_spec`` 保持一致）。
2. **只读**：扫描 / 识别 / 计划全程不写盘、不改用户文件；``plan_to_install_records``
   只做纯数据转换，落盘由上层安装层决定。
3. **best-effort**：单个目录 / 文件失败（权限、消失、坏文件名）只记入 ``errors``，
   不中断整体扫描。
4. **有界**：扫描有最大深度、最大文件数与最大耗时；返回值全部 JSON-safe。
5. **路径安全**：只从 ``realpath`` 后的根目录出发；不跟随符号链接，不进入隐藏目录
   与系统目录，并做根目录内包含性校验。

公开 API
========
- :func:`scan_roots`：递归扫描若干根目录，返回文件列表（绝对路径）。
- :func:`detect_platform` / :func:`extract_title` / :func:`identify_file`：
  按扩展名 + 目录名识别平台、清洗显示标题、一次性输出识别结果。
- :func:`detect_emulator`：平台 -> 模拟器描述（兼容 ``emulator_manager.get_spec``）。
- :func:`match_catalog`：标题规范化后与目录条目匹配，返回候选+置信度。
- :func:`dedupe_local`：按 ROM 路径 / 规范化标题 / Steam appid 标记重复项。
- :func:`build_import_plan`：扫描 + 识别 + 匹配 + 去重，输出导入计划。
- :func:`plan_to_install_records`：把计划转成安装层可直接消费的记录（不写盘）。

``build_import_plan`` 的 item 字段::

    {
        "path": "/roms/gba/Game.gba",   # realpath
        "title": "Game",                # 显示标题（去区号/版本/括号噪声）
        "platform": "gba",              # 11 个受支持平台之一，或 ""（无法识别）
        "emulator": "mgba",             # emulator_manager 的 adapter 命名；PC 为 "pc"
        "matched_game_id": "12345",     # 未匹配为 ""
        "match_confidence": 1.0,        # 0.0 ~ 1.0
        "duplicate": false,
        "duplicate_of": "",             # 重复项指向 installed:/shortcut:/local:
        "reason": "matched",            # 见下
        "extension": ".gba",
        "size_bytes": 123,
        "steam_appid": 0,
        "supported": true,
        "archive": false,
    }

``reason`` 取值：``matched`` / ``unmatched`` / ``duplicate_rom_path`` /
``duplicate_title`` / ``duplicate_steam_appid`` / ``duplicate_game_id`` /
``unsupported_platform``。
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 受支持的平台标识（与 ``emulator_manager`` 的 10 个平台 + ``pc`` 对齐）。
SUPPORTED_PLATFORMS: Tuple[str, ...] = (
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
    "pc",
)

DEFAULT_MAX_DEPTH = 6
#: 单次扫描最多返回的文件数（防止误选整个 HOME 卡死 UI）。
DEFAULT_MAX_FILES = 5000
#: 单次扫描的墙钟耗时上限（秒）。
DEFAULT_MAX_SECONDS = 5.0
#: max_depth 的安全上限，避免调用方传入离谱值。
MAX_DEPTH_LIMIT = 32
#: match_catalog 默认返回的候选数量。
MAX_CATALOG_MATCHES = 10
#: 标题匹配候选纳入阈值（低于该置信度不返回）。
MATCH_THRESHOLD = 0.6

#: 压缩包：目录名提示可决定平台，否则按 PC 包处理（安装层负责解包/再识别）。
ARCHIVE_EXTENSIONS = frozenset({".zip", ".7z"})

#: 扩展名 -> 平台候选（按常见程度排序，第一个为默认）。
#: 多候选的扩展名（.iso/.cue/.chd/.bin/.pbp/.elf）优先用目录名 / 文件名提示消歧。
EXTENSION_PLATFORMS: Dict[str, Tuple[str, ...]] = {
    # GBA / Game Boy 家族（mGBA 一并支持 .gb/.gbc）
    ".gba": ("gba",),
    ".agb": ("gba",),
    ".gb": ("gba",),
    ".gbc": ("gba",),
    # PSP
    ".cso": ("psp",),
    ".pbp": ("psp", "ps1"),
    # NDS
    ".nds": ("nds",),
    ".dsi": ("nds",),
    ".srl": ("nds",),
    # PS1 / PS2 碟镜像（多候选，需要目录名消歧）
    ".cue": ("ps1", "ps2"),
    ".chd": ("ps1", "ps2"),
    ".m3u": ("ps1",),
    ".iso": ("ps2", "psp", "ps1", "ps3"),
    ".bin": ("md", "ps1", "ps2"),
    ".gz": ("ps2",),
    # FC / NES / SNES 家族（Mesen2 同时支持 NES/SNES）
    ".nes": ("fc",),
    ".fds": ("fc",),
    ".unf": ("fc",),
    ".unif": ("fc",),
    ".sfc": ("fc",),
    ".smc": ("fc",),
    ".fig": ("fc",),
    ".swc": ("fc",),
    # MD / Genesis
    ".md": ("md",),
    ".gen": ("md",),
    ".smd": ("md",),
    ".32x": ("md",),
    # 3DS
    ".3ds": ("3ds",),
    ".cia": ("3ds",),
    ".cci": ("3ds",),
    ".cxi": ("3ds",),
    ".app": ("3ds",),
    ".3dsx": ("3ds",),
    ".axf": ("3ds",),
    # PS2 / PS3
    ".pkg": ("ps3",),
    ".self": ("ps3",),
    ".elf": ("psp", "3ds", "ps3"),
    # Switch
    ".nsp": ("switch",),
    ".xci": ("switch",),
    ".nca": ("switch",),
    # 压缩包
    ".zip": ("pc",),
    ".7z": ("pc",),
    # 已识别但现有模拟器注册表没有对应平台（Wii / GameCube 的 Dolphin 格式）。
    # 扫描/计划会保留该文件并标记 supported=False，交给上层提示用户。
    ".rvz": (),
}

#: 所有被本模块当作「ROM / 游戏候选」的扩展名。
ROM_EXTENSIONS = frozenset(EXTENSION_PLATFORMS)

#: 下载/解压半成品后缀：扫描时直接忽略。
IGNORED_FILE_SUFFIXES: Tuple[str, ...] = (
    ".part",
    ".tmp",
    ".crdownload",
    ".download",
    ".partial",
    ".aria2",
    ".!qb",
    ".!ut",
)

#: 系统 / 元数据目录名（小写比较）。隐藏目录（. 开头）由通用规则覆盖。
SKIP_DIR_NAMES = frozenset(
    {
        "__macosx",
        "system volume information",
        "$recycle.bin",
        "$windows.~bt",
        "$windows.~ws",
        "recycler",
        "lost+found",
        "@eadir",
        "#recycle",
        ".trashes",
        ".trash",
        ".spotlight-v100",
        ".fseventsd",
        "node_modules",
        "windows.old",
    }
)

#: 系统 / 元数据文件名（小写比较）。
SKIP_FILE_NAMES = frozenset(
    {
        ".ds_store",
        "thumbs.db",
        "ehthumbs.db",
        "desktop.ini",
        "icon\r",
    }
)

# 去重原因码（dedupe_local 的 duplicate_reason / build_import_plan 的 reason 后缀）。
DUPLICATE_ROM_PATH = "rom_path"
DUPLICATE_TITLE = "title"
DUPLICATE_STEAM_APPID = "steam_appid"
DUPLICATE_GAME_ID = "game_id"

# 计划 item 的 reason 常量。
REASON_MATCHED = "matched"
REASON_UNMATCHED = "unmatched"
REASON_UNSUPPORTED = "unsupported_platform"

#: 允许 max_depth 语义说明：根目录为第 0 层，最多向下遍历 max_depth 层子目录。
MAX_FILES_LIMIT = 200000

# ---------------------------------------------------------------------------
# 标题规范化
# ---------------------------------------------------------------------------

_BRACKET_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|【[^【】]*】|（[^（）]*）|\{[^{}]*\}")
_DISC_RE = re.compile(r"\b(?:disc|disk|cd)\b\s*[-_ ]?\s*(\d+)", re.IGNORECASE)
_VERSION_RE = re.compile(
    r"\b(?:v|ver|version)\.?\s*[0-9]+(?:\.[0-9]+)*[a-z]?\b"
    r"|\b(?:rev|revision)\.?\s*[a-z0-9]+\b",
    re.IGNORECASE,
)
# 区号只在结尾时剥离（"(USA)" 这类括号内区号由 _BRACKET_RE 处理），
# 这样 "Super Mario World" 这类标题里的 world 不会被误删。
_TRAILING_REGION_RE = re.compile(
    r"(?:[\s._\-–—/]+(?:usa|europe|eur|japan|jpn|asia|china|chn|taiwan|korea|kor"
    r"|australia|aus|germany|ger|france|fra|spain|spa|italy|ita|brazil|bra|canada"
    r"|russia|rus|ntsc|pal))+\s*$",
    re.IGNORECASE,
)
_NON_TITLE_RE = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff]+")
_ALIAS_SPLIT_RE = re.compile(r"[\/｜|]+")
_SPACE_RE = re.compile(r"\s+")

#: 平台别名（用于 catalog entry / detect_emulator 入参归一化）。
PLATFORM_ALIASES: Dict[str, str] = {
    "psx": "ps1",
    "playstation": "ps1",
    "ns": "switch",
    "nsw": "switch",
    "genesis": "md",
    "megadrive": "md",
    "nes": "fc",
    "snes": "fc",
    "sfc": "fc",
    "famicom": "fc",
    "steam": "pc",
    "windows": "pc",
    "win": "pc",
    "gameboy": "gba",
    "gb": "gba",
    "gbc": "gba",
    "ds": "nds",
}

#: 目录名/文件名平台提示：按「越具体越靠前」排序，命中即返回。
#: 例：``/roms/PSP Games/Game.iso`` -> psp；``/roms/PS2/Game.iso`` -> ps2。
_DIR_PLATFORM_HINTS: Tuple[Tuple[str, str], ...] = (
    ("game boy advance", "gba"),
    ("gameboy advance", "gba"),
    ("game boy color", "gba"),
    ("gameboy color", "gba"),
    ("nintendo entertainment system", "fc"),
    ("playstation portable", "psp"),
    ("playstation 2", "ps2"),
    ("playstation 3", "ps3"),
    ("playstation 1", "ps1"),
    ("playstation one", "ps1"),
    # 泛化的 "PlayStation" 目录按 PS1 处理（PS2/PS3/PSP 有更具体的提示先命中）。
    ("playstation", "ps1"),
    ("super nintendo", "fc"),
    ("super famicom", "fc"),
    ("nintendo 3ds", "3ds"),
    ("nintendo ds", "nds"),
    ("nintendo switch", "switch"),
    ("sega mega drive", "md"),
    ("sega genesis", "md"),
    ("mega drive", "md"),
    ("famicom", "fc"),
    ("gba", "gba"),
    ("gbc", "gba"),
    ("nds", "nds"),
    ("3ds", "3ds"),
    ("psp", "psp"),
    ("psx", "ps1"),
    ("psone", "ps1"),
    ("ps1", "ps1"),
    ("ps2", "ps2"),
    ("ps3", "ps3"),
    ("switch", "switch"),
    ("snes", "fc"),
    ("nes", "fc"),
    ("fc", "fc"),
    ("genesis", "md"),
    ("megadrive", "md"),
    ("md", "md"),
    ("citra", "3ds"),
    ("azahar", "3ds"),
    ("melonds", "nds"),
    ("ppsspp", "psp"),
    ("mgba", "gba"),
    ("pcsx2", "ps2"),
    ("rpcs3", "ps3"),
    ("yuzu", "switch"),
    ("eden", "switch"),
    ("ryujinx", "switch"),
    ("windows", "pc"),
    ("pc", "pc"),
    ("gb", "gba"),
    ("ds", "nds"),
)


def _strip_accents(text: str) -> str:
    """NFKD 去重音/全角兼容化（Pokémon -> Pokemon，／ -> /）。"""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _split_aliases(text: str) -> List[str]:
    """按中英文斜杠切分「中文名/英文名」形式的别名。"""
    parts = _ALIAS_SPLIT_RE.split(str(text or ""))
    return [part.strip() for part in parts if part.strip()]


def _normalize_title_text(text: str) -> str:
    """标题规范化：去括号、版本号/区号、碟号、标点、大小写、重音。

    中文用空格分词可能不同（"塞尔达 传说" vs "塞尔达传说"），因此比较时还会
    再看去掉空格后的紧凑形式（见 ``_alias_similarity``）。
    """
    value = _strip_accents(str(text or ""))
    if not value:
        return ""
    value = value.casefold()
    value = _BRACKET_RE.sub(" ", value)
    value = _DISC_RE.sub(" ", value)
    value = _VERSION_RE.sub(" ", value)
    value = _TRAILING_REGION_RE.sub(" ", value)
    value = _NON_TITLE_RE.sub(" ", value)
    return _SPACE_RE.sub(" ", value).strip()


def _title_aliases(text: str) -> List[str]:
    """标题 -> 规范化后的别名列表（处理 "中文/English" 双标题）。"""
    aliases: List[str] = []
    seen: Set[str] = set()
    for part in _split_aliases(_strip_accents(str(text or ""))):
        normalized = _normalize_title_text(part)
        if normalized and normalized not in seen:
            seen.add(normalized)
            aliases.append(normalized)
    return aliases


def _disc_number(text: str) -> int:
    """提取 Disc/CD 碟号；多碟游戏去重时用来区分不同碟。"""
    match = _DISC_RE.search(str(text or ""))
    if not match:
        return 0
    try:
        return max(0, int(match.group(1)))
    except (TypeError, ValueError):
        return 0


def _title_dedupe_keys(text: str) -> Set[str]:
    """去重用的标题 key 集合：别名 + 碟号后缀，短标题直接放弃避免误判。"""
    disc = _disc_number(text)
    keys: Set[str] = set()
    for alias in _title_aliases(text):
        if len(alias.replace(" ", "")) < 2:
            continue
        keys.add(f"{alias}#disc{disc}" if disc else alias)
    return keys


def _alias_similarity(left: str, right: str) -> Tuple[float, str]:
    """单个别名对的置信度与匹配类型。"""
    if not left or not right:
        return 0.0, "fuzzy"
    left_compact = left.replace(" ", "")
    right_compact = right.replace(" ", "")
    if left == right or (left_compact and left_compact == right_compact):
        return 1.0, "exact"
    shorter = min(len(left_compact), len(right_compact))
    longer = max(len(left_compact), len(right_compact))
    # 包含匹配要求短串 >=4 字符且占比不低于 50%：避免 "Game" 命中 "Another Game"
    # 这类泛化标题，同时保留 "Pokemon Emerald" / "Pokemon Emerald Version" 的匹配。
    if shorter >= 4 and longer and (shorter / float(longer)) >= 0.5 and (
        left_compact in right_compact
        or right_compact in left_compact
        or left in right
        or right in left
    ):
        containment = 0.82 + 0.08 * (shorter / float(longer))
        return round(min(0.9, containment), 4), "contains"
    # CJK 没有空格：字符序列相似度为主，英文单词 Jaccard 为辅。
    sequence = difflib.SequenceMatcher(None, left_compact, right_compact).ratio()
    left_tokens = set(left.split())
    right_tokens = set(right.split())
    union = left_tokens | right_tokens
    jaccard = (len(left_tokens & right_tokens) / float(len(union))) if union else 0.0
    fuzzy = 0.55 * sequence + 0.45 * jaccard
    return round(min(0.78, max(0.0, fuzzy)), 4), "fuzzy"


def _best_alias_score(query_aliases: Sequence[str], entry_aliases: Sequence[str]) -> Tuple[float, str]:
    """两组别名取最高置信度。"""
    best_score = 0.0
    best_type = "fuzzy"
    for query_alias in query_aliases:
        for entry_alias in entry_aliases:
            score, match_type = _alias_similarity(query_alias, entry_alias)
            if score > best_score + 1e-9:
                best_score = score
                best_type = match_type
                if best_score >= 1.0:
                    return 1.0, "exact"
    return best_score, best_type


def extract_title(value: str) -> str:
    """从文件名/路径清洗出用于展示的标题。

    去掉 ``(USA)`` / ``[!]`` / ``(Rev 1)`` / ``v1.0`` 等标签，下划线换空格；
    场景命名的点分文件名（``Pokemon.Emerald.USA.gba``）会转成空格；
    但保留 ``(Disc N)`` 以便多碟列表可读（去重时也用它区分碟）。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    raw = raw.replace("\\", "/").rstrip("/")
    name = raw.rsplit("/", 1)[-1].strip()
    if not name:
        return ""
    stem, extension = os.path.splitext(name)
    if extension.lower() in ROM_EXTENSIONS:
        base = stem
    else:
        base = name
    disc = _disc_number(name)
    title = base.replace("_", " ")
    title = _BRACKET_RE.sub(" ", title)
    title = _DISC_RE.sub(" ", title)
    title = _VERSION_RE.sub(" ", title)
    title = _TRAILING_REGION_RE.sub(" ", title)
    title = title.strip(" -–—.:·")
    title = _SPACE_RE.sub(" ", title).strip()
    if " " not in title and "." in title:
        title = _SPACE_RE.sub(" ", title.replace(".", " ")).strip()
    if not title:
        title = _SPACE_RE.sub(" ", base.replace("_", " ")).strip() or name
    if disc:
        title = f"{title} (Disc {disc})"
    return title


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _abspath(value: Any) -> str:
    """展开 ~ 并转绝对路径（不解析符号链接）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normpath(os.path.abspath(os.path.expanduser(text)))
    except (OSError, ValueError):
        return ""


def _realpath(value: Any) -> str:
    """realpath（失败时退回 abspath）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(text))
    except (OSError, ValueError):
        return _abspath(text)


def _monotonic() -> float:
    """时间源包装：方便测试 monkeypatch 耗时上限逻辑。"""
    return time.monotonic()


def _normalized_path(value: Any) -> str:
    """去重用的路径 key。"""
    real = _realpath(value)
    return os.path.normcase(real) if real else ""


def _is_within(path: str, root: str) -> bool:
    """path 是否位于 root 内（都应为 realpath）。"""
    if not path or not root:
        return False
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except (OSError, ValueError):
        return False


def _as_mapping(value: Any) -> Dict[str, Any]:
    """把 dict / dataclass / 普通对象转成浅拷贝 dict（best-effort）。"""
    if isinstance(value, Mapping):
        return dict(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return dataclasses.asdict(value)
        except Exception:
            pass
    if value is None:
        return {}
    data = getattr(value, "__dict__", None)
    if isinstance(data, dict):
        return dict(data)
    try:
        return dict(value)  # type: ignore[arg-type]
    except Exception:
        return {}


def _value(source: Any, *names: str, default: Any = "") -> Any:
    """从 dict / dataclass / 普通对象按候选字段名取第一个非空值。"""
    if source is None:
        return default
    if isinstance(source, Mapping):
        for name in names:
            if name in source:
                candidate = source[name]
                if candidate is not None and candidate != "":
                    return candidate
        return default
    for name in names:
        try:
            candidate = getattr(source, name)
        except Exception:
            continue
        if candidate is not None and candidate != "":
            return candidate
    return default


def _to_str(value: Any, default: str = "") -> str:
    try:
        text = str(value if value is not None else "").strip()
    except Exception:
        return default
    return text or default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            return float(str(value).strip())
        except (TypeError, ValueError):
            return default


def _normalize_platform_key(value: Any) -> str:
    """平台别名归一化（psx -> ps1、ns -> switch、genesis -> md ...）。"""
    key = _to_str(value).casefold()
    if not key:
        return ""
    return PLATFORM_ALIASES.get(key, key)


# ---------------------------------------------------------------------------
# 平台识别
# ---------------------------------------------------------------------------


def _hint_key(text: str) -> str:
    """目录名/文件名 -> 两侧带空格的匹配 key，便于整词匹配。"""
    value = _strip_accents(str(text or "")).casefold()
    value = _NON_TITLE_RE.sub(" ", value)
    value = _SPACE_RE.sub(" ", value).strip()
    return f" {value} " if value else ""


def _text_platform_hint(text: str) -> str:
    """从一段文本（目录名、文件名 stem）中找平台提示。"""
    key = _hint_key(text)
    if not key:
        return ""
    for phrase, platform_name in _DIR_PLATFORM_HINTS:
        if f" {phrase} " in key:
            return platform_name
    return ""


def _path_platform_hint(path: str, root: str = "") -> str:
    """沿目录层级（由深到浅）找平台提示；root 存在时只看 root 相对层级。"""
    target_dir = os.path.dirname(_abspath(path))
    root_abs = _abspath(root) if root else ""
    if root_abs and target_dir:
        try:
            relative = os.path.relpath(target_dir, root_abs)
        except (OSError, ValueError):
            relative = ""
        if relative and not relative.startswith(".."):
            parts = [part for part in relative.split(os.sep) if part and part != "."]
            for part in reversed(parts):
                hint = _text_platform_hint(part)
                if hint:
                    return hint
            root_name = os.path.basename(root_abs)
            if root_name:
                hint = _text_platform_hint(root_name)
                if hint:
                    return hint
            return ""
    parts = [part for part in target_dir.split(os.sep) if part]
    for part in reversed(parts):
        hint = _text_platform_hint(part)
        if hint:
            return hint
    return ""


def _filename_platform_hint(path: str) -> str:
    name = os.path.basename(_abspath(path))
    stem = os.path.splitext(name)[0]
    return _text_platform_hint(stem)


def _has_disc_sibling(path: str, siblings: Optional[Iterable[str]]) -> bool:
    """同目录是否存在同名 .cue/.chd/.m3u（存在时 .bin 视为碟镜像的轨道数据）。"""
    if not siblings:
        return False
    stem = os.path.splitext(os.path.basename(_abspath(path)))[0].casefold()
    if not stem:
        return False
    wanted = {stem + suffix for suffix in (".cue", ".chd", ".m3u")}
    for item in siblings:
        name = os.path.basename(str(item or "")).casefold()
        if name in wanted:
            return True
    return False


def _resolve_platform(path: str, root: str = "", siblings: Optional[Iterable[str]] = None) -> str:
    """扩展名 + 目录名 + 同名碟镜像上下文 -> 平台标识。"""
    absolute = _abspath(path)
    if not absolute:
        return ""
    name = os.path.basename(absolute)
    extension = os.path.splitext(name)[1].casefold()
    candidates = EXTENSION_PLATFORMS.get(extension)
    if candidates is None:
        return ""  # 非 ROM/游戏扩展名
    if not candidates:
        return ""  # 已识别但没有对应平台（.rvz）
    directory_hint = _path_platform_hint(absolute, root)
    filename_hint = _filename_platform_hint(absolute)
    if extension in ARCHIVE_EXTENSIONS:
        return directory_hint or filename_hint or candidates[0]
    if len(candidates) == 1:
        # 扩展名已经足够明确（.gba/.nsp/.nes...），目录名不覆盖。
        return candidates[0]
    if extension == ".bin":
        if _has_disc_sibling(absolute, siblings):
            if directory_hint in ("ps1", "ps2"):
                return directory_hint
            return "ps1"
    for hint in (directory_hint, filename_hint):
        if hint and hint in candidates:
            return hint
    return candidates[0]


def detect_platform(path: str, *, root: Optional[str] = None, siblings: Optional[Iterable[str]] = None) -> str:
    """按扩展名 + 目录名识别 ROM 平台。

    :param path: 文件路径（或文件名；只用于判断扩展名/目录名）。
    :param root: 扫描根目录；给了就只用 root 相对层级里的目录名做提示。
    :param siblings: 同目录文件名列表；用于识别 ``.bin`` 是否与 ``.cue`` 配套。
    :return: ``gba/psp/nds/ps1/fc/md/3ds/ps2/ps3/switch/pc`` 之一；
             非 ROM 扩展名或暂不支持平台（如 ``.rvz``）返回 ``""``。
    """
    try:
        return _resolve_platform(str(path or ""), str(root or ""), siblings)
    except Exception:
        return ""


def identify_file(
    path: str,
    *,
    root: Optional[str] = None,
    siblings: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """识别单个文件，返回 JSON-safe 的描述 dict。"""
    absolute = _abspath(path)
    name = os.path.basename(absolute) if absolute else ""
    extension = os.path.splitext(name)[1].casefold() if name else ""
    candidates = EXTENSION_PLATFORMS.get(extension, ())
    platform_name = detect_platform(absolute, root=root, siblings=siblings)
    emulator_info = detect_emulator(platform_name) if platform_name else None
    return {
        "path": absolute,
        "name": name,
        "title": extract_title(name) or name,
        "extension": extension,
        "recognized": extension in ROM_EXTENSIONS,
        "platform": platform_name,
        "platform_candidates": list(candidates),
        "supported": platform_name in SUPPORTED_PLATFORMS,
        "emulator": emulator_info.adapter if emulator_info else "",
        "emulator_name": emulator_info.name if emulator_info else "",
    }


# ---------------------------------------------------------------------------
# 模拟器
# ---------------------------------------------------------------------------

#: emulator_manager 不可用时的回退表；字段命名与 EmulatorSpec 保持一致。
_FALLBACK_EMULATORS: Dict[str, Dict[str, Any]] = {
    "gba": {
        "name": "mGBA",
        "adapter": "mgba",
        "launch_args": ("-f", "{rom}"),
        "rom_extensions": (".gba", ".agb", ".gb", ".gbc"),
    },
    "psp": {
        "name": "PPSSPP",
        "adapter": "ppsspp",
        "launch_args": ("--fullscreen", "{rom}"),
        "rom_extensions": (".iso", ".cso", ".pbp", ".elf"),
    },
    "nds": {
        "name": "melonDS",
        "adapter": "melonds",
        "launch_args": ("{rom}",),
        "rom_extensions": (".nds", ".dsi", ".srl"),
    },
    "ps1": {
        "name": "DuckStation",
        "adapter": "duckstation",
        "launch_args": ("-batch", "-fullscreen", "{rom}"),
        "rom_extensions": (".m3u", ".cue", ".chd", ".iso", ".pbp", ".bin"),
    },
    "fc": {
        "name": "Mesen2",
        "adapter": "mesen",
        "launch_args": ("/fullscreen", "{rom}"),
        "rom_extensions": (".nes", ".fds", ".unf", ".unif", ".sfc", ".smc"),
    },
    "md": {
        "name": "Mesen2",
        "adapter": "mesen",
        "launch_args": ("/fullscreen", "{rom}"),
        "rom_extensions": (".md", ".gen", ".smd", ".bin", ".32x"),
    },
    "3ds": {
        "name": "Azahar",
        "adapter": "azahar",
        "launch_args": ("{rom}",),
        "rom_extensions": (".3ds", ".cci", ".cxi", ".app", ".3dsx", ".axf"),
    },
    "ps2": {
        "name": "PCSX2",
        "adapter": "pcsx2",
        "launch_args": ("-batch", "-fullscreen", "{rom}"),
        "rom_extensions": (".iso", ".chd", ".cue", ".bin", ".gz"),
    },
    "ps3": {
        "name": "RPCS3",
        "adapter": "rpcs3",
        "launch_args": ("--no-gui", "{rom}"),
        "rom_extensions": (".iso", ".pkg", ".elf", ".self"),
    },
    "switch": {
        "name": "Eden",
        "adapter": "eden",
        "launch_args": ("{rom}",),
        "rom_extensions": (".nsp", ".xci"),
    },
    "pc": {
        "name": "PC",
        "adapter": "pc",
        "launch_args": (),
        "rom_extensions": (".exe",),
    },
}


@dataclass(frozen=True)
class EmulatorInfo:
    """平台对应的模拟器描述（兼容 ``emulator_manager.EmulatorSpec`` 的字段命名）。"""

    platform: str
    name: str
    adapter: str
    launch_args: Tuple[str, ...] = ()
    rom_extensions: Tuple[str, ...] = ()
    #: ``emulator_manager``（真实注册表）或 ``builtin``（回退表）。
    source: str = "builtin"

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe 字典（tuple -> list）。"""
        return {
            "platform": self.platform,
            "name": self.name,
            "adapter": self.adapter,
            "launch_args": list(self.launch_args),
            "rom_extensions": list(self.rom_extensions),
            "source": self.source,
        }


def _load_emulator_spec(platform_name: str) -> Optional[Any]:
    """延迟导入 emulator_manager 取 spec；缺失/异常一律返回 None 供回退。"""
    try:
        import emulator_manager  # 局部导入：脱离 Decky 的环境里可能不存在
    except Exception:
        return None
    getter = getattr(emulator_manager, "get_spec", None)
    if not callable(getter):
        return None
    try:
        return getter(platform_name)
    except Exception:
        return None


def _emulator_info_from_fallback(platform_name: str) -> Optional[EmulatorInfo]:
    data = _FALLBACK_EMULATORS.get(platform_name)
    if not data:
        return None
    return EmulatorInfo(
        platform=platform_name,
        name=str(data.get("name") or platform_name.upper()),
        adapter=str(data.get("adapter") or platform_name),
        launch_args=tuple(str(item) for item in (data.get("launch_args") or ())),
        rom_extensions=tuple(str(item).casefold() for item in (data.get("rom_extensions") or ())),
        source="builtin",
    )


def detect_emulator(platform: Any) -> Optional[EmulatorInfo]:
    """平台 -> 模拟器描述；未知平台返回 ``None``。

    优先复用 ``emulator_manager.get_spec``（字段命名保持一致）；emulator_manager
    不可用或抛异常时回退到内置静态表，保证纯后端可测试。
    """
    key = _normalize_platform_key(platform)
    if not key:
        return None
    spec = _load_emulator_spec(key)
    if spec is not None:
        try:
            return EmulatorInfo(
                platform=key,
                name=_to_str(_value(spec, "name"), key.upper()),
                adapter=_to_str(_value(spec, "adapter"), key),
                launch_args=tuple(str(item) for item in (_value(spec, "launch_args", default=()) or ())),
                rom_extensions=tuple(
                    str(item).casefold() for item in (_value(spec, "rom_extensions", default=()) or ())
                ),
                source="emulator_manager",
            )
        except Exception:
            pass
    return _emulator_info_from_fallback(key)


# ---------------------------------------------------------------------------
# 目录扫描
# ---------------------------------------------------------------------------


def _coerce_roots(roots: Any) -> List[Any]:
    """把 roots 归一化为列表（单个 str/Path 不会被逐字符遍历）。"""
    if roots is None:
        return []
    if isinstance(roots, (str, bytes, os.PathLike)):
        return [roots]
    try:
        return list(roots)
    except TypeError:
        return []


def _coerce_int(value: Any, default: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_depth(max_depth: Any) -> int:
    depth = _coerce_int(max_depth, DEFAULT_MAX_DEPTH)
    return max(0, min(MAX_DEPTH_LIMIT, depth))


def _coerce_max_files(max_files: Any) -> int:
    files = _coerce_int(max_files, DEFAULT_MAX_FILES)
    return max(0, min(MAX_FILES_LIMIT, files))


def _is_unsafe_root(root: str) -> bool:
    """拒绝扫描文件系统根（误选时开销巨大且无意义）。"""
    text = str(root or "").rstrip("/")
    if not text:
        return True
    if text == os.path.abspath(os.sep).rstrip("/"):
        return True
    # Windows 盘符根（兼容在非 Windows 上构造的路径字符串）
    if re.fullmatch(r"[A-Za-z]:", text):
        return True
    return False


def _is_ignored_file(name: str) -> bool:
    lowered = name.casefold()
    if lowered in SKIP_FILE_NAMES:
        return True
    return any(lowered.endswith(suffix) for suffix in IGNORED_FILE_SUFFIXES)


def _scan_roots_detailed(
    roots: Any,
    *,
    max_depth: Any = DEFAULT_MAX_DEPTH,
    max_files: Any = DEFAULT_MAX_FILES,
    max_seconds: Any = DEFAULT_MAX_SECONDS,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """扫描实现：返回 (files, errors, truncated)。"""
    files: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    truncated = False
    depth_cap = _coerce_depth(max_depth)
    file_cap = _coerce_max_files(max_files)
    try:
        seconds_cap = None if max_seconds is None else max(0.0, float(max_seconds))
    except (TypeError, ValueError):
        seconds_cap = DEFAULT_MAX_SECONDS
    deadline = _monotonic() + seconds_cap if seconds_cap is not None else None
    seen_roots: Set[str] = set()
    seen_files: Set[str] = set()

    for raw_root in _coerce_roots(roots):
        if max_files is not None and len(files) >= file_cap:
            truncated = True
            errors.append(
                {
                    "code": "file_limit_reached",
                    "message": f"文件数达到上限 {file_cap}，扫描提前结束",
                    "path": "",
                }
            )
            break
        root = _realpath(raw_root)
        if not root:
            errors.append({"code": "invalid_root", "message": "根目录为空", "path": str(raw_root or "")})
            continue
        if root in seen_roots:
            continue
        seen_roots.add(root)
        if _is_unsafe_root(root):
            errors.append({"code": "unsafe_root", "message": "拒绝扫描文件系统根目录", "path": root})
            continue
        if not os.path.exists(root):
            errors.append({"code": "missing_root", "message": "根目录不存在", "path": root})
            continue
        if not os.path.isdir(root):
            errors.append({"code": "not_directory", "message": "根路径不是目录", "path": root})
            continue

        stack: List[Tuple[str, int]] = [(root, 0)]
        while stack:
            if deadline is not None and _monotonic() > deadline:
                truncated = True
                errors.append(
                    {
                        "code": "time_limit_reached",
                        "message": f"扫描超过 {seconds_cap} 秒，提前结束",
                        "path": root,
                    }
                )
                break
            directory, depth = stack.pop()
            try:
                entries = list(os.scandir(directory))
            except PermissionError as exc:
                errors.append(
                    {
                        "code": "permission_denied",
                        "message": f"无权限读取目录：{exc}",
                        "path": directory,
                    }
                )
                continue
            except OSError as exc:
                errors.append({"code": "scan_error", "message": f"读取目录失败：{exc}", "path": directory})
                continue
            entries.sort(key=lambda entry: entry.name.casefold())
            subdirs: List[Tuple[str, int]] = []
            stop_scan = False
            for entry in entries:
                if len(files) >= file_cap:
                    truncated = True
                    errors.append(
                        {
                            "code": "file_limit_reached",
                            "message": f"文件数达到上限 {file_cap}，扫描提前结束",
                            "path": directory,
                        }
                    )
                    stop_scan = True
                    break
                name = str(entry.name or "")
                if not name or name.startswith("."):
                    continue
                if _is_ignored_file(name):
                    continue
                try:
                    if entry.is_symlink():
                        # 不跟随任何符号链接：既避免逃逸出根目录，也避免目录环。
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if name.casefold() in SKIP_DIR_NAMES:
                            continue
                        if depth < depth_cap:
                            subdirs.append((entry.path, depth + 1))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat_result = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    errors.append({"code": "scan_error", "message": f"读取文件信息失败：{exc}", "path": entry.path})
                    continue
                real = _realpath(entry.path)
                if not _is_within(real, root):
                    errors.append({"code": "path_escape", "message": "跳过根目录之外的文件", "path": entry.path})
                    continue
                if real in seen_files:
                    continue
                seen_files.add(real)
                files.append(
                    {
                        "path": real,
                        "root": root,
                        "name": name,
                        "extension": os.path.splitext(name)[1].casefold(),
                        "size_bytes": max(0, _to_int(getattr(stat_result, "st_size", 0), 0)),
                        "mtime": max(0, _to_int(getattr(stat_result, "st_mtime", 0), 0)),
                    }
                )
            if stop_scan:
                break
            for subdir in reversed(subdirs):
                stack.append(subdir)
        if truncated:
            break

    files.sort(key=lambda item: str(item.get("path") or ""))
    return files, errors, truncated


def scan_roots(
    roots: Any,
    max_depth: int = DEFAULT_MAX_DEPTH,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
) -> List[Dict[str, Any]]:
    """递归扫描根目录，返回文件列表（JSON-safe，按路径排序）。

    - 跳过隐藏目录/文件、系统目录（``__MACOSX`` / ``System Volume Information`` 等）、
      符号链接（不跟随、也不返回链接文件本身）、下载半成品（``.part``/``.tmp`` 等）。
    - 根目录为第 0 层，最多向下遍历 ``max_depth`` 层子目录。
    - 文件数超过 ``max_files`` 或耗时超过 ``max_seconds`` 时提前结束（best-effort）。
    - 不存在的根目录 / 非目录 / 无权限目录会被跳过；需要错误详情请用
      :func:`build_import_plan`（其 ``errors`` 字段暴露内部扫描错误）。

    返回的每个元素::

        {"path": ..., "root": ..., "name": ..., "extension": ...,
         "size_bytes": ..., "mtime": ...}
    """
    try:
        files, _errors, _truncated = _scan_roots_detailed(
            roots,
            max_depth=max_depth,
            max_files=max_files,
            max_seconds=max_seconds,
        )
        return files
    except Exception:
        # 兜底：扫描绝不向上抛异常，避免拖垮插件后台任务。
        return []


# ---------------------------------------------------------------------------
# 目录匹配
# ---------------------------------------------------------------------------


def _entry_titles(entry: Any) -> List[str]:
    """目录条目的候选标题（title / title_zh / title_en，去重保序）。"""
    titles: List[str] = []
    seen: Set[str] = set()
    for key in ("title", "title_zh", "title_en", "name"):
        text = _to_str(_value(entry, key))
        if text and text not in seen:
            seen.add(text)
            titles.append(text)
    return titles


def _entry_game_id(entry: Any) -> str:
    return _to_str(_value(entry, "game_id", "gameId", "id"))


def _entry_platform(entry: Any) -> str:
    return _normalize_platform_key(_value(entry, "platform"))


def _entry_steam_appid(entry: Any) -> int:
    return max(0, _to_int(_value(entry, "steam_appid", "steam_app_id", "appid"), 0))


def _query_title(value: Any) -> str:
    """match_catalog 的查询标题：传路径/带 ROM 扩展名时先清洗。"""
    text = _to_str(value)
    if not text:
        return ""
    if "/" in text or "\\" in text:
        return extract_title(text)
    extension = os.path.splitext(text)[1].casefold()
    if extension in ROM_EXTENSIONS:
        return extract_title(text)
    return text


def match_catalog(
    entries: Optional[Iterable[Any]],
    title: Any,
    *,
    platform: Any = "",
    limit: int = MAX_CATALOG_MATCHES,
) -> List[Dict[str, Any]]:
    """把（ROM 清洗后的）标题与目录条目匹配，返回候选+置信度。

    - 标题规范化：去括号（区号/版本/语言）、去版本号、去结尾区号、大小写/重音归一、
      ``中文名/English`` 双标题按别名拆分、标点/空格归一。
    - ``title`` 与某个 entry 的 ``game_id`` 完全相等时直接返回置信度 1.0 的精确命中。
    - ``platform`` 给出时：平台一致的候选加分、不一致的降权（不直接过滤，避免识别
      有误时丢匹配）。
    - 返回候选按置信度降序，最多 ``limit`` 个；每条::

        {"game_id", "title", "platform", "steam_appid",
         "confidence", "match_type", "platform_match"}

    置信度参考：game_id 精确=1.0；标题精确=1.0（平台不一致 0.95）；
    包含=0.82~0.90；模糊=0.60~0.78。
    """
    query = _query_title(title)
    if not query:
        return []
    preferred_platform = _normalize_platform_key(platform)
    query_aliases = _title_aliases(query)
    if not query_aliases:
        return []
    query_raw = str(title or "").strip().casefold()
    try:
        entry_list = list(entries or [])
    except TypeError:
        return []
    max_results = max(1, min(50, _coerce_int(limit, MAX_CATALOG_MATCHES)))

    # 先处理 game_id 精确匹配（查询本身可能就是目录 game_id）。
    for entry in entry_list:
        game_id = _entry_game_id(entry)
        if not game_id or game_id.casefold() != query_raw:
            continue
        titles = _entry_titles(entry)
        return [
            {
                "game_id": game_id,
                "title": titles[0] if titles else game_id,
                "platform": _entry_platform(entry),
                "steam_appid": _entry_steam_appid(entry),
                "confidence": 1.0,
                "match_type": "game_id",
                "platform_match": bool(
                    preferred_platform
                    and _entry_platform(entry)
                    and _entry_platform(entry) == preferred_platform
                ),
            }
        ]

    hits: List[Dict[str, Any]] = []
    for entry in entry_list:
        try:
            titles = _entry_titles(entry)
            if not titles:
                continue
            entry_aliases: List[str] = []
            for raw_title in titles:
                entry_aliases.extend(_title_aliases(raw_title))
            score, match_type = _best_alias_score(query_aliases, entry_aliases)
            if score < MATCH_THRESHOLD:
                continue
            entry_platform = _entry_platform(entry)
            platform_match = False
            if preferred_platform and entry_platform:
                if entry_platform == preferred_platform:
                    score = min(1.0, round(score + 0.02, 4))
                    platform_match = True
                else:
                    score = max(0.0, round(score - 0.05, 4))
            if score < MATCH_THRESHOLD:
                continue
            hits.append(
                {
                    "game_id": _entry_game_id(entry),
                    "title": titles[0],
                    "platform": entry_platform,
                    "steam_appid": _entry_steam_appid(entry),
                    "confidence": round(score, 4),
                    "match_type": match_type,
                    "platform_match": platform_match,
                }
            )
        except Exception:
            # 单条坏 entry 不影响整体匹配（best-effort）。
            continue

    # 同一 game_id 只保留最高分，再按置信度/平台一致性/标题排序。
    best_by_id: Dict[str, Dict[str, Any]] = {}
    for hit in hits:
        key = hit["game_id"] or f"{hit['title']}|{hit['platform']}"
        current = best_by_id.get(key)
        if current is None or (hit["confidence"], hit["platform_match"]) > (
            current["confidence"],
            current["platform_match"],
        ):
            best_by_id[key] = hit
    ordered = sorted(
        best_by_id.values(),
        key=lambda item: (-item["confidence"], -int(item["platform_match"]), item["title"]),
    )
    return ordered[:max_results]


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


class _DedupeIndex:
    """已安装记录 / Steam 快捷方式 / 本次作业的重复检测索引。"""

    def __init__(self) -> None:
        self._paths: Dict[str, str] = {}
        self._titles: Dict[str, str] = {}
        self._appids: Dict[int, str] = {}
        self._game_ids: Dict[str, str] = {}

    # -- 建索引 ---------------------------------------------------------
    def add_installed(self, record: Any) -> None:
        game_id = _to_str(_value(record, "game_id"))
        label = f"installed:{game_id or _to_str(_value(record, 'game_title', 'title')) or 'unknown'}"
        for key in ("rom_path", "install_path"):
            path_key = _normalized_path(_value(record, key))
            if path_key and path_key not in self._paths:
                self._paths[path_key] = label
        title = _to_str(_value(record, "game_title", "title", "game_title_text"))
        for title_key in _title_dedupe_keys(title):
            self._titles.setdefault(title_key, label)
        appid = max(0, _to_int(_value(record, "steam_app_id", "steam_appid", "appid"), 0))
        if appid:
            self._appids.setdefault(appid, label)
        if game_id:
            self._game_ids.setdefault(game_id.casefold(), label)

    def add_shortcut(self, row: Any) -> None:
        appid = max(0, _to_int(_value(row, "appid", "app_id", "steam_appid"), 0))
        unsigned = max(0, _to_int(_value(row, "appid_unsigned"), 0))
        label = f"shortcut:{appid or unsigned or _to_str(_value(row, 'app_name', 'AppName', 'title')) or 'unknown'}"
        app_name = _to_str(_value(row, "app_name", "AppName", "title", "name"))
        for title_key in _title_dedupe_keys(app_name):
            self._titles.setdefault(title_key, label)
        for key in ("exe", "exe_real"):
            path_key = _normalized_path(_value(row, key))
            if path_key and path_key not in self._paths:
                self._paths[path_key] = label
        for candidate_appid in (appid, unsigned):
            if candidate_appid:
                self._appids.setdefault(candidate_appid, label)

    def add_job(self, job: Any, *, label: str = "") -> None:
        path_key = _normalized_path(_value(job, "path", "rom_path", "file"))
        title = _to_str(_value(job, "title"))
        if not title and path_key:
            title = extract_title(path_key)
        label = label or f"local:{_value(job, 'path', 'rom_path', 'file') or title or 'unknown'}"
        if path_key:
            self._paths.setdefault(path_key, label)
        for title_key in _title_dedupe_keys(title):
            self._titles.setdefault(title_key, label)
        appid = max(0, _to_int(_value(job, "steam_appid", "steam_app_id", "appid"), 0))
        if appid:
            self._appids.setdefault(appid, label)

    # -- 检测 -----------------------------------------------------------
    def check(
        self,
        *,
        path: Any = "",
        title: Any = "",
        steam_appid: Any = 0,
        game_id: Any = "",
    ) -> Tuple[str, str]:
        """返回 (duplicate_reason, duplicate_of)；无重复返回 ("", "")。"""
        path_key = _normalized_path(path)
        if path_key and path_key in self._paths:
            return DUPLICATE_ROM_PATH, self._paths[path_key]
        for title_key in _title_dedupe_keys(_to_str(title)):
            if title_key in self._titles:
                return DUPLICATE_TITLE, self._titles[title_key]
        appid = max(0, _to_int(steam_appid, 0))
        if appid and appid in self._appids:
            return DUPLICATE_STEAM_APPID, self._appids[appid]
        game_key = _to_str(game_id).casefold()
        if game_key and game_key in self._game_ids:
            return DUPLICATE_GAME_ID, self._game_ids[game_key]
        return "", ""


def _job_steam_appid(job: Any) -> int:
    return max(0, _to_int(_value(job, "steam_appid", "steam_app_id", "appid"), 0))


def _job_title(job: Any) -> str:
    title = _to_str(_value(job, "title", "game_title"))
    if title:
        return title
    path = _to_str(_value(job, "path", "rom_path", "file"))
    return extract_title(path) if path else ""


def dedupe_local(
    jobs: Optional[Iterable[Any]],
    installed_games: Optional[Iterable[Any]] = None,
    existing_shortcuts: Optional[Iterable[Any]] = None,
) -> List[Dict[str, Any]]:
    """给本地导入作业打去重标记，返回与输入等长、同序的标注列表。

    去重维度：
      1. **ROM 路径**（realpath 归一）：与已安装记录的 ``rom_path/install_path``、
         Steam 快捷方式的 ``exe/exe_real``、以及本批前面的作业比较；
      2. **规范化标题**（去括号/版本/区号、双标题别名、多碟用 ``Disc N`` 区分）；
      3. **Steam appid**（已安装记录的 ``steam_app_id``、快捷方式的 ``appid``）。

    每个输出元素是输入作业的浅拷贝，追加::

        {"duplicate": bool, "duplicate_reason": "rom_path"|"title"|"steam_appid"|"",
         "duplicate_of": "installed:..." | "shortcut:..." | "local:..." | ""}

    输入可以是 dict / dataclass / 普通对象；``jobs`` 为空时返回 ``[]``。
    """
    try:
        job_list = list(jobs or [])
    except TypeError:
        return []
    index = _DedupeIndex()
    for record in installed_games or []:
        try:
            index.add_installed(record)
        except Exception:
            continue
    for row in existing_shortcuts or []:
        try:
            index.add_shortcut(row)
        except Exception:
            continue

    annotated: List[Dict[str, Any]] = []
    for job in job_list:
        data = _as_mapping(job)
        path = _to_str(_value(job, "path", "rom_path", "file"))
        title = _job_title(job)
        appid = _job_steam_appid(job)
        try:
            reason, duplicate_of = index.check(path=path, title=title, steam_appid=appid)
        except Exception:
            reason, duplicate_of = "", ""
        data["duplicate"] = bool(reason)
        data["duplicate_reason"] = reason
        data["duplicate_of"] = duplicate_of
        annotated.append(data)
        if not reason:
            try:
                index.add_job(data, label=f"local:{path or title or 'unknown'}")
            except Exception:
                pass
    return annotated


# ---------------------------------------------------------------------------
# 导入计划
# ---------------------------------------------------------------------------


def _normalize_installed_input(
    installed_records: Any,
    existing_shortcuts: Optional[Iterable[Any]],
) -> Tuple[List[Any], List[Any]]:
    """兼容 list / 单条 dict / {installed_games, existing_shortcuts} 三种入参。"""
    installed: List[Any] = []
    shortcuts: List[Any] = []
    for row in existing_shortcuts or []:
        shortcuts.append(row)
    if installed_records is None:
        return installed, shortcuts
    if isinstance(installed_records, Mapping):
        mapping = dict(installed_records)
        found_list = False
        for key in ("installed_games", "items", "records", "games"):
            values = mapping.get(key)
            if isinstance(values, (list, tuple)):
                installed.extend(values)
                found_list = True
                break
        for key in ("existing_shortcuts", "shortcuts", "steam_shortcuts"):
            values = mapping.get(key)
            if isinstance(values, (list, tuple)):
                shortcuts.extend(values)
        if not found_list:
            installed.append(mapping)
        return installed, shortcuts
    if isinstance(installed_records, (str, bytes)):
        return installed, shortcuts
    try:
        installed.extend(list(installed_records))
    except TypeError:
        installed.append(installed_records)
    return installed, shortcuts


def _siblings_by_dir(files: Sequence[Mapping[str, Any]]) -> Dict[str, List[str]]:
    siblings: Dict[str, List[str]] = {}
    for item in files:
        path = str(item.get("path") or "")
        if not path:
            continue
        directory = os.path.dirname(path)
        siblings.setdefault(directory, []).append(os.path.basename(path))
    return siblings


def build_import_plan(
    roots: Any,
    catalog_entries: Optional[Iterable[Any]] = None,
    installed_records: Any = None,
    *,
    existing_shortcuts: Optional[Iterable[Any]] = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_files: int = DEFAULT_MAX_FILES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
) -> Dict[str, Any]:
    """扫描 + 识别 + 目录匹配 + 去重，生成导入计划（纯数据，不写盘）。

    :param roots: 一个或多个待扫描根目录（str/Path 或可迭代）。
    :param catalog_entries: 目录条目（``game_catalog.GameCatalogEntry`` 或同名字段 dict）。
    :param installed_records: 已安装记录列表；也接受
        ``{"installed_games": [...], "existing_shortcuts": [...]}`` 形式。
    :param existing_shortcuts: 额外 Steam 快捷方式行（``app_name/exe/appid``）。
    :return: ``{"items": [...], "totals": {...}, "errors": [...], "truncated": bool}``。
        item 结构见模块文档；``errors`` 元素为
        ``{"code", "message", "path"}``；totals 为
        ``{"files", "candidates", "importable", "duplicates", "unsupported",
        "matched", "unmatched", "total_bytes"}``。
    """
    try:
        entry_list = list(catalog_entries or [])
    except TypeError:
        entry_list = []
    installed, shortcuts = _normalize_installed_input(installed_records, existing_shortcuts)
    try:
        scanned, errors, truncated = _scan_roots_detailed(
            roots,
            max_depth=max_depth,
            max_files=max_files,
            max_seconds=max_seconds,
        )
    except Exception as exc:  # 理论上不会发生，兜底保证返回结构稳定
        scanned, errors, truncated = [], [{"code": "scan_error", "message": str(exc), "path": ""}], False

    siblings_map = _siblings_by_dir(scanned)

    index = _DedupeIndex()
    for record in installed:
        try:
            index.add_installed(record)
        except Exception:
            continue
    for row in shortcuts:
        try:
            index.add_shortcut(row)
        except Exception:
            continue

    items: List[Dict[str, Any]] = []
    # 去重的处理顺序：.cue/.chd/.m3u 优先于配套的 .bin，避免把轨道文件当成游戏导入。
    companion_rank = {".cue": 0, ".chd": 0, ".m3u": 0, ".bin": 1}
    candidates = [
        file_info
        for file_info in scanned
        if str(file_info.get("extension") or "") in ROM_EXTENSIONS
    ]
    candidates.sort(
        key=lambda file_info: (
            companion_rank.get(str(file_info.get("extension") or ""), 0),
            str(file_info.get("path") or ""),
        )
    )
    for file_info in candidates:
        path = str(file_info.get("path") or "")
        try:
            extension = str(file_info.get("extension") or "").casefold()
            directory = os.path.dirname(path)
            siblings = siblings_map.get(directory)
            platform_name = _resolve_platform(path, str(file_info.get("root") or ""), siblings)
            title = extract_title(path) or str(file_info.get("name") or path)
            emulator_info = detect_emulator(platform_name) if platform_name else None
            emulator = emulator_info.adapter if emulator_info else ""
            supported = platform_name in SUPPORTED_PLATFORMS and bool(platform_name)
            matched_game_id = ""
            match_confidence = 0.0
            steam_appid = 0
            if entry_list and supported:
                matches = match_catalog(entry_list, title, platform=platform_name, limit=1)
                if matches:
                    best = matches[0]
                    matched_game_id = _to_str(best.get("game_id"))
                    match_confidence = round(min(1.0, max(0.0, _to_float(best.get("confidence"), 0.0))), 4)
                    steam_appid = max(0, _to_int(best.get("steam_appid"), 0))
            duplicate_reason, duplicate_of = index.check(
                path=path,
                title=title,
                steam_appid=steam_appid,
                game_id=matched_game_id,
            )
            if duplicate_reason:
                reason = f"duplicate_{duplicate_reason}"
            elif not supported:
                reason = REASON_UNSUPPORTED
            elif matched_game_id:
                reason = REASON_MATCHED
            else:
                reason = REASON_UNMATCHED
            item = {
                "path": path,
                "title": title,
                "platform": platform_name,
                "emulator": emulator,
                "matched_game_id": matched_game_id,
                "match_confidence": match_confidence,
                "duplicate": bool(duplicate_reason),
                "duplicate_of": duplicate_of,
                "reason": reason,
                "extension": extension,
                "size_bytes": max(0, _to_int(file_info.get("size_bytes"), 0)),
                "steam_appid": steam_appid,
                "supported": supported,
                "archive": extension in ARCHIVE_EXTENSIONS,
            }
        except Exception as exc:
            errors.append({"code": "item_error", "message": f"处理文件失败：{exc}", "path": path})
            continue
        items.append(item)
        if not item["duplicate"] and item["supported"]:
            try:
                index.add_job(item, label=f"local:{path}")
            except Exception:
                pass

    items.sort(key=lambda item: str(item.get("path") or ""))
    importable = [item for item in items if item["supported"] and not item["duplicate"]]
    totals = {
        "files": len(scanned),
        "candidates": len(items),
        "importable": len(importable),
        "duplicates": sum(1 for item in items if item["duplicate"]),
        "unsupported": sum(1 for item in items if not item["supported"]),
        "matched": sum(1 for item in items if item["matched_game_id"]),
        "unmatched": sum(1 for item in items if item["supported"] and not item["matched_game_id"]),
        "total_bytes": sum(max(0, _to_int(item.get("size_bytes"), 0)) for item in importable),
    }
    return {"items": items, "totals": totals, "errors": errors, "truncated": bool(truncated)}


def _local_game_id(path: str) -> str:
    """本地游戏（目录里没有）的稳定 game_id：路径 sha1 前缀。"""
    digest = hashlib.sha1(str(path or "").encode("utf-8", "replace")).hexdigest()
    return f"local-{digest[:12]}"


def plan_to_install_records(plan: Any) -> List[Dict[str, Any]]:
    """把导入计划转成安装层可直接消费的记录列表（纯转换，不写盘）。

    只输出「受支持且非重复」的 item；记录字段对齐
    ``tianyi_store.TianyiInstalledGame.from_dict`` 的命名（game_id / game_title /
    install_path / source_path / rom_path / platform / emulator ...），可直接
    ``TianyiInstalledGame.from_dict(record)``。

    - 匹配到目录的游戏沿用目录 ``game_id``；未匹配的用 ``local-<sha1前12位>``
      稳定 id（同一路径多次导入结果一致）。
    - 压缩包（``.zip/.7z``）的 ``source_path`` 是包路径、``rom_path`` 留空，
      由安装层解包后再定位 ROM；``install_path`` 也留空，由安装层决定目标目录。

    :param plan: :func:`build_import_plan` 的返回值；非法/空输入返回 ``[]``。
    """
    if not isinstance(plan, Mapping):
        return []
    try:
        items = list(plan.get("items") or [])
    except TypeError:
        return []
    records: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        try:
            if item.get("duplicate") or not item.get("supported", True):
                continue
            path = _to_str(item.get("path"))
            platform_name = _normalize_platform_key(item.get("platform"))
            if not path or not platform_name:
                continue
            real_path = _realpath(path)
            extension = os.path.splitext(real_path)[1].casefold()
            is_archive = bool(item.get("archive")) or extension in ARCHIVE_EXTENSIONS
            title = _to_str(item.get("title")) or extract_title(real_path) or os.path.basename(real_path)
            matched_game_id = _to_str(item.get("matched_game_id"))
            game_id = matched_game_id or _local_game_id(real_path)
            emulator = "" if platform_name == "pc" else _to_str(item.get("emulator"))
            records.append(
                {
                    "game_id": game_id,
                    "game_title": title,
                    "title": title,
                    "platform": platform_name,
                    "emulator": emulator,
                    "install_path": "",
                    "source_path": path,
                    "rom_path": "" if is_archive else real_path,
                    "status": "planned",
                    "size_bytes": max(0, _to_int(item.get("size_bytes"), 0)),
                    "steam_app_id": max(0, _to_int(item.get("steam_appid"), 0)),
                    "launcher_path": "",
                    "source": "local_import",
                    "matched_game_id": matched_game_id,
                    "match_confidence": max(0.0, min(1.0, _to_float(item.get("match_confidence"), 0.0))),
                }
            )
        except Exception:
            continue
    return records
