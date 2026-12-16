"""Service 层纯函数/小工具底座（从 tianyi_service.py 逐步拆出）。

本模块只放无业务状态、可被多个 flow/mixin 复用的 helper；不 import
tianyi_service，避免循环依赖。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import time
from urllib.parse import urlparse
from typing import Any, Dict, Optional

from tianyi_store import TianyiTaskRecord


# 云存档恢复计划逐文件冲突明细上限；冲突总量仍由 conflict_count 报告。
CLOUD_SAVE_RESTORE_CONFLICT_LIMIT = 200


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数。"""
    try:
        return int(value)
    except Exception:
        return default


def _is_within_dir(path: str, base: str) -> bool:
    """判断 path 是否位于 base 目录之内。

    用 `os.path.commonpath` 而不是 `startswith`：后者会把 `/a/bc` 误判为 `/a/b`
    的子路径，也可能被 `../` 逃逸。
    """
    try:
        base_real = os.path.realpath(os.path.expanduser(str(base or "")))
        target_real = os.path.realpath(os.path.expanduser(str(path or "")))
        if not base_real or not target_real:
            return False
        if target_real == base_real:
            return True
        return os.path.commonpath([base_real, target_real]) == base_real
    except Exception:
        return False


def _launch_external(target: str) -> None:
    """用 xdg-open / gio 拉起 URL 或目录（后端与浏览器同一台机器）。"""
    value = str(target or "").strip()
    if not value:
        raise ValueError("目标为空")
    opener = shutil.which("xdg-open")
    if opener:
        command = [opener, value]
    else:
        gio = shutil.which("gio")
        if not gio:
            raise ValueError("当前环境没有 xdg-open/gio，无法拉起到外部程序")
        command = [gio, "open", value]
    subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _task_to_view(task: TianyiTaskRecord) -> Dict[str, Any]:
    """转换任务展示结构。"""
    return {
        "task_id": task.task_id,
        "game_id": task.game_id,
        "game_title": task.game_title,
        "file_name": task.file_name,
        "status": task.status,
        "progress": round(float(task.progress), 2),
        "speed": int(task.speed),
        "error_reason": task.error_reason,
        "install_status": task.install_status,
        "install_message": task.install_message,
        "installed_path": task.installed_path,
        "post_processed": bool(task.post_processed),
        "platform": str(getattr(task, "platform", "pc") or "pc"),
        "file_size": int(getattr(task, "file_size", 0) or 0),
        "created_at": int(getattr(task, "created_at", 0) or 0),
        "group_id": str(getattr(task, "group_id", "") or ""),
        "group_total": int(getattr(task, "group_total", 0) or 0),
        "provider": str(getattr(task, "provider", "tianyi") or "tianyi"),
        "updated_at": task.updated_at,
    }


