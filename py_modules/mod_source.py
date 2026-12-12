"""mod_source.py - Mod 来源 URL 解析核心（纯 stdlib、离线、不下载）。

本模块把用户提供的 Mod 下载链接解析成可安全下载的规范地址，供「从 URL 安装
Mod」流程使用。它只做字符串解析与安全校验，**不联网、不下载、不做 DNS 解析**，
也不触碰文件系统，可在任意 Python 3.10+ 环境独立单元测试。

支持的链接
----------
1. Thunderstore 社区页面（``kind="thunderstore"``）::

       https://thunderstore.io/c/<community>/p/<namespace>/<name>/
       https://thunderstore.io/c/<community>/p/<namespace>/<name>/versions/<version>/

2. Thunderstore 旧版包页面（``kind="thunderstore"``）::

       https://thunderstore.io/package/<namespace>/<name>/
       https://thunderstore.io/package/<namespace>/<name>/versions/<version>/

3. Thunderstore 下载页（``kind="thunderstore"``）::

       https://thunderstore.io/package/download/<namespace>/<name>/<version>/

   页面链接会推导下载地址
   ``https://thunderstore.io/package/download/<ns>/<name>/<version>/``。
   页面路径不带版本时按 ``latest`` 处理，并在 ``warnings`` 里说明。

4. 任意 https 的 ``.zip`` 直链（``kind="direct"``）：query 允许且保留
   （签名参数可能必需），fragment 丢弃。

5. GameBanana（香蕉网）文件下载链接（``kind="direct"``）::

       https://gamebanana.com/dl/<file_id>

   下载地址通常 302 到 CDN；服务端下载阶段会逐跳校验。文件名未知，统一按
   ``gamebanana-<file_id>.zip`` 命名（安装链路按内容魔数识别真实格式）。

6. Nexus Mods（N 网）下载直链（``kind="direct"``）::

       https://cf-files.nexusmods.com/cdn/<...>/<file>.zip?md5=...
       https://supporter-files.nexus-cdn.com/<...>/<file>.7z?...

   N 网 Premium 直链只允许 ``*.nexusmods.com`` / ``*.nexus-cdn.com``，且路径
   必须是压缩包（zip / 7z / rar / tar 等）；query 保留（签名参数必需）。普通
   其他域名的 https ``.zip`` 直链仍走第 4 条规则，行为不变。

``www.thunderstore.io`` 视为 ``thunderstore.io`` 并规范化；Thunderstore 图案
只在 ``thunderstore.io`` 主机上生效，避免其它域名伪造 Thunderstore 路径。
``www.gamebanana.com`` 同样视为 ``gamebanana.com``。

返回结构
--------
:func:`parse_source_url` 返回 JSON-safe dict（13 个键，任何情况下都存在）::

    {
      "ok": bool,
      "kind": "thunderstore" | "direct" | "invalid",
      "normalized": str,        # 输入链接的规范化形态
      "download_url": str,      # 实际可下载地址（invalid 时为空）
      "page_url": str,          # 展示用页面地址（直链为空）
      "host": str,              # 小写 ASCII 主机名（invalid 时为空）
      "filename": str,          # 安全文件名（Thunderstore 为 <ns>-<name>-<version>.zip）
      "namespace": str,
      "name": str,
      "version": str,           # Thunderstore 版本；未指定时为 "latest"
      "community": str,
      "warnings": list[str],    # 非致命提示（如 latest 版本）
      "error": str,             # 失败原因；成功时为 ""
    }

字段语义：
- ``normalized``：输入 URL 自身的规范化形态（去 fragment、去默认 :443 端口、
  host 小写/IDNA、Thunderstore 重建为规范形式）。direct 保留 query。
- ``page_url``：Thunderstore 页面地址；下载页输入会反推旧版 ``/package/`` 页面
  （服务端 302 到对应社区页），直链没有页面概念，返回 ""。
- ``namespace`` / ``name`` / ``community``：仅 Thunderstore 链接有值，
  direct / invalid 为空串。
- ``warnings``：例如页面链接未指定版本 → 按 latest 处理；显式 latest → 实际
  版本以服务端重定向/元数据为准。列表只含 str。

安全策略
--------
只允许 https，并拒绝：

- ``http`` / ``javascript:`` / ``file:`` / ``data:`` 等一切非 https 协议；
- 带用户名/密码（userinfo）的链接；
- 非 443 端口（显式写 ``:443`` 允许并规范化掉）；
- ``localhost``、``*.localhost``、``*.local`` / ``*.localdomain`` / ``*.internal``
  / ``*.home.arpa`` / ``*.lan`` 等本地保留域名；
- 私有 / 回环 / 链路本地 / 组播 / 保留 IP 字面量：覆盖 IPv4 短写（``127.1``）、
  八进制 / 十六进制变体（``0177.0.0.1`` / ``0x7f000001``）、``100.64.0.0/10``
  运营商 NAT 段、IPv4-mapped IPv6（``::ffff:127.0.0.1``）等。公网 IP 字面量
  （如 ``8.8.8.8``）允许。**只做字面检查，不做 DNS 解析**；
- 超长（``MAX_URL_LENGTH`` 默认 2048 字符）、含空白/控制字符/反斜杠、路径含
  空段 / ``.`` / ``..`` / 编码路径分隔符（``%2F`` / ``%5C``）的链接；
- 主机名不合法（空标签、超长标签、非法字符、IDNA 编码失败）。

``allow_hosts`` 只做额外的域名白名单，**不改变**上述安全规则；传入空集合表示
拒绝所有主机；匹配「精确 host」或「子域」（``thunderstore.io`` 匹配
``thunderstore.io`` 与 ``*.thunderstore.io``）。默认不强制域名，任何 https
公网主机 + ``.zip`` 均可。

``filename`` 由 URL path basename 解码后清洗：去掉控制/格式字符与 Windows 非法
字符、路径分隔符、首尾空格点，Windows 保留名（CON/NUL/COM1…）加 ``_`` 前缀，
并按 ``MAX_FILENAME_LENGTH`` 截断（保留扩展名）。:func:`sanitize_filename`
也公开导出，便于调用方清洗服务端 Content-Disposition 提供的文件名。

所有函数都不联网、不抛网络异常；:func:`parse_source_url` 对任何 URL 输入都
返回结果 dict 而不抛异常（仅当 ``allow_hosts`` 参数本身类型非法时抛
``TypeError``，属于调用方配置错误）。
"""

