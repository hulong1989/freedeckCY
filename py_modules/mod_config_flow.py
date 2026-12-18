"""Mods 域：游戏 Mod / 加载器配置文件编辑（发现 / 读取 / 保存 / 备份恢复）。

从 tianyi_service.py 拆出的 mixin；不反向 import tianyi_service。核心逻辑在
``mod_config.py``（纯 stdlib），本层只负责：

- 先用 ``_require_installed_game_record`` 校验游戏已安装并拿到真实 ``game_root``；
- 用现有 ``_mods_root()`` 定位 ``<mods_root>/<game_id>/config_backups``；
- 把核心调用放进线程（``asyncio.to_thread``），统一可读的 ``ValueError``；
- 把返回值收敛成 callable 需要的 JSON-safe ``{...}`` 形状。
"""

from __future__ import annotations

import asyncio
import importlib
from typing import Any, Dict, List, Mapping


class ModConfigFlowMixin:
    """Mods 域：Mod / 加载器配置文件编辑。"""

    @staticmethod
    def _mod_config_module() -> Any:
        """延迟导入 Mod 配置编辑器核心模块，导入失败转成可读 ValueError。"""
        try:
            return importlib.import_module("mod_config")
        except Exception as exc:
            raise ValueError("Mod 配置编辑器核心模块不可用") from exc

    async def _call_mod_config(
        self, action: str, func_name: str, *args: Any, **kwargs: Any
    ) -> Dict[str, Any]:
        """在线程中调用 ``mod_config`` 核心函数并统一异常语义。"""
        module = self._mod_config_module()
        func = getattr(module, func_name, None)
        if not callable(func):
            raise ValueError(f"Mod 配置编辑器接口不可用：{func_name}")
        try:
            value = await asyncio.to_thread(func, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except ValueError as exc:
            raise ValueError(str(exc) or f"{action}失败") from exc
        except Exception as exc:
            raise ValueError(f"{action}失败：{exc}") from exc
        return dict(value) if isinstance(value, Mapping) else {"value": value}

    @staticmethod
    def _mod_config_list(value: Any) -> List[Dict[str, Any]]:
        """把核心返回的 list[dict] 归一化为 JSON-safe 的 list[dict]。"""
        if not isinstance(value, (list, tuple)):
            return []
        return [dict(item) for item in value if isinstance(item, Mapping)]

    async def list_game_mod_configs(self, game_id: str = "") -> Dict[str, Any]:
        """发现指定已安装游戏内已知位置的 Mod / 加载器配置文件。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        mods_root = self._mods_root()
        result = await self._call_mod_config(
            "发现 Mod 配置",
            "discover_configs",
            game_root,
            mods_root,
            target,
        )
        items = self._mod_config_list(result.get("items"))
        raw_warnings = result.get("warnings")
        if isinstance(raw_warnings, str):
            warnings = [raw_warnings] if raw_warnings.strip() else []
        elif isinstance(raw_warnings, (list, tuple)):
            warnings = [str(item) for item in raw_warnings if str(item).strip()]
        else:
            warnings = []
        message = (
            f"发现 {len(items)} 个可编辑配置"
            if items
            else "未发现可编辑的 Mod 配置"
        )
        return {
            "game_id": target,
            "game_root": game_root,
            "items": items,
            "warnings": warnings,
            "message": message,
        }

    async def read_game_mod_config(
        self, game_id: str = "", config_id: str = ""
    ) -> Dict[str, Any]:
        """按 config_id 读取配置文本与备份列表（只读）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        mods_root = self._mods_root()
        result = await self._call_mod_config(
            "读取 Mod 配置",
            "read_config",
            game_root,
            mods_root,
            target,
            config_id,
        )
        raw_item = result.get("item")
        item = dict(raw_item) if isinstance(raw_item, Mapping) else {}
        text = result.get("text")
        config = dict(item)
        config["text"] = text if isinstance(text, str) else ""
        backups = self._mod_config_list(result.get("backups"))
        name = str(item.get("name") or "").strip() or "配置"
        return {
            "config": config,
            "backups": backups,
            "message": f"已读取配置「{name}」",
        }

    async def save_game_mod_config(
        self, game_id: str = "", config_id: str = "", text: str = ""
    ) -> Dict[str, Any]:
        """校验并原子保存配置；保存前自动备份原内容。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        mods_root = self._mods_root()
        result = await self._call_mod_config(
            "保存 Mod 配置",
            "save_config",
            game_root,
            mods_root,
            target,
            config_id,
            text,
        )
        raw_config = result.get("config")
        config = dict(raw_config) if isinstance(raw_config, Mapping) else {}
        return {
            "config": config,
            "backup_id": str(result.get("backup_id") or ""),
            "backup_created": bool(result.get("backup_created")),
            "message": str(result.get("message") or ""),
        }

    async def restore_game_mod_config_backup(
        self, game_id: str = "", config_id: str = "", backup_id: str = ""
    ) -> Dict[str, Any]:
        """把指定备份（空 = 最新）写回配置；写回前会先备份当前内容。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        mods_root = self._mods_root()
        result = await self._call_mod_config(
            "恢复 Mod 配置备份",
            "restore_backup",
            game_root,
            mods_root,
            target,
            config_id,
            backup_id,
        )
        raw_config = result.get("config")
        config = dict(raw_config) if isinstance(raw_config, Mapping) else {}
        return {
            "config": config,
            "restored_from": str(result.get("restored_from") or ""),
            "backup_created": bool(result.get("backup_created")),
            "message": str(result.get("message") or ""),
        }
