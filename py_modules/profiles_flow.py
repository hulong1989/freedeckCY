"""共享配置/游戏 Profile 域：CRUD、应用、共享与评分。

从 tianyi_service.TianyiService 拆出的 profiles 域（P0 渐进拆分，阶段 4E）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import config
import community_client
import game_profiles
import profile_share_client
from community_flow import COMMUNITY_BANNED_MESSAGE
from emulator_manager import create_launch_wrapper, emulator_name_for_platform, ensure_emulator
from service_common import _is_within_dir, _now_wall_ts, _safe_int
from steam_shortcuts import list_tianyi_shortcuts_sync, update_tianyi_shortcut_launch

class ProfilesFlowMixin:
    """游戏 Profile 编排；由 TianyiService 继承。"""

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
            "rating_avg": cls._shared_rating_average(item.get("rating_avg")),
            "rating_count": max(0, _safe_int(item.get("rating_count"), 0)),
            "my_rating": max(0, min(5, _safe_int(item.get("my_rating"), 0))),
            "compat_tags": cls._shared_profile_tags(item.get("compat_tags")),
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
