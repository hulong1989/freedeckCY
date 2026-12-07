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
from tasks_flow import TasksFlowMixin
from installed_flow import InstalledFlowMixin
from playtime_flow import PlaytimeFlowMixin
from library_flow import LibraryFlowMixin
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




class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin, DiagnosticsFlowMixin, InstallFlowMixin, InstallPostFlowMixin, CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin, LoginCaptureFlowMixin, LoginFlowMixin, CatalogFlowMixin, CoverFlowMixin, PanelFlowMixin, TasksFlowMixin, InstalledFlowMixin, PlaytimeFlowMixin, LibraryFlowMixin):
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