from __future__ import annotations

import ipaddress
import logging
import re
import unicodedata
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote, urlparse, urlunparse

logger = logging.getLogger("freedeckcy.mod_source")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "GAMEBANANA_HOST",
    "KIND_DIRECT",
    "KIND_INVALID",
    "KIND_THUNDERSTORE",
    "LATEST_VERSION",
    "MAX_FILENAME_LENGTH",
    "MAX_URL_LENGTH",
    "NEXUS_DOWNLOAD_HOSTS",
    "THUNDERSTORE_DOWNLOAD_BASE",
    "THUNDERSTORE_HOST",
    "download_url_from_thunderstore",
    "is_allowed_url",
    "parse_source_url",
    "sanitize_filename",
    "source_key",
    "thunderstore_page_url",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

KIND_THUNDERSTORE = "thunderstore"
"""Thunderstore 页面 / 下载页链接。"""

KIND_DIRECT = "direct"
"""任意 https 的 .zip 直链。"""

KIND_INVALID = "invalid"
"""无法安全解析 / 不允许的链接。"""

LATEST_VERSION = "latest"
"""Thunderstore 未指定版本时使用的下载版本占位符。"""

THUNDERSTORE_HOST = "thunderstore.io"
"""Thunderstore 规范主机名。"""

THUNDERSTORE_DOWNLOAD_BASE = "https://thunderstore.io/package/download"
"""Thunderstore 下载路径前缀（不含末尾斜杠）。"""

GAMEBANANA_HOST = "gamebanana.com"
"""GameBanana（香蕉网）规范主机名。"""

_GAMEBANANA_DOWNLOAD_BASE = "https://gamebanana.com/dl"
"""GameBanana 文件下载路径前缀（不含末尾斜杠）。"""

_GAMEBANANA_HOSTS = frozenset({GAMEBANANA_HOST, "www." + GAMEBANANA_HOST})
_GAMEBANANA_FILE_ID_RE = re.compile(r"^\d{1,20}$")
"""GameBanana 文件 ID：纯数字，长度受限（防止构造超长路径）。"""

NEXUS_DOWNLOAD_HOSTS = ("nexusmods.com", "nexus-cdn.com")
"""N 网下载直链允许的域名后缀（匹配裸域与 ``*.nexusmods.com`` / ``*.nexus-cdn.com``）。"""

_NEXUS_ARCHIVE_SUFFIXES = (
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".tgz",
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
)
"""N 网 Premium 直链允许的压缩包后缀（按路径判断，实际格式由下载链路识别）。"""

_THUNDERSTORE_HOSTS = frozenset({THUNDERSTORE_HOST, "www." + THUNDERSTORE_HOST})
_ALLOWED_PORT = 443

MAX_URL_LENGTH = 2048
"""允许解析的 URL 最大字符数（含末尾，不含首尾空白）。"""

