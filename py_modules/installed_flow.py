"""已安装游戏域：记录视图/启动/校验/修复/重装/扫描/打开目录。

从 tianyi_service.TianyiService 拆出的已安装域（P0 渐进拆分，阶段 4B）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from emulator_manager import (
    create_launch_wrapper,
    emulator_name_for_platform,
    ensure_emulator,
    find_rom_file,
    flatpak_installed,
)
from service_common import (
    _describe_exception,
    _dir_size_bytes,
    _format_playtime_seconds,
    _format_size_bytes,
    _is_within_dir,
    _launch_external,
    _now_wall_ts,
    _redact_text,
    _safe_int,
)
from steam_shortcuts import (
    add_or_update_tianyi_shortcut,
    list_all_shortcuts_sync,
    resolve_tianyi_shortcut_sync,
)
from tianyi_store import TianyiInstalledGame, catalog_entry_signature


def _catalog_entry_for_game_id(catalog: Any, game_id: str) -> Any:
    """按 game_id 取目录条目；目录未加载/条目不存在时返回 None。"""
    target = str(game_id or "").strip()
    if not target or catalog is None:
        return None
    lookup = getattr(catalog, "get_by_game_id", None)
    if callable(lookup):
        try:
            entry = lookup(target)
        except Exception:
            entry = None
        if entry is not None:
            return entry
    # 兼容只带 entries 列表的测试桩 / 简化目录对象。
    try:
        for item in list(getattr(catalog, "entries", []) or []):
            if str(getattr(item, "game_id", "") or "").strip() == target:
                return item
    except Exception:
        pass
    return None


def _invalidate_installed_cache(service: Any) -> None:
    """尽力失效面板缓存；测试桩没有实现时静默跳过。"""
    invalidate = getattr(service, "_invalidate_panel_cache", None)
    if not callable(invalidate):
        return
    try:
        invalidate(installed=True)
    except Exception:
        pass


AUTO_UPDATE_CHECK_INITIAL_DELAY_SECONDS = 45.0
AUTO_UPDATE_CHECK_INTERVAL_SECONDS = 6 * 3600.0


def _auto_check_updates_enabled(service: Any) -> bool:
    """实时读取最新设置，供后台循环与维护 tick 共用。"""
    settings = getattr(getattr(service, "store", None), "settings", None)
    return bool(getattr(settings, "auto_check_updates", True))


def _stop_installed_update_check(service: Any) -> None:
    """停止后台更新检查任务（幂等）。"""
    task = getattr(service, "_installed_update_check_task", None)
    try:
        setattr(service, "_installed_update_check_task", None)
    except Exception:
        pass
    if task is not None and not task.done():
        task.cancel()


def _schedule_installed_update_check(service: Any) -> None:
    """按当前设置启动后台更新检查；已运行或关闭时保持幂等。"""
    if not _auto_check_updates_enabled(service):
        return
    existing = getattr(service, "_installed_update_check_task", None)
    if existing is not None and not existing.done():
        return

    async def _run() -> None:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(AUTO_UPDATE_CHECK_INITIAL_DELAY_SECONDS)
            while True:
                # 每轮重新读取最新设置：运行中关闭开关后无需重启即可停止检查。
                if not _auto_check_updates_enabled(service):
                    config.logger.info("auto installed update check disabled; loop stopped")
                    break
                try:
                    data = await service.check_installed_updates()
                    service._installed_updates_notice = {
                        "count": len(data.get("updates") or []),
                        "checked": int(data.get("checked", 0) or 0),
                        "updated_at": _now_wall_ts(),
                        "message": str(data.get("message", "") or ""),
                    }
                    service._invalidate_panel_cache()
                    config.logger.info(
                        "auto installed update check: checked=%s updates=%s",
                        data.get("checked"),
                        len(data.get("updates") or []),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    config.logger.warning("auto installed update check failed: %s", exc)
                await asyncio.sleep(AUTO_UPDATE_CHECK_INTERVAL_SECONDS)
        finally:
            if getattr(service, "_installed_update_check_task", None) is current:
                try:
                    setattr(service, "_installed_update_check_task", None)
                except Exception:
                    pass

    try:
        setattr(service, "_installed_update_check_task", asyncio.create_task(_run()))
    except RuntimeError:
        # 没有运行中的事件循环时（例如同步测试）不创建任务，由下次 tick 再启动。
        pass


class InstalledFlowMixin:
    """已安装游戏编排；由 TianyiService 继承。"""

    def _sync_installed_update_check(self) -> None:
        """按最新 auto_check_updates 设置启停后台检查。

        仅服务初始化后（``_auto_update_check_managed=True``）生效；维护 tick 与
        ``update_settings`` 都会调用，因此运行中切换开关无需重启插件。
        """
        if not bool(getattr(self, "_auto_update_check_managed", False)):
            return
        if _auto_check_updates_enabled(self):
            _schedule_installed_update_check(self)
        else:
            _stop_installed_update_check(self)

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

    def _installed_record_to_view(self, record: TianyiInstalledGame) -> Dict[str, Any]:
        """转换已安装游戏展示结构。"""
        size_bytes = max(0, int(record.size_bytes or 0))
        playtime = self._snapshot_record_playtime(record)
        playtime_seconds = max(0, _safe_int(playtime.get("seconds"), 0))
        # 更新标记只做只读计算：不写 state.json，由 check_installed_updates 负责基线落盘。
        catalog_entry = _catalog_entry_for_game_id(getattr(self, "catalog", None), record.game_id)
        catalog_signature = catalog_entry_signature(catalog_entry)
        record_signature = str(getattr(record, "catalog_signature", "") or "")
        update_available = bool(
            record_signature and catalog_signature and record_signature != catalog_signature
        )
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
            "catalog_title": str(getattr(catalog_entry, "title", "") or "") if catalog_entry is not None else "",
            "latest_size_bytes": max(0, _safe_int(getattr(catalog_entry, "size_bytes", 0), 0)),
            "update_available": update_available,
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

    def _schedule_installed_update_check(self) -> None:
        """Start the periodic installed-game update check when enabled."""
        _schedule_installed_update_check(self)

    async def check_installed_updates(self) -> Dict[str, Any]:
        """检查已安装游戏在目录中是否有更新（只比对本地目录指纹，不联网）。

        - 旧记录（catalog_signature 为空）首次检查只建立基线，不报更新；
        - 目录指纹与记录不一致时返回可更新项（has_update=True）；
        - 基线写入 state.json；更新项本身不改写，直到重新安装/更新成功后再刷新。
        """
        records = list(self.store.installed_games or [])
        catalog = getattr(self, "catalog", None)
        updates: List[Dict[str, Any]] = []
        baselined = 0
        for record in records:
            catalog_entry = _catalog_entry_for_game_id(catalog, record.game_id)
            current_signature = catalog_entry_signature(catalog_entry)
            if not current_signature:
                # 目录里没有该条目：无法判断更新，保持原样（目录恢复后再基线）。
                continue
            stored_signature = str(getattr(record, "catalog_signature", "") or "")
            if not stored_signature:
                record.catalog_signature = current_signature
                baselined += 1
                continue
            if stored_signature == current_signature:
                continue
            updates.append(
                {
                    "game_id": str(record.game_id or ""),
                    "title": str(record.game_title or ""),
                    "catalog_title": str(getattr(catalog_entry, "title", "") or ""),
                    "platform": str(
                        getattr(catalog_entry, "platform", "") or getattr(record, "platform", "") or "pc"
                    ),
                    "size_bytes": max(0, _safe_int(getattr(record, "size_bytes", 0), 0)),
                    "latest_size_bytes": max(0, _safe_int(getattr(catalog_entry, "size_bytes", 0), 0)),
                    "has_update": True,
                }
            )
        if baselined:
            await asyncio.to_thread(self.store.save)
            _invalidate_installed_cache(self)
        if updates and baselined:
            message = f"发现 {len(updates)} 个已安装游戏可更新（{baselined} 个已建立更新基线）"
        elif updates:
            message = f"发现 {len(updates)} 个已安装游戏可更新"
        elif baselined:
            message = f"已为 {baselined} 个已安装游戏建立更新基线"
        elif records:
            message = "已安装游戏均为最新版本"
        else:
            message = "还没有已安装游戏，无法检查更新"
        self._installed_updates_notice = {
            "count": len(updates),
            "checked": len(records),
            "updated_at": _now_wall_ts(),
            "message": message,
        }
        return {
            "checked": len(records),
            "updates": updates,
            "baselined": baselined,
            "message": message,
        }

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
        display_title = self._derive_display_title_for_steam(str(record.game_title or getattr(entry, "title", "") or "FreedeckCY Game"))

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

    async def update_installed_game(self, game_id: str) -> Dict[str, Any]:
        """更新已安装游戏：重新走下载/安装链路，成功后刷新目录指纹。

        只有 ``reinstall_installed_game`` 成功创建（或复用）了安装任务后，才把
        记录的 catalog_signature 更新为当前目录指纹；任务创建失败/抛错时记录不变，
        ``has_update`` 仍为 True，方便前端继续提示更新。
        """
        target_game_id = str(game_id or "").strip()
        record = self._find_installed_record(game_id=target_game_id)
        if record is None:
            raise ValueError("未找到已安装游戏记录")
        record_game_id = str(getattr(record, "game_id", "") or target_game_id)
        catalog_entry = _catalog_entry_for_game_id(getattr(self, "catalog", None), record_game_id)
        current_signature = catalog_entry_signature(catalog_entry)
        previous_signature = str(getattr(record, "catalog_signature", "") or "")
        had_update = bool(
            previous_signature and current_signature and previous_signature != current_signature
        )

        result = await self.reinstall_installed_game(target_game_id)
        tasks = result.get("tasks") if isinstance(result, dict) else []
        task_list = list(tasks) if isinstance(tasks, list) else []
        reused = bool(result.get("reused")) if isinstance(result, dict) else False
        started = bool(task_list) or reused

        if started and current_signature:
            record.catalog_signature = current_signature
            await asyncio.to_thread(self.store.save)
            _invalidate_installed_cache(self)

        title = str(getattr(record, "game_title", "") or getattr(catalog_entry, "title", "") or "")
        display_title = title or record_game_id
        if started:
            message = f"已开始更新「{display_title}」" if had_update else f"已开始重新安装「{display_title}」"
        else:
            message = f"「{display_title}」没有创建更新任务，请稍后重试"
        payload: Dict[str, Any] = dict(result) if isinstance(result, dict) else {}
        payload.update(
            {
                "game_id": record_game_id,
                "title": title,
                "catalog_title": str(getattr(catalog_entry, "title", "") or ""),
                "platform": str(
                    getattr(catalog_entry, "platform", "") or getattr(record, "platform", "") or "pc"
                ),
                "size_bytes": max(0, _safe_int(getattr(record, "size_bytes", 0), 0)),
                "latest_size_bytes": max(0, _safe_int(getattr(catalog_entry, "size_bytes", 0), 0)),
                "has_update": not started,
                "update_available": not started,
                "had_update": had_update,
                "catalog_signature": current_signature or previous_signature,
                "message": message,
            }
        )
        return payload

    @staticmethod
    def _normalize_scan_title(value: str) -> str:
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())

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
                catalog_signature=catalog_entry_signature(match),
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
