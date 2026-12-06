"""Mod Profile 导出 / 导入核心（纯 stdlib、离线、可单元测试）。

本模块是「Mod 组合（Profile）分享」的纯逻辑层：

- :func:`build_export_document`：把本地游戏 + Profile + Mod 列表构造成可分享的
  JSON 文档（只做数据整形，不写盘、不联网）；
- :func:`write_export`：把文档原子写入**调用方指定**的路径（目录 0700 / 文件
  0600，临时文件 + ``os.replace``），拒绝符号链接目标与含 ``..`` 的路径；
- :func:`inspect_export`：只读解析导出文件，返回摘要与 ``warnings``；不执行文件
  内容、不 import 其中的任何东西、不按路径访问其它文件；
- :func:`plan_import`：把导出文档与本地已安装 Mod 列表做匹配，生成「可应用的
  启用/优先级动作」与「缺失 / 版本不一致 / 无法识别」清单，**不直接应用**；
- :func:`sanitize_profile_name`：把用户输入的 Profile 名清洗成 1~64 字符的安全
  展示名，空/全非法时回退为 ``"profile"``。

导出文档格式（schema 1）::

    {
      "schema": 1,
      "game_id": "...", "game_title": "...",
      "created_at": 1700000000,          # epoch 秒
      "app_version": "0.36.0",
      "profile": {
        "name": "...",
        "mods": [
          {
            "id": "...", "name": "...", "version": "...",
            "priority": 100, "enabled": true,
            "source": {"kind": "", "url": "", "namespace": "", "name": "",
                       "version": "", "community": ""} | null,
            "metadata": {"author": "", "dependencies": [...],
                         "loader": "", "kind": ""} | null
          }
        ]
      }
    }

设计约束
--------
- **纯 stdlib**：只 import ``json`` / ``os`` / ``stat`` / ``tempfile`` /
  ``hashlib`` / ``time`` / ``unicodedata`` 等标准库，不 import ``config`` /
  ``decky``，可在任意 Python 3.10+ 环境独立测试；
- **不写游戏目录、不下载、不执行 Mod**：只有 :func:`write_export` 会写调用方
  显式传入的导出文件路径，绝不扫描/修改游戏目录或受管 Mod 目录；
- **白名单脱敏**：只输出上面列出的字段，Mod 上的 ``path`` / ``game_root`` /
  ``install_path`` / ``device_id`` / ``token`` / ``api_key`` / ``env`` 等一律丢弃；
  ``source.url`` 只保留 http(s) 地址，本地绝对路径/``file:`` 一律清空；
- **路径安全**：导出文件路径必须由调用方提供；拒绝空路径、含 ``..`` 的路径、
  符号链接目标、目录目标与非普通文件目标；父目录按需创建为 0700，文件写入后
  为 0600；写入采用同目录临时文件 + fsync + ``os.replace``，失败不会留下半截文件；
- **单文件上限** 1 MiB、**最多 500 个 Mod**（与格式约定一致）；
- **只读规划**：:func:`inspect_export` / :func:`plan_import` 只读文件/只做匹配，
  不调用任何网络、子进程或文件写入；
- 所有公开函数返回值均 JSON-safe（``json.dumps`` 可用，不含 Path / set / tuple /
  bytes / NaN / Infinity）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import tempfile
import time
import unicodedata
from collections.abc import Mapping as MappingABC
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("freedeckcy.mod_profile_io")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "sanitize_profile_name",
    "build_export_document",
    "write_export",
    "inspect_export",
    "plan_import",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
"""导出文档格式版本。"""

MAX_BYTES = 1024 * 1024
"""单个导出文件允许的最大字节数（1 MiB）。"""

MAX_MODS = 500
"""单个 Profile 允许导出的最大 Mod 数。"""

DEFAULT_PROFILE_NAME = "profile"
"""Profile 名为空/全非法时的回退名。"""

MAX_PROFILE_NAME = 64
MAX_GAME_ID = 128
MAX_GAME_TITLE = 200
MAX_APP_VERSION = 32
MAX_MOD_ID = 96
MAX_MOD_NAME = 200
MAX_VERSION = 64
MAX_KIND = 64
MAX_URL = 2048
MAX_NAMESPACE = 96
MAX_COMMUNITY = 96
MAX_AUTHOR = 200
MAX_LOADER = 64
MAX_DEPENDENCY_TEXT = 200
MAX_DEPENDENCIES = 64
MAX_WARNINGS = 64
MAX_WARNING_TEXT = 500
DEFAULT_PRIORITY = 0

_CHUNK_SIZE = 64 * 1024
_TMP_PREFIX = ".modprofile-"
_TMP_SUFFIX = ".tmp"

# 控制字符 / 格式字符（含 C0/C1、零宽字符、bidi 覆盖符等）。profile 名额外
# 归一化 NFKC，从而把全角路径分隔符折成 ASCII 后再删除。
_PATH_SEPARATOR_CHARS = frozenset(
    {
        "/",
        "\\",
        "\u2044",  # ⁄ fraction slash
        "\u2215",  # ∕ division slash
        "\u29f8",  # ⧸ big solidus
        "\u29f9",  # ⧹ big reverse solidus
        "\uff0f",  # ／ fullwidth solidus
        "\uff3c",  # ＼ fullwidth reverse solidus
    }
)
_HTTP_URL_RE = re.compile(r"^https?://[^\s]+$", re.IGNORECASE)
_VERSION_TOKEN_RE = re.compile(r"(\d+|\D+)")
_JSON_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")

_TRUE_WORDS = frozenset({"1", "true", "yes", "on", "enable", "enabled"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off", "disable", "disabled", ""})


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> str:
    """把 str / PathLike / bytes 统一成 str；其余类型返回空串（路径用）。"""
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except TypeError:
            return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", "replace")
        except Exception:  # pragma: no cover - 解码不会抛，防御式兜底
            return ""
    if not isinstance(value, str):
        return ""
    return value


def _strip_controls(text: str) -> str:
    """去掉 Unicode 控制/格式/代理/私用/未分配字符，保留可见文本。"""
    if not text:
        return ""
    return "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))


def _clean_text(value: Any, limit: int) -> str:
    """把任意可转文本的值清洗成受长度限制的展示文本（截断去尾空格）。"""
    if isinstance(value, bool):
        text = ""
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            text = ""
        else:
            text = str(value)
    else:
        text = _as_text(value)
    if not text:
        return ""
    text = _strip_controls(text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _require_text(value: Any, label: str, limit: int) -> str:
    text = _clean_text(value, limit)
    if not text:
        raise ValueError(f"{label} 不能为空")
    return text


def _normalize_bool(value: Any, default: bool = True) -> bool:
    """把 UI/JSON 里常见的 true/1/"on" 等写法统一成 bool。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_WORDS:
            return True
        if text in _FALSE_WORDS:
            return False
    return default


