"""任务域：下载任务持久化/恢复/隔离/刷新与 RPC 操作。

从 tianyi_service.TianyiService 拆出的任务域（P0 渐进拆分，阶段 4A）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from aria2_manager import (
    ARIA2_DEFAULT_USER_AGENT,
    Aria2Error,
    build_download_headers,
)
from quark_client import QUARK_REFERER, QUARK_UA
from xunlei_client import XUNLEI_REFERER, XUNLEI_UA
from service_common import (
    _describe_exception,
    _format_size_bytes,
    _is_terminal,
    _now_wall_ts,
    _provider_error_detail,
    _redact_text,
    _safe_int,
    _task_to_view,
)
from tianyi_client import fetch_access_token, fetch_download_url, probe_resume_support
from tianyi_store import TianyiTaskRecord

TASK_RETENTION_SECONDS = 7 * 24 * 3600

TASK_SYNC_ERROR_THRESHOLD = 5

BAIDU_DOWNLOAD_REFERER = "https://pan.baidu.com/disk/home"
BAIDU_DOWNLOAD_USER_AGENT = "pan.baidu.com"

_ARIA2_STATUS_CODE_RE = re.compile(
    r"(?i)(?:status\s*=\s*|http(?:/\d(?:\.\d)?)?\s+)(\d{3})\b"
)
_ARIA2_BARE_STATUS_RE = re.compile(r"\b(400|401|403)\b")


def _is_direct_url_expiry_error(error_code: Any, error_message: Any) -> bool:
    """aria2 的失败是否像直链过期/鉴权失效（400/401/403），值得自动换链一次。

    aria2 对 401 报 errorCode=24 / "Authorization failed."；对 400/403 报
    errorCode=22 / "The response status is not successful. status=403"。
    404、磁盘满、网络错误等不在此列，避免无意义地重取直链。
    """
    code = _safe_int(error_code, 0)
    text = str(error_message or "").strip()
    if not text:
        return code == 24
    lowered = text.lower()
    if "authorization failed" in lowered or code == 24:
        return True
    match = _ARIA2_STATUS_CODE_RE.search(text)
    if match:
        return int(match.group(1)) in {400, 401, 403}
    match = _ARIA2_BARE_STATUS_RE.search(text)
    if match:
        return int(match.group(1)) in {400, 401, 403}
    return False


def _provider_download_request_options(
    provider: str,
    *,
    tianyi_cookie: str = "",
    baidu_cookie: str = "",
    quark_cookie: str = "",
) -> Dict[str, str]:
    """按 provider 给出 aria2 下载请求的 cookie/referer/user_agent。

    必须与 ``install_flow._create_tasks_from_plan`` 的首次建任务参数保持一致，
    否则重取直链时（Range 探测 / changeUri / addUri）会带错身份信息。
    """
    if provider == "baidu":
        return {
            "cookie": baidu_cookie,
            "referer": BAIDU_DOWNLOAD_REFERER,
            "user_agent": BAIDU_DOWNLOAD_USER_AGENT,
        }
    if provider == "baidu_openapi":
        return {
            "cookie": "",
            "referer": BAIDU_DOWNLOAD_REFERER,
            "user_agent": BAIDU_DOWNLOAD_USER_AGENT,
        }
    if provider == "quark":
        return {
            "cookie": quark_cookie,
            "referer": QUARK_REFERER,
            "user_agent": QUARK_UA,
        }
    if provider == "xunlei":
        return {
            "cookie": "",
            "referer": XUNLEI_REFERER,
            "user_agent": XUNLEI_UA,
        }
    return {
        "cookie": tianyi_cookie,
        "referer": "https://cloud.189.cn/",
        "user_agent": ARIA2_DEFAULT_USER_AGENT,
    }


def _task_download_out_name(task: Any) -> str:
    """aria2 addUri 的 ``out``：相对 download_dir 的路径（兼容文件夹分享的子目录）。"""
    file_name = str(getattr(task, "file_name", "") or "").strip()
    download_dir = str(getattr(task, "download_dir", "") or "").strip()
    local_path = str(getattr(task, "local_path", "") or "").strip()
    if download_dir and not local_path and file_name:
        local_path = os.path.join(download_dir, file_name)
    if download_dir and local_path:
        try:
            root = os.path.realpath(os.path.expanduser(download_dir))
            rel = os.path.relpath(os.path.realpath(os.path.expanduser(local_path)), root)
        except Exception:
            rel = ""
        if (
            rel
            and rel not in {".", ".."}
            and not rel.startswith(".." + os.sep)
            and not os.path.isabs(rel)
        ):
            return rel.replace(os.sep, "/")
    return file_name


class TasksFlowMixin:
    """任务队列编排；由 TianyiService 继承。"""

    def _tasks_persist_signature(self, tasks: Sequence[TianyiTaskRecord]) -> tuple:
        """任务列表的持久化指纹，用于避免后台维护每轮都重写 state.json。"""
        return tuple(
            (
                task.task_id,
                task.status,
                round(float(task.progress or 0.0), 2),
                int(task.speed or 0),
                task.error_reason,
                task.install_status,
                task.install_message,
                bool(task.post_processed),
                task.installed_path,
                int(task.updated_at or 0),
            )
            for task in tasks
        )

    def _task_local_path(self, task: TianyiTaskRecord) -> str:
        """任务最终落盘路径（兼容旧记录里 local_path 为空的情况）。"""
        local_path = str(task.local_path or "").strip()
        if not local_path:
            local_path = os.path.join(str(task.download_dir or "").strip(), str(task.file_name or "").strip())
        if not local_path:
            return ""
        return os.path.realpath(os.path.expanduser(local_path))

    def _file_matches_expected_size(self, task: TianyiTaskRecord) -> bool:
        """文件是否已存在且大小与资源记录一致（用于重启后判定“其实已下完”）。"""
        expected = max(0, _safe_int(task.file_size, 0))
        path = self._task_local_path(task)
        if expected <= 0 or not path or not os.path.isfile(path):
            return False
        try:
            return int(os.path.getsize(path)) == expected
        except Exception:
            return False

    def _verify_downloaded_file(self, task: TianyiTaskRecord) -> Tuple[bool, str]:
        """下载完整性校验：按资源记录的文件大小比对实际落盘大小。"""
        expected = max(0, _safe_int(task.file_size, 0))
        if expected <= 0:
            return True, ""
        path = self._task_local_path(task)
        if not path or not os.path.isfile(path):
            return False, "下载文件缺失"
        try:
            actual = int(os.path.getsize(path))
        except Exception as exc:
            return False, f"无法读取下载文件大小: {exc}"
        if actual != expected:
            return False, (
                f"文件大小校验失败：期望 {_format_size_bytes(expected)}，实际 {_format_size_bytes(actual)}；"
                "文件可能不完整，请移除任务后重新下载"
            )
        return True, ""

    async def _try_recover_task(self, task: TianyiTaskRecord) -> bool:
        """aria2 丢失会话后，按文件路径重新认领任务并更新 gid。"""
        path = self._task_local_path(task)
        if not path:
            return False
        if self._aria2_path_index is None:
            index: Dict[str, Dict[str, Any]] = {}
            try:
                downloads = await self.aria2.list_downloads()
            except Exception as exc:
                config.logger.warning("aria2 list_downloads failed: %s", exc)
                downloads = []
            for item in downloads:
                if not isinstance(item, dict):
                    continue
                for file_item in list(item.get("files") or []):
                    if not isinstance(file_item, dict):
                        continue
                    raw_path = str(file_item.get("path", "") or "").strip()
                    if raw_path:
                        index[os.path.realpath(raw_path)] = item
            self._aria2_path_index = index
        item = self._aria2_path_index.get(path)
        if item is None:
            return False
        new_gid = str(item.get("gid", "") or "").strip()
        if not new_gid or new_gid == task.gid:
            return False
        config.logger.info(
            "Recovered aria2 gid for task %s: %s -> %s", task.task_id, task.gid, new_gid
        )
        task.gid = new_gid
        task.updated_at = _now_wall_ts()
        self._task_sync_misses.pop(task.task_id, None)
        return True

    def _quarantine_download_file(self, task: TianyiTaskRecord, reason: str = "bad") -> str:
        """把损坏/过期的半成品文件挪到一边，避免 aria2 继续续传垃圾数据。"""
        path = self._task_local_path(task)
        if not path or not os.path.isfile(path):
            return ""
        target = f"{path}.freedeckcy-{reason}-{_now_wall_ts()}"
        try:
            os.replace(path, target)
        except Exception as exc:
            config.logger.warning("隔离下载文件失败 task=%s: %s", task.task_id, exc)
            return ""
        for suffix in (".aria2",):
            try:
                if os.path.exists(f"{path}{suffix}"):
                    os.replace(f"{path}{suffix}", f"{target}{suffix}")
            except Exception:
                pass
        config.logger.info("已隔离下载文件 task=%s -> %s", task.task_id, target)
        return target

    async def _readd_task_download(self, task: TianyiTaskRecord, *, consume_attempt: bool = True) -> bool:
        """重新获取直链并恢复下载。

        - gid 还在时优先 `aria2.changeUri` 原地换链，保留进度；
        - 否则重新 addUri（`continue=true` 可续传）；
        - aria2 报控制文件缺失时，隔离半成品后再试一次。

        每个任务每个进程默认只尝试一次，避免接口异常时在刷新循环里反复请求。
        """
        provider = str(task.provider or "tianyi").strip().lower() or "tianyi"
        file_id = str(task.file_id or "").strip()
        share_ctx = task.share_ctx if isinstance(task.share_ctx, dict) else {}
        cookie = str(self.store.login.cookie or "").strip()
        quark_cookie = str(self.store.quark_login.cookie or "").strip()
        baidu_cookie = str(self.store.baidu_login.cookie or "").strip()
        if provider == "tianyi":
            if str(task.share_id or "").strip() == "" or file_id == "" or not cookie:
                return False
        elif provider == "quark":
            # 不在这里提前因 Cookie 为空返回：交给 _fetch_quark_direct_url 抛出
            # stage=quark_login 的明确诊断，用户才能在任务诊断里看到“重新登录夸克”。
            if not file_id or not share_ctx:
                return False
        elif provider == "xunlei":
            # 迅雷公开分享可匿名重取直链，不需要登录态；私有分享由取链失败后的诊断提示补充凭据。
            if not file_id or not share_ctx:
                return False
        elif not file_id or not share_ctx:
            return False
        if consume_attempt:
            if int(self._readd_attempts.get(task.task_id, 0)) >= 1:
                return False
            self._readd_attempts[task.task_id] = 1

        try:
            if provider == "baidu":
                # 与首次建任务保持一致：百度网页链路需要用文件名推导 /FreedeckTmp
                # 的转存路径；异步 transfer 没有返回 to 时缺了它会产生“缺少目标路径”。
                direct_url = await self._fetch_baidu_web_direct_url(
                    share_ctx, file_id, str(task.file_name or "")
                )
            elif provider == "baidu_openapi":
                direct_url = await self._fetch_baidu_direct_url(share_ctx, file_id)
            elif provider == "quark":
                direct_url = await self._fetch_quark_direct_url(
                    share_ctx, file_id, str(task.file_name or "")
                )
            elif provider == "xunlei":
                direct_url = await self._fetch_xunlei_direct_url(
                    share_ctx, file_id, str(task.file_name or "")
                )
            else:
                access_token = await fetch_access_token(cookie)
                direct_url = await fetch_download_url(
                    cookie, access_token, str(task.share_id or ""), file_id
                )
        except Exception as exc:
            # 记录结构化错误（code/stage/脱敏文案）供面板任务诊断展示。
            detail = _provider_error_detail(exc)
            if detail and isinstance(task.share_ctx, dict):
                detail.setdefault("provider", provider)
                task.share_ctx["last_error"] = detail
                task.updated_at = _now_wall_ts()
            config.logger.warning("重新获取直链失败 task=%s: %s", task.task_id, _redact_text(str(exc))[:300])
            return False

        if provider == "quark":
            # 取链期间可能发生夸克 Cookie 轮换（__puus）并已写回 store；必须在构造
            # Range 探测/changeUri/addUri 的请求参数前重读最新 Cookie，否则新直链会
            # 继续带旧 __puus（401/403）。迅雷 aria2 下载不用 Authorization，无需处理。
            quark_cookie = str(self.store.quark_login.cookie or "").strip()
        request_options = _provider_download_request_options(
            provider,
            tianyi_cookie=cookie,
            baidu_cookie=baidu_cookie,
            quark_cookie=quark_cookie,
        )

        # 恢复/换链前先探测 Range 支持：不支持时不做无效续传，直接清掉半成品重下。
        resume_ok = True
        resume_detail = "no partial data"
        partial_bytes = 0
        local_path = self._task_local_path(task)
        if local_path and os.path.isfile(local_path):
            try:
                partial_bytes = max(0, int(os.path.getsize(local_path)))
            except OSError:
                partial_bytes = 0
        if partial_bytes > 0 or float(task.progress or 0.0) > 0:
            probe_headers: Dict[str, str] = {}
            for header_key, option_key in (
                ("Cookie", "cookie"),
                ("Referer", "referer"),
                ("User-Agent", "user_agent"),
            ):
                option_value = str(request_options.get(option_key) or "").strip()
                if option_value:
                    probe_headers[header_key] = option_value
            resume_ok, resume_detail = await probe_resume_support(direct_url, probe_headers)
            if resume_ok:
                config.logger.info("resume supported task=%s: %s", task.task_id, resume_detail)
            else:
                config.logger.warning(
                    "resume unsupported task=%s (%s, partial=%s bytes); restart from scratch",
                    task.task_id,
                    resume_detail,
                    partial_bytes,
                )

        # 1) 原地换链：gid 与已下载进度都不丢
        if resume_ok and str(task.gid or "").strip():
            try:
                # aria2.changeUri 只换 URL，不更新 addUri 时传入的 header。
                # 重新登录/换 Cookie 后必须先刷新 header，否则仍用旧 Cookie 请求新直链。
                update_headers = getattr(self.aria2, "update_request_headers", None)
                if callable(update_headers):
                    await update_headers(
                        task.gid,
                        build_download_headers(
                            cookie=str(request_options.get("cookie") or ""),
                            referer=str(request_options.get("referer") or ""),
                            user_agent=str(request_options.get("user_agent") or ""),
                        ),
                    )
                await self.aria2.replace_uri(task.gid, direct_url)
                config.logger.info("Refreshed direct url in place for task %s (gid=%s)", task.task_id, task.gid)
                task.status = "waiting"
                task.speed = 0
                task.error_reason = ""
                task.updated_at = _now_wall_ts()
                self._task_sync_misses.pop(task.task_id, None)
                return True
            except Exception as exc:
                config.logger.info("replace_uri 失败，回退 addUri task=%s: %s", task.task_id, exc)

        # 2) 重新加入下载
        split = max(1, min(64, int(self.store.settings.split_count or 16)))
        add_kwargs = {
            "direct_url": direct_url,
            "cookie": str(request_options.get("cookie") or ""),
            "download_dir": str(task.download_dir or "").strip(),
            "out_name": _task_download_out_name(task),
            "split": split,
            "referer": str(request_options.get("referer") or ""),
            "user_agent": str(request_options.get("user_agent") or ""),
        }
        if not resume_ok:
            # 线路不支持 Range：隔离半成品，让 aria2 从 0 开始，避免续传卡死。
            quarantined = self._quarantine_download_file(task, "noresume")
            if quarantined:
                task.progress = 0.0
        try:
            gid = await self.aria2.add_uri(**add_kwargs)
        except Exception as exc:
            message = str(exc or "").lower()
            if "control file" in message or "truncated" in message:
                quarantined = self._quarantine_download_file(task, "stale")
                if not quarantined:
                    return False
                try:
                    gid = await self.aria2.add_uri(**add_kwargs)
                except Exception as retry_exc:
                    config.logger.warning("隔离后重新加入仍失败 task=%s: %s", task.task_id, retry_exc)
                    return False
            else:
                config.logger.warning("重新加入下载失败 task=%s: %s", task.task_id, exc)
                return False

        config.logger.info("Re-added aria2 download for task %s (gid=%s)", task.task_id, gid)
        task.gid = gid
        task.status = "waiting"
        task.progress = 0.0
        task.speed = 0
        task.error_reason = ""
        task.updated_at = _now_wall_ts()
        self._task_sync_misses.pop(task.task_id, None)
        return True

    async def refresh_tasks(self, sync_aria2: bool = True, persist: bool = True) -> List[Dict[str, Any]]:
        """刷新任务列表并同步状态（与创建任务串行，避免旧快照覆盖新任务）。"""
        async with self._refresh_lock:
            return await self._refresh_tasks_locked(sync_aria2=sync_aria2, persist=persist)

    async def _refresh_tasks_locked(self, sync_aria2: bool = True, persist: bool = True) -> List[Dict[str, Any]]:
        """刷新任务列表实现；调用方需持有 _refresh_lock。"""
        tasks = list(self.store.tasks)
        before_signature = self._tasks_persist_signature(tasks)
        if sync_aria2 and any(not _is_terminal(task.status) for task in tasks):
            # 插件重启后 aria2 可能不在运行：先确保子进程可用，否则会把在跑的任务误判为失败。
            try:
                await self.aria2.ensure_running()
            except Exception as exc:
                config.logger.warning("aria2 ensure_running failed during refresh: %s", exc)
        if sync_aria2 and tasks:
            self._aria2_path_index = None
            for task in tasks:
                if _is_terminal(task.status):
                    continue
                try:
                    info = await self.aria2.tell_status(task.gid)
                except Aria2Error as exc:
                    # 1) 插件/设备重启后 gid 会变：按文件路径重新认领再查一次。
                    if await self._try_recover_task(task):
                        try:
                            info = await self.aria2.tell_status(task.gid)
                        except Aria2Error:
                            continue
                    elif self._file_matches_expected_size(task):
                        # 2) 文件已完整落盘：重启前其实已经下完。
                        task.status = "complete"
                        task.progress = 100.0
                        task.speed = 0
                        task.error_reason = ""
                        task.updated_at = _now_wall_ts()
                        self._task_sync_misses.pop(task.task_id, None)
                        self._maybe_schedule_group_post_process(task)
                        continue
                    else:
                        # 3) 会话文件丢失：用原直链重新加入（可续传），每任务只试一次。
                        if task.status in {"waiting", "active", "paused"} and await self._readd_task_download(task):
                            continue
                        # 4) 连续多次都查不到，才判定失败。
                        misses = int(self._task_sync_misses.get(task.task_id, 0)) + 1
                        self._task_sync_misses[task.task_id] = misses
                        if task.status in {"active", "waiting"} and misses >= TASK_SYNC_ERROR_THRESHOLD:
                            task.status = "error"
                            task.error_reason = (
                                f"{exc}（连续 {misses} 次查询失败，且 aria2 任务列表中找不到该文件；"
                                "请移除任务后重新下载）"
                            )
                            task.updated_at = _now_wall_ts()
                        continue

                status = str(info.get("status", task.status) or task.status)
                total = _safe_int(info.get("totalLength"), 0)
                completed = _safe_int(info.get("completedLength"), 0)
                speed = _safe_int(info.get("downloadSpeed"), 0)
                progress = 0.0
                if total > 0:
                    progress = (completed * 100.0) / total
                if status == "complete":
                    progress = 100.0
                task.status = status
                task.progress = round(progress, 2)
                task.speed = speed
                task.error_reason = str(info.get("errorMessage", "") or "")
                task.updated_at = _now_wall_ts()
                self._task_sync_misses.pop(task.task_id, None)

                if status == "error":
                    # 直链过期/鉴权失败（400/401/403）：每任务每进程自动重取一次直链。
                    # 与 Win 客户端行为对齐；_readd_attempts 保证不会无限循环，
                    # 新直链仍失败时保留 aria2 原始错误信息并转为 error，等用户手动重试。
                    if (
                        _is_direct_url_expiry_error(info.get("errorCode"), task.error_reason)
                        and int(self._readd_attempts.get(task.task_id, 0)) < 1
                    ):
                        try:
                            refreshed = await self._readd_task_download(task)
                        except Exception as exc:  # noqa: BLE001 - 自动刷新失败不能打断整轮同步
                            config.logger.warning(
                                "自动刷新直链异常 task=%s: %s", task.task_id, exc
                            )
                            refreshed = False
                        if refreshed:
                            config.logger.info(
                                "aria2 直链过期（%s），已自动刷新 task=%s",
                                _redact_text(task.error_reason)[:120],
                                task.task_id,
                            )
                            continue

                if status == "complete":
                    ok, reason = self._verify_downloaded_file(task)
                    if not ok:
                        # 先自愈一次：隔离坏文件后用原直链重下；失败才标错。
                        if int(self._readd_attempts.get(task.task_id, 0)) < 1:
                            self._readd_attempts[task.task_id] = 1
                            try:
                                await self.aria2.remove(task.gid)
                            except Exception:
                                pass
                            self._quarantine_download_file(task, "size-mismatch")
                            if await self._readd_task_download(task, consume_attempt=False):
                                config.logger.info(
                                    "Size mismatch on task %s, re-download scheduled", task.task_id
                                )
                                continue
                        task.status = "error"
                        task.progress = 100.0
                        task.speed = 0
                        task.error_reason = reason
                        task.updated_at = _now_wall_ts()
                        continue
                    if not task.post_processed:
                        self._maybe_schedule_group_post_process(task)

            self._cleanup_tasks(tasks)
            after_signature = self._tasks_persist_signature(tasks)
            if persist and before_signature != after_signature:
                self.store.replace_tasks(tasks)
            else:
                self.store.tasks = list(tasks)
        else:
            self._cleanup_tasks(tasks)
            if before_signature != self._tasks_persist_signature(tasks):
                if persist:
                    self.store.replace_tasks(tasks)
                else:
                    self.store.tasks = list(tasks)

        views = [_task_to_view(t) for t in tasks]
        self._panel_tasks_cache = list(views)
        self._panel_tasks_cache_at = time.monotonic()
        self._panel_last_active_tasks = self._count_active_tasks(views)
        return views

    async def pause_task(self, task_id: str) -> Dict[str, Any]:
        """暂停任务。"""
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        await self.aria2.pause(task.gid)
        task.status = "paused"
        task.updated_at = _now_wall_ts()
        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return _task_to_view(task)

    async def resume_task(self, task_id: str) -> Dict[str, Any]:
        """恢复任务。"""
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        await self.aria2.resume(task.gid)
        task.status = "active"
        task.updated_at = _now_wall_ts()
        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return _task_to_view(task)

    async def pause_all_tasks(self) -> Dict[str, Any]:
        """暂停全部下载任务。"""
        await self.aria2.pause_all()
        changed = 0
        for task in self.store.tasks:
            if task.status in {"active", "queued", "waiting", "downloading", "pending"}:
                task.status = "paused"
                task.updated_at = _now_wall_ts()
                changed += 1
        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return {"paused": changed}

    async def resume_all_tasks(self) -> Dict[str, Any]:
        """恢复全部已暂停任务。"""
        await self.aria2.resume_all()
        changed = 0
        for task in self.store.tasks:
            if task.status == "paused":
                task.status = "active"
                task.updated_at = _now_wall_ts()
                changed += 1
        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return {"resumed": changed}

    async def retry_all_failed_tasks(self) -> Dict[str, Any]:
        """按列表顺序重试全部失败任务；单个失败不中断后续任务。"""
        candidates = [
            task
            for task in list(self.store.tasks)
            if str(task.status or "") == "error"
            or str(task.install_status or "") in {"failed", "gave_up"}
        ][:50]
        results: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        succeeded = 0
        for task in candidates:
            task_id = str(task.task_id or "").strip()
            title = str(task.game_title or task.file_name or task_id)
            try:
                view = await self.retry_task(task_id)
                succeeded += 1
                results.append({
                    "task_id": task_id,
                    "title": title,
                    "auto_fallback": bool(view.get("auto_fallback")) if isinstance(view, dict) else False,
                })
            except Exception as exc:
                errors.append({
                    "task_id": task_id,
                    "title": title,
                    "message": _redact_text(_describe_exception(exc))[:300],
                })
        return {
            "attempted": len(candidates),
            "succeeded": succeeded,
            "failed": len(errors),
            "results": results,
            "errors": errors,
        }

    async def apply_saved_download_speed_limit(self) -> None:
        """把持久化的限速应用到当前 aria2 实例。"""
        limit = max(0, int(getattr(self.store.settings, "download_speed_limit", 0) or 0))
        if limit <= 0:
            return
        try:
            await self.aria2.set_global_download_limit(limit)
        except Exception as exc:
            config.logger.debug("应用下载限速失败: %s", exc)

    async def set_download_speed_limit(self, limit: int) -> Dict[str, Any]:
        """设置全局下载限速（KB/s，0=不限）。"""
        value = max(0, min(10 * 1024 * 1024, int(limit or 0)))
        self.store.set_settings(download_speed_limit=value * 1024)
        try:
            await self.aria2.set_global_download_limit(value * 1024)
        except Exception as exc:
            config.logger.debug("aria2 未运行时暂存下载限速: %s", exc)
        return {"limit": value, "limit_bytes": value * 1024}

    async def remove_task(self, task_id: str) -> Dict[str, Any]:
        """移除任务。"""
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        try:
            await asyncio.wait_for(self.aria2.remove(task.gid), timeout=3.0)
        except Exception as exc:
            # aria2 未运行、RPC 挂起或 gid 已消失时，仍允许移除本地记录。
            config.logger.warning("aria2 remove failed for task %s: %s", task_id, _describe_exception(exc))
        task.status = "removed"
        task.updated_at = _now_wall_ts()
        # removed 任务不应再保留到 7 天过期列表里；从本地任务列表立即删除。
        self.store.tasks = [item for item in self.store.tasks if item.task_id != task_id]
        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return _task_to_view(task)

    async def retry_task(self, task_id: str) -> Dict[str, Any]:
        """重试失败/中断的任务：重置状态并重新获取直链。

        文件已完整时跳过下载，直接重新进入安装流程。
        """
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if str(task.status or "") in {"active", "waiting", "paused"}:
            raise ValueError("任务尚未结束，无需重试")

        self._readd_attempts.pop(task.task_id, None)
        self._task_sync_misses.pop(task.task_id, None)
        self._clear_post_process_failure(task)
        task.post_processed = False
        task.install_status = "pending"
        task.install_message = "正在重试..."
        task.error_reason = ""
        task.speed = 0
        task.updated_at = _now_wall_ts()

        if self._file_matches_expected_size(task):
            task.status = "complete"
            task.progress = 100.0
            task.install_message = "文件已完整，重新安装..."
            self.store.save()
            self._maybe_schedule_group_post_process(task)
            self._invalidate_panel_cache(tasks=True)
            return _task_to_view(task)

        if not await self._readd_task_download(task):
            # 当前源无法恢复直链时，自动尝试同游戏的其他网盘源（只切一次）。
            try:
                fallback = await self.retry_task_with_fallback(task.task_id)
                fallback["auto_fallback"] = True
                return fallback
            except Exception:
                pass
            task.install_status = "failed"
            task.install_message = "重试失败：无法重新获取下载直链（也无备用源）"
            task.updated_at = _now_wall_ts()
            self.store.save()
            self._invalidate_panel_cache(tasks=True)
            raise RuntimeError("重试失败：无法重新获取下载直链（登录可能已失效，且无可用备用源）")

        self.store.save()
        self._invalidate_panel_cache(tasks=True)
        return _task_to_view(task)

    def _has_alternate_source(self, task: TianyiTaskRecord) -> bool:
        """判断同一游戏是否有另一个可用网盘源。"""
        current_entry = self.catalog.get_by_game_id(str(task.game_id or ""))
        if current_entry is None:
            return False
        current_provider = self._catalog_provider_key(current_entry)
        current_title = self._normalize_cover_text(str(current_entry.title or ""))
        current_platform = str(current_entry.platform or "")
        for entry in list(self.catalog.entries or []):
            if str(entry.game_id or "") == str(current_entry.game_id or ""):
                continue
            if str(entry.platform or "") != current_platform:
                continue
            if self._normalize_cover_text(str(entry.title or "")) != current_title:
                continue
            provider = self._catalog_provider_key(entry)
            if provider in {"other", current_provider}:
                continue
            if str(entry.down_url or "").strip():
                return True
        return False

    async def diagnose_task(self, task_id: str) -> Dict[str, Any]:
        """对失败任务给出阶段、原因和建议。"""
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        reason = str(task.error_reason or task.install_message or "").strip()
        status = str(task.status or "").strip()
        install_status = str(task.install_status or "").strip()
        provider = str(getattr(task, "provider", "tianyi") or "tianyi").strip().lower() or "tianyi"
        # 网盘接口失败时记录的结构化错误（code/stage），供面板展示 quark/baidu 错误码。
        last_error: Dict[str, Any] = {}
        raw_ctx = getattr(task, "share_ctx", None)
        if isinstance(raw_ctx, dict):
            raw_last = raw_ctx.get("last_error")
            if isinstance(raw_last, dict):
                last_error = {
                    key: raw_last.get(key)
                    for key in ("provider", "code", "stage", "message")
                    if raw_last.get(key) not in (None, "")
                }
        stage = "download"
        if any(word in reason for word in ("解压", "7z", "archive", "压缩包")):
            stage = "extract"
        elif any(word in reason for word in ("快捷方式", "Steam", "Proton", "安装目录")):
            stage = "install"
        elif any(word in reason for word in ("直链", "解析", "登录", "分享", "链接")):
            stage = "resolve"
        elif install_status in {"failed", "gave_up"}:
            stage = "install"
        elif status == "error":
            stage = "download"
        suggestions: List[str] = []
        if stage == "resolve":
            suggestions.extend(["重新登录对应网盘", "确认分享链接未过期", "换一个下载源重试"])
        elif stage == "download":
            suggestions.extend(["检查网络连接", "重试当前源", "换一个下载源重试"])
        elif stage == "extract":
            suggestions.extend(["确认压缩包完整", "检查磁盘剩余空间", "换源重新下载"])
        else:
            suggestions.extend(["检查安装目录和启动文件", "重新写入 Steam 快捷方式", "文件缺失时重新下载安装"])
        can_fallback = self._has_alternate_source(task)
        can_retry = status in {"error", "complete"} or install_status in {"failed", "gave_up"}
        return {
            "task_id": str(task.task_id or ""),
            "title": str(task.game_title or task.file_name or ""),
            "provider": provider,
            "stage": stage,
            "status": status,
            "install_status": install_status,
            "reason": reason or "未记录具体错误",
            "error_code": last_error.get("code"),
            "error_stage": last_error.get("stage"),
            "last_error": last_error,
            "suggestions": suggestions,
            "can_retry": bool(can_retry),
            "can_fallback": bool(can_fallback),
        }

    @staticmethod
    def _catalog_provider_key(entry: Any) -> str:
        """把 catalog 条目归一成 tianyi/baidu/quark/xunlei/other，用于换源比较。"""
        server = str(getattr(entry, "server", "") or "").strip().lower()
        url = str(getattr(entry, "down_url", "") or "").lower()
        if server in {"t", "tianyi", "189", "cloud189", "cloud.189.cn"} or "189.cn" in url:
            return "tianyi"
        if server in {"b", "baidu", "pan", "yun", "pan.baidu.com"} or "baidu.com" in url:
            return "baidu"
        if server in {"q", "quark", "quark.cn", "pan.quark.cn"} or "quark.cn" in url:
            return "quark"
        if server in {"x", "xunlei", "xunlei.com", "pan.xunlei.com"} or "xunlei.com" in url:
            return "xunlei"
        return "other"

    async def retry_task_with_fallback(self, task_id: str) -> Dict[str, Any]:
        """失败任务换一个网盘源重新创建安装任务。"""
        task = self._find_task(task_id)
        if task is None:
            raise ValueError("任务不存在")
        if str(task.status or "") in {"active", "waiting", "paused"}:
            raise ValueError("任务尚未结束，无需换源")
        current_entry = self.catalog.get_by_game_id(str(task.game_id or ""))
        if current_entry is None:
            raise ValueError("当前任务没有可用的目录记录，无法换源")
        current_provider = self._catalog_provider_key(current_entry)
        current_key = (self._normalize_cover_text(str(current_entry.title or "")), str(current_entry.platform or ""))
        candidates: List[Any] = []
        for entry in list(self.catalog.entries or []):
            if str(entry.game_id or "") == str(current_entry.game_id or ""):
                continue
            if str(entry.platform or "") != str(current_entry.platform or ""):
                continue
            if self._normalize_cover_text(str(entry.title or "")) != current_key[0]:
                continue
            provider = self._catalog_provider_key(entry)
            if provider == "other" or provider == current_provider:
                continue
            if not str(entry.down_url or "").strip():
                continue
            candidates.append(entry)
        if not candidates:
            raise ValueError("没有其他网盘源可用")
        # 优先百度/天翼交替，且优先已有明确来源的条目。
        candidate = candidates[0]
        result = await self.start_install(game_id=str(candidate.game_id or ""))
        tasks = result.get("tasks") if isinstance(result, dict) else []
        return {
            "from_game_id": str(task.game_id or ""),
            "from_provider": current_provider,
            "to_game_id": str(candidate.game_id or ""),
            "to_provider": self._catalog_provider_key(candidate),
            "title": str(candidate.title or task.game_title or ""),
            "tasks": tasks if isinstance(tasks, list) else [],
            "reused": bool(result.get("reused")) if isinstance(result, dict) else False,
        }

    def _find_task(self, task_id: str) -> Optional[TianyiTaskRecord]:
        """查找任务对象。"""
        target = (task_id or "").strip()
        if not target:
            return None
        for task in self.store.tasks:
            if task.task_id == target:
                return task
        return None

    def _cleanup_tasks(self, tasks: List[TianyiTaskRecord]) -> None:
        """清理过旧终态任务（下载已完成但安装收尾未完成的除外）。"""
        now = _now_wall_ts()
        # 同一安装计划里还有“已下完但没装完”的成员时，组内失败分卷不能单独清掉：
        # 否则 7 天后会自动把残缺分卷组放行去解压，结果是安装失败/重下。
        pending_group_ids = {
            str(task.group_id or "").strip()
            for task in tasks
            if str(task.status or "") == "complete"
            and not bool(task.post_processed)
            and str(task.group_id or "").strip()
        }
        filtered: List[TianyiTaskRecord] = []
        for task in tasks:
            if str(task.status or "") == "removed":
                continue
            if not _is_terminal(task.status):
                filtered.append(task)
                continue
            if str(task.status or "") == "complete" and not bool(task.post_processed):
                # 下载完成但安装还没收尾：即使插件很久没开机也不能丢，重启后要继续补装。
                filtered.append(task)
                continue
            if str(task.status or "") == "error" and str(task.group_id or "").strip() in pending_group_ids:
                filtered.append(task)
                continue
            if now - int(task.updated_at) <= TASK_RETENTION_SECONDS:
                filtered.append(task)
        tasks[:] = filtered
