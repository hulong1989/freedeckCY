# tianyi_service.py - 天翼下载业务编排
#
# 该模块串联目录、登录态、直链与下载任务。

from __future__ import annotations

import asyncio
import csv
import hashlib
import importlib
import ipaddress
import io
import json
import os
import platform
import re
import shlex
import shutil
import sqlite3
import ssl
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp
import decky
from yarl import URL

import backup_migrate
import catalog_signature
import config
import community_client
import download_queue
import emulator_health
import game_profiles
import local_import
import playtime_stats
import profile_share_client
import save_vault
import task_center
from community_flow import COMMUNITY_BANNED_MESSAGE, CommunityFlowMixin
from diagnostics_flow import DiagnosticsFlowMixin
from install_post_flow import ARCHIVE_SUFFIXES, EXTRACT_FREE_SPACE_MARGIN, InstallPostFlowMixin
from cloud_path_flow import (
    CLOUD_SAVE_DATE_FORMAT,
    CLOUD_SAVE_INSTALL_FALLBACK_DIRS,
    CLOUD_SAVE_SCAN_MAX_DEPTH,
    CloudPathFlowMixin,
)
from cloud_save_flow import CloudSaveFlowMixin
from cloud_save_restore_flow import CloudSaveRestoreFlowMixin
from login_capture_flow import LoginCaptureFlowMixin
from login_flow import LoginFlowMixin
from catalog_flow import CatalogFlowMixin
from cover_flow import CoverFlowMixin
from panel_flow import PANEL_POLL_MODE_IDLE, PanelFlowMixin
from install_flow import (
    BATCH_INSTALL_MAX_GAMES,
    INSTALL_SPACE_ESTIMATE_FACTOR,
    InstallFlowMixin,
    POST_PROCESS_MAX_ATTEMPTS,
    PREFLIGHT_MIN_FREE_BYTES,
)
from mod_install_flow import ModInstallFlowMixin
from mod_profile_flow import ModProfileFlowMixin
from mods_flow import ModsFlowMixin
from service_common import (
    ArchiveRepairScheduled,
    InstallRetryable,
    _describe_exception,
    _dir_size_bytes,
    _disk_free_bytes,
    _format_hours_value,
    _format_size_bytes,
    _is_baidu_share_url,
    _is_terminal,
    _is_tianyi_share_url,
    _is_within_dir,
    LocalWebNotReadyError,
    _launch_external,
    _now_wall_ts,
    _redact_text,
    _runtime_arch_name,
    _safe_int,
    _share_provider,
    _tail_text,
    _task_to_view,
    _write_private_file,
)
from archive_bundle import build_bundle_index, looks_like_multi_volume_name
from aria2_manager import Aria2Error, Aria2Manager
from baidu_client import (
    BaiduApiError,
    delete_baidu_home_file,
    fetch_baidu_download_url,
    resolve_baidu_share,
)
from baidu_openapi_client import (
    delete_baidu_openapi_transfer_file,
    fetch_baidu_openapi_download_url,
    is_baidu_openapi_auth_error,
    resolve_baidu_openapi_share_url,
)
from emulator_setup import setup_emulator
from emulator_manager import (
    available_platforms,
    create_launch_wrapper,
    emulator_name_for_platform,
    emulator_status,
    ensure_emulator,
    find_rom_file,
    flatpak_installed,
    get_spec,
    supported_platforms,
)
from emulator_saves import build_restore_targets, collect_emulator_save_paths, restore_roots
from storage_cleanup import clean_storage_cleanup as _clean_storage_cleanup
from storage_cleanup import scan_storage_cleanup as _scan_storage_cleanup
from storage_options import detect_storage_options
from gamewatch import GameWatcher
from save_manifest import load_manifest, match_manifest, resolve_manifest_paths
from game_catalog import (
    GameCatalog,
    resolve_default_catalog_json_path,
    resolve_default_catalog_path,
    resolve_default_cover_index_path,
)
from library_prefs import (
    get_library_prefs as _library_get_prefs,
    mark_game_played as _library_mark_played,
    set_game_favorite as _library_set_favorite,
    set_game_hidden as _library_set_hidden,
)
from seven_zip_manager import SevenZipError, SevenZipManager
from steam_shortcuts import (
    _find_steam_root,
    add_or_update_tianyi_shortcut,
    detect_proton_tool,
    is_droiddeck,
    find_compatdata_dirs,
    list_all_shortcuts_sync,
    list_tianyi_shortcuts_sync,
    remove_tianyi_shortcut,
    resolve_tianyi_shortcut_sync,
    update_tianyi_shortcut_launch,
)
from tianyi_client import (
    # 兼容 re-export：tests/test_emulator.py 仍从 tianyi_service 读取该异常类。
    TianyiApiError,
    build_tls_context,
    download_cloud_archive,
    fetch_access_token,
    fetch_download_url,
    list_cloud_archives,
    probe_resume_support,
    resolve_share,
    upload_archive_to_cloud,
)
from tianyi_store import (
    COMMUNITY_NICKNAME_MAX,
    TianyiInstalledGame,
    TianyiStateStore,
    TianyiTaskRecord,
    normalize_community_nickname,
)
from update_flow import UpdateFlowMixin




TASK_RETENTION_SECONDS = 7 * 24 * 3600
# 后台维护：不依赖前端轮询的下载/安装推进。
MAINTENANCE_INTERVAL_SECONDS = 8.0
MAINTENANCE_SYNC_TIMEOUT_SECONDS = 8.0
# aria2 单次状态查询失败不立刻判死，连续多次才标记错误（容忍重启/瞬时不可用）。
TASK_SYNC_ERROR_THRESHOLD = 5
# 安装收尾异常的后台自动重试上限：退避重试到上限后转为终态失败（避免永久重试刷日志）。
# 用户修复目录/空间后仍可在任务上手动“重试”，会重新获得重试次数。
# 解压前的最低剩余空间系数：压缩包之外还要留一点余量。
# 安装空间估算系数（压缩包 -> 解压后），仅用于给用户提示，不作为硬性拦截。
# 安装前环境自检的磁盘剩余空间下限（真正的空间校验在安装计划里按文件大小做）。

PLAYTIME_SESSION_MAX_SECONDS = 12 * 3600
PLAYTIME_STALE_SESSION_SECONDS = 3 * 24 * 3600
# 收藏/最近/隐藏货架：最近最多返回 60 条。
LIBRARY_RECENT_LIMIT = 60
# 批量安装：单次最多 20 个（先去重再截断）。





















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


def _parse_version(value: str) -> Tuple[int, ...]:
    """把 v0.4.0 / 0.4.0-pre 解析成可比较元组。"""
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in parts[:4]) if parts else (0,)