def _normalize_priority(value: Any, default: int = DEFAULT_PRIORITY) -> int:
    """priority 必须是整数；bool 按 0/1 处理，其它非法值抛 ValueError。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"priority 必须是整数: {value!r}")
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"priority 必须是整数: {value!r}") from exc


def _normalize_epoch(value: Any) -> int:
    """把 ``now`` 归一化成整数 epoch 秒；None 取当前时间。"""
    if value is None:
        return int(time.time())
    if isinstance(value, bool):
        raise ValueError(f"now 必须是 epoch 数字: {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"now 必须是有限的 epoch 数字: {value!r}")
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"now 必须是 epoch 数字: {value!r}") from exc


def _version_sort_key(version: str) -> Tuple[Tuple[int, int, str], ...]:
    """宽松版本排序键：数字段按数值比较，文本段按小写文本比较。

    ``1.2`` < ``1.10``，``1.9.0`` < ``1.10.0``，``v1`` 与 ``1`` 的先后稳定且
    不抛异常（非数字段也能参与排序）。
    """
    parts: List[Tuple[int, int, str]] = []
    for token in _VERSION_TOKEN_RE.findall(version or ""):
        if token.isdigit():
            parts.append((0, int(token), ""))
        else:
            parts.append((1, 0, token.casefold()))
    return tuple(parts)


def _add_warning(warnings: List[str], message: str) -> None:
    if len(warnings) >= MAX_WARNINGS:
        return
    text = _clean_text(message, MAX_WARNING_TEXT)
    if text:
        warnings.append(text)


# ---------------------------------------------------------------------------
# sanitize_profile_name
# ---------------------------------------------------------------------------


def sanitize_profile_name(name: Any) -> str:
    """把 Profile 名清洗成 1~64 字符的安全展示名。

    规则：

    - 先做 Unicode NFKC 归一化（全角分隔符/字符折成半角）；
    - 删除控制字符、格式字符（含零宽字符 / bidi 覆盖）、路径分隔符
      （``/``、``\\`` 及常见 Unicode 斜杠变体）；
    - 连续空白折叠为一个空格并去首尾空白；
    - 长度截断到 64 字符；
    - 结果为空（或只剩 ``.`` / ``..``）时返回 ``"profile"``。

    该函数永不抛异常，且幂等：``sanitize_profile_name(sanitize_profile_name(x))``
    与 ``sanitize_profile_name(x)`` 相同。
    """
    text = _as_text(name)
    if not text:
        return DEFAULT_PROFILE_NAME
    try:
        text = unicodedata.normalize("NFKC", text)
    except (TypeError, ValueError):  # pragma: no cover - 防御式兜底
        return DEFAULT_PROFILE_NAME
    kept: List[str] = []
    for char in text:
        if unicodedata.category(char).startswith("C"):
            continue
        if char in _PATH_SEPARATOR_CHARS:
            continue
        kept.append(char)
    cleaned = re.sub(r"\s+", " ", "".join(kept)).strip()
    if cleaned in ("", ".", ".."):
        return DEFAULT_PROFILE_NAME
    if len(cleaned) > MAX_PROFILE_NAME:
        cleaned = cleaned[:MAX_PROFILE_NAME].rstrip()
    if cleaned in ("", ".", ".."):
        return DEFAULT_PROFILE_NAME
    return cleaned


# ---------------------------------------------------------------------------
# 文档构造：字段白名单 / 脱敏
# ---------------------------------------------------------------------------


def _is_http_url(value: str) -> bool:
    return bool(value) and _HTTP_URL_RE.match(value) is not None


def _export_source(value: Any) -> Optional[Dict[str, str]]:
    """把 Mod 来源整理成格式约定的 6 字段对象；非法/本地路径来源返回 None。"""
    if not isinstance(value, MappingABC):
        # 旧版 manifest 的 source 是「源目录绝对路径」字符串，绝不能导出。
        return None
    url = _clean_text(value.get("url"), MAX_URL)
    if not url:
        url = _clean_text(value.get("download_url"), MAX_URL)
    if url and not _is_http_url(url):
        # 本地绝对路径 / file: / 其它协议一律清空，避免泄露本机目录。
        url = ""
    source = {
        "kind": _clean_text(value.get("kind"), MAX_KIND),
        "url": url,
        "namespace": _clean_text(value.get("namespace"), MAX_NAMESPACE),
        "name": _clean_text(value.get("name"), MAX_MOD_NAME),
        "version": _clean_text(value.get("version"), MAX_VERSION),
        "community": _clean_text(value.get("community"), MAX_COMMUNITY),
    }
    if not any(source.values()):
        return None
    return source


def _export_dependencies(value: Any) -> List[Any]:
    """依赖列表白名单化：字符串原样清洗保留，对象只保留 id/version/required。"""
    if not isinstance(value, (list, tuple)):
        return []
    dependencies: List[Any] = []
    for item in value:
        if len(dependencies) >= MAX_DEPENDENCIES:
            break
        if isinstance(item, str):
            text = _clean_text(item, MAX_DEPENDENCY_TEXT)
            if text:
                dependencies.append(text)
            continue
        if isinstance(item, MappingABC):
            dependency = {
                "id": _clean_text(item.get("id"), MAX_MOD_ID),
                "version": _clean_text(item.get("version"), MAX_VERSION),
                "required": _normalize_bool(item.get("required"), True),
            }
            if dependency["id"] or dependency["version"]:
                dependencies.append(dependency)
    return dependencies


def _export_metadata(value: Any) -> Optional[Dict[str, Any]]:
    """Meta 信息白名单化：只保留 author/dependencies/loader/kind。"""
    if not isinstance(value, MappingABC):
        return None
    metadata = {
        "author": _clean_text(value.get("author"), MAX_AUTHOR),
        "dependencies": _export_dependencies(value.get("dependencies")),
        "loader": _clean_text(value.get("loader"), MAX_LOADER),
        "kind": _clean_text(value.get("kind"), MAX_KIND),
    }
    if not metadata["author"] and not metadata["dependencies"]:
        if not metadata["loader"] and not metadata["kind"]:
            return None
    return metadata


def _export_mod(mod: MappingABC) -> Dict[str, Any]:
    mod_id = _clean_text(mod.get("id"), MAX_MOD_ID)
    if not mod_id:
        raise ValueError("Mod 缺少 id")
    name = _clean_text(mod.get("name"), MAX_MOD_NAME) or mod_id
    version = _clean_text(mod.get("version"), MAX_VERSION)
    priority = _normalize_priority(mod.get("priority"), DEFAULT_PRIORITY)
    enabled = _normalize_bool(mod.get("enabled"), True)
    return {
        "id": mod_id,
        "name": name,
        "version": version,
        "priority": priority,
        "enabled": enabled,
        "source": _export_source(mod.get("source")),
        "metadata": _export_metadata(mod.get("metadata")),
    }


def build_export_document(
    game_id: Any,
    game_title: Any,
    profile: Any,
    mods: Any,
    *,
    now: Any = None,
    app_version: Any = "",
) -> Dict[str, Any]:
    """构造可分享的 Mod Profile 导出文档（纯内存操作，不写盘）。

    参数
    ----
    game_id:
        游戏稳定 id（必填，去空白后不能为空）。
    game_title:
        游戏展示名（可空；控制字符会被清理并截断）。
    profile:
        ``{"name": str, "mod_ids": [str, ...]}``。只导出 ``mod_ids`` 中列出且确实
        存在于 ``mods`` 里的 Mod；Profile 里已失效（本地已卸载）的 id 会被忽略，
        不抛错。``name`` 经 :func:`sanitize_profile_name` 清洗。
    mods:
        ``[{"id", "name", "version", "priority", "enabled", "source", "metadata"}]``。
        ``mod_manager.list_mods()["items"]`` 可直接传入（多余字段会被忽略）。
        ``source`` 支持结构化来源对象（``kind/url/namespace/name/version/
        community``，``url`` 也兼容 ``download_url``）；旧版 manifest 的字符串
        ``source``（本机绝对路径）不会导出。
    now:
        epoch 秒；``None`` 取当前时间。用于测试确定性。
    app_version:
        生成导出文档的插件版本（如 ``"0.36.0"``）。

    返回
    ----
    顶层键恰好为 ``schema`` / ``game_id`` / ``game_title`` / ``created_at`` /
    ``app_version`` / ``profile`` 的 JSON-safe dict；``profile.mods`` 按
    ``name``（大小写不敏感）→ ``version``（数字段按数值）→ ``id`` 排序。

    异常
    ----
    非法输入（mods 非列表、Mod 缺 id、Mod id 重复、game_id 为空、``mod_ids``
    非列表、导出 Mod 数超过 500、priority 非整数）抛 ``ValueError``。
    """
    gid = _require_text(game_id, "game_id", MAX_GAME_ID)
    title = _clean_text(game_title, MAX_GAME_TITLE)
    created_at = _normalize_epoch(now)
    version = _clean_text(app_version, MAX_APP_VERSION)

    if not isinstance(profile, MappingABC):
        raise ValueError("profile 必须是对象")
    profile_name = sanitize_profile_name(profile.get("name"))
    raw_mod_ids = profile.get("mod_ids")
    if raw_mod_ids is None:
        raw_mod_ids = []
    if not isinstance(raw_mod_ids, (list, tuple)):
        raise ValueError("profile.mod_ids 必须是列表")
    wanted_ids: List[str] = []
    seen_ids = set()
    for raw_id in raw_mod_ids:
        mod_id = _clean_text(raw_id, MAX_MOD_ID)
        if not mod_id or mod_id in seen_ids:
            continue
        seen_ids.add(mod_id)
        wanted_ids.append(mod_id)

    if not isinstance(mods, (list, tuple)):
        raise ValueError("mods 必须是列表")
    mods_by_id: Dict[str, MappingABC] = {}
    for index, mod in enumerate(mods):
        if not isinstance(mod, MappingABC):
            raise ValueError(f"第 {index + 1} 个 Mod 必须是对象")
        mod_id = _clean_text(mod.get("id"), MAX_MOD_ID)
        if not mod_id:
            raise ValueError(f"第 {index + 1} 个 Mod 缺少 id")
        if mod_id in mods_by_id:
            raise ValueError(f"Mod id 重复: {mod_id}")
        mods_by_id[mod_id] = mod

    selected = [mods_by_id[mod_id] for mod_id in wanted_ids if mod_id in mods_by_id]
    if len(selected) > MAX_MODS:
        raise ValueError(f"Mod 数量 {len(selected)} 超过上限 {MAX_MODS}")

    exported = [_export_mod(mod) for mod in selected]
    exported.sort(
        key=lambda item: (
            item["name"].casefold(),
            _version_sort_key(item["version"]),
            item["id"].casefold(),
        )
    )
    return {
        "schema": SCHEMA_VERSION,
        "game_id": gid,
        "game_title": title,
        "created_at": created_at,
        "app_version": version,
        "profile": {"name": profile_name, "mods": exported},
    }


# ---------------------------------------------------------------------------
# 路径 / 文件读写安全工具
# ---------------------------------------------------------------------------


def _coerce_export_path(path: Any) -> str:
    """校验调用方提供的导出路径，返回规范化绝对路径。"""
    raw = _as_text(path)
    if not raw or not raw.strip():
        raise ValueError("path 不能为空")
    if "\x00" in raw:
        raise ValueError("path 不允许包含 NUL 字符")
    if raw.endswith("/") or raw.endswith("\\"):
        raise ValueError("path 不能以路径分隔符结尾")
    parts = [part for part in re.split(r"[\\/]+", raw) if part]
    if ".." in parts:
        raise ValueError("path 不允许包含 '..' 路径段")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        expanded = os.path.abspath(expanded)
    else:
        expanded = os.path.normpath(expanded)
    base = os.path.basename(expanded)
    if not base or base in (".", ".."):
        raise ValueError(f"path 不合法: {raw!r}")
    return expanded


def _ensure_output_dir(parent: str) -> None:
    """确保导出文件父目录存在；新建目录权限为 0700。"""
    if not parent or parent == ".":
        return
    if os.path.lexists(parent):
        if os.path.islink(parent) and not os.path.isdir(parent):
            raise ValueError(f"父路径是失效的符号链接: {parent}")
        if not os.path.isdir(parent):
            raise ValueError(f"父路径不是目录: {parent}")
        return
    created: List[str] = []
    current = parent
    while current and not os.path.lexists(current):
        created.append(current)
        ancestor = os.path.dirname(current)
        if ancestor == current:
            break
        current = ancestor
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"创建导出目录失败: {exc}") from exc
    for directory in created:
        try:
            os.chmod(directory, 0o700)
        except OSError:  # pragma: no cover - 平台差异时保持默认权限
            pass


def _ensure_regular_target(target: str) -> None:
    """目标已存在时必须是普通文件：拒绝符号链接 / 目录 / 设备文件。"""
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"无法检查目标路径: {target} ({exc})") from exc
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        raise ValueError(f"拒绝符号链接目标: {target}")
    if stat.S_ISDIR(mode):
        raise ValueError(f"目标路径是目录: {target}")
    if not stat.S_ISREG(mode):
        raise ValueError(f"目标路径不是普通文件: {target}")


def _fsync_dir(directory: str) -> None:
    """尽力 fsync 目录，保证 rename 落盘（部分平台/文件系统不支持则忽略）。"""
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:  # pragma: no cover - Windows 等平台
        return
    try:
        os.fsync(dir_fd)
    except OSError:  # pragma: no cover - macOS/部分 FS 不支持目录 fsync
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:  # pragma: no cover
            pass


def _serialize_document(doc: MappingABC) -> bytes:
    try:
        text = json.dumps(
            doc,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"doc 不是合法 JSON: {exc}") from exc
    except RecursionError as exc:  # pragma: no cover - 极深结构
        raise ValueError("doc 嵌套过深，无法序列化") from exc
    return (text + "\n").encode("utf-8")


def _atomic_write_bytes(target: str, payload: bytes) -> None:
    """同目录临时文件 + fsync + os.replace 原子写；文件权限 0600。"""
    parent = os.path.dirname(target) or "."
    _ensure_output_dir(parent)
    _ensure_regular_target(target)
    tmp_path = ""
    fd = -1
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX, dir=parent
        )
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):  # pragma: no cover - 平台差异
            pass
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # 替换前再检查一次，避免检查与写入之间目标被换成符号链接。
        _ensure_regular_target(target)
        os.replace(tmp_path, target)
        tmp_path = ""
        try:
            os.chmod(target, 0o600)
        except OSError:  # pragma: no cover - 平台差异
            pass
        _fsync_dir(parent)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(f"写入导出文件失败: {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:  # pragma: no cover
                pass
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:  # pragma: no cover
                pass


def write_export(path: Any, doc: Any) -> Dict[str, Any]:
    """把导出文档原子写入 ``path``，返回 ``{path, size_bytes, sha256}``。

    - ``path`` 必须由调用方提供（不推导默认路径 / 不追加扩展名）；空路径、含
      ``..`` 的路径、符号链接目标、目录目标、非普通文件目标均抛 ``ValueError``；
    - 父目录按需创建，新建目录权限 0700；文件权限 0600；
    - 序列化后超过 1 MiB、``doc`` 非 JSON 对象、包含 NaN/Infinity、含超过 500 个
      Mod 的 Profile 时抛 ``ValueError``；
    - 写入过程使用同目录临时文件 + fsync + ``os.replace``，失败不会留下半截
      目标文件，也不会残留临时文件。
    """
    target = _coerce_export_path(path)
    if not isinstance(doc, MappingABC):
        raise ValueError("doc 必须是 JSON 对象")
    profile = doc.get("profile")
    if isinstance(profile, MappingABC):
        profile_mods = profile.get("mods")
        if isinstance(profile_mods, (list, tuple)) and len(profile_mods) > MAX_MODS:
            raise ValueError(f"Mod 数量 {len(profile_mods)} 超过上限 {MAX_MODS}")
    payload = _serialize_document(doc)
    if len(payload) > MAX_BYTES:
        raise ValueError(
            f"导出文件大小 {len(payload)} 字节超过上限 1MB（{MAX_BYTES} 字节）"
        )
    _atomic_write_bytes(target, payload)
    return {
        "path": target,
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


# ---------------------------------------------------------------------------
# 只读解析
# ---------------------------------------------------------------------------


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"非法 JSON 常量: {value}")


def _decode_document(data: bytes) -> Any:
    if not data:
        raise ValueError("导出文件为空")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("导出文件不是合法 UTF-8") from exc
    if not text.strip():
        raise ValueError("导出文件为空")
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise ValueError(f"导出文件 JSON 损坏: {exc}") from exc
    except RecursionError as exc:
        raise ValueError("导出文件 JSON 嵌套过深") from exc


def _read_export_bytes(path: Any, max_bytes: int) -> bytes:
    """安全读取导出文件：拒绝符号链接/非普通文件，并强制大小上限。"""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise ValueError("max_bytes 必须是正整数")
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须是正整数")
    target = _coerce_export_path(path)
    try:
        info = os.lstat(target)
    except FileNotFoundError as exc:
        raise ValueError(f"导出文件不存在: {target}") from exc
    except OSError as exc:
        raise ValueError(f"无法访问导出文件: {target} ({exc})") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"拒绝符号链接: {target}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"不是普通文件: {target}")
    if info.st_size > max_bytes:
        limit_text = "1MB" if max_bytes == MAX_BYTES else f"{max_bytes} 字节"
        raise ValueError(
            f"导出文件大小 {info.st_size} 字节超过上限 {limit_text}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ValueError(f"无法打开导出文件: {target} ({exc})") from exc
    chunks: List[bytes] = []
    total = 0
    try:
        while True:
            chunk = os.read(fd, _CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"导出文件大小超过上限 {max_bytes} 字节"
                )
            chunks.append(chunk)
    except OSError as exc:
        raise ValueError(f"读取导出文件失败: {target} ({exc})") from exc
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover
            pass
    return b"".join(chunks)


def _read_export_document(path: Any, max_bytes: int = MAX_BYTES) -> Any:
    return _decode_document(_read_export_bytes(path, max_bytes))


def _inspect_created_at(value: Any, warnings: List[str]) -> Any:
    if isinstance(value, bool) or value is None:
        if value is not None:
            _add_warning(warnings, "created_at 不是合法的 epoch 数字")
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _add_warning(warnings, "created_at 不是有限的 epoch 数字")
            return 0
        if value.is_integer():
            return int(value)
        return value
    _add_warning(warnings, "created_at 不是合法的 epoch 数字")
    return 0


def inspect_export(path: Any, *, max_bytes: int = MAX_BYTES) -> Dict[str, Any]:
    """只读检查导出文件，返回摘要；不执行文件内容、不写盘。

    返回键固定为 ``ok`` / ``schema`` / ``game_id`` / ``game_title`` /
    ``profile_name`` / ``mod_count`` / ``created_at`` / ``warnings``。

    以下情况抛 ``ValueError``：路径为空/含 ``..``、文件不存在、符号链接、非普通
    文件、超过 ``max_bytes``、不是 UTF-8、JSON 损坏、JSON 根节点不是对象。

    JSON 合法但结构不完整（schema 不支持、profile/mods 缺失、game_id 缺失、
    Mod 数超过 500 等）时不抛异常，返回 ``ok=False`` 并在 ``warnings`` 中说明。
    """
    data = _read_export_bytes(path, max_bytes)
    doc = _decode_document(data)
    if not isinstance(doc, MappingABC):
        raise ValueError("导出文件根节点必须是 JSON 对象")

    warnings: List[str] = []
    ok = True

    raw_schema = doc.get("schema")
    if isinstance(raw_schema, bool) or not isinstance(raw_schema, int):
        schema = 0
        ok = False
        _add_warning(warnings, "schema 缺失或不是整数")
    else:
        schema = raw_schema
        if schema != SCHEMA_VERSION:
            ok = False
            _add_warning(warnings, f"不支持的 schema: {schema}")

    game_id = _clean_text(doc.get("game_id"), MAX_GAME_ID)
    if not game_id:
        ok = False
        _add_warning(warnings, "game_id 缺失或为空")
    game_title = _clean_text(doc.get("game_title"), MAX_GAME_TITLE)
    if "game_title" not in doc or not isinstance(doc.get("game_title"), str):
        _add_warning(warnings, "game_title 缺失")

    profile_name = DEFAULT_PROFILE_NAME
    raw_profile = doc.get("profile")
    raw_mods: Any = None
    if not isinstance(raw_profile, MappingABC):
        ok = False
        _add_warning(warnings, "profile 缺失或不是对象")
    else:
        raw_name = raw_profile.get("name")
        profile_name = sanitize_profile_name(raw_name)
        if not _clean_text(raw_name, MAX_PROFILE_NAME):
            _add_warning(warnings, "profile.name 缺失或为空，已回退为 profile")
        raw_mods = raw_profile.get("mods")
        if not isinstance(raw_mods, list):
            ok = False
            _add_warning(warnings, "profile.mods 缺失或不是列表")
            raw_mods = None
        elif len(raw_mods) > MAX_MODS:
            ok = False
            _add_warning(
                warnings,
                f"Mod 数量 {len(raw_mods)} 超过上限 {MAX_MODS}",
            )

    mod_count = 0
    if isinstance(raw_mods, list):
        mod_count = len(raw_mods)
        invalid_entries = 0
        seen_ids = set()
        duplicated: List[str] = []
        for item in raw_mods:
            if not isinstance(item, MappingABC):
                invalid_entries += 1
                continue
            mod_id = _clean_text(item.get("id"), MAX_MOD_ID)
            if not mod_id:
                invalid_entries += 1
                continue
            if mod_id in seen_ids:
                if mod_id not in duplicated:
                    duplicated.append(mod_id)
            else:
                seen_ids.add(mod_id)
        if invalid_entries:
            _add_warning(
                warnings,
                f"{invalid_entries} 个 Mod 条目缺少 id，可能无法匹配",
            )
        if duplicated:
            _add_warning(
                warnings,
                f"存在重复 Mod id: {', '.join(duplicated[:5])}",
            )

    created_at = _inspect_created_at(doc.get("created_at"), warnings)
    return {
        "ok": ok,
        "schema": schema,
        "game_id": game_id,
        "game_title": game_title,
        "profile_name": profile_name,
        "mod_count": mod_count,
        "created_at": created_at,
        "warnings": warnings[:MAX_WARNINGS],
    }


# ---------------------------------------------------------------------------
# 导入计划
# ---------------------------------------------------------------------------


def _import_document_mods(document: Any) -> List[Any]:
    """校验导入文档的 schema/profile 结构，返回原始 Mod 条目列表。"""
    if not isinstance(document, MappingABC):
        raise ValueError("导出文档必须是 JSON 对象")
    schema = document.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise ValueError("导出文档缺少合法的 schema")
    if schema != SCHEMA_VERSION:
        raise ValueError(f"不支持的 schema: {schema}")
    profile = document.get("profile")
    if not isinstance(profile, MappingABC):
        raise ValueError("导出文档缺少 profile 对象")
    raw_mods = profile.get("mods")
    if not isinstance(raw_mods, (list, tuple)):
        raise ValueError("导出文档缺少 profile.mods 列表")
    if len(raw_mods) > MAX_MODS:
        raise ValueError(f"Mod 数量 {len(raw_mods)} 超过上限 {MAX_MODS}")
    return list(raw_mods)


def _load_import_input(doc: Any) -> List[Any]:
    if isinstance(doc, MappingABC):
        return _import_document_mods(doc)
    if isinstance(doc, (str, bytes, os.PathLike)):
        return _import_document_mods(_read_export_document(doc))
    raise ValueError("doc 必须是导出文档对象或导出文件路径")


def _normalize_available_mods(
    available_mods: Any, warnings: List[str]
) -> Tuple[List[Dict[str, str]], Dict[str, Dict[str, str]], Dict[str, List[Dict[str, str]]]]:
    raw = available_mods
    if isinstance(raw, MappingABC):
        items = raw.get("items")
        if isinstance(items, (list, tuple)):
            raw = items
        else:
            raise ValueError("available_mods 映射必须包含 items 列表")
    if raw is None:
        raw = []
        _add_warning(warnings, "未提供本地 Mod 列表")
    if not isinstance(raw, (list, tuple)):
        raise ValueError("available_mods 必须是列表")

    local_mods: List[Dict[str, str]] = []
    by_id: Dict[str, Dict[str, str]] = {}
    by_name: Dict[str, List[Dict[str, str]]] = {}
    for index, item in enumerate(raw):
        if not isinstance(item, MappingABC):
            _add_warning(
                warnings, f"本地 Mod 第 {index + 1} 项不是对象，已忽略"
            )
            continue
        mod_id = _clean_text(item.get("id"), MAX_MOD_ID)
        if not mod_id:
            mod_id = _clean_text(item.get("mod_id"), MAX_MOD_ID)
        name = _clean_text(item.get("name"), MAX_MOD_NAME)
        if not name:
            name = _clean_text(item.get("title"), MAX_MOD_NAME)
        version = _clean_text(item.get("version"), MAX_VERSION)
        if not mod_id and not name:
            _add_warning(
                warnings, f"本地 Mod 第 {index + 1} 项缺少 id/name，已忽略"
            )
            continue
        record = {"id": mod_id, "name": name, "version": version}
        if mod_id:
            if mod_id in by_id:
                _add_warning(warnings, f"本地 Mod id 重复: {mod_id}（保留第一个）")
                continue
            by_id[mod_id] = record
        if name:
            by_name.setdefault(name.casefold(), []).append(record)
        local_mods.append(record)
    return local_mods, by_id, by_name


def _normalize_import_entry(
    raw: Any, index: int, warnings: List[str]
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, MappingABC):
        _add_warning(
            warnings, f"导入条目第 {index + 1} 项不是对象，已记为 unknown"
        )
        return None
    entry = {
        "id": _clean_text(raw.get("id"), MAX_MOD_ID),
        "name": _clean_text(raw.get("name"), MAX_MOD_NAME),
        "version": _clean_text(raw.get("version"), MAX_VERSION),
        "priority": DEFAULT_PRIORITY,
        "enabled": _normalize_bool(raw.get("enabled"), True),
    }
    try:
        entry["priority"] = _normalize_priority(
            raw.get("priority"), DEFAULT_PRIORITY
        )
    except ValueError:
        entry["priority"] = DEFAULT_PRIORITY
        _add_warning(
            warnings,
            f"导入条目第 {index + 1} 项 priority 非法，已按 {DEFAULT_PRIORITY} 处理",
        )
    return entry


def _match_import_entry(
    entry: Dict[str, Any],
    by_id: Dict[str, Dict[str, str]],
    by_name: Dict[str, List[Dict[str, str]]],
    warnings: List[str],
) -> Tuple[str, List[Dict[str, str]]]:
    """返回 ``(outcome, local_candidates)``。

    outcome: ``matched`` / ``version_mismatch`` / ``missing``。
    """
    import_id = entry["id"]
    name = entry["name"]
    version = entry["version"]

    if import_id and name:
        local = by_id.get(import_id)
        if local is not None:
            local_name = local["name"]
            if local_name and local_name.casefold() == name.casefold():
                return "matched", [local]
            _add_warning(
                warnings,
                f"条目 id={import_id} 的本地名称与导入名称不一致，改按名称匹配",
            )

    if import_id and not name:
        local = by_id.get(import_id)
        if local is not None:
            _add_warning(
                warnings, f"导入条目缺少 name，已按 id={import_id} 匹配"
            )
            return "matched", [local]
        return "missing", []

    if name:
        candidates = by_name.get(name.casefold(), [])
        if candidates:
            exact = [item for item in candidates if item["version"] == version]
            if len(exact) == 1:
                return "matched", exact
            if len(exact) > 1:
                _add_warning(
                    warnings,
                    f"名称「{name}」+ 版本「{version}」命中 {len(exact)} 个本地 Mod，"
                    f"使用第一个（id={exact[0]['id'] or exact[0]['name']}）",
                )
                return "matched", [exact[0]]
            if len(candidates) == 1:
                return "version_mismatch", candidates
            _add_warning(
                warnings,
                f"名称「{name}」命中 {len(candidates)} 个本地 Mod，且版本都与"
                f"「{version}」不同，需人工确认",
            )
            return "version_mismatch", candidates

    return "missing", []


def plan_import(doc: Any, available_mods: Any = None) -> Dict[str, Any]:
    """根据导出文档与本地 Mod 列表生成导入计划（不应用任何更改）。

    参数
    ----
    doc:
        导出文档 dict（:func:`build_export_document` 的返回值），也兼容直接传
        导出文件路径（str/Path），内部按安全只读方式读取。要求 ``schema`` 为 1，
        且包含 ``profile.mods`` 列表；否则抛 ``ValueError``。
    available_mods:
        本地已安装 Mod 列表 ``[{"id", "name", "version", ...}]``（
        ``mod_manager.list_mods()["items"]`` 可直接传；多余字段忽略）。
        也兼容包含 ``items`` 列表的映射；``None`` 按空列表处理。

    返回
    ----
    JSON-safe dict::

        {
          "matched": [{"import_id", "local_id", "name", "version", "priority"}],
          "missing": [{"name", "version"}],
          "version_mismatch": [{"import_id", "name", "version", "local_id",
                                 "local_version", "matched": false}],
          "unknown": [{"name", "version"}],
          "actions": [{"local_id", "enabled", "priority"}],
          "warnings": [str],
        }

    匹配优先级（每个导入条目独立匹配）：

    1. ``id`` + ``name``（名称大小写不敏感）；
    2. ``name``（大小写不敏感）+ ``version`` 精确相等；
    3. ``name`` 唯一命中（大小写不敏感）：版本不同则记入
       ``version_mismatch``（``matched=false``，**不应用**）；
    4. 以上都没有 → ``missing``；既无 ``id`` 也无 ``name`` → ``unknown``。

    ``matched`` 与 ``actions`` 一一对应且保持文档顺序；重复命中同一本地 Mod 的
    条目会去重并记 warning。``version_mismatch`` / ``unknown`` 中的条目不进入
    ``actions``，调用方只应用 ``actions`` 即可。
    """
    warnings: List[str] = []
    raw_mods = _load_import_input(doc)
    local_mods, by_id, by_name = _normalize_available_mods(
        available_mods, warnings
    )
    if not local_mods:
        _add_warning(warnings, "本地没有可用 Mod，全部导入条目都不会被匹配")

    matched: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    version_mismatch: List[Dict[str, Any]] = []
    unknown: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    used_local_ids = set()

    for index, raw in enumerate(raw_mods):
        entry = _normalize_import_entry(raw, index, warnings)
        if entry is None:
            unknown.append({"name": "", "version": ""})
            continue
        if not entry["id"] and not entry["name"]:
            _add_warning(
                warnings,
                f"导入条目第 {index + 1} 项缺少 id/name，无法识别（unknown）",
            )
            unknown.append({"name": "", "version": entry["version"]})
            continue

        outcome, candidates = _match_import_entry(entry, by_id, by_name, warnings)
        if outcome == "matched":
            local = candidates[0]
            local_id = local["id"]
            if local_id and local_id in used_local_ids:
                _add_warning(
                    warnings,
                    f"导入条目第 {index + 1} 项与前面的条目命中同一本地 Mod"
                    f"（id={local_id}），已去重",
                )
                continue
            if local_id:
                used_local_ids.add(local_id)
            matched.append(
                {
                    "import_id": entry["id"],
                    "local_id": local_id,
                    "name": entry["name"] or local["name"],
                    "version": entry["version"],
                    "priority": entry["priority"],
                }
            )
            actions.append(
                {
                    "local_id": local_id,
                    "enabled": entry["enabled"],
                    "priority": entry["priority"],
                }
            )
        elif outcome == "version_mismatch":
            for local in candidates:
                version_mismatch.append(
                    {
                        "import_id": entry["id"],
                        "name": entry["name"],
                        "version": entry["version"],
                        "local_id": local["id"],
                        "local_version": local["version"],
                        "matched": False,
                    }
                )
        else:
            missing.append(
                {"name": entry["name"], "version": entry["version"]}
            )

    return {
        "matched": matched,
        "missing": missing,
        "version_mismatch": version_mismatch,
        "unknown": unknown,
        "actions": actions,
        "warnings": warnings[:MAX_WARNINGS],
    }
