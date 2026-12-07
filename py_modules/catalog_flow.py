"""目录域：目录数据加载/更新签名/更新 RPC。

从 tianyi_service.TianyiService 拆出的目录域（P0 渐进拆分，阶段 3C-1）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

import catalog_signature
import config
from emulator_manager import available_platforms
from game_catalog import _is_valid_share_url
from library_prefs import get_library_prefs as _library_get_prefs
from service_common import _format_size_bytes, _now_wall_ts, _redact_text, _safe_int
from tianyi_client import build_tls_context


class CatalogFlowMixin:
    """Domain mixin; inherited by TianyiService."""

    async def _auto_update_catalog(self, url: str) -> None:
        """后台检查并更新服务器目录；失败只记日志，不阻塞插件启动。"""
        try:
            result = await asyncio.wait_for(self.update_catalog_csv(url), timeout=90)
            config.logger.info(
                "启动自动检查目录: updated=%s reason=%s total=%s",
                result.get("updated"),
                result.get("reason", ""),
                result.get("total", 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.warning("启动自动检查目录失败: %s", exc)

    def clear_catalog_update_notice(self) -> Dict[str, Any]:
        """清除目录更新提示（前端弹窗后调用）。"""
        self._catalog_update_notice = {}
        return {"ok": True, "pending": False}

    @staticmethod
    def _parse_catalog_rows(data: bytes) -> list[Dict[str, str]]:
        try:
            import io

            text = data.decode("utf-8-sig")
            return list(csv.DictReader(io.StringIO(text)))
        except Exception:
            return []

    @staticmethod
    def _validate_catalog_csv(data: bytes) -> Dict[str, Any]:
        """校验服务器目录 CSV，返回 (ok, message, row_count)。"""
        if not data:
            return {"ok": False, "message": "服务器返回空文件"}
        if len(data) > 64 * 1024 * 1024:
            return {"ok": False, "message": "目录 CSV 超过 64MB 限制"}
        try:
            text = data.decode("utf-8-sig")
        except Exception as exc:
            return {"ok": False, "message": f"目录 CSV 不是 UTF-8: {exc}"}
        import csv as _csv
        import io as _io

        reader = _csv.DictReader(_io.StringIO(text))
        required = {"game_id", "title", "down_url", "openpath"}
        fields = set(reader.fieldnames or [])
        missing = required - fields
        if missing:
            return {"ok": False, "message": f"目录 CSV 缺少字段: {', '.join(sorted(missing))}"}
        count = 0
        for row in reader:
            if not str(row.get("game_id", "") or "").strip():
                continue
            if not str(row.get("title", "") or "").strip():
                return {"ok": False, "message": f"第 {count + 2} 行标题为空"}
            if not str(row.get("down_url", "") or "").strip().startswith(("http://", "https://")):
                return {"ok": False, "message": f"第 {count + 2} 行分享链接非法"}
            count += 1
        if count < 10:
            return {"ok": False, "message": f"目录 CSV 有效条目过少（{count}）"}
        return {"ok": True, "message": "", "row_count": count}

    async def _fetch_catalog_csv(
        self, url: str, *, etag: str = "", last_modified: str = ""
    ) -> tuple[Optional[bytes], Dict[str, str], int]:
        """条件下载目录 CSV；304 时 data=None。"""
        headers: Dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        timeout = aiohttp.ClientTimeout(total=60, connect=15)
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(url, headers=headers) as response:
                response_headers = {str(k): str(v) for k, v in response.headers.items()}
                if response.status == 304:
                    return None, response_headers, 304
                if response.status >= 400:
                    raise RuntimeError(f"下载目录失败 HTTP {response.status}")
                data = await response.read()
        return data, response_headers, 200

    async def _fetch_catalog_signature(self, url: str) -> str:
        """下载目录签名文件 catalog.csv.sig。"""
        signature_url = str(url or "").rstrip("/") + ".sig"
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(signature_url) as response:
                if response.status != 200:
                    raise RuntimeError(f"目录签名下载失败 HTTP {response.status}")
                data = await response.read()
        if len(data) > 4096:
            raise RuntimeError("目录签名文件异常过大")
        return data.decode("ascii", errors="strict").strip()

    async def _download_catalog_csv(self, url: str) -> bytes:
        """兼容旧调用：无条件下载。"""
        data, _headers, _status = await self._fetch_catalog_csv(url)
        if data is None:
            raise RuntimeError("服务器返回 304 但没有本地目录")
        return data

    @staticmethod
    def _catalog_update_meta_path(state_dir: str) -> str:
        return os.path.join(state_dir, "catalog.csv.meta.json")

    def get_catalog_update(self, max_items: int = 12) -> Dict[str, Any]:
        """返回上次目录更新的新增游戏（用于最近更新 shelf/提醒）。"""
        state_dir = os.path.dirname(self.store.state_file)
        meta_path = self._catalog_update_meta_path(state_dir)
        payload: Dict[str, Any] = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    payload = loaded
            except Exception:
                payload = {}
        items = []
        for item in list(payload.get("added") or [])[: max(0, int(max_items or 12))]:
            if not isinstance(item, dict):
                continue
            game_id = str(item.get("game_id", "") or "").strip()
            if not game_id:
                continue
            entry = self.catalog.get_by_game_id(game_id)
            if entry is None:
                continue
            items.append(
                {
                    "game_id": entry.game_id,
                    "title": entry.title,
                    "platform": entry.platform,
                    "categories": entry.categories,
                    "size_text": _format_size_bytes(max(0, int(entry.size_bytes or 0))) if int(entry.size_bytes or 0) > 0 else "",
                    "cover_url": entry.cover_url,
                    "cover_portrait_url": entry.cover_portrait_url,
                }
            )
        return {
            "updated_at": int(payload.get("updated_at", 0) or 0),
            "added_count": int(payload.get("added_count", 0) or 0),
            "added": list(payload.get("added") or []),
            "items": items,
        }

    async def update_catalog_csv(self, url: str = "") -> Dict[str, Any]:
        """检查服务器目录是否比本地新，只有变化才下载替换。"""
        target_url = str(url or "").strip()
        if not target_url:
            target_url = str(getattr(self.store.settings, "catalog_url", "") or "").strip()
        if not target_url:
            target_url = str(os.environ.get("FREEDECKCY_CATALOG_CSV_URL", "") or "").strip()
        if not target_url:
            target_url = str(getattr(config, "DEFAULT_CATALOG_CSV_URL", "") or "").strip()
        if not target_url.startswith(("http://", "https://")):
            raise ValueError("目录 CSV 下载地址无效")

        state_dir = os.path.dirname(self.store.state_file)
        os.makedirs(state_dir, exist_ok=True)
        target_path = os.path.join(state_dir, "catalog.csv")
        meta_path = f"{target_path}.meta.json"
        local_meta: Dict[str, Any] = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    local_meta = loaded
            except Exception:
                local_meta = {}

        local_exists = os.path.isfile(target_path)
        etag = str(local_meta.get("etag", "") or "") if local_exists else ""
        last_modified = str(local_meta.get("last_modified", "") or "") if local_exists else ""
        data, headers, status = await self._fetch_catalog_csv(
            target_url, etag=etag, last_modified=last_modified
        )
        local_sha = str(local_meta.get("sha256", "") or "")
        if not local_sha and local_exists:
            try:
                local_sha = hashlib.sha256(Path(target_path).read_bytes()).hexdigest()
            except Exception:
                local_sha = ""

        if status == 304 and local_exists:
            return {
                "updated": False,
                "reason": "not_modified",
                "path": _redact_text(target_path),
                "total": len(getattr(self.catalog, "entries", []) or []),
                "source": str(getattr(self.catalog, "source", "") or "csv"),
                "server_last_modified": headers.get("Last-Modified", last_modified),
                "local_updated_at": int(os.path.getmtime(target_path)),
                "message": "服务器目录未变化",
            }

        if data is None:
            raise RuntimeError("服务器返回 304 但没有本地目录")
        validation = self._validate_catalog_csv(data)
        if not validation.get("ok"):
            raise ValueError(str(validation.get("message") or "目录 CSV 校验失败"))
        signature = await self._fetch_catalog_signature(target_url)
        if not catalog_signature.verify_signature(data, signature):
            raise RuntimeError("目录签名校验失败，已保留本地目录")
        server_sha = hashlib.sha256(data).hexdigest()
        old_ids: set[str] = set()
        if local_exists:
            try:
                with open(target_path, "rb") as fh:
                    old_rows = self._parse_catalog_rows(fh.read())
                old_ids = {str(row.get("game_id", "") or "").strip() for row in old_rows if str(row.get("game_id", "") or "").strip()}
            except Exception:
                old_ids = set()
        added: list[Dict[str, str]] = []
        if local_exists:
            for row in self._parse_catalog_rows(data):
                game_id = str(row.get("game_id", "") or "").strip()
                if not game_id or game_id in old_ids:
                    continue
                added.append({"game_id": game_id, "title": str(row.get("title", "") or "").strip()})
        added_meta = {
            "added_count": len(added),
            "added": added[:500],
        }
        if local_exists and local_sha and server_sha == local_sha:
            preserved_added = local_meta.get("added") if local_meta.get("sha256") == server_sha else []
            preserved_count = local_meta.get("added_count", 0) if local_meta.get("sha256") == server_sha else 0
            new_meta = {
                "url": target_url,
                "etag": headers.get("ETag", ""),
                "last_modified": headers.get("Last-Modified", ""),
                "sha256": server_sha,
                "updated_at": int(time.time()),
                "rows": int(validation.get("row_count", 0) or 0),
                "added_count": int(preserved_count or 0),
                "added": list(preserved_added or [])[:500],
            }
            self._write_catalog_meta(meta_path, new_meta)
            return {
                "updated": False,
                "reason": "already_latest",
                "path": _redact_text(target_path),
                "total": len(getattr(self.catalog, "entries", []) or []),
                "source": str(getattr(self.catalog, "source", "") or "csv"),
                "server_last_modified": headers.get("Last-Modified", ""),
                "local_updated_at": int(os.path.getmtime(target_path)),
                "message": "本地已是最新目录",
            }

        backup_path = ""
        if local_exists:
            backup_path = f"{target_path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
            try:
                shutil.copy2(target_path, backup_path)
            except OSError as exc:
                config.logger.warning("备份远程目录失败: %s", exc)
                backup_path = ""
        fd, temp_path = tempfile.mkstemp(prefix=".catalog_", suffix=".csv", dir=state_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, target_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        try:
            os.chmod(target_path, 0o644)
        except Exception:
            pass
        new_meta = {
            "url": target_url,
            "etag": headers.get("ETag", ""),
            "last_modified": headers.get("Last-Modified", ""),
            "sha256": server_sha,
            "updated_at": int(time.time()),
            "rows": int(validation.get("row_count", 0) or 0),
            **added_meta,
        }
        self._write_catalog_meta(meta_path, new_meta)
        # 本地下载的 CSV 优先；清掉内存中的 JSON 覆盖，立即生效。
        self.catalog.csv_path = target_path
        self.catalog.json_path = ""
        await asyncio.to_thread(self.catalog.load)
        self._invalidate_panel_cache()
        if int(added_meta.get("added_count", 0) or 0) > 0:
            self._catalog_update_notice = {
                "added_count": int(added_meta.get("added_count", 0) or 0),
                "titles": [str(item.get("title", "") or "") for item in list(added_meta.get("added") or [])[:5]],
                "updated_at": int(time.time()),
            }
        return {
            "updated": True,
            "reason": "updated",
            "path": _redact_text(target_path),
            "total": len(getattr(self.catalog, "entries", []) or []),
            "source": str(getattr(self.catalog, "source", "") or "csv"),
            "rows": int(validation.get("row_count", 0) or 0),
            "updated_at": int(time.time()),
            "server_last_modified": headers.get("Last-Modified", ""),
            "sha256": server_sha,
            "url": target_url,
            "backup": _redact_text(backup_path),
            "added_count": int(added_meta["added_count"]),
            "added": list(added_meta["added"]),
            "message": "已下载服务器最新目录",
        }

    async def import_catalog_csv(self, source_path: str, *, dry_run: bool = False) -> Dict[str, Any]:
        """手动导入本地目录 CSV：校验 → 备份旧清单 → 原子替换 → 重新加载。

        P2-6 务实版：不联网、不改默认随包行为；导入失败时旧清单保持不变。
        """
        raw_path = str(source_path or "").strip()
        if not raw_path:
            raise ValueError("目录 CSV 路径不能为空")
        path = os.path.realpath(os.path.expanduser(raw_path))
        if not os.path.isfile(path):
            raise ValueError("目录 CSV 文件不存在")
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise ValueError(f"读取目录 CSV 失败: {exc}") from exc
        if size <= 0:
            raise ValueError("目录 CSV 为空")
        if size > 64 * 1024 * 1024:
            raise ValueError("目录 CSV 超过 64MB 限制")
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            raise ValueError(f"读取目录 CSV 失败: {exc}") from exc

        validation = self._validate_catalog_csv(data)
        if not validation.get("ok"):
            raise ValueError(str(validation.get("message") or "目录 CSV 校验失败"))
        rows = self._parse_catalog_rows(data)
        seen: set[str] = set()
        for index, row in enumerate(rows, start=2):
            game_id = str(row.get("game_id", "") or "").strip()
            if not game_id:
                continue
            if game_id in seen:
                raise ValueError(f"第 {index} 行 game_id 重复: {game_id}")
            seen.add(game_id)
            if not _is_valid_share_url(str(row.get("down_url", "") or "")):
                raise ValueError(f"第 {index} 行下载链接域名不受支持")
        row_count = int(validation.get("row_count", 0) or 0)
        sha256 = hashlib.sha256(data).hexdigest()

        state_dir = os.path.dirname(self.store.state_file)
        target_path = os.path.join(state_dir, "catalog.csv")
        meta_path = f"{target_path}.meta.json"
        backup_path = ""
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "rows": row_count,
                "sha256": sha256,
                "source": _redact_text(path),
                "target": _redact_text(target_path),
                "backup": "",
                "message": f"校验通过：{row_count} 行，未写入磁盘",
            }

        os.makedirs(state_dir, exist_ok=True)
        old_ids: set[str] = set()
        if os.path.isfile(target_path):
            try:
                old_rows = self._parse_catalog_rows(Path(target_path).read_bytes())
                old_ids = {
                    str(row.get("game_id", "") or "").strip()
                    for row in old_rows
                    if str(row.get("game_id", "") or "").strip()
                }
            except Exception:
                old_ids = set()
            backup_path = f"{target_path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
            try:
                shutil.copy2(target_path, backup_path)
            except OSError as exc:
                raise ValueError(f"备份旧目录失败: {exc}") from exc

        added = [
            {"game_id": str(row.get("game_id", "") or "").strip(), "title": str(row.get("title", "") or "").strip()}
            for row in rows
            if str(row.get("game_id", "") or "").strip() and str(row.get("game_id", "") or "").strip() not in old_ids
        ]
        fd, temp_path = tempfile.mkstemp(prefix=".catalog_import_", suffix=".csv", dir=state_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, target_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        try:
            os.chmod(target_path, 0o644)
        except Exception:
            pass
        new_meta = {
            "url": "local-import",
            "source_path": _redact_text(path),
            "sha256": sha256,
            "updated_at": int(time.time()),
            "rows": row_count,
            "added_count": len(added),
            "added": added[:500],
            "backup_path": _redact_text(backup_path),
        }
        self._write_catalog_meta(meta_path, new_meta)
        self.catalog.csv_path = target_path
        self.catalog.json_path = ""
        await asyncio.to_thread(self.catalog.load)
        self._invalidate_panel_cache()
        if added:
            self._catalog_update_notice = {
                "added_count": len(added),
                "titles": [str(item.get("title", "") or "") for item in added[:5]],
                "updated_at": int(time.time()),
            }
        return {
            "ok": True,
            "updated": True,
            "dry_run": False,
            "rows": row_count,
            "sha256": sha256,
            "source": _redact_text(path),
            "target": _redact_text(target_path),
            "backup": _redact_text(backup_path),
            "added_count": len(added),
            "added": added[:500],
            "message": f"已导入目录 CSV：{row_count} 行" + (f"，备份旧清单 {backup_path}" if backup_path else ""),
        }

    async def rollback_catalog(self) -> Dict[str, Any]:
        """回滚到最近一次导入/远程更新前的目录备份。"""
        state_dir = os.path.dirname(self.store.state_file)
        target_path = os.path.join(state_dir, "catalog.csv")
        try:
            candidates = [
                os.path.join(state_dir, name)
                for name in os.listdir(state_dir)
                if name.startswith("catalog.csv.bak-")
            ]
        except OSError:
            candidates = []
        if not candidates:
            raise ValueError("没有可回滚的目录备份")
        backup_path = max(candidates, key=lambda path: os.path.getmtime(path))
        try:
            data = Path(backup_path).read_bytes()
        except OSError as exc:
            raise ValueError(f"读取目录备份失败: {exc}") from exc
        validation = self._validate_catalog_csv(data)
        if not validation.get("ok"):
            raise ValueError(f"目录备份无效: {validation.get('message')}")
        if os.path.isfile(target_path):
            try:
                shutil.copy2(target_path, f"{target_path}.before-rollback-{time.strftime('%Y%m%d-%H%M%S')}")
            except OSError:
                pass
        fd, temp_path = tempfile.mkstemp(prefix=".catalog_rollback_", suffix=".csv", dir=state_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, target_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        sha256 = hashlib.sha256(data).hexdigest()
        self._write_catalog_meta(
            f"{target_path}.meta.json",
            {
                "url": "rollback",
                "sha256": sha256,
                "updated_at": int(time.time()),
                "rows": int(validation.get("row_count", 0) or 0),
                "backup_path": _redact_text(backup_path),
            },
        )
        self.catalog.csv_path = target_path
        self.catalog.json_path = ""
        await asyncio.to_thread(self.catalog.load)
        self._invalidate_panel_cache()
        return {
            "ok": True,
            "rolled_back": True,
            "rows": int(validation.get("row_count", 0) or 0),
            "sha256": sha256,
            "backup": _redact_text(backup_path),
            "target": _redact_text(target_path),
            "message": f"已回滚目录：{validation.get('row_count', 0)} 行",
        }

    @staticmethod
    def _write_catalog_meta(path: str, payload: Dict[str, Any]) -> None:
        temp_path = f"{path}.tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, path)
        except Exception as exc:
            config.logger.warning("写入目录元数据失败 %s: %s", path, exc)
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    async def refresh_catalog(self) -> Dict[str, Any]:
        """强制刷新游戏目录（删除远程缓存后重新加载）。"""
        cache_path = str(getattr(self.catalog, "json_cache_path", "") or "").strip()
        if cache_path and os.path.isfile(cache_path):
            try:
                os.remove(cache_path)
            except Exception as exc:
                config.logger.warning("删除目录远程缓存失败 %s: %s", cache_path, exc)
        await asyncio.to_thread(self.catalog.load)
        self._invalidate_panel_cache()
        return {
            "source": str(getattr(self.catalog, "source", "") or ""),
            "total": len(getattr(self.catalog, "entries", []) or []),
            "invalid": int(getattr(self.catalog, "invalid_rows", 0) or 0),
        }

    async def list_catalog(
        self,
        query: str,
        page: int,
        page_size: int,
        platform: str = "",
        category: str = "",
        sort: str = "",
    ) -> Dict[str, Any]:
        """查询游戏目录（支持平台/分类筛选与排序）。"""
        # page_size 默认跟随设置，但允许前端覆盖。
        if page_size <= 0:
            page_size = self.store.settings.page_size
        allowed = ["pc", *available_platforms()]
        prefs = await asyncio.to_thread(_library_get_prefs, self._library_prefs_path())
        hidden = [str(item) for item in (prefs.get("hidden") or []) if str(item or "").strip()]
        return self.catalog.list(
            query=query,
            page=page,
            page_size=page_size,
            platform=platform,
            category=category,
            sort=sort,
            allowed_platforms=allowed,
            exclude_game_ids=hidden,
        )
