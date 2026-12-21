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
from catalog_health_flow import CatalogHealthFlowMixin
from cover_flow import CoverFlowMixin
from panel_flow import PANEL_POLL_MODE_IDLE, PanelFlowMixin
from tasks_flow import TasksFlowMixin
from installed_flow import InstalledFlowMixin
from playtime_flow import PlaytimeFlowMixin
from library_flow import LibraryFlowMixin
from local_import_flow import LocalImportFlowMixin
from profiles_flow import ProfilesFlowMixin
from save_vault_flow import SaveVaultFlowMixin
from web_account_flow import WebAccountFlowMixin
from install_flow import (
    BATCH_INSTALL_MAX_GAMES,
    INSTALL_SPACE_ESTIMATE_FACTOR,
    InstallFlowMixin,
    POST_PROCESS_MAX_ATTEMPTS,
    PREFLIGHT_MIN_FREE_BYTES,
)
from mod_install_flow import ModInstallFlowMixin
from mod_config_flow import ModConfigFlowMixin
from mod_profile_flow import ModProfileFlowMixin
from mods_flow import ModsFlowMixin
from thunderstore_flow import ThunderstoreFlowMixin
from gamebanana_flow import GameBananaFlowMixin
from nexus_flow import NexusFlowMixin
from steam_workshop_flow import SteamWorkshopFlowMixin
from mod_update_flow import ModUpdateFlowMixin
from service_common import (
    ArchiveRepairScheduled,
    InstallRetryable,
    _describe_exception,
    _dir_size_bytes,
    _disk_free_bytes,
    _format_hours_value,
    _format_playtime_seconds,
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
from steam_deck_chart import SteamDeckChart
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




# 后台维护：不依赖前端轮询的下载/安装推进。
MAINTENANCE_INTERVAL_SECONDS = 8.0
MAINTENANCE_SYNC_TIMEOUT_SECONDS = 8.0
# aria2 单次状态查询失败不立刻判死，连续多次才标记错误（容忍重启/瞬时不可用）。
# 安装收尾异常的后台自动重试上限：退避重试到上限后转为终态失败（避免永久重试刷日志）。
# 用户修复目录/空间后仍可在任务上手动“重试”，会重新获得重试次数。
# 解压前的最低剩余空间系数：压缩包之外还要留一点余量。
# 安装空间估算系数（压缩包 -> 解压后），仅用于给用户提示，不作为硬性拦截。
# 安装前环境自检的磁盘剩余空间下限（真正的空间校验在安装计划里按文件大小做）。

# 收藏/最近/隐藏货架：最近最多返回 60 条。
# 批量安装：单次最多 20 个（先去重再截断）。























def _parse_version(value: str) -> Tuple[int, ...]:
    """把 v0.4.0 / 0.4.0-pre 解析成可比较元组。"""
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in parts[:4]) if parts else (0,)




