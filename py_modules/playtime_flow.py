"""游玩时长域：会话/动作/库页统计。

从 tianyi_service.TianyiService 拆出的游玩时长域（P0 渐进拆分，阶段 4C-1）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Dict, List, Mapping, Optional

import config
import playtime_stats
from service_common import _format_playtime_seconds, _now_wall_ts, _safe_int
from steam_shortcuts import list_tianyi_shortcuts_sync, resolve_tianyi_shortcut_sync
from tianyi_store import TianyiInstalledGame

PLAYTIME_SESSION_MAX_SECONDS = 12 * 3600

PLAYTIME_STALE_SESSION_SECONDS = 3 * 24 * 3600

class PlaytimeFlowMixin:
    """游玩时长编排；由 TianyiService 继承。"""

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
