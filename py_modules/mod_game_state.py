"""Steam 游戏安装/更新状态检测与 Mod 版本快照（纯 stdlib、离线）。

本模块为「本地 Mod 管理器」提供游戏本体版本检测的基础能力：

- ``find_steam_libraries``：只读解析 Steam 的 ``libraryfolders.vdf``，找出所有库目录；
- ``find_appmanifest``：解析 ``steamapps/appmanifest_<appid>.acf``，读取
  buildid / LastUpdated / SizeOnDisk / installdir；
- ``resolve_game_root``：由 appmanifest + 库目录推导 ``steamapps/common/<installdir>``；
- ``read_game_state``：把上述信息汇总成 JSON-safe 的当前游戏状态；
- ``snapshot`` / ``record_state`` / ``load_state`` / ``check_updated`` /
  ``list_updated_games``：在安装 Mod 时记录游戏版本，之后判断游戏是否更新。

不联网、不调用 Steam API、不修改 Steam 安装目录（Steam 侧全部只读）；本地记录
只写入调用方给定的 ``state_root``。

Steam 库发现
------------
默认扫描（``home`` 可注入，便于测试）：:

    <home>/.steam/steam/steamapps/libraryfolders.vdf
    <home>/.local/share/Steam/steamapps/libraryfolders.vdf

并兼容：

- 新版嵌套格式 ``"libraryfolders" { "0" { "path" "..." } }``；
- 旧版平铺格式 ``"LibraryFolders" { "1" "/path" ... }``；
- 新版 Steam 实际使用的 ``config/libraryfolders.vdf`` 位置；
- ``extra_roots`` 注入 Flatpak / 自定义 Steam 根目录。

appmanifest
-----------
每个库下 ``steamapps/appmanifest_<appid>.acf``，只解析简单的 KeyValues：:

    "AppState" {
        "appid" "123"
        "installdir" "GameDir"
        "buildid" "456"
        "LastUpdated" "1700000000"
        "SizeOnDisk" "1234567"
    }

本地记录
--------
``<state_root>/game_state.json``::

    {"version": 1, "games": {
        "<game_id>": {"buildid": "...", "last_updated": 0,
                      "version_key": "..."}}}

- 目录 0700、文件 0600；
- 同目录 mkstemp → fsync → ``os.replace`` 原子写；
- 文件损坏 / 结构非法时回退为空记录，不阻塞调用方；
- 模块级 ``RLock``，并发读改写不会互相覆盖。

``version_key`` 是 buildid + last_updated 派生的稳定字符串；游戏版本未知（缺
appmanifest / 缺字段）时为空串，``check_updated`` 不会把「未知」误报成更新。

本模块只依赖标准库，不 import ``config`` / ``decky``，可在任意 Python 3.10+
环境独立单元测试。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections.abc import Mapping
from typing import Any, Dict, Iterator, List, Optional, Tuple

__all__ = [
    "STATE_FILE_NAME",
    "find_steam_libraries",
    "find_appmanifest",
    "resolve_game_root",
    "read_game_state",
    "snapshot",
    "record_state",
    "load_state",
    "check_updated",
    "list_updated_games",
]

STATE_FILE_NAME = "game_state.json"
STORE_VERSION = 1
MAX_GAME_ID = 160
# libraryfolders.vdf / appmanifest 都是小文件；超过上限视为异常，直接忽略，
# 避免被超大文件拖住（Steam 自己生成的文件远小于此）。
MAX_VDF_BYTES = 8 * 1024 * 1024

_APPID_RE = re.compile(r"^\d{1,20}$")
# 控制字符（含 NUL）不会出现在合法的 key/value / 路径里，统一剔除或拒绝。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 旧 VDF 的平铺数字键（"1" "/path"）；新版是 "0" { "path" ... }。
_NUMERIC_KEY_RE = re.compile(r"^\d+$")

_VDF_WHITESPACE = " \t\r\n\v\f\ufeff"
_VDF_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "v": "\v",
    "b": "\b",
    "f": "\f",
    "a": "\a",
    "\\": "\\",
    "?": "?",
    '"': '"',
    "'": "'",
}

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 基础类型规范化（所有对外返回值都保证 JSON-safe）
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    """尽量转 int；任何异常都回退到 default。"""
    try:
        return int(value)
    except Exception:
        return default


def _scalar_text(value: Any, limit: int = 0) -> str:
    """只接受标量并转成去控制字符的文本；容器/bytes 等一律返回空串。"""
    if isinstance(value, bool):
        text = "1" if value else "0"
    elif isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return ""
    text = _CONTROL_RE.sub("", text).strip()
    if limit and len(text) > limit:
        text = text[:limit]
    return text


def _clean_path_text(value: Any) -> str:
    """把路径输入规范化成文本；非法（空 / NUL / 控制字符 / 非路径类型）返回空串。

    只做 expanduser + normpath，不做 realpath，保留调用方传入的路径形态
    （便于测试里直接用 ``tmp_path`` 拼出的字符串做比较）。
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return ""
    try:
        raw = os.fspath(value)
    except TypeError:
        return ""
    if isinstance(raw, bytes):
        try:
            raw = os.fsdecode(raw)
        except Exception:
            return ""
    if not isinstance(raw, str):
        return ""
    if "\x00" in raw or _CONTROL_RE.search(raw):
        return ""
    text = raw.strip()
    if not text:
        return ""
    return os.path.normpath(os.path.expanduser(text))