class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin, DiagnosticsFlowMixin, InstallFlowMixin, InstallPostFlowMixin, CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin, LoginCaptureFlowMixin, LoginFlowMixin, CatalogFlowMixin, CoverFlowMixin, PanelFlowMixin):
    """天翼下载业务入口。"""

    def __init__(self, plugin: Any):
        self.plugin = plugin
        plugin_dir = str(getattr(decky, "DECKY_PLUGIN_DIR", Path.cwd()))
        self.plugin_dir = plugin_dir
        state_root = config.DECKY_SEND_DIR
        try:
            os.makedirs(state_root, exist_ok=True)
        except Exception:
            # 某些开发环境中家目录不可写，回退到插件目录下的临时目录。
            state_root = os.path.join(plugin_dir, ".tmp", "Decky-send")

        state_dir = os.path.join(state_root, "tianyi")
        state_file = os.path.join(state_dir, "state.json")
        self.store = TianyiStateStore(state_file)
        self.catalog = GameCatalog(
            resolve_default_catalog_path(),
            cover_index_path=resolve_default_cover_index_path(),
            json_path=resolve_default_catalog_json_path(),
        )
        self._cover_cache_path = os.path.join(state_dir, "cover_cache.json")
        self._update_cache: Dict[str, Any] = {}
        self._update_cache_at: float = 0.0
        self.aria2 = Aria2Manager(plugin_dir=plugin_dir, work_dir=os.path.join(state_dir, "aria2"))
        self.seven_zip = SevenZipManager(plugin_dir=plugin_dir)
        self._lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._post_process_jobs: Dict[str, asyncio.Task] = {}
        self._post_process_failures: Dict[str, Dict[str, Any]] = {}
        self._legacy_backup_migration_done = False
        self._steam_restart_pending: Dict[str, Any] = {}
        self._launcher_repair_task: Optional[asyncio.Task] = None
        self._launcher_repair_done = False
        self._catalog_auto_update_task: Optional[asyncio.Task] = None
        self._catalog_update_notice: Dict[str, Any] = {}
        self._baidu_device_lock = asyncio.Lock()
        self._baidu_device_login: Dict[str, Any] = {}
        self._baidu_qr_lock = asyncio.Lock()
        self._baidu_qr_session: Dict[str, Any] = {}
        # 后台维护（不依赖前端轮询）与安装互斥。
        self._maintenance_lock = asyncio.Lock()
        self._install_locks: Dict[str, asyncio.Lock] = {}
        self._task_sync_misses: Dict[str, int] = {}
        # refresh_tasks 里按需构建：aria2 文件路径 -> 下载项，用于重启后认领任务
        self._aria2_path_index: Optional[Dict[str, Dict[str, Any]]] = None
        # aria2 会话丢失时，每个任务最多自动重新加入一次下载
        self._readd_attempts: Dict[str, int] = {}

        # 登录采集状态机（内存态）。
        self._capture_state: Dict[str, Any] = {
            "stage": "idle",
            "message": "未开始",
            "reason": "",
            "next_action": "",
            "user_account": "",
            "updated_at": _now_wall_ts(),
            "diagnostics": {},
            "source_attempts": [],
            "success_source": "",
            "source_diagnostics": {},
        }
        self._capture_task: Optional[asyncio.Task] = None
        self._capture_lock = asyncio.Lock()
        self._qr_login_lock = asyncio.Lock()
        self._qr_login_state: Dict[str, Any] = {
            "session_id": "",
            "stage": "idle",
            "message": "未开始",
            "reason": "",
            "next_action": "",
            "user_account": "",
            "image_url": "",
            "expires_at": 0,
            "updated_at": _now_wall_ts(),
            "diagnostics": {},
        }
        self._qr_login_context: Optional[Dict[str, Any]] = None
        self._catalog_cover_cache: Dict[str, Dict[str, Any]] = {}
        self._catalog_cover_lock = asyncio.Lock()
        self._hltb_cache: Dict[str, Dict[str, Any]] = {}
        self._hltb_lock = asyncio.Lock()
        self._panel_cache_lock = asyncio.Lock()
        self._panel_tasks_cache: List[Dict[str, Any]] = []
        self._panel_tasks_cache_at = 0.0
        self._panel_installed_cache: Dict[str, Any] = {"total": 0, "preview": []}
        self._panel_installed_cache_at = 0.0
        self._panel_last_expensive_refresh_at = 0.0
        self._panel_last_mode = PANEL_POLL_MODE_IDLE
        self._panel_last_active_tasks = 0
        self._cloud_save_lock = asyncio.Lock()
        self._cloud_save_task: Optional[asyncio.Task] = None
        self._game_watcher = GameWatcher()
        self._auto_cloud_upload_task: Optional[asyncio.Task] = None
        self._last_auto_cloud_upload_at = 0.0
        self._cloud_save_state: Dict[str, Any] = {
            "stage": "idle",
            "message": "未开始",
            "reason": "",
            "running": False,
            "progress": 0.0,
            "current_game": "",
            "total_games": 0,
            "processed_games": 0,
            "uploaded": 0,
            "skipped": 0,
            "failed": 0,
            "results": [],
            "diagnostics": {},
            "updated_at": _now_wall_ts(),
            "last_result": {},
        }
        self._cloud_save_restore_lock = asyncio.Lock()
        self._cloud_save_restore_state: Dict[str, Any] = {
            "stage": "idle",
            "message": "未开始",
            "reason": "",
            "running": False,
            "progress": 0.0,
            "target_game_id": "",
            "target_game_title": "",
            "target_game_key": "",
            "target_version": "",
            "selected_entry_ids": [],
            "selected_target_dir": "",
            "requires_confirmation": False,
            "conflict_count": 0,
            "conflict_samples": [],
            "restored_files": 0,
            "restored_entries": 0,
            "results": [],
            "diagnostics": {},
            "updated_at": _now_wall_ts(),
            "last_result": {},
        }
        self._cloud_save_restore_plan: Dict[str, Any] = {}
        self._playtime_lock = asyncio.Lock()
        self._playtime_sessions: Dict[str, Dict[str, Any]] = {}


    async def initialize(self) -> None:
        """初始化状态与目录。"""
        os.makedirs(os.path.dirname(self.store.state_file), exist_ok=True)
        await asyncio.to_thread(self.store.load)
        await asyncio.to_thread(self._load_cover_cache)
        await asyncio.to_thread(self.catalog.load)
        if not self.store.settings.download_dir:
            default_dir = getattr(self.plugin, "downloads_dir", config.DOWNLOADS_DIR)
            self.store.set_settings(download_dir=default_dir)
        if not self.store.settings.install_dir:
            default_install = os.path.join(self.store.settings.download_dir or config.DOWNLOADS_DIR, "installed")
            os.makedirs(default_install, exist_ok=True)
            self.store.set_settings(install_dir=default_install)
        # 自动安装能力固定开启，避免 UI 配置分叉造成行为不一致。
        if not bool(self.store.settings.auto_install):
            self.store.set_settings(auto_install=True)
        self._cloud_save_state["last_result"] = dict(self.store.cloud_save_last_result or {})
        self._cloud_save_restore_state["last_result"] = dict(self.store.cloud_save_restore_last_result or {})
        await self._recover_playtime_sessions_from_store()
        if self._recover_unfinished_install_tasks():
            await asyncio.to_thread(self.store.save)
        catalog_url = str(getattr(self.store.settings, "catalog_url", "") or "").strip()
        if not catalog_url:
            catalog_url = str(getattr(config, "DEFAULT_CATALOG_CSV_URL", "") or "").strip()
        if catalog_url.startswith(("http://", "https://")):
            self._catalog_auto_update_task = asyncio.create_task(self._auto_update_catalog(catalog_url))

    async def shutdown(self) -> None:
        """关闭后台资源。"""
        async with self._capture_lock:
            if self._capture_task and not self._capture_task.done():
                self._capture_task.cancel()
                try:
                    await self._capture_task
                except BaseException:
                    pass
            self._capture_task = None
        async with self._qr_login_lock:
            await self._close_qr_login_context_locked()
        await self._finalize_active_playtime_sessions(reason="service_shutdown")
        if self._launcher_repair_task and not self._launcher_repair_task.done():
            self._launcher_repair_task.cancel()
            try:
                await self._launcher_repair_task
            except BaseException:
                pass
        self._launcher_repair_task = None
        if self._catalog_auto_update_task and not self._catalog_auto_update_task.done():
            self._catalog_auto_update_task.cancel()
            try:
                await self._catalog_auto_update_task
            except BaseException:
                pass
        self._catalog_auto_update_task = None
        if self._auto_cloud_upload_task and not self._auto_cloud_upload_task.done():
            self._auto_cloud_upload_task.cancel()
            try:
                await self._auto_cloud_upload_task
            except BaseException:
                pass
        self._auto_cloud_upload_task = None
        await self._cancel_cloud_save_task()
        await self._clear_cloud_save_restore_plan()
        jobs = list(self._post_process_jobs.values())
        for job in jobs:
            if not job.done():
                job.cancel()
        for job in jobs:
            try:
                await job
            except BaseException:
                pass
        self._post_process_jobs.clear()
        await asyncio.to_thread(self.aria2.stop)

    async def maintenance_tick(self) -> Dict[str, Any]:
        """后台维护：同步下载进度并补做未完成的安装。

        由 `main.py` 的主循环周期调用，保证**不依赖 Decky 面板是否打开**：
        下载完成、插件重启、解压中断等场景都能继续推进安装。
        """
        if self._maintenance_lock.locked():
            return {"ok": True, "skipped": "busy"}

        async with self._maintenance_lock:
            pending_before = [
                task for task in list(self.store.tasks)
                if str(task.status) == "complete" and not bool(task.post_processed)
            ]
            jobs_before = set(self._post_process_jobs)
            # 先调度已完成的安装，再同步 aria2：即使 RPC 卡住/超时，
            # 已下载完的游戏也能立即进入解压入库，不必等 refresh 超时。
            for task in pending_before:
                self._maybe_schedule_group_post_process(task)
            refresh_error = ""
            try:
                if self._refresh_lock.locked():
                    # 另一个安装准备/同步正在持锁：不要排队等超时，直接做本地兜底。
                    tasks = [_task_to_view(task) for task in self.store.tasks]
                    raise TimeoutError("refresh lock busy")
                tasks = await asyncio.wait_for(
                    self.refresh_tasks(sync_aria2=True),
                    timeout=MAINTENANCE_SYNC_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                # aria2 同步失败/超时不能阻断安装收尾：下载文件可能已经完整，
                # 只是 RPC 暂时不可用。先做文件大小兜底，再照常调度后处理。
                refresh_error = _describe_exception(exc)
                config.logger.warning("Maintenance refresh failed (continue post-process): %s", refresh_error)
                for task in list(self.store.tasks):
                    if _is_terminal(task.status):
                        continue
                    if self._file_matches_expected_size(task):
                        task.status = "complete"
                        task.progress = 100.0
                        task.speed = 0
                        task.error_reason = ""
                        task.updated_at = _now_wall_ts()
                try:
                    await asyncio.to_thread(self.store.save)
                except Exception as save_exc:
                    config.logger.warning("Maintenance fallback save failed: %s", _describe_exception(save_exc))
                tasks = [_task_to_view(task) for task in self.store.tasks]

            pending = [
                task for task in list(self.store.tasks)
                if str(task.status) == "complete" and not bool(task.post_processed)
            ]
            for task in pending:
                self._maybe_schedule_group_post_process(task)
            scheduled = len(set(self._post_process_jobs) - jobs_before)
            self._poll_game_watch()
            self._maybe_schedule_launcher_repair()
            legacy_backups_migrated = self._migrate_all_legacy_backups()

            result = {
                "ok": not bool(refresh_error),
                "tasks": len(tasks),
                "pending_post_process_before": len(pending_before),
                "pending_post_process": len(pending),
                "scheduled": scheduled,
                "legacy_backups_migrated": legacy_backups_migrated,
            }
            if refresh_error:
                result["message"] = refresh_error
            return result








    def _installed_record_session_key(self, record: TianyiInstalledGame) -> str:
        """为已安装记录构造稳定会话键。"""
        game_id = str(record.game_id or "").strip()
        install_path = self._normalize_dir_path(str(record.install_path or "").strip())
        if game_id and install_path:
            return f"{game_id}|{install_path}"
        if game_id:
            return f"{game_id}|"
        if install_path:
            return f"|{install_path}"
        return ""

    def _derive_tianyi_launch_token(self, game_id: str) -> str:
        """与 steam_shortcuts 使用同一规则构造 freedeckCY 启动 token。"""
        token = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(game_id or "")).strip("_")
        return token or "game"

    def _snapshot_record_playtime(self, record: TianyiInstalledGame, *, now_ts: Optional[int] = None) -> Dict[str, Any]:
        """输出记录的游玩时长快照（包含进行中的会话增量）。"""
        now = max(0, _safe_int(now_ts, 0)) or _now_wall_ts()
        total_seconds = max(0, _safe_int(record.playtime_seconds, 0))
        sessions = max(0, _safe_int(record.playtime_sessions, 0))
        last_played_at = max(0, _safe_int(record.playtime_last_played_at, 0))
        active_started_at = max(0, _safe_int(record.playtime_active_started_at, 0))
        active_app_id = max(0, _safe_int(record.playtime_active_app_id, 0))

        active_seconds = 0
        active = bool(active_started_at > 0 and active_app_id > 0)
        if active and now > active_started_at:
            active_seconds = min(now - active_started_at, PLAYTIME_SESSION_MAX_SECONDS)
        snapshot_seconds = total_seconds + active_seconds
        if active_seconds > 0:
            last_played_at = max(last_played_at, now)

        return {
            "seconds": snapshot_seconds,
            "sessions": sessions,
            "last_played_at": last_played_at,
            "active": active,
            "active_app_id": active_app_id,
            "active_started_at": active_started_at,
            "active_seconds_included": active_seconds,
        }

    async def _resolve_installed_record_by_app_id(self, app_id_unsigned: int) -> Optional[TianyiInstalledGame]:
        """按 Steam AppID 定位已安装记录，必要时自动回填 appid 缓存。"""
        target_app_id = max(0, int(app_id_unsigned or 0))
        if target_app_id <= 0:
            return None

        records = list(self.store.installed_games or [])
        for record in records:
            if max(0, _safe_int(record.steam_app_id, 0)) == target_app_id:
                return record

        # 慢路径优化：一次性读取 shortcuts，避免对每条记录重复解析 shortcuts.vdf。
        shortcut_index: Dict[str, Any] = {}
        try:
            shortcut_index = await asyncio.to_thread(list_tianyi_shortcuts_sync)
        except Exception:
            shortcut_index = {}

        by_token = shortcut_index.get("by_token", {}) if isinstance(shortcut_index, dict) else {}
        if isinstance(by_token, dict) and by_token:
            matched: Optional[TianyiInstalledGame] = None
            needs_save = False

            for record in records:
                game_id = str(record.game_id or "").strip()
                if not game_id:
                    continue
                token = self._derive_tianyi_launch_token(game_id)
                row = by_token.get(token)
                if not isinstance(row, dict):
                    continue
                resolved_app_id = max(0, _safe_int(row.get("appid_unsigned"), 0))
                if resolved_app_id <= 0:
                    continue
                if resolved_app_id != max(0, _safe_int(record.steam_app_id, 0)):
                    record.steam_app_id = resolved_app_id
                    needs_save = True
                if resolved_app_id == target_app_id and matched is None:
                    matched = record

            if needs_save:
                await asyncio.to_thread(self.store.save)
            return matched

        matched: Optional[TianyiInstalledGame] = None
        needs_save = False
        for record in records:
            game_id = str(record.game_id or "").strip()
            if not game_id:
                continue
            try:
                shortcut = await asyncio.to_thread(resolve_tianyi_shortcut_sync, game_id=game_id)
            except Exception:
                continue
            if not bool(shortcut.get("ok")):
                continue
            resolved_app_id = max(0, _safe_int(shortcut.get("appid_unsigned"), 0))
            if resolved_app_id <= 0:
                continue
            if resolved_app_id != max(0, _safe_int(record.steam_app_id, 0)):
                record.steam_app_id = resolved_app_id
                needs_save = True
            if resolved_app_id == target_app_id and matched is None:
                matched = record

        if needs_save:
            await asyncio.to_thread(self.store.save)
        return matched

    async def _recover_playtime_sessions_from_store(self) -> None:
        """从 state.json 恢复进行中的游玩会话。"""
        now = _now_wall_ts()
        recovered: Dict[str, Dict[str, Any]] = {}
        stale_updated = False

        for record in list(self.store.installed_games or []):
            active_started_at = max(0, _safe_int(record.playtime_active_started_at, 0))
            active_app_id = max(0, _safe_int(record.playtime_active_app_id, 0))
            if active_started_at <= 0 or active_app_id <= 0:
                continue

            age = max(0, now - active_started_at)
            if age > PLAYTIME_STALE_SESSION_SECONDS:
                record.playtime_active_started_at = 0
                record.playtime_active_app_id = 0
                stale_updated = True
                continue

            key = self._installed_record_session_key(record)
            if not key:
                continue
            recovered[key] = {
                "game_id": str(record.game_id or "").strip(),
                "install_path": str(record.install_path or "").strip(),
                "app_id": active_app_id,
                "started_at": active_started_at,
            }

        async with self._playtime_lock:
            self._playtime_sessions = recovered

        if stale_updated:
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(installed=True)

    async def _finalize_active_playtime_sessions(self, *, reason: str = "") -> None:
        """在服务关闭等场景结算所有活跃游玩会话。"""
        del reason  # 预留给后续诊断扩展。

        async with self._playtime_lock:
            active_sessions = dict(self._playtime_sessions or {})
            self._playtime_sessions = {}

        if not active_sessions:
            return

        now = _now_wall_ts()
        changed = False
        for session in active_sessions.values():
            game_id = str(session.get("game_id", "") or "").strip()
            install_path = str(session.get("install_path", "") or "").strip()
            started_at = max(0, _safe_int(session.get("started_at"), 0))

            record = self._find_installed_record(game_id=game_id, install_path=install_path)
            if record is None and game_id:
                record = self._find_installed_record(game_id=game_id)
            if record is None:
                continue

            record_changed = False
            if started_at > 0 and now > started_at:
                added = min(now - started_at, PLAYTIME_SESSION_MAX_SECONDS)
                if added > 0:
                    record.playtime_seconds = max(0, _safe_int(record.playtime_seconds, 0)) + added
                    record.playtime_sessions = max(0, _safe_int(record.playtime_sessions, 0)) + 1
                    record.playtime_last_played_at = max(0, now)
                    record_changed = True
            if max(0, _safe_int(record.playtime_active_started_at, 0)) > 0:
                record.playtime_active_started_at = 0
                record_changed = True
            if max(0, _safe_int(record.playtime_active_app_id, 0)) > 0:
                record.playtime_active_app_id = 0
                record_changed = True

            if record_changed:
                record.updated_at = now
                changed = True

        if changed:
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(installed=True)

    async def record_game_action(self, *, phase: str, app_id: str, action_name: str = "") -> Dict[str, Any]:
        """记录 Steam 启动/退出事件并累计游玩时长。"""
        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in {"start", "end"}:
            return {"accepted": False, "reason": "invalid_phase", "message": "无效的 phase"}

        app_id_unsigned = max(0, _safe_int(app_id, 0))
        if app_id_unsigned <= 0:
            return {"accepted": False, "reason": "invalid_app_id", "message": "无效的 app_id"}

        normalized_action = str(action_name or "").strip()
        if normalized_phase == "start" and normalized_action and normalized_action != "LaunchApp":
            return {
                "accepted": False,
                "reason": "ignored_action",
                "message": "非 LaunchApp 事件已忽略",
                "action_name": normalized_action,
            }

        record = await self._resolve_installed_record_by_app_id(app_id_unsigned)
        if record is None:
            return {
                "accepted": False,
                "reason": "app_not_managed",
                "message": "该 AppID 不属于 freedeckCY 安装记录",
                "app_id": app_id_unsigned,
            }

        session_key = self._installed_record_session_key(record)
        if not session_key:
            return {"accepted": False, "reason": "record_invalid", "message": "已安装记录无效"}

        now = _now_wall_ts()
        changed = False
        added_seconds = 0
        now_record = self._find_installed_record(game_id=record.game_id, install_path=record.install_path) or record
        duplicate_start_grace_seconds = 5

        async with self._playtime_lock:
            existing = dict(self._playtime_sessions.get(session_key) or {})
            started_at = max(
                0,
                _safe_int(
                    existing.get("started_at"),
                    _safe_int(now_record.playtime_active_started_at, 0),
                ),
            )

            if normalized_phase == "start":
                if started_at > 0 and now > started_at:
                    elapsed = now - started_at
                    if elapsed > duplicate_start_grace_seconds:
                        added_seconds = min(elapsed, PLAYTIME_SESSION_MAX_SECONDS)
                        if added_seconds > 0:
                            now_record.playtime_seconds = max(0, _safe_int(now_record.playtime_seconds, 0)) + added_seconds
                            now_record.playtime_sessions = max(0, _safe_int(now_record.playtime_sessions, 0)) + 1
                            now_record.playtime_last_played_at = max(0, now)
                            changed = True

                self._playtime_sessions[session_key] = {
                    "game_id": str(now_record.game_id or "").strip(),
                    "install_path": str(now_record.install_path or "").strip(),
                    "app_id": app_id_unsigned,
                    "started_at": now,
                }
                if max(0, _safe_int(now_record.playtime_active_started_at, 0)) != now:
                    now_record.playtime_active_started_at = now
                    changed = True
                if max(0, _safe_int(now_record.playtime_active_app_id, 0)) != app_id_unsigned:
                    now_record.playtime_active_app_id = app_id_unsigned
                    changed = True
                if max(0, _safe_int(now_record.steam_app_id, 0)) != app_id_unsigned:
                    now_record.steam_app_id = app_id_unsigned
                    changed = True
            else:
                if started_at > 0 and now > started_at:
                    added_seconds = min(now - started_at, PLAYTIME_SESSION_MAX_SECONDS)
                    if added_seconds > 0:
                        now_record.playtime_seconds = max(0, _safe_int(now_record.playtime_seconds, 0)) + added_seconds
                        now_record.playtime_sessions = max(0, _safe_int(now_record.playtime_sessions, 0)) + 1
                        now_record.playtime_last_played_at = max(0, now)
                        changed = True

                if session_key in self._playtime_sessions:
                    self._playtime_sessions.pop(session_key, None)
                if max(0, _safe_int(now_record.playtime_active_started_at, 0)) > 0:
                    now_record.playtime_active_started_at = 0
                    changed = True
                if max(0, _safe_int(now_record.playtime_active_app_id, 0)) > 0:
                    now_record.playtime_active_app_id = 0
                    changed = True
                if max(0, _safe_int(now_record.steam_app_id, 0)) != app_id_unsigned:
                    now_record.steam_app_id = app_id_unsigned
                    changed = True

            if changed:
                now_record.updated_at = now
                await asyncio.to_thread(self.store.save)

        if changed:
            self._invalidate_panel_cache(installed=True)

        playtime = self._snapshot_record_playtime(now_record, now_ts=now)
        return {
            "accepted": True,
            "reason": "",
            "message": "记录成功",
            "phase": normalized_phase,
            "app_id": app_id_unsigned,
            "game_id": str(now_record.game_id or "").strip(),
            "game_title": str(now_record.game_title or "").strip(),
            "playtime_seconds": max(0, _safe_int(playtime.get("seconds"), 0)),
            "playtime_sessions": max(0, _safe_int(playtime.get("sessions"), 0)),
            "added_seconds": max(0, int(added_seconds or 0)),
        }

    async def get_library_game_time_stats(self, *, app_id: str = "", title: str = "") -> Dict[str, Any]:
        """按 Steam 库页面游戏返回 freedeckCY 时长数据。"""
        app_id_unsigned = max(0, _safe_int(app_id, 0))
        title_raw = str(title or "").strip()
        title_norm = self._normalize_cover_text(title_raw)

        record: Optional[TianyiInstalledGame] = None
        # 先按 AppID 精确匹配，避免 Steam 原有游戏与插件游戏同名时被误判。
        if app_id_unsigned > 0:
            record = await self._resolve_installed_record_by_app_id(app_id_unsigned)
        if record is None and title_norm:
            for candidate in list(self.store.installed_games or []):
                candidate_title = str(candidate.game_title or "").strip()
                if not candidate_title:
                    continue
                candidate_norm = self._normalize_cover_text(candidate_title)
                if not candidate_norm:
                    continue
                if candidate_norm == title_norm or candidate_norm in title_norm or title_norm in candidate_norm:
                    record = candidate
                    break

        if record is None:
            # Steam 原有游戏：不查询 HLTB、不返回时长/日期，前端也不会插入任何块。
            return {
                "managed": False,
                "reason": "not_managed",
                "message": "当前库页面游戏不属于 freedeckCY 安装记录",
                "app_id": app_id_unsigned,
                "title": title_raw,
                "my_playtime_seconds": 0,
                "my_playtime_text": "-",
                "main_story_hours": 0.0,
                "main_story_time_text": "-",
                "total_hours": 0.0,
                "total_time_text": "-",
            }

        game_id = str(record.game_id or "").strip()
        game_title = str(record.game_title or title_raw or "").strip()
        catalog_item = self.catalog.get_by_game_id(game_id) if game_id else None
        categories = str(getattr(catalog_item, "categories", "") or "")
        hltb_app_id = max(0, _safe_int(record.steam_app_id, 0))

        playtime = self._snapshot_record_playtime(record)
        my_playtime_seconds = max(0, _safe_int(playtime.get("seconds"), 0))
        my_playtime_text = _format_playtime_seconds(my_playtime_seconds)

        hltb: Dict[str, Any] = {}
        try:
            hltb = await self.resolve_hltb_stats(
                game_id=game_id,
                title=game_title,
                categories=categories,
                app_id=hltb_app_id,
                force_refresh=False,
            )
        except Exception as exc:
            config.logger.warning("库页面查询 HLTB 时长失败: game=%s error=%s", game_title, exc)

        main_story_hours = 0.0
        total_hours = 0.0
        try:
            main_story_hours = max(0.0, float(hltb.get("main_story_hours", 0.0) or 0.0))
        except Exception:
            main_story_hours = 0.0
        try:
            total_hours = max(0.0, float(hltb.get("total_hours", 0.0) or 0.0))
        except Exception:
            total_hours = 0.0

        return {
            "managed": True,
            "reason": "",
            "message": "",
            "app_id": hltb_app_id or app_id_unsigned,
            "game_id": game_id,
            "title": game_title,
            "my_playtime_seconds": my_playtime_seconds,
            "my_playtime_text": my_playtime_text,
            "my_playtime_active": bool(playtime.get("active")),
            "main_story_hours": main_story_hours,
            "main_story_time_text": str(hltb.get("main_story_text", "") or "").strip() or "-",
            "total_hours": total_hours,
            "total_time_text": str(hltb.get("total_time_text", "") or "").strip() or "-",
        }































    async def get_settings(self) -> Dict[str, Any]:
        """获取下载设置（附带当前环境的 Proton 工具解析结果）。"""
        data = asdict(self.store.settings)
        try:
            steam_root = ""
            data["proton_tool_resolved"] = detect_proton_tool(steam_root)
            data["droiddeck_detected"] = is_droiddeck(steam_root)
        except Exception as exc:
            config.logger.warning("解析 Proton 工具失败: %s", exc)
        return data





























































    async def update_settings(
        self,
        *,
        download_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
        split_count: Optional[int] = None,
        page_size: Optional[int] = None,
        auto_delete_package: Optional[bool] = None,
        auto_install: Optional[bool] = None,
        proton_tool: Optional[str] = None,
        cloud_save_auto_upload: Optional[bool] = None,
        cloud_save_include_emulators: Optional[bool] = None,
        catalog_url: Optional[str] = None,
        community_nickname: Optional[str] = None,
    ) -> Dict[str, Any]:
        """更新下载设置。"""
        if community_nickname is not None:
            # 统一去控制字符/合并空白后再校验长度；空串表示匿名。
            # 放在目录副作用之前校验，避免昵称非法时目录已被改了一半。
            normalized_nickname = normalize_community_nickname(community_nickname)
            if len(normalized_nickname) > COMMUNITY_NICKNAME_MAX:
                raise ValueError(f"社区昵称不能超过 {COMMUNITY_NICKNAME_MAX} 个字符")
            community_nickname = normalized_nickname
        if download_dir is not None:
            raw = str(download_dir).strip()
            if not raw:
                raise ValueError("下载目录不能为空")
            path = os.path.realpath(os.path.expanduser(raw))
            if not path:
                raise ValueError("下载目录无效")
            os.makedirs(path, exist_ok=True)
            download_dir = path
            # 同步插件原有下载目录，避免路径分裂。
            self.plugin.downloads_dir = path
            await self.plugin.set_download_dir(path)
        if install_dir is not None:
            raw = str(install_dir).strip()
            if not raw:
                raise ValueError("安装目录不能为空")
            path = os.path.realpath(os.path.expanduser(raw))
            if not path:
                raise ValueError("安装目录无效")
            os.makedirs(path, exist_ok=True)
            install_dir = path

        self.store.set_settings(
            download_dir=download_dir,
            install_dir=install_dir,
            split_count=split_count,
            page_size=page_size,
            auto_delete_package=auto_delete_package,
            auto_install=True,
            proton_tool=proton_tool,
            cloud_save_auto_upload=cloud_save_auto_upload,
            cloud_save_include_emulators=cloud_save_include_emulators,
            catalog_url=catalog_url,
            community_nickname=community_nickname,
        )
        self._invalidate_panel_cache(all_data=True)
        return asdict(self.store.settings)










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


    def clear_steam_restart_pending(self) -> Dict[str, Any]:
        """清除安装完成后的重启提示状态。"""
        self._steam_restart_pending = {}
        return {"ok": True, "pending": False}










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
        if provider == "tianyi":
            if str(task.share_id or "").strip() == "" or file_id == "" or not cookie:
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
            else:
                access_token = await fetch_access_token(cookie)
                direct_url = await fetch_download_url(
                    cookie, access_token, str(task.share_id or ""), file_id
                )
        except Exception as exc:
            config.logger.warning("重新获取直链失败 task=%s: %s", task.task_id, exc)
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
        add_kwargs = {
            "direct_url": direct_url,
            "cookie": (
                str(self.store.baidu_login.cookie or "").strip()
                if provider == "baidu"
                else ("" if provider == "baidu_openapi" else cookie)
            ),
            "download_dir": str(task.download_dir or "").strip(),
            "out_name": str(task.file_name or "").strip(),
            "split": split,
        }
        if provider in {"baidu", "baidu_openapi"}:
            add_kwargs["referer"] = "https://pan.baidu.com/disk/home"
            add_kwargs["user_agent"] = "pan.baidu.com"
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
            "stage": stage,
            "status": status,
            "install_status": install_status,
            "reason": reason or "未记录具体错误",
            "suggestions": suggestions,
            "can_retry": bool(can_retry),
            "can_fallback": bool(can_fallback),
        }

    @staticmethod
    def _catalog_provider_key(entry: Any) -> str:
        """把 catalog 条目归一成 tianyi/baidu/other，用于换源比较。"""
        server = str(getattr(entry, "server", "") or "").strip().lower()
        url = str(getattr(entry, "down_url", "") or "").lower()
        if server in {"t", "tianyi", "189", "cloud189"} or "189.cn" in url:
            return "tianyi"
        if server in {"b", "baidu", "pan", "yun"} or "baidu.com" in url:
            return "baidu"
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

    def _build_installed_summary(self, limit: int = 8, persist: bool = True) -> Dict[str, Any]:
        """构建已安装游戏预览。

        persist=False 是纯读路径（主界面轮询）：只过滤展示，不修改内存里的
        installed_games。否则 SD 卡瞬时未挂载时面板刷新会把记录从内存裁掉，
        之后任意一次 store.save（设置/任务状态）都会把丢记录落盘。
        """
        normalized_limit = max(0, int(limit or 0))
        visible_items: List[Dict[str, Any]] = []
        kept_records: List[TianyiInstalledGame] = []

        # 过滤已不存在的安装目录，避免主界面展示脏数据。
        records = sorted(self.store.installed_games, key=lambda item: int(item.updated_at or 0), reverse=True)
        for record in records:
            install_path = str(record.install_path or "").strip()
            if not install_path or not os.path.exists(install_path):
                continue
            kept_records.append(record)
            visible_items.append(self._installed_record_to_view(record))

        if persist and len(kept_records) != len(self.store.installed_games):
            self.store.installed_games = kept_records
            self.store.save()

        return {
            "total": len(visible_items),
            "preview": visible_items[:normalized_limit],
        }

    def _find_installed_record(self, *, game_id: str = "", install_path: str = "") -> Optional[TianyiInstalledGame]:
        """查找已安装游戏记录。"""
        target_game_id = str(game_id or "").strip()
        target_install_path = os.path.realpath(os.path.expanduser(str(install_path or "").strip())) if install_path else ""
        for record in self.store.installed_games:
            same_game = bool(target_game_id and str(record.game_id or "") == target_game_id)
            current_install_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
            same_path = bool(target_install_path and current_install_path == target_install_path)
            if same_game or same_path:
                return record
        return None

    def _remove_installed_record_in_memory(
        self,
        *,
        game_id: str = "",
        install_path: str = "",
    ) -> Optional[TianyiInstalledGame]:
        """仅在内存中移除已安装记录，供持久化异常时回退。"""
        target_game_id = str(game_id or "").strip()
        target_install_path = os.path.realpath(os.path.expanduser(str(install_path or "").strip())) if install_path else ""
        for idx, record in enumerate(list(self.store.installed_games)):
            same_game = bool(target_game_id and str(record.game_id or "") == target_game_id)
            current_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
            same_path = bool(target_install_path and current_path == target_install_path)
            if same_game or same_path:
                return self.store.installed_games.pop(idx)
        return None

    def _can_remove_install_path(self, path: str) -> Tuple[bool, str]:
        """卸载前校验路径安全性，避免误删根目录。"""
        raw = str(path or "").strip()
        if not raw:
            return False, "安装路径为空"
        target = os.path.realpath(os.path.expanduser(raw))
        if not target:
            return False, "安装路径无效"

        normalized = target.rstrip(os.sep)
        if not normalized:
            return False, "安装路径无效"

        home_dir = os.path.realpath(os.path.expanduser("~")).rstrip(os.sep)
        install_raw = str(self.store.settings.install_dir or "").strip()
        download_raw = str(self.store.settings.download_dir or "").strip()
        # 空设置不能 realpath("") 变成进程 CWD，否则会把 CWD 误加入保护/允许集合。
        install_root = os.path.realpath(os.path.expanduser(install_raw)).rstrip(os.sep) if install_raw else ""
        download_root = os.path.realpath(os.path.expanduser(download_raw)).rstrip(os.sep) if download_raw else ""

        blocked = {"/", "/home", "/home/deck", home_dir}
        if install_root:
            blocked.add(install_root)
        if download_root:
            blocked.add(download_root)

        if normalized in blocked:
            return False, "目标路径为系统或根目录级路径，已拒绝删除"

        parts = [part for part in normalized.split(os.sep) if part]
        if len(parts) < 2:
            return False, "目标路径层级过浅，已拒绝删除"

        return True, ""

    def _installed_record_to_view(self, record: TianyiInstalledGame) -> Dict[str, Any]:
        """转换已安装游戏展示结构。"""
        size_bytes = max(0, int(record.size_bytes or 0))
        playtime = self._snapshot_record_playtime(record)
        playtime_seconds = max(0, _safe_int(playtime.get("seconds"), 0))
        return {
            "game_id": record.game_id,
            "title": record.game_title,
            "install_path": record.install_path,
            "source_path": record.source_path,
            "status": record.status,
            "size_bytes": size_bytes,
            "size_text": _format_size_bytes(size_bytes) if size_bytes > 0 else "",
            "steam_app_id": max(0, _safe_int(record.steam_app_id, 0)),
            "playtime_seconds": playtime_seconds,
            "playtime_text": _format_playtime_seconds(playtime_seconds),
            "playtime_sessions": max(0, _safe_int(playtime.get("sessions"), 0)),
            "playtime_last_played_at": max(0, _safe_int(playtime.get("last_played_at"), 0)),
            "playtime_active": bool(playtime.get("active")),
            "platform": str(record.platform or "pc"),
            "emulator": str(record.emulator or ""),
            "rom_path": str(record.rom_path or ""),
            "launcher_path": str(record.launcher_path or ""),
            "updated_at": int(record.updated_at or 0),
        }

    async def list_installed_games(self) -> Dict[str, Any]:
        """已安装游戏完整列表（含目录封面/平台信息）。"""
        records = sorted(
            list(self.store.installed_games),
            key=lambda item: int(item.updated_at or 0),
            reverse=True,
        )
        items: List[Dict[str, Any]] = []
        for record in records:
            view = self._installed_record_to_view(record)
            install_path = str(record.install_path or "").strip()
            view["exists"] = bool(install_path and os.path.isdir(install_path))
            entry = self.catalog.get_by_game_id(record.game_id)
            if entry is not None:
                view["platform"] = entry.platform
                view["cover_url"] = entry.cover_url
                portrait = str(entry.cover_portrait_url or "")
                if not portrait and entry.steam_appid > 0:
                    portrait = self._build_store_square_cover_url(entry.steam_appid)
                view["cover_portrait_url"] = portrait
                if not view.get("steam_appid"):
                    view["steam_appid"] = max(0, _safe_int(entry.steam_appid, 0))
            items.append(view)
        return {"total": len(items), "items": items}

    async def launch_installed_game(self, game_id: str) -> Dict[str, Any]:
        """通过 Steam 拉起已安装游戏。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        app_id = self._resolve_record_app_id(record)
        if app_id <= 0:
            raise ValueError("该游戏缺少 Steam AppID，请从 Steam 库手动启动")

        if str(record.platform or "pc") == "3ds":
            wrapper_path = str(record.launcher_path or "").strip()
            wrapper_text = ""
            if wrapper_path:
                try:
                    wrapper_text = Path(wrapper_path).read_text(encoding="utf-8")
                except Exception:
                    wrapper_text = ""
            if "org.azahar_emu.Azahar" not in wrapper_text:
                if flatpak_installed("org.azahar_emu.Azahar"):
                    try:
                        command = await ensure_emulator("3ds", self.plugin_dir, allow_download=False)
                        await asyncio.to_thread(
                            create_launch_wrapper,
                            command=command,
                            rom_path=str(record.rom_path or ""),
                            wrapper_path=wrapper_path or os.path.join(str(record.install_path or ""), "launch-freedeckcy.sh"),
                            platform_name="3ds",
                        )
                        record.launcher_path = wrapper_path or os.path.join(str(record.install_path or ""), "launch-freedeckcy.sh")
                        await asyncio.to_thread(self.store.save)
                    except Exception as exc:
                        raise ValueError(f"3DS 启动器修复失败：{exc}") from exc
                else:
                    self._maybe_schedule_launcher_repair()
                    raise ValueError("正在安装 Azahar Flatpak，请等待 1–2 分钟后重试")

        await asyncio.to_thread(_launch_external, f"steam://rungameid/{app_id}")
        # 最近游玩只用于货架排序，写失败不能影响“已成功拉起”的返回。
        try:
            await self.mark_game_played(str(record.game_id or ""))
        except Exception as exc:
            config.logger.warning("记录最近游玩失败: %s", exc)
        return {
            "game_id": str(record.game_id or ""),
            "title": str(record.game_title or ""),
            "steam_app_id": app_id,
            "launched": True,
        }

    async def verify_installed_game(self, game_id: str) -> Dict[str, Any]:
        """检查已安装记录、安装目录、启动文件与 Steam 快捷方式。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        entry = self.catalog.get_by_game_id(record.game_id)
        install_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        checks: List[Dict[str, Any]] = []

        path_ok = bool(install_path and os.path.isdir(install_path))
        checks.append({"id": "install_path", "ok": path_ok, "message": "" if path_ok else "安装目录不存在"})

        platform = str(record.platform or "pc").lower()
        executable = ""
        if platform == "pc":
            if path_ok:
                executable = await asyncio.to_thread(self._find_scanned_executable, install_path, entry)
            exe_ok = bool(executable)
            checks.append({"id": "executable", "ok": exe_ok, "message": "" if exe_ok else "未找到可执行文件", "path": executable})
        else:
            rom_path = os.path.realpath(os.path.expanduser(str(record.rom_path or "").strip()))
            rom_ok = bool(rom_path and os.path.isfile(rom_path))
            checks.append({"id": "rom", "ok": rom_ok, "message": "" if rom_ok else "ROM 文件不存在", "path": rom_path})
            launcher_ok = bool(str(record.launcher_path or "").strip() and os.path.isfile(str(record.launcher_path)))
            checks.append({"id": "launcher", "ok": launcher_ok, "message": "" if launcher_ok else "启动脚本不存在"})

        shortcut: Dict[str, Any] = {}
        try:
            shortcut = await asyncio.to_thread(resolve_tianyi_shortcut_sync, game_id=str(record.game_id or ""))
        except Exception:
            shortcut = {}
        shortcut_ok = bool(shortcut.get("ok"))
        checks.append({
            "id": "steam_shortcut",
            "ok": shortcut_ok,
            "message": "" if shortcut_ok else str(shortcut.get("message", "") or "Steam 快捷方式缺失"),
            "appid": _safe_int(shortcut.get("appid_unsigned"), 0),
        })

        critical = {"install_path", "executable", "rom", "launcher"}
        ok = all(item.get("ok") for item in checks if item.get("id") in critical)
        needs_reinstall = not path_ok or (platform == "pc" and not executable) or (platform != "pc" and not any(item.get("ok") for item in checks if item.get("id") == "rom"))
        return {
            "game_id": str(record.game_id or ""),
            "title": str(record.game_title or ""),
            "platform": platform,
            "install_path": install_path,
            "executable": executable,
            "ok": bool(ok),
            "needs_reinstall": bool(needs_reinstall),
            "checks": checks,
        }



    async def installed_health_report(self) -> Dict[str, Any]:
        """扫描全部已安装游戏，汇总健康状态。"""
        items: List[Dict[str, Any]] = []
        for record in list(self.store.installed_games or []):
            try:
                report = await self.verify_installed_game(str(record.game_id or ""))
            except Exception as exc:
                report = {"game_id": str(record.game_id or ""), "title": str(record.game_title or ""), "ok": False, "needs_reinstall": True, "checks": [], "error": str(exc)}
            items.append(report)
        ok_count = sum(1 for item in items if item.get("ok"))
        reinstall_count = sum(1 for item in items if item.get("needs_reinstall"))
        return {"total": len(items), "ok": ok_count, "needs_repair": len(items) - ok_count, "needs_reinstall": reinstall_count, "items": items}

    async def repair_installed_game(self, game_id: str) -> Dict[str, Any]:
        """校验并修复已安装游戏：重建快捷方式、Proton 映射与 Steam 四件套美术。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        before = await self.verify_installed_game(record.game_id)
        if before.get("needs_reinstall"):
            return {"before": before, "after": before, "ok": False, "needs_reinstall": True, "actions": []}

        entry = self.catalog.get_by_game_id(record.game_id)
        install_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        platform = str(record.platform or "pc").lower()
        actions: List[Dict[str, Any]] = []

        cover_info: Dict[str, Any] = {}
        try:
            cover_info = await self.resolve_catalog_cover(
                game_id=str(record.game_id or ""),
                title=str(record.game_title or ""),
                categories=str(getattr(entry, "categories", "") or ""),
            )
        except Exception:
            cover_info = {}

        launch_token = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(record.game_id or "")).strip("_") or "game"
        launch_options = f"freedeckcy:tianyi:{launch_token}"
        display_title = self._derive_display_title_for_steam(str(record.game_title or getattr(entry, "title", "") or "freedeckCY Game"))

        if platform == "pc":
            exe_path = await asyncio.to_thread(self._find_scanned_executable, install_path, entry)
            shortcut = await add_or_update_tianyi_shortcut(
                game_id=str(record.game_id or ""),
                display_name=display_title,
                exe_path=exe_path,
                launch_options=launch_options,
                proton_tool=str(self.store.settings.proton_tool or "auto"),
                cover_landscape_url=str(cover_info.get("cover_url", "") or ""),
                cover_portrait_url=str(cover_info.get("square_cover_url", "") or ""),
                steam_app_id=_safe_int(cover_info.get("app_id"), 0),
            )
        else:
            launcher_path = str(record.launcher_path or "").strip()
            shortcut = await add_or_update_tianyi_shortcut(
                game_id=str(record.game_id or ""),
                display_name=display_title,
                exe_path=launcher_path,
                launch_options=launch_options,
                proton_tool="none",
                cover_landscape_url=str(cover_info.get("cover_url", "") or ""),
                cover_portrait_url=str(cover_info.get("square_cover_url", "") or ""),
                steam_app_id=_safe_int(cover_info.get("app_id"), 0),
            )
        actions.append({"action": "shortcut_and_artwork", "ok": bool(shortcut.get("ok")), "message": str(shortcut.get("message", "") or "")})
        if shortcut.get("ok"):
            appid = _safe_int(shortcut.get("appid_unsigned"), 0)
            if appid > 0 and _safe_int(record.steam_app_id, 0) != appid:
                record.steam_app_id = appid
                record.updated_at = _now_wall_ts()
                await asyncio.to_thread(self.store.save)
        after = await self.verify_installed_game(record.game_id)
        return {"before": before, "after": after, "ok": bool(after.get("ok")), "needs_reinstall": bool(after.get("needs_reinstall")), "actions": actions}

    async def reinstall_installed_game(self, game_id: str) -> Dict[str, Any]:
        """对已安装游戏重新走下载/安装链路（保留原安装目录，不先删文件）。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        entry = self.catalog.get_by_game_id(record.game_id)
        if entry is None:
            raise ValueError("游戏目录中没有该条目，无法重新下载")
        install_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        install_parent = os.path.dirname(install_path) if install_path and os.path.dirname(install_path) != "/" else ""
        result = await self.start_install(
            game_id=str(record.game_id or ""),
            install_dir=install_parent or None,
        )
        tasks = result.get("tasks") if isinstance(result, dict) else []
        return {
            "game_id": str(record.game_id or ""),
            "title": str(record.game_title or getattr(entry, "title", "") or ""),
            "tasks": tasks if isinstance(tasks, list) else [],
            "reused": bool(result.get("reused")) if isinstance(result, dict) else False,
        }

    async def reinstall_installed_games(self, game_ids: Sequence[str]) -> Dict[str, Any]:
        """批量重新下载安装（健康中心「需重下」项），最多 20 个。"""
        ids: List[str] = []
        for value in game_ids or []:
            text = str(value or "").strip()
            if text and text not in ids:
                ids.append(text)
        ids = ids[:20]
        results: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        started = 0
        for game_id in ids:
            try:
                item = await self.reinstall_installed_game(game_id)
                started += 1
                results.append(item)
            except Exception as exc:
                errors.append({"game_id": game_id, "message": _redact_text(_describe_exception(exc))[:300]})
        return {
            "attempted": len(ids),
            "started": started,
            "failed": len(errors),
            "results": results,
            "errors": errors,
        }

    @staticmethod
    def _normalize_scan_title(value: str) -> str:
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())




    def _library_prefs_path(self) -> str:
        return os.path.join(config.DECKY_SEND_DIR, "library_prefs.json")

    async def get_library_prefs(self) -> Dict[str, Any]:
        """收藏 / 隐藏 / 最近游玩摘要（本机持久化）。"""
        return await asyncio.to_thread(_library_get_prefs, self._library_prefs_path())

    async def set_game_favorite(self, game_id: str, favorite: bool) -> Dict[str, Any]:
        """设置收藏标记，返回最新收藏列表。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        return await asyncio.to_thread(
            _library_set_favorite,
            self._library_prefs_path(),
            target,
            bool(favorite),
        )

    async def set_game_hidden(self, game_id: str, hidden: bool) -> Dict[str, Any]:
        """设置隐藏标记，返回最新隐藏列表。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        return await asyncio.to_thread(
            _library_set_hidden,
            self._library_prefs_path(),
            target,
            bool(hidden),
        )

    async def mark_game_played(self, game_id: str) -> Dict[str, Any]:
        """记录一次成功启动（供最近游玩排序）。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        return await asyncio.to_thread(_library_mark_played, self._library_prefs_path(), target)

    def _recent_library_game_ids(self, prefs: Dict[str, Any]) -> List[str]:
        """合并本机 last_played_at 与已安装记录的游玩/更新时间，取最近 60 个。"""
        candidates: Dict[str, int] = {}
        for row in list(prefs.get("recent") or []):
            if not isinstance(row, dict):
                continue
            game_id = str(row.get("game_id") or "").strip()
            played_at = max(0, _safe_int(row.get("last_played_at"), 0))
            if game_id and played_at > 0:
                candidates[game_id] = max(candidates.get(game_id, 0), played_at)

        for record in list(getattr(self.store, "installed_games", []) or []):
            game_id = str(getattr(record, "game_id", "") or "").strip()
            if not game_id:
                continue
            played_at = max(0, _safe_int(getattr(record, "playtime_last_played_at", 0), 0))
            try:
                snapshot = self._snapshot_record_playtime(record)
                played_at = max(played_at, _safe_int(snapshot.get("last_played_at"), 0))
            except Exception:
                pass
            played_at = max(played_at, _safe_int(getattr(record, "updated_at", 0), 0))
            if played_at > 0:
                candidates[game_id] = max(candidates.get(game_id, 0), played_at)

        ordered = sorted(candidates.items(), key=lambda pair: (-pair[1], pair[0]))
        return [game_id for game_id, _ in ordered[:LIBRARY_RECENT_LIMIT]]

    async def list_my_games(self, kind: str = "favorite") -> Dict[str, Any]:
        """收藏 / 最近 / 隐藏货架，卡片字段与 list_catalog 完全一致。"""
        kind_key = str(kind or "").strip().lower()
        # 前端货架 chip 使用 "favorites"，后端规范值是 "favorite"，这里兼容两者。
        kind_key = {"favorites": "favorite"}.get(kind_key, kind_key)
        if kind_key not in {"favorite", "recent", "hidden"}:
            kind_key = "favorite"

        prefs = await asyncio.to_thread(_library_get_prefs, self._library_prefs_path())
        if kind_key == "hidden":
            game_ids = list(prefs.get("hidden") or [])
        elif kind_key == "recent":
            game_ids = self._recent_library_game_ids(prefs)
        else:
            game_ids = list(prefs.get("favorites") or [])

        allowed = ["pc", *available_platforms()]
        items = self.catalog.display_items_for_ids(game_ids, allowed_platforms=allowed)
        return {"kind": kind_key, "total": len(items), "items": items}

    # ------------------------------------------------------------------
    # 游戏启动配置中心
    # ------------------------------------------------------------------

    def _game_profiles_path(self) -> str:
        """启动配置文件路径（<DECKY_SEND_DIR>/game_profiles.json）。"""
        return game_profiles.profile_path()

    def _catalog_entry_for_game(self, game_id: str) -> Any:
        """按 game_id 取目录条目；目录未加载/缺字段时返回 None。"""
        target = str(game_id or "").strip()
        if not target:
            return None
        catalog = getattr(self, "catalog", None)
        if catalog is None:
            return None
        try:
            entry = catalog.get_by_game_id(target)
        except Exception:
            entry = None
        if entry is not None:
            return entry
        try:
            for item in list(getattr(catalog, "entries", []) or []):
                if str(getattr(item, "game_id", "") or "") == target:
                    return item
        except Exception:
            pass
        return None

    def _profile_game_meta(self, game_id: str) -> Dict[str, Any]:
        """返回启动配置所需的平台/模拟器/安装态信息（含已安装记录对象）。"""
        target = str(game_id or "").strip()
        record = self._find_installed_record(game_id=target) if target else None
        entry = self._catalog_entry_for_game(target)
        if record is not None:
            platform = str(record.platform or "pc").strip().lower() or "pc"
            emulator = str(record.emulator or "").strip()
            if not emulator and platform != "pc":
                emulator = emulator_name_for_platform(platform) or ""
            # 3DS CIA 是 Azahar 内部安装、没有独立启动脚本；emulator 置空让前端
            # 隐藏「模拟器参数」（与 3DS ROM 区分）。未安装时无法判断资源类型，保持原值。
            if platform == "3ds" and not str(getattr(record, "rom_path", "") or "").strip():
                emulator = ""
            return {
                "installed": True,
                "platform": platform,
                "emulator": emulator,
                "record": record,
                "entry": entry,
            }
        platform = str(getattr(entry, "platform", "") or "pc").strip().lower() or "pc"
        emulator = emulator_name_for_platform(platform) if platform != "pc" else ""
        return {
            "installed": False,
            "platform": platform,
            "emulator": emulator,
            "record": None,
            "entry": entry,
        }

    @staticmethod
    def _profile_view(
        game_id: str,
        profile: Dict[str, Any],
        meta: Dict[str, Any],
        *,
        applied: bool = False,
        requires_steam_restart: bool = False,
        message: str = "",
    ) -> Dict[str, Any]:
        """统一 callable 返回的 data 结构。"""
        data = profile if isinstance(profile, dict) else game_profiles.empty_profile(game_id)
        return {
            "game_id": str(game_id or ""),
            "platform": str(meta.get("platform") or "pc"),
            "emulator": str(meta.get("emulator") or ""),
            "installed": bool(meta.get("installed")),
            "has_profile": game_profiles.has_profile(data),
            "launch_args": str(data.get("launch_args") or ""),
            "emulator_args": str(data.get("emulator_args") or ""),
            "env": dict(data.get("env") or {}),
            "proton_tool": str(data.get("proton_tool") or game_profiles.DEFAULT_PROTON_TOOL),
            "notes": str(data.get("notes") or ""),
            "updated_at": max(0, _safe_int(data.get("updated_at"), 0)),
            "applied": bool(applied),
            "requires_steam_restart": bool(requires_steam_restart),
            "message": str(message or ""),
        }

    async def _load_game_profile(self, game_id: str) -> Dict[str, Any]:
        target = str(game_id or "").strip()
        if not target:
            return game_profiles.empty_profile("")
        try:
            return await asyncio.to_thread(
                game_profiles.get_profile,
                target,
                path=self._game_profiles_path(),
            )
        except Exception as exc:
            config.logger.warning("读取启动配置失败 game=%s: %s", target, exc)
            return game_profiles.empty_profile(target)

    def _profile_restart_pending(self, game_id: str) -> bool:
        """该游戏的 Steam 重启提示是否仍未处理（仅内存态）。"""
        pending = getattr(self, "_steam_restart_pending", None)
        if not isinstance(pending, dict) or not pending.get("pending"):
            return False
        return str(pending.get("game_id") or "") == str(game_id or "")

    async def _profile_applied_state(self, meta: Dict[str, Any], profile: Dict[str, Any]) -> Tuple[bool, str]:
        """重新打开详情时判断已保存配置是否真的已经应用。

        - PC：Steam 快捷方式 LaunchOptions 必须与 token+launch_args 完全一致；
        - 模拟器：启动脚本存在且包含配置的额外参数/环境变量；
        - 3DS CIA：没有独立启动脚本，返回未应用 + 说明。
        """
        record = meta.get("record")
        if record is None:
            return False, ""
        game_id = str(getattr(record, "game_id", "") or profile.get("game_id") or "")
        platform = str(meta.get("platform") or "pc").strip().lower() or "pc"
        if platform == "pc":
            expected_launch = self._build_profile_launch_options(game_id, profile)
            token = self._derive_tianyi_launch_token(game_id)
            try:
                listing = await asyncio.to_thread(list_tianyi_shortcuts_sync)
            except Exception as exc:
                config.logger.warning("读取 Steam 快捷方式失败 game=%s: %s", game_id, exc)
                return False, "无法读取 Steam 快捷方式，暂时无法确认启动配置是否生效"
            by_token = listing.get("by_token") if isinstance(listing, dict) else {}
            row = by_token.get(token) if isinstance(by_token, dict) else None
            if not isinstance(row, dict):
                return False, "未找到 Steam 快捷方式，重新保存可再次应用"
            if str(row.get("launch_options") or "").strip() == expected_launch:
                return True, "启动配置已应用"
            return False, "启动配置已保存，但尚未应用到 Steam 快捷方式（重新保存可重试）"

        if platform == "3ds" and not str(getattr(record, "rom_path", "") or "").strip():
            return False, "3DS CIA 游戏没有独立启动脚本，暂不支持应用启动参数"
        install_path = str(getattr(record, "install_path", "") or "").strip()
        wrapper_path, reason = self._safe_profile_wrapper_path(record, install_path)
        if not wrapper_path:
            return False, reason or "启动脚本路径无效"
        try:
            text = Path(wrapper_path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            text = ""
        if not text:
            return False, "启动脚本不存在，重新保存可重新生成"
        emulator_args = str(profile.get("emulator_args") or "").strip()
        if emulator_args:
            try:
                tokens = shlex.split(emulator_args)
            except ValueError:
                tokens = []
            sequence = " ".join(shlex.quote(token) for token in tokens)
            if sequence and sequence not in text:
                return False, "模拟器参数尚未写入启动脚本（重新保存可重试）"
        for key, value in dict(profile.get("env") or {}).items():
            if f"export {key}={shlex.quote(str(value))}" not in text:
                return False, "环境变量尚未写入启动脚本（重新保存可重试）"
        return True, "模拟器启动配置已应用"

    async def get_game_profile(self, game_id: str) -> Dict[str, Any]:
        """读取单个游戏的启动配置（不应用，返回保存值 + 当前是否已生效）。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        profile = await self._load_game_profile(target)
        meta = self._profile_game_meta(target)
        has_profile = game_profiles.has_profile(profile)
        applied = False
        requires_steam_restart = False
        if not has_profile:
            message = "尚未保存启动配置"
        elif not meta.get("installed"):
            message = "配置已保存；该游戏未安装，安装后自动生效"
        else:
            applied, message = await self._profile_applied_state(meta, profile)
            if applied and str(meta.get("platform") or "pc") == "pc":
                requires_steam_restart = self._profile_restart_pending(target)
        return self._profile_view(
            target,
            profile,
            meta,
            applied=applied,
            requires_steam_restart=requires_steam_restart,
            message=message,
        )

    async def update_game_profile(
        self,
        game_id: str,
        *,
        launch_args: Optional[Any] = None,
        emulator_args: Optional[Any] = None,
        env: Optional[Any] = None,
        proton_tool: Optional[Any] = None,
        notes: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """保存启动配置；游戏已安装时立即尝试应用。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        profile = await asyncio.to_thread(
            game_profiles.upsert_profile,
            target,
            launch_args=launch_args,
            emulator_args=emulator_args,
            env=env,
            proton_tool=proton_tool,
            notes=notes,
            path=self._game_profiles_path(),
        )
        meta = self._profile_game_meta(target)
        if not meta["installed"]:
            return self._profile_view(
                target,
                profile,
                meta,
                applied=False,
                requires_steam_restart=False,
                message="启动配置已保存；该游戏未安装，安装后自动生效",
            )
        result = await self._apply_game_profile(target, meta, profile)
        return self._profile_view(
            target,
            profile,
            meta,
            applied=bool(result.get("applied")),
            requires_steam_restart=bool(result.get("requires_steam_restart")),
            message=str(result.get("message") or ""),
        )

    async def reset_game_profile(self, game_id: str) -> Dict[str, Any]:
        """删除启动配置；已安装游戏恢复默认启动参数。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        try:
            deleted = bool(
                await asyncio.to_thread(
                    game_profiles.delete_profile,
                    target,
                    path=self._game_profiles_path(),
                )
            )
        except Exception as exc:
            config.logger.warning("删除启动配置失败 game=%s: %s", target, exc)
            raise
        profile = game_profiles.empty_profile(target)
        meta = self._profile_game_meta(target)
        if not meta["installed"]:
            message = "已删除启动配置；该游戏未安装，无需恢复默认参数" if deleted else "没有已保存的启动配置"
            return self._profile_view(
                target,
                profile,
                meta,
                applied=False,
                requires_steam_restart=False,
                message=message,
            )
        result = await self._apply_game_profile(target, meta, profile, reset=True)
        return self._profile_view(
            target,
            profile,
            meta,
            applied=bool(result.get("applied")),
            requires_steam_restart=bool(result.get("requires_steam_restart")),
            message=str(result.get("message") or ""),
        )

    async def _apply_game_profile(
        self,
        game_id: str,
        meta: Dict[str, Any],
        profile: Dict[str, Any],
        *,
        reset: bool = False,
    ) -> Dict[str, Any]:
        """把配置应用到已安装游戏；失败不抛异常，返回 applied/message。"""
        record = meta.get("record")
        if record is None:
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": "未找到已安装游戏记录，配置已保存",
            }
        platform = str(meta.get("platform") or "pc").strip().lower() or "pc"
        try:
            if platform == "pc":
                return await self._apply_profile_to_pc(str(game_id or ""), record, profile, reset=reset)
            return await self._apply_profile_to_emulator(
                str(game_id or ""), record, profile, platform=platform, reset=reset
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.warning("应用启动配置失败 game=%s platform=%s: %s", game_id, platform, exc)
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": f"应用启动配置失败：{exc}",
            }

    def _resolve_profile_proton_tool(self, profile: Dict[str, Any]) -> str:
        """空/auto 用全局设置；none/skip 原样返回（由写映射方跳过）。"""
        requested = str(profile.get("proton_tool") or "").strip() or game_profiles.DEFAULT_PROTON_TOOL
        if requested.lower() == game_profiles.DEFAULT_PROTON_TOOL:
            settings = getattr(self.store, "settings", None)
            global_tool = str(getattr(settings, "proton_tool", "") or "").strip()
            return global_tool or game_profiles.DEFAULT_PROTON_TOOL
        return requested

    def _build_profile_launch_options(self, game_id: str, profile: Dict[str, Any]) -> str:
        """LaunchOptions = freedeckcy:tianyi:<token> + 可选空格分隔的启动参数。"""
        token = self._derive_tianyi_launch_token(game_id)
        launch_options = f"freedeckcy:tianyi:{token}"
        launch_args = str(profile.get("launch_args") or "").strip()
        if launch_args:
            launch_options = f"{launch_options} {launch_args}"
        return launch_options

    async def _apply_profile_to_pc(
        self,
        game_id: str,
        record: Any,
        profile: Dict[str, Any],
        *,
        reset: bool = False,
    ) -> Dict[str, Any]:
        """已安装 PC 游戏：更新已有 Steam 快捷方式的 LaunchOptions / Proton 映射。"""
        entry = self._catalog_entry_for_game(game_id)
        install_path = str(getattr(record, "install_path", "") or "").strip()
        exe_path = ""
        if install_path:
            # 目录不存在时 _find_scanned_executable 自身返回空；保留统一入口便于测试打桩。
            exe_path = await asyncio.to_thread(self._find_scanned_executable, install_path, entry)
        if not exe_path:
            if reset:
                message = "恢复默认启动参数失败：未在安装目录找到可执行文件"
            else:
                message = "未在安装目录找到可执行文件，启动配置已保存（重新安装或修复后自动生效）"
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": message,
            }

        launch_options = self._build_profile_launch_options(game_id, profile)
        proton_tool = self._resolve_profile_proton_tool(profile)
        try:
            result = await update_tianyi_shortcut_launch(
                game_id=game_id,
                launch_options=launch_options,
                proton_tool=proton_tool,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": f"更新 Steam 快捷方式失败：{exc}",
            }

        if not isinstance(result, dict) or not result.get("ok"):
            reason = str((result or {}).get("message") if isinstance(result, dict) else "") or "未知错误"
            prefix = "恢复默认启动参数失败" if reset else "启动配置已保存，但应用失败"
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": f"{prefix}：{reason}",
            }

        launch_args = str(profile.get("launch_args") or "").strip()
        if reset:
            message = "已恢复默认启动选项；请重启 Steam 后生效"
        elif launch_args:
            message = "启动参数已应用；请重启 Steam 后生效"
        else:
            message = "启动配置已应用；请重启 Steam 后生效"
        proton = result.get("proton") if isinstance(result.get("proton"), dict) else {}
        if proton and not proton.get("ok") and not proton.get("skipped"):
            detail = str(proton.get("message") or "").strip()
            message += f"（Proton 映射未生效{f'：{detail}' if detail else ''}）"
        try:
            self._steam_restart_pending = {
                "pending": True,
                "game_id": game_id,
                "title": str(getattr(record, "game_title", "") or ""),
                "app_id": _safe_int(result.get("appid_unsigned"), 0),
                "updated_at": _now_wall_ts(),
            }
        except Exception:
            pass
        return {"applied": True, "requires_steam_restart": True, "message": message}

    def _safe_profile_wrapper_path(self, record: Any, install_path: str) -> tuple[str, str]:
        """解析可安全重写的启动脚本路径；不安全时返回 (\"\", 原因)。"""
        install_real = os.path.realpath(os.path.expanduser(str(install_path or "").strip())) if install_path else ""
        if not install_real or not os.path.isdir(install_real):
            return "", "安装目录不存在"
        home_real = os.path.realpath(os.path.expanduser("~"))
        if install_real in {os.sep, home_real}:
            return "", "安装目录层级不安全，已拒绝重写"
        raw = str(getattr(record, "launcher_path", "") or "").strip()
        if not raw:
            raw = os.path.join(install_real, "launch-freedeckcy.sh")
        wrapper_real = os.path.realpath(os.path.expanduser(raw))
        if not _is_within_dir(wrapper_real, install_real):
            return "", "启动脚本不在安装目录内，已拒绝重写"
        if os.path.lexists(wrapper_real):
            if os.path.islink(wrapper_real) or not os.path.isfile(wrapper_real):
                return "", "启动脚本路径不是普通文件，已拒绝重写"
        return wrapper_real, ""

    async def _apply_profile_to_emulator(
        self,
        game_id: str,
        record: Any,
        profile: Dict[str, Any],
        *,
        platform: str,
        reset: bool = False,
    ) -> Dict[str, Any]:
        """已安装模拟器游戏：带参数/环境变量重写 launch-freedeckcy.sh。"""
        platform_name = str(platform or getattr(record, "platform", "") or "pc").strip().lower()
        install_path = str(getattr(record, "install_path", "") or "").strip()
        rom_path = str(getattr(record, "rom_path", "") or "").strip()
        rom_real = os.path.realpath(os.path.expanduser(rom_path)) if rom_path else ""
        if not rom_real:
            if platform_name == "3ds":
                return {
                    "applied": False,
                    "requires_steam_restart": False,
                    "message": "3DS CIA 游戏没有独立 ROM/启动脚本，暂不支持应用启动参数",
                }
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": "未找到可用的 ROM 文件，启动配置已保存（重新安装或修复后自动生效）",
            }

        wrapper_path, reason = self._safe_profile_wrapper_path(record, install_path)
        if not wrapper_path:
            return {"applied": False, "requires_steam_restart": False, "message": reason}

        emulator_args = str(profile.get("emulator_args") or "").strip()
        if emulator_args:
            try:
                shlex.split(emulator_args)
            except ValueError as exc:
                return {
                    "applied": False,
                    "requires_steam_restart": False,
                    "message": f"模拟器启动参数格式错误：{exc}",
                }
        env = dict(profile.get("env") or {})
        try:
            command = await ensure_emulator(platform_name, self.plugin_dir, allow_download=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": f"模拟器不可用，无法重写启动脚本：{exc}",
            }
        try:
            await asyncio.to_thread(
                create_launch_wrapper,
                command=command,
                rom_path=rom_real,
                wrapper_path=wrapper_path,
                platform_name=platform_name,
                extra_args=emulator_args,
                env=env,
            )
        except Exception as exc:
            return {
                "applied": False,
                "requires_steam_restart": False,
                "message": f"重写启动脚本失败：{exc}",
            }

        changed = False
        if str(getattr(record, "launcher_path", "") or "") != wrapper_path:
            record.launcher_path = wrapper_path
            changed = True
        if not str(getattr(record, "emulator", "") or "").strip():
            record.emulator = emulator_name_for_platform(platform_name) or ""
            changed = True
        if changed:
            record.updated_at = _now_wall_ts()
            try:
                await asyncio.to_thread(self.store.save)
            except Exception as exc:
                config.logger.warning("保存模拟器启动配置失败 game=%s: %s", game_id, exc)

        message = "已恢复模拟器默认启动参数，下次启动生效" if reset else "模拟器启动配置已应用，下次启动生效"
        return {"applied": True, "requires_steam_restart": False, "message": message}

    async def _profile_install_overrides(self, game_id: str) -> Dict[str, Any]:
        """安装/扫描补快捷方式时读取 profile，返回可用的覆盖值。"""
        profile = await self._load_game_profile(game_id)
        if not game_profiles.has_profile(profile):
            return {
                "launch_args": "",
                "emulator_args": "",
                "env": {},
                "proton_tool": "",
                "profile": profile,
            }
        emulator_args = str(profile.get("emulator_args") or "").strip()
        if emulator_args:
            try:
                shlex.split(emulator_args)
            except ValueError:
                config.logger.warning("启动配置的模拟器参数格式错误 game=%s，安装时忽略", game_id)
                emulator_args = ""
        return {
            "launch_args": str(profile.get("launch_args") or "").strip(),
            "emulator_args": emulator_args,
            "env": dict(profile.get("env") or {}),
            "proton_tool": str(profile.get("proton_tool") or "").strip(),
            "profile": profile,
        }

    def _profile_install_proton_tool(self, overrides: Dict[str, Any]) -> str:
        """安装时 Proton 工具：profile 显式配置优先，auto/空回退全局设置。"""
        requested = str(overrides.get("proton_tool") or "").strip()
        if requested and requested.lower() != game_profiles.DEFAULT_PROTON_TOOL:
            return requested
        settings = getattr(self.store, "settings", None)
        return str(getattr(settings, "proton_tool", "") or game_profiles.DEFAULT_PROTON_TOOL).strip() or game_profiles.DEFAULT_PROTON_TOOL

    def _profile_install_launch_options(self, game_id: str, launch_args: str) -> str:
        token = self._derive_tianyi_launch_token(game_id)
        launch_options = f"freedeckcy:tianyi:{token}"
        suffix = str(launch_args or "").strip()
        if suffix:
            launch_options = f"{launch_options} {suffix}"
        return launch_options

    # ------------------------------------------------------------------
    # 共享游戏启动配置（Web 1.10.0）
    # ------------------------------------------------------------------

    @staticmethod
    def _profile_share_bool(value: Any) -> bool:
        """前端 payload 可能把 bool 传成字符串，这里统一归一化。"""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value or "").strip().lower() in {"1", "true", "yes", "on", "y"}

    @staticmethod
    def _profile_share_env_key_list(env_keys: Any) -> Optional[List[str]]:
        """把 env_keys 归一化为去重的 key 列表；None 表示“没有显式选择”。"""
        if env_keys is None:
            return None
        if isinstance(env_keys, str):
            raw_items: List[Any] = env_keys.replace("\n", ",").split(",")
        elif isinstance(env_keys, (list, tuple, set)):
            raw_items = list(env_keys)
        else:
            return None
        keys: List[str] = []
        seen = set()
        for item in raw_items:
            key = str(item or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            keys.append(key)
        return keys

    @classmethod
    def _select_share_env(
        cls,
        env: Any,
        *,
        include_env: Any = False,
        env_keys: Any = None,
    ) -> Dict[str, str]:
        """按分享选项挑出安全 env；默认不分享任何 env。"""
        safe_env = game_profiles.sanitize_env(env)
        requested = cls._profile_share_env_key_list(env_keys)
        if requested is not None:
            return {
                key: safe_env[key]
                for key in requested
                if key in safe_env and game_profiles.is_safe_env_key(key)
            }
        if cls._profile_share_bool(include_env):
            return safe_env
        return {}

    @classmethod
    def _shared_profile_view(cls, item: Any, game_id: str = "") -> Optional[Dict[str, Any]]:
        """归一化服务端返回的单条共享配置，保证前端字段形状固定。"""
        if not isinstance(item, dict):
            return None
        shared = game_profiles.normalize_profile(item, game_id)
        return {
            "id": str(item.get("id") or ""),
            "game_id": str(shared.get("game_id") or game_id or ""),
            "platform": str(item.get("platform") or "pc").strip().lower() or "pc",
            "emulator": str(item.get("emulator") or "").strip(),
            "author": str(item.get("author") or "匿名玩家").strip() or "匿名玩家",
            "launch_args": shared["launch_args"],
            "emulator_args": shared["emulator_args"],
            # 服务端已过滤，插件端再次过滤：列表里也不展示危险 env。
            "env": game_profiles.sanitize_env(shared.get("env")),
            "proton_tool": shared["proton_tool"],
            "notes": shared["notes"],
            "updated_at": max(0, _safe_int(item.get("updated_at"), 0)),
            "downloads": max(0, _safe_int(item.get("downloads"), 0)),
            # 兼容性评分/标签字段原样透传（缺省时给出稳定默认值，前端不用判空）。
            "rating_avg": TianyiService._shared_rating_average(item.get("rating_avg")),
            "rating_count": max(0, _safe_int(item.get("rating_count"), 0)),
            "my_rating": max(0, min(5, _safe_int(item.get("my_rating"), 0))),
            "compat_tags": TianyiService._shared_profile_tags(item.get("compat_tags")),
            "tested_app_version": str(item.get("tested_app_version") or "").strip(),
        }

    async def profile_share_context(self) -> Tuple[str, str]:
        """返回共享配置服务的 ``(base_url, device_id)``；不可用时明确报错。"""
        context = await self._community_request_context()
        if context is None:
            raise ValueError("共享配置服务不可用，请检查网络或目录地址")
        base = str(context[0] or "").strip()
        device_id = str(context[1] or "").strip()
        if not base or not device_id:
            raise ValueError("共享配置服务不可用，请检查网络或目录地址")
        return base, device_id

    async def share_game_profile(
        self,
        game_id: str,
        *,
        include_env: bool = False,
        env_keys: Any = None,
        notes: str = "",
    ) -> Dict[str, Any]:
        """把本机启动配置分享到共享服务端。

        默认不分享 env（避免把 PATH/LD_/PYTHON 等敏感变量带上服务端）；
        ``include_env=True`` 时分享全部安全 env，``env_keys`` 显式列出时只分享
        这些 key。本机没有实际配置时抛 ``ValueError``。
        """
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        profile = await self._load_game_profile(target)
        if not game_profiles.has_profile(profile):
            raise ValueError("本机没有可分享的启动配置")
        meta = self._profile_game_meta(target)
        include = self._profile_share_bool(include_env)
        shared_env = self._select_share_env(
            profile.get("env"),
            include_env=include,
            env_keys=env_keys,
        )
        author = self._community_nickname() or "匿名玩家"
        # 用户显式填写的备注优先，否则沿用本机 profile 的备注。
        clean_notes = str(notes or "").strip() or str(profile.get("notes") or "")
        payload: Dict[str, Any] = {
            "game_id": target,
            "platform": str(meta.get("platform") or "pc").strip().lower() or "pc",
            "emulator": str(meta.get("emulator") or "").strip(),
            "author": author,
            "launch_args": str(profile.get("launch_args") or ""),
            "emulator_args": str(profile.get("emulator_args") or ""),
            "env": shared_env,
            "proton_tool": str(profile.get("proton_tool") or game_profiles.DEFAULT_PROTON_TOOL),
            "notes": clean_notes,
        }
        base, device_id = await self.profile_share_context()
        try:
            remote = await profile_share_client.share_profile(payload, device_id, base_url=base)
        except asyncio.CancelledError:
            raise
        except profile_share_client.ProfileShareError as exc:
            raise ValueError(str(exc) or "共享启动配置校验失败") from exc
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("分享启动配置失败 game=%s: %s", target, exc)
            remote = None
        if not isinstance(remote, dict):
            raise ValueError("共享配置服务不可用，请稍后重试")
        return {
            "id": str(remote.get("id") or ""),
            "status": str(remote.get("status") or "pending"),
            "message": str(remote.get("message") or "已提交审核"),
            "game_id": target,
            "shared_env_keys": list(shared_env.keys()),
            "author": str(remote.get("author") or author),
        }

    async def list_shared_game_profiles(self, game_id: str, platform: str = "") -> Dict[str, Any]:
        """读取某游戏的共享启动配置列表；服务不可用返回离线空列表（不抛异常）。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        platform_key = str(platform or "").strip().lower()
        offline: Dict[str, Any] = {
            "items": [],
            "total": 0,
            "source": "server",
            "offline": True,
            "message": "共享配置服务不可用",
        }
        try:
            base, device_id = await self.profile_share_context()
        except ValueError:
            return dict(offline)
        try:
            remote = await profile_share_client.fetch_game_profiles(
                target,
                base_url=base,
                platform=platform_key,
            )
        except asyncio.CancelledError:
            raise
        except community_client.CommunityBannedError:
            # 读列表被 403 时按“服务不可用”处理，不阻塞页面展示。
            return dict(offline)
        except Exception as exc:
            config.logger.warning("读取共享启动配置失败 game=%s: %s", target, exc)
            remote = None
        if not isinstance(remote, dict):
            return dict(offline)
        items: List[Dict[str, Any]] = []
        for raw_item in list(remote.get("items") or []):
            view = self._shared_profile_view(raw_item, target)
            if view is not None:
                items.append(view)
        total = max(self._community_safe_int(remote.get("total")), len(items))
        # 注意：只返回白名单字段视图，不透传 device_id 等服务端内部字段。
        return {
            "items": items,
            "total": total,
            "source": "server",
            "offline": False,
        }

    async def apply_shared_game_profile(
        self,
        game_id: str,
        profile_id: str,
        *,
        env_keys: Any = None,
    ) -> Dict[str, Any]:
        """把一条共享配置应用到本机；默认不应用 env，需显式 ``env_keys``。"""
        target = str(game_id or "").strip()
        shared_id = str(profile_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        if not shared_id:
            raise ValueError("profile_id is empty")
        meta = self._profile_game_meta(target)
        local_platform = str(meta.get("platform") or "pc").strip().lower() or "pc"
        local_emulator = str(meta.get("emulator") or "").strip()
        try:
            base, device_id = await self.profile_share_context()
        except ValueError as exc:
            raise ValueError("网络不可用，请稍后重试") from exc
        try:
            remote = await profile_share_client.fetch_shared_profile(shared_id, base_url=base)
        except asyncio.CancelledError:
            raise
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("读取共享启动配置失败 id=%s: %s", shared_id, exc)
            remote = None
        if not isinstance(remote, dict):
            raise ValueError("共享配置不存在或网络不可用，请稍后重试")

        remote_game_id = str(remote.get("game_id") or "").strip()
        if remote_game_id != target:
            raise ValueError("共享配置与当前游戏不匹配")
        remote_platform = str(remote.get("platform") or "").strip().lower()
        # 服务端配置缺少 platform 时按本机平台为准（服务端契约保证该字段存在）。
        if remote_platform and remote_platform != local_platform:
            raise ValueError(
                f"共享配置平台不匹配（配置为 {remote_platform}，本机为 {local_platform}）"
            )
        remote_emulator = str(remote.get("emulator") or "").strip()
        if remote_emulator and local_emulator and remote_emulator.lower() != local_emulator.lower():
            raise ValueError(
                f"共享配置的模拟器与当前安装不一致（配置为 {remote_emulator}，本机为 {local_emulator}）"
            )

        shared = game_profiles.normalize_profile(remote, target)
        # 共享配置的 env 只保留安全 key；只有用户显式选择时才写入本机。
        # env_keys=None 表示“不应用 env”：保持本机已有 env 不变，避免把共享
        # profile 的环境变量（即使安全）自动带进本机启动脚本。
        safe_env = game_profiles.sanitize_env(shared.get("env"))
        requested = self._profile_share_env_key_list(env_keys)
        update_kwargs: Dict[str, Any] = {
            "launch_args": shared["launch_args"],
            "emulator_args": shared["emulator_args"],
            "proton_tool": shared["proton_tool"],
            "notes": shared["notes"],
        }
        if requested is not None:
            update_kwargs["env"] = {
                key: safe_env[key]
                for key in requested
                if key in safe_env and game_profiles.is_safe_env_key(key)
            }
        updated = await self.update_game_profile(target, **update_kwargs)
        # 应用成功后 best-effort 上报下载计数；失败不影响已经生效的配置。
        try:
            await profile_share_client.download_profile(shared_id, device_id, base_url=base)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.warning("共享配置下载计数上报失败 id=%s: %s", shared_id, exc)
        data = dict(updated) if isinstance(updated, dict) else {}
        data["shared_profile_id"] = shared_id
        data["author"] = str(remote.get("author") or "匿名玩家")
        data["source"] = "server"
        return data

    async def report_shared_profile(self, profile_id: str, reason: str = "用户举报") -> Dict[str, Any]:
        """举报一条共享配置（仅远端；失败抛 ValueError）。"""
        target = str(profile_id or "").strip()
        if not target:
            raise ValueError("profile_id is empty")
        clean_reason = " ".join(str(reason or "").split())[:200] or "用户举报"
        try:
            base, device_id = await self.profile_share_context()
        except ValueError as exc:
            raise ValueError("网络不可用，请稍后重试") from exc
        try:
            remote = await profile_share_client.report_profile(
                target,
                device_id,
                clean_reason,
                base_url=base,
            )
        except asyncio.CancelledError:
            raise
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("举报共享启动配置失败 id=%s: %s", target, exc)
            remote = None
        if not isinstance(remote, dict):
            raise ValueError("举报失败，请稍后重试")
        return {
            "profile_id": target,
            "reported": True,
            "message": str(remote.get("message") or "举报成功"),
            "duplicate": bool(remote.get("duplicate", False)),
            "source": "server",
            "offline": False,
        }


    def _find_scanned_executable(self, install_path: str, entry: Any) -> str:
        """在扫描到的安装目录里找可执行文件（优先 openpath 的 exe）。"""
        root = os.path.realpath(os.path.expanduser(str(install_path or "").strip()))
        if not root or not os.path.isdir(root):
            return ""
        declared = str(getattr(entry, "executable_name", "") or "").strip()
        if declared:
            declared_path = self._find_declared_executable(root, declared)
            if declared_path:
                return declared_path
        openpath = str(getattr(entry, "openpath", "") or "").replace("\\", "/").strip("/")
        if openpath and openpath.lower().endswith(".exe"):
            parts = [part for part in openpath.split("/") if part not in {"", "."}]
            if ".." in parts or openpath.startswith("/"):
                return ""
            target = os.path.realpath(os.path.join(root, *parts))
            if os.path.isfile(target) and _is_within_dir(target, root):
                return target
            target_name = os.path.basename(openpath).lower()
            for dirpath, _dirnames, filenames in os.walk(root):
                for name in filenames:
                    if name.lower() == target_name:
                        return os.path.join(dirpath, name)
        candidates: List[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count(os.sep) - root.count(os.sep) >= 4:
                dirnames[:] = []
            for name in filenames:
                if not name.lower().endswith(".exe"):
                    continue
                lower = name.lower()
                if any(token in lower for token in ("unins", "setup", "redist", "vcredist", "crashreport", "dxsetup")):
                    continue
                candidates.append(os.path.join(dirpath, name))
                if len(candidates) >= 200:
                    break
            if len(candidates) >= 200:
                break
        if not candidates:
            return ""
        title_key = self._normalize_scan_title(str(getattr(entry, "title", "") or ""))
        dir_key = self._normalize_scan_title(os.path.basename(root))
        def rank(path: str):
            stem = self._normalize_scan_title(os.path.splitext(os.path.basename(path))[0])
            score = 0
            if title_key and (stem == title_key or stem.startswith(title_key) or title_key.startswith(stem)):
                score -= 100
            if dir_key and (stem == dir_key or stem.startswith(dir_key) or dir_key.startswith(stem)):
                score -= 50
            try:
                size = os.path.getsize(path)
            except Exception:
                size = 0
            return (score, -size, path)
        return sorted(candidates, key=rank)[0]

    async def scan_installed_games(self) -> Dict[str, Any]:
        """扫描安装目录，把旧版本/手动安装的游戏补回已安装列表。"""
        install_root = self._normalize_existing_dir(str(self.store.settings.install_dir or "").strip())
        if not install_root:
            raise ValueError("当前未设置有效的安装目录")
        records = list(self.store.installed_games or [])
        existing_paths = {
            self._normalize_dir_path(str(record.install_path or "").strip())
            for record in records
            if str(record.install_path or "").strip()
        }
        existing_ids = {str(record.game_id or "").strip() for record in records}

        title_index: Dict[str, Any] = {}
        for entry in list(self.catalog.entries or []):
            for part in re.split(r"[/|｜]", str(entry.title or "")):
                key = self._normalize_scan_title(part)
                if len(key) >= 4 and key not in title_index:
                    title_index[key] = entry

        shortcut_by_name: Dict[str, int] = {}
        shortcut_by_exe: Dict[str, int] = {}
        try:
            shortcut_result = await asyncio.to_thread(list_all_shortcuts_sync)
            for row in list(shortcut_result.get("rows") or []):
                if not isinstance(row, dict):
                    continue
                name_key = self._normalize_scan_title(str(row.get("app_name", "") or ""))
                appid = _safe_int(row.get("appid_unsigned"), 0)
                if name_key and appid > 0:
                    shortcut_by_name.setdefault(name_key, appid)
                exe_real = str(row.get("exe_real", "") or "").strip()
                if exe_real and appid > 0:
                    shortcut_by_exe.setdefault(exe_real, appid)
        except Exception as exc:
            config.logger.warning("扫描 Steam 快捷方式失败: %s", exc)

        skip_names = {"compatdata", "steamapps", "downloads", "lost+found", ".freedeckcy", ".cache"}
        added: List[Dict[str, Any]] = []
        unresolved: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        try:
            children = sorted(os.listdir(install_root))
        except Exception as exc:
            raise ValueError(f"读取安装目录失败：{exc}") from exc

        for name in children[:500]:
            normalized_name = str(name or "").strip()
            if not normalized_name or normalized_name.startswith("."):
                continue
            if normalized_name.lower() in skip_names:
                continue
            install_path = self._normalize_existing_dir(os.path.join(install_root, normalized_name))
            if not install_path:
                continue
            if install_path in existing_paths:
                skipped.append({"install_path": install_path, "reason": "already_recorded"})
                continue
            try:
                size_bytes = _dir_size_bytes(install_path)
            except Exception:
                size_bytes = 0
            if size_bytes <= 0:
                continue

            directory_key = self._normalize_scan_title(normalized_name)
            match = None
            best_len = 0
            for key, entry in title_index.items():
                if directory_key == key or (len(directory_key) >= len(key) and directory_key.startswith(key)):
                    if len(key) > best_len:
                        match = entry
                        best_len = len(key)
            if match is None:
                unresolved.append({"install_path": install_path, "name": normalized_name, "reason": "catalog_no_match"})
                continue
            game_id = str(match.game_id or "").strip()
            if not game_id:
                unresolved.append({"install_path": install_path, "name": normalized_name, "reason": "catalog_missing_game_id"})
                continue
            if game_id in existing_ids:
                skipped.append({"install_path": install_path, "game_id": game_id, "reason": "game_id_recorded"})
                continue

            # 扫描补登记时同样带上已保存的启动配置。
            profile_overrides = await self._profile_install_overrides(game_id)

            platform = str(match.platform or "pc").strip().lower() or "pc"
            rom_path = ""
            if platform != "pc":
                try:
                    rom_path = find_rom_file(
                        install_path,
                        str(match.openpath or ""),
                        platform,
                        strict=True,
                        title=str(match.title or ""),
                    )
                except Exception:
                    rom_path = ""
            display_title = self._derive_display_title_for_steam(str(match.title or normalized_name))
            appid = shortcut_by_name.get(self._normalize_scan_title(str(match.title or "")), 0)
            exe_path = ""
            launcher_path = ""
            shortcut_added = False
            shortcut_error = ""
            if appid <= 0 and platform == "pc":
                exe_path = self._find_scanned_executable(install_path, match)
                if exe_path:
                    appid = shortcut_by_exe.get(os.path.realpath(exe_path), 0)
            if appid <= 0:
                try:
                    launch_options = ""
                    shortcut_appid = 0
                    if platform == "pc":
                        if not exe_path:
                            shortcut_error = "exe_not_found"
                        else:
                            launch_options = self._profile_install_launch_options(
                                game_id or normalized_name,
                                str(profile_overrides.get("launch_args") or ""),
                            )
                            shortcut = await add_or_update_tianyi_shortcut(
                                game_id=game_id,
                                display_name=display_title,
                                exe_path=exe_path,
                                launch_options=launch_options,
                                proton_tool=self._profile_install_proton_tool(profile_overrides),
                                cover_landscape_url=str(match.cover_url or ""),
                                cover_portrait_url=str(match.cover_portrait_url or ""),
                                steam_app_id=_safe_int(match.steam_appid, 0),
                            )
                            if shortcut.get("ok"):
                                shortcut_appid = _safe_int(shortcut.get("appid_unsigned"), 0)
                                shortcut_added = shortcut_appid > 0
                            else:
                                shortcut_error = str(shortcut.get("message", "") or "shortcut_failed")
                    elif rom_path:
                        try:
                            command = await ensure_emulator(platform, self.plugin_dir, allow_download=False)
                            launcher_path = os.path.join(install_path, "launch-freedeckcy.sh")
                            await asyncio.to_thread(
                                create_launch_wrapper,
                                command=command,
                                rom_path=rom_path,
                                wrapper_path=launcher_path,
                                platform_name=platform,
                                extra_args=profile_overrides.get("emulator_args") or "",
                                env=profile_overrides.get("env") or {},
                            )
                            shortcut = await add_or_update_tianyi_shortcut(
                                game_id=game_id,
                                display_name=display_title,
                                exe_path=launcher_path,
                                launch_options=self._profile_install_launch_options(game_id or normalized_name, ""),
                                proton_tool="none",
                                cover_landscape_url=str(match.cover_url or ""),
                                cover_portrait_url=str(match.cover_portrait_url or ""),
                                steam_app_id=_safe_int(match.steam_appid, 0),
                            )
                            if shortcut.get("ok"):
                                shortcut_appid = _safe_int(shortcut.get("appid_unsigned"), 0)
                                shortcut_added = shortcut_appid > 0
                            else:
                                shortcut_error = str(shortcut.get("message", "") or "shortcut_failed")
                        except Exception as exc:
                            shortcut_error = f"emulator_not_ready: {exc}"
                    else:
                        shortcut_error = "rom_not_found"
                    if shortcut_added and shortcut_appid > 0:
                        appid = shortcut_appid
                except Exception as exc:
                    shortcut_error = f"shortcut_failed: {exc}"

            record = TianyiInstalledGame(
                game_id=game_id,
                game_title=str(match.title or normalized_name),
                install_path=install_path,
                source_path=install_path,
                size_bytes=size_bytes,
                steam_app_id=appid,
                platform=platform,
                emulator=emulator_name_for_platform(platform) if platform != "pc" else "",
                rom_path=rom_path,
                launcher_path=launcher_path,
            )
            self.store.upsert_installed_game(record)
            existing_paths.add(install_path)
            existing_ids.add(game_id)
            added.append(
                {
                    "game_id": game_id,
                    "title": record.game_title,
                    "platform": platform,
                    "install_path": install_path,
                    "steam_app_id": appid,
                    "steam_added": shortcut_added,
                    "shortcut_error": shortcut_error,
                }
            )

        # 第二遍：已存在记录但 Steam 里没有快捷方式的 PC 游戏，也补一个。
        shortcut_recovered: List[Dict[str, Any]] = []
        for record in list(self.store.installed_games or []):
            if str(record.platform or "pc").lower() != "pc" or _safe_int(record.steam_app_id, 0) > 0:
                continue
            record_path = self._normalize_dir_path(str(record.install_path or "").strip())
            if not record_path or not (record_path == install_root or record_path.startswith(install_root.rstrip(os.sep) + os.sep)):
                continue
            try:
                entry = self.catalog.get_by_game_id(record.game_id)
            except Exception:
                entry = None
            if entry is None:
                entry = next(
                    (item for item in list(self.catalog.entries or []) if str(item.game_id) == str(record.game_id)),
                    None,
                )
            if entry is None:
                continue
            exe_path = self._find_scanned_executable(record_path, entry)
            if not exe_path:
                continue
            try:
                profile_overrides = await self._profile_install_overrides(str(record.game_id or ""))
                shortcut = await add_or_update_tianyi_shortcut(
                    game_id=str(record.game_id or ""),
                    display_name=self._derive_display_title_for_steam(str(record.game_title or entry.title or "")),
                    exe_path=exe_path,
                    launch_options=self._profile_install_launch_options(
                        str(record.game_id or ""),
                        str(profile_overrides.get("launch_args") or ""),
                    ),
                    proton_tool=self._profile_install_proton_tool(profile_overrides),
                    cover_landscape_url=str(entry.cover_url or ""),
                    cover_portrait_url=str(entry.cover_portrait_url or ""),
                    steam_app_id=_safe_int(entry.steam_appid, 0),
                )
                if shortcut.get("ok"):
                    appid = _safe_int(shortcut.get("appid_unsigned"), 0)
                    if appid > 0:
                        record.steam_app_id = appid
                        record.updated_at = _now_wall_ts()
                        shortcut_recovered.append({"game_id": record.game_id, "title": record.game_title, "steam_app_id": appid})
            except Exception as exc:
                config.logger.warning("扫描补 Steam 快捷方式失败 game=%s: %s", record.game_id, exc)

        if added or shortcut_recovered:
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
        return {
            "install_root": install_root,
            "scanned": len(children),
            "added_count": len(added),
            "added_games": added[:24],
            "steam_recovered_count": len(shortcut_recovered),
            "steam_recovered": shortcut_recovered[:24],
            "skipped_count": len(skipped),
            "unresolved_count": len(unresolved),
            "unresolved_dirs": unresolved[:24],
            "installed_total": len(self.store.installed_games or []),
            "message": (
                f"已补回 {len(added)} 个已安装游戏，补建 {len(shortcut_recovered)} 个 Steam 快捷方式"
                if added or shortcut_recovered
                else "没有发现可补回的已安装游戏（目录名需与目录标题匹配）"
            ),
        }

    async def open_installed_folder(self, game_id: str) -> Dict[str, Any]:
        """用系统文件管理器打开安装目录。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        if not path or not os.path.isdir(path):
            raise ValueError("安装目录不存在")
        await asyncio.to_thread(_launch_external, path)
        return {"game_id": str(record.game_id or ""), "path": _redact_text(path), "opened": True}






























































    # ------------------------------------------------------------------
    # 新能力接入层：本地导入 / Save Vault / 备份迁移 / 下载队列（只读）/
    # 模拟器健康 / 游玩统计 / 共享配置评分
    #
    # 设计约束（与现有下载/安装主流程解耦）：
    # - 只新增独立方法，不修改已有下载、安装、云存档上传链路；
    # - 文件/探测类操作尽量放到 asyncio.to_thread，避免阻塞事件循环；
    # - 恢复类接口只生成计划，真正落盘必须由调用方显式传 plan 且 dry_run=False；
    # - 外部服务/探测不可用时返回可读错误或安全降级，不把网络细节抛给前端。
    # ------------------------------------------------------------------

    SAVE_VAULT_DIRNAME = "save_vault"
    DOWNLOAD_QUEUE_FILENAME = "download_queue.json"
    LOCAL_IMPORT_SUBDIR = "local_import"
    BACKUP_FILE_PREFIX = "freedeckcy-backup"

    @staticmethod
    def _feature_bool(value: Any, default: bool = False) -> bool:
        """前端 payload 的 bool 可能是字符串，这里统一归一化。"""
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n", ""}:
            return False
        return default

    @staticmethod
    def _feature_timestamp(value: Any) -> int:
        """把 int/float/数字字符串时间戳归一化为 UTC epoch 秒。"""
        if value is None:
            return _now_wall_ts()
        if isinstance(value, bool):
            raise ValueError(f"now 不是合法时间: {value!r}")
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"now 不是合法时间: {value!r}") from exc

    @staticmethod
    def _file_sha256(path: str) -> str:
        """计算文件 sha256；读取失败返回空串（快照只记录可读到的哈希）。"""
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return ""
        return digest.hexdigest()

    # -- 公共路径 ------------------------------------------------------

    def _feature_state_root(self) -> str:
        """返回插件本机状态根目录（与 backup_migrate 的 state_dir 对齐）。

        优先使用实际 store 状态文件所在根（``<root>/tianyi/state.json``），
        这样初始化回退到插件 .tmp 目录时也能保持一致；路径只做 abspath/expanduser，
        不做 realpath，避免把 ``config.DECKY_SEND_DIR`` 的符号链接前缀改写掉。
        """
        state_file = str(getattr(self.store, "state_file", "") or "").strip()
        if state_file:
            return os.path.dirname(
                os.path.dirname(os.path.abspath(os.path.expanduser(state_file)))
            )
        raw = str(getattr(config, "DECKY_SEND_DIR", "") or "").strip()
        if raw:
            return os.path.abspath(os.path.expanduser(raw))
        return os.path.abspath(os.path.join(self.plugin_dir, ".tmp", "Decky-send"))

    def _save_vault_root(self) -> str:
        """本地快照索引根目录：``<state_root>/save_vault``。"""
        return os.path.join(self._feature_state_root(), self.SAVE_VAULT_DIRNAME)

    def _download_queue_state_path(self) -> str:
        """下载队列状态文件默认路径：``<state_root>/download_queue.json``。"""
        return os.path.join(self._feature_state_root(), self.DOWNLOAD_QUEUE_FILENAME)

    def _default_backup_output_path(self) -> str:
        """默认备份 zip 输出路径（下载目录中的时间戳文件）。"""
        settings = getattr(self.store, "settings", None)
        directory = str(getattr(settings, "download_dir", "") or "").strip()
        if not directory:
            directory = str(getattr(self.plugin, "downloads_dir", "") or "").strip()
        if not directory:
            directory = str(getattr(config, "DOWNLOADS_DIR", "") or "").strip()
        if not directory:
            directory = os.path.join(os.path.expanduser("~"), "Downloads")
        directory = os.path.abspath(os.path.expanduser(directory))
        filename = f"{self.BACKUP_FILE_PREFIX}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        return os.path.join(directory, filename)

    def _normalize_backup_output_path(self, zip_path: Any) -> str:
        """归一化调用方传入的备份输出路径；目录则自动补默认文件名。"""
        raw = str(zip_path or "").strip()
        if not raw:
            return self._default_backup_output_path()
        expanded = os.path.abspath(os.path.expanduser(raw))
        if os.path.isdir(expanded):
            return os.path.join(expanded, os.path.basename(self._default_backup_output_path()))
        return expanded

    # ------------------------------------------------------------------
    # 1) 本地导入
    # ------------------------------------------------------------------

    def _normalize_scan_roots(self, roots: Any) -> List[str]:
        """归一化扫描根目录；空值使用下载目录 + 安装目录（去重）。"""
        raw_values: List[Any] = []
        if roots is None:
            settings = getattr(self.store, "settings", None)
            raw_values = [
                getattr(settings, "download_dir", "") or "",
                getattr(settings, "install_dir", "") or "",
            ]
        elif isinstance(roots, (str, bytes, os.PathLike)):
            raw_values = [roots]
        else:
            try:
                raw_values = list(roots)
            except TypeError as exc:
                raise ValueError("roots 必须是目录路径或路径列表") from exc

        normalized: List[str] = []
        seen: set = set()
        for raw in raw_values:
            text = str(raw or "").strip()
            if not text:
                continue
            path = os.path.abspath(os.path.expanduser(text))
            if not path:
                continue
            # 用 realpath 做去重键：/var 与 /private/var 这类链接前缀视为同一目录。
            key = os.path.realpath(path)
            if key in seen:
                continue
            seen.add(key)
            normalized.append(path)
        return normalized

    async def scan_local_games(self, roots: Any = None, max_depth: int = 6) -> Dict[str, Any]:
        """扫描本地 ROM/游戏目录并生成导入计划（只读，不写盘）。

        默认扫描下载目录与安装目录；调用 ``local_import.build_import_plan``，
        并尽力把目录条目 / 已安装记录 / 现有 Steam 快捷方式传入用于匹配与去重。
        """
        target_roots = self._normalize_scan_roots(roots)
        try:
            depth = max(0, min(local_import.MAX_DEPTH_LIMIT, int(max_depth)))
        except (TypeError, ValueError):
            depth = local_import.DEFAULT_MAX_DEPTH

        catalog_entries: List[Any] = []
        try:
            catalog_entries = list(getattr(self.catalog, "entries", []) or [])
        except Exception:
            catalog_entries = []
        installed_records = list(self.store.installed_games or [])
        existing_shortcuts: List[Any] = []
        try:
            shortcut_result = await asyncio.to_thread(list_tianyi_shortcuts_sync)
            if isinstance(shortcut_result, Mapping):
                existing_shortcuts = list(shortcut_result.get("rows") or [])
        except Exception as exc:
            config.logger.warning("扫描本地游戏时读取 Steam 快捷方式失败: %s", exc)

        try:
            plan = await asyncio.to_thread(
                local_import.build_import_plan,
                target_roots,
                catalog_entries,
                installed_records,
                existing_shortcuts=existing_shortcuts,
                max_depth=depth,
            )
        except Exception as exc:
            raise ValueError(f"扫描本地游戏失败：{exc}") from exc
        if not isinstance(plan, Mapping):
            plan = {"items": [], "totals": {}, "errors": [], "truncated": False}
        result = dict(plan)
        totals = result.get("totals") if isinstance(result.get("totals"), Mapping) else {}
        result["roots"] = list(target_roots)
        result["max_depth"] = depth
        result["scanned_at"] = _now_wall_ts()
        result["message"] = (
            f"扫描完成：候选 {int(totals.get('candidates', 0) or 0)} 个，"
            f"可导入 {int(totals.get('importable', 0) or 0)} 个"
        )
        return result

    @staticmethod
    def _normalize_local_import_item(raw: Any) -> Optional[Dict[str, Any]]:
        """归一化单个待导入条目；缺少识别字段时按路径即时识别。"""
        if isinstance(raw, Mapping):
            item = dict(raw)
        elif isinstance(raw, str):
            item = {"path": raw}
        else:
            return None
        path = str(item.get("path") or "").strip()
        if not path:
            return None
        if "supported" not in item or "platform" not in item:
            try:
                identified = local_import.identify_file(path)
            except Exception:
                identified = {}
            for key in ("platform", "supported", "emulator", "title", "extension", "steam_appid"):
                if key not in item and key in identified:
                    item[key] = identified[key]
        item["path"] = path
        extension = str(item.get("extension") or os.path.splitext(path)[1] or "").lower()
        item["extension"] = extension
        item.setdefault("archive", extension in local_import.ARCHIVE_EXTENSIONS)
        return item

    @staticmethod
    def _coerce_local_import_items(items: Any) -> List[Dict[str, Any]]:
        """接受扫描计划 dict / 条目列表 / 单条条目，归一化为条目列表。"""
        if items is None:
            return []
        if isinstance(items, Mapping):
            raw_list = items.get("items")
            if raw_list is None:
                raw_list = [items]
        elif isinstance(items, (str, bytes, os.PathLike)):
            raw_list = [items]
        else:
            try:
                raw_list = list(items)
            except TypeError as exc:
                raise ValueError("items 必须是扫描计划或导入条目列表") from exc
        normalized: List[Dict[str, Any]] = []
        for raw in raw_list:
            item = TianyiService._normalize_local_import_item(raw)
            if item is not None:
                normalized.append(item)
        return normalized

    async def import_local_games(self, items: Any) -> Dict[str, Any]:
        """把扫描计划中受支持、非重复的本地游戏写入已安装列表。

        - 只处理 ``supported=True`` 且 ``duplicate=False`` 的条目；
        - 通过 ``local_import.plan_to_install_records`` 转安装记录并写入
          ``store.installed_games``（按 game_id / 原路径去重，保留原路径）；
        - 直接 ROM 记录标记 ``installed``，压缩包记录标记 ``planned``（不解压，
          由后续安装层处理）；两者都会尽可能创建 Steam 快捷方式，失败不阻断导入；
        - 不复制、不解压任何文件。
        """
        entries = self._coerce_local_import_items(items)
        if not entries:
            raise ValueError("未选择要导入的本地游戏")

        skipped: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        candidates: List[Dict[str, Any]] = []
        for item in entries:
            path = str(item.get("path") or "").strip()
            title = str(item.get("title") or os.path.basename(path) or "").strip()
            if bool(item.get("duplicate")):
                skipped.append(
                    {
                        "path": path,
                        "title": title,
                        "reason": "duplicate",
                        "message": "扫描计划已标记为重复项",
                    }
                )
                continue
            if item.get("supported") is False:
                skipped.append(
                    {
                        "path": path,
                        "title": title,
                        "reason": "unsupported_platform",
                        "message": "不支持的平台",
                    }
                )
                continue
            if not path:
                errors.append({"path": "", "title": title, "reason": "invalid_path", "message": "条目缺少路径"})
                continue
            if not os.path.exists(path):
                errors.append(
                    {
                        "path": path,
                        "title": title,
                        "reason": "source_missing",
                        "message": "原始文件或目录不存在（可能已被移动/删除）",
                    }
                )
                continue
            platform = str(item.get("platform") or "").strip().lower()
            if not platform:
                skipped.append(
                    {
                        "path": path,
                        "title": title,
                        "reason": "platform_unknown",
                        "message": "无法识别游戏平台",
                    }
                )
                continue
            extension = str(item.get("extension") or os.path.splitext(path)[1] or "").lower()
            item["extension"] = extension
            item["archive"] = bool(item.get("archive")) or extension in local_import.ARCHIVE_EXTENSIONS
            candidates.append(item)

        if not candidates:
            return {
                "imported": 0,
                "items": [],
                "errors": errors,
                "skipped": skipped,
                "total": 0,
                "message": "没有可导入的本地游戏",
            }

        candidate_meta: Dict[str, Dict[str, Any]] = {}
        for item in candidates:
            key = os.path.realpath(os.path.expanduser(str(item.get("path") or "")))
            candidate_meta[key] = item

        try:
            records = local_import.plan_to_install_records({"items": candidates})
        except Exception as exc:
            raise ValueError(f"生成本地导入记录失败：{exc}") from exc

        now = _now_wall_ts()
        existing_ids = {
            str(record.game_id or "").strip()
            for record in list(self.store.installed_games or [])
        }
        existing_paths: set = set()
        for record in list(self.store.installed_games or []):
            for value in (record.install_path, record.source_path, record.rom_path):
                text = str(value or "").strip()
                if text:
                    existing_paths.add(os.path.realpath(os.path.expanduser(text)))

        imported_views: List[Dict[str, Any]] = []
        appended: List[TianyiInstalledGame] = []
        for record_dict in records:
            game_id = str(record_dict.get("game_id") or "").strip()
            source_path = str(record_dict.get("source_path") or "").strip()
            rom_path = str(record_dict.get("rom_path") or "").strip()
            item_paths = {
                os.path.realpath(os.path.expanduser(value))
                for value in (source_path, rom_path)
                if value
            }
            title = str(record_dict.get("game_title") or record_dict.get("title") or "").strip()
            if game_id and game_id in existing_ids:
                skipped.append(
                    {
                        "path": source_path,
                        "title": title,
                        "reason": "duplicate_game_id",
                        "message": "已存在相同 game_id 的安装记录",
                    }
                )
                continue
            duplicated_path = next((path for path in item_paths if path in existing_paths), "")
            if duplicated_path:
                skipped.append(
                    {
                        "path": source_path,
                        "title": title,
                        "reason": "duplicate_path",
                        "message": f"该路径已有安装记录：{duplicated_path}",
                    }
                )
                continue

            meta = candidate_meta.get(os.path.realpath(os.path.expanduser(source_path)), {})
            is_archive = bool(meta.get("archive"))
            platform_name = str(
                record_dict.get("platform") or meta.get("platform") or ""
            ).strip().lower()
            # 直接 ROM 是可直接游玩的本地游戏；压缩包保持 planned，等安装层解压。
            record_dict["status"] = "planned" if is_archive else "installed"
            record_dict["created_at"] = now
            record_dict["updated_at"] = now
            try:
                record = TianyiInstalledGame.from_dict(record_dict)
            except Exception as exc:
                errors.append(
                    {
                        "path": source_path,
                        "title": title,
                        "reason": "record_invalid",
                        "message": f"生成安装记录失败：{exc}",
                    }
                )
                continue

            if is_archive:
                shortcut = {
                    "ok": False,
                    "reason": "archive_requires_extract",
                    "message": "压缩包已登记为待解压记录；解压后才能创建 Steam 快捷方式",
                }
            elif platform_name == "pc":
                shortcut = {
                    "ok": False,
                    "reason": "pc_executable_required",
                    "message": "PC 游戏需要定位可执行文件后才能创建 Steam 快捷方式",
                }
            else:
                shortcut = await self._create_local_import_shortcut(record)
            if shortcut.get("ok"):
                app_id = _safe_int(shortcut.get("steam_app_id"), 0)
                if app_id > 0:
                    record.steam_app_id = app_id
                launcher_path = str(shortcut.get("launcher_path") or "").strip()
                if launcher_path:
                    record.launcher_path = launcher_path
            else:
                errors.append(
                    {
                        "path": source_path,
                        "title": title,
                        "reason": str(shortcut.get("reason") or "shortcut_failed"),
                        "message": str(shortcut.get("message") or "创建 Steam 快捷方式失败"),
                    }
                )

            self.store.installed_games.append(record)
            appended.append(record)
            if game_id:
                existing_ids.add(game_id)
            existing_paths.update(item_paths)
            view = self._installed_record_to_view(record)
            view["shortcut_created"] = bool(shortcut.get("ok"))
            view["planned"] = record.status == "planned"
            imported_views.append(view)

        if appended:
            try:
                await asyncio.to_thread(self.store.save)
            except Exception as exc:
                for record in appended:
                    try:
                        self.store.installed_games.remove(record)
                    except ValueError:
                        pass
                raise ValueError(f"写入已安装记录失败：{exc}") from exc
            self._invalidate_panel_cache(installed=True)

        message = f"已导入 {len(imported_views)} 个本地游戏"
        if skipped:
            message += f"，跳过 {len(skipped)} 个"
        if errors:
            message += f"，{len(errors)} 个快捷方式/路径问题"
        return {
            "imported": len(imported_views),
            "items": imported_views,
            "errors": errors,
            "skipped": skipped,
            "total": len(entries),
            "message": message,
        }

    async def _create_local_import_shortcut(self, record: TianyiInstalledGame) -> Dict[str, Any]:
        """尽力为本地导入的模拟器游戏创建 Steam 快捷方式（失败不抛异常）。"""
        platform = str(record.platform or "pc").strip().lower() or "pc"
        rom_path = str(record.rom_path or "").strip()
        if platform == "pc":
            return {
                "ok": False,
                "reason": "pc_executable_required",
                "message": "PC 游戏需要可执行文件，本地导入不会复制/解压压缩包",
            }
        if not rom_path or not os.path.isfile(rom_path):
            return {
                "ok": False,
                "reason": "rom_missing",
                "message": "ROM 文件不存在，无法创建 Steam 快捷方式",
            }
        try:
            status = await asyncio.to_thread(emulator_status, platform, self.plugin_dir)
        except Exception as exc:
            return {
                "ok": False,
                "reason": "emulator_probe_failed",
                "message": f"检测模拟器失败：{exc}",
            }
        if not bool(status.get("available")):
            return {
                "ok": False,
                "reason": "emulator_missing",
                "message": f"未安装 {platform.upper()} 模拟器，已导入记录，安装模拟器后可重建快捷方式",
            }

        game_id = str(record.game_id or "").strip()
        try:
            overrides = await self._profile_install_overrides(game_id)
            command = await ensure_emulator(platform, self.plugin_dir, allow_download=False)
        except Exception as exc:
            return {
                "ok": False,
                "reason": "emulator_unavailable",
                "message": f"模拟器不可用（可能需要先安装）：{exc}",
            }

        token = self._derive_tianyi_launch_token(game_id)
        wrapper_path = os.path.join(
            self._feature_state_root(), self.LOCAL_IMPORT_SUBDIR, f"{token}.sh"
        )
        try:
            await asyncio.to_thread(
                create_launch_wrapper,
                command=command,
                rom_path=rom_path,
                wrapper_path=wrapper_path,
                platform_name=platform,
                extra_args=str(overrides.get("emulator_args") or ""),
                env=dict(overrides.get("env") or {}),
            )
        except Exception as exc:
            return {
                "ok": False,
                "reason": "launcher_failed",
                "message": f"生成模拟器启动脚本失败：{exc}",
            }

        try:
            shortcut = await add_or_update_tianyi_shortcut(
                game_id=game_id,
                display_name=self._derive_display_title_for_steam(
                    str(record.game_title or os.path.basename(rom_path) or "")
                ),
                exe_path=wrapper_path,
                launch_options=self._profile_install_launch_options(game_id, ""),
                proton_tool="none",
                steam_app_id=_safe_int(record.steam_app_id, 0),
            )
        except Exception as exc:
            return {
                "ok": False,
                "reason": "shortcut_failed",
                "message": f"创建 Steam 快捷方式失败：{exc}",
                "launcher_path": wrapper_path,
            }
        if not bool(shortcut.get("ok")):
            return {
                "ok": False,
                "reason": "shortcut_failed",
                "message": str(shortcut.get("message") or "创建 Steam 快捷方式失败"),
                "launcher_path": wrapper_path,
            }
        return {
            "ok": True,
            "reason": "",
            "message": "已创建 Steam 快捷方式",
            "launcher_path": wrapper_path,
            "steam_app_id": _safe_int(shortcut.get("appid_unsigned"), 0),
        }

    # ------------------------------------------------------------------
    # 2) Save Vault（本地存档快照索引；只做元数据，不复制存档文件）
    # ------------------------------------------------------------------

    def _flatten_save_source_paths(
        self, source_paths: Any, *, max_files: int = 0
    ) -> Tuple[List[str], Dict[str, Any]]:
        """把存档候选目录/文件展开为普通文件列表（不跟随符号链接）。"""
        limit = max_files if max_files and max_files > 0 else save_vault.MAX_FILES_PER_SNAPSHOT
        files: List[str] = []
        seen: set = set()
        errors: List[str] = []
        checked = 0

        def _add_file(path: str) -> None:
            real = os.path.realpath(path)
            if not real or real in seen:
                return
            if os.path.islink(path) or os.path.islink(real):
                return
            if not os.path.isfile(real):
                return
            seen.add(real)
            files.append(real)

        for raw in list(source_paths or []):
            if len(files) >= limit:
                break
            checked += 1
            try:
                path = str(raw or "").strip()
                if not path:
                    continue
                real = os.path.realpath(os.path.expanduser(path))
                if not real:
                    continue
                if os.path.islink(os.path.expanduser(path)) or os.path.islink(real):
                    continue
                if os.path.isfile(real):
                    _add_file(real)
                    continue
                if not os.path.isdir(real):
                    continue
                base_depth = real.count(os.sep)
                for dirpath, dirnames, filenames in os.walk(real, followlinks=False):
                    if len(files) >= limit:
                        break
                    depth = max(0, dirpath.count(os.sep) - base_depth)
                    if depth >= CLOUD_SAVE_SCAN_MAX_DEPTH:
                        dirnames[:] = []
                    dirnames[:] = sorted(
                        name
                        for name in dirnames
                        if not name.startswith(".")
                        and not os.path.islink(os.path.join(dirpath, name))
                    )
                    for name in sorted(filenames):
                        if name.startswith("."):
                            continue
                        if len(files) >= limit:
                            break
                        _add_file(os.path.join(dirpath, name))
            except Exception as exc:
                if len(errors) < 20:
                    errors.append(f"{raw}: {exc}")
        files.sort()
        return files[:limit], {
            "checked_sources": checked,
            "file_count": len(files[:limit]),
            "truncated": len(files) >= limit,
            "errors": errors,
        }

    def _build_save_vault_entries(
        self, files: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """把文件列表转成 save_vault 快照条目（相对公共基目录 + 大小/哈希）。"""
        usable: List[str] = []
        for raw in list(files or []):
            path = str(raw or "").strip()
            if not path:
                continue
            real = os.path.realpath(os.path.expanduser(path))
            if real and os.path.isfile(real):
                usable.append(real)
        if not usable:
            return [], "", {"file_count": 0, "skipped": 0, "hashed": 0}

        directories = [os.path.dirname(path) for path in usable]
        try:
            base = os.path.commonpath(directories)
        except (OSError, ValueError):
            base = os.path.dirname(usable[0])

        entries: List[Dict[str, Any]] = []
        skipped = 0
        hashed = 0
        for path in usable:
            try:
                rel_path = os.path.relpath(path, base).replace(os.sep, "/")
                if not rel_path or rel_path == "." or rel_path.startswith("../"):
                    skipped += 1
                    continue
                size_bytes = max(0, int(os.path.getsize(path)))
                sha256 = ""
                if size_bytes <= save_vault.MAX_HASH_BYTES:
                    sha256 = self._file_sha256(path)
                    hashed += 1
                entries.append(
                    {"path": rel_path, "size_bytes": size_bytes, "sha256": sha256}
                )
            except OSError:
                skipped += 1
        return entries, base, {"file_count": len(entries), "skipped": skipped, "hashed": hashed}

    async def _discover_save_source_paths(
        self, record: TianyiInstalledGame
    ) -> Tuple[List[str], str, Dict[str, Any]]:
        """发现某个已安装游戏的存档文件/目录候选（best-effort）。"""
        platform = str(record.platform or "pc").strip().lower() or "pc"
        diagnostics: Dict[str, Any] = {"platform": platform}
        source_paths: List[str] = []
        strategy = ""

        if platform != "pc":
            try:
                emulator_result = await asyncio.to_thread(collect_emulator_save_paths, record)
                source_paths = list(emulator_result.paths or [])
                strategy = "emulator_saves"
                diagnostics["emulator_saves"] = emulator_result.to_dict()
            except Exception as exc:
                diagnostics["emulator_saves_error"] = str(exc)

        if not source_paths and platform == "pc":
            try:
                candidates, candidates_diagnostics = await self._collect_cloud_save_candidates()
                diagnostics["cloud_candidates"] = candidates_diagnostics
                target_game_id = str(record.game_id or "").strip()
                target_install_path = self._normalize_dir_path(str(record.install_path or ""))
                for candidate in candidates:
                    if not isinstance(candidate, Mapping):
                        continue
                    same_game = bool(
                        target_game_id
                        and str(candidate.get("game_id") or "").strip() == target_game_id
                    )
                    same_path = bool(
                        target_install_path
                        and self._normalize_dir_path(str(candidate.get("install_path") or ""))
                        == target_install_path
                    )
                    if not same_game and not same_path:
                        continue
                    source_paths = list(candidate.get("source_paths") or [])
                    strategy = str(candidate.get("source_strategy") or "cloud_candidates")
                    diagnostics["cloud_candidate"] = {
                        "game_id": str(candidate.get("game_id") or ""),
                        "game_title": str(candidate.get("game_title") or ""),
                        "source_strategy": strategy,
                        "skip_reason": str(candidate.get("skip_reason") or ""),
                    }
                    break
            except Exception as exc:
                diagnostics["cloud_candidates_error"] = str(exc)

        install_path = str(record.install_path or "").strip()
        if not source_paths and install_path:
            try:
                normalized_install = self._normalize_existing_dir(install_path)
                if normalized_install:
                    tokens = self._build_cloud_save_match_tokens(
                        game_id=str(record.game_id or ""),
                        game_title=str(record.game_title or ""),
                        install_path=normalized_install,
                    )
                    direct_paths: List[str] = []
                    for name in CLOUD_SAVE_INSTALL_FALLBACK_DIRS:
                        candidate_path = self._normalize_existing_dir(
                            os.path.join(normalized_install, name)
                        )
                        if candidate_path:
                            direct_paths.append(candidate_path)
                    scanned, scan_diagnostics = await asyncio.to_thread(
                        self._collect_cloud_save_paths_from_install,
                        install_path=normalized_install,
                        tokens=tokens,
                    )
                    source_paths = self._dedupe_existing_paths([*direct_paths, *scanned])
                    strategy = "install_fallback"
                    diagnostics["install_fallback"] = scan_diagnostics
            except Exception as exc:
                diagnostics["install_fallback_error"] = str(exc)

        if source_paths:
            source_paths = self._dedupe_existing_paths(source_paths)
        diagnostics["source_paths"] = list(source_paths[:32])
        return source_paths, strategy, diagnostics

    def _append_save_vault_empty_snapshot(
        self,
        root: str,
        game_id: str,
        reason: str,
        manifest: Dict[str, Any],
        now: int,
    ) -> Dict[str, Any]:
        """无存档文件时手工写入一个空快照（add_snapshot 不允许空文件列表）。"""
        target_game_id = str(game_id or "").strip()[: save_vault.MAX_GAME_ID_LENGTH]
        if not target_game_id:
            raise ValueError("game_id 不能为空")
        snapshot: Dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "created_at": max(0, int(now)),
            "reason": str(reason or save_vault.DEFAULT_REASON)[: save_vault.MAX_REASON_LENGTH],
            "source": save_vault.DEFAULT_SOURCE,
            "size_bytes": 0,
            "files": [],
        }
        if isinstance(manifest, Mapping) and manifest:
            try:
                snapshot["manifest"] = json.loads(json.dumps(dict(manifest), ensure_ascii=False))
            except (TypeError, ValueError):
                pass
        store = save_vault.load_store(root)
        games = store.setdefault("games", {})
        raw_game = games.get(target_game_id)
        snapshots = (
            list(raw_game.get("snapshots") or [])
            if isinstance(raw_game, Mapping)
            else []
        )
        snapshots.append(snapshot)
        if len(snapshots) > save_vault.MAX_SNAPSHOTS_PER_GAME:
            snapshots.sort(
                key=lambda item: (
                    max(0, _safe_int(item.get("created_at"), 0)),
                    str(item.get("id") or ""),
                )
            )
            snapshots = snapshots[-save_vault.MAX_SNAPSHOTS_PER_GAME :]
        games[target_game_id] = {"snapshots": snapshots}
        save_vault.save_store(root, store)
        return dict(snapshot)

    @staticmethod
    def _save_vault_snapshot_view(snapshot: Any) -> Dict[str, Any]:
        """快照列表用的精简视图（不含完整文件清单）。"""
        raw = snapshot if isinstance(snapshot, Mapping) else {}
        files = raw.get("files")
        file_list = list(files) if isinstance(files, list) else []
        manifest = raw.get("manifest")
        return {
            "id": str(raw.get("id") or ""),
            "created_at": max(0, _safe_int(raw.get("created_at"), 0)),
            "reason": str(raw.get("reason") or ""),
            "source": str(raw.get("source") or ""),
            "size_bytes": max(0, _safe_int(raw.get("size_bytes"), 0)),
            "file_count": len(file_list),
            "manifest": dict(manifest) if isinstance(manifest, Mapping) else {},
        }

    async def create_save_vault_snapshot(
        self, game_id: str, reason: str = "manual"
    ) -> Dict[str, Any]:
        """为已安装游戏创建本地存档快照索引（不复制/不写入存档文件）。

        存档候选优先复用 ``emulator_saves`` / 云存档收集链路（Ludusavi 清单与
        Proton 前缀扫描），失败时回退安装目录常见存档子目录；没有发现任何文件
        时仍创建空快照并说明原因。
        """
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        record = self._find_installed_record(game_id=target)
        if record is None:
            raise ValueError("未找到已安装游戏记录，无法创建存档快照")

        clean_reason = (
            " ".join(str(reason or save_vault.DEFAULT_REASON).split())[
                : save_vault.MAX_REASON_LENGTH
            ]
            or save_vault.DEFAULT_REASON
        )
        source_paths, strategy, diagnostics = await self._discover_save_source_paths(record)
        files, flatten_diagnostics = await asyncio.to_thread(
            self._flatten_save_source_paths, source_paths
        )
        entries, base, entries_diagnostics = await asyncio.to_thread(
            self._build_save_vault_entries, files
        )
        now = _now_wall_ts()
        record_game_id = str(record.game_id or target).strip()
        manifest: Dict[str, Any] = {
            "base": base,
            "strategy": strategy,
            "file_count": len(entries),
            "created_at": now,
            "record": {
                "game_id": record_game_id,
                "game_title": str(record.game_title or ""),
                "platform": str(record.platform or "pc"),
                "emulator": str(record.emulator or ""),
                "install_path": str(record.install_path or ""),
                "rom_path": str(record.rom_path or ""),
            },
            "source_paths": list(source_paths[:32]),
        }

        root = self._save_vault_root()
        if entries:
            try:
                snapshot = await asyncio.to_thread(
                    save_vault.add_snapshot,
                    root,
                    record_game_id,
                    entries,
                    reason=clean_reason,
                    source="local",
                    manifest=manifest,
                    now=now,
                )
            except ValueError as exc:
                raise ValueError(f"创建存档快照失败：{exc}") from exc
            message = f"已创建本地存档快照（{len(entries)} 个文件，仅索引元数据，不复制文件）"
        else:
            manifest["note"] = "no_save_files"
            try:
                snapshot = await asyncio.to_thread(
                    self._append_save_vault_empty_snapshot,
                    root,
                    record_game_id,
                    clean_reason,
                    manifest,
                    now,
                )
            except (ValueError, OSError) as exc:
                raise ValueError(f"创建存档快照失败：{exc}") from exc
            message = "未发现可快照的存档文件，已创建空快照（不会复制任何文件）"

        return {
            "game_id": record_game_id,
            "game_title": str(record.game_title or ""),
            "snapshot": snapshot,
            "snapshot_id": str(snapshot.get("id") or ""),
            "file_count": len(snapshot.get("files") or []),
            "total_size_bytes": max(0, _safe_int(snapshot.get("size_bytes"), 0)),
            "base": base,
            "strategy": strategy,
            "source_paths": list(source_paths[:32]),
            "diagnostics": {
                **diagnostics,
                "flatten": flatten_diagnostics,
                "entries": entries_diagnostics,
            },
            "message": message,
        }

    async def list_save_vault(self, game_id: str = "") -> Dict[str, Any]:
        """列出某个游戏或全部游戏的本地存档快照索引。"""
        root = self._save_vault_root()
        target = str(game_id or "").strip()

        def _read() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
            if target:
                return save_vault.list_snapshots(root, target), []
            store = save_vault.load_store(root)
            games = store.get("games") if isinstance(store, Mapping) else {}
            rows: List[Dict[str, Any]] = []
            if isinstance(games, Mapping):
                for raw_key in sorted(str(key) for key in games.keys()):
                    snapshots = save_vault.list_snapshots(root, raw_key)
                    rows.append(
                        {
                            "game_id": raw_key,
                            "snapshot_count": len(snapshots),
                            "latest": (
                                TianyiService._save_vault_snapshot_view(snapshots[0])
                                if snapshots
                                else None
                            ),
                        }
                    )
            return [], rows

        try:
            snapshots, rows = await asyncio.to_thread(_read)
        except Exception as exc:
            raise ValueError(f"读取本地存档索引失败：{exc}") from exc

        if target:
            items = [self._save_vault_snapshot_view(item) for item in snapshots]
            return {
                "game_id": target,
                "total": len(items),
                "items": items,
                "message": "" if items else "该游戏还没有本地存档快照",
            }
        return {
            "game_id": "",
            "total": len(rows),
            "items": rows,
            "message": "" if rows else "还没有任何本地存档快照",
        }

    async def list_save_vault_snapshots(self, game_id: str = "") -> Dict[str, Any]:
        """``list_save_vault`` 的别名（兼容按 save_vault.list_snapshots 命名的调用）。"""
        return await self.list_save_vault(game_id)

    async def delete_save_vault_snapshot(
        self, game_id: str = "", snapshot_id: str = ""
    ) -> Dict[str, Any]:
        """删除一条本地存档快照索引（只删索引，不删存档文件）。"""
        target = str(game_id or "").strip()
        snapshot = str(snapshot_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        if not snapshot:
            raise ValueError("snapshot_id is empty")
        try:
            deleted = await asyncio.to_thread(
                save_vault.delete_snapshot, self._save_vault_root(), target, snapshot
            )
        except Exception as exc:
            raise ValueError(f"删除存档快照失败：{exc}") from exc
        return {
            "game_id": target,
            "snapshot_id": snapshot,
            "deleted": bool(deleted),
            "message": "快照已删除" if deleted else "快照不存在或已删除",
        }

    def _normalize_save_vault_allowed_roots(
        self, target_root: str, allowed_roots: Any
    ) -> List[str]:
        """归一化 build_restore_plan 的允许根目录列表。"""
        raw_items: List[Any] = []
        if isinstance(allowed_roots, (str, bytes, os.PathLike)):
            raw_items = [allowed_roots]
        elif isinstance(allowed_roots, (list, tuple, set)):
            raw_items = list(allowed_roots)
        settings = getattr(self.store, "settings", None)
        if raw_items:
            candidates = list(raw_items)
        else:
            candidates = [
                target_root,
                os.path.expanduser("~"),
                str(getattr(settings, "install_dir", "") or ""),
                str(getattr(settings, "download_dir", "") or ""),
                self._feature_state_root(),
            ]
        normalized: List[str] = []
        seen: set = set()
        for raw in candidates:
            text = str(raw or "").strip()
            if not text:
                continue
            path = self._normalize_dir_path(text)
            if not path or path in seen:
                continue
            seen.add(path)
            normalized.append(path)
        return normalized

    async def build_save_vault_restore_plan(
        self,
        game_id: str = "",
        snapshot_id: str = "",
        target_root: str = "",
        allowed_roots: Any = None,
    ) -> Dict[str, Any]:
        """生成存档恢复计划（只读校验，绝不自动执行恢复）。"""
        target = str(game_id or "").strip()
        snapshot = str(snapshot_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        if not snapshot:
            raise ValueError("snapshot_id is empty")

        root = self._save_vault_root()
        try:
            info = await asyncio.to_thread(save_vault.get_snapshot, root, target, snapshot)
        except Exception as exc:
            raise ValueError(f"读取存档快照失败：{exc}") from exc
        if info is None:
            raise ValueError(f"快照不存在: {target}/{snapshot}")
        manifest = info.get("manifest") if isinstance(info.get("manifest"), Mapping) else {}
        record = self._find_installed_record(game_id=target)
        settings = getattr(self.store, "settings", None)

        resolved_target = str(target_root or "").strip()
        if not resolved_target:
            resolved_target = str(manifest.get("base") or "").strip()
        if not resolved_target and record is not None:
            resolved_target = str(record.install_path or "").strip()
        if not resolved_target:
            resolved_target = str(getattr(settings, "install_dir", "") or "").strip()
        if not resolved_target:
            raise ValueError("无法确定恢复目标目录，请传入 target_root")
        resolved_target = self._normalize_dir_path(resolved_target)
        if not resolved_target:
            raise ValueError(f"target_root 无效: {target_root!r}")

        allowed = self._normalize_save_vault_allowed_roots(resolved_target, allowed_roots)
        if not allowed:
            raise ValueError("allowed_roots 不能为空")
        try:
            plan = await asyncio.to_thread(
                save_vault.build_restore_plan,
                root,
                target,
                snapshot,
                allowed,
                resolved_target,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"生成存档恢复计划失败：{exc}") from exc
        result = dict(plan) if isinstance(plan, Mapping) else {}
        result["dry_run"] = True
        result["message"] = "恢复计划已生成；本接口只读校验，不会写入任何存档文件"
        return result

    # ------------------------------------------------------------------
    # 3) 备份 / 迁移（导出与计划；恢复默认 dry-run）
    # ------------------------------------------------------------------

    async def export_backup(
        self,
        zip_path: str = "",
        include_cloud_index: Any = True,
        include_covers: Any = False,
    ) -> Dict[str, Any]:
        """导出本机插件状态为 zip 备份包（凭据字段会被脱敏）。"""
        state_dir = self._feature_state_root()
        try:
            os.makedirs(state_dir, exist_ok=True)
        except OSError:
            pass
        output_path = self._normalize_backup_output_path(zip_path)
        include_index = self._feature_bool(include_cloud_index, True)
        include_cover = self._feature_bool(include_covers, False)
        try:
            plan = await asyncio.to_thread(
                backup_migrate.build_export_plan,
                state_dir,
                include_cloud_index=include_index,
                include_covers=include_cover,
            )
            bundle = await asyncio.to_thread(
                backup_migrate.create_bundle, state_dir, output_path, plan
            )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"导出备份失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"导出备份失败：{exc}") from exc
        result = dict(bundle) if isinstance(bundle, Mapping) else {}
        return {
            "zip_path": str(result.get("zip_path") or output_path),
            "size_bytes": max(0, _safe_int(result.get("zip_size"), 0)),
            "total_bytes": max(0, _safe_int(result.get("total_bytes"), 0)),
            "file_count": max(0, _safe_int(result.get("file_count"), 0)),
            "created_at": max(0, _safe_int(result.get("created_at"), 0)),
            "created_at_text": str(result.get("created_at_text") or ""),
            "bundle_version": max(0, _safe_int(result.get("bundle_version"), 0)),
            "source": dict(result.get("source") or {}),
            "include_cloud_index": bool(result.get("include_cloud_index", include_index)),
            "include_covers": bool(result.get("include_covers", include_cover)),
            "warnings": list(result.get("warnings") or [])[:20],
            "redaction_count": max(0, _safe_int(result.get("redaction_count"), 0)),
            "message": "备份已导出（不含登录凭据；恢复后需要重新登录）",
        }

    async def inspect_backup(self, zip_path: str = "") -> Dict[str, Any]:
        """读取备份包清单（不执行包内内容）。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        try:
            info = await asyncio.to_thread(backup_migrate.inspect_bundle, target)
        except backup_migrate.BackupError as exc:
            raise ValueError(f"备份包不可用：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"读取备份包失败：{exc}") from exc
        result = dict(info) if isinstance(info, Mapping) else {"ok": False}
        result["message"] = "备份包读取成功"
        return result

    async def build_backup_restore_plan(
        self,
        zip_path: str = "",
        target_state_dir: str = "",
        path_map: Any = None,
        overwrite: Any = False,
    ) -> Dict[str, Any]:
        """生成备份恢复计划（只读；不自动写入）。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        if path_map is not None and not isinstance(path_map, Mapping):
            raise ValueError("path_map 必须是 {旧路径: 新路径} 对象")
        target_dir = str(target_state_dir or "").strip() or self._feature_state_root()
        try:
            plan = await asyncio.to_thread(
                backup_migrate.build_restore_plan,
                target,
                target_dir,
                path_map=dict(path_map or {}),
                overwrite=self._feature_bool(overwrite, False),
            )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"生成恢复计划失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"生成恢复计划失败：{exc}") from exc
        result = dict(plan) if isinstance(plan, Mapping) else {}
        result["message"] = "恢复计划已生成；不会自动写入，请显式执行恢复"
        return result

    async def restore_backup(
        self,
        zip_path: str = "",
        target_state_dir: str = "",
        plan: Any = None,
        dry_run: Any = True,
    ) -> Dict[str, Any]:
        """执行备份恢复；``dry_run`` 默认 True，只有显式 False 且传 plan 才写盘。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        target_dir = str(target_state_dir or "").strip() or self._feature_state_root()
        execute = not self._feature_bool(dry_run, True)
        if execute and not isinstance(plan, Mapping):
            raise ValueError("执行恢复需要先调用 build_backup_restore_plan 生成恢复计划")
        live_target = bool(
            execute
            and os.path.realpath(os.path.abspath(os.path.expanduser(target_dir)))
            == os.path.realpath(self._feature_state_root())
        )
        try:
            if execute:
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    dict(plan),
                    dry_run=False,
                )
            elif isinstance(plan, Mapping):
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    dict(plan),
                    dry_run=True,
                )
            else:
                generated = await asyncio.to_thread(
                    backup_migrate.build_restore_plan, target, target_dir
                )
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    generated,
                    dry_run=True,
                )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"恢复备份失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"恢复备份失败：{exc}") from exc
        data = dict(result) if isinstance(result, Mapping) else {}
        data["dry_run"] = not execute
        data["executed"] = bool(execute)
        data["target_state_dir"] = target_dir
        if not execute:
            data["requires_restart"] = False
            data["message"] = "dry-run：未写入任何文件"
            return data
        if live_target:
            # 恢复到当前正在使用的状态目录：重新加载内存态，避免下一次保存覆盖恢复结果。
            try:
                await asyncio.to_thread(self.store.load)
                self._invalidate_panel_cache(all_data=True)
                reload_ok = True
            except Exception as exc:
                reload_ok = False
                config.logger.warning("恢复备份后重新加载状态失败: %s", exc)
            data["requires_restart"] = True
            data["state_reloaded"] = reload_ok
            data["message"] = (
                "备份已恢复到当前状态目录（登录凭据不会恢复，需要重新登录；建议重启插件）"
            )
            return data
        data["requires_restart"] = False
        data["message"] = "备份已恢复（登录凭据不会恢复，需要重新登录）"
        return data

    # ------------------------------------------------------------------
    # 4) 下载队列（只读接入，不替换现有 aria2 / 任务流程）
    # ------------------------------------------------------------------





    # ------------------------------------------------------------------
    # 5) 模拟器健康（只探测，不下载、不写盘）
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 6) 游玩统计（records 累计 + 内存中的进行中会话）
    # ------------------------------------------------------------------

    async def _collect_playtime_session_events(self) -> List[Dict[str, Any]]:
        """把内存中正在进行的游玩会话转成 playtime_stats 的会话事件。"""
        try:
            async with self._playtime_lock:
                sessions = dict(self._playtime_sessions or {})
        except Exception:
            return []
        events: List[Dict[str, Any]] = []
        for session in sessions.values():
            if not isinstance(session, Mapping):
                continue
            game_id = str(session.get("game_id") or "").strip()
            install_path = str(session.get("install_path") or "").strip()
            started_at = max(0, _safe_int(session.get("started_at"), 0))
            if started_at <= 0:
                continue
            record = self._find_installed_record(game_id=game_id, install_path=install_path)
            if record is None and game_id:
                record = self._find_installed_record(game_id=game_id)
            events.append(
                {
                    "game_id": game_id,
                    "title": str(getattr(record, "game_title", "") or ""),
                    "platform": str(getattr(record, "platform", "") or ""),
                    "started_at": started_at,
                }
            )
        return events

    async def get_playtime_stats(
        self, period: str = "week", now: Any = None
    ) -> Dict[str, Any]:
        """游玩统计 / 周报 / 月报。

        - ``period``：``week`` / ``month`` / ``all``；
        - 用已安装记录的累计时长 + 内存中的进行中会话聚合；
        - 没有会话历史时仍返回 records 的累计值（周/月报表为空但不会报错）。
        """
        normalized = str(period or "week").strip().lower()
        if normalized in {"weekly", "week"}:
            normalized = "week"
        elif normalized in {"monthly", "month"}:
            normalized = "month"
        elif normalized == "all":
            normalized = "all"
        else:
            raise ValueError("period 仅支持 week / month / all")

        now_ts = self._feature_timestamp(now)
        records = list(self.store.installed_games or [])
        sessions = await self._collect_playtime_session_events()
        try:
            overview = await asyncio.to_thread(
                playtime_stats.aggregate,
                records,
                sessions,
                now=now_ts,
                top_n=5,
            )
        except Exception as exc:
            raise ValueError(f"聚合游玩统计失败：{exc}") from exc

        result: Dict[str, Any] = {
            "period": normalized,
            "generated_at": now_ts,
            "totals": dict(overview.get("totals") or {}),
            "per_game": list(overview.get("per_game") or []),
            "per_platform": list(overview.get("per_platform") or []),
            "top": list(overview.get("top") or []),
            "recent": list(overview.get("recent") or []),
            "session_events": len(sessions),
            "sessions_available": bool(sessions),
        }
        try:
            if normalized == "week":
                report = await asyncio.to_thread(
                    playtime_stats.weekly_report,
                    records,
                    sessions,
                    week_start=now_ts,
                    now=now_ts,
                    top_n=5,
                )
                result["label"] = str(report.get("label") or "")
                result["period_seconds"] = max(0, _safe_int(report.get("total_seconds"), 0))
                result["period_sessions"] = max(0, _safe_int(report.get("total_sessions"), 0))
                result["report"] = report
            elif normalized == "month":
                report = await asyncio.to_thread(
                    playtime_stats.monthly_report,
                    records,
                    sessions,
                    month_start=now_ts,
                    now=now_ts,
                    top_n=5,
                )
                result["label"] = str(report.get("label") or "")
                result["period_seconds"] = max(0, _safe_int(report.get("total_seconds"), 0))
                result["period_sessions"] = max(0, _safe_int(report.get("total_sessions"), 0))
                result["report"] = report
            else:
                result["label"] = "全部"
                result["period_seconds"] = max(0, _safe_int(result["totals"].get("playtime_seconds"), 0))
                result["period_sessions"] = max(0, _safe_int(result["totals"].get("sessions"), 0))
                result["report"] = overview
        except ValueError as exc:
            raise ValueError(f"生成游玩周/月报失败：{exc}") from exc

        if sessions:
            result["message"] = "统计已包含当前进行中的游玩会话"
        elif not records:
            result["message"] = "还没有已安装游戏记录，暂无游玩数据"
        else:
            result["message"] = "没有历史会话明细，仅返回已安装记录的累计时长"
        return result

    # ------------------------------------------------------------------
    # 7) 共享配置评分（1-5 星）
    # ------------------------------------------------------------------

    @staticmethod
    def _shared_rating_average(value: Any) -> float:
        """评分均值归一化（0.0 ~ 5.0，保留两位小数）。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        if number != number:  # NaN
            return 0.0
        return round(min(5.0, max(0.0, number)), 2)

    @staticmethod
    def _shared_profile_tags(value: Any) -> List[str]:
        """兼容列表/逗号字符串两种兼容标签格式，去重并限制数量。"""
        raw_items: List[Any]
        if isinstance(value, (list, tuple, set)):
            raw_items = list(value)
        elif value is None:
            return []
        else:
            text = str(value or "").strip()
            if not text:
                return []
            raw_items = re.split(r"[,|，、]+", text)
        tags: List[str] = []
        for raw in raw_items:
            text = " ".join(str(raw or "").split())[:40]
            if text and text not in tags:
                tags.append(text)
            if len(tags) >= 20:
                break
        return tags

    # ------------------------------------------------------------------
    # 8) Mod 管理器接线（核心逻辑在 py_modules/mod_manager.py）
    # ------------------------------------------------------------------

    async def rate_shared_game_profile(
        self, profile_id: str = "", rating: Any = 0
    ) -> Dict[str, Any]:
        """给一条共享启动配置评 1-5 星（写操作，服务端 400/403 返回可读错误）。"""
        target = str(profile_id or "").strip()
        if not target:
            raise ValueError("profile_id is empty")
        if isinstance(rating, bool):
            raise ValueError("评分必须是 1-5 的整数")
        if isinstance(rating, float):
            if not rating.is_integer():
                raise ValueError("评分必须是 1-5 的整数")
            score = int(rating)
        else:
            try:
                score = int(rating)
            except (TypeError, ValueError) as exc:
                raise ValueError("评分必须是 1-5 的整数") from exc
        if score < 1 or score > 5:
            raise ValueError("评分必须是 1-5 的整数")

        try:
            base, device_id = await self.profile_share_context()
        except ValueError as exc:
            raise ValueError("网络不可用，请稍后重试") from exc
        try:
            remote = await profile_share_client.rate_profile(
                target, device_id, score, base_url=base
            )
        except asyncio.CancelledError:
            raise
        except profile_share_client.ProfileShareError as exc:
            raise ValueError(str(exc) or "评分失败") from exc
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("共享配置评分失败 id=%s: %s", target, exc)
            remote = None
        if not isinstance(remote, Mapping):
            raise ValueError("评分失败，请稍后重试")

        my_rating = max(1, min(5, _safe_int(remote.get("my_rating"), score) or score))
        return {
            "profile_id": target,
            "rating": score,
            "rating_avg": self._shared_rating_average(remote.get("rating_avg")),
            "rating_count": max(0, self._community_safe_int(remote.get("rating_count"))),
            "my_rating": my_rating,
            "message": str(remote.get("message") or "评分成功"),
            "source": "server",
            "offline": False,
        }
