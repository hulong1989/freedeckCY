"""库偏好域：收藏/隐藏/最近游玩/我的游戏。

从 tianyi_service.TianyiService 拆出的库偏好域（P0 渐进拆分，阶段 4C-2）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List

import config
from emulator_manager import available_platforms
from library_prefs import (
    get_library_prefs as _library_get_prefs,
    mark_game_played as _library_mark_played,
    set_game_favorite as _library_set_favorite,
    set_game_hidden as _library_set_hidden,
)
from service_common import _safe_int

LIBRARY_RECENT_LIMIT = 60

class LibraryFlowMixin:
    """库偏好编排；由 TianyiService 继承。"""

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