class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, ModConfigFlowMixin, ThunderstoreFlowMixin, GameBananaFlowMixin, NexusFlowMixin, ModUpdateFlowMixin, SteamWorkshopFlowMixin, CommunityFlowMixin, DiagnosticsFlowMixin, InstallFlowMixin, InstallPostFlowMixin, CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin, LoginCaptureFlowMixin, LoginFlowMixin, CatalogFlowMixin, CatalogHealthFlowMixin, CoverFlowMixin, PanelFlowMixin, TasksFlowMixin, InstalledFlowMixin, PlaytimeFlowMixin, LibraryFlowMixin, LocalImportFlowMixin, ProfilesFlowMixin, SaveVaultFlowMixin, WebAccountFlowMixin):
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
        self._steam_deck_chart = SteamDeckChart()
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
        self._installed_update_check_task: Optional[asyncio.Task] = None
        self._installed_updates_notice: Dict[str, Any] = {}
        self._auto_update_check_managed: bool = False
        self._baidu_device_lock = asyncio.Lock()
        self._baidu_device_login: Dict[str, Any] = {}
        self._baidu_qr_lock = asyncio.Lock()
        self._baidu_qr_session: Dict[str, Any] = {}
        # 夸克/迅雷原生扫码登录会话（内存态；start/poll/cancel 由 login_flow 驱动）。
        self._quark_qr_lock = asyncio.Lock()
        self._quark_qr_session: Any = None
        self._xunlei_qr_lock = asyncio.Lock()
        self._xunlei_qr_session: Any = None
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
            "conflicts": [],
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
        if not getattr(self.catalog, "entries", None):
            await self.restore_bundled_catalog_seed()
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
        # 初始化后接管后台更新检查：运行中切换 auto_check_updates 由
        # update_settings / maintenance_tick 调用 _sync_installed_update_check 生效。
        self._auto_update_check_managed = True
        self._sync_installed_update_check()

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
        # 关闭夸克/迅雷扫码会话（释放 aiohttp session，丢弃内存中的扫码 token）。
        for lock, attr in ((self._quark_qr_lock, "_quark_qr_session"), (self._xunlei_qr_lock, "_xunlei_qr_session")):
            async with lock:
                qr_session = getattr(self, attr, None)
                setattr(self, attr, None)
            if qr_session is not None:
                try:
                    await qr_session.close()
                except BaseException:
                    pass
        await self._finalize_active_playtime_sessions(reason="service_shutdown")
        if self._installed_update_check_task and not self._installed_update_check_task.done():
            self._installed_update_check_task.cancel()
            try:
                await self._installed_update_check_task
            except BaseException:
                pass
        self._installed_update_check_task = None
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
        # 每轮维护都按最新设置同步后台更新检查（运行中开关自动启停）。
        self._sync_installed_update_check()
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
        auto_restart_steam: Optional[bool] = None,
        proton_tool: Optional[str] = None,
        auto_check_updates: Optional[bool] = None,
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
            auto_restart_steam=auto_restart_steam,
            proton_tool=proton_tool,
            auto_check_updates=auto_check_updates,
            cloud_save_auto_upload=cloud_save_auto_upload,
            cloud_save_include_emulators=cloud_save_include_emulators,
            catalog_url=catalog_url,
            community_nickname=community_nickname,
        )
        self._invalidate_panel_cache(all_data=True)
        # 运行中切换 auto_check_updates 立即生效，无需重启插件。
        self._sync_installed_update_check()
        return asdict(self.store.settings)















    def clear_steam_restart_pending(self) -> Dict[str, Any]:
        """清除安装完成后的重启提示状态。"""
        self._steam_restart_pending = {}
        return {"ok": True, "pending": False}


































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






















    # ------------------------------------------------------------------
    # 游戏启动配置中心
    # ------------------------------------------------------------------




















    # ------------------------------------------------------------------
    # 共享游戏启动配置（Web 1.10.0）
    # ------------------------------------------------------------------











































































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





    # -- 公共路径 ------------------------------------------------------






    # ------------------------------------------------------------------
    # 1) 本地导入
    # ------------------------------------------------------------------







    # ------------------------------------------------------------------
    # 2) Save Vault（本地存档快照索引；只做元数据，不复制存档文件）
    # ------------------------------------------------------------------












    # ------------------------------------------------------------------
    # 3) 备份 / 迁移（导出与计划；恢复默认 dry-run）
    # ------------------------------------------------------------------





    # ------------------------------------------------------------------
    # 4) 下载队列（只读接入，不替换现有 aria2 / 任务流程）
    # ------------------------------------------------------------------





    # ------------------------------------------------------------------
    # 5) 模拟器健康（只探测，不下载、不写盘）
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 6) 游玩统计（records 累计 + 内存中的进行中会话）
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 7) 共享配置评分（1-5 星）
    # ------------------------------------------------------------------



    # ------------------------------------------------------------------
    # 8) Mod 管理器接线（核心逻辑在 py_modules/mod_manager.py）
    # ------------------------------------------------------------------