MAX_FILENAME_LENGTH = 200
"""清洗后文件名最大字符数（截断时尽量保留扩展名）。"""

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
"""C0 / DEL / C1 控制字符（原始 URL 文本里出现即拒绝）。"""

_SLUG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
"""Thunderstore namespace / name / community 允许的字符（ASCII、不以点开头）。"""

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}$")
"""Thunderstore 版本号允许的字符（semver 风格 + latest）。"""

_NUMERIC_HOST_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.[0-9]+)*$")
"""疑似 IPv4 数字写法的主机名（含短写 / 八进制 / 十六进制变体）。"""

_WINDOWS_ILLEGAL_RE = re.compile(r'[<>:"|?*]')
"""Windows 文件名非法字符（路径分隔符另行处理）。"""

_PRIVATE_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
    ".lan",
)
"""本地保留 / 内部使用的域名后缀（字面检查，不做 DNS）。"""

_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
"""Windows 设备保留名（作为文件名 stem 时加前缀）。"""


# ---------------------------------------------------------------------------
# 结果构造：保证 13 个键永远存在且 JSON-safe
# ---------------------------------------------------------------------------


def _invalid(error: str) -> Dict[str, Any]:
    """构造统一失败结果（所有字符串字段为空，error 为可读原因）。"""
    return {
        "ok": False,
        "kind": KIND_INVALID,
        "normalized": "",
        "download_url": "",
        "page_url": "",
        "host": "",
        "filename": "",
        "namespace": "",
        "name": "",
        "version": "",
        "community": "",
        "warnings": [],
        "error": error,
    }


