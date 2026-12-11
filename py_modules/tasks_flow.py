"""任务域：下载任务持久化/恢复/隔离/刷新与 RPC 操作。

从 tianyi_service.TianyiService 拆出的任务域（P0 渐进拆分，阶段 4A）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from aria2_manager import Aria2Error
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
        provider = str(task.provider or "tianyi").strip() or "tianyi"
        file_id = str(task.file_id or "").strip()
        share_ctx = task.share_ctx if isinstance(task.share_ctx, dict) else {}
        cookie = str(self.store.login.cookie or "").strip()
        quark_cookie = str(self.store.quark_login.cookie or "").strip()
        if provider == "tianyi":
            if str(task.share_id or "").strip() == "" or file_id == "" or not cookie:
                return False
        elif provider == "quark":
            if not file_id or not share_ctx or not quark_cookie:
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
                direct_url = await self._fetch_baidu_web_direct_url(share_ctx, file_id)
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
            if provider == "baidu":
                probe_headers = {
                    "Cookie": str(self.store.baidu_login.cookie or "").strip(),
                    "Referer": "https://pan.baidu.com/disk/home",
                    "User-Agent": "pan.baidu.com",
                }
            elif provider == "baidu_openapi":
                probe_headers = {"Referer": "https://pan.baidu.com/disk/home"}
            elif provider == "quark":
                probe_headers = {
                    "Cookie": quark_cookie,
                    "Referer": QUARK_REFERER,
                    "User-Agent": QUARK_UA,
                }
            elif provider == "xunlei":
                # 迅雷签名直链不依赖 Cookie，下载探测只需 UA/Referer。
                probe_headers = {
                    "Referer": XUNLEI_REFERER,
                    "User-Agent": XUNLEI_UA,
                }
            else:
                probe_headers = {"Cookie": cookie}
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
        if provider == "baidu":
            provider_cookie = str(self.store.baidu_login.cookie or "").strip()
        elif provider == "baidu_openapi":
            provider_cookie = ""
        elif provider == "quark":
            provider_cookie = quark_cookie
        elif provider == "xunlei":
            provider_cookie = ""
        else:
            provider_cookie = cookie
        add_kwargs = {
            "direct_url": direct_url,
            "cookie": provider_cookie,
            "download_dir": str(task.download_dir or "").strip(),
            "out_name": str(task.file_name or "").strip(),
            "split": split,
        }
        if provider in {"baidu", "baidu_openapi"}:
            add_kwargs["referer"] = "https://pan.baidu.com/disk/home"
            add_kwargs["user_agent"] = "pan.baidu.com"
        elif provider == "quark":
            add_kwargs["referer"] = QUARK_REFERER
            add_kwargs["user_agent"] = QUARK_UA
        elif provider == "xunlei":
            add_kwargs["referer"] = XUNLEI_REFERER
            add_kwargs["user_agent"] = XUNLEI_UA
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
        task.progress = 0.0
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
        provider = str(getattr(task, "provider", "tianyi") or "tianyi").strip() or "tianyi"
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
        if server in {"t", "tianyi", "189", "cloud189"} or "189.cn" in url:
            return "tianyi"
        if server in {"b", "baidu", "pan", "yun"} or "baidu.com" in url:
            return "baidu"
        if server in {"q", "quark"} or "quark.cn" in url:
            return "quark"
        if server in {"x", "xunlei"} or "xunlei.com" in url:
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
