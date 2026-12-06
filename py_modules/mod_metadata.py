"""本地 Mod 元数据 / 依赖校验 / 加载顺序核心（纯 stdlib、只读、可单元测试）。

本模块给「本地游戏 Mod 管理器」提供**不联网、不执行 Mod 文件**的纯逻辑层：

- :func:`read_metadata`：读取一个本地 Mod 源目录，识别名称 / 版本 / 作者 / 描述 /
  类型 / 加载器 / 唯一 id / 依赖 / 游戏版本；
- :func:`normalize_dependency`：把多种书写方式的依赖统一成
  ``{"id", "version", "required"}``；
- :func:`parse_semver` / :func:`compare_versions`：宽松版本号解析与比较
  （不依赖 ``packaging``，允许 ``1.2`` / ``v1.2.3`` / ``1.2.3.4`` / 预发布等）；
- :func:`version_satisfies`：判断版本是否满足 ``*`` / ``>=`` / ``<=`` / ``^`` /
  ``~`` / ``1.2.*`` / 空格或逗号连接的区间 / ``||`` 或区间；
- :func:`validate_dependencies`：依赖缺失 / 版本不满足 / 循环依赖检测 + 拓扑排序；
- :func:`sort_load_order`：只做稳定拓扑排序；
- :func:`check_game_compatibility`：按 Mod 声明的游戏版本要求校验当前游戏版本。

支持的 Mod 格式（按优先级）
---------------------------
1. **SMAPI manifest.json**：``Name`` / ``Author`` / ``Version`` / ``Description`` /
   ``UniqueID`` / ``EntryDll`` / ``ContentPackFor`` / ``Dependencies`` /
   ``MinimumGameVersion`` / ``MinimumApiVersion``；
2. **Thunderstore manifest.json**：``name`` / ``version_number`` / ``description`` /
   ``dependencies``（``Author-Mod-1.0.0`` 形式的字符串）；作者可从包目录名
   ``Author-Mod-Version`` 或非标准 ``author`` 字段推断；
3. **BepInEx 目录结构**：``BepInEx/plugins/<name>.dll``（可带版本后缀
   ``<name>-1.2.3.dll``），并可从同目录 README / 包内 manifest.json 补充字段；
4. **MelonLoader 目录结构**：``Mods/*.dll`` 与 ``Mods/*.json``；
5. **ReShade**：``.fx`` / ``.fxh`` 判为 shader，``.ini`` 判为 preset，可从注释行
   提取 Author / Version / Description / Game version；
6. **通用回退**：README（标题、Author/Version/Description/Game version 标签）→
   文件名 / 目录名（``MyMod-1.2.3``）。

返回结构（``read_metadata``）::

    {
      "name": str,               # 展示名（已清洗）
      "version": str,            # 版本（已清洗；可能为空）
      "author": str,
      "description": str,
      "kind": str,               # content-pack / code-mod / shader / preset / unknown
      "loader": str,             # smapi / thunderstore / bepinex / melonloader / reshade / generic
      "unique_id": str,          # 稳定标识；SMAPI 用 UniqueID，Thunderstore 用 Author-Mod
      "dependencies": [{"id": str, "version": str, "required": bool}, ...],
      "game_version": str,       # 声明的游戏版本要求；空串表示未声明
      "source": str,             # 传入的源目录字符串
      "confidence": float,       # 0.0 ~ 1.0，按证据强度递减
      "warnings": [str, ...],    # 回退 / 损坏 JSON / 缺字段等提示
    }

``warnings`` 中的路径均为源目录内相对路径，便于 UI 展示；``confidence`` 参考值：
SMAPI manifest ≈ 0.95、Thunderstore ≈ 0.9、普通 JSON ≈ 0.8、DLL/ReShade 结构 ≈
0.5~0.65、README ≈ 0.4、文件名/目录名 ≈ 0.25、无任何线索 = 0.0。

设计约束
--------
- 纯 stdlib（``json`` / ``os`` / ``re`` / ``stat``），不 import ``decky`` / ``config``；
- **只读文件**：不写、不删、不 chmod，不联网，不调用 ``subprocess``，不解析 DLL
  二进制内容（只使用文件名）；
- 所有返回值 JSON-safe（``json.dumps(result)`` 可用），不包含 Path / 集合等对象；
- 宽松优先：损坏 JSON 尝试修复（去注释 / 尾逗号）；无法识别时逐级回退而不是抛错；
- 输入非法（``None`` / 非目录 / 空目录）不抛异常，返回带 warning 的空元数据。

``validate_dependencies`` 返回::

    {
      "ok": bool,                # 无缺失、无循环、无必选依赖版本不满足
      "missing": [{"mod": str, "id": str, "version": str}, ...],
      "mismatched": [{"mod": str, "id": str, "version": str,
                      "actual": str, "optional": bool}, ...],
      "cycles": [["a", "b", "a"], ...],   # 闭合 cycle path
      "order": [str, ...],       # 依赖在前；循环成员按输入顺序附在末尾
      "warnings": [str, ...],
    }

依赖版本语义：无比较符的裸版本按「最低版本」（``>=``）校验，显式写比较符 / 范围
时按范围解析；无法解析的版本约束只告警、不阻塞（宽松）。游戏版本兼容同理：裸
版本按最低版本理解，精确等值请写 ``=1.2.3``。
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import re
import stat
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger("freedeckcy.mod_metadata")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "read_metadata",
    "normalize_dependency",
    "parse_semver",
    "compare_versions",
    "version_satisfies",
    "validate_dependencies",
    "sort_load_order",
    "check_game_compatibility",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MAX_JSON_BYTES = 1024 * 1024
MAX_README_BYTES = 64 * 1024
MAX_INI_BYTES = 64 * 1024
MAX_SCAN_FILES = 20_000
MAX_SCAN_DEPTH = 8
MAX_JSON_CANDIDATES = 12
MAX_DEPENDENCIES = 256
MAX_WARNINGS = 64
MAX_NAME = 200
MAX_AUTHOR = 200
MAX_VERSION = 64
MAX_UNIQUE_ID = 200
MAX_DEPENDENCY_ID = 200
MAX_DESCRIPTION = 2000
MAX_SOURCE = 4096
MAX_WARNING_LEN = 300

MANIFEST_BASENAME = "manifest.json"
_AUX_MANIFEST_BASENAMES = frozenset(
    {"mod.json", "modinfo.json", "info.json", "about.json", "plugin.json", "metadata.json"}
)
_JSON_EXCLUDED_BASENAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "tsconfig.json",
        "config.json",
        "configuration.json",
        "settings.json",
        "launchsettings.json",
        "appsettings.json",
    }
)
_README_BASENAMES = frozenset(
    {
        "readme",
        "readme.md",
        "readme.txt",
        "readme.rst",
        "readme.markdown",
        "readme.mdown",
        "readme.mkd",
        "readme.html",
        "readme.htm",
        "readme.1st",
        "readme1st",
    }
)
_CONTENT_FILENAMES = frozenset({"content.json", "content-pack.json", "contentpack.json"})
_PRUNED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "dist-artifacts",
    }
)

LOADER_SMAPI = "smapi"
LOADER_THUNDERSTORE = "thunderstore"
LOADER_BEPINEX = "bepinex"
LOADER_MELONLOADER = "melonloader"
LOADER_RESHADE = "reshade"
LOADER_GENERIC = "generic"

KIND_CONTENT_PACK = "content-pack"
KIND_CODE_MOD = "code-mod"
KIND_SHADER = "shader"
KIND_PRESET = "preset"
KIND_UNKNOWN = "unknown"

CONFIDENCE_SMAPI = 0.95
CONFIDENCE_THUNDERSTORE = 0.9
CONFIDENCE_JSON = 0.8
CONFIDENCE_BEPINEX = 0.65
CONFIDENCE_MELONLOADER = 0.65
CONFIDENCE_GENERIC_DLL = 0.5
CONFIDENCE_RESHADE_SHADER = 0.55
CONFIDENCE_RESHADE_PRESET = 0.5
CONFIDENCE_README = 0.4
CONFIDENCE_FILENAME = 0.25
CONFIDENCE_NONE = 0.0

# 版本号 / 约束 / 文件名里的版本后缀
_SEMVER_RE = re.compile(
    r"^(?P<core>\d+(?:\.\d+)*)"
    r"(?:-(?P<pre>[0-9A-Za-z][0-9A-Za-z.-]*))?"
    r"(?:\+(?P<build>[0-9A-Za-z][0-9A-Za-z.-]*))?$"
)
_COMPARATOR_RE = re.compile(r"^(>=|<=|>|<|=|\^|~)\s*(.*)$")
_COMPARATOR_PREFIX_RE = re.compile(r"^(?:>=|<=|>|<|=|\^|~)")
_WILDCARD_SUFFIX_RE = re.compile(r"^(?P<prefix>v?\d+(?:\.\d+)*)(?:\.(?:\*|[xX]))$")
_TRAILING_VERSION_RE = re.compile(
    r"^(?P<name>.+?)[\s._-]+v?"
    r"(?P<version>\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.]+)?)$"
)
_BRACKET_VERSION_RE = re.compile(
    r"^(?P<name>.+?)\s*[\[\(]\s*v?"
    r"(?P<version>\d+(?:\.\d+){0,3}(?:[-+][0-9A-Za-z.]+)?)\s*[\]\)]\s*$"
)
_BRACKET_AUTHOR_RE = re.compile(r"^\[(?P<author>[^\[\]]+)\]\s*(?P<rest>.+)$")
_LABEL_LINE_RE = re.compile(
    r"^(?P<label>[A-Za-z][A-Za-z0-9 _-]{0,40}|作者|版本|游戏版本|简介|描述)"
    r"\s*[:=：]\s*(?P<value>.+)$"
)
_VERSION_TOKEN_SPLIT_RE = re.compile(r"[,\s]+")
_OR_SPLIT_RE = re.compile(r"\s*\|\|\s*")
_COMMENT_BLOCK_RE = re.compile(r"/\*.*?\*/", re.S)
_COMMENT_LINE_RE = re.compile(r"(?m)^\s*//.*$")
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_MARKUP_STRIP = "#>*-+_`~ \t;"

_LABEL_FIELD_MAP = {
    "author": "author",
    "authors": "author",
    "author(s)": "author",
    "created by": "author",
    "made by": "author",
    "by": "author",
    "作者": "author",
    "version": "version",
    "mod version": "version",
    "version number": "version",
    "版本": "version",
    "description": "description",
    "summary": "description",
    "about": "description",
    "简介": "description",
    "描述": "description",
    "game version": "game_version",
    "requires game version": "game_version",
    "required game version": "game_version",
    "minimum game version": "game_version",
    "游戏版本": "game_version",
}
_MIN_GAME_LABELS = frozenset(
    {"requires game version", "required game version", "minimum game version"}
)


# ---------------------------------------------------------------------------
# 基础清洗工具
# ---------------------------------------------------------------------------


def _source_to_text(source_dir: Any) -> str:
    """把传入的源路径统一成 str（非法输入返回空串）。"""
    try:
        value = os.fspath(source_dir)
    except TypeError:
        return ""
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except (UnicodeDecodeError, ValueError):
            return ""
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_SOURCE]


def _as_text(value: Any, limit: int, default: str = "") -> str:
    """把 str / int / float 清洗成受限长度的单行文本；其它类型返回 default。"""
    if isinstance(value, str):
        text = value
    elif isinstance(value, bool):
        return default
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        return default
    text = re.sub(r"\s+", " ", text.replace("\x00", " ")).strip()
    if not text:
        return default
    return text[:limit]


def _join_text_list(value: Any, limit: int) -> str:
    """把字符串列表（如 authors）拼成逗号分隔文本。"""
    if isinstance(value, (list, tuple, set, frozenset)):
        parts: List[str] = []
        for item in value:
            text = _as_text(item, limit)
            if text:
                parts.append(text)
            if len(parts) >= 8:
                break
        return ", ".join(parts)[:limit]
    return _as_text(value, limit)


def _clean_field_text(value: Any, limit: int) -> str:
    """清洗 README / ini 标签值（去掉 Markdown / 注释残留标记）。"""
    text = _as_text(value, limit * 2)
    if not text:
        return ""
    text = text.strip(" \t*`_~|")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _clean_version(value: Any) -> str:
    """清洗版本 / 版本约束：去空白、去 ``v`` 前缀、归一比较符内空格。"""
    text = _as_text(value, MAX_VERSION)
    if not text:
        return ""
    match = _COMPARATOR_RE.match(text)
    if match:
        operator = match.group(1)
        operand = match.group(2).strip()
        if len(operand) >= 2 and operand[0] in "vV" and operand[1].isdigit():
            operand = operand[1:]
        return (operator + operand.strip())[:MAX_VERSION]
    if len(text) >= 2 and text[0] in "vV" and text[1].isdigit():
        return text[1:][:MAX_VERSION]
    return text[:MAX_VERSION]


def _at_least(value: Any) -> str:
    """把版本值包成「最低版本」约束（已带比较符则原样返回）。"""
    text = _clean_version(value)
    if not text:
        return ""
    if _COMPARATOR_PREFIX_RE.match(text):
        return text
    return (">=" + text)[:MAX_VERSION]


def _stem_to_name(stem: Any) -> str:
    """把 DLL / 目录文件名转成展示名：下划线转空格、去掉包裹括号。"""
    text = _as_text(stem, MAX_NAME * 2)
    if not text:
        return ""
    text = text.replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(" -.")
    if len(text) >= 2 and text[0] in "[(" and text[-1] in "])":
        text = text[1:-1].strip()
    return text[:MAX_NAME]


def _split_stem_version(stem: Any) -> Tuple[str, str]:
    """从 ``MyMod-1.2.3`` / ``MyMod [1.2.3]`` 这类文件名拆出名称与版本。"""
    text = _as_text(stem, MAX_NAME * 2)
    if not text:
        return "", ""
    bracket = _BRACKET_VERSION_RE.match(text)
    if bracket:
        return bracket.group("name").strip(), _clean_version(bracket.group("version"))
    trailing = _TRAILING_VERSION_RE.match(text)
    if trailing:
        return trailing.group("name").strip(), _clean_version(trailing.group("version"))
    return text, ""


def _thunderstore_identity_from_dir(root: str) -> Tuple[str, str]:
    """从 ``Author-Mod-1.2.3`` 目录名推断 Thunderstore 作者与 Mod 名。"""
    base = os.path.basename(os.path.normpath(os.path.abspath(root)))
    if not base:
        return "", ""
    name_part, _version = _split_stem_version(base)
    if "-" not in name_part:
        return "", ""
    author, mod_name = name_part.split("-", 1)
    author = author.strip()
    mod_name = mod_name.strip()
    if author and mod_name:
        return author[:MAX_AUTHOR], mod_name[:MAX_NAME]
    return "", ""


def _coerce_bool(value: Any, default: bool = True) -> bool:
    """宽松布尔转换（支持 ``"false"`` / ``"no"`` / ``0`` 等）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "y", "on", "required"}:
            return True
        if text in {"0", "false", "no", "n", "off", "optional"}:
            return False
    return default


