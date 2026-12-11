"""面板域：面板状态缓存/刷新窗口、任务中心聚合。

从 tianyi_service.TianyiService 拆出的面板域（P0 渐进拆分，阶段 3D）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from typing import Any, Dict, Optional, Sequence

import config
import task_center
from service_common import _describe_exception, _is_terminal, _task_to_view

PANEL_TASK_REFRESH_TIMEOUT_SECONDS = 2.0

PANEL_POLL_MODE_ACTIVE = "active"

PANEL_POLL_MODE_IDLE = "idle"

PANEL_POLL_MODE_BACKGROUND = "background"

PANEL_TASK_REFRESH_ACTIVE_SECONDS = 1.0

PANEL_TASK_REFRESH_IDLE_SECONDS = 10.0

PANEL_TASK_REFRESH_BACKGROUND_SECONDS = 30.0

PANEL_INSTALLED_REFRESH_ACTIVE_SECONDS = 20.0

PANEL_INSTALLED_REFRESH_IDLE_SECONDS = 60.0

PANEL_INSTALLED_REFRESH_BACKGROUND_SECONDS = 120.0

class PanelFlowMixin:
    """Domain mixin; inherited by TianyiService."""

    def _normalize_panel_mode(self, context: Optional[Dict[str, Any]] = None) -> tuple[str, bool, bool]:
        """规范化面板轮询模式。"""
        payload = context if isinstance(context, dict) else {}
        mode = str(payload.get("poll_mode", "") or "").strip().lower()
        visible = bool(payload.get("visible", True))
        has_focus = bool(payload.get("has_focus", True))
        if mode not in {PANEL_POLL_MODE_ACTIVE, PANEL_POLL_MODE_IDLE, PANEL_POLL_MODE_BACKGROUND}:
            mode = PANEL_POLL_MODE_BACKGROUND if not visible else PANEL_POLL_MODE_IDLE
        if mode != PANEL_POLL_MODE_BACKGROUND and not visible:
            mode = PANEL_POLL_MODE_BACKGROUND
        return mode, visible, has_focus

    def _panel_task_refresh_window(self, mode: str, active_tasks: int) -> float:
        """按模式与活跃任务数量返回任务刷新窗口。"""
        if mode == PANEL_POLL_MODE_BACKGROUND:
            return PANEL_TASK_REFRESH_BACKGROUND_SECONDS
        if active_tasks > 0:
            return PANEL_TASK_REFRESH_ACTIVE_SECONDS
        return PANEL_TASK_REFRESH_IDLE_SECONDS

    def _panel_installed_refresh_window(self, mode: str, active_tasks: int) -> float:
        """按模式与活跃任务数量返回安装列表刷新窗口。"""
        if mode == PANEL_POLL_MODE_BACKGROUND:
            return PANEL_INSTALLED_REFRESH_BACKGROUND_SECONDS
        if active_tasks > 0:
            return PANEL_INSTALLED_REFRESH_ACTIVE_SECONDS
        return PANEL_INSTALLED_REFRESH_IDLE_SECONDS

    def _count_active_tasks(self, tasks: Sequence[Dict[str, Any]]) -> int:
        """统计非终态任务数量。"""
        count = 0
        for item in tasks:
            status = str((item or {}).get("status", "")).strip().lower()
            if status and not _is_terminal(status):
                count += 1
        return count

    def _invalidate_panel_cache(self, *, tasks: bool = False, installed: bool = False, all_data: bool = False) -> None:
        """失效面板缓存，确保关键变更后可及时刷新。"""
        if all_data or tasks:
            self._panel_tasks_cache = []
            self._panel_tasks_cache_at = 0.0
        if all_data or installed:
            self._panel_installed_cache = {"total": 0, "preview": []}
            self._panel_installed_cache_at = 0.0
        if all_data or tasks or installed:
            self._panel_last_expensive_refresh_at = 0.0

    async def get_panel_state(self, *, request_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """返回 Decky 面板状态。"""
        async with self._panel_cache_lock:
            now = time.monotonic()
            requested_mode, visible, has_focus = self._normalize_panel_mode(request_context)

            cached_tasks = list(self._panel_tasks_cache)
            if not cached_tasks:
                cached_tasks = [_task_to_view(task) for task in list(self.store.tasks)]

            active_tasks = self._count_active_tasks(cached_tasks)
            effective_mode = requested_mode
            if requested_mode != PANEL_POLL_MODE_BACKGROUND:
                effective_mode = PANEL_POLL_MODE_ACTIVE if active_tasks > 0 else PANEL_POLL_MODE_IDLE

            task_window = self._panel_task_refresh_window(effective_mode, active_tasks)
            installed_window = self._panel_installed_refresh_window(effective_mode, active_tasks)
            tasks_refreshed = False
            installed_refreshed = False

            tasks = cached_tasks
            if self._refresh_lock.locked():
                tasks = list(self._panel_tasks_cache) if self._panel_tasks_cache else list(cached_tasks)
            elif now - float(self._panel_tasks_cache_at or 0.0) >= float(task_window):
                try:
                    tasks = await asyncio.wait_for(
                        self.refresh_tasks(sync_aria2=True, persist=False),
                        timeout=PANEL_TASK_REFRESH_TIMEOUT_SECONDS,
                    )
                    self._panel_tasks_cache = list(tasks)
                    self._panel_tasks_cache_at = now
                    tasks_refreshed = True
                except Exception as exc:
                    config.logger.warning("Panel tasks refresh fallback to cache: %s", _describe_exception(exc))
                    tasks = list(self._panel_tasks_cache) if self._panel_tasks_cache else list(cached_tasks)

            active_tasks = self._count_active_tasks(tasks)
            if requested_mode != PANEL_POLL_MODE_BACKGROUND:
                effective_mode = PANEL_POLL_MODE_ACTIVE if active_tasks > 0 else PANEL_POLL_MODE_IDLE
                task_window = self._panel_task_refresh_window(effective_mode, active_tasks)
                installed_window = self._panel_installed_refresh_window(effective_mode, active_tasks)

            installed_cached = dict(self._panel_installed_cache or {"total": 0, "preview": []})
            installed_cached["preview"] = list(installed_cached.get("preview") or [])
            installed = installed_cached
            if now - float(self._panel_installed_cache_at or 0.0) >= float(installed_window):
                installed = self._build_installed_summary(limit=60, persist=False)
                self._panel_installed_cache = {
                    "total": int(installed.get("total", 0) or 0),
                    "preview": list(installed.get("preview") or []),
                }
                self._panel_installed_cache_at = now
                installed_refreshed = True
            elif not installed_cached.get("preview"):
                installed = self._build_installed_summary(limit=60, persist=False)
                self._panel_installed_cache = {
                    "total": int(installed.get("total", 0) or 0),
                    "preview": list(installed.get("preview") or []),
                }
                self._panel_installed_cache_at = now
                installed_refreshed = True

            if tasks_refreshed or installed_refreshed:
                self._panel_last_expensive_refresh_at = now

            self._panel_last_mode = effective_mode
            self._panel_last_active_tasks = active_tasks

            last_expensive_at = float(self._panel_last_expensive_refresh_at or 0.0)
            last_task_at = float(self._panel_tasks_cache_at or 0.0)
            last_installed_at = float(self._panel_installed_cache_at or 0.0)

            power_diagnostics = {
                "requested_mode": requested_mode,
                "effective_mode": effective_mode,
                "visible": bool(visible),
                "has_focus": bool(has_focus),
                "active_tasks": int(active_tasks),
                "task_refresh_interval_seconds": float(task_window),
                "installed_refresh_interval_seconds": float(installed_window),
                "tasks_refreshed": bool(tasks_refreshed),
                "installed_refreshed": bool(installed_refreshed),
                "last_expensive_refresh_age_seconds": round(max(0.0, now - last_expensive_at), 3)
                if last_expensive_at > 0
                else -1.0,
                "last_tasks_refresh_age_seconds": round(max(0.0, now - last_task_at), 3) if last_task_at > 0 else -1.0,
                "last_installed_refresh_age_seconds": round(max(0.0, now - last_installed_at), 3)
                if last_installed_at > 0
                else -1.0,
            }

        summary = self.catalog.summary()
        cached_cookie = str(self.store.login.cookie or "").strip()
        cached_account = str(self.store.login.user_account or "").strip()
        login_ok = bool(cached_cookie)
        account = cached_account
        message = "未登录"
        if login_ok:
            message = f"已登录（缓存）：{cached_account or '未知账号'}"

        # 面板轮询走纯缓存快路径，避免本地端口探测与网络校验阻塞 RPC。
        # 服务已在运行时直接拼 URL（不探测），未运行时前端会再调 get_tianyi_library_url 兜底。
        login_url = ""
        library_url = ""
        if bool(getattr(self.plugin, "server_running", False)):
            port = int(getattr(self.plugin, "server_port", 0) or 0)
            if port > 0:
                library_url = f"http://127.0.0.1:{port}/tianyi/library"
                login_url = f"http://127.0.0.1:{port}/tianyi/library/login-bridge"

        return {
            "login": {
                "logged_in": login_ok,
                "user_account": account,
                "message": message,
                "login_url": login_url,
            },
            "catalog": {
                "total": summary.get("total", 0),
                "preview": [],
                "path": summary.get("path", ""),
            },
            "installed": installed,
            "tasks": tasks,
            "settings": {
                **asdict(self.store.settings),
                # 内置地址只在后端使用，不回显到设置页；用户填写后才显示/覆盖。
                "catalog_url": str(getattr(self.store.settings, "catalog_url", "") or "").strip(),
            },
            "library_url": library_url,
            "cover_proxy_base": self.get_cover_proxy_base(),
            "login_capture": await self.get_login_capture_status(),
            "baidu_login": {
                "logged_in": self.store.baidu_login.logged_in,
                "user_account": self.store.baidu_login.user_account,
                "message": "已登录" if self.store.baidu_login.logged_in else "未登录",
            },
            "quark_login": self._quark_login_payload(),
            "xunlei_login": self._xunlei_login_payload(),
            "baidu_openapi_login": self._baidu_openapi_payload(),
            "power_diagnostics": power_diagnostics,
            "steam_restart": dict(self._steam_restart_pending or {"pending": False}),
            "catalog_update_notice": dict(self._catalog_update_notice or {}),
            "installed_updates": dict(self._installed_updates_notice or {"count": 0, "checked": 0, "updated_at": 0}),
        }

    async def get_task_center(self, *, recent_limit: int = 20) -> Dict[str, Any]:
        """返回原生任务中心聚合数据（统计、分类与最近任务）。"""
        try:
            limit = int(recent_limit)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(100, limit))
        data = await self.get_panel_state(
            request_context={"poll_mode": "active", "visible": True, "has_focus": True}
        )
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list):
            tasks = [_task_to_view(task) for task in list(self.store.tasks)]
        return task_center.build_task_center(tasks, recent_limit=limit)