def _clean_game_id(value: Any) -> str:
    """游戏记录 id：去控制字符、截断；非法/空返回空串。

    game_id 只作为 JSON 的 key 使用，不会拼进文件路径，因此允许任意普通文本，
    但空串/纯控制字符会被拒绝。
    """
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return ""
    text = _CONTROL_RE.sub("", text).strip()
    if not text:
        return ""
    return text[:MAX_GAME_ID]


def _normalize_appid(value: Any) -> str:
    """Steam AppID 规范化：只接受正整数字符串/整数，返回无前导零的十进制串。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii", "ignore")
        except Exception:
            return ""
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return ""
    if not _APPID_RE.match(text):
        return ""
    number = int(text)
    if number <= 0:
        return ""
    return str(number)


def _iter_path_values(value: Any) -> Iterator[Any]:
    """把单个路径或路径集合展开成迭代器；None/不可迭代时返回空。"""
    if value is None:
        return iter(())
    if isinstance(value, (str, bytes, os.PathLike)):
        return iter((value,))
    try:
        return iter(list(value))
    except TypeError:
        return iter(())


def _iter_libraries(libraries: Any) -> Iterator[str]:
    """展开库目录列表，逐个规范化并跳过非法/空项。"""
    for item in _iter_path_values(libraries):
        path = _clean_path_text(item)
        if path:
            yield path


def _sanitize_installdir(value: Any) -> str:
    """校验 appmanifest 的 installdir，返回安全的相对路径（``/`` 分段）。

    拒绝：空、绝对路径、``..`` 段、Windows 盘符、控制字符。允许子目录
    （``"Sub/Game"``），统一用 ``/`` 作为分隔符，避免平台差异。
    """
    if not isinstance(value, str):
        return ""
    text = value
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        return ""
    normalized = text.strip().replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        return ""
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts:
        return ""
    if any(part == ".." for part in parts):
        return ""
    joined = "/".join(parts)
    if re.match(r"^[A-Za-z]:", joined):
        return ""
    return joined


def _make_version_key(buildid: Any, last_updated: Any) -> str:
    """由 buildid + last_updated 生成稳定版本串；两者都缺失时为空串。"""
    build = _scalar_text(buildid, 64)
    updated = max(0, _safe_int(last_updated, 0))
    if not build and updated <= 0:
        return ""
    return "build={0};updated={1}".format(build, updated)


# ---------------------------------------------------------------------------
# 简单 VDF / ACF 解析（容错，损坏输入不抛异常）
# ---------------------------------------------------------------------------


class _VdfSyntaxError(ValueError):
    """内部使用；文件级解析会吞掉该异常。"""


def _vdf_tokens(text: str) -> Iterator[str]:
    """把 KeyValues 文本切成 token：``{`` / ``}`` / 普通 key value。"""
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in _VDF_WHITESPACE:
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            newline = text.find("\n", index)
            if newline < 0:
                return
            index = newline + 1
            continue
        if char == "{":
            yield "{"
            index += 1
            continue
        if char == "}":
            yield "}"
            index += 1
            continue
        if char == '"':
            index += 1
            chunks: List[str] = []
            while index < length:
                current = text[index]
                if current == "\\" and index + 1 < length:
                    chunks.append(_VDF_ESCAPES.get(text[index + 1], text[index + 1]))
                    index += 2
                    continue
                if current == '"':
                    index += 1
                    break
                chunks.append(current)
                index += 1
            yield "".join(chunks)
            continue
        start = index
        while index < length and text[index] not in ' \t\r\n\v\f{}"':
            index += 1
        if start == index:  # 兜底：未知字符单独成 token，避免死循环
            index += 1
        yield text[start:index]


def _parse_vdf(text: str) -> Dict[str, Any]:
    """解析简单 KeyValues 为嵌套 dict；截断/多余括号尽量容错，不抛异常。"""
    tokens = list(_vdf_tokens(str(text or "")))
    if not tokens:
        return {}
    position = 0
    total = len(tokens)

    def parse_pairs(stop_at_close: bool) -> Dict[str, Any]:
        nonlocal position
        result: Dict[str, Any] = {}
        while position < total:
            token = tokens[position]
            if token == "}":
                position += 1
                if stop_at_close:
                    return result
                continue  # 多余的右括号：忽略，继续解析剩余内容
            if token == "{":
                position += 1  # 游离的左括号：忽略
                continue
            key = token
            position += 1
            if position >= total:
                result[key] = ""
                return result
            next_token = tokens[position]
            if next_token == "{":
                position += 1
                result[key] = parse_pairs(True)
            elif next_token == "}":
                result[key] = ""
                # 不消费右括号，交给循环处理（可能是父级结束）
            else:
                result[key] = next_token
                position += 1
        return result

    root: Dict[str, Any] = {}
    while position < total:
        token = tokens[position]
        if token == "{":
            position += 1
            continue
        if token == "}":
            position += 1
            continue
        key = token
        position += 1
        if position < total and tokens[position] == "{":
            position += 1
            root[key] = parse_pairs(True)
        elif position < total:
            root[key] = tokens[position]
            position += 1
        else:
            root[key] = ""
    return root


def _read_text_limited(path: str) -> str:
    """只读文本读取；不存在 / 非普通文件 / 过大 / 读取失败都返回空串。"""
    try:
        if not os.path.isfile(path):
            return ""
        if os.path.getsize(path) > MAX_VDF_BYTES:
            return ""
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (OSError, ValueError):
        return ""


def _load_vdf_file(path: str) -> Dict[str, Any]:
    """读取并解析 VDF/ACF 文件；任何异常都退化为空 dict（只读、不崩溃）。"""
    text = _read_text_limited(path)
    if not text.strip():
        return {}
    try:
        return _parse_vdf(text)
    except Exception:
        return {}


def _vdf_lookup(mapping: Any, *names: str) -> Any:
    """大小写不敏感地取第一个匹配的 key；找不到返回 None。"""
    if not isinstance(mapping, Mapping):
        return None
    wanted = {str(name).strip().lower() for name in names}
    for key, value in mapping.items():
        if str(key).strip().lower() in wanted:
            return value
    return None


def _iter_library_paths(payload: Any) -> Iterator[str]:
    """从 libraryfolders.vdf 解析结果里取出所有库路径（两种格式都支持）。"""
    if not isinstance(payload, Mapping):
        return
    sections: List[Mapping] = []
    for key, value in payload.items():
        if isinstance(value, Mapping) and str(key).strip().lower() == "libraryfolders":
            sections.append(value)
    if not sections:
        sections = [payload]
    for section in sections:
        for name, value in section.items():
            key = str(name).strip()
            if isinstance(value, Mapping):
                path = _vdf_lookup(value, "path")
                path_text = _scalar_text(path)
                if path_text:
                    yield path_text
            elif isinstance(value, str) and _NUMERIC_KEY_RE.match(key):
                # 旧格式："1" "/path/to/library"；非数字键（统计字段）跳过
                path_text = value.strip()
                if path_text:
                    yield path_text


# ---------------------------------------------------------------------------
# Steam 库 / appmanifest 发现（只读）
# ---------------------------------------------------------------------------


def _home_dir(home: Any = None) -> str:
    """解析 home 参数；非法/空时回退到当前用户 home。"""
    if home is not None:
        text = _clean_path_text(home)
        if text:
            return text
    expanded = _scalar_text(os.path.expanduser("~"))
    return os.path.normpath(expanded) if expanded else ""


def find_steam_libraries(
    home: Any = None,
    extra_roots: Any = None,
) -> List[str]:
    """返回本机 Steam 库目录列表，只读。

    - 默认扫描 ``<home>/.steam/steam`` 与 ``<home>/.local/share/Steam``；
    - 解析 ``steamapps/libraryfolders.vdf`` 与 ``config/libraryfolders.vdf``，
      兼容旧版平铺格式；
    - ``extra_roots`` 用于注入 Flatpak / 自定义 Steam 根目录；
    - 主库候选（默认路径 / extra_roots）必须含 ``steamapps`` 才算库；VDF 显式
      登记的目录只要存在就保留（后续 ``find_appmanifest`` 会自然跳过无效库）；
    - 不存在的路径、重复路径（按 realpath 去重）、损坏 VDF 都被安全忽略；
    - 返回顺序：主库在前，其次 VDF 登记顺序。
    """
    home_dir = _home_dir(home)
    candidate_roots: List[str] = []
    seen_roots = set()

    def add_root(value: Any) -> None:
        path = _clean_path_text(value)
        if not path or path in seen_roots:
            return
        seen_roots.add(path)
        candidate_roots.append(path)

    if home_dir:
        add_root(os.path.join(home_dir, ".steam", "steam"))
        add_root(os.path.join(home_dir, ".local", "share", "Steam"))
    for item in _iter_path_values(extra_roots):
        add_root(item)

    libraries: List[str] = []
    seen_libraries = set()

    def add_library(value: Any, *, require_steamapps: bool = True) -> None:
        path = _clean_path_text(value)
        if not path:
            return
        try:
            if not os.path.isdir(path):
                return
            if require_steamapps and not os.path.isdir(
                os.path.join(path, "steamapps")
            ):
                return
            dedupe_key = os.path.realpath(path)
        except (OSError, ValueError):
            return
        if dedupe_key in seen_libraries:
            return
        seen_libraries.add(dedupe_key)
        libraries.append(path)

    for root in candidate_roots:
        try:
            if not os.path.isdir(root):
                continue
        except (OSError, ValueError):
            continue
        add_library(root)
        for subdir in ("steamapps", "config"):
            payload = _load_vdf_file(os.path.join(root, subdir, "libraryfolders.vdf"))
            for raw_path in _iter_library_paths(payload):
                add_library(raw_path, require_steamapps=False)
    return libraries


def _extract_app_state(payload: Any) -> Mapping:
    """ACF 顶层通常是 ``AppState { ... }``；缺失时把整个 payload 当平铺 key/value。"""
    if not isinstance(payload, Mapping):
        return {}
    section = _vdf_lookup(payload, "AppState", "app_state", "appstate")
    if isinstance(section, Mapping):
        return section
    return payload


def find_appmanifest(appid: Any, libraries: Any) -> Optional[Dict[str, Any]]:
    """在库列表中查找 ``appmanifest_<appid>.acf``。

    返回 ``{path, library, installdir, buildid, last_updated, size}`` 或 None：

    - 未知 / 非法 appid、缺失 appmanifest 返回 None；
    - ``buildid`` 为字符串，``last_updated`` / ``size`` 为整数（缺省 0）；
    - ``installdir`` 经过安全校验（绝对路径 / ``..`` / 盘符等返回空串）；
    - ACF 损坏时仍返回带默认值的记录（文件存在，但版本信息未知）。
    """
    app_id = _normalize_appid(appid)
    if not app_id:
        return None
    manifest_name = "appmanifest_{0}.acf".format(app_id)
    for library in _iter_libraries(libraries):
        acf_path = os.path.join(library, "steamapps", manifest_name)
        try:
            if not os.path.isfile(acf_path):
                continue
        except (OSError, ValueError):
            continue
        payload = _load_vdf_file(acf_path)
        state = _extract_app_state(payload)
        installdir = _sanitize_installdir(_vdf_lookup(state, "installdir", "installDir"))
        buildid = _scalar_text(_vdf_lookup(state, "buildid", "buildId"), 64)
        last_updated = max(
            0,
            _safe_int(
                _vdf_lookup(state, "LastUpdated", "last_updated", "lastUpdated"), 0
            ),
        )
        size = max(
            0,
            _safe_int(
                _vdf_lookup(state, "SizeOnDisk", "size_on_disk", "size", "Size"), 0
            ),
        )
        return {
            "path": os.path.normpath(acf_path),
            "library": library,
            "installdir": installdir,
            "buildid": buildid,
            "last_updated": last_updated,
            "size": size,
        }
    return None


def resolve_game_root(appmanifest: Any, library: Any) -> Optional[str]:
    """由 appmanifest + 库目录推导游戏根目录（``<library>/steamapps/common/<installdir>``）。

    输入非法、``installdir`` 缺失或不安全（绝对路径 / ``..`` / 盘符 / 控制字符）
    时返回 None，保证结果不会逃出 ``<library>/steamapps/common``。
    """
    if not isinstance(appmanifest, Mapping):
        return None
    library_path = _clean_path_text(library)
    if not library_path:
        return None
    installdir = _sanitize_installdir(appmanifest.get("installdir"))
    if not installdir:
        return None
    root = os.path.join(
        library_path,
        "steamapps",
        "common",
        *installdir.split("/"),
    )
    return os.path.normpath(root)


def _infer_library_from_game_root(game_root: str) -> str:
    """从 ``<library>/steamapps/common/<game>`` 反推库目录；不匹配返回空串。"""
    current = os.path.normpath(game_root)
    for _ in range(8):
        parent = os.path.dirname(current)
        if parent == current:
            break
        if (
            os.path.basename(current) == "common"
            and os.path.basename(parent) == "steamapps"
        ):
            return os.path.dirname(parent)
        current = parent
    return ""


def read_game_state(
    game_root: Any = "",
    appid: Any = "",
    libraries: Any = None,
) -> Dict[str, Any]:
    """汇总某个游戏的当前安装/版本状态。

    返回 ``{appid, game_root, exists, buildid, last_updated, appmanifest,
    version_key}``：

    - 已知 appid 时在 ``libraries`` 里查找 appmanifest；``libraries`` 省略且
      ``game_root`` 位于 ``steamapps/common`` 下时自动反推库目录；
    - ``game_root`` 为空但能找到 appmanifest 时，用 appmanifest 推导出的根目录；
    - ``exists`` 只表示 ``game_root`` 是否是目录；manifest 缺失不影响调用；
    - 任何非法输入都不抛异常，返回 JSON-safe 的默认结构。
    """
    root = _clean_path_text(game_root)
    app_id = _normalize_appid(appid)

    library_list = list(_iter_libraries(libraries))
    if not library_list and root:
        inferred = _infer_library_from_game_root(root)
        if inferred:
            library_list = [inferred]

    manifest: Optional[Dict[str, Any]] = None
    if app_id and library_list:
        manifest = find_appmanifest(app_id, library_list)
    if manifest is not None:
        resolved = resolve_game_root(manifest, manifest.get("library") or "")
        if not root and resolved:
            root = resolved

    try:
        exists = bool(root) and os.path.isdir(root)
    except (OSError, ValueError):
        exists = False
    buildid = _scalar_text(manifest.get("buildid"), 64) if manifest else ""
    last_updated = max(0, _safe_int(manifest.get("last_updated"), 0)) if manifest else 0
    return {
        "appid": app_id,
        "game_root": root,
        "exists": bool(exists),
        "buildid": buildid,
        "last_updated": last_updated,
        "appmanifest": dict(manifest) if manifest else None,
        "version_key": _make_version_key(buildid, last_updated),
    }


# ---------------------------------------------------------------------------
# 版本快照与本地记录
# ---------------------------------------------------------------------------


def snapshot(state: Any) -> Dict[str, Any]:
    """从游戏状态里提取版本快照：``{buildid, last_updated, version_key}``。

    非法/缺失字段回退默认值；显式给出的非空 ``version_key`` 会被保留，否则由
    buildid + last_updated 重新派生。
    """
    data = state if isinstance(state, Mapping) else {}
    buildid = _scalar_text(data.get("buildid"), 64)
    last_updated = max(0, _safe_int(data.get("last_updated"), 0))
    version_key = _scalar_text(data.get("version_key"), 128)
    if not version_key:
        version_key = _make_version_key(buildid, last_updated)
    return {
        "buildid": buildid,
        "last_updated": last_updated,
        "version_key": version_key,
    }


def _resolve_state_root(state_root: Any) -> str:
    text = _clean_path_text(state_root)
    if not text:
        return ""
    try:
        return os.path.abspath(text)
    except (OSError, ValueError):
        return ""


def _state_file(state_root: Any) -> str:
    root = _resolve_state_root(state_root)
    if not root:
        return ""
    return os.path.join(root, STATE_FILE_NAME)


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "games": {}}


def _load_store(state_root: Any) -> Dict[str, Any]:
    """读取完整存储；不存在 / 损坏 / 结构非法时返回空 store。"""
    target = _state_file(state_root)
    if not target:
        return _empty_store()
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return _empty_store()
    if not isinstance(data, Mapping):
        return _empty_store()
    raw_games = data.get("games")
    if not isinstance(raw_games, Mapping):
        return _empty_store()
    games: Dict[str, Dict[str, Any]] = {}
    for raw_game_id, raw_state in raw_games.items():
        game_id = _clean_game_id(raw_game_id)
        if not game_id or not isinstance(raw_state, Mapping):
            continue
        games[game_id] = snapshot(raw_state)
    return {"version": STORE_VERSION, "games": games}


def _write_store(state_root: str, games: Mapping) -> None:
    """原子写入 ``game_state.json``：目录 0700、文件 0600、失败不破坏旧文件。"""
    target = _state_file(state_root)
    if not target:
        raise ValueError("state_root is empty")
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    payload = {
        "version": STORE_VERSION,
        "games": dict(games) if isinstance(games, Mapping) else {},
    }
    fd, temp_path = tempfile.mkstemp(
        prefix=".game_state_", suffix=".json", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def record_state(state_root: Any, game_id: Any, state: Any) -> Dict[str, Any]:
    """记录某个游戏当前的版本快照（Mod 安装时调用）。

    返回写入的快照（``{buildid, last_updated, version_key}``）。
    ``state_root`` / ``game_id`` 为空时抛 ValueError。
    """
    root = _resolve_state_root(state_root)
    if not root:
        raise ValueError("state_root is empty")
    cleaned_id = _clean_game_id(game_id)
    if not cleaned_id:
        raise ValueError("game_id is empty")
    record = snapshot(state)
    with _LOCK:
        store = _load_store(root)
        store["games"][cleaned_id] = record
        _write_store(root, store["games"])
    return dict(record)


def load_state(state_root: Any, game_id: Any) -> Optional[Dict[str, Any]]:
    """读取某个游戏记录过的版本快照；不存在 / 损坏 / 非法 id 时返回 None。"""
    cleaned_id = _clean_game_id(game_id)
    if not cleaned_id:
        return None
    root = _resolve_state_root(state_root)
    if not root:
        return None
    with _LOCK:
        store = _load_store(root)
        record = store["games"].get(cleaned_id)
        return dict(record) if isinstance(record, Mapping) else None


def check_updated(
    state_root: Any,
    game_id: Any,
    current_state: Any,
) -> Dict[str, Any]:
    """对比当前状态与本地记录，判断游戏是否更新。

    返回 ``{updated, previous, current, changed_fields}``：

    - ``previous``：记录快照，没记录过为 None；
    - ``current``：当前快照；
    - ``changed_fields``：buildid / last_updated / version_key 中发生变化的字段；
    - ``updated``：仅当双方都有可比较的 version_key 且不同时才为 True；
      首次记录 / 版本信息未知时返回 False（避免把未知误报为更新）。
    """
    current = snapshot(current_state)
    previous: Optional[Dict[str, Any]] = None
    if _clean_game_id(game_id):
        loaded = load_state(state_root, game_id)
        if isinstance(loaded, Mapping):
            previous = snapshot(loaded)

    changed_fields: List[str] = []
    if previous is not None:
        for field in ("buildid", "last_updated", "version_key"):
            if previous[field] != current[field]:
                changed_fields.append(field)

    updated = False
    if previous is not None:
        previous_key = previous.get("version_key") or ""
        current_key = current.get("version_key") or ""
        updated = bool(previous_key) and bool(current_key) and previous_key != current_key
    return {
        "updated": bool(updated),
        "previous": previous,
        "current": current,
        "changed_fields": changed_fields,
    }


def _state_game_id(state: Any) -> str:
    if not isinstance(state, Mapping):
        return ""
    for key in ("game_id", "gameid", "gameId", "id", "appid"):
        game_id = _clean_game_id(state.get(key))
        if game_id:
            return game_id
    return ""


def _iter_game_states(game_states: Any) -> Iterator[Tuple[str, Any]]:
    """展开批量输入：{game_id: state} / [{game_id, ...}] / [(game_id, state)]。"""
    if game_states is None:
        return
    if isinstance(game_states, Mapping):
        # 单个 read_game_state() 结果也接受（含 game_root/version_key 等字段）。
        if any(
            key in game_states for key in ("game_root", "version_key", "appmanifest")
        ):
            game_id = _state_game_id(game_states)
            if game_id:
                yield game_id, game_states
            return
        for raw_game_id, state in game_states.items():
            game_id = _clean_game_id(raw_game_id)
            if game_id:
                yield game_id, state
        return
    if isinstance(game_states, (str, bytes)):
        return
    try:
        items = list(game_states)
    except TypeError:
        return
    for item in items:
        if isinstance(item, Mapping):
            game_id = _state_game_id(item)
            if game_id:
                yield game_id, item
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            game_id = _clean_game_id(item[0])
            if game_id:
                yield game_id, item[1]


def list_updated_games(state_root: Any, game_states: Any) -> List[str]:
    """批量检测游戏更新，返回「相对本地记录已更新」的 game_id 列表。

    ``game_states`` 支持三种形态：

    - ``{game_id: state}``（推荐）；
    - ``[state, ...]``，每个 state 需带 ``game_id`` / ``id`` / ``appid``；
    - ``[(game_id, state), ...]``。

    从未记录过的游戏不会被当作更新；返回顺序按输入顺序、去重。
    """
    updated_ids: List[str] = []
    seen = set()
    for game_id, state in _iter_game_states(game_states):
        if game_id in seen:
            continue
        seen.add(game_id)
        try:
            result = check_updated(state_root, game_id, state)
        except Exception:
            continue
        if result.get("updated"):
            updated_ids.append(game_id)
    return updated_ids
