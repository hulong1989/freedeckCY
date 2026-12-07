"""云存档上传域：状态机、自动上传、打包与上传任务。

从 tianyi_service.TianyiService 拆出的云存档域（P0 渐进拆分，阶段 2B-1）。
不反向导入 tianyi_service；跨文件协作（cloud_path_flow）一律 self.xxx()。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from cloud_path_flow import CLOUD_SAVE_DATE_FORMAT
from emulator_manager import create_launch_wrapper, ensure_emulator
from seven_zip_manager import SevenZipError
from service_common import _now_wall_ts, _safe_int
from tianyi_client import TianyiApiError, upload_archive_to_cloud

# 云存档上传任务阶段白名单。
CLOUD_SAVE_TASK_STAGES = {
    "idle",
    "scanning",
    "packaging",
    "uploading",
    "completed",
    "failed",
}
# 云存档上传目录前缀。
CLOUD_SAVE_UPLOAD_ROOT = "freedeckCYCloudSaves"


class CloudSaveFlowMixin:
    """云存档上传编排；由 TianyiService 继承。"""

    def _new_cloud_save_state(self) -> Dict[str, Any]:
        """构建云存档任务默认状态。"""
        return {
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
            "last_result": dict(self.store.cloud_save_last_result or {}),
        }

    def _copy_cloud_save_result(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """复制单游戏上传结果并规范字段。"""
        result = dict(item or {})
        result["game_id"] = str(result.get("game_id", "") or "")
        result["game_title"] = str(result.get("game_title", "") or "")
        result["game_key"] = str(result.get("game_key", "") or "")
        result["status"] = str(result.get("status", "") or "")
        result["reason"] = str(result.get("reason", "") or "")
        result["cloud_path"] = str(result.get("cloud_path", "") or "")
        source_paths = result.get("source_paths", [])
        if isinstance(source_paths, list):
            result["source_paths"] = [str(path or "") for path in source_paths if str(path or "").strip()]
        else:
            result["source_paths"] = []
        diagnostics = result.get("diagnostics", {})
        result["diagnostics"] = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        return result

    def _cloud_save_state_snapshot_locked(self) -> Dict[str, Any]:
        """在已持锁场景下复制云存档状态。"""
        state = dict(self._cloud_save_state or {})
        results = state.get("results", [])
        if isinstance(results, list):
            state["results"] = [self._copy_cloud_save_result(item) for item in results if isinstance(item, dict)]
        else:
            state["results"] = []
        diagnostics = state.get("diagnostics", {})
        state["diagnostics"] = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        last_result = state.get("last_result", {})
        state["last_result"] = dict(last_result) if isinstance(last_result, dict) else {}
        return state

    async def _set_cloud_save_state(self, **patch: Any) -> Dict[str, Any]:
        """更新云存档状态并返回快照。"""
        async with self._cloud_save_lock:
            state = self._cloud_save_state
            for key, value in patch.items():
                if key == "stage":
                    stage = str(value or "idle")
                    if stage not in CLOUD_SAVE_TASK_STAGES:
                        stage = "idle"
                    state["stage"] = stage
                    continue
                if key == "running":
                    state["running"] = bool(value)
                    continue
                if key == "progress":
                    try:
                        progress = float(value)
                    except Exception:
                        progress = 0.0
                    progress = max(0.0, min(100.0, progress))
                    state["progress"] = round(progress, 2)
                    continue
                if key in {"total_games", "processed_games", "uploaded", "skipped", "failed"}:
                    state[key] = max(0, _safe_int(value, 0))
                    continue
                if key in {"message", "reason", "current_game"}:
                    state[key] = str(value or "")
                    continue
                if key == "results":
                    rows = value if isinstance(value, list) else []
                    state["results"] = [self._copy_cloud_save_result(item) for item in rows if isinstance(item, dict)]
                    continue
                if key == "diagnostics":
                    state["diagnostics"] = dict(value) if isinstance(value, dict) else {}
                    continue
                if key == "last_result":
                    state["last_result"] = dict(value) if isinstance(value, dict) else {}
                    continue
                state[key] = value

            state["updated_at"] = _now_wall_ts()
            return self._cloud_save_state_snapshot_locked()

    async def _get_cloud_save_state_snapshot(self) -> Dict[str, Any]:
        """获取云存档状态快照。"""
        async with self._cloud_save_lock:
            return self._cloud_save_state_snapshot_locked()

    async def _cancel_cloud_save_task(self) -> None:
        """取消当前云存档任务（如有）。"""
        target: Optional[asyncio.Task] = None
        async with self._cloud_save_lock:
            if self._cloud_save_task and not self._cloud_save_task.done():
                target = self._cloud_save_task
            self._cloud_save_task = None

        if target is not None:
            target.cancel()
            try:
                await target
            except BaseException:
                pass

    async def get_cloud_save_upload_status(self) -> Dict[str, Any]:
        """返回云存档上传任务状态。"""
        return {"state": await self._get_cloud_save_state_snapshot()}

    async def start_cloud_save_upload(self, *, game_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """启动云存档上传任务；可只上传指定游戏。"""
        login_ok, account, _message = await self.check_login_state()
        if not login_ok:
            raise TianyiApiError("未登录，请先登录天翼云账号")

        cookie = str(self.store.login.cookie or "").strip()
        if not cookie:
            raise TianyiApiError("缺少有效登录态，请重新登录")

        async with self._cloud_save_lock:
            task = self._cloud_save_task
            if task is not None and task.done():
                self._cloud_save_task = None
                task = None

            if task is not None:
                return {
                    "accepted": False,
                    "message": "已有云存档上传任务正在运行",
                    "state": self._cloud_save_state_snapshot_locked(),
                }

            self._cloud_save_state = self._new_cloud_save_state()
            self._cloud_save_state.update(
                {
                    "stage": "scanning",
                    "message": "正在准备云存档上传任务",
                    "reason": "",
                    "running": True,
                    "progress": 0.0,
                    "current_game": "",
                    "diagnostics": {"user_account": account},
                    "updated_at": _now_wall_ts(),
                }
            )
            self._cloud_save_task = asyncio.create_task(
                self._run_cloud_save_upload_task(
                    cookie=cookie,
                    user_account=account,
                    game_ids=list(game_ids or []),
                ),
                name="freedeckcy-cloud-save-upload",
            )
            snapshot = self._cloud_save_state_snapshot_locked()

        return {
            "accepted": True,
            "message": "云存档上传任务已启动",
            "state": snapshot,
        }

    def _maybe_schedule_launcher_repair(self) -> None:
        """升级后自动修复已有 3DS 快捷方式（AppImage → Flatpak）。"""
        if self._launcher_repair_done:
            return
        if self._launcher_repair_task is not None and not self._launcher_repair_task.done():
            return
        records = [
            record
            for record in list(self.store.installed_games or [])
            if str(record.platform or "pc") == "3ds" and str(record.rom_path or "").strip()
        ]
        if not records:
            self._launcher_repair_done = True
            return
        self._launcher_repair_task = asyncio.create_task(
            self._repair_emulator_launchers(records),
            name="freedeckcy-repair-3ds-launchers",
        )

    async def _repair_emulator_launchers(self, records: Sequence[Any]) -> None:
        changed = False
        for record in records:
            try:
                command = await ensure_emulator("3ds", self.plugin_dir, allow_download=True)
                wrapper_path = str(record.launcher_path or "").strip()
                if not wrapper_path:
                    wrapper_path = os.path.join(str(record.install_path or ""), "launch-freedeckcy.sh")
                if not wrapper_path:
                    continue
                try:
                    if "org.azahar_emu.Azahar" in Path(wrapper_path).read_text(encoding="utf-8"):
                        continue
                except Exception:
                    pass
                profile_overrides = await self._profile_install_overrides(str(record.game_id or ""))
                await asyncio.to_thread(
                    create_launch_wrapper,
                    command=command,
                    rom_path=str(record.rom_path or ""),
                    wrapper_path=wrapper_path,
                    platform_name="3ds",
                    extra_args=profile_overrides.get("emulator_args") or "",
                    env=profile_overrides.get("env") or {},
                )
                record.launcher_path = wrapper_path
                record.updated_at = _now_wall_ts()
                changed = True
                config.logger.info("Repaired 3DS launcher for %s -> %s", record.game_title, command[0])
            except Exception as exc:
                config.logger.warning("Repair 3DS launcher failed game=%s: %s", record.game_id, exc)
        self._launcher_repair_done = True
        if changed:
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(installed=True)

    def _poll_game_watch(self) -> None:
        """后台维护周期里检查游戏进程起停（失败不影响下载/安装）。"""
        try:
            events = self._game_watcher.poll(list(self.store.installed_games or []))
        except Exception as exc:
            config.logger.warning("gamewatch poll failed: %s", exc)
            return
        for event in events:
            if not isinstance(event, dict):
                continue
            if str(event.get("type", "")) == "end":
                record = event.get("record")
                self._maybe_auto_cloud_upload(record)

    def _maybe_auto_cloud_upload(self, record: Any) -> None:
        """游戏退出后按设置自动上传云存档。"""
        if not bool(getattr(self.store.settings, "cloud_save_auto_upload", False)):
            return
        if not str(getattr(self.store.login, "cookie", "") or "").strip():
            return
        if self._cloud_save_task is not None and not self._cloud_save_task.done():
            return
        if self._auto_cloud_upload_task is not None and not self._auto_cloud_upload_task.done():
            return
        now = time.time()
        if now - self._last_auto_cloud_upload_at < 30:
            return
        self._last_auto_cloud_upload_at = now
        title = str(getattr(record, "game_title", "") or getattr(record, "game_id", "") or "game")

        async def _runner() -> None:
            try:
                result = await self.start_cloud_save_upload(
                    game_ids=[str(getattr(record, "game_id", "") or "").strip()]
                )
                config.logger.info(
                    "auto cloud save upload after exit game=%s accepted=%s message=%s",
                    title,
                    bool(result.get("accepted")),
                    str(result.get("message", "")),
                )
            except Exception as exc:
                config.logger.warning("auto cloud save upload failed game=%s: %s", title, exc)

        self._auto_cloud_upload_task = asyncio.create_task(
            _runner(),
            name="freedeckcy-auto-cloud-upload",
        )

    def _cloud_save_fingerprint(self, source_paths: Sequence[str]) -> str:
        """计算存档内容指纹（相对路径 + 大小 + mtime），用于跳过未变化的上传。"""
        digest = hashlib.sha256()
        count = 0
        for raw in list(source_paths or []):
            root = os.path.realpath(os.path.expanduser(str(raw or "").strip()))
            if not root or not os.path.exists(root):
                continue
            if os.path.isfile(root):
                files = [root]
                base = os.path.dirname(root)
            else:
                files = []
                for dirpath, _dirnames, filenames in os.walk(root):
                    for name in filenames:
                        files.append(os.path.join(dirpath, name))
                base = root
            for file_path in sorted(files):
                try:
                    stat = os.stat(file_path)
                except Exception:
                    continue
                rel = os.path.relpath(file_path, base).replace("\\", "/")
                digest.update(f"{rel}|{stat.st_size}|{stat.st_mtime_ns}\n".encode("utf-8"))
                count += 1
                if count >= 5000:
                    break
            if count >= 5000:
                break
        return digest.hexdigest() if count > 0 else ""

    async def _archive_single_game_saves(
        self,
        *,
        candidate: Dict[str, Any],
        timestamp: str,
    ) -> Tuple[str, Dict[str, Any]]:
        """打包单游戏存档并写入 manifest。"""
        game_key = str(candidate.get("game_key", "") or "game")
        game_id = str(candidate.get("game_id", "") or "")
        game_title = str(candidate.get("game_title", "") or "")
        source_paths = [str(path or "") for path in list(candidate.get("source_paths") or []) if str(path or "").strip()]
        playtime_raw = candidate.get("playtime")
        playtime: Dict[str, Any] = playtime_raw if isinstance(playtime_raw, dict) else {}
        if not source_paths:
            raise SevenZipError("缺少可打包的存档目录")

        temp_dir = tempfile.mkdtemp(prefix=f"freedeckcy_cloudsave_{game_key}_")
        archive_name = f"{game_key}_{timestamp}.7z"
        archive_path = os.path.join(temp_dir, archive_name)
        manifest_path = os.path.join(temp_dir, "manifest.json")
        try:
            working_dir = self._compute_common_working_dir(source_paths)

            await asyncio.to_thread(
                self.seven_zip.create_archive,
                archive_path,
                source_paths,
                working_dir,
                excludes=["*.freedeckcy-bak-*"],
            )

            entry_items: List[Dict[str, Any]] = []
            for idx, source_path in enumerate(source_paths, start=1):
                normalized_source = os.path.realpath(os.path.expanduser(str(source_path or "").strip()))
                rel_path = ""
                try:
                    rel_path = os.path.relpath(normalized_source, working_dir).replace("\\", "/")
                except Exception:
                    rel_path = os.path.basename(normalized_source.rstrip("/\\"))
                rel_path = str(rel_path or "").replace("\\", "/").strip("./")
                if not rel_path:
                    rel_path = os.path.basename(normalized_source.rstrip("/\\"))
                entry_name = os.path.basename(normalized_source.rstrip("/\\")).strip() or f"entry_{idx}"
                entry_items.append(
                    {
                        "entry_id": f"entry_{idx}",
                        "name": entry_name,
                        "source_path": normalized_source,
                        "archive_rel_path": rel_path,
                    }
                )

            manifest = {
                "game_id": game_id,
                "game_title": game_title,
                "game_key": game_key,
                "manifest_version": 2,
                "generated_at": _now_wall_ts(),
                "source_paths": list(source_paths),
                "source_strategy": str(candidate.get("source_strategy", "") or ""),
                "install_path": str(candidate.get("install_path", "") or ""),
                "working_dir": working_dir,
                "entries": entry_items,
                "playtime": {
                    "seconds": max(0, _safe_int(playtime.get("seconds"), 0)),
                    "sessions": max(0, _safe_int(playtime.get("sessions"), 0)),
                    "last_played_at": max(0, _safe_int(playtime.get("last_played_at"), 0)),
                    "captured_at": max(0, _safe_int(playtime.get("captured_at"), 0)) or _now_wall_ts(),
                },
            }
            with open(manifest_path, "w", encoding="utf-8") as fp:
                json.dump(manifest, fp, ensure_ascii=False, indent=2)

            await asyncio.to_thread(
                self.seven_zip.create_archive,
                archive_path,
                [manifest_path],
                temp_dir,
            )

            archive_size = 0
            try:
                archive_size = max(0, int(os.path.getsize(archive_path)))
            except Exception:
                archive_size = 0

            return archive_path, {
                "temp_dir": temp_dir,
                "manifest_path": manifest_path,
                "archive_name": archive_name,
                "archive_size_bytes": archive_size,
            }
        except Exception:
            self._cleanup_cloud_save_temp_paths([temp_dir])
            raise

    def _cleanup_cloud_save_temp_paths(self, temp_paths: Sequence[str]) -> None:
        """清理临时文件与目录。"""
        for raw in list(temp_paths or []):
            path = os.path.realpath(os.path.expanduser(str(raw or "").strip()))
            if not path:
                continue
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                elif os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass

    async def _run_cloud_save_upload_task(
        self,
        *,
        cookie: str,
        user_account: str,
        game_ids: Optional[Sequence[str]] = None,
    ) -> None:
        """执行云存档上传任务。"""
        started_at = _now_wall_ts()
        timestamp = time.strftime(CLOUD_SAVE_DATE_FORMAT, time.localtime(started_at))
        candidates: List[Dict[str, Any]] = []
        collect_diagnostics: Dict[str, Any] = {}
        results: List[Dict[str, Any]] = []
        uploaded = 0
        skipped = 0
        failed = 0
        final_stage = "completed"
        final_reason = ""
        final_message = "云存档上传完成"
        exception_text = ""
        cancelled = False

        try:
            candidates, collect_diagnostics = await self._collect_cloud_save_candidates()
            wanted_ids = {str(game_id).strip() for game_id in (game_ids or []) if str(game_id).strip()}
            if wanted_ids:
                candidates = [item for item in candidates if str(item.get("game_id", "")).strip() in wanted_ids]
                collect_diagnostics = {
                    **collect_diagnostics,
                    "filtered_game_ids": sorted(wanted_ids),
                }
            total_games = len(candidates)

            await self._set_cloud_save_state(
                stage="scanning",
                running=True,
                message=f"发现 {total_games} 个候选游戏",
                reason="",
                current_game="",
                total_games=total_games,
                processed_games=0,
                uploaded=0,
                skipped=0,
                failed=0,
                progress=0.0 if total_games > 0 else 100.0,
                results=[],
                diagnostics={
                    "started_at": started_at,
                    "timestamp": timestamp,
                    "user_account": user_account,
                    "collect": collect_diagnostics,
                },
            )

            if total_games <= 0:
                final_message = "未找到可上传的已安装游戏"

            for index, candidate in enumerate(candidates, start=1):
                game_title = str(candidate.get("game_title", "") or "未命名游戏")
                game_key = str(candidate.get("game_key", "") or "")
                source_paths = [str(path or "") for path in list(candidate.get("source_paths") or []) if str(path or "").strip()]
                skip_reason = str(candidate.get("skip_reason", "") or "").strip()
                entry: Dict[str, Any] = {
                    "game_id": str(candidate.get("game_id", "") or ""),
                    "game_title": game_title,
                    "game_key": game_key,
                    "status": "",
                    "reason": "",
                    "cloud_path": "",
                    "source_paths": source_paths,
                    "diagnostics": dict(candidate.get("diagnostics") or {}),
                }

                await self._set_cloud_save_state(
                    stage="packaging",
                    running=True,
                    message=f"正在处理 {index}/{total_games}：{game_title}",
                    current_game=game_title,
                )

                fingerprint = ""
                if not skip_reason:
                    try:
                        fingerprint = await asyncio.to_thread(self._cloud_save_fingerprint, source_paths)
                    except Exception:
                        fingerprint = ""
                    if fingerprint and fingerprint == str(self.store.cloud_save_fingerprints.get(game_key, "")):
                        skip_reason = "unchanged"

                if skip_reason:
                    entry["status"] = "skipped"
                    entry["reason"] = skip_reason
                    skipped += 1
                else:
                    cleanup_paths: List[str] = []
                    try:
                        archive_path, archive_meta = await self._archive_single_game_saves(
                            candidate=candidate,
                            timestamp=timestamp,
                        )
                        cleanup_paths.append(str(archive_meta.get("temp_dir", "") or ""))
                        archive_name = str(archive_meta.get("archive_name", "") or "")
                        archive_size = _safe_int(archive_meta.get("archive_size_bytes"), 0)

                        await self._set_cloud_save_state(
                            stage="uploading",
                            running=True,
                            message=f"正在上传 {index}/{total_games}：{game_title}",
                            current_game=game_title,
                        )

                        remote_name = f"{timestamp}.7z"
                        upload_result = await upload_archive_to_cloud(
                            cookie=cookie,
                            local_file_path=archive_path,
                            remote_folder_parts=[game_key],
                            remote_name=remote_name,
                        )

                        cloud_path = str(upload_result.get("cloud_path", "") or "").strip()
                        if not cloud_path:
                            cloud_path = f"/{CLOUD_SAVE_UPLOAD_ROOT}/{game_key}/{remote_name}"

                        entry["status"] = "uploaded"
                        entry["reason"] = ""
                        entry["cloud_path"] = cloud_path
                        entry["diagnostics"] = {
                            **dict(entry.get("diagnostics") or {}),
                            "archive_name": archive_name,
                            "archive_size_bytes": archive_size,
                            "upload_result": dict(upload_result),
                        }
                        uploaded += 1
                        if fingerprint:
                            self.store.cloud_save_fingerprints[game_key] = fingerprint
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                    except SevenZipError as exc:
                        entry["status"] = "failed"
                        entry["reason"] = "package_failed"
                        entry["diagnostics"] = {
                            **dict(entry.get("diagnostics") or {}),
                            "exception": str(exc),
                        }
                        failed += 1
                    except TianyiApiError as exc:
                        entry["status"] = "failed"
                        entry["reason"] = "upload_failed"
                        entry["diagnostics"] = {
                            **dict(entry.get("diagnostics") or {}),
                            "exception": str(exc),
                            "api_diagnostics": dict(getattr(exc, "diagnostics", {}) or {}),
                        }
                        failed += 1
                    except Exception as exc:
                        entry["status"] = "failed"
                        entry["reason"] = "unexpected_error"
                        entry["diagnostics"] = {
                            **dict(entry.get("diagnostics") or {}),
                            "exception": str(exc),
                        }
                        failed += 1
                    finally:
                        self._cleanup_cloud_save_temp_paths(cleanup_paths)

                results.append(self._copy_cloud_save_result(entry))
                processed = len(results)
                progress = 100.0 if total_games <= 0 else (float(processed) / float(total_games)) * 100.0
                await self._set_cloud_save_state(
                    stage="uploading" if processed < total_games else "scanning",
                    running=True,
                    message=f"已处理 {processed}/{total_games}",
                    current_game=game_title,
                    processed_games=processed,
                    uploaded=uploaded,
                    skipped=skipped,
                    failed=failed,
                    progress=progress,
                    results=results,
                )

                if cancelled:
                    break
        except asyncio.CancelledError:
            cancelled = True
            final_stage = "failed"
            final_reason = "task_cancelled"
            final_message = "云存档上传任务已取消"
        except Exception as exc:
            final_stage = "failed"
            final_reason = "task_exception"
            final_message = f"云存档上传任务异常：{exc}"
            exception_text = str(exc)
            config.logger.exception("Cloud save upload task failed: %s", exc)
        else:
            if failed > 0:
                final_stage = "failed"
                final_reason = "partial_failed"
                final_message = f"云存档上传完成（成功 {uploaded}，失败 {failed}，跳过 {skipped}）"
            else:
                final_stage = "completed"
                final_reason = ""
                final_message = f"云存档上传完成（成功 {uploaded}，跳过 {skipped}）"
        finally:
            finished_at = _now_wall_ts()
            total_games = len(candidates)
            final_payload = {
                "stage": final_stage,
                "reason": final_reason,
                "message": final_message,
                "started_at": started_at,
                "finished_at": finished_at,
                "timestamp": timestamp,
                "total_games": total_games,
                "processed_games": len(results),
                "uploaded": uploaded,
                "skipped": skipped,
                "failed": failed,
                "results": results,
                "diagnostics": {
                    "collect": collect_diagnostics,
                    "exception": exception_text,
                    "cancelled": cancelled,
                },
            }

            try:
                await asyncio.to_thread(self.store.save)
            except Exception as exc:
                config.logger.warning("Persist cloud save fingerprints failed: %s", exc)

            try:
                await asyncio.to_thread(self.store.set_cloud_save_last_result, final_payload)
            except Exception as exc:
                config.logger.warning("Persist cloud save upload result failed: %s", exc)

            await self._set_cloud_save_state(
                stage=final_stage,
                running=False,
                message=final_message,
                reason=final_reason,
                current_game="",
                total_games=total_games,
                processed_games=len(results),
                uploaded=uploaded,
                skipped=skipped,
                failed=failed,
                progress=100.0 if total_games <= 0 else (float(len(results)) / float(total_games)) * 100.0,
                results=results,
                diagnostics={
                    "collect": collect_diagnostics,
                    "exception": exception_text,
                    "cancelled": cancelled,
                },
                last_result=final_payload,
            )

            async with self._cloud_save_lock:
                current = asyncio.current_task()
                if self._cloud_save_task is current:
                    self._cloud_save_task = None

            if cancelled:
                raise asyncio.CancelledError()