def _warn(warnings: List[str], message: Any) -> None:
    """去重追加 warning（有上限，避免病态目录刷屏）。"""
    text = _as_text(message, MAX_WARNING_LEN)
    if not text or text in warnings:
        return
    if len(warnings) >= MAX_WARNINGS:
        if "警告过多，其余已省略" not in warnings:
            warnings.append("警告过多，其余已省略")
        return
    warnings.append(text)


def _key_map(payload: Mapping[str, Any]) -> Dict[str, str]:
    """构建大小写不敏感 key 映射：lower -> 原始 key。"""
    mapping: Dict[str, str] = {}
    for key in payload:
        if isinstance(key, str):
            mapping.setdefault(key.lower(), key)
    return mapping


def _get_ci(payload: Mapping[str, Any], keymap: Dict[str, str], *names: str) -> Any:
    """按大小写不敏感的候选 key 取值。"""
    for name in names:
        original = keymap.get(name.lower())
        if original is not None:
            return payload.get(original)
    return None


# ---------------------------------------------------------------------------
# 版本号解析 / 比较 / 约束
# ---------------------------------------------------------------------------


def _invalid_semver(raw: str) -> Dict[str, Any]:
    return {
        "raw": raw,
        "valid": False,
        "major": 0,
        "minor": 0,
        "patch": 0,
        "parts": [],
        "prerelease": "",
        "build": "",
    }


def parse_semver(value: Any) -> Dict[str, Any]:
    """宽松解析版本号，返回 JSON-safe dict（永不抛异常）。

    - 接受 ``"1"`` / ``"1.2"`` / ``"1.2.3"`` / ``"1.2.3.4"`` / ``"v1.2.3"`` /
      ``"1.2.3-beta.1"`` / ``"1.2.3+build.5"``；
    - ``parts`` 保存全部数字段（便于 4 段版本比较）；
    - 无法解析时 ``valid=False``，数字字段为 0、``parts`` 为空。
    """
    raw = _as_text(value, 100).strip()
    if not raw:
        return _invalid_semver("")
    candidate = raw
    if len(candidate) >= 2 and candidate[0] in "vV" and candidate[1].isdigit():
        candidate = candidate[1:]
    match = _SEMVER_RE.match(candidate)
    if not match:
        return _invalid_semver(raw)
    parts = [int(part) for part in match.group("core").split(".")]
    return {
        "raw": raw,
        "valid": True,
        "major": parts[0] if parts else 0,
        "minor": parts[1] if len(parts) > 1 else 0,
        "patch": parts[2] if len(parts) > 2 else 0,
        "parts": parts,
        "prerelease": match.group("pre") or "",
        "build": match.group("build") or "",
    }


def _compare_prerelease(left: str, right: str) -> int:
    """Semver 风格预发布段比较（宽松：大小写不敏感）。"""
    left_parts = [part for part in left.split(".") if part != ""]
    right_parts = [part for part in right.split(".") if part != ""]
    for index in range(max(len(left_parts), len(right_parts))):
        if index >= len(left_parts):
            return -1
        if index >= len(right_parts):
            return 1
        a = left_parts[index]
        b = right_parts[index]
        a_numeric = a.isdigit()
        b_numeric = b.isdigit()
        if a_numeric and b_numeric:
            if int(a) != int(b):
                return 1 if int(a) > int(b) else -1
        elif a_numeric != b_numeric:
            return -1 if a_numeric else 1
        else:
            a_lower = a.lower()
            b_lower = b.lower()
            if a_lower != b_lower:
                return 1 if a_lower > b_lower else -1
    return 0


def _compare_parsed(left: Mapping[str, Any], right: Mapping[str, Any]) -> int:
    left_parts = list(left.get("parts") or [])
    right_parts = list(right.get("parts") or [])
    length = max(len(left_parts), len(right_parts))
    for index in range(length):
        a = left_parts[index] if index < len(left_parts) else 0
        b = right_parts[index] if index < len(right_parts) else 0
        if a != b:
            return 1 if a > b else -1
    left_pre = str(left.get("prerelease") or "")
    right_pre = str(right.get("prerelease") or "")
    if left_pre == right_pre:
        return 0
    if not left_pre:
        return 1
    if not right_pre:
        return -1
    return _compare_prerelease(left_pre, right_pre)


def _natural_key(text: str) -> Tuple[Tuple[int, Any], ...]:
    """自然排序 key（数字段按数值比较），用于无法解析为 semver 的兜底比较。"""
    pieces = re.split(r"(\d+)", text.lower())
    key: List[Tuple[int, Any]] = []
    for piece in pieces:
        if not piece:
            continue
        if piece.isdigit():
            key.append((1, int(piece)))
        else:
            key.append((0, piece))
    return tuple(key)


def compare_versions(a: Any, b: Any) -> int:
    """宽松比较两个版本号，返回 ``-1 / 0 / 1``（永不抛异常）。

    - 两边都可解析：按数字段（缺失补 0）+ Semver 预发布规则比较；
    - 任一边无法解析：退化为大小写不敏感的自然字符串比较；
    - ``None`` / 空串视为空版本，彼此相等。
    """
    left = parse_semver(a)
    right = parse_semver(b)
    if left["valid"] and right["valid"]:
        return _compare_parsed(left, right)
    left_raw = _as_text(a, 100).strip()
    right_raw = _as_text(b, 100).strip()
    left_key = _natural_key(left_raw)
    right_key = _natural_key(right_raw)
    if left_key == right_key:
        return 0
    return 1 if left_key > right_key else -1