def _runtime_arch_name() -> str:
    """运行时目录使用的架构名。"""
    machine = str(platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return machine


def _tail_text(path: str, limit: int = 200) -> str:
    """读取文本文件末尾若干行。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except Exception:
        return ""
    return "".join(lines[-max(1, int(limit)) :])


_REDACT_PATTERN = re.compile(
    r"(?i)\b(cookie|authorization|token|access_token|refresh_token|sessionkey|accesstoken|client_secret|secret|uid|pwd|randsk|bduss|stoken|ptoken|bdstoken|sign)\b(\s*[=:]\s*)([^\s;，,]+)"
)


def _write_private_file(path: str, data: bytes) -> None:
    """写 0600 文件（诊断包可能含路径/错误信息）。"""
    with open(path, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _redact_text(text: str) -> str:
    """脱敏：替换 HOME 路径与 cookie/token 类键值。"""
    value = str(text or "")
    home = os.path.expanduser("~")
    if home and home != "/":
        value = value.replace(home, "~")
    return _REDACT_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", value)


def _describe_exception(exc: BaseException) -> str:
    """异常文本为空（如 TimeoutError）时至少记录类型，避免日志只有冒号。"""
    name = type(exc).__name__
    text = str(exc).strip()
    return f"{name}: {text}" if text else name


def _provider_error_detail(exc: BaseException) -> Dict[str, Any]:
    """提取网盘接口异常的结构化 code/stage（文案已脱敏），供任务诊断展示。

    兼容两类异常：带 ``diagnostics`` 的 service 异常（TianyiApiError）与
    带 ``code``/``stage`` 属性的客户端异常（QuarkApiError / BaiduApiError /
    XunleiApiError）。
    """
    diagnostics = getattr(exc, "diagnostics", None)
    diag = dict(diagnostics) if isinstance(diagnostics, dict) else {}
    raw_code = getattr(exc, "code", None)
    if raw_code is None:
        raw_code = diag.get("code")
    if raw_code is None:
        raw_code = diag.get("errno")
    code: Optional[Any]
    if isinstance(raw_code, bool) or raw_code is None:
        code = None
    elif isinstance(raw_code, (int, str)):
        code = raw_code
    else:
        code = str(raw_code)

    stage = str(getattr(exc, "stage", "") or diag.get("stage") or "").strip()
    detail: Dict[str, Any] = {"message": _redact_text(str(exc))[:300]}
    if code is not None:
        detail["code"] = code
    if stage:
        detail["stage"] = stage
    provider = str(diag.get("provider") or "").strip()
    if provider:
        detail["provider"] = provider
    return detail


def _now_wall_ts() -> int:
    """返回当前 wall-clock 秒级时间戳。"""
    return int(time.time())


_TIANYI_SHARE_HOSTS = {"cloud.189.cn", "h5.cloud.189.cn", "api.cloud.189.cn"}


def _is_tianyi_share_url(url: str) -> bool:
    """只接受天翼云盘的分享链接，避免本地页面把任意 URL 塞进下载链路。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = str(parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in _TIANYI_SHARE_HOSTS:
        return True
    return host.endswith(".189.cn")


_BAIDU_SHARE_HOSTS = {"pan.baidu.com", "yun.baidu.com", "eyun.baidu.com"}


def _is_baidu_share_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = str(parsed.hostname or "").strip().lower()
    return any(host == candidate or host.endswith("." + candidate) for candidate in _BAIDU_SHARE_HOSTS)


_QUARK_SHARE_HOSTS = {"pan.quark.cn", "www.pan.quark.cn", "quark.cn", "www.quark.cn"}


def _is_quark_share_url(url: str) -> bool:
    """只接受夸克网盘分享链接（pan.quark.cn/s/<pwd_id>）。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = str(parsed.hostname or "").strip().lower()
    if not host:
        return False
    return host in _QUARK_SHARE_HOSTS or host.endswith(".pan.quark.cn")


_XUNLEI_SHARE_HOSTS = {"pan.xunlei.com", "www.pan.xunlei.com"}


def _is_xunlei_share_url(url: str) -> bool:
    """只接受迅雷网盘分享链接（pan.xunlei.com/s/<share_id>）。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = str(parsed.hostname or "").strip().lower()
    if host not in _XUNLEI_SHARE_HOSTS:
        return False
    parts = [part for part in (parsed.path or "").split("/") if part.strip()]
    return len(parts) >= 2 and parts[0].lower() == "s"


def _share_provider(url: str) -> str:
    if _is_tianyi_share_url(url):
        return "tianyi"
    if _is_baidu_share_url(url):
        return "baidu"
    if _is_quark_share_url(url):
        return "quark"
    if _is_xunlei_share_url(url):
        return "xunlei"
    return ""


class ArchiveRepairScheduled(RuntimeError):
    """归档校验失败后已安排重新下载，调用方不应把任务标记为已处理。"""


class InstallRetryable(RuntimeError):
    """下载文件仍在收尾：保持任务未处理，稍后自动重试安装。"""


def _dir_size_bytes(path: str) -> int:
    """递归统计目录大小（符号链接不跟随），失败时返回已统计部分。"""
    root = str(path or "").strip()
    if not root or not os.path.isdir(root):
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            file_path = os.path.join(dirpath, name)
            try:
                if os.path.islink(file_path):
                    continue
                total += max(0, int(os.path.getsize(file_path)))
            except Exception:
                continue
    return total


def _format_size_bytes(size_bytes: int) -> str:
    """将字节数格式化为易读文本。"""
    value = float(max(0, int(size_bytes or 0)))
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = units[0]
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            break
        value /= 1024.0
    if unit == "B":
        return f"{int(value)} {unit}"
    return f"{value:.2f} {unit}"


def _disk_free_bytes(path: str) -> int:
    """获取目标目录所在分区的可用空间。"""
    target = os.path.realpath(os.path.expanduser(str(path or "").strip()))
    if not target:
        raise ValueError("目录无效")
    os.makedirs(target, exist_ok=True)
    usage = shutil.disk_usage(target)
    return int(usage.free)


def _is_terminal(status: str) -> bool:
    """判断任务是否终态。"""
    return status in {"complete", "error", "removed"}


class LocalWebNotReadyError(RuntimeError):
    """本地网页未就绪异常，附带结构化诊断信息。"""

    def __init__(self, message: str, *, reason: str, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.reason = str(reason or "local_web_not_ready")
        self.diagnostics = diagnostics or {}


def _format_hours_value(hours_value: Any) -> str:
    """把小时数格式化为可读文本。"""
    try:
        value = float(hours_value)
    except Exception:
        value = 0.0
    if value <= 0:
        return "-"
    rounded = round(value, 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{int(round(rounded))} 小时"
    return f"{rounded:.1f} 小时"


def _format_playtime_seconds(total_seconds: int) -> str:
    """将累计游玩秒数格式化为可读文本。"""
    seconds = max(0, int(total_seconds or 0))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours} 小时 {minutes} 分钟"
    if minutes > 0:
        return f"{minutes} 分钟"
    return "0 分钟"