def _success(
    kind: str,
    *,
    normalized: str,
    download_url: str,
    page_url: str,
    host: str,
    filename: str,
    namespace: str = "",
    name: str = "",
    version: str = "",
    community: str = "",
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """构造统一成功结果。"""
    return {
        "ok": True,
        "kind": kind,
        "normalized": normalized,
        "download_url": download_url,
        "page_url": page_url,
        "host": host,
        "filename": filename,
        "namespace": namespace,
        "name": name,
        "version": version,
        "community": community,
        "warnings": list(warnings) if warnings else [],
        "error": "",
    }


# ---------------------------------------------------------------------------
# 文件名清洗
# ---------------------------------------------------------------------------


def _is_strippable_char(char: str) -> bool:
    """控制 / 格式 / 代理 / 私用 / 未分配字符：无法安全出现在文件名里。"""
    return unicodedata.category(char).startswith("C")


def _truncate_filename(text: str, max_length: int) -> str:
    """按字符数截断，尽量保留最后一个短扩展名（如 .zip）。"""
    if max_length <= 0 or len(text) <= max_length:
        return text
    stem, separator, extension = text.rpartition(".")
    if separator and stem and 0 < len(extension) <= 16:
        room = max_length - len(extension) - 1
        if room > 0:
            shortened = stem[:room].rstrip(" .")
            if shortened:
                return shortened + "." + extension
    truncated = text[:max_length].rstrip(" .")
    return truncated


def _sanitize_decoded_name(text: str, *, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """清洗「已经 percent-decode 过」的单段文件名；非法/为空时返回 ""。"""
    if not isinstance(text, str):
        return ""
    cleaned = "".join(char for char in text if not _is_strippable_char(char))
    cleaned = _WINDOWS_ILLEGAL_RE.sub("_", cleaned)
    cleaned = cleaned.strip()
    cleaned = cleaned.strip(".").strip()
    if not cleaned or cleaned in (".", ".."):
        return ""
    cleaned = _truncate_filename(cleaned, max_length)
    if not cleaned:
        return ""
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    return cleaned if cleaned.strip(" .") else ""


def sanitize_filename(value: Any, *, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """把任意来源的文件名清洗成安全的单段文件名（公开辅助函数）。

    - bytes 按 UTF-8 解码（非法字节替换）；``None`` / 非字符串按空处理；
    - 先 percent-decode（``%20`` 等），再按 ``/`` 与 ``\\`` 取 basename，
      避免 ``../`` 或绝对路径注入；
    - 去掉控制字符 / Unicode 格式字符（含 RTL override）、Windows 非法字符；
    - 去掉首尾空格与点（Windows 会静默截断尾点）、保留名加 ``_`` 前缀；
    - 超长时按 ``max_length`` 截断并尽量保留扩展名。

    返回空串表示无法得到安全文件名，调用方应自行回退（如 ``"mod.zip"``）。
    """
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "replace")
    elif value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    text = unquote(text)
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    return _sanitize_decoded_name(text, max_length=max_length)


# ---------------------------------------------------------------------------
# 主机名 / IP 字面量 / allow_hosts
# ---------------------------------------------------------------------------


def _canonical_host(raw_host: str) -> str:
    """小写 + 去尾点 + IDNA 归一为 ASCII；非法时返回 ""。"""
    host = raw_host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return ""
    if ":" in host:  # IPv6 字面量（parsed.hostname 已去方括号）
        return host
    host = host.rstrip(".")
    if not host:
        return ""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return ""


def _is_globally_routable(address: Any) -> bool:
    """字面 IP 是否公网可路由（IPv4-mapped IPv6 递归检查）。"""
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return _is_globally_routable(mapped)
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    return bool(address.is_global)


def _inspect_ip_literal(host: str, *, ipv6: bool) -> str:
    """检查 IP 字面量主机；安全返回 ""，否则返回错误文案。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if ipv6:
            return "链接主机名是无效的 IPv6 地址"
        return "链接主机名是不明确的数字地址，已拒绝"
    if not _is_globally_routable(address):
        return "链接指向本机或私有地址，已拒绝"
    return ""


def _inspect_host(host: str) -> str:
    """检查规范化后的主机名；安全返回 ""，否则返回错误文案。"""
    if not host:
        return "链接主机名不合法"
    if ":" in host:  # IPv6
        return _inspect_ip_literal(host, ipv6=True)
    if host == "localhost" or host.endswith(".localhost"):
        return "链接指向本机地址（localhost），已拒绝"
    for suffix in _PRIVATE_HOST_SUFFIXES:
        if host.endswith(suffix):
            return "链接指向本地或内部保留域名，已拒绝"
    if _NUMERIC_HOST_RE.match(host):
        return _inspect_ip_literal(host, ipv6=False)
    if len(host) > 253:
        return "链接主机名过长"
    labels = host.split(".")
    for label in labels:
        if not label or len(label) > 63:
            return "链接主机名不合法"
        if label.startswith("-") or label.endswith("-"):
            return "链接主机名不合法"
        for char in label:
            if char.isalnum() or char in "-_":
                continue
            return "链接主机名不合法"
    return ""


def _allow_entry_host(entry: str) -> str:
    """把 allow_hosts 的单个条目归一成小写 ASCII host；无法识别返回 ""。"""
    text = entry.strip().lower()
    if not text:
        return ""
    if text.startswith("*."):
        text = text[2:]
    if "://" in text:
        try:
            text = urlparse(text).hostname or ""
        except ValueError:
            return ""
    else:
        text = text.split("/", 1)[0]
        if text.startswith("["):
            end = text.find("]")
            text = text[1:end] if end > 0 else ""
        else:
            label, separator, maybe_port = text.rpartition(":")
            if separator and maybe_port.isdigit():
                text = label
    return _canonical_host(text)


def _normalize_allow_hosts(allow_hosts: Any) -> Optional[Tuple[str, ...]]:
    """归一化 allow_hosts；None 表示不限制，空集合表示拒绝所有主机。"""
    if allow_hosts is None:
        return None
    if isinstance(allow_hosts, str):
        entries: List[Any] = [allow_hosts]
    elif isinstance(allow_hosts, Mapping):
        entries = list(allow_hosts.keys())
    else:
        try:
            entries = list(allow_hosts)
        except TypeError as exc:
            raise TypeError("allow_hosts 必须是 None、字符串或域名可迭代对象") from exc
    normalized: List[str] = []
    for entry in entries:
        if not isinstance(entry, str):
            raise TypeError("allow_hosts 的每一项都必须是字符串域名")
        host = _allow_entry_host(entry)
        if host:
            normalized.append(host)
    return tuple(normalized)


def _host_allowed(host: str, allowed: Tuple[str, ...]) -> bool:
    """精确 host 或子域匹配。"""
    for item in allowed:
        if host == item or host.endswith("." + item):
            return True
    return False


# ---------------------------------------------------------------------------
# URL path / 规范化 / URL 构造
# ---------------------------------------------------------------------------


def _path_parts(path: str) -> Optional[List[str]]:
    """把 URL path 切成 percent-decode 后的段；可疑路径返回 None。"""
    if "//" in path:  # 空段（双斜杠）：不同 HTTP 客户端归一化行为不一致
        return None
    segments = path.split("/")
    start = 0
    end = len(segments)
    while start < end and segments[start] == "":
        start += 1
    while end > start and segments[end - 1] == "":
        end -= 1
    parts: List[str] = []
    for raw in segments[start:end]:
        if raw == "":  # 中间空段（//）
            return None
        decoded = unquote(raw)
        if not decoded:
            return None
        if "/" in decoded or "\\" in decoded:  # 编码的路径分隔符
            return None
        if _CONTROL_RE.search(decoded):  # 编码后的控制字符（%00 / %0A 等）
            return None
        if decoded in (".", ".."):
            return None
        parts.append(decoded)
    return parts


def _format_netloc(host: str, port: Optional[int]) -> str:
    """重建 netloc（IPv6 补方括号；默认 443 端口不显示）。"""
    shown = f"[{host}]" if ":" in host else host
    if port is not None and port != _ALLOWED_PORT:
        shown += f":{port}"
    return shown


def _download_url(namespace: str, name: str, version: str) -> str:
    """构造 Thunderstore 下载地址（参数必须已通过组件校验）。"""
    return f"{THUNDERSTORE_DOWNLOAD_BASE}/{namespace}/{name}/{version}/"


def _page_url(namespace: str, name: str, version: str, community: str) -> str:
    """构造 Thunderstore 页面地址；version 为空或 latest 时不带版本路径。"""
    if community:
        base = f"https://{THUNDERSTORE_HOST}/c/{community}/p/{namespace}/{name}/"
    else:
        base = f"https://{THUNDERSTORE_HOST}/package/{namespace}/{name}/"
    if version and version.lower() != LATEST_VERSION:
        base += f"versions/{version}/"
    return base


def _component_text(value: Any) -> str:
    """把组件参数转成去首尾空白的 str；非字符串返回 ""。"""
    return value.strip() if isinstance(value, str) else ""


def _clean_slug(value: Any) -> Optional[str]:
    """校验并返回 namespace / name / community；非法返回 None。"""
    text = _component_text(value)
    return text if _SLUG_RE.match(text) else None


def _looks_like_zip(parts: List[str], path: str) -> bool:
    """path 是否以 .zip 结尾（decoded、大小写不敏感，且不以斜杠结尾）。"""
    if not parts or path.endswith("/"):
        return False
    return "/".join(parts).lower().endswith(".zip")


def _looks_like_archive(parts: List[str], path: str) -> bool:
    """path 是否以受支持的压缩包后缀结尾（zip / 7z / rar / tar 等）。"""
    if not parts or path.endswith("/"):
        return False
    return "/".join(parts).lower().endswith(_NEXUS_ARCHIVE_SUFFIXES)


def _is_nexus_download_host(host: str) -> bool:
    """host 是否 N 网下载 CDN（裸域或子域）。"""
    text = str(host or "").strip().lower().rstrip(".")
    if not text:
        return False
    for suffix in NEXUS_DOWNLOAD_HOSTS:
        if text == suffix or text.endswith("." + suffix):
            return True
    return False


# ---------------------------------------------------------------------------
# Thunderstore 解析
# ---------------------------------------------------------------------------


def _make_thunderstore_fields(
    *,
    namespace: str,
    name: str,
    version: str,
    explicit: bool,
    community: str,
    form: str,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """校验 Thunderstore 组件并打包成内部字段；失败返回 (None, 错误文案)。"""
    if not _SLUG_RE.match(namespace):
        return None, "Thunderstore 链接的 namespace 不合法"
    if not _SLUG_RE.match(name):
        return None, "Thunderstore 链接的 name 不合法"
    if community and not _SLUG_RE.match(community):
        return None, "Thunderstore 链接的 community 不合法"
    if explicit and not _VERSION_RE.match(version):
        return None, "Thunderstore 链接的版本号不合法"
    return (
        {
            "namespace": namespace,
            "name": name,
            "version": version,
            "explicit": explicit,
            "community": community,
            "form": form,
        },
        "",
    )


def _match_thunderstore(parts: List[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """匹配 Thunderstore 路径。

    返回 ``(fields, error)``：
    - fields 非 None：识别成功；
    - fields None 且 error == ""：不是 Thunderstore 路径；
    - fields None 且 error 非空：看起来是 Thunderstore 链接但格式不合法。
    """
    if not parts or parts[0] not in ("c", "package"):
        return None, ""

    if parts[0] == "c":
        if len(parts) < 5 or parts[2] != "p":
            return None, "无法识别的 Thunderstore 链接格式（应为 /c/<community>/p/<namespace>/<name>/）"
        community, namespace, name = parts[1], parts[3], parts[4]
        if len(parts) == 5:
            return _make_thunderstore_fields(
                namespace=namespace,
                name=name,
                version="",
                explicit=False,
                community=community,
                form="page",
            )
        if len(parts) == 7 and parts[5] == "versions":
            return _make_thunderstore_fields(
                namespace=namespace,
                name=name,
                version=parts[6],
                explicit=True,
                community=community,
                form="page",
            )
        return None, "无法识别的 Thunderstore 链接格式（版本路径应为 /versions/<version>/）"

    # parts[0] == "package"
    if len(parts) >= 2 and parts[1] == "download":
        if len(parts) == 4:
            return None, (
                "Thunderstore 下载链接缺少版本号"
                "（应为 /package/download/<namespace>/<name>/<version>/）"
            )
        if len(parts) != 5:
            return None, (
                "无法识别的 Thunderstore 下载链接格式"
                "（应为 /package/download/<namespace>/<name>/<version>/）"
            )
        return _make_thunderstore_fields(
            namespace=parts[2],
            name=parts[3],
            version=parts[4],
            explicit=True,
            community="",
            form="download",
        )
    if len(parts) == 3:
        return _make_thunderstore_fields(
            namespace=parts[1],
            name=parts[2],
            version="",
            explicit=False,
            community="",
            form="page",
        )
    if len(parts) == 5 and parts[3] == "versions":
        return _make_thunderstore_fields(
            namespace=parts[1],
            name=parts[2],
            version=parts[4],
            explicit=True,
            community="",
            form="page",
        )
    return None, "无法识别的 Thunderstore 链接格式（应为 /package/<namespace>/<name>/）"


def _build_thunderstore_result(fields: Dict[str, Any]) -> Dict[str, Any]:
    """由匹配到的 Thunderstore 字段构造成功结果。"""
    namespace = fields["namespace"]
    name = fields["name"]
    community = fields["community"]
    explicit = fields["explicit"]
    version = fields["version"] if explicit else LATEST_VERSION
    warnings: List[str] = []
    if not explicit:
        warnings.append(
            "页面链接未指定版本，下载链接按 latest 处理；实际版本以服务端重定向/元数据为准"
        )
    elif version.lower() == LATEST_VERSION:
        warnings.append("链接版本为 latest，实际版本以服务端重定向/元数据为准")

    download_url = _download_url(namespace, name, version)
    page_version = "" if version.lower() == LATEST_VERSION else version
    if fields["form"] == "download":
        normalized = download_url
        page_url = _page_url(namespace, name, page_version, "")
    else:
        page_url = _page_url(namespace, name, page_version, community)
        normalized = page_url

    filename = sanitize_filename(f"{namespace}-{name}-{version}.zip") or "mod.zip"
    return _success(
        KIND_THUNDERSTORE,
        normalized=normalized,
        download_url=download_url,
        page_url=page_url,
        host=THUNDERSTORE_HOST,
        filename=filename,
        namespace=namespace,
        name=name,
        version=version,
        community=community,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# GameBanana 下载链接解析
# ---------------------------------------------------------------------------


def _match_gamebanana(parts: List[str]) -> Tuple[int, str]:
    """匹配 GameBanana 文件下载路径。

    返回 ``(file_id, error)``：``file_id`` 非 0 表示识别成功；``file_id == 0``
    且 ``error == ""`` 表示不是 GameBanana 下载路径；``error`` 非空表示看起来
    是 GameBanana 下载链接但格式不合法。
    """
    if not parts or parts[0] != "dl":
        return 0, ""
    if len(parts) != 2:
        return 0, "无法识别的 GameBanana 下载链接格式（应为 /dl/<file_id>）"
    raw_id = parts[1]
    if not _GAMEBANANA_FILE_ID_RE.match(raw_id):
        return 0, "GameBanana 下载链接的文件 ID 不合法"
    return int(raw_id), ""


def _build_gamebanana_result(file_id: int) -> Dict[str, Any]:
    """由 GameBanana 文件 ID 构造 direct 成功结果。"""
    download_url = f"{_GAMEBANANA_DOWNLOAD_BASE}/{int(file_id)}"
    filename = sanitize_filename(f"gamebanana-{int(file_id)}.zip") or "mod.zip"
    return _success(
        KIND_DIRECT,
        normalized=download_url,
        download_url=download_url,
        page_url="",
        host=GAMEBANANA_HOST,
        filename=filename,
        warnings=["GameBanana 下载链接将按压缩包内容识别格式（zip / 7z / rar）"],
    )


def _build_nexus_result(
    parsed: Any,
    host: str,
    parts: List[str],
    port: Optional[int],
) -> Dict[str, Any]:
    """由已通过安全检查的 N 网下载直链构造 direct 成功结果。

    N 网 Premium 直链可能指向 zip / 7z / rar 等格式，文件名取 URL 最后一段；
    安装链路会按压缩包内容魔数识别真实格式，并逐跳校验重定向地址。
    """
    basename = parts[-1] if parts else ""
    filename = sanitize_filename(basename)
    if not filename:
        return _invalid("无法从 N 网链接解析出安全的文件名")
    normalized = urlunparse(
        ("https", _format_netloc(host, port), parsed.path, parsed.params, parsed.query, "")
    )
    return _success(
        KIND_DIRECT,
        normalized=normalized,
        download_url=normalized,
        page_url="",
        host=host,
        filename=filename,
        warnings=["N 网下载直链将按压缩包内容识别格式（zip / 7z / rar）"],
    )


# ---------------------------------------------------------------------------
# 直链解析
# ---------------------------------------------------------------------------


def _build_direct_result(
    parsed: Any,
    host: str,
    parts: List[str],
    port: Optional[int],
) -> Dict[str, Any]:
    """由已通过安全检查的 .zip 直链构造成功结果。"""
    if not _looks_like_zip(parts, parsed.path):
        return _invalid("仅支持 https .zip 直链")
    basename = parts[-1]
    extension = basename[-4:]
    safe_stem = _sanitize_decoded_name(basename[:-4])
    if not safe_stem:
        return _invalid("无法从链接解析出安全的文件名")
    filename = _sanitize_decoded_name(safe_stem + extension)
    if not filename:
        return _invalid("无法从链接解析出安全的文件名")
    normalized = urlunparse(
        ("https", _format_netloc(host, port), parsed.path, parsed.params, parsed.query, "")
    )
    return _success(
        KIND_DIRECT,
        normalized=normalized,
        download_url=normalized,
        page_url="",
        host=host,
        filename=filename,
    )


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def parse_source_url(
    url: Any,
    *,
    allow_direct: bool = True,
    allow_hosts: Any = None,
) -> Dict[str, Any]:
    """解析 Mod 来源 URL（不联网、不下载、不做 DNS 解析）。

    :param url: 用户提供的链接（``str``；其它类型返回 invalid 结果）。
    :param allow_direct: 是否允许任意 https ``.zip`` 直链；``False`` 时直链
        返回 invalid（Thunderstore 链接不受影响）。
    :param allow_hosts: 可选域名白名单（``None`` 不限制；集合/列表/字符串；
        空集合表示拒绝所有主机）。条目支持 ``example.com`` / ``*.example.com``
        / ``example.com:443`` / ``https://example.com/`` 写法；匹配精确 host
        与子域，不改变其它安全规则。
    :returns: 13 键 JSON-safe dict，见模块 docstring。
    :raises TypeError: 仅当 ``allow_hosts`` 参数类型非法（调用方配置错误）。
    """
    allowed_hosts = _normalize_allow_hosts(allow_hosts)

    if not isinstance(url, str):
        return _invalid("链接必须是字符串")
    text = url.strip()
    if not text:
        return _invalid("链接为空")
    if len(text) > MAX_URL_LENGTH:
        return _invalid(f"链接过长（超过 {MAX_URL_LENGTH} 字符）")
    if _CONTROL_RE.search(text):
        return _invalid("链接包含控制字符")
    if any(char.isspace() for char in text):
        return _invalid("链接包含空白字符（请使用已编码的 URL）")
    if "\\" in text:
        return _invalid("链接包含反斜杠")

    try:
        parsed = urlparse(text)
    except ValueError:
        return _invalid("无法解析链接")

    scheme = (parsed.scheme or "").lower()
    if scheme == "http":
        return _invalid("仅支持 https 链接（拒绝 http）")
    if scheme != "https":
        return _invalid("不支持的链接协议（仅允许 https）")

    if parsed.username is not None or parsed.password is not None:
        return _invalid("链接不允许包含用户名或密码")
    try:
        port = parsed.port
    except ValueError:
        return _invalid("链接端口无效")
    if port is not None and port != _ALLOWED_PORT:
        return _invalid("链接端口必须是 443")

    raw_host = parsed.hostname
    if not raw_host:
        return _invalid("链接缺少主机名")
    host = _canonical_host(raw_host)
    if not host:
        return _invalid("链接主机名不合法")
    host_error = _inspect_host(host)
    if host_error:
        return _invalid(host_error)
    if allowed_hosts is not None and not _host_allowed(host, allowed_hosts):
        return _invalid(f"链接域名不在允许列表内（{host}）")

    parts = _path_parts(parsed.path)
    if parts is None:
        return _invalid("链接路径包含空段、点段或编码的路径分隔符")

    if host in _THUNDERSTORE_HOSTS:
        fields, error = _match_thunderstore(parts)
        if error:
            return _invalid(error)
        if fields is not None:
            return _build_thunderstore_result(fields)
        if _looks_like_zip(parts, parsed.path):
            if not allow_direct:
                return _invalid("当前设置不允许直接链接（allow_direct=False）")
            return _build_direct_result(parsed, host, parts, port)
        return _invalid("无法识别的 Thunderstore 链接格式")

    if host in _GAMEBANANA_HOSTS:
        file_id, error = _match_gamebanana(parts)
        if error:
            return _invalid(error)
        if file_id:
            if not allow_direct:
                return _invalid("当前设置不允许直接链接（allow_direct=False）")
            return _build_gamebanana_result(file_id)
        if _looks_like_zip(parts, parsed.path):
            if not allow_direct:
                return _invalid("当前设置不允许直接链接（allow_direct=False）")
            return _build_direct_result(parsed, host, parts, port)
        return _invalid("仅支持 GameBanana 文件下载链接（/dl/<file_id>）或 https .zip 直链")

    if _is_nexus_download_host(host):
        if _looks_like_archive(parts, parsed.path):
            if not allow_direct:
                return _invalid("当前设置不允许直接链接（allow_direct=False）")
            return _build_nexus_result(parsed, host, parts, port)
        return _invalid(
            "仅支持 N 网文件下载直链（路径需以 .zip / .7z / .rar / .tar 等压缩包后缀结尾）"
        )

    if _looks_like_zip(parts, parsed.path):
        if not allow_direct:
            return _invalid("当前设置不允许直接链接（allow_direct=False）")
        return _build_direct_result(parsed, host, parts, port)

    return _invalid("仅支持 Thunderstore / GameBanana / Nexus Mods 下载链接或 https .zip 直链")


def is_allowed_url(url: Any) -> bool:
    """URL 是否安全可处理（等价于 :func:`parse_source_url` 的 ``ok``）。

    使用默认策略：允许 https ``.zip`` 直链、不限制域名（但仍拒绝 http /
    userinfo / 非 443 端口 / localhost / 私有 IP / 超长等）。不联网。
    """
    return bool(parse_source_url(url).get("ok"))


def source_key(url: Any) -> str:
    """稳定去重键（不联网）。

    - 非法 / 不可处理链接返回 ``""``；
    - Thunderstore：``"thunderstore:<ns>/<name>/<version>"``（均小写），
      页面链接与对应下载页链接得到同一个 key；
    - direct：``"direct:<host><path>"``（host 小写，忽略 query/fragment）。
    """
    result = parse_source_url(url)
    if not result.get("ok"):
        return ""
    kind = result["kind"]
    if kind == KIND_THUNDERSTORE:
        return "thunderstore:{}/{}/{}".format(
            result["namespace"].lower(),
            result["name"].lower(),
            result["version"].lower() or LATEST_VERSION,
        )
    if kind == KIND_DIRECT:
        try:
            parsed = urlparse(result["normalized"])
        except ValueError:  # pragma: no cover - normalized 来自自己构造，理论不可达
            return ""
        path = parsed.path + (f";{parsed.params}" if parsed.params else "")
        return "direct:{}{}".format((parsed.hostname or "").lower(), path)
    return ""  # pragma: no cover - 目前 kind 只有两种


def thunderstore_page_url(
    namespace: Any,
    name: Any,
    version: Any = "",
    community: Any = "",
) -> str:
    """构造 Thunderstore 页面 URL；组件非法时返回 ""。

    - ``community`` 非空 → ``/c/<community>/p/<namespace>/<name>/`` 形式，
      否则用旧版 ``/package/<namespace>/<name>/`` 形式；
    - ``version`` 为空 / ``latest`` 时不带 ``/versions/`` 路径。
    """
    namespace_slug = _clean_slug(namespace)
    name_slug = _clean_slug(name)
    if namespace_slug is None or name_slug is None:
        return ""
    community_slug = ""
    community_text = _component_text(community)
    if community_text:
        community_slug = _clean_slug(community_text) or ""
        if not community_slug:
            return ""
    version_text = _component_text(version)
    if version_text and version_text.lower() != LATEST_VERSION:
        if not _VERSION_RE.match(version_text):
            return ""
        page_version = version_text
    else:
        page_version = ""
    return _page_url(namespace_slug, name_slug, page_version, community_slug)


def download_url_from_thunderstore(namespace: Any, name: Any, version: Any) -> str:
    """构造 Thunderstore 下载 URL；组件非法时返回 ""。

    ``version`` 为空 / ``None`` / ``latest`` 时使用 ``latest``。
    """
    namespace_slug = _clean_slug(namespace)
    name_slug = _clean_slug(name)
    if namespace_slug is None or name_slug is None:
        return ""
    version_text = _component_text(version)
    if not version_text or version_text.lower() == LATEST_VERSION:
        version_text = LATEST_VERSION
    elif not _VERSION_RE.match(version_text):
        return ""
    return _download_url(namespace_slug, name_slug, version_text)