def _caret_upper(parsed: Mapping[str, Any]) -> str:
    """``^1.2.3`` 的上界（按 Semver caret 规则，宽松处理 0.x）。"""
    parts = list(parsed.get("parts") or [])
    major = parts[0] if parts else 0
    minor = parts[1] if len(parts) > 1 else 0
    patch = parts[2] if len(parts) > 2 else 0
    if major > 0:
        return f"{major + 1}.0.0"
    if minor > 0:
        return f"0.{minor + 1}.0"
    if len(parts) >= 3:
        return f"0.0.{patch + 1}"
    if len(parts) == 2:
        return f"0.{minor + 1}.0"
    return "1.0.0"


def _tilde_upper(parsed: Mapping[str, Any]) -> str:
    """``~1.2.3`` 的上界：>=1.2.3 且 <1.3.0；``~1`` -> <2.0.0。"""
    parts = list(parsed.get("parts") or [])
    major = parts[0] if parts else 0
    minor = parts[1] if len(parts) > 1 else 0
    if len(parts) >= 2:
        return f"{major}.{minor + 1}.0"
    return f"{major + 1}.0.0"


def _wildcard_match(version: str, prefix: str) -> Optional[bool]:
    """``1.2.*`` / ``1.*``（已剥离 ``*``）前缀匹配。"""
    parsed_version = parse_semver(version)
    parsed_prefix = parse_semver(prefix)
    if not parsed_version["valid"] or not parsed_prefix["valid"]:
        return None
    version_parts = list(parsed_version["parts"])
    prefix_parts = list(parsed_prefix["parts"])
    while len(version_parts) < len(prefix_parts):
        version_parts.append(0)
    for left, right in zip(version_parts, prefix_parts):
        if left != right:
            return False
    return True


def _evaluate_token(version: str, token: str) -> Optional[bool]:
    """计算单个约束 token；无法解析返回 None。"""
    text = token.strip()
    if not text:
        return True
    if text.lower() in {"*", "x", "any", "all"}:
        return True
    match = _COMPARATOR_RE.match(text)
    if match:
        operator = match.group(1)
        operand = match.group(2).strip()
        if not operand:
            return None
        parsed_operand = parse_semver(operand)
        if not parsed_operand["valid"]:
            return None
        comparison = compare_versions(version, operand)
        if operator == ">=":
            return comparison >= 0
        if operator == "<=":
            return comparison <= 0
        if operator == ">":
            return comparison > 0
        if operator == "<":
            return comparison < 0
        if operator == "=":
            return comparison == 0
        if operator == "^":
            if comparison < 0:
                return False
            return compare_versions(version, _caret_upper(parsed_operand)) < 0
        if operator == "~":
            if comparison < 0:
                return False
            return compare_versions(version, _tilde_upper(parsed_operand)) < 0
        return None
    if "*" in text or re.search(r"(?i)(?:^|\.)x(?:$|\.)", text):
        wildcard = _WILDCARD_SUFFIX_RE.match(text)
        if wildcard:
            return _wildcard_match(version, wildcard.group("prefix"))
        if text in {"*", "x", "X"}:
            return True
        return None
    parsed = parse_semver(text)
    if not parsed["valid"]:
        return None
    return compare_versions(version, text) == 0


def _evaluate_and_part(version: str, part: str) -> Optional[bool]:
    """计算 ``>=1.2 <2.0`` 这类 AND 片段。"""
    tokens = [token for token in _VERSION_TOKEN_SPLIT_RE.split(part) if token]
    if not tokens:
        return True
    result: Optional[bool] = True
    for token in tokens:
        token_result = _evaluate_token(version, token)
        if token_result is False:
            return False
        if token_result is None:
            result = None
    return result


def _evaluate_constraint(version: Any, spec: Any) -> Optional[bool]:
    """计算版本约束；返回 True / False，无法解析返回 None。

    空约束 / ``*`` 视为满足；``||`` 表示或，空格 / 逗号表示与。
    """
    spec_text = _as_text(spec, 200).strip()
    if not spec_text:
        return True
    if spec_text.lower() in {"*", "x", "any", "all"}:
        return True
    version_text = _as_text(version, 100).strip()
    if not version_text:
        return None
    if not parse_semver(version_text)["valid"]:
        return None
    or_parts = [part for part in _OR_SPLIT_RE.split(spec_text) if part.strip()]
    if not or_parts:
        return True
    results: List[Optional[bool]] = []
    for part in or_parts:
        results.append(_evaluate_and_part(version_text, part))
    if any(result is True for result in results):
        return True
    if any(result is None for result in results):
        return None
    return False


def _evaluate_minimum_constraint(version: Any, requirement: Any) -> Optional[bool]:
    """依赖 / 游戏版本用的宽松语义：裸版本按最低版本（``>=``）处理。"""
    requirement_text = _clean_version(requirement)
    if not requirement_text or requirement_text.lower() in {"*", "x", "any", "all"}:
        return True
    version_text = _as_text(version, 100).strip()
    if not version_text:
        return None
    if _COMPARATOR_PREFIX_RE.match(requirement_text):
        return _evaluate_constraint(version_text, requirement_text)
    if (
        "||" in requirement_text
        or "*" in requirement_text
        or " " in requirement_text
        or re.search(r"(?i)(?:^|\.)x(?:$|\.)", requirement_text)
    ):
        return _evaluate_constraint(version_text, requirement_text)
    if not parse_semver(version_text)["valid"] or not parse_semver(requirement_text)["valid"]:
        return None
    return compare_versions(version_text, requirement_text) >= 0


def version_satisfies(version: Any, spec: Any) -> bool:
    """判断 ``version`` 是否满足版本约束 ``spec``（无法解析时返回 False）。

    约束语法（大小写不敏感）::

        "" / "*" / "any"                 任意版本
        "1.2.3" / "=1.2.3"               精确等于
        ">=1.2" ">1.2" "<=1.2" "<1.2"    比较
        "^1.2.3"                         >=1.2.3 <2.0.0（0.x 按 Semver caret）
        "~1.2.3"                         >=1.2.3 <1.3.0
        "1.2.*" / "1.2.x"                前缀匹配
        ">=1.0 <2.0" / ">=1.0,<2.0"      与
        "<1.0 || >=1.4"                  或

    注意：``check_game_compatibility`` / ``validate_dependencies`` 对**裸版本**
    采用「最低版本」语义；本函数是严格谓词，裸版本表示精确相等。
    """
    return _evaluate_constraint(version, spec) is True


# ---------------------------------------------------------------------------
# 依赖归一化
# ---------------------------------------------------------------------------


_ID_KEYS = (
    "UniqueID",
    "unique_id",
    "uniqueId",
    "uniqueid",
    "id",
    "ID",
    "Id",
    "mod_id",
    "modId",
    "modID",
    "package",
    "package_id",
    "identifier",
    "name",
    "Name",
    "mod_name",
    "ModName",
)
_VERSION_KEYS = (
    "MinimumVersion",
    "minimum_version",
    "min_version",
    "minVersion",
    "version",
    "Version",
    "required_version",
    "requiredVersion",
    "constraint",
    "version_constraint",
)
_REQUIRED_KEYS = ("IsRequired", "is_required", "isRequired", "required", "Required")
_OPTIONAL_KEYS = ("IsOptional", "is_optional", "optional", "Optional")


def _normalize_dependency_mapping(value: Mapping[str, Any]) -> Dict[str, Any]:
    keymap = _key_map(value)
    dep_id = ""
    for key in _ID_KEYS:
        candidate = _get_ci(value, keymap, key)
        dep_id = _as_text(candidate, MAX_DEPENDENCY_ID)
        if dep_id:
            break
    dep_version = ""
    for key in _VERSION_KEYS:
        candidate = _get_ci(value, keymap, key)
        candidate_text = _clean_version(candidate)
        if candidate_text:
            dep_version = candidate_text
            break
    required = True
    required_found = False
    for key in _REQUIRED_KEYS:
        candidate = _get_ci(value, keymap, key)
        if candidate is not None:
            required = _coerce_bool(candidate, True)
            required_found = True
            break
    if not required_found:
        for key in _OPTIONAL_KEYS:
            candidate = _get_ci(value, keymap, key)
            if candidate is not None:
                required = not _coerce_bool(candidate, False)
                break
    return {"id": dep_id, "version": dep_version, "required": required}


def _split_thunderstore_dependency(text: str) -> Optional[Tuple[str, str]]:
    """拆 ``Author-Mod-1.0.0``（允许 Mod 名内含 ``-`` 与预发布版本）。"""
    parts = text.split("-")
    if len(parts) < 3:
        return None
    for index in range(2, len(parts)):
        candidate_version = "-".join(parts[index:])
        if parse_semver(candidate_version)["valid"]:
            candidate_id = "-".join(parts[:index])
            if candidate_id:
                return candidate_id, candidate_version
    return None


def _normalize_dependency_text(value: str) -> Dict[str, Any]:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text:
        return {"id": "", "version": "", "required": True}
    if _COMPARATOR_PREFIX_RE.match(text):
        return {"id": "", "version": _clean_version(text), "required": True}
    if "@" in text and " " not in text:
        left, right = text.split("@", 1)
        return {
            "id": _as_text(left, MAX_DEPENDENCY_ID),
            "version": _clean_version(right),
            "required": True,
        }
    tokens = text.split()
    if len(tokens) >= 2:
        return {
            "id": _as_text(tokens[0], MAX_DEPENDENCY_ID),
            "version": _clean_version(" ".join(tokens[1:])),
            "required": True,
        }
    split = _split_thunderstore_dependency(text)
    if split is not None:
        return {
            "id": _as_text(split[0], MAX_DEPENDENCY_ID),
            "version": _clean_version(split[1]),
            "required": True,
        }
    return {"id": _as_text(text, MAX_DEPENDENCY_ID), "version": "", "required": True}


def normalize_dependency(value: Any) -> Dict[str, Any]:
    """把依赖条目统一成 ``{"id": str, "version": str, "required": bool}``。

    支持：Thunderstore 字符串 ``Author-Mod-1.0.0``；``id@version`` / ``id version``
    写法；SMAPI 依赖 dict（``UniqueID`` / ``MinimumVersion`` / ``IsRequired``）；
    已归一化的 dict。无法解析时返回空 id（不抛异常）。
    """
    if isinstance(value, Mapping):
        return _normalize_dependency_mapping(value)
    if value is None:
        return {"id": "", "version": "", "required": True}
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return {"id": "", "version": "", "required": True}
    if isinstance(value, str):
        return _normalize_dependency_text(value)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return {
            "id": _as_text(value[0], MAX_DEPENDENCY_ID),
            "version": _clean_version(value[1]),
            "required": True,
        }
    return {"id": "", "version": "", "required": True}


