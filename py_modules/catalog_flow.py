"""目录域：目录数据加载/更新签名/更新 RPC。

从 tianyi_service.TianyiService 拆出的目录域（P0 渐进拆分，阶段 3C-1）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

import catalog_signature
import config
import store_paths
from emulator_manager import available_platforms
from game_catalog import _is_valid_share_url
from library_prefs import get_library_prefs as _library_get_prefs
from service_common import _format_size_bytes, _now_wall_ts, _redact_text, _safe_int
from tianyi_client import build_tls_context

# P2-6 目录导入/回滚硬化：大小上限、备份保留份数、备份命名格式。
CATALOG_CSV_MAX_BYTES = 64 * 1024 * 1024
CATALOG_BACKUP_KEEP = 5


def catalog_seed_path(plugin_root: Optional[str] = None) -> Path:
    """内置离线目录种子路径：defaults/ 优先，兼容 Store 构建的扁平布局。"""
    root = Path(plugin_root) if plugin_root else Path(__file__).resolve().parent.parent
    return store_paths.resolve_defaults_path(root, "tianyi_catalog", "catalog-seed.csv.gz")


_CATALOG_BACKUP_TS_FORMAT = "%Y%m%d-%H%M%S"
_CATALOG_BACKUP_KINDS = ("bak", "before-rollback")
_CATALOG_BACKUP_NAME_RE = re.compile(
    r"\.(?P<kind>bak|before-rollback)-(?P<stamp>\d{8}-\d{6})(?:-(?P<seq>\d+))?$"
)


def _catalog_backup_stamp() -> str:
    return time.strftime(_CATALOG_BACKUP_TS_FORMAT)


def _is_regular_file(path: str) -> bool:
    """lstat 判断普通文件；符号链接/目录/特殊文件一律视为“不存在”。"""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _catalog_link_target(path: str) -> str:
    """返回路径的符号链接目标（不是符号链接返回空串）。"""
    try:
        if os.path.islink(path):
            return os.readlink(path)
    except OSError:
        pass
    return ""


def _read_regular_file_bytes(path: str) -> bytes:
    """读取普通文件内容；尽量带 O_NOFOLLOW，避免顺着符号链接读走无关文件。"""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_file(
    path: str, data: bytes, *, prefix: str = ".catalog_", suffix: str = ".csv"
) -> None:
    """同目录临时文件 + fsync + os.replace：要么写入完成，要么保留旧文件。

    os.replace 作用于链接本身而不是链接目标，因此目标为符号链接时也不会改写无关文件。
    """
    directory = os.path.dirname(path) or "."
    fd, temp_path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _catalog_backup_sort_key(path: str) -> Tuple[Any, ...]:
    """备份排序键：优先解析文件名时间戳（同秒再比序号），无法解析时回退 mtime。

    备份内容由 copy 产生、mtime 可能被源文件元数据带偏，不能作为“最新”的唯一依据。
    """
    name = os.path.basename(path)
    match = _CATALOG_BACKUP_NAME_RE.search(name)
    if match:
        try:
            stamp = time.strptime(match.group("stamp"), _CATALOG_BACKUP_TS_FORMAT)
        except ValueError:
            stamp = None
        if stamp is not None:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0.0
            return (1, stamp[:6], int(match.group("seq") or 0), mtime)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    return (0, (), 0, mtime)


def _iter_catalog_backup_paths(state_dir: str, target_name: str, kind: str) -> List[str]:
    """列出某一家族（bak / before-rollback）的普通文件备份，按时间从旧到新排序。"""
    prefix = f"{target_name}.{kind}-"
    try:
        entries = list(os.scandir(state_dir))
    except OSError:
        return []
    paths: List[str] = []
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                # 符号链接/目录绝不参与回滚或清理，避免被引导去读/删无关文件。
                continue
        except OSError:
            continue
        paths.append(os.path.join(state_dir, entry.name))
    paths.sort(key=_catalog_backup_sort_key)
    return paths


def _write_catalog_backup(target_path: str, kind: str) -> str:
    """把普通文件 target_path 备份为 `<target>.<kind>-<时间戳>[-序号]`。

    - 目标不是普通文件（如符号链接）时返回 ""，不跟随符号链接；
    - 用 O_EXCL 创建唯一文件名：绝不覆盖已存在文件，也不会顺着预置的符号链接写到无关文件；
    - 同一秒内的序号始终单调递增（不因旧备份被清理而复用小序号），
      保证回滚按文件名取最新备份时不会选错；
    - 失败抛出 OSError，由调用方决定是失败退出还是仅记日志。
    """
    if not _is_regular_file(target_path):
        return ""
    data = _read_regular_file_bytes(target_path)
    stamp = _catalog_backup_stamp()
    base = f"{target_path}.{kind}-{stamp}"
    state_dir = os.path.dirname(target_path) or "."
    target_name = os.path.basename(target_path)
    seq_prefix = f"{target_name}.{kind}-{stamp}"
    existing_max = -1
    try:
        entries = list(os.scandir(state_dir))
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        if name == seq_prefix:
            existing_max = max(existing_max, 0)
        elif name.startswith(seq_prefix + "-"):
            suffix = name[len(seq_prefix) + 1 :]
            if suffix.isdigit():
                existing_max = max(existing_max, int(suffix))
    attempt = 0 if existing_max < 0 else existing_max + 1
    last_error: Optional[OSError] = None
    for _ in range(64):
        candidate = base if attempt == 0 else f"{base}-{attempt}"
        try:
            fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except FileExistsError as exc:
            last_error = exc
            attempt += 1
            continue
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        return candidate
    raise OSError(f"无法创建唯一目录备份: {base}") from last_error


def _prune_catalog_backups(
    state_dir: str, target_name: str, keep: int = CATALOG_BACKUP_KEEP
) -> None:
    """每个备份家族最多保留最新 keep 份，避免 state 目录无限增长。

    只清理本模块按规范命名（`<target>.<kind>-<时间戳>[-序号]`）创建的备份，
    不删除用户手工放置的其它 `.bak-*` 文件。
    """
    limit = max(0, int(keep))
    for kind in _CATALOG_BACKUP_KINDS:
        paths = [
            path
            for path in _iter_catalog_backup_paths(state_dir, target_name, kind)
            if _CATALOG_BACKUP_NAME_RE.search(os.path.basename(path))
        ]
        for path in paths[: max(0, len(paths) - limit)]:
            try:
                os.unlink(path)
            except OSError as exc:
                config.logger.warning("清理旧目录备份失败 %s: %s", path, exc)


def _same_catalog_path(source_path: str, target_path: str) -> bool:
    """判断导入源是否就是当前目录文件（含符号链接/硬链接指向同一文件）。"""
    try:
        if os.path.realpath(source_path) == os.path.realpath(target_path):
            return True
    except OSError:
        pass
    try:
        if os.path.exists(source_path) and os.path.exists(target_path):
            return os.path.samefile(source_path, target_path)
    except OSError:
        pass
    return False


def _restore_catalog_target(target_path: str, backup_path: str, link_target: str = "") -> None:
    """导入/回滚失败时尽力恢复原目录文件（优先用备份，其次恢复原符号链接）。"""
    if backup_path:
        _atomic_write_file(
            target_path,
            _read_regular_file_bytes(backup_path),
            prefix=".catalog_restore_",
        )
        return
    try:
        os.unlink(target_path)
    except OSError:
        return
    if link_target:
        try:
            os.symlink(link_target, target_path)
        except OSError as exc:
            config.logger.warning("恢复目录符号链接失败 %s: %s", target_path, exc)


class CatalogFlowMixin:
    """Domain mixin; inherited by TianyiService."""

    async def restore_bundled_catalog_seed(self) -> bool:
        """目录为空且远程更新失败时，用安装包内的离线目录种子兜底。"""
        if getattr(self.catalog, "entries", None):
            return False
        if str(os.environ.get("FREEDECKCY_DISABLE_CATALOG_SEED", "") or "").strip().lower() in {"1", "true", "yes"}:
            return False
        # defaults/tianyi_catalog/... 优先；Store 构建会把它铺平到插件根的 tianyi_catalog/。
        seed_path = catalog_seed_path()
        try:
            if not seed_path.is_file():
                return False
            data = await asyncio.to_thread(seed_path.read_bytes)
            csv_data = await asyncio.to_thread(gzip.decompress, data)
            validation = self._validate_catalog_csv(csv_data)
            if int(validation.get("row_count", 0) or 0) <= 0:
                config.logger.warning("内置目录种子无有效行: %s", seed_path)
                return False
            state_dir = os.path.dirname(self.store.state_file)
            target_path = os.path.join(state_dir, "catalog.csv")
            os.makedirs(state_dir, exist_ok=True)
            await asyncio.to_thread(self._atomic_write_catalog_bytes, target_path, csv_data)
            # 初始没有本地目录时 GameCatalog.csv_path 可能是空串；写种子后必须指向新文件，
            # 否则 load() 仍按空路径读取，种子等于没加载。
            self.catalog.csv_path = target_path
            await asyncio.to_thread(self.catalog.load)
            total = len(getattr(self.catalog, "entries", []) or [])
            config.logger.info("已加载内置离线目录种子: rows=%s total=%s", validation.get("row_count", 0), total)
            return total > 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.warning("加载内置目录种子失败: %s", exc)
            return False

    def _atomic_write_catalog_bytes(self, target_path: str, data: bytes) -> None:
        directory = os.path.dirname(target_path)
        fd, temp_path = tempfile.mkstemp(prefix=".catalog_seed_", suffix=".csv", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, target_path)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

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
        """校验服务器/本地目录 CSV，返回 (ok, message, row_count)。"""
        if not data:
            return {"ok": False, "message": "服务器返回空文件"}
        if len(data) > CATALOG_CSV_MAX_BYTES:
            return {"ok": False, "message": "目录 CSV 超过 64MB 限制"}
        # 二进制/损坏文件常见特征：NUL 字节（合法目录 CSV 不应包含）。
        if b"\x00" in data:
            return {"ok": False, "message": "目录 CSV 包含非法 NUL 字节"}
        try:
            text = data.decode("utf-8-sig")
        except Exception as exc:
            return {"ok": False, "message": f"目录 CSV 不是 UTF-8: {exc}"}
        import csv as _csv
        import io as _io

        try:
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
        except Exception as exc:
            # csv.Error（如字段超长/引号损坏）等解析异常统一按损坏文件拒绝。
            return {"ok": False, "message": f"目录 CSV 解析失败: {exc}"}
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
            try:
                backup_path = _write_catalog_backup(target_path, "bak")
            except OSError as exc:
                config.logger.warning("备份远程目录失败: %s", exc)
                backup_path = ""
        _atomic_write_file(target_path, data, prefix=".catalog_")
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
        _prune_catalog_backups(state_dir, os.path.basename(target_path))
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
        硬化点：拒绝“导入源就是当前目录文件”；拒绝损坏 CSV；备份名唯一且不跟随符号链接；
        备份份数有上限；替换后重载失败会自动恢复旧目录。
        """
        raw_path = str(source_path or "").strip()
        if not raw_path:
            raise ValueError("目录 CSV 路径不能为空")
        path = os.path.realpath(os.path.expanduser(raw_path))
        if not os.path.isfile(path):
            raise ValueError("目录 CSV 文件不存在")
        state_dir = os.path.dirname(self.store.state_file)
        target_path = os.path.join(state_dir, "catalog.csv")
        # 拒绝把当前目录文件当作导入源：先于任何磁盘改动，dry-run 同样拒绝。
        if _same_catalog_path(path, target_path):
            raise ValueError("导入源与当前目录文件相同，拒绝覆盖当前目录")
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise ValueError(f"读取目录 CSV 失败: {exc}") from exc
        if size <= 0:
            raise ValueError("目录 CSV 为空")
        if size > CATALOG_CSV_MAX_BYTES:
            raise ValueError("目录 CSV 超过 64MB 限制")
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            raise ValueError(f"读取目录 CSV 失败: {exc}") from exc

        validation = self._validate_catalog_csv(data)
        if not validation.get("ok"):
            raise ValueError(str(validation.get("message") or "目录 CSV 校验失败"))
        rows = self._parse_catalog_rows(data)
        if not rows:
            raise ValueError("目录 CSV 解析失败或没有数据行")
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

        meta_path = f"{target_path}.meta.json"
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
        if _is_regular_file(target_path):
            try:
                old_rows = self._parse_catalog_rows(_read_regular_file_bytes(target_path))
                old_ids = {
                    str(row.get("game_id", "") or "").strip()
                    for row in old_rows
                    if str(row.get("game_id", "") or "").strip()
                }
            except Exception:
                old_ids = set()
        # 备份旧清单（唯一文件名 + O_EXCL，不覆盖既有文件、不顺符号链接写无关文件）。
        try:
            backup_path = _write_catalog_backup(target_path, "bak")
        except OSError as exc:
            raise ValueError(f"备份旧目录失败: {exc}") from exc

        added = [
            {"game_id": str(row.get("game_id", "") or "").strip(), "title": str(row.get("title", "") or "").strip()}
            for row in rows
            if str(row.get("game_id", "") or "").strip() and str(row.get("game_id", "") or "").strip() not in old_ids
        ]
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
        previous_csv_path = str(getattr(self.catalog, "csv_path", "") or "")
        previous_json_path = str(getattr(self.catalog, "json_path", "") or "")
        link_target = _catalog_link_target(target_path)
        # 原子替换：先写临时文件再 rename；失败会保留旧目录文件。
        _atomic_write_file(target_path, data, prefix=".catalog_import_")
        try:
            self.catalog.csv_path = target_path
            self.catalog.json_path = ""
            await asyncio.to_thread(self.catalog.load)
        except Exception:
            # 重载失败：回滚到旧目录文件并恢复其内存状态，保证“导入失败不改变当前目录”。
            try:
                _restore_catalog_target(target_path, backup_path, link_target)
            except Exception as restore_exc:
                config.logger.warning("导入失败后恢复旧目录失败: %s", restore_exc)
            self.catalog.csv_path = previous_csv_path
            self.catalog.json_path = previous_json_path
            try:
                await asyncio.to_thread(self.catalog.load)
            except Exception:
                pass
            raise
        self._write_catalog_meta(meta_path, new_meta)
        _prune_catalog_backups(state_dir, os.path.basename(target_path))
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
        """回滚到最近一次导入/远程更新前的目录备份。

        备份“最新”按文件名中的时间戳（同秒再按序号）判定，不依赖可能被 copy 元数据
        带偏的 mtime；符号链接备份一律忽略，避免被引导去读取并恢复无关文件。
        """
        state_dir = os.path.dirname(self.store.state_file)
        target_path = os.path.join(state_dir, "catalog.csv")
        target_name = os.path.basename(target_path)
        candidates = _iter_catalog_backup_paths(state_dir, target_name, "bak")
        if not candidates:
            raise ValueError("没有可回滚的目录备份")
        backup_path = candidates[-1]
        try:
            data = _read_regular_file_bytes(backup_path)
        except OSError as exc:
            raise ValueError(f"读取目录备份失败: {exc}") from exc
        validation = self._validate_catalog_csv(data)
        if not validation.get("ok"):
            raise ValueError(f"目录备份无效: {validation.get('message')}")
        sha256 = hashlib.sha256(data).hexdigest()
        # 回滚前给当前目录留一份快照：唯一命名且不跟随符号链接。
        before_rollback_path = ""
        try:
            before_rollback_path = _write_catalog_backup(target_path, "before-rollback")
        except OSError as exc:
            config.logger.warning("回滚前备份当前目录失败: %s", exc)
        previous_csv_path = str(getattr(self.catalog, "csv_path", "") or "")
        previous_json_path = str(getattr(self.catalog, "json_path", "") or "")
        link_target = _catalog_link_target(target_path)
        _atomic_write_file(target_path, data, prefix=".catalog_rollback_")
        try:
            self.catalog.csv_path = target_path
            self.catalog.json_path = ""
            await asyncio.to_thread(self.catalog.load)
        except Exception:
            # 重载失败：把当前目录恢复到回滚前快照，保证失败不破坏现有目录。
            try:
                _restore_catalog_target(target_path, before_rollback_path, link_target)
            except Exception as restore_exc:
                config.logger.warning("回滚失败后恢复当前目录失败: %s", restore_exc)
            self.catalog.csv_path = previous_csv_path
            self.catalog.json_path = previous_json_path
            try:
                await asyncio.to_thread(self.catalog.load)
            except Exception:
                pass
            raise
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
        _prune_catalog_backups(state_dir, target_name)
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
        # 同目录临时文件 + 原子 rename；不使用固定的 `<path>.tmp`，避免被预置符号链接利用。
        directory = os.path.dirname(path) or "."
        temp_path = ""
        try:
            fd, temp_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, path)
        except Exception as exc:
            config.logger.warning("写入目录元数据失败 %s: %s", path, exc)
            if temp_path:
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
        ranks, stale = None, False
        if sort == "popular":
            ranks, stale = await self._steam_deck_chart.get(page)
        result = self.catalog.list(
            query=query,
            page=page,
            page_size=page_size,
            platform=platform,
            category=category,
            sort=sort,
            allowed_platforms=allowed,
            exclude_game_ids=hidden,
            weekly_ranks=ranks,
        )
        if sort == "popular":
            result["chart_stale"] = stale
        return result
