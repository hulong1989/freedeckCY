"""安装 / 卸载 / 安装计划 / 分组收尾调度 / 安装前自检。

从 tianyi_service.TianyiService 拆出的安装域前半（P0 渐进拆分，阶段 2A-1）：
- 卸载预览与执行；
- 安装入口、安装计划构建、建任务；
- 分组安装恢复与后处理退避状态；
- 后台后处理任务调度；
- 安装前环境自检。

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
跨文件协作（install_post_flow）一律 self.xxx()，不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import copy
import os
import shutil
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

import config
from baidu_client import BaiduApiError, fetch_baidu_download_url, resolve_baidu_share
from baidu_openapi_client import (
    BaiduOpenApiError,
    fetch_baidu_openapi_download_url,
    is_baidu_openapi_auth_error,
    resolve_baidu_openapi_share_url,
)
from download_selection import (
    expand_quark_folder_entries as _expand_quark_folder_entries,
    pick_emulator_file_without_openpath as _pick_emulator_file_without_openpath,
    resolved_item_rel_path as _resolved_item_rel_path,
    safe_download_file_name as _safe_download_file_name,
    safe_download_relative_path as _safe_download_relative_path,
    select_plan_files,
    plan_truncation_warnings as _plan_truncation_warnings,
    public_share_ctx as _public_share_ctx,
)
from emulator_manager import emulator_name_for_platform, emulator_status
from quark_client import (
    QUARK_REFERER,
    QUARK_UA,
    QuarkApiError,
    fetch_quark_download_url,
    resolve_quark_share,
)
from xunlei_client import (
    XUNLEI_REFERER,
    XUNLEI_UA,
    XunleiApiError,
    fetch_xunlei_download_url,
    is_xunlei_auth_error,
    normalize_authorization,
    normalize_cookie,
    resolve_xunlei_share,
    xunlei_login_state_snapshot,
)
from service_common import (
    _describe_exception,
    _dir_size_bytes,
    _disk_free_bytes,
    _format_size_bytes,
    _is_within_dir,
    _is_terminal,
    _now_wall_ts,
    _redact_text,
    _safe_int,
    _share_provider,
    _task_to_view,
)
from steam_shortcuts import find_compatdata_dirs, remove_tianyi_shortcut, resolve_tianyi_shortcut_sync
from tianyi_client import (
    TianyiApiError,
    fetch_access_token,
    fetch_download_url,
    resolve_share,
)
from tianyi_store import TianyiInstalledGame, TianyiTaskRecord, has_baidu_bduss_cookie

# 安装收尾异常的后台自动重试上限：退避重试到上限后转为终态失败（避免永久重试刷日志）。
# 用户修复目录/空间后仍可在任务上手动“重试”，会重新获得重试次数。
POST_PROCESS_MAX_ATTEMPTS = 5
# 安装空间估算系数（压缩包 -> 解压后），仅用于给用户提示，不作为硬性拦截。
INSTALL_SPACE_ESTIMATE_FACTOR = 1.5
# 安装前环境自检的磁盘剩余空间下限（真正的空间校验在安装计划里按文件大小做）。
PREFLIGHT_MIN_FREE_BYTES = 512 * 1024 * 1024
# 批量安装：单次最多 20 个（先去重再截断）。
BATCH_INSTALL_MAX_GAMES = 20


_SUPPORTED_DOWNLOAD_PROVIDERS = frozenset({"tianyi", "baidu", "baidu_openapi", "quark", "xunlei"})


def _normalize_download_provider(value: Any) -> str:
    """规范化安装计划/任务里的 provider；旧数据缺省按 tianyi 处理。"""
    return str(value or "tianyi").strip().lower() or "tianyi"


def _quarantine_stale_target_file(path: str, *, reason: str = "stale") -> str:
    """把下载目录里遗留的同名文件与控制文件改名隔离，返回备份路径。

    aria2 新任务以 ``continue=true`` + ``allow-overwrite=true`` 运行时，会把已存在
    的同名文件当成“已下载前缀”续传（见 aria2 RequestGroup::loadAndOpenFile）：
    旧安装包同大小会被直接判完成、更小时会把旧包前缀和新包拼接成损坏归档。
    因此新建下载计划前必须挪走目标位置遗留文件；备份保留，不直接删除。
    """
    target = str(path or "").strip()
    if not target or not os.path.lexists(target):
        return ""
    if os.path.isdir(target) and not os.path.islink(target):
        raise TianyiApiError(f"下载目录中存在同名文件夹，无法写入文件：{target}")
    stamp = int(_now_wall_ts())
    backup = f"{target}.freedeckcy-{reason}-{stamp}"
    counter = 1
    while os.path.lexists(backup):
        backup = f"{target}.freedeckcy-{reason}-{stamp}-{counter}"
        counter += 1
    try:
        os.replace(target, backup)
    except Exception as exc:
        raise TianyiApiError(f"无法隔离下载目录中的同名旧文件：{target}（{exc}）") from exc
    sidecar = f"{target}.aria2"
    if os.path.lexists(sidecar):
        try:
            os.replace(sidecar, f"{backup}.aria2")
        except Exception as exc:
            config.logger.warning("隔离旧 aria2 控制文件失败 %s: %s", sidecar, exc)
    config.logger.info("已隔离同名旧下载文件 %s -> %s", target, backup)
    return backup


def _restore_quarantined_target(original: str, backup: str) -> bool:
    """建任务回滚：目标仍不存在或为空文件时，把隔离的旧文件/控制文件恢复回去。

    若 aria2 已经在目标写入了非空新数据，则保留新数据、不覆盖（旧备份仍留在旁边）。
    """
    target = str(original or "").strip()
    saved = str(backup or "").strip()
    if not target or not saved or not os.path.lexists(saved):
        return False
    restore = not os.path.lexists(target)
    if not restore:
        try:
            restore = os.path.isfile(target) and os.path.getsize(target) == 0
        except Exception:
            restore = False
    if not restore:
        return False
    try:
        os.replace(saved, target)
    except Exception as exc:
        config.logger.warning("恢复被隔离的旧下载文件失败 %s -> %s: %s", saved, target, exc)
        return False
    saved_sidecar = f"{saved}.aria2"
    target_sidecar = f"{target}.aria2"
    if os.path.lexists(saved_sidecar):
        try:
            os.replace(saved_sidecar, target_sidecar)
        except Exception as exc:
            config.logger.warning("恢复旧 aria2 控制文件失败 %s: %s", target_sidecar, exc)
    elif os.path.lexists(target_sidecar):
        # 旧文件本来没有控制文件：清掉失败任务新建的空/残留控制文件。
        try:
            os.remove(target_sidecar)
        except Exception:
            pass
    config.logger.info("已恢复被隔离的旧下载文件 %s", target)
    return True


class InstallFlowMixin:
    """安装 / 卸载入口编排；由 TianyiService 继承。"""

    def _resolve_record_app_id(self, record: TianyiInstalledGame) -> int:
        """已安装记录对应的 Steam AppID（缺失时回查快捷方式）。"""
        app_id = max(0, _safe_int(record.steam_app_id, 0))
        if app_id > 0:
            return app_id
        try:
            result = resolve_tianyi_shortcut_sync(game_id=str(record.game_id or ""))
        except Exception:
            result = {}
        return max(0, _safe_int(result.get("appid_unsigned"), 0))

    def _can_remove_compatdata_dir(self, path: str, app_id: int) -> bool:
        """只允许删除 <library>/steamapps/compatdata/<appid> 这种结构。"""
        resolved = os.path.realpath(os.path.expanduser(str(path or "").strip()))
        if not resolved or os.path.islink(resolved) or not os.path.isdir(resolved):
            return False
        parts = resolved.replace("\\", "/").split("/")
        if len(parts) < 4:
            return False
        return parts[-3] == "steamapps" and parts[-2] == "compatdata" and parts[-1] == str(int(app_id))

    async def preview_uninstall(self, *, game_id: str = "", install_path: str = "") -> Dict[str, Any]:
        """卸载前预览：安装目录与 Proton 前缀各占多少空间。"""
        record = self._find_installed_record(game_id=str(game_id or "").strip(), install_path=str(install_path or "").strip())
        if record is None:
            raise ValueError("未找到已安装游戏记录")

        resolved_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        install_size = await asyncio.to_thread(_dir_size_bytes, resolved_path)
        app_id = self._resolve_record_app_id(record)
        compat_dirs: List[str] = []
        compat_size = 0
        if app_id > 0:
            compat_dirs = await asyncio.to_thread(find_compatdata_dirs, app_id)
            for compat_dir in compat_dirs:
                compat_size += await asyncio.to_thread(_dir_size_bytes, compat_dir)

        return {
            "game_id": str(record.game_id or ""),
            "title": str(record.game_title or ""),
            "install_path": str(record.install_path or ""),
            "install_size_bytes": int(install_size),
            "steam_app_id": int(app_id),
            "compatdata_paths": list(compat_dirs),
            "compatdata_size_bytes": int(compat_size),
        }

    async def uninstall_installed_game(
        self,
        *,
        game_id: str = "",
        install_path: str = "",
        delete_files: bool = True,
        delete_compatdata: bool = False,
    ) -> Dict[str, Any]:
        """卸载已安装游戏；与同目录的安装收尾串行，避免解压/注册竞态。"""
        record = self._find_installed_record(
            game_id=str(game_id or "").strip(),
            install_path=str(install_path or "").strip(),
        )
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        async with self._install_lock_for(str(record.install_path or "")):
            return await self._uninstall_installed_game_impl(
                game_id=game_id,
                install_path=install_path,
                delete_files=delete_files,
                delete_compatdata=delete_compatdata,
                record=record,
            )

    async def _uninstall_installed_game_impl(
        self,
        *,
        game_id: str = "",
        install_path: str = "",
        delete_files: bool = True,
        delete_compatdata: bool = False,
        record: Optional[TianyiInstalledGame] = None,
    ) -> Dict[str, Any]:
        """卸载实现（调用方需持有安装目录锁）。

        `record` 由加锁前的初始查询传入：等锁期间记录可能被另一路卸载/面板清理删掉，
        此时继续用初始记录完成剩余清理，避免“文件已删但接口报错、Steam 快捷方式残留”。
        """
        target_game_id = str(game_id or "").strip()
        target_install_path = str(install_path or "").strip()
        if not target_game_id and not target_install_path:
            raise ValueError("缺少卸载目标")

        record = self._find_installed_record(game_id=target_game_id, install_path=target_install_path) or record
        if record is None:
            raise ValueError("未找到已安装游戏记录")

        resolved_path = os.path.realpath(os.path.expanduser(str(record.install_path or "").strip()))
        removed_files = False
        if bool(delete_files):
            allow, reason = self._can_remove_install_path(resolved_path)
            if not allow:
                raise ValueError(reason or "卸载路径不安全，已拒绝删除")

            if os.path.lexists(resolved_path):
                try:
                    if os.path.islink(resolved_path) or os.path.isfile(resolved_path):
                        os.remove(resolved_path)
                    elif os.path.isdir(resolved_path):
                        shutil.rmtree(resolved_path, ignore_errors=False)
                    else:
                        os.remove(resolved_path)
                    removed_files = True
                except Exception as exc:
                    raise RuntimeError(f"删除安装文件失败: {exc}") from exc

        compatdata_cleanup: Dict[str, Any] = {
            "requested": bool(delete_compatdata),
            "app_id": 0,
            "paths": [],
            "removed_paths": [],
            "freed_bytes": 0,
        }
        compatdata_warning = ""
        if bool(delete_compatdata):
            app_id = self._resolve_record_app_id(record)
            compatdata_cleanup["app_id"] = int(app_id)
            if app_id > 0:
                compat_dirs = await asyncio.to_thread(find_compatdata_dirs, app_id)
                compatdata_cleanup["paths"] = list(compat_dirs)
                for compat_dir in compat_dirs:
                    if not self._can_remove_compatdata_dir(compat_dir, app_id):
                        compatdata_warning = "Proton 前缀路径校验失败，已跳过删除"
                        continue
                    size_bytes = await asyncio.to_thread(_dir_size_bytes, compat_dir)
                    try:
                        await asyncio.to_thread(shutil.rmtree, compat_dir)
                    except Exception as exc:
                        compatdata_warning = f"删除 Proton 前缀失败: {exc}"
                        continue
                    compatdata_cleanup["removed_paths"].append(compat_dir)
                    compatdata_cleanup["freed_bytes"] += int(size_bytes)
            else:
                compatdata_warning = "未找到 Steam AppID，跳过 Proton 前缀清理"

        removed = await asyncio.to_thread(
            self.store.remove_installed_game,
            game_id=record.game_id,
            install_path=record.install_path,
        )
        persist_warning = ""
        if removed is None:
            # 某些异常场景下 remove 可能返回空，回退为内存移除避免前端直接报错。
            removed = self._remove_installed_record_in_memory(
                game_id=record.game_id,
                install_path=record.install_path,
            )
            if removed is not None:
                try:
                    await asyncio.to_thread(self.store.save)
                except Exception as exc:
                    persist_warning = str(exc)
                    config.logger.warning("Installed record fallback save failed: %s", exc)
            else:
                # 记录已被并发清理（另一路卸载/面板刷新裁剪掉已删目录）：
                # 文件都删完了，继续清理 Steam 快捷方式即可，不要在这里报错。
                removed = record
                config.logger.info(
                    "Uninstall record already gone, continue cleanup game=%s path=%s",
                    record.game_id,
                    record.install_path,
                )

        steam_cleanup: Dict[str, Any] = {}
        steam_warning = ""
        record_game_id = str(record.game_id or "").strip()
        if record_game_id:
            try:
                steam_cleanup = await remove_tianyi_shortcut(game_id=record_game_id)
            except Exception as exc:
                steam_cleanup = {"ok": False, "removed": False, "message": str(exc)}

            if not bool(steam_cleanup.get("ok")):
                steam_warning = f"Steam 快捷方式清理失败：{str(steam_cleanup.get('message', '') or '未知错误')}"
            elif not bool(steam_cleanup.get("cleanup_ok", True)):
                steam_warning = "Steam 快捷方式已删除，但 Proton 映射或封面清理失败"
        else:
            steam_cleanup = {"ok": False, "removed": False, "message": "缺少 game_id，跳过 Steam 快捷方式清理"}
            steam_warning = "Steam 快捷方式清理已跳过：缺少 game_id"

        removed_key = self._installed_record_session_key(record)
        if removed_key:
            async with self._playtime_lock:
                self._playtime_sessions.pop(removed_key, None)

        self._invalidate_panel_cache(installed=True)
        summary = self._build_installed_summary(limit=60, persist=False)
        self._panel_installed_cache = {
            "total": int(summary.get("total", 0) or 0),
            "preview": list(summary.get("preview") or []),
        }
        self._panel_installed_cache_at = time.monotonic()
        response: Dict[str, Any] = {
            "removed": True,
            "game_id": str(record.game_id or ""),
            "title": str(record.game_title or ""),
            "install_path": str(record.install_path or ""),
            "files_deleted": bool(removed_files),
            "installed": summary,
            "steam": steam_cleanup,
            "compatdata": compatdata_cleanup,
        }
        warnings: List[str] = []
        if persist_warning:
            warnings.append(f"卸载记录回退保存失败：{persist_warning}")
        if steam_warning:
            warnings.append(steam_warning)
        if compatdata_warning:
            warnings.append(compatdata_warning)
        if warnings:
            response["warning"] = "；".join(warnings)
        return response

    async def prepare_install(
        self,
        *,
        game_id: str = "",
        share_url: str = "",
        file_ids: Optional[Sequence[str]] = None,
        download_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """生成安装前确认数据（不创建任务）。"""
        plan = await self._build_install_plan(
            game_id=game_id,
            share_url=share_url,
            file_ids=file_ids,
            download_dir=download_dir,
            install_dir=install_dir,
        )
        # 只对 RPC 返回值脱敏：去掉 share_ctx 里的 Cookie/Authorization 私钥与直链；
        # 内部 _build_install_plan/start_install 仍用完整上下文建任务。
        return self._plan_for_rpc(plan)

    async def start_install(
        self,
        *,
        game_id: str = "",
        share_url: str = "",
        file_ids: Optional[Sequence[str]] = None,
        split_count: Optional[int] = None,
        download_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """确认后创建下载任务并进入安装链路。"""
        async with self._lock:
            plan = await self._build_install_plan(
                game_id=game_id,
                share_url=share_url,
                file_ids=file_ids,
                download_dir=download_dir,
                install_dir=install_dir,
            )
            if not bool(plan.get("can_install")):
                raise TianyiApiError("空间不足，无法开始安装")

            settings = self.store.settings
            split = int(split_count or settings.split_count or 16)
            split = max(1, min(64, split))

            plan_game_id = str(plan.get("game_id", "") or game_id or "").strip()
            if plan_game_id:
                active_existing = [
                    task for task in list(self.store.tasks)
                    if str(task.game_id or "").strip() == plan_game_id
                    and (
                        not _is_terminal(task.status)
                        # 下载完成但还没安装完的任务仍是“活动安装”，不能再建一份下载。
                        or (
                            str(task.status or "") == "complete"
                            and not bool(task.post_processed)
                        )
                    )
                ]
                if active_existing:
                    # 双击/双入口重复安装：复用正在下载的任务，避免两个 aria2 写同一文件。
                    return {
                        "plan": self._plan_for_rpc(plan),
                        "tasks": [_task_to_view(task) for task in active_existing],
                        "reused": True,
                    }

            async with self._refresh_lock:
                created = await self._create_tasks_from_plan(plan=plan, split=split)
                self.store.upsert_tasks(created)
                self._invalidate_panel_cache(tasks=True)
            await self.refresh_tasks(sync_aria2=True)

            created_ids = {task.task_id for task in created}
            created_view = [_task_to_view(task) for task in self.store.tasks if task.task_id in created_ids]
            return {
                "plan": self._plan_for_rpc(plan),
                "tasks": created_view,
            }

    async def batch_install_games(self, game_ids: Sequence[str]) -> Dict[str, Any]:
        """批量开始安装：去重、最多 20 个、按顺序执行，单个失败不中断。"""
        ordered: List[str] = []
        seen = set()
        raw_ids = [game_ids] if isinstance(game_ids, str) else list(game_ids or [])
        for raw in raw_ids:
            target = str(raw or "").strip()
            if not target or target in seen:
                continue
            seen.add(target)
            ordered.append(target)
            if len(ordered) >= BATCH_INSTALL_MAX_GAMES:
                break

        results: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        started = 0
        failed = 0
        for game_id in ordered:
            try:
                data = await self.start_install(game_id=game_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed += 1
                message = _describe_exception(exc)
                config.logger.warning("批量安装失败 game_id=%s: %s", game_id, message)
                results.append({
                    "game_id": game_id,
                    "ok": False,
                    "reused": False,
                    "task_ids": [],
                    "message": message,
                })
                errors.append({"game_id": game_id, "message": message})
                continue

            tasks = data.get("tasks") if isinstance(data, dict) else []
            task_ids = [
                str(item.get("task_id", "") or "")
                for item in list(tasks or [])
                if isinstance(item, dict) and item.get("task_id")
            ]
            started += 1
            results.append({
                "game_id": game_id,
                "ok": True,
                "reused": bool(data.get("reused")) if isinstance(data, dict) else False,
                "task_ids": task_ids,
                "message": "",
            })
        return {
            "attempted": len(ordered),
            "started": started,
            "failed": failed,
            "results": results,
            "errors": errors,
        }

    async def create_tasks_for_game(
        self,
        *,
        game_id: str = "",
        share_url: str = "",
        file_ids: Optional[Sequence[str]] = None,
        split_count: Optional[int] = None,
        download_dir: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """兼容旧接口：直接创建下载任务。"""
        result = await self.start_install(
            game_id=game_id,
            share_url=share_url,
            file_ids=file_ids,
            split_count=split_count,
            download_dir=download_dir,
            install_dir=None,
        )
        tasks = result.get("tasks")
        if isinstance(tasks, list):
            return [item for item in tasks if isinstance(item, dict)]
        return []

    async def _build_install_plan(
        self,
        *,
        game_id: str = "",
        share_url: str = "",
        file_ids: Optional[Sequence[str]] = None,
        download_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """构建安装计划与空间探针信息。"""
        open_path = ""
        executable_name = ""
        platform = "pc"
        if not share_url:
            item = self.catalog.get_by_game_id(game_id)
            if not item:
                raise ValueError("未找到对应游戏条目")
            share_url = item.down_url
            game_title = item.title
            game_id = item.game_id
            open_path = str(item.openpath or "")
            executable_name = str(getattr(item, "executable_name", "") or "")
            platform = str(item.platform or "pc")
        else:
            normalized_share_url = str(share_url or "").strip()
            if not _share_provider(normalized_share_url):
                raise ValueError(
                    "只支持天翼云盘（cloud.189.cn）、百度网盘（pan.baidu.com）、"
                    "夸克网盘（pan.quark.cn）或迅雷网盘（pan.xunlei.com）分享链接"
                )
            matched_item = None
            for entry in self.catalog.entries:
                if game_id and str(entry.game_id) != str(game_id):
                    continue
                if str(entry.down_url or "").strip() == normalized_share_url:
                    matched_item = entry
                    break
            if matched_item is None:
                for entry in self.catalog.entries:
                    if str(entry.down_url or "").strip() == normalized_share_url:
                        matched_item = entry
                        break

            if matched_item is not None:
                game_title = str(matched_item.title or game_id or "自定义分享")
                game_id = str(matched_item.game_id or game_id or normalized_share_url)
                open_path = str(matched_item.openpath or "")
                executable_name = str(getattr(matched_item, "executable_name", "") or "")
                platform = str(matched_item.platform or "pc")
                if "pwd=" not in normalized_share_url and str(matched_item.pwd or "").strip():
                    joiner = "&" if "?" in normalized_share_url else "?"
                    normalized_share_url = f"{normalized_share_url}{joiner}pwd={matched_item.pwd.strip()}"
                share_url = normalized_share_url
            else:
                game_title = game_id or "自定义分享"
                game_id = game_id or normalized_share_url

        platform = str(platform or "pc").strip().lower() or "pc"
        emulator = emulator_name_for_platform(platform)
        if platform != "pc" and not emulator:
            raise ValueError(
                f"当前只支持 PC 与已接入模拟器的平台（GBA/PSP/NDS/PS1/FC/MD/3DS/PS2/PS3/Switch），{platform.upper()} 暂未接入模拟器"
            )
        emulator_info: Dict[str, Any] = {}
        if emulator:
            emulator_info = await asyncio.to_thread(emulator_status, platform, self.plugin_dir)
            if not emulator_info.get("available"):
                raise ValueError(str(emulator_info.get("message") or "mGBA 不可用"))

        settings = self.store.settings
        target_download = (download_dir or settings.download_dir or self.plugin.downloads_dir).strip()
        if not target_download:
            raise ValueError("下载目录为空")
        target_download = os.path.realpath(os.path.expanduser(target_download))
        os.makedirs(target_download, exist_ok=True)

        target_install = (install_dir or settings.install_dir or target_download).strip()
        if not target_install:
            raise ValueError("安装目录为空")
        target_install = os.path.realpath(os.path.expanduser(target_install))
        os.makedirs(target_install, exist_ok=True)

        rom_target = ""
        if emulator:
            # openpath 可能带尾斜杠（目录目标）：先去掉尾斜杠再取基名，否则会被当成空。
            open_path_norm = str(open_path or "").replace("\\", "/").strip().strip("/")
            rom_target = os.path.basename(open_path_norm).strip()
            if not rom_target:
                # 目录条目可能缺少 openpath：先允许解析分享，稍后从文件列表自动挑选 ROM/压缩包。
                pass
        provider = _share_provider(share_url)
        if not provider:
            raise ValueError("分享链接来源不受支持")
        share_ctx: Dict[str, Any] = {}
        if provider == "baidu":
            baidu_cookie = str(self.store.baidu_login.cookie or "").strip()
            if has_baidu_bduss_cookie(baidu_cookie):
                provider = "baidu"
            elif self.store.baidu_openapi.configured:
                provider = "baidu_openapi"
            else:
                raise TianyiApiError("请先扫码登录百度网盘（设置 → 百度网盘扫码登录）")
        if provider == "tianyi":
            login_ok, _, message = await self.check_login_state()
            if not login_ok:
                raise TianyiApiError(message or "请先登录天翼账号")
            try:
                resolved = await resolve_share(
                    share_url,
                    self.store.login.cookie,
                    target_name=rom_target,
                )
            except TianyiApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                diagnostics.setdefault("stage", "resolve_share")
                raise TianyiApiError(str(exc), diagnostics=diagnostics) from exc
        elif provider == "baidu":
            baidu_cookie = str(self.store.baidu_login.cookie or "").strip()
            try:
                resolved, share_ctx = await resolve_baidu_share(share_url, baidu_cookie)
            except BaiduApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                diagnostics.setdefault("stage", "baidu_resolve_share")
                raise TianyiApiError(f"百度网盘解析失败：{exc}", diagnostics=diagnostics) from exc
        elif provider == "quark":
            quark_cookie = str(self.store.quark_login.cookie or "").strip()
            if not quark_cookie:
                raise TianyiApiError(
                    "请先登录夸克网盘（设置 → 夸克网盘 Cookie 登录）",
                    diagnostics={"stage": "quark_login", "provider": "quark"},
                )
            if not self.store.quark_login.logged_in:
                raise TianyiApiError(
                    "夸克网盘 Cookie 缺少 __pus/__puus，请重新复制完整 Cookie",
                    diagnostics={"stage": "quark_login", "provider": "quark"},
                )
            try:
                resolved, share_ctx = await resolve_quark_share(share_url, quark_cookie)
            except QuarkApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                diagnostics.setdefault("stage", "quark_resolve_share")
                diagnostics.setdefault("provider", "quark")
                if exc.code is not None:
                    diagnostics.setdefault("code", exc.code)
                raise TianyiApiError(f"夸克网盘解析失败：{exc}", diagnostics=diagnostics) from exc
            # 解析阶段若 __puus 被轮换，立刻写回 store，避免后续建任务/重试拿到旧 Cookie。
            await self._persist_quark_cookie_update(share_ctx)
        elif provider == "xunlei":
            # 迅雷公开分享无需登录即可解析；Authorization/Cookie 是可选凭据，遇到 401/403 才需要。
            xunlei_authorization = normalize_authorization(
                str(self.store.xunlei_login.authorization or "")
            )
            xunlei_cookie = normalize_cookie(str(self.store.xunlei_login.cookie or ""))
            # device_id 的持久化由调用方负责：优先复用历史迅雷任务 ctx 里的值，保持设备指纹稳定。
            xunlei_device_id = ""
            for _history_task in reversed(list(self.store.tasks)):
                if str(getattr(_history_task, "provider", "") or "").strip() != "xunlei":
                    continue
                _history_ctx = getattr(_history_task, "share_ctx", None)
                if isinstance(_history_ctx, dict):
                    candidate = str(_history_ctx.get("device_id") or "").strip()
                    if candidate:
                        xunlei_device_id = candidate
                        break
            xunlei_refresh_token = str(self.store.xunlei_login.refresh_token or "").strip()
            xunlei_credential_snapshot = xunlei_login_state_snapshot(self.store.xunlei_login)
            try:
                resolved, share_ctx = await resolve_xunlei_share(
                    share_url,
                    xunlei_authorization,
                    xunlei_cookie,
                    device_id=xunlei_device_id,
                    refresh_token=xunlei_refresh_token,
                )
            except XunleiApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                diagnostics.setdefault("stage", "xunlei_resolve_share")
                diagnostics.setdefault("provider", "xunlei")
                if exc.code is not None:
                    diagnostics.setdefault("code", exc.code)
                if is_xunlei_auth_error(exc):
                    raise TianyiApiError(
                        f"迅雷网盘解析失败：{exc}（请在设置 → 迅雷网盘 填写 Authorization/Cookie 后重试）",
                        diagnostics=diagnostics,
                    ) from exc
                raise TianyiApiError(f"迅雷网盘解析失败：{exc}", diagnostics=diagnostics) from exc
            # refresh_token 会轮换：解析前刷新成功的结果要立刻写回 store（含 expires_at）。
            await self._persist_xunlei_credential_updates(
                share_ctx.get("_credentials_updated") if isinstance(share_ctx, dict) else None,
                share_ctx=share_ctx if isinstance(share_ctx, dict) else None,
                expected_snapshot=xunlei_credential_snapshot,
            )
        else:
            try:
                await self._ensure_baidu_openapi_access_token()
                resolved, share_ctx = await resolve_baidu_openapi_share_url(share_url=share_url)
            except BaiduOpenApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                diagnostics.setdefault("stage", "baidu_resolve_share")
                raise TianyiApiError(f"百度网盘解析失败：{exc}", diagnostics=diagnostics) from exc
        # 文件夹分享：新版解析器返回 folder 条目 + 递归叶子（path/folder_path）；
        # 旧版/回退解析器只有 folder 时用夸克 walker 幂等兜底展开，再统一按平台/openpath 选取。
        available_files: List[Any] = list(resolved.files)
        if (
            not any(not bool(getattr(item, "is_folder", False)) for item in available_files)
            and any(bool(getattr(item, "is_folder", False)) for item in available_files)
        ):
            await _expand_quark_folder_entries(
                provider,
                share_ctx,
                resolved,
                str(self.store.quark_login.cookie or "").strip(),
            )
            available_files = list(resolved.files)

        had_open_path = bool(open_path)
        files, open_path, rom_target = select_plan_files(
            available_files,
            emulator=bool(emulator),
            rom_target=rom_target,
            open_path=open_path,
            file_ids=file_ids,
            platform=platform,
            game_title=game_title,
        )
        if emulator and not had_open_path and open_path:
            config.logger.info(
                "openpath 缺失，自动选择模拟器资源: game=%s platform=%s file=%s",
                game_id,
                platform,
                open_path,
            )

        required_download_bytes = sum(max(0, int(file_item.size or 0)) for file_item in files)
        required_install_bytes = required_download_bytes
        # 解压后通常比压缩包大，给用户一个估算值（不作为硬性拦截，避免误伤高压缩比资源）。
        required_install_estimate_bytes = int(required_download_bytes * INSTALL_SPACE_ESTIMATE_FACTOR)
        free_download_bytes = _disk_free_bytes(target_download)
        free_install_bytes = _disk_free_bytes(target_install)
        download_dir_ok = free_download_bytes >= required_download_bytes
        install_dir_ok = free_install_bytes >= required_install_bytes
        can_install = bool(download_dir_ok and install_dir_ok)
        same_storage = os.path.realpath(target_download) == os.path.realpath(target_install)
        # 同一块盘时，压缩包和解压内容会同时存在，估算值要叠加。
        install_estimate_required_bytes = required_install_estimate_bytes
        if same_storage:
            install_estimate_required_bytes = required_download_bytes + required_install_estimate_bytes
        install_estimate_ok = free_install_bytes >= install_estimate_required_bytes

        plan_files: List[Dict[str, Any]] = []
        for file_item in files:
            plan_file: Dict[str, Any] = {
                "file_id": str(file_item.file_id or ""),
                "name": str(file_item.name or ""),
                "size": max(0, int(file_item.size or 0)),
                "is_folder": bool(file_item.is_folder),
            }
            relative_path = _resolved_item_rel_path(file_item)
            if relative_path:
                plan_file["path"] = relative_path
            plan_files.append(plan_file)

        plan_warnings = _plan_truncation_warnings(share_ctx, resolved)
        return {
            "game_id": game_id,
            "game_title": game_title,
            "provider": provider,
            "share_ctx": share_ctx,
            "platform": platform,
            "emulator": emulator,
            "emulator_info": emulator_info,
            "rom_target": rom_target,
            "openpath": open_path,
            "executable_name": executable_name,
            "share_url": share_url,
            "share_code": resolved.share_code,
            "share_id": resolved.share_id,
            "pwd": resolved.pwd,
            "download_dir": target_download,
            "install_dir": target_install,
            "required_download_bytes": required_download_bytes,
            "required_install_bytes": required_install_bytes,
            "required_download_human": _format_size_bytes(required_download_bytes),
            "required_install_human": _format_size_bytes(required_install_bytes),
            "free_download_bytes": free_download_bytes,
            "free_install_bytes": free_install_bytes,
            "free_download_human": _format_size_bytes(free_download_bytes),
            "free_install_human": _format_size_bytes(free_install_bytes),
            "required_install_estimate_bytes": required_install_estimate_bytes,
            "required_install_estimate_human": _format_size_bytes(required_install_estimate_bytes),
            "install_estimate_required_bytes": install_estimate_required_bytes,
            "install_estimate_required_human": _format_size_bytes(install_estimate_required_bytes),
            "install_estimate_ok": install_estimate_ok,
            "same_storage": bool(same_storage),
            "download_dir_ok": download_dir_ok,
            "install_dir_ok": install_dir_ok,
            "can_install": can_install,
            "file_count": len(plan_files),
            "files": plan_files,
            "warnings": plan_warnings,
        }

    def _compact_share_ctx(self, share_ctx: Dict[str, Any]) -> Dict[str, Any]:
        """持久化任务时去掉直链类字段（dlink 内含 access_token），只保留重新取链所需字段。

        兼容百度（files 为 fid->meta 字典）、夸克（files 为条目列表）与
        迅雷（files 为条目列表，含 download_url）三种 share_ctx。
        """
        if not isinstance(share_ctx, dict):
            return {}

        dropped_keys = {"files", "dlink", "download_url", "refresh_token", "access_token"}
        # `_authorization` / `_cookie` / `_refresh_token` / `_credentials_updated` 等
        # 私有键（`_` 前缀）一律不落盘；refresh_token/access_token 也不进任务
        # （旧任务的旧 refresh 不得覆盖当前 store 登录态）；仅 expires_at 时间戳保留。
        result = {
            key: value
            for key, value in share_ctx.items()
            if key not in dropped_keys and not str(key).startswith("_")
        }

        def _compact_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
            return {
                key: value
                for key, value in meta.items()
                if key not in {"dlink", "download_url"} and not str(key).startswith("_")
            }

        files: Any
        raw_files = share_ctx.get("files")
        if isinstance(raw_files, dict):
            files = {
                str(file_id): _compact_meta(meta)
                for file_id, meta in raw_files.items()
                if isinstance(meta, dict)
            }
        elif isinstance(raw_files, list):
            files = [_compact_meta(meta) for meta in raw_files if isinstance(meta, dict)]
        else:
            files = {}
        result["files"] = files
        return result

    def _compact_baidu_share_ctx(self, share_ctx: Dict[str, Any]) -> Dict[str, Any]:
        """兼容旧调用：百度 share_ctx 压缩，等价于通用 ``_compact_share_ctx``。"""
        return self._compact_share_ctx(share_ctx)

    def _plan_for_rpc(self, plan: Any) -> Dict[str, Any]:
        """复制安装计划并脱敏 ``share_ctx``，供 prepare/start 的 RPC 返回使用。

        UI 只需要 files/大小/目录/can_install 等字段；share_ctx 改用严格白名单
        （``_public_share_ctx``）：bdstoken / stoken / pass_code_token / randsk /
        sekey / refresh_token / 各类 Cookie/Authorization 与直链一律不外发。
        内部任务持久化仍走 ``_compact_share_ctx``，保留重试取链所需上下文。
        """
        if not isinstance(plan, dict):
            return {}
        safe = dict(plan)
        share_ctx = plan.get("share_ctx")
        if isinstance(share_ctx, dict):
            safe["share_ctx"] = _public_share_ctx(share_ctx)
        return safe

    async def _persist_quark_cookie_update(self, share_ctx: Any) -> bool:
        """把夸克接口响应里轮换的 Cookie 写回 store。

        `fetch_quark_download_url`/`resolve_quark_share` 会把轮换后的完整 Cookie 放在
        `share_ctx["_credentials_updated"]["cookie"]`（仅内存）。不写回 store 的话，
        下一次解析/换链仍用旧 `__puus`，会 401；改 cookie 同时刷新 `logged_in` 判定。
        """
        if not isinstance(share_ctx, dict):
            return False
        updated = share_ctx.get("_credentials_updated")
        cookie = ""
        if isinstance(updated, dict):
            cookie = str(updated.get("cookie") or "").strip()
        if not cookie:
            cookie = str(share_ctx.get("_cookie") or "").strip()
        state = self.store.quark_login
        if not cookie or cookie == str(state.cookie or "").strip():
            return False
        lowered = cookie.lower()
        if "__pus=" not in lowered and "__puus=" not in lowered:
            return False
        state.cookie = cookie
        state.updated_at = _now_wall_ts()
        try:
            await asyncio.to_thread(self.store.save)
        except Exception as exc:  # noqa: BLE001 - 回写失败不阻断已经拿到的下载链
            config.logger.warning(
                "夸克 Cookie 轮换写回失败: %s", _redact_text(str(exc))[:200]
            )
            return False
        self._invalidate_panel_cache(all_data=True)
        config.logger.info("夸克 Cookie 已轮换并写回 store len=%s", len(cookie))
        return True

    async def _persist_xunlei_credential_updates(
        self,
        updates: Any,
        *,
        share_ctx: Any = None,
        expected_snapshot: Any = None,
    ) -> bool:
        """把迅雷刷新后的 authorization/refresh_token/expires_at 写回 store。

        refresh_token 会轮换：刷新成功后即使后续取链失败，也必须回写新值（否则旧
        refresh 可能已失效）。但写回前必须确认 store 未被用户手动保存/清空/重新扫码
        改过（expected_snapshot）：否则旧账号的刷新结果会覆盖新登录态、甚至把已登出
        账号复活。share_ctx 只同步 expires_at 元数据，refresh_token 只留在 store，
        authorization 绝不写进任务。
        """
        if not isinstance(updates, dict):
            return False
        state = self.store.xunlei_login
        if expected_snapshot is not None and xunlei_login_state_snapshot(state) != expected_snapshot:
            config.logger.info("迅雷凭据在刷新期间已被修改，丢弃旧刷新结果（不回写 store/share_ctx）")
            return False
        auth = normalize_authorization(str(updates.get("authorization") or ""))
        refresh = str(updates.get("refresh_token") or "").strip()
        expires_at = max(0, _safe_int(updates.get("expires_at"), 0))
        user_id = str(updates.get("user_id") or "").strip()
        changed = False
        if auth and auth != str(state.authorization or ""):
            state.authorization = auth
            changed = True
        if refresh and refresh != str(state.refresh_token or ""):
            state.refresh_token = refresh
            changed = True
        if expires_at and expires_at != int(getattr(state, "expires_at", 0) or 0):
            state.expires_at = expires_at
            changed = True
        if user_id and not str(state.user_account or "").strip():
            state.user_account = user_id
            changed = True
        if isinstance(share_ctx, dict):
            if expires_at:
                share_ctx["expires_at"] = expires_at
        if not changed:
            return False
        state.updated_at = _now_wall_ts()
        try:
            await asyncio.to_thread(self.store.save)
        except Exception as exc:  # noqa: BLE001 - 内存里的新凭据仍可继续用
            config.logger.warning(
                "迅雷刷新凭据写回失败: %s", _redact_text(str(exc))[:200]
            )
            return False
        self._invalidate_panel_cache(all_data=True)
        config.logger.info(
            "迅雷刷新凭据已写回 store token_rotated=%s expires_at=%s",
            bool(refresh),
            expires_at,
        )
        return True

    async def _fetch_baidu_web_direct_url(self, share_ctx: Dict[str, Any], file_id: str, file_name: str = "") -> str:
        cookie = str(self.store.baidu_login.cookie or "").strip()
        if not has_baidu_bduss_cookie(cookie):
            raise BaiduApiError("未登录百度网盘，请先扫码登录", diagnostics={"stage": "login"})
        return await fetch_baidu_download_url(cookie, share_ctx, file_id, file_name=file_name)

    async def _fetch_baidu_direct_url(self, share_ctx: Dict[str, Any], file_id: str) -> str:
        access_token = await self._ensure_baidu_openapi_access_token()
        try:
            return await fetch_baidu_openapi_download_url(
                access_token=access_token,
                share_ctx=share_ctx,
                file_id=file_id,
            )
        except BaiduOpenApiError as exc:
            if not is_baidu_openapi_auth_error(exc):
                raise
            access_token = await self._ensure_baidu_openapi_access_token(force_refresh=True)
            return await fetch_baidu_openapi_download_url(
                access_token=access_token,
                share_ctx=share_ctx,
                file_id=file_id,
            )

    async def _fetch_quark_direct_url(self, share_ctx: Dict[str, Any], file_id: str, file_name: str = "") -> str:
        """获取夸克直链（按需转存）；错误统一带 provider/code/stage 诊断。"""
        cookie = str(self.store.quark_login.cookie or "").strip()
        if not cookie or not self.store.quark_login.logged_in:
            raise TianyiApiError(
                "请先登录夸克网盘（设置 → 夸克网盘 Cookie 登录）",
                diagnostics={"stage": "quark_login", "provider": "quark"},
            )
        try:
            return await fetch_quark_download_url(cookie, share_ctx, file_id, file_name)
        except QuarkApiError as exc:
            diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
            diagnostics.setdefault("stage", exc.stage or "quark_direct_url")
            diagnostics.setdefault("provider", "quark")
            if exc.code is not None:
                diagnostics.setdefault("code", exc.code)
            raise TianyiApiError(f"夸克网盘直链获取失败：{exc}", diagnostics=diagnostics) from exc
        finally:
            # Cookie 轮换可能发生在失败前（例如转存时 __puus 已更新但后续校验失败），
            # 所以 finally 里无论成败都回写。_readd_task_download 也走本方法，同样覆盖。
            await self._persist_quark_cookie_update(share_ctx)

    async def _fetch_xunlei_direct_url(self, share_ctx: Dict[str, Any], file_id: str, file_name: str = "") -> str:
        """获取迅雷直链（公开分享可匿名；私有凭据从登录态注入，不持久化到任务里）。"""
        login_state = self.store.xunlei_login
        # 记录刷新前的 store 凭据快照：异步取链期间若用户手动换凭据/登出/重新扫码，
        # finally 里的旧刷新结果必须丢弃，不能覆盖新登录态。
        credential_snapshot = xunlei_login_state_snapshot(login_state)
        ctx = dict(share_ctx) if isinstance(share_ctx, dict) else {}
        ctx["_authorization"] = normalize_authorization(str(login_state.authorization or ""))
        ctx["_cookie"] = normalize_cookie(str(login_state.cookie or ""))
        # 只用 store 当前的 refresh_token。任务 share_ctx 里可能残留旧账号/登出前的
        # refresh_token，绝不能拿它回退刷新并写回（会覆盖新凭据或复活已登出账号）。
        ctx["_refresh_token"] = str(login_state.refresh_token or "").strip()
        credential_updates: Dict[str, Any] = {}

        def _capture_credentials(updated: Any) -> None:
            if isinstance(updated, dict):
                credential_updates.update(updated)

        try:
            return await fetch_xunlei_download_url(
                ctx,
                file_id,
                file_name=file_name,
                on_credentials_refreshed=_capture_credentials,
            )
        except XunleiApiError as exc:
            diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
            diagnostics.setdefault("stage", exc.stage or "xunlei_direct_url")
            diagnostics.setdefault("provider", "xunlei")
            if exc.code is not None:
                diagnostics.setdefault("code", exc.code)
            hint = (
                "（请检查 Authorization/Cookie 是否有效）"
                if is_xunlei_auth_error(exc)
                else ""
            )
            raise TianyiApiError(f"迅雷网盘直链获取失败：{exc}{hint}", diagnostics=diagnostics) from exc
        finally:
            # refresh_token 会轮换：刷新成功即写回（即便取链随后失败）；同时把
            # refresh_token/expires_at 元数据同步进 share_ctx（不写 authorization）。
            if credential_updates:
                await self._persist_xunlei_credential_updates(
                    credential_updates,
                    share_ctx=share_ctx if isinstance(share_ctx, dict) else None,
                    expected_snapshot=credential_snapshot,
                )

    async def _create_tasks_from_plan(self, *, plan: Dict[str, Any], split: int) -> List[TianyiTaskRecord]:
        """根据安装计划创建 aria2 下载任务。"""
        await self.aria2.ensure_running()
        await self.apply_saved_download_speed_limit()
        provider = _normalize_download_provider(plan.get("provider"))
        if provider not in _SUPPORTED_DOWNLOAD_PROVIDERS:
            raise TianyiApiError(f"不支持的网盘来源：{provider}")
        share_ctx = plan.get("share_ctx") if isinstance(plan.get("share_ctx"), dict) else {}
        share_url = str(plan.get("share_url", "") or "").strip()
        access_token = ""
        if provider == "tianyi":
            access_token = await fetch_access_token(self.store.login.cookie)

        share_id = str(plan.get("share_id", "")).strip()
        share_code = str(plan.get("share_code", "")).strip()
        game_id = str(plan.get("game_id", "")).strip()
        game_title = str(plan.get("game_title", "")).strip() or game_id or "未命名游戏"
        open_path = str(plan.get("openpath", "") or "")
        executable_name = str(plan.get("executable_name", "") or "")
        target_dir = str(plan.get("download_dir", "")).strip()

        plan_files = [
            item
            for item in list(plan.get("files", []))
            if isinstance(item, dict) and str(item.get("file_id", "")).strip()
        ]

        # 同一文件路径不能同时被别的活动/待安装任务使用，否则两个 aria2 任务会写同一文件。
        protected_paths: Dict[str, str] = {}
        for existing in list(getattr(self.store, "tasks", []) or []):
            existing_status = str(getattr(existing, "status", "") or "")
            if _is_terminal(existing_status) and not (
                existing_status == "complete"
                and not bool(getattr(existing, "post_processed", False))
            ):
                continue
            try:
                existing_path = self._task_local_path(existing)
            except Exception:
                existing_path = ""
            if existing_path:
                protected_paths[existing_path] = str(getattr(existing, "task_id", "") or "")

        prepared_files: List[Dict[str, Any]] = []
        seen_paths: Dict[str, str] = {}
        for file_item in plan_files:
            file_id = str(file_item.get("file_id", "")).strip()
            # 分享侧路径不可信：逐段清洗并拒绝越界；文件夹分享保留相对子目录，
            # 这样不同子目录的同名文件不会互相覆盖，多分卷/多碟的目录分组也能保留。
            safe_name = _safe_download_file_name(file_item.get("name"), file_id)
            raw_relative = str(
                file_item.get("path", "") or file_item.get("relative_path", "") or ""
            ).strip()
            safe_relative = _safe_download_relative_path(
                file_item.get("name"), file_id, raw_relative
            )
            local_path = os.path.join(target_dir, *safe_relative.split("/"))
            if not _is_within_dir(local_path, target_dir):
                # sanitizer 已清洗过路径；这里再做一次 realpath 越界兜底（回退单层安全文件名）。
                safe_name = _safe_download_file_name(file_item.get("name"), file_id)
                safe_relative = safe_name
                local_path = os.path.join(target_dir, safe_name)
                if not _is_within_dir(local_path, target_dir):
                    raise TianyiApiError(
                        f"非法的下载文件路径：{file_item.get('path') or file_item.get('name')!r}"
                    )
            path_key = os.path.realpath(local_path)
            if path_key in seen_paths:
                raise TianyiApiError(
                    f"安装计划包含同名文件「{safe_relative}」，请分开安装或重命名资源后重试"
                )
            if path_key in protected_paths:
                raise TianyiApiError(
                    f"已有下载/安装任务正在使用同名文件「{safe_relative}」，请先完成或移除该任务后重试"
                )
            seen_paths[path_key] = file_id
            prepared_files.append(
                {
                    "file_id": file_id,
                    "name": safe_name,
                    "out_name": safe_relative,
                    "size": max(0, _safe_int(file_item.get("size"), 0)),
                    "local_path": local_path,
                }
            )

        # 同一安装计划（尤其是分卷/多包）共用一个 group_id：全部下载完成后才一起安装。
        group_id = uuid.uuid4().hex if prepared_files else ""
        group_total = len(prepared_files)

        created: List[TianyiTaskRecord] = []
        quarantined: List[tuple] = []
        try:
            for file_item in prepared_files:
                file_id = str(file_item["file_id"])
                name = str(file_item["name"])
                out_name = str(file_item["out_name"])
                file_size = max(0, _safe_int(file_item.get("size"), 0))
                local_path = str(file_item["local_path"])

                if provider == "baidu":
                    direct_url = await self._fetch_baidu_web_direct_url(share_ctx, file_id, name)
                    add_kwargs = {
                        "direct_url": direct_url,
                        "cookie": str(self.store.baidu_login.cookie or "").strip(),
                        "download_dir": target_dir,
                        "out_name": out_name,
                        "split": split,
                        "referer": "https://pan.baidu.com/disk/home",
                        "user_agent": "pan.baidu.com",
                    }
                elif provider == "baidu_openapi":
                    direct_url = await self._fetch_baidu_direct_url(share_ctx, file_id)
                    add_kwargs = {
                        "direct_url": direct_url,
                        "cookie": "",
                        "download_dir": target_dir,
                        "out_name": out_name,
                        "split": split,
                        "referer": "https://pan.baidu.com/disk/home",
                        "user_agent": "pan.baidu.com",
                    }
                elif provider == "quark":
                    direct_url = await self._fetch_quark_direct_url(share_ctx, file_id, name)
                    add_kwargs = {
                        "direct_url": direct_url,
                        "cookie": str(self.store.quark_login.cookie or "").strip(),
                        "download_dir": target_dir,
                        "out_name": out_name,
                        "split": split,
                        "referer": QUARK_REFERER,
                        "user_agent": QUARK_UA,
                    }
                elif provider == "xunlei":
                    direct_url = await self._fetch_xunlei_direct_url(share_ctx, file_id, name)
                    # 迅雷签名 CDN 直链不依赖 Cookie：带网页 UA + Referer 即可下载。
                    add_kwargs = {
                        "direct_url": direct_url,
                        "cookie": "",
                        "download_dir": target_dir,
                        "out_name": out_name,
                        "split": split,
                        "referer": XUNLEI_REFERER,
                        "user_agent": XUNLEI_UA,
                    }
                else:
                    direct_url = await fetch_download_url(
                        self.store.login.cookie,
                        access_token,
                        share_id,
                        file_id,
                    )
                    add_kwargs = {
                        "direct_url": direct_url,
                        "cookie": self.store.login.cookie,
                        "download_dir": target_dir,
                        "out_name": out_name,
                        "split": split,
                    }

                # 新建下载计划前隔离同名遗留文件：aria2 的 continue=true 会把它们当成
                # 已下载前缀（旧安装包/旧源半成品），轻则秒完成旧包，重则拼出坏归档。
                backup_path = _quarantine_stale_target_file(local_path)
                if backup_path:
                    quarantined.append((local_path, backup_path))
                gid = await self.aria2.add_uri(**add_kwargs)
                now = _now_wall_ts()
                created.append(
                    TianyiTaskRecord(
                        task_id=str(uuid.uuid4()),
                        gid=gid,
                        game_id=game_id,
                        game_title=game_title,
                        share_code=share_code,
                        share_id=share_id,
                        file_id=file_id,
                        file_name=name,
                        download_dir=target_dir,
                        local_path=local_path,
                        status="waiting",
                        progress=0.0,
                        speed=0,
                        openpath=open_path,
                        executable_name=executable_name,
                        file_size=file_size,
                        group_id=group_id,
                        group_total=group_total,
                        platform=str(plan.get("platform", "pc") or "pc"),
                        provider=provider,
                        share_url=share_url,
                        share_ctx=self._compact_share_ctx(share_ctx) if share_ctx else {},
                        created_at=now,
                        updated_at=now,
                    )
                )
        except Exception:
            # 任一分卷/文件失败：回滚已加入 aria2 的任务，避免孤儿下载；并把本次已隔离
            # 的旧文件恢复（目标仍不存在/仍是空文件时），不能因为建任务失败把旧包弄丢。
            for _task in created:
                try:
                    await self.aria2.remove(str(_task.gid or ""))
                except Exception:
                    pass
            for _original, _backup in reversed(quarantined):
                try:
                    _restore_quarantined_target(_original, _backup)
                except Exception as exc:
                    config.logger.warning("回滚恢复旧下载文件失败 %s: %s", _original, exc)
            raise
        return created

    def _recover_unfinished_install_tasks(self) -> int:
        """恢复旧版本留下的“已下载完成但安装失败”任务。

        v0.26.1 及更早版本在安装收尾异常时会把 ``post_processed=True``，
        但并没有真正完成安装；升级后这些任务会永远不再调度。
        """
        installed_games = {
            str(record.game_id or "").strip()
            for record in list(self.store.installed_games)
            if str(record.game_id or "").strip()
        }
        recovered = 0
        for task in list(self.store.tasks):
            if str(task.status or "") != "complete" or not bool(task.post_processed):
                continue
            if str(task.install_status or "pending") not in {"failed", "pending"}:
                continue
            game_id = str(task.game_id or "").strip()
            installed_path = str(task.installed_path or "").strip()
            if game_id and game_id in installed_games:
                continue
            if installed_path and os.path.isdir(installed_path):
                continue
            task.post_processed = False
            task.install_status = "pending"
            task.install_message = "检测到上次安装未完成，已重新排队"
            task.updated_at = _now_wall_ts()
            recovered += 1
        if recovered:
            config.logger.info("恢复 %s 个未完成安装任务", recovered)
        return recovered

    def _install_group_members(self, task: TianyiTaskRecord) -> List[TianyiTaskRecord]:
        """同一安装计划（分卷/多包）的全部任务；无分组时只有自己。"""
        group_id = str(getattr(task, "group_id", "") or "").strip()
        if not group_id:
            return [task]
        members = [
            item
            for item in list(self.store.tasks)
            if str(getattr(item, "group_id", "") or "").strip() == group_id
            and str(item.status or "") != "removed"
        ]
        if not members:
            return [task]
        members.sort(key=lambda item: (int(item.created_at or 0), str(item.task_id or "")))
        return members

    @staticmethod
    def _group_install_lead(members: Sequence[TianyiTaskRecord]) -> TianyiTaskRecord:
        """安装收尾的 lead：优先主卷/入口文件（非 bundled 成员）。

        分卷任务的排序是 created_at+task_id，同秒创建且非主卷 task_id 更小时，
        members[0] 会是非主卷；若直接拿它当 lead，收尾会把它的 ``bundled``
        状态覆盖成 ``installed``（展示语义错误），也可能让 Steam 注册用错文件。
        """
        candidates = list(members or [])
        for member in candidates:
            if str(member.install_status or "") != "bundled":
                return member
        return candidates[0]

    @staticmethod
    def _post_process_group_key(task: TianyiTaskRecord) -> str:
        return str(task.group_id or task.task_id or "").strip()

    def _post_process_backoff_active(self, task: TianyiTaskRecord) -> bool:
        key = self._post_process_group_key(task)
        state = self._post_process_failures.get(key)
        if not state:
            return False
        return float(state.get("next_retry_at", 0) or 0) > time.time()

    def _record_post_process_failure(self, task: TianyiTaskRecord, exc: Exception) -> int:
        """记录一次安装收尾失败并返回累计失败次数（用于判定是否放弃自动重试）。"""
        key = self._post_process_group_key(task)
        state = self._post_process_failures.get(key) or {"count": 0}
        count = int(state.get("count", 0) or 0) + 1
        delay = min(300.0, 8.0 * (2 ** min(count, 5)))
        self._post_process_failures[key] = {
            "count": count,
            "last_error": str(exc)[:300],
            "next_retry_at": time.time() + delay,
        }
        config.logger.warning("Post-process backoff group=%s count=%s next=%ss: %s", key, count, int(delay), exc)
        return count

    def _clear_post_process_failure(self, task: TianyiTaskRecord) -> None:
        self._post_process_failures.pop(self._post_process_group_key(task), None)

    def _give_up_post_process(self, task: TianyiTaskRecord, exc: Exception, *, attempt: int) -> None:
        """自动重试次数用尽：标记终态失败并停止调度，避免永久重试。

        安装根不可用/磁盘写满这类问题可能长期存在，后台每 5 分钟重试一次既刷日志
        又永远不结束；到上限后转成用户可见的失败，修复环境后点击“重试”即可重新开始。
        """
        key = self._post_process_group_key(task)
        self._post_process_failures.pop(key, None)
        reason = _redact_text(str(exc or "未知错误")).strip()[:300] or "未知错误"
        for member in self._install_group_members(task):
            if bool(member.post_processed) and str(member.install_status or "") == "installed":
                continue
            member.post_processed = True
            member.install_status = "gave_up"
            member.install_message = (
                f"安装收尾连续失败 {int(attempt)} 次，已停止自动重试：{reason}；"
                "请检查安装目录/磁盘空间后点击重试"
            )
            member.updated_at = _now_wall_ts()
        config.logger.error(
            "Post-process gave up after %s attempts group=%s: %s", int(attempt), key, reason
        )

    def _maybe_schedule_group_post_process(self, task: TianyiTaskRecord) -> None:
        """组内全部文件都下完了才调度安装，避免分卷包缺文件就开始解压。"""
        members = self._install_group_members(task)
        if not members:
            return
        if all(bool(member.post_processed) for member in members):
            return
        if self._post_process_backoff_active(task):
            return

        failed = [
            member for member in members if str(member.status or "") == "error"
        ]
        if failed:
            # 组里有分卷下载失败：不安装，但给已完成的分卷一个可读提示。
            # 用户移除失败任务后，组里剩下的 complete 分卷会被重新调度安装。
            for member in members:
                if (
                    str(member.status or "") == "complete"
                    and not member.post_processed
                    and not str(member.install_message or "").strip()
                ):
                    member.install_message = "同一安装计划中有分卷下载失败，移除失败任务后可继续安装"
            return

        if any(str(member.status or "") != "complete" for member in members):
            return

        lead = members[0]
        self._schedule_post_process_task(lead.task_id)

    def _schedule_post_process_task(self, task_id: str) -> None:
        """将下载后安装流程调度为后台任务，避免阻塞面板刷新。"""
        target = str(task_id or "").strip()
        if not target:
            return
        current = self._post_process_jobs.get(target)
        if current is not None and not current.done():
            return
        job = asyncio.create_task(
            self._run_post_process_task(target),
            name=f"freedeckcy_post_process_{target[:8]}",
        )
        self._post_process_jobs[target] = job

        def _cleanup(done_job: asyncio.Task, key: str = target) -> None:
            if self._post_process_jobs.get(key) is done_job:
                self._post_process_jobs.pop(key, None)

        job.add_done_callback(_cleanup)

    async def _run_post_process_task(self, task_id: str) -> None:
        """执行后台安装流程并在结束后持久化状态。"""
        task = self._find_task(task_id)
        if task is None:
            return
        if task.post_processed and all(
            member.post_processed for member in self._install_group_members(task)
        ):
            return
        try:
            await self._post_process_completed_task(task)
            self._clear_post_process_failure(task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.exception("Post-process failed for task %s: %s", task_id, exc)
            attempts = self._record_post_process_failure(task, exc)
            if attempts >= POST_PROCESS_MAX_ATTEMPTS:
                self._give_up_post_process(task, exc, attempt=attempts)
                # 自动重试已放弃：尽量回收网盘临时转存文件（失败不影响终态标记）。
                try:
                    members = self._install_group_members(task)
                    await self._cleanup_baidu_transfer_files(members)
                    await self._cleanup_quark_transfer_files(members)
                except Exception as cleanup_exc:  # noqa: BLE001 - best effort
                    config.logger.warning(
                        "失败收尾清理转存文件异常 task=%s: %s", task_id, cleanup_exc
                    )
            else:
                task.install_status = "failed"
                task.install_message = (
                    f"安装流程异常: {_redact_text(str(exc))[:300]}；"
                    f"将在后台自动重试（第 {attempts}/{POST_PROCESS_MAX_ATTEMPTS} 次）"
                )
                task.updated_at = _now_wall_ts()
        finally:
            try:
                await asyncio.to_thread(self.store.save)
            except Exception as exc:
                # 后台任务里的状态写入失败不能冒泡成未处理异常，否则整个“后台自动重试”
                # 机制会静默失效；下一次刷新/维护会把状态重新落盘。
                config.logger.warning("Post-process state save failed: %s", exc)

    @staticmethod
    def _preflight_probe_path(target: str) -> str:
        """返回 target 自身或最近的存在祖先，用于可写性与空间探测。"""
        probe = str(target or "").strip()
        while probe and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if not parent or parent == probe:
                return ""
            probe = parent
        return probe if probe and os.path.exists(probe) else ""

    async def preflight_install(self) -> Dict[str, Any]:
        """下载/安装前环境自检：目录可写性与剩余空间（不创建目录）。"""
        checks: List[Dict[str, Any]] = []
        settings = self.store.settings
        targets = {
            "download_dir": str(settings.download_dir or os.path.expanduser("~/Downloads")),
            "install_dir": str(settings.install_dir or os.path.expanduser("~/Games/freedeckCY")),
        }
        resolved: Dict[str, str] = {}
        for key, path in targets.items():
            target = os.path.realpath(os.path.expanduser(path))
            resolved[key] = target
            path_exists = os.path.exists(target)
            exists = os.path.isdir(target)
            probe = target if exists else self._preflight_probe_path(target)
            if path_exists and not exists:
                writable = False
                message = "路径不是目录"
            else:
                writable = bool(probe and os.path.isdir(probe) and os.access(probe, os.W_OK))
                message = ""
                if not writable:
                    message = "目录不可写" if exists else ("上级目录不存在" if not probe else "上级目录不可写")
                elif not exists:
                    message = "目录不存在，安装时会自动创建"
            checks.append({
                "id": key,
                "ok": writable,
                "path": target,
                "exists": exists,
                "message": message,
            })

        for key, check_id in (("download_dir", "disk_free"), ("install_dir", "disk_free_install")):
            target = resolved[key]
            probe = target if os.path.isdir(target) else self._preflight_probe_path(target)
            if not probe:
                checks.append({"id": check_id, "ok": False, "path": target, "free_bytes": 0, "message": "无法定位可用的上级目录"})
                continue
            try:
                free = int(shutil.disk_usage(probe).free)
            except Exception as exc:
                checks.append({"id": check_id, "ok": False, "path": probe, "free_bytes": 0, "message": f"无法读取磁盘空间：{exc}"})
                continue
            ok = free >= PREFLIGHT_MIN_FREE_BYTES
            checks.append({
                "id": check_id,
                "ok": ok,
                "path": probe,
                "free_bytes": free,
                "message": "" if ok else f"剩余空间不足 {PREFLIGHT_MIN_FREE_BYTES // (1024 * 1024)}MB",
            })
        return {
            "ok": all(item.get("ok") for item in checks),
            "checks": checks,
            "min_free_bytes": PREFLIGHT_MIN_FREE_BYTES,
        }