def _merge_dependency(target: List[Dict[str, Any]], dependency: Dict[str, Any]) -> None:
    """按不区分大小写的 id 合并依赖（required 取或、version 取首个非空）。"""
    dep_id = dependency.get("id") or ""
    if not dep_id:
        return
    lower = dep_id.lower()
    for existing in target:
        if existing["id"].lower() == lower:
            existing["required"] = bool(existing["required"]) or bool(
                dependency.get("required", True)
            )
            if not existing["version"] and dependency.get("version"):
                existing["version"] = dependency["version"]
            return
    target.append(
        {
            "id": dep_id,
            "version": dependency.get("version") or "",
            "required": bool(dependency.get("required", True)),
        }
    )


def _normalize_dependency_list(
    raw: Any,
    warnings: List[str],
    label: str,
) -> List[Dict[str, Any]]:
    """把 manifest 中的依赖列表归一化、去重并过滤空 id。"""
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        items: List[Any] = [raw]
    elif isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        _warn(warnings, f"{label} 不是依赖列表，已忽略")
        return []
    dependencies: List[Dict[str, Any]] = []
    for item in items[:MAX_DEPENDENCIES]:
        if not isinstance(item, (str, Mapping)):
            _warn(warnings, f"{label} 中存在格式非法的依赖项，已忽略")
            continue
        dependency = normalize_dependency(item)
        if not dependency["id"]:
            _warn(warnings, f"{label} 中存在缺少 id 的依赖项，已忽略")
            continue
        _merge_dependency(dependencies, dependency)
    if len(items) > MAX_DEPENDENCIES:
        _warn(warnings, f"{label} 依赖过多，仅保留前 {MAX_DEPENDENCIES} 个")
    return dependencies


# ---------------------------------------------------------------------------
# 文件扫描 / 只读 JSON 读取
# ---------------------------------------------------------------------------


def _join_rel(root: str, rel: str) -> str:
    return os.path.join(root, *rel.split("/"))


def _scan_source(root: str) -> Tuple[List[str], bool]:
    """只读扫描源目录，返回排好序的相对路径（POSIX 分隔符）与是否被截断。"""
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        relative_dir = os.path.relpath(dirpath, root)
        depth = 0 if relative_dir in (".", "") else relative_dir.count(os.sep) + 1
        if depth >= MAX_SCAN_DEPTH:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not name.startswith(".") and name.lower() not in _PRUNED_DIRS
            )
        filenames.sort()
        for filename in filenames:
            rel = filename if relative_dir in (".", "") else os.path.join(relative_dir, filename)
            files.append(rel.replace(os.sep, "/"))
            if len(files) >= MAX_SCAN_FILES:
                return files, True
    return files, False


def _read_text_limited(path: str, limit: int) -> Tuple[Optional[str], Optional[str]]:
    """只读文本文件，返回 ``(text, warning_or_None)``。"""
    try:
        if not os.path.isfile(path):
            return None, "不是普通文件"
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        return None, f"读取失败（{exc.__class__.__name__}）"
    if len(data) > limit:
        return None, f"文件超过大小上限（{limit} 字节）"
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), "包含非 UTF-8 字节，已尽力解码"


def _loads_json_payload(text: str) -> Tuple[Optional[Any], Optional[str], bool]:
    """解析 JSON；失败时尽力修复（去注释 / 去尾逗号 / 截取对象）。

    返回 ``(payload, error, repaired)``。
    """
    first_error_name = ""
    try:
        return json.loads(text), None, False
    except (json.JSONDecodeError, ValueError) as first_error:
        first_error_name = first_error.__class__.__name__
    repaired_text = _COMMENT_BLOCK_RE.sub("", text)
    repaired_text = _COMMENT_LINE_RE.sub("", repaired_text)
    repaired_text = _TRAILING_COMMA_RE.sub(r"\1", repaired_text)
    try:
        return json.loads(repaired_text), None, True
    except (json.JSONDecodeError, ValueError):
        pass
    start = repaired_text.find("{")
    end = repaired_text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(repaired_text[start : end + 1]), None, True
        except (json.JSONDecodeError, ValueError):
            pass
    return None, f"JSON 解析失败（{first_error_name or 'ValueError'}）", False


