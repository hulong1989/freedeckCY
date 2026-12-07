"""本地导入域：扫描本地游戏、导入为已安装记录、创建 Steam 快捷方式。

从 tianyi_service.TianyiService 拆出的本地导入域（P0 渐进拆分，阶段 4D）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from typing import Any, Dict, List, Mapping, Optional

import config
import local_import
from emulator_manager import create_launch_wrapper, emulator_status, ensure_emulator
from service_common import _now_wall_ts, _safe_int
from steam_shortcuts import add_or_update_tianyi_shortcut, list_tianyi_shortcuts_sync
from tianyi_store import TianyiInstalledGame

class LocalImportFlowMixin:
    """本地导入编排；由 TianyiService 继承。"""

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
            item = LocalImportFlowMixin._normalize_local_import_item(raw)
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
