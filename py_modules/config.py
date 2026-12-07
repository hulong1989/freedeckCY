# config.py - freedeckCY 配置与日志

import base64
import logging
import os
import tempfile
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path

# 日志默认路径：SteamOS/Linux 上 /tmp 一定存在；日志可能含分享令牌/会话片段，
# 实际打开时固定 0600 + O_NOFOLLOW（见 _PrivateRotatingFileHandler）。
DEFAULT_LOG_FILE = "/tmp/freedeckcy.log"


def _default_log_candidates() -> list[str]:
    """返回默认日志路径候选。

    Windows 上通常没有 /tmp，此时追加系统临时目录作为候选；其余平台只认
    DEFAULT_LOG_FILE。这里只给候选，不创建任何目录。
    """
    candidates = [DEFAULT_LOG_FILE]
    if os.name == "nt":
        fallback = os.path.join(tempfile.gettempdir(), "freedeckcy.log")
        if fallback not in candidates:
            candidates.append(fallback)
    return candidates


def _normalize_log_file(raw: str) -> str | None:
    """展开 ~、规范化为绝对路径，并做基础校验；非法时返回 None。"""
    if not raw or "\x00" in raw:
        return None
    try:
        expanded = os.path.expanduser(raw)
        normalized = os.path.normpath(expanded)
    except Exception:
        return None
    if not normalized or "\x00" in normalized:
        return None
    return normalized


def _is_usable_log_file(path: str) -> bool:
    """日志路径必须绝对、父目录已存在且是目录，且目标不是目录/符号链接/设备。

    绝不替用户创建目录；已存在的符号链接、目录、FIFO 等非普通文件一律拒绝，
    避免 setup_logger 跟随链接或向目录追加内容。
    """
    if not os.path.isabs(path):
        return False
    parent = os.path.dirname(path)
    if not parent or not os.path.basename(path):
        return False
    try:
        if not os.path.isdir(parent):
            return False
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path):
                return False
    except (OSError, ValueError):
        return False
    return True


def resolve_log_file(env: Mapping[str, str] | None = None) -> str:
    """解析日志路径（v0.37.0：支持 FREEDECKCY_LOG_FILE 环境变量）。

    语义：
      - 读 FREEDECKCY_LOG_FILE，strip 后为空则走默认；
      - 支持 ~ 展开；
      - 拒绝 NUL、相对路径、父目录不存在或不是目录的路径（不创建目录）；
      - Windows 上默认 /tmp 缺失时退回系统临时目录；
      - 依次返回第一个可用候选；全部不可用时返回默认候选，由 setup_logger
        打开失败后退回 stderr。
    """
    source = os.environ if env is None else env
    raw = str(source.get("FREEDECKCY_LOG_FILE") or "").strip()
    candidates: list[str] = []
    if raw:
        candidates.append(raw)
    candidates.extend(_default_log_candidates())
    for candidate in candidates:
        normalized = _normalize_log_file(candidate)
        if normalized is None or not _is_usable_log_file(normalized):
            continue
        return normalized
    # 没有任何可用候选（例如 /tmp 与系统临时目录都不存在）：返回默认候选本身，
    # 不在这里抛错，也不创建目录；setup_logger 会退化为 stderr。
    fallback = _normalize_log_file(_default_log_candidates()[-1])
    return fallback if fallback is not None else DEFAULT_LOG_FILE


# 实际生效的日志路径：导入时解析一次；测试可 monkeypatch config.LOG_FILE。
LOG_FILE = resolve_log_file()


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """轮转日志始终用 0600 创建，避免新日志文件按 umask 变成 0644。

    额外用 O_NOFOLLOW：/tmp 是全用户可写的，别人可以预先放一个
    `/tmp/freedeckcy.log -> ~/.bashrc` 之类的符号链接，让以本用户身份运行的
    插件把日志追加进任意文件；遇到符号链接直接拒绝打开（setup_logger 会退回
    stderr，不影响功能也不跟随链接）。
    """

    def _open(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.baseFilename, flags, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding)


def setup_logger() -> logging.Logger:
    """初始化日志器（带轮转，避免日志文件无限增长）。

    日志路径取 config.LOG_FILE（已按 FREEDECKCY_LOG_FILE 解析），轮转
    5 MB x 3；目录不存在/不可写时退回 stderr。
    """
    logger = logging.getLogger("freedeckcy")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "[%(asctime)s | %(filename)s:%(lineno)s:%(funcName)s] %(levelname)s: %(message)s"
    )
    handler: logging.Handler
    try:
        handler = _PrivateRotatingFileHandler(
            LOG_FILE,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        # 只有文件处理器真的打开成功后才收紧权限：打开失败（例如 /tmp 下被放了
        # 符号链接）时退化为 stderr，绝不能对链接目标执行 chmod。
        # 日志可能含分享令牌/会话片段，固定 0600，避免同机其他用户读取。
        # 用 handler.baseFilename（真正打开的路径）而不是模块级 LOG_FILE，避免
        # 打开后路径被替换/规范化差异导致误改其它文件。
        try:
            os.chmod(getattr(handler, "baseFilename", LOG_FILE), 0o600)
        except Exception:
            pass
    except Exception:
        # 只读环境等场景退化到 stderr，至少不丢日志。
        handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    # 不向 root logger 传播，避免和 Decky 自己的日志配置互相覆盖。
    logger.propagate = False
    return logger


logger = setup_logger()
logger.setLevel(logging.INFO)

# 路径配置
HOME_DIR = str(Path.home())
DOWNLOADS_DIR = str(Path.home() / "Downloads")
SHARE_DIR = str(Path.home() / ".local" / "share")
DECKY_SEND_DIR = os.path.join(SHARE_DIR, "freedeckCY")
# 内置目录服务器：地址编码存放，设置页不显示；用户填写 catalog_url 后覆盖。
# 也可通过 FREEDECKCY_CATALOG_CSV_URL 环境变量覆盖。
_BUILTIN_CATALOG_KEY = b"freedeckcy-v1"
_BUILTIN_CATALOG_DATA = "DgYRFV5KTFpUSANEAFNcVlVKUVNRW0kVTh4FExEECAoERQAKWw=="


def _decode_builtin_catalog_url() -> str:
    try:
        raw = base64.b64decode(_BUILTIN_CATALOG_DATA)
        key = _BUILTIN_CATALOG_KEY
        return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(raw)).decode("utf-8")
    except Exception:
        return ""


def _default_catalog_url() -> str:
    override = str(os.environ.get("FREEDECKCY_CATALOG_CSV_URL", "") or "").strip()
    return override or _decode_builtin_catalog_url()


DEFAULT_CATALOG_CSV_URL = _default_catalog_url()

# 服务配置
# 仅监听回环地址，禁止局域网访问。
DEFAULT_SERVER_HOST = "127.0.0.1"
DEFAULT_SERVER_PORT = 59271
PORT_CHECK_RETRIES = 5
PORT_CHECK_RETRY_DELAY = 0.3
PORT_RELEASE_TIMEOUT = 5.0

# 后台维护间隔（秒）：下载进度同步与安装补做，不依赖前端轮询。
MAINTENANCE_INTERVAL_SECONDS = 8.0

# 设置键
SETTINGS_KEY = "freedeckcy_settings"
SETTING_RUNNING = "running"
SETTING_PORT = "port"
SETTING_DOWNLOAD_DIR = "download_dir"