def _read_json_document(path: str, rel: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """读取并解析 JSON 对象；返回 ``(payload, warnings)``。"""
    warnings: List[str] = []
    text, read_warning = _read_text_limited(path, MAX_JSON_BYTES)
    if read_warning:
        warnings.append(f"{rel} {read_warning}")
    if text is None:
        return None, warnings
    payload, parse_error, repaired = _loads_json_payload(text)
    if parse_error:
        warnings.append(f"{rel} {parse_error}")
        return None, warnings
    if not isinstance(payload, Mapping):
        warnings.append(f"{rel} 不是 JSON 对象，已忽略")
        return None, warnings
    if repaired:
        warnings.append(f"{rel} JSON 格式不规范，已按宽松模式修复后读取")
    return dict(payload), warnings


def _is_under_mods_dir(rel: str) -> bool:
    parts = rel.lower().split("/")
    return "mods" in parts[:-1]


def _json_candidates(files: List[str]) -> List[str]:
    """给 JSON 候选文件排序：manifest.json > 常见元数据名 > Mods/*.json > 其它。"""
    scored: List[Tuple[int, int, str, str]] = []
    for rel in files:
        base = os.path.basename(rel).lower()
        if not base.endswith(".json"):
            continue
        depth = rel.count("/")
        if base == MANIFEST_BASENAME:
            rank = 0
        elif base in _AUX_MANIFEST_BASENAMES:
            rank = 1
        elif _is_under_mods_dir(rel):
            rank = 2
        elif base in _JSON_EXCLUDED_BASENAMES or depth > 2:
            continue
        else:
            rank = 3
        scored.append((rank, depth, rel.lower(), rel))
    scored.sort()
    return [entry[3] for entry in scored]


def _is_regular_file(path: str) -> bool:
    """文件存在且是普通文件（lstat 判定，符号链接返回 False）。"""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


def _select_readme(root: str, files: List[str]) -> Optional[str]:
    """选择最浅层、最标准的 README。

    只考虑 ``lstat`` 确认的普通文件：符号链接 / 目录 / 设备等一律跳过，避免
    README 指向 Mod 目录之外的文件被读取。
    """
    best: Optional[Tuple[Tuple[int, int, str], str]] = None
    for rel in files:
        base = os.path.basename(rel).lower()
        if base not in _README_BASENAMES:
            continue
        if not _is_regular_file(_join_rel(root, rel)):
            continue
        rank = 0 if base in ("readme.md", "readme.txt") else 1
        key = (rel.count("/"), rank, rel.lower())
        if best is None or key < best[0]:
            best = (key, rel)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# manifest 解析
# ---------------------------------------------------------------------------


def _classify_json_payload(payload: Mapping[str, Any]) -> Optional[str]:
    """识别 JSON 属于 SMAPI / Thunderstore / None（无法识别）。"""
    keymap = _key_map(payload)
    if "version_number" in keymap:
        return LOADER_THUNDERSTORE
    if any(
        key in keymap
        for key in ("uniqueid", "entrydll", "contentpackfor", "minimumapiversion")
    ):
        return LOADER_SMAPI
    return None


def _looks_generic_metadata(payload: Mapping[str, Any]) -> bool:
    keymap = _key_map(payload)
    name_keys = {"name", "mod_name", "modname", "title", "display_name", "displayname", "mod"}
    return bool(name_keys & set(keymap))


def _manifest_game_version(payload: Mapping[str, Any], keymap: Dict[str, str]) -> str:
    """从 manifest 读取游戏版本要求（``MinimumGameVersion`` 归一为 ``>=``）。"""
    for key in (
        "MinimumGameVersion",
        "minimum_game_version",
        "min_game_version",
        "required_game_version",
    ):
        value = _clean_version(_get_ci(payload, keymap, key))
        if value:
            return _at_least(value)
    for key in (
        "GameVersion",
        "game_version",
        "gameVersion",
        "TargetGameVersion",
        "target_game_version",
    ):
        value = _clean_version(_get_ci(payload, keymap, key))
        if value:
            return value
    return ""


def _parse_smapi_manifest(
    payload: Mapping[str, Any], warnings: List[str]
) -> Dict[str, Any]:
    keymap = _key_map(payload)
    name = _as_text(_get_ci(payload, keymap, "Name", "ModName"), MAX_NAME)
    version = _clean_version(_get_ci(payload, keymap, "Version", "ModVersion"))
    author = _join_text_list(_get_ci(payload, keymap, "Author", "Authors"), MAX_AUTHOR)
    description = _as_text(
        _get_ci(payload, keymap, "Description", "Summary"), MAX_DESCRIPTION
    )
    unique_id = _as_text(
        _get_ci(payload, keymap, "UniqueID", "UniqueId", "UniqueIDString"),
        MAX_UNIQUE_ID,
    )
    if not name:
        _warn(warnings, "SMAPI manifest 缺少 Name 字段")
    if not version:
        _warn(warnings, "SMAPI manifest 缺少 Version 字段")
    if not unique_id:
        _warn(warnings, "SMAPI manifest 缺少 UniqueID 字段")

    dependencies = _normalize_dependency_list(
        _get_ci(payload, keymap, "Dependencies"), warnings, "SMAPI Dependencies"
    )
    content_pack_for = _get_ci(payload, keymap, "ContentPackFor")
    kind = ""
    if content_pack_for is not None:
        content_dependency = normalize_dependency(content_pack_for)
        if content_dependency["id"]:
            content_dependency["required"] = True
            _merge_dependency(dependencies, content_dependency)
            kind = KIND_CONTENT_PACK
        else:
            _warn(warnings, "SMAPI manifest 的 ContentPackFor 缺少 UniqueID")
    if not kind and _get_ci(payload, keymap, "EntryDll") is not None:
        kind = KIND_CODE_MOD
    return {
        "name": name,
        "version": version,
        "author": author,
        "description": description,
        "kind": kind,
        "loader": LOADER_SMAPI,
        "unique_id": unique_id,
        "dependencies": dependencies,
        "game_version": _manifest_game_version(payload, keymap),
        "confidence": CONFIDENCE_SMAPI,
    }


def _parse_thunderstore_manifest(
    payload: Mapping[str, Any], warnings: List[str]
) -> Dict[str, Any]:
    keymap = _key_map(payload)
    name = _as_text(_get_ci(payload, keymap, "name", "Name", "mod_name"), MAX_NAME)
    version = _clean_version(
        _get_ci(payload, keymap, "version_number", "Version", "version")
    )
    author = _as_text(
        _get_ci(payload, keymap, "author", "Author", "creator", "author_name"),
        MAX_AUTHOR,
    )
    description = _as_text(
        _get_ci(payload, keymap, "description", "Description"), MAX_DESCRIPTION
    )
    unique_id = _as_text(
        _get_ci(payload, keymap, "unique_id", "UniqueID", "full_name", "package_name", "id"),
        MAX_UNIQUE_ID,
    )
    if not name:
        _warn(warnings, "Thunderstore manifest 缺少 name 字段")
    if not version:
        _warn(warnings, "Thunderstore manifest 缺少 version_number 字段")
    dependencies = _normalize_dependency_list(
        _get_ci(payload, keymap, "dependencies", "Dependencies"),
        warnings,
        "Thunderstore dependencies",
    )
    return {
        "name": name,
        "version": version,
        "author": author,
        "description": description,
        "kind": "",
        "loader": LOADER_THUNDERSTORE,
        "unique_id": unique_id,
        "dependencies": dependencies,
        "game_version": _manifest_game_version(payload, keymap),
        "confidence": CONFIDENCE_THUNDERSTORE,
    }


def _parse_generic_manifest(
    payload: Mapping[str, Any], warnings: List[str]
) -> Dict[str, Any]:
    keymap = _key_map(payload)
    name = _as_text(
        _get_ci(payload, keymap, "name", "Name", "mod_name", "ModName", "title", "Title"),
        MAX_NAME,
    )
    version = _clean_version(
        _get_ci(
            payload,
            keymap,
            "version",
            "Version",
            "version_number",
            "mod_version",
        )
    )
    author = _join_text_list(
        _get_ci(payload, keymap, "author", "Author", "authors", "creator", "created_by"),
        MAX_AUTHOR,
    )
    description = _as_text(
        _get_ci(payload, keymap, "description", "Description", "desc", "summary", "about"),
        MAX_DESCRIPTION,
    )
    unique_id = _as_text(
        _get_ci(
            payload,
            keymap,
            "unique_id",
            "UniqueID",
            "id",
            "guid",
            "mod_id",
            "identifier",
            "package_name",
        ),
        MAX_UNIQUE_ID,
    )
    dependencies = _normalize_dependency_list(
        _get_ci(
            payload,
            keymap,
            "dependencies",
            "Dependencies",
            "requires",
            "required_dependencies",
            "requiredDependencies",
        ),
        warnings,
        "dependencies",
    )
    optional_dependencies = _normalize_dependency_list(
        _get_ci(
            payload,
            keymap,
            "optional_dependencies",
            "optionalDependencies",
            "optional",
        ),
        warnings,
        "optional dependencies",
    )
    for dependency in optional_dependencies:
        dependency["required"] = False
        _merge_dependency(dependencies, dependency)
    return {
        "name": name,
        "version": version,
        "author": author,
        "description": description,
        "kind": "",
        "loader": LOADER_GENERIC,
        "unique_id": unique_id,
        "dependencies": dependencies,
        "game_version": _manifest_game_version(payload, keymap),
        "confidence": CONFIDENCE_JSON,
    }


# ---------------------------------------------------------------------------
# 结构 / README / 文件名回退
# ---------------------------------------------------------------------------


def _detect_structure(root: str, files: List[str]) -> Dict[str, Any]:
    """识别 BepInEx / MelonLoader / ReShade 目录结构线索。"""
    normalized = [rel.replace("\\", "/").lower() for rel in files]
    absolute_parts = [
        part
        for part in os.path.realpath(root).replace("\\", "/").lower().split("/")
        if part
    ]
    dlls = [files[index] for index, rel in enumerate(normalized) if rel.endswith(".dll")]
    fx_files = [
        files[index]
        for index, rel in enumerate(normalized)
        if rel.endswith((".fx", ".fxh"))
    ]
    ini_files = [files[index] for index, rel in enumerate(normalized) if rel.endswith(".ini")]

    bepinex = "bepinex" in absolute_parts
    melonloader = "melonloader" in absolute_parts
    reshade_path = any("reshade" in part for part in absolute_parts)
    for rel in normalized:
        parts = rel.split("/")
        if not bepinex and parts and parts[0] == "bepinex":
            bepinex = True
        if not bepinex and len(parts) >= 2 and parts[0] == "plugins":
            bepinex = True
        if not melonloader and parts and parts[0] == "mods" and rel.endswith(".dll"):
            melonloader = True
    if dlls and absolute_parts and absolute_parts[-1] == "mods":
        melonloader = True
    return {
        "dlls": dlls,
        "fx": fx_files,
        "inis": ini_files,
        "bepinex": bepinex,
        "melonloader": melonloader,
        "reshade_path": reshade_path,
    }


def _pick_shallowest(paths: List[str]) -> str:
    return min(paths, key=lambda rel: (rel.count("/"), rel.lower()))


def _structure_metadata(
    root: str,
    files: List[str],
    structure: Mapping[str, Any],
    warnings: List[str],
) -> Dict[str, Any]:
    """按目录结构推断元数据（DLL 文件名 / ReShade 文件）。"""
    result: Dict[str, Any] = {
        "name": "",
        "version": "",
        "author": "",
        "description": "",
        "game_version": "",
        "confidence": CONFIDENCE_NONE,
    }
    dlls: List[str] = list(structure.get("dlls") or [])
    fx_files: List[str] = list(structure.get("fx") or [])
    ini_files: List[str] = list(structure.get("inis") or [])

    if fx_files:
        rel = _pick_shallowest(fx_files)
        stem = os.path.splitext(os.path.basename(rel))[0]
        name, version = _split_stem_version(stem)
        result["name"] = _stem_to_name(name)
        result["version"] = version
        result["confidence"] = CONFIDENCE_RESHADE_SHADER
        return result

    if dlls:
        preferred: List[str] = []
        if structure.get("bepinex"):
            preferred = [
                rel
                for rel in dlls
                if "bepinex/plugins" in rel.lower() or rel.lower().startswith("plugins/")
            ]
        elif structure.get("melonloader"):
            preferred = [rel for rel in dlls if rel.lower().startswith("mods/")]
        pool = preferred or dlls
        rel = _pick_shallowest(pool)
        stem = os.path.splitext(os.path.basename(rel))[0]
        name, version = _split_stem_version(stem)
        result["name"] = _stem_to_name(name)
        result["version"] = version
        if structure.get("melonloader"):
            result["confidence"] = CONFIDENCE_MELONLOADER
        elif structure.get("bepinex"):
            result["confidence"] = CONFIDENCE_BEPINEX
        else:
            result["confidence"] = CONFIDENCE_GENERIC_DLL
        return result

    if ini_files:
        rel = _pick_shallowest(ini_files)
        stem = os.path.splitext(os.path.basename(rel))[0]
        name, version = _split_stem_version(stem)
        result["name"] = _stem_to_name(name)
        result["version"] = version
        text, read_warning = _read_text_limited(_join_rel(root, rel), MAX_INI_BYTES)
        if read_warning:
            _warn(warnings, f"{rel} {read_warning}")
        if text:
            fields = _extract_labeled_fields(text)
            for key in ("author", "description", "version", "game_version"):
                if not result[key] and fields.get(key):
                    result[key] = fields[key]
        result["confidence"] = CONFIDENCE_RESHADE_PRESET
    return result


def _strip_markup(line: str) -> str:
    """去掉 Markdown / ini 注释前缀等噪声，便于识别标题与 ``Key: value``。"""
    text = line.strip()
    if not text:
        return ""
    while text and text[0] in _MARKUP_STRIP:
        text = text[1:]
    return text.rstrip("*`~_ \t").strip()


def _extract_labeled_fields(text: str) -> Dict[str, str]:
    """从 README / ini 注释中提取 Author / Version / Description / Game version。"""
    fields: Dict[str, str] = {}
    if not isinstance(text, str):
        return fields
    for raw_line in text.splitlines()[:400]:
        line = _strip_markup(raw_line)
        if not line:
            continue
        match = _LABEL_LINE_RE.match(line)
        if not match:
            continue
        label = re.sub(r"\s+", " ", match.group("label").strip().lower().replace("_", " "))
        field = _LABEL_FIELD_MAP.get(label)
        if field is None:
            continue
        value = _clean_field_text(
            match.group("value"),
            MAX_DESCRIPTION if field == "description" else MAX_NAME,
        )
        if not value:
            continue
        if field == "author" and ("http://" in value or "https://" in value):
            continue
        if field == "version":
            value = _clean_version(value)
        elif field == "game_version":
            value = _clean_version(value)
            if label in _MIN_GAME_LABELS and value:
                value = _at_least(value)
        if value and not fields.get(field):
            fields[field] = value
    return fields


def _looks_like_title(line: str) -> bool:
    """判断 README 里的普通一行是否像标题（避免把说明文字当名称）。"""
    text = line.strip()
    if not text or len(text) > 120 or text.endswith("."):
        return False
    if text.lower() in _README_BASENAMES:
        return False
    if len(text) >= 2 and text[0] in "[!|<{":
        return False
    if "http://" in text or "https://" in text:
        return False
    # 带版本号的单行（"Cool Mod v1.2.3"）几乎一定是标题
    _name, version = _split_stem_version(text)
    if version:
        return True
    # 中文标题
    if re.search(r"[\u4e00-\u9fff]", text) and len(text) <= 60:
        return True
    words = text.split()
    if not 1 <= len(words) <= 8:
        return False
    for word in words:
        stripped = word.lstrip("([{")
        if not stripped:
            continue
        if not (stripped[0].isupper() or stripped[0].isdigit()):
            return False
    return True


def _extract_title(text: str) -> Tuple[str, str]:
    """从 README 开头提取标题（优先 Markdown 标题），返回 ``(name, version)``。"""
    if not isinstance(text, str):
        return "", ""
    heading = ""
    plain = ""
    for raw_line in text.splitlines()[:80]:
        line = _strip_markup(raw_line)
        if not line:
            continue
        if _LABEL_LINE_RE.match(line):
            continue
        if line[0] in "[!|<{":
            continue
        if "http://" in line or "https://" in line:
            continue
        if raw_line.strip().startswith("#"):
            heading = line
            break
        if not plain and _looks_like_title(line):
            plain = line
    candidate = heading or plain
    if not candidate:
        return "", ""
    lower = candidate.lower()
    if lower in _README_BASENAMES or (lower.startswith("readme") and len(candidate) <= 20):
        return "", ""
    name, version = _split_stem_version(candidate)
    name = _stem_to_name(name)
    if not name:
        return "", ""
    return name, _clean_version(version)


def _first_paragraph(text: str, title: str = "") -> str:
    """取 README 第一段可读描述（跳过标题、徽章、链接行）。"""
    if not isinstance(text, str):
        return ""
    for block in re.split(r"\r?\n\s*\r?\n", text):
        lines = [_strip_markup(line) for line in block.splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            continue
        if title and lines[0].lower() == title.lower():
            lines = lines[1:]
        if not lines:
            continue
        joined = _clean_field_text(" ".join(lines), MAX_DESCRIPTION)
        if len(joined) < 20:
            continue
        lower = joined.lower()
        if "http://" in lower or "https://" in lower or "shields.io" in lower:
            continue
        if "badge" in lower or joined[0] in "{<|":
            continue
        return joined
    return ""


def _extract_readme_metadata(text: str) -> Dict[str, str]:
    """从 README 文本提取元数据（尽力而为，字段可能缺失）。"""
    fields = _extract_labeled_fields(text)
    title, title_version = _extract_title(text)
    if title and not fields.get("name"):
        fields["name"] = title
    if title_version and not fields.get("version"):
        fields["version"] = title_version
    if not fields.get("description"):
        description = _first_paragraph(text, title)
        if description:
            fields["description"] = description
    return {key: value for key, value in fields.items() if value}


def _readme_metadata(root: str, files: List[str], warnings: List[str]) -> Dict[str, Any]:
    """读取 README 并转换为半结构化元数据。

    扫描时用 ``lstat`` 判断：符号链接即使名字像 README 也跳过（记录 warning），
    绝不跟随链接读取 Mod 目录之外的文件；选中的 README 读取前再确认一次。
    """
    for candidate in files:
        if os.path.basename(candidate).lower() not in _README_BASENAMES:
            continue
        try:
            candidate_info = os.lstat(_join_rel(root, candidate))
        except OSError:
            continue
        if stat.S_ISLNK(candidate_info.st_mode):
            _warn(warnings, f"{candidate} 是符号链接，已跳过")

    rel = _select_readme(root, files)
    if not rel:
        return {}
    readme_path = _join_rel(root, rel)
    try:
        info = os.lstat(readme_path)
    except OSError as exc:
        _warn(warnings, f"{rel} 读取失败（{exc.__class__.__name__}）")
        return {}
    if stat.S_ISLNK(info.st_mode):
        _warn(warnings, f"{rel} 是符号链接，已跳过")
        return {}
    if not stat.S_ISREG(info.st_mode):
        _warn(warnings, f"{rel} 不是普通文件，已跳过")
        return {}
    text, read_warning = _read_text_limited(readme_path, MAX_README_BYTES)
    if read_warning:
        _warn(warnings, f"{rel} {read_warning}")
    if not text:
        return {}
    fields = _extract_readme_metadata(text)
    if not fields:
        return {}
    result: Dict[str, Any] = {
        "name": "",
        "version": "",
        "author": "",
        "description": "",
        "game_version": "",
    }
    for key in result:
        if fields.get(key):
            result[key] = fields[key]
    result["confidence"] = CONFIDENCE_README
    return result


def _dirname_metadata(root: str) -> Dict[str, Any]:
    """从源目录名推断名称 / 版本 /（``[作者]`` 形式）作者。"""
    base = os.path.basename(os.path.normpath(os.path.abspath(root)))
    if not base:
        return {}
    author = ""
    body = base
    bracket = _BRACKET_AUTHOR_RE.match(base)
    if bracket:
        author = _clean_field_text(bracket.group("author"), MAX_AUTHOR)
        body = bracket.group("rest").strip()
    name, version = _split_stem_version(body)
    name = _stem_to_name(name)
    if not name:
        return {}
    return {
        "name": name,
        "version": _clean_version(version),
        "author": author,
        "confidence": CONFIDENCE_FILENAME,
    }


def _infer_kind(files: List[str]) -> str:
    """按文件类型 / content 标记推断 Mod 类型（不含 ReShade ini 启发式）。"""
    normalized = [rel.replace("\\", "/").lower() for rel in files]
    if any(rel.endswith(".dll") for rel in normalized):
        return KIND_CODE_MOD
    if any(rel.endswith((".fx", ".fxh")) for rel in normalized):
        return KIND_SHADER
    for rel in normalized:
        base = rel.rsplit("/", 1)[-1]
        if base in _CONTENT_FILENAMES:
            return KIND_CONTENT_PACK
        if rel.startswith(("i18n/", "assets/")) or "/i18n/" in rel or "/assets/" in rel:
            return KIND_CONTENT_PACK
    return ""


def _resolve_loader(primary_format: Optional[str], structure: Mapping[str, Any]) -> str:
    """综合 manifest 类型与目录结构确定加载器。"""
    if primary_format == LOADER_SMAPI:
        return LOADER_SMAPI
    if structure.get("fx"):
        return LOADER_RESHADE
    if structure.get("reshade_path") and primary_format is None:
        return LOADER_RESHADE
    if structure.get("melonloader"):
        return LOADER_MELONLOADER
    if structure.get("bepinex"):
        return LOADER_BEPINEX
    if primary_format == LOADER_THUNDERSTORE:
        return LOADER_THUNDERSTORE
    if primary_format == LOADER_GENERIC:
        return LOADER_GENERIC
    if structure.get("inis") and not structure.get("dlls"):
        return LOADER_RESHADE
    return LOADER_GENERIC


def _resolve_kind(
    current: str,
    primary_format: Optional[str],
    structure: Mapping[str, Any],
    files: List[str],
) -> str:
    """确定最终 Mod 类型。"""
    if current and current != KIND_UNKNOWN:
        return current
    if structure.get("fx"):
        return KIND_SHADER
    if structure.get("dlls"):
        return KIND_CODE_MOD
    if primary_format is None and structure.get("inis"):
        return KIND_PRESET
    inferred = _infer_kind(files)
    return inferred or KIND_UNKNOWN


# ---------------------------------------------------------------------------
# read_metadata
# ---------------------------------------------------------------------------


def _empty_metadata(source: str) -> Dict[str, Any]:
    return {
        "name": "",
        "version": "",
        "author": "",
        "description": "",
        "kind": KIND_UNKNOWN,
        "loader": LOADER_GENERIC,
        "unique_id": "",
        "dependencies": [],
        "game_version": "",
        "source": source,
        "confidence": CONFIDENCE_NONE,
        "warnings": [],
    }


_SCALAR_FALLBACK_KEYS = ("name", "version", "author", "description", "game_version")


def _fill_missing(result: Dict[str, Any], candidate: Any) -> List[str]:
    """用回退元数据填补空字段（不覆盖已有值），返回被填补的字段名。"""
    if not isinstance(candidate, Mapping):
        return []
    filled: List[str] = []
    for key in _SCALAR_FALLBACK_KEYS:
        if result.get(key):
            continue
        value = _as_text(candidate.get(key), MAX_DESCRIPTION if key == "description" else MAX_NAME)
        if value:
            result[key] = value
            filled.append(key)
    return filled


def _finish_metadata(
    result: Dict[str, Any],
    warnings: List[str],
    confidence: float,
) -> Dict[str, Any]:
    """收尾：unique_id 兜底、依赖清洗、warning/confidence 归一，保证 JSON-safe。"""
    if not result["unique_id"] and result["name"]:
        if result["loader"] == LOADER_THUNDERSTORE and result["author"]:
            result["unique_id"] = (
                f"{result['author']}-{result['name']}"
            )[:MAX_UNIQUE_ID]
        else:
            result["unique_id"] = result["name"][:MAX_UNIQUE_ID]
    if not result["kind"]:
        result["kind"] = KIND_UNKNOWN
    dependencies: List[Dict[str, Any]] = []
    for dependency in result.get("dependencies") or []:
        if not isinstance(dependency, Mapping):
            continue
        dep_id = _as_text(dependency.get("id"), MAX_DEPENDENCY_ID)
        if not dep_id:
            continue
        dependencies.append(
            {
                "id": dep_id,
                "version": _clean_version(dependency.get("version")),
                "required": bool(dependency.get("required", True)),
            }
        )
        if len(dependencies) >= MAX_DEPENDENCIES:
            break
    result["dependencies"] = dependencies
    for key in ("name", "version", "author", "description", "unique_id", "game_version"):
        result[key] = _as_text(
            result.get(key),
            MAX_DESCRIPTION if key == "description" else MAX_NAME,
        )
    result["kind"] = _as_text(result.get("kind"), 40) or KIND_UNKNOWN
    result["loader"] = _as_text(result.get("loader"), 40) or LOADER_GENERIC
    result["source"] = _as_text(result.get("source"), MAX_SOURCE)
    result["warnings"] = [_as_text(warning, MAX_WARNING_LEN) for warning in warnings if warning]
    result["confidence"] = round(
        max(0.0, min(1.0, float(confidence if isinstance(confidence, (int, float)) else 0.0))),
        2,
    )
    return result


def read_metadata(source_dir: Any) -> Dict[str, Any]:
    """读取一个 Mod 源目录的元数据（只读、宽松、永不抛异常）。

    识别顺序：manifest.json / 常见 JSON → 加载器目录结构（BepInEx / MelonLoader /
    ReShade）→ README → 目录名。JSON 损坏时记录 warning 后继续回退；不解析 DLL
    二进制内容，只使用文件名。
    """
    warnings: List[str] = []
    source_text = _source_to_text(source_dir)
    result = _empty_metadata(source_text)
    if not source_text:
        _warn(warnings, "source_dir 为空或类型非法")
        return _finish_metadata(result, warnings, CONFIDENCE_NONE)

    path = source_text
    if not os.path.exists(path):
        _warn(warnings, f"源目录不存在: {path}")
        return _finish_metadata(result, warnings, CONFIDENCE_NONE)

    if os.path.isfile(path):
        _warn(warnings, "源路径是文件而不是目录，已按文件名推断")
        stem = os.path.splitext(os.path.basename(path))[0]
        name, version = _split_stem_version(stem)
        result["name"] = _stem_to_name(name)
        result["version"] = version
        extension = os.path.splitext(path)[1].lower()
        if extension == ".dll":
            result["kind"] = KIND_CODE_MOD
        elif extension in (".fx", ".fxh"):
            result["kind"] = KIND_SHADER
            result["loader"] = LOADER_RESHADE
        elif extension == ".ini":
            result["kind"] = KIND_PRESET
            result["loader"] = LOADER_RESHADE
        confidence = CONFIDENCE_FILENAME - 0.05
        if not result["name"]:
            _warn(warnings, "无法确定 Mod 名称")
        if not result["version"]:
            _warn(warnings, "未能确定 Mod 版本")
        return _finish_metadata(result, warnings, confidence)

    if not os.path.isdir(path):
        _warn(warnings, f"源路径不是目录: {path}")
        return _finish_metadata(result, warnings, CONFIDENCE_NONE)

    files, truncated = _scan_source(path)
    if truncated:
        _warn(warnings, f"源目录文件过多，仅扫描前 {MAX_SCAN_FILES} 个文件")
    if not files:
        _warn(warnings, "源目录为空，未发现任何文件")

    structure = _detect_structure(path, files)

    primary: Optional[Dict[str, Any]] = None
    primary_format: Optional[str] = None
    json_candidates = _json_candidates(files)
    for rel in json_candidates[:MAX_JSON_CANDIDATES]:
        payload, json_warnings = _read_json_document(_join_rel(path, rel), rel)
        warnings.extend(json_warnings)
        if payload is None:
            continue
        detected_format = _classify_json_payload(payload)
        if detected_format is None:
            if not _looks_generic_metadata(payload):
                if os.path.basename(rel).lower() == MANIFEST_BASENAME:
                    _warn(warnings, f"{rel} 缺少可识别的 Mod 元数据字段，已跳过")
                continue
            detected_format = LOADER_GENERIC
        if detected_format == LOADER_SMAPI:
            primary = _parse_smapi_manifest(payload, warnings)
        elif detected_format == LOADER_THUNDERSTORE:
            primary = _parse_thunderstore_manifest(payload, warnings)
        else:
            primary = _parse_generic_manifest(payload, warnings)
        primary_format = detected_format
        break

    structure_metadata = _structure_metadata(path, files, structure, warnings)
    readme_metadata = _readme_metadata(path, files, warnings)
    directory_metadata = _dirname_metadata(path)

    used_layers: List[str] = []
    if primary is not None:
        for key in (
            "name",
            "version",
            "author",
            "description",
            "kind",
            "loader",
            "unique_id",
            "dependencies",
            "game_version",
        ):
            candidate_value = primary.get(key)
            if isinstance(candidate_value, str):
                if candidate_value:
                    result[key] = candidate_value
            elif candidate_value:
                result[key] = candidate_value
        _fill_missing(result, structure_metadata)
    elif structure_metadata and any(
        structure_metadata.get(key) for key in _SCALAR_FALLBACK_KEYS
    ):
        filled = _fill_missing(result, structure_metadata)
        if filled:
            used_layers.append("加载器/文件结构")
    elif structure.get("fx") or structure.get("dlls") or structure.get("inis"):
        used_layers.append("加载器/文件结构")

    if readme_metadata:
        filled = _fill_missing(result, readme_metadata)
        if filled and primary is None:
            used_layers.append("README")

    if primary_format == LOADER_THUNDERSTORE:
        directory_author, directory_name = _thunderstore_identity_from_dir(path)
        if directory_author and not result["author"]:
            result["author"] = directory_author
        if directory_name and not result["name"]:
            result["name"] = directory_name

    if directory_metadata:
        filled = _fill_missing(result, directory_metadata)
        if filled and primary is None and "目录名" not in used_layers:
            used_layers.append("目录名")

    if primary is None:
        if used_layers:
            _warn(
                warnings,
                "未找到可解析的 manifest.json，已使用回退来源: "
                + "、".join(dict.fromkeys(used_layers)),
            )
        else:
            _warn(warnings, "未找到可解析的 manifest.json，也未发现可用的回退元数据")

    result["loader"] = _resolve_loader(primary_format, structure)
    result["kind"] = _resolve_kind(result.get("kind") or "", primary_format, structure, files)

    if not result["unique_id"] and result["name"]:
        if result["loader"] == LOADER_THUNDERSTORE and result["author"]:
            result["unique_id"] = (
                f"{result['author']}-{result['name']}"
            )[:MAX_UNIQUE_ID]
        else:
            result["unique_id"] = result["name"][:MAX_UNIQUE_ID]

    if primary is not None:
        base_confidence = float(primary.get("confidence") or CONFIDENCE_JSON)
    elif "加载器/文件结构" in used_layers:
        base_confidence = float(
            structure_metadata.get("confidence") or CONFIDENCE_GENERIC_DLL
        )
    elif "README" in used_layers:
        base_confidence = CONFIDENCE_README
    elif result["name"]:
        base_confidence = CONFIDENCE_FILENAME
    else:
        base_confidence = CONFIDENCE_NONE

    if not result["name"]:
        _warn(warnings, "无法确定 Mod 名称")
        base_confidence = CONFIDENCE_NONE if not result["version"] else min(base_confidence, 0.1)
    elif not result["version"]:
        _warn(warnings, "未能确定 Mod 版本")
        base_confidence = max(0.0, base_confidence - 0.15)

    return _finish_metadata(result, warnings, base_confidence)


# ---------------------------------------------------------------------------
# 依赖图 / 拓扑排序
# ---------------------------------------------------------------------------


def _first_mapping_value(mapping: Mapping[str, Any], keys: Tuple[str, ...]) -> Any:
    keymap = _key_map(mapping)
    for key in keys:
        value = _get_ci(mapping, keymap, key)
        if value is not None:
            return value
    return None


def _coerce_mods(mods: Any, warnings: List[str]) -> "Dict[str, Dict[str, Any]]":
    """把 mods 参数归一化为 ``{lower_id: node}``，容忍缺字段 / 重复 id。"""
    index: Dict[str, Dict[str, Any]] = {}
    if mods is None:
        return index
    if isinstance(mods, Mapping):
        items: List[Any] = [mods]
    elif isinstance(mods, (str, bytes)):
        _warn(warnings, "mods 参数应为列表，已按空列表处理")
        return index
    else:
        try:
            items = list(mods)
        except TypeError:
            _warn(warnings, "mods 参数不可迭代，已按空列表处理")
            return index
    for position, item in enumerate(items):
        if not isinstance(item, Mapping):
            _warn(warnings, f"忽略非对象 Mod 条目（第 {position + 1} 项）")
            continue
        mod_id = _as_text(
            _first_mapping_value(
                item, ("id", "ID", "Id", "unique_id", "UniqueID", "uniqueId", "package_id")
            ),
            MAX_DEPENDENCY_ID,
        )
        name = _as_text(
            _first_mapping_value(item, ("name", "Name", "title", "Title")), MAX_NAME
        )
        version = _clean_version(
            _first_mapping_value(item, ("version", "Version", "mod_version"))
        )
        if not mod_id:
            if name:
                mod_id = name
                _warn(warnings, f"Mod[{position}] 缺少 id，已使用 name: {name}")
            else:
                mod_id = f"__mod_{position}"
                _warn(warnings, f"Mod[{position}] 缺少 id/name，已生成 {mod_id}")
        lower = mod_id.lower()
        if lower in index:
            _warn(warnings, f"重复 Mod id: {mod_id}，已忽略后出现的条目")
            continue
        dependencies = _normalize_dependency_list(
            _first_mapping_value(item, ("dependencies", "Dependencies")),
            warnings,
            f"{mod_id} 的 dependencies",
        )
        index[lower] = {
            "id": mod_id,
            "name": name or mod_id,
            "version": version,
            "dependencies": dependencies,
            "index": len(index),
        }
    return index


def _coerce_available(available: Any, warnings: List[str]) -> "Dict[str, Dict[str, Any]]":
    """归一化``available``：支持 ``{id: version}``、id 列表、mod dict 列表。"""
    index: Dict[str, Dict[str, Any]] = {}
    if available is None:
        return index
    items: List[Tuple[Any, Any]]
    if isinstance(available, Mapping):
        items = list(available.items())
    elif isinstance(available, (str, bytes)):
        items = [(available, "")]
    else:
        try:
            raw_items = list(available)
        except TypeError:
            _warn(warnings, "available 参数不可迭代，已忽略")
            return index
        items = []
        for item in raw_items:
            if isinstance(item, Mapping):
                mod_id = _first_mapping_value(
                    item, ("id", "ID", "unique_id", "UniqueID", "name", "Name")
                )
                version = _first_mapping_value(
                    item, ("version", "Version", "mod_version")
                )
                items.append((mod_id, version))
            else:
                items.append((item, ""))

    for raw_id, raw_version in items:
        if isinstance(raw_version, Mapping):
            raw_version = _first_mapping_value(
                raw_version, ("version", "Version", "mod_version")
            )
        mod_id = _as_text(raw_id, MAX_DEPENDENCY_ID)
        if not mod_id:
            _warn(warnings, "available 中存在缺少 id 的条目，已忽略")
            continue
        lower = mod_id.lower()
        version = _clean_version(raw_version)
        if lower in index:
            if not index[lower]["version"] and version:
                index[lower]["version"] = version
            continue
        index[lower] = {"id": mod_id, "version": version}
    return index


def _find_cycles(
    index: "Dict[str, Dict[str, Any]]", warnings: List[str]
) -> List[List[str]]:
    """迭代 DFS 找闭合循环路径（每个环从最小 id 开始，如 ``["a","b","a"]``）。"""
    graph: Dict[str, List[str]] = {}
    for lower, node in index.items():
        graph[lower] = [
            dependency["id"].lower()
            for dependency in node["dependencies"]
            if dependency["id"].lower() in index
        ]
    color: Dict[str, int] = {}
    cycles: List[List[str]] = []
    seen: set = set()
    for start in index:
        if color.get(start, 0) != 0:
            continue
        color[start] = 1
        stack: List[str] = [start]
        stack_position: Dict[str, int] = {start: 0}
        cursor: Dict[str, int] = {start: 0}
        while stack:
            current = stack[-1]
            neighbors = graph.get(current, [])
            position = cursor.get(current, 0)
            if position < len(neighbors):
                cursor[current] = position + 1
                neighbor = neighbors[position]
                state = color.get(neighbor, 0)
                if state == 0:
                    color[neighbor] = 1
                    stack_position[neighbor] = len(stack)
                    stack.append(neighbor)
                    cursor.setdefault(neighbor, 0)
                elif state == 1:
                    cycle_start = stack_position[neighbor]
                    cycle_lowers = stack[cycle_start:]
                    canonical = _canonical_cycle(cycle_lowers)
                    key = tuple(canonical)
                    if key not in seen:
                        seen.add(key)
                        cycles.append([index[lower]["id"] for lower in canonical])
            else:
                color[current] = 2
                stack.pop()
                stack_position.pop(current, None)
    cycles.sort(key=lambda cycle: tuple(item.lower() for item in cycle))
    for cycle in cycles:
        closed = list(cycle) + [cycle[0]]
        _warn(warnings, "检测到循环依赖: " + " -> ".join(closed))
    return [list(cycle) + [cycle[0]] for cycle in cycles]


def _canonical_cycle(cycle_lowers: List[str]) -> List[str]:
    """把环旋转到最小元素开头，保证同一环输出稳定。"""
    if not cycle_lowers:
        return []
    best = min(range(len(cycle_lowers)), key=lambda position: (cycle_lowers[position], position))
    return cycle_lowers[best:] + cycle_lowers[:best]


def _kahn_order(
    index: "Dict[str, Dict[str, Any]]",
    warnings: List[str],
) -> List[str]:
    """稳定拓扑排序：依赖在前，同层按输入顺序；循环成员按输入顺序追加。"""
    indegree: Dict[str, int] = {lower: 0 for lower in index}
    dependents: Dict[str, List[str]] = {lower: [] for lower in index}
    for lower, node in index.items():
        seen: set = set()
        for dependency in node["dependencies"]:
            dependency_lower = dependency["id"].lower()
            if dependency_lower == lower or dependency_lower not in index:
                continue
            if dependency_lower in seen:
                continue
            seen.add(dependency_lower)
            indegree[lower] += 1
            dependents[dependency_lower].append(lower)

    position_to_lower = {node["index"]: lower for lower, node in index.items()}
    ready: List[int] = [
        node["index"]
        for lower, node in index.items()
        if indegree[lower] == 0
    ]
    heapq.heapify(ready)
    order: List[str] = []
    placed: set = set()
    while ready:
        lower = position_to_lower[heapq.heappop(ready)]
        if lower in placed:
            continue
        order.append(index[lower]["id"])
        placed.add(lower)
        for dependent in dependents[lower]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, index[dependent]["index"])
    if len(order) < len(index):
        leftovers = [node["id"] for lower, node in index.items() if lower not in placed]
        order.extend(leftovers)
        _warn(
            warnings,
            "存在循环依赖，已按输入顺序追加未能排序的 Mod: " + ", ".join(leftovers),
        )
    return order


def _analyze_graph(
    mods: Any,
    *,
    available: Any = None,
    check_dependencies: bool = False,
) -> Dict[str, Any]:
    """构建依赖图，输出 order / cycles / missing / mismatched / warnings。"""
    warnings: List[str] = []
    index = _coerce_mods(mods, warnings)
    available_index = _coerce_available(available, warnings) if check_dependencies else {}
    cycles = _find_cycles(index, warnings)
    order = _kahn_order(index, warnings)
    missing: List[Dict[str, str]] = []
    mismatched: List[Dict[str, Any]] = []
    if check_dependencies:
        for node in index.values():
            for dependency in node["dependencies"]:
                dependency_lower = dependency["id"].lower()
                target = index.get(dependency_lower)
                if target is not None:
                    actual_version = target["version"]
                elif dependency_lower in available_index:
                    actual_version = available_index[dependency_lower]["version"]
                else:
                    if dependency["required"]:
                        missing.append(
                            {
                                "mod": node["id"],
                                "id": dependency["id"],
                                "version": dependency["version"],
                            }
                        )
                        suffix = (
                            " " + dependency["version"] if dependency["version"] else ""
                        )
                        _warn(
                            warnings,
                            f"缺少依赖: {node['id']} 需要 {dependency['id']}{suffix}",
                        )
                    else:
                        _warn(
                            warnings,
                            f"可选依赖未安装: {node['id']} -> {dependency['id']}",
                        )
                    continue
                constraint = dependency["version"]
                if not constraint:
                    continue
                if not actual_version:
                    _warn(
                        warnings,
                        f"无法校验依赖版本: {node['id']} -> {dependency['id']}（已安装版本未知）",
                    )
                    continue
                satisfied = _evaluate_minimum_constraint(actual_version, constraint)
                if satisfied is None:
                    _warn(
                        warnings,
                        f"无法解析依赖版本要求，已跳过校验: {node['id']} -> "
                        f"{dependency['id']} {constraint}",
                    )
                    continue
                if satisfied:
                    continue
                mismatched.append(
                    {
                        "mod": node["id"],
                        "id": dependency["id"],
                        "version": constraint,
                        "actual": actual_version,
                        "optional": not dependency["required"],
                    }
                )
                if dependency["required"]:
                    _warn(
                        warnings,
                        f"依赖版本不满足: {node['id']} 需要 {dependency['id']} "
                        f"{constraint}，已安装 {actual_version}",
                    )
                else:
                    _warn(
                        warnings,
                        f"可选依赖版本不满足: {node['id']} -> {dependency['id']} "
                        f"需要 {constraint}，已安装 {actual_version}",
                    )
    ok = (
        not missing
        and not cycles
        and not any(not entry["optional"] for entry in mismatched)
    )
    return {
        "ok": ok,
        "index": index,
        "missing": missing,
        "mismatched": mismatched,
        "cycles": cycles,
        "order": order,
        "warnings": warnings,
    }


def validate_dependencies(
    mods: Any,
    *,
    available: Any = None,
) -> Dict[str, Any]:
    """校验依赖：缺失 / 版本不满足 / 循环，并给出稳定拓扑加载顺序。

    ``mods`` 为 ``[{id, name, version, dependencies}, ...]``；``dependencies`` 支持
    归一化 dict 或字符串。``available`` 可提供「不在本次 mods 列表里、但已安装」的
    依赖：``{id: version}``、id 列表或 mod dict 列表。
    """
    analysis = _analyze_graph(mods, available=available, check_dependencies=True)
    return {
        "ok": analysis["ok"],
        "missing": analysis["missing"],
        "mismatched": analysis["mismatched"],
        "cycles": analysis["cycles"],
        "order": analysis["order"],
        "warnings": analysis["warnings"],
    }


def sort_load_order(mods: Any) -> Dict[str, Any]:
    """只做稳定拓扑排序，返回 ``{order, cycles, warnings}``。"""
    analysis = _analyze_graph(mods, available=None, check_dependencies=False)
    return {
        "order": analysis["order"],
        "cycles": analysis["cycles"],
        "warnings": analysis["warnings"],
    }


# ---------------------------------------------------------------------------
# 游戏版本兼容检查
# ---------------------------------------------------------------------------


_GAME_VERSION_KEYS = (
    "game_version",
    "gameVersion",
    "GameVersion",
    "game version",
)
_MIN_GAME_VERSION_KEYS = (
    "minimum_game_version",
    "MinimumGameVersion",
    "min_game_version",
    "minGameVersion",
)
_TARGET_GAME_VERSION_KEYS = (
    "target_game_version",
    "TargetGameVersion",
)
_COMPATIBLE_GAME_VERSION_KEYS = (
    "compatible_game_versions",
    "compatible_game_version",
    "supported_game_versions",
)


def _game_version_requirement(mod: Any) -> str:
    """从 mod 元数据 / 字符串中提取游戏版本要求。"""
    if isinstance(mod, str):
        return _clean_version(mod)
    if not isinstance(mod, Mapping):
        return ""
    keymap = _key_map(mod)
    for key in _GAME_VERSION_KEYS:
        value = _clean_version(_get_ci(mod, keymap, key))
        if value:
            return value
    for key in _MIN_GAME_VERSION_KEYS:
        value = _clean_version(_get_ci(mod, keymap, key))
        if value:
            return _at_least(value)
    for key in _TARGET_GAME_VERSION_KEYS:
        value = _clean_version(_get_ci(mod, keymap, key))
        if value:
            return value
    for key in _COMPATIBLE_GAME_VERSION_KEYS:
        raw = _get_ci(mod, keymap, key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            parts = [_clean_version(item) for item in raw]
            parts = [part for part in parts if part]
            if parts:
                return " || ".join(parts)[:MAX_VERSION * 2]
        value = _clean_version(raw)
        if value:
            return value
    return ""


def check_game_compatibility(mod: Any, game_version: Any) -> Dict[str, Any]:
    """校验 Mod 声明的游戏版本要求与当前游戏版本是否兼容。

    返回 ``{"ok": bool, "warning": str}``；``ok=False`` 表示确定不兼容。未声明
    要求 / 未提供游戏版本 / 要求无法解析时 ``ok=True`` 并给出提示（不阻塞）。裸
    版本号按「最低版本」理解，精确等值请写 ``=1.2.3``。
    """
    requirement = _game_version_requirement(mod)
    actual = _as_text(game_version, 100)
    if not requirement or requirement.lower() in {"*", "x", "any", "all"}:
        return {"ok": True, "warning": ""}
    if not actual:
        return {"ok": True, "warning": "未提供游戏版本，已跳过兼容性校验"}
    satisfied = _evaluate_minimum_constraint(actual, requirement)
    if satisfied is None:
        return {
            "ok": True,
            "warning": f"无法解析游戏版本要求或当前版本，已跳过校验: {requirement} / {actual}",
        }
    if satisfied:
        return {"ok": True, "warning": ""}
    return {
        "ok": False,
        "warning": f"Mod 要求游戏版本 {requirement}，当前游戏版本 {actual} 不满足",
    }
