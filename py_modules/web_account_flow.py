# web_account_flow.py - FreedeckCY Web 账号与云存档接入
#
# 说明：
# - 该模块负责插件侧 Web 账号会话、游戏级 Save Vault 上传/恢复。
# - 真正联网逻辑在 web_sync_client；token 持久化到 state 根目录独立文件。
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import platform as _platform
import re
import shutil
import stat
import tempfile
import time
import zipfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from web_sync_client import DEFAULT_BASE_URL, WebSyncClient, WebSyncError

WEB_SYNC_BASE_URL = (os.environ.get("FREEDECKCY_WEB_BASE", "") or DEFAULT_BASE_URL).rstrip("/")
WEB_ACCOUNT_FILENAME = "web_account.json"
WEB_SAVE_GAME_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_SAVE_ZIP_BYTES = 64 * 1024 * 1024
# 云端存档包解压安全阈值：条目数 / 总解压大小 / 单文件大小。
MAX_SAVE_ZIP_ENTRIES = 5000
MAX_SAVE_ZIP_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_SAVE_ZIP_SINGLE_FILE_BYTES = 256 * 1024 * 1024
MAX_SAVE_MANIFEST_BYTES = 8 * 1024 * 1024
SAVE_VAULT_MANIFEST_NAME = "freedeckcy-save-vault.json"
SAVE_VAULT_FORMAT = "freedeckCY-save-vault-v1"
# 安装目录兜底存档子目录（与 cloud_path_flow.CLOUD_SAVE_INSTALL_FALLBACK_DIRS 保持一致）。
SAVE_RESTORE_FALLBACK_SUBDIRS = ("save", "saves", "saved", "userdata", "profiles")


def web_save_game_id(local_game_id: str) -> str:
    """把插件 game_id 稳定映射为 Web save-vault 合法 ID（≤64 字符）。"""
    raw = str(local_game_id or "").strip()
    if WEB_SAVE_GAME_ID_RE.fullmatch(raw) and raw not in {".", ".."}:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"freedeck-{digest}"


def _safe_join(base: str, relative: str) -> str:
    part = str(relative or "").replace("\\", "/").lstrip("/")
    if not part or part.startswith("../") or "/../" in f"/{part}/":
        raise ValueError("存档路径非法")
    target = os.path.realpath(os.path.join(base, part))
    base_real = os.path.realpath(base)
    if target != base_real and not target.startswith(base_real + os.sep):
        raise ValueError("存档路径越界")
    return target


def _real_path(value: Any) -> str:
    """规范化绝对路径（解析已有符号链接），空值返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(text))
    except (OSError, ValueError):
        return ""


def _is_within_root(path: str, root: str) -> bool:
    """判断 path 是否位于 root 内（含相等，按真实路径比较）。"""
    if not path or not root:
        return False
    try:
        real_path = os.path.realpath(path)
        real_root = os.path.realpath(root)
        if real_path == real_root:
            return True
        return os.path.commonpath([real_path, real_root]) == real_root
    except (OSError, ValueError):
        return False


def _is_within_any(path: str, roots: Sequence[str]) -> bool:
    return any(_is_within_root(path, root) for root in list(roots or []) if root)


def _is_dir_or_absent(path: str) -> bool:
    return bool(path) and (not os.path.exists(path) or os.path.isdir(path))


def _dedupe_roots(*groups: Any) -> List[str]:
    """合并多组路径并去重（保持顺序）。"""
    result: List[str] = []
    seen = set()
    for group in groups:
        if isinstance(group, (str, bytes, os.PathLike)):
            raw_items: List[Any] = [group]
        else:
            try:
                raw_items = list(group or [])
            except TypeError:
                raw_items = []
        for raw in raw_items:
            path = _real_path(raw)
            if path and path not in seen:
                seen.add(path)
                result.append(path)
    return result


def _roots_from_source_paths(paths: Sequence[Any]) -> List[str]:
    """把存档候选路径收敛成可写入的目录根（文件取其所在目录）。"""
    roots: List[str] = []
    for raw in list(paths or []):
        path = _real_path(raw)
        if not path:
            continue
        if os.path.isdir(path):
            root = path
        elif os.path.isfile(path):
            root = os.path.dirname(path)
        else:
            continue
        if root and root not in roots:
            roots.append(root)
    return roots


def _split_path_parts(path: str) -> List[str]:
    text = str(path or "").strip()
    if not text:
        return []
    try:
        normalized = os.path.normpath(text)
    except (OSError, ValueError):
        return []
    _drive, tail = os.path.splitdrive(normalized)
    return [part for part in tail.replace("\\", "/").split("/") if part]


def _base_analog_for_root(manifest_base: str, root: str) -> Tuple[str, int]:
    """把源设备 manifest.base 对齐到当前设备候选根，返回 (当前根, 匹配组件数)。

    仅做组件级后缀匹配，**绝不**把 manifest.base 本身当作目标路径：
    - base = prefix + S + extra 且候选根以 S 结尾 → 当前根 = root + extra；
    - root = prefix + S + extra 且 base 以 S 结尾 → 当前根 = root 去掉 extra；
    - 两端尾部相同（跨设备前缀不同）→ 当前根 = root。
    """
    root_real = _real_path(root) or str(root or "")
    base_parts = _split_path_parts(manifest_base)
    root_parts = _split_path_parts(root_real)
    if not base_parts or not root_parts:
        return root_real, 0
    base_folded = [part.casefold() for part in base_parts]
    root_folded = [part.casefold() for part in root_parts]
    best_analog = root_real
    best_len = 0
    max_k = min(len(base_parts), len(root_parts))
    # 1) 候选根尾部出现在 manifest.base 中（manifest.base 可能比候选根更深）。
    for k in range(max_k, 0, -1):
        suffix = root_folded[-k:]
        for index in range(0, len(base_parts) - k + 1):
            if base_folded[index:index + k] != suffix:
                continue
            extra = base_parts[index + k:]
            analog = os.path.join(root_real, *extra) if extra else root_real
            if k > best_len:
                best_len = k
                best_analog = analog
            break
        if best_len == k:
            break
    # 2) manifest.base 尾部出现在候选根中（候选根可能比 manifest.base 更深）。
    for k in range(max_k, 0, -1):
        if k <= best_len:
            break
        suffix = base_folded[-k:]
        for index in range(0, len(root_parts) - k + 1):
            if root_folded[index:index + k] != suffix:
                continue
            extra_count = len(root_parts) - (index + k)
            analog = root_real
            for _ in range(extra_count):
                analog = os.path.dirname(analog)
            if k > best_len:
                best_len = k
                best_analog = analog
            break
    return best_analog, best_len


def _normalize_zip_member_name(raw: Any) -> str:
    """规范化并校验 zip 成员/清单相对路径；拒绝绝对路径、``..`` 与控制字符。"""
    text = str(raw or "").replace("\\", "/")
    if not text.strip():
        raise ValueError("云端存档包包含空路径条目")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise ValueError(f"云端存档包路径非法: {raw!r}")
    if text.startswith("/"):
        raise ValueError(f"云端存档包包含绝对路径: {text!r}")
    if re.match(r"^[A-Za-z]:", text):
        raise ValueError(f"云端存档包包含盘符路径: {text!r}")
    parts: List[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"云端存档包包含路径穿越: {text!r}")
        parts.append(part)
    if not parts:
        raise ValueError(f"云端存档包路径非法: {text!r}")
    return "/".join(parts)


def _inspect_save_zip(archive: zipfile.ZipFile) -> Dict[str, zipfile.ZipInfo]:
    """解压前检查条目数/声明大小/符号链接/路径穿越，返回归一化名称索引。"""
    infos = archive.infolist()
    if len(infos) > MAX_SAVE_ZIP_ENTRIES:
        raise ValueError(f"云端存档包条目数超过上限（{MAX_SAVE_ZIP_ENTRIES}）")
    members: Dict[str, zipfile.ZipInfo] = {}
    declared_total = 0
    for info in infos:
        raw_name = str(getattr(info, "filename", "") or "")
        normalized = _normalize_zip_member_name(raw_name)
        mode = (int(getattr(info, "external_attr", 0) or 0) >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ValueError(f"云端存档包包含符号链接，已拒绝: {raw_name}")
        file_type = stat.S_IFMT(mode)
        if file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR):
            raise ValueError(f"云端存档包包含不支持的条目类型: {raw_name}")
        if normalized in members:
            raise ValueError(f"云端存档包包含重复条目: {raw_name}")
        size = max(0, int(getattr(info, "file_size", 0) or 0))
        if size > MAX_SAVE_ZIP_SINGLE_FILE_BYTES:
            raise ValueError(
                f"云端存档包单个文件超过上限（{MAX_SAVE_ZIP_SINGLE_FILE_BYTES // (1024 * 1024)}MB）: {normalized}"
            )
        declared_total += size
        if declared_total > MAX_SAVE_ZIP_TOTAL_BYTES:
            raise ValueError(
                f"云端存档包解压后总大小超过上限（{MAX_SAVE_ZIP_TOTAL_BYTES // (1024 * 1024)}MB）"
            )
        members[normalized] = info
    return members


def _read_save_zip_manifest(archive: zipfile.ZipFile, manifest_info: zipfile.ZipInfo) -> Dict[str, Any]:
    size = max(0, int(getattr(manifest_info, "file_size", 0) or 0))
    if size > MAX_SAVE_MANIFEST_BYTES:
        raise ValueError("云端存档包清单文件过大")
    try:
        with archive.open(manifest_info) as handle:
            data = handle.read(MAX_SAVE_MANIFEST_BYTES + 1)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError("云端存档包清单解压失败") from exc
    if len(data) > MAX_SAVE_MANIFEST_BYTES:
        raise ValueError("云端存档包清单文件过大")
    try:
        manifest = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ValueError("云端存档包清单不是合法 JSON") from exc
    if not isinstance(manifest, dict):
        raise ValueError("云端存档包清单格式异常")
    fmt = manifest.get("format")
    if fmt is not None and str(fmt) != SAVE_VAULT_FORMAT:
        raise ValueError(f"云端存档包格式不受支持: {fmt}")
    return manifest


def _validate_manifest_game_id(
    manifest: Dict[str, Any], requested_game_id: str, record_game_id: str = ""
) -> None:
    """校验存档归属：兼容本地 game_id 与稳定的 Web save game_id 映射。"""
    requested = str(requested_game_id or "").strip()
    allowed = {requested, web_save_game_id(requested)}
    if record_game_id:
        allowed.add(str(record_game_id).strip())
    found: List[str] = []
    top = manifest.get("game_id")
    if isinstance(top, (str, int)) and str(top).strip():
        found.append(str(top).strip())
    record = manifest.get("record")
    if isinstance(record, dict):
        record_id = record.get("game_id")
        if isinstance(record_id, (str, int)) and str(record_id).strip():
            found.append(str(record_id).strip())
    if not found:
        raise ValueError("云端存档包缺少 game_id，无法校验存档归属")
    # 兼容双向稳定映射：manifest 存本地 ID 而请求用 Web ID（或反之）都能匹配。
    mismatched = [
        item
        for item in found
        if item not in allowed and web_save_game_id(item) != requested
    ]
    if mismatched:
        raise ValueError(f"云端存档包 game_id 与请求不一致: {mismatched[0]!r} != {requested!r}")


def _manifest_relative_paths(manifest: Dict[str, Any]) -> List[str]:
    raw_files = manifest.get("files")
    if raw_files is None:
        raw_files = []
    if not isinstance(raw_files, list):
        raise ValueError("云端存档包清单 files 字段非法")
    if len(raw_files) > MAX_SAVE_ZIP_ENTRIES:
        raise ValueError(f"云端存档清单条目数超过上限（{MAX_SAVE_ZIP_ENTRIES}）")
    paths: List[str] = []
    seen = set()
    for item in raw_files:
        if not isinstance(item, dict):
            continue
        relative = str(item.get("path") or "").strip()
        if not relative:
            continue
        normalized = _normalize_zip_member_name(relative)
        if normalized == SAVE_VAULT_MANIFEST_NAME:
            raise ValueError("云端存档清单不能包含保留文件名")
        if normalized in seen:
            raise ValueError(f"云端存档清单包含重复路径: {normalized}")
        seen.add(normalized)
        paths.append(normalized)
    return paths


def _extract_manifest_files(
    archive: zipfile.ZipFile,
    members: Dict[str, zipfile.ZipInfo],
    rel_paths: Sequence[str],
    extract_dir: str,
) -> None:
    """只解压清单列出的文件，并在流式写入时再次限制实际大小。"""
    total_bytes = 0
    for relative in rel_paths:
        info = members.get(relative)
        if info is None:
            raise ValueError(f"云端存档包缺少清单列出的文件: {relative}")
        if info.is_dir():
            raise ValueError(f"云端存档清单把目录当作文件: {relative}")
        destination = _safe_join(extract_dir, relative)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        file_bytes = 0
        try:
            with archive.open(info) as source, open(destination, "wb") as output:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    file_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if file_bytes > MAX_SAVE_ZIP_SINGLE_FILE_BYTES:
                        raise ValueError(
                            f"云端存档包单个文件超过上限（{MAX_SAVE_ZIP_SINGLE_FILE_BYTES // (1024 * 1024)}MB）: {relative}"
                        )
                    if total_bytes > MAX_SAVE_ZIP_TOTAL_BYTES:
                        raise ValueError(
                            f"云端存档包解压后总大小超过上限（{MAX_SAVE_ZIP_TOTAL_BYTES // (1024 * 1024)}MB）"
                        )
                    output.write(chunk)
        except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
            raise ValueError(f"云端存档包解压失败: {relative}") from exc


def _unique_backup_path(destination: str, stamp: str) -> str:
    candidate = f"{destination}.freedeckcy-bak-{stamp}"
    index = 1
    while os.path.exists(candidate):
        candidate = f"{destination}.freedeckcy-bak-{stamp}-{index}"
        index += 1
    return candidate


class WebAccountFlowMixin:
    """Web 账号与云存档 mixin，混入 TianyiService 使用。"""

    def _web_account_state_path(self) -> str:
        root = self._feature_state_root()  # type: ignore[attr-defined]
        return os.path.join(root, WEB_ACCOUNT_FILENAME)

    def _web_account_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_web_account_async_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._web_account_async_lock = lock
        return lock

    def _load_web_account(self) -> Dict[str, str]:
        path = self._web_account_state_path()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            if isinstance(payload, dict):
                return {
                    "token": str(payload.get("token") or "").strip(),
                    "username": str(payload.get("username") or "").strip(),
                }
        except Exception:
            pass
        return {"token": "", "username": ""}

    def _save_web_account(self, token: str, username: str = "") -> None:
        path = self._web_account_state_path()
        directory = os.path.dirname(path)
        try:
            os.makedirs(directory, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
            payload = {"token": str(token or ""), "username": str(username or "")}
            fd, temp_path = tempfile.mkstemp(prefix=".web_account_", suffix=".json", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(temp_path, 0o600)
                except OSError:
                    pass
                os.replace(temp_path, path)
            finally:
                try:
                    if os.path.isfile(temp_path):
                        os.unlink(temp_path)
                except OSError:
                    pass
        except Exception:
            pass

    def _clear_web_account_file(self) -> None:
        try:
            os.unlink(self._web_account_state_path())
        except OSError:
            pass

    def _get_web_sync_client(self) -> WebSyncClient:
        client = getattr(self, "_web_sync_client_instance", None)
        if client is None:
            try:
                device_name = _platform.node() or "Steam Deck"
            except Exception:
                device_name = "Steam Deck"
            client = WebSyncClient(base_url=WEB_SYNC_BASE_URL, device_name=device_name)
            self._web_sync_client_instance = client
        state = self._load_web_account()
        if state["token"] and not client.logged_in:
            client.set_token(state["token"], state["username"])
        return client

    @staticmethod
    def _web_error_message(exc: BaseException) -> str:
        if isinstance(exc, WebSyncError):
            return str(exc.message or exc)
        return str(exc or "云账号操作失败")

    async def get_web_account_status(self) -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            if not client.logged_in:
                return {"ok": True, "logged_in": False, "username": "", "user_id": "", "base_url": WEB_SYNC_BASE_URL}
            try:
                result = await client.status(verify=True)
            except Exception as exc:
                return {
                    "ok": False,
                    "logged_in": True,
                    "username": client.username,
                    "user_id": "",
                    "message": self._web_error_message(exc),
                    "base_url": WEB_SYNC_BASE_URL,
                }
            if result is False:
                self._clear_web_account_file()
                return {"ok": True, "logged_in": False, "username": "", "user_id": "", "base_url": WEB_SYNC_BASE_URL}
            view = result if isinstance(result, dict) else {}
            username = str(view.get("username") or client.username or "")
            self._save_web_account(client.token, username)
            return {
                "ok": True,
                "logged_in": True,
                "username": username,
                "user_id": str(view.get("user_id") or client.user_id or ""),
                "base_url": WEB_SYNC_BASE_URL,
            }

    async def login_web_account(self, username: str = "", password: str = "") -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                await client.login(str(username or ""), str(password or ""))
            except Exception as exc:
                return {"ok": False, "logged_in": False, "message": self._web_error_message(exc)}
            self._save_web_account(client.token, client.username)
            return {
                "ok": True,
                "logged_in": True,
                "username": client.username,
                "user_id": client.user_id,
                "base_url": WEB_SYNC_BASE_URL,
            }

    async def logout_web_account(self) -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                await client.logout()
            except Exception:
                pass
            self._clear_web_account_file()
            return {"ok": True, "logged_in": False}

    async def upload_web_save_vault(self, game_id: str = "", platform: str = "pc", zip_path: str = "", device_name: str = "") -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                result = await client.upload_save(web_save_game_id(game_id), str(platform or "pc"), str(zip_path or ""), device_name=str(device_name or ""))
            except Exception as exc:
                return {"ok": False, "message": self._web_error_message(exc)}
            return {"ok": True, "save": result}

    async def download_web_save_vault(self, save_id: str = "", target_path: str = "") -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                result = await client.download_save(str(save_id or ""), str(target_path or ""))
            except Exception as exc:
                return {"ok": False, "message": self._web_error_message(exc)}
            return {"ok": True, "download": result}

    async def delete_web_save_vault(self, save_id: str = "") -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                result = await client.delete_save(str(save_id or ""))
            except Exception as exc:
                return {"ok": False, "message": self._web_error_message(exc)}
            return {"ok": True, "deleted": result}

    async def list_web_save_vault(self, game_id: str = "") -> Dict[str, Any]:
        async with self._web_account_lock():
            client = self._get_web_sync_client()
            try:
                items = await client.list_saves(web_save_game_id(game_id))
            except Exception as exc:
                return {"ok": False, "items": [], "message": self._web_error_message(exc)}
            return {"ok": True, "items": list(items or []), "web_game_id": web_save_game_id(game_id)}

    def _build_save_vault_zip(self, game_id: str, snapshot_id: str) -> Dict[str, Any]:
        import save_vault  # local import keeps module cheap

        target = str(game_id or "").strip()
        snapshot_id = str(snapshot_id or "").strip()
        if not target or not snapshot_id:
            raise ValueError("game_id/snapshot_id 不能为空")
        root = self._save_vault_root()  # type: ignore[attr-defined]
        info = save_vault.get_snapshot(root, target, snapshot_id)
        if info is None:
            raise ValueError("存档快照不存在")
        manifest = info.get("manifest") if isinstance(info.get("manifest"), dict) else {}
        base = str(manifest.get("base") or "").strip()
        if not base or not os.path.isdir(base):
            raise ValueError("存档快照缺少可读取的基准目录")
        entries = info.get("files") if isinstance(info.get("files"), list) else []
        temp_dir = tempfile.mkdtemp(prefix="freedeckcy-web-save-")
        zip_path = os.path.join(temp_dir, f"{web_save_game_id(target)}-{int(time.time())}.zip")
        file_count = 0
        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                meta = {
                    "format": "freedeckCY-save-vault-v1",
                    "game_id": target,
                    "platform": str(manifest.get("record", {}).get("platform") or "pc"),
                    "base": base,
                    "created_at": int(time.time()),
                    "files": [],
                }
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    relative = str(entry.get("path") or "").strip()
                    if not relative:
                        continue
                    source = _safe_join(base, relative)
                    if not os.path.isfile(source) or os.path.islink(source):
                        continue
                    size = os.path.getsize(source)
                    archive.write(source, relative)
                    meta["files"].append({"path": relative, "size_bytes": size})
                    file_count += 1
                archive.writestr("freedeckcy-save-vault.json", json.dumps(meta, ensure_ascii=False, indent=2))
            if os.path.getsize(zip_path) > MAX_SAVE_ZIP_BYTES:
                raise ValueError("存档 zip 超过 64MB，暂不能上传")
        except Exception:
            try:
                import shutil
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass
            raise
        return {"zip_path": zip_path, "temp_dir": temp_dir, "file_count": file_count, "manifest": meta}

    async def upload_web_save_vault_snapshot(self, game_id: str = "", snapshot_id: str = "") -> Dict[str, Any]:
        target = str(game_id or "").strip()
        if not target:
            return {"ok": False, "message": "game_id 不能为空"}
        try:
            bundle = await asyncio.to_thread(self._build_save_vault_zip, target, snapshot_id)
        except Exception as exc:
            return {"ok": False, "message": str(exc)}
        try:
            record = self._find_installed_record(game_id=target)  # type: ignore[attr-defined]
            platform_value = str(manifest_platform(bundle) or "pc")
            result = await self.upload_web_save_vault(
                game_id=target,
                platform=platform_value,
                zip_path=bundle["zip_path"],
            )
            if not result.get("ok"):
                return result
            return {
                "ok": True,
                "save": result.get("save"),
                "file_count": bundle.get("file_count"),
                "web_game_id": web_save_game_id(target),
                "record": {"game_id": target, "game_title": getattr(record, "game_title", "") if record else ""},
            }
        finally:
            try:
                import shutil
                shutil.rmtree(bundle["temp_dir"], ignore_errors=True)
            except Exception:
                pass

    async def _web_save_override_roots(self, game_id: str, record: Any) -> List[str]:
        """读取测试/接线显式白名单（``_web_save_restore_allowed_roots`` 属性）。"""
        raw = getattr(self, "_web_save_restore_allowed_roots", None)
        if raw is None:
            return []
        try:
            value = raw(game_id, record) if callable(raw) else raw
            if inspect.isawaitable(value):
                value = await value
        except Exception:
            return []
        if isinstance(value, (str, bytes, os.PathLike)):
            value = [value]
        try:
            items = list(value or [])
        except TypeError:
            items = []
        roots: List[str] = []
        for item in items:
            path = _real_path(item)
            if path and (not os.path.exists(path) or os.path.isdir(path)):
                roots.append(path)
        return _dedupe_roots(roots)

    @staticmethod
    def _extract_discovered_paths(result: Any) -> List[str]:
        """兼容 ``_discover_save_source_paths`` 的 (paths, strategy, diagnostics) 返回。"""
        if isinstance(result, tuple) and result:
            first = result[0]
            if isinstance(first, (list, tuple)):
                return [str(item) for item in first if str(item or "").strip()]
        if isinstance(result, (list, tuple)):
            return [str(item) for item in result if str(item or "").strip()]
        return []

    async def _web_save_current_roots(self, game_id: str, record: Any = None) -> Dict[str, Any]:
        """解析当前设备该游戏的存档候选根（恢复目标白名单来源）。

        ``manifest.base`` 从不进入候选，避免把源设备绝对路径当恢复目标；
        候选仅来自：显式测试/接线白名单、当前设备发现的存档目录、安装目录常见存档子目录。
        """
        override = await self._web_save_override_roots(game_id, record)
        source_paths: List[str] = []
        discover = getattr(self, "_discover_save_source_paths", None)
        if callable(discover) and record is not None:
            try:
                discovered_result = discover(record)
                if inspect.isawaitable(discovered_result):
                    discovered_result = await discovered_result
                source_paths = self._extract_discovered_paths(discovered_result)
            except Exception:
                source_paths = []
        discovered = _dedupe_roots(_roots_from_source_paths(source_paths))
        current_base = ""
        if source_paths:
            flatten = getattr(self, "_flatten_save_source_paths", None)
            build = getattr(self, "_build_save_vault_entries", None)
            if callable(flatten) and callable(build):
                try:
                    files, _flatten_diag = await asyncio.to_thread(flatten, source_paths)
                    _entries, base, _entries_diag = await asyncio.to_thread(build, files)
                    base_real = _real_path(base)
                    if base_real and os.path.isdir(base_real):
                        current_base = base_real
                except Exception:
                    current_base = ""
            if not current_base:
                dirs = _roots_from_source_paths(source_paths)
                if len(dirs) == 1:
                    current_base = dirs[0]
                elif dirs:
                    try:
                        current_base = _real_path(os.path.commonpath(dirs))
                    except (OSError, ValueError):
                        current_base = ""
        potential: List[str] = []
        install_path = _real_path(getattr(record, "install_path", "") if record is not None else "")
        if install_path and os.path.isdir(install_path):
            for name in SAVE_RESTORE_FALLBACK_SUBDIRS:
                candidate = os.path.join(install_path, name)
                if _is_dir_or_absent(candidate):
                    potential.append(candidate)
        return {
            "current_base": current_base,
            "discovered": discovered,
            "override": override,
            "potential": _dedupe_roots(potential),
        }

    def _web_save_roots_sync(self, game_id: str, record: Any) -> Dict[str, Any]:
        """同步入口（直接调用 ``_restore_save_zip`` 时使用）。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                return asyncio.run(self._web_save_current_roots(game_id, record))
            except Exception:
                pass
        # 运行中的事件循环内无法同步等待发现逻辑：退化为显式白名单 + 安装目录候选。
        override: List[str] = []
        raw = getattr(self, "_web_save_restore_allowed_roots", None)
        if raw is not None and not callable(raw):
            if isinstance(raw, (str, bytes, os.PathLike)):
                raw = [raw]
            try:
                override = _dedupe_roots(list(raw or []))
            except TypeError:
                override = []
        potential: List[str] = []
        install_path = _real_path(getattr(record, "install_path", "") if record is not None else "")
        if install_path and os.path.isdir(install_path):
            for name in SAVE_RESTORE_FALLBACK_SUBDIRS:
                candidate = os.path.join(install_path, name)
                if _is_dir_or_absent(candidate):
                    potential.append(candidate)
        return {
            "current_base": "",
            "discovered": [],
            "override": override,
            "potential": _dedupe_roots(potential),
        }

    def _augment_roots_with_compat(
        self,
        game_id: str,
        record: Any,
        manifest_base: str,
        rel_paths: Sequence[str],
        potential: Sequence[str],
    ) -> List[str]:
        """复用云存档路径域：把源设备 Proton 相对路径映射到当前设备 compat 前缀。"""
        roots = list(potential or [])
        if record is None or not manifest_base:
            return _dedupe_roots(roots)
        extract = getattr(self, "_extract_proton_relative_path", None)
        resolve_compat = getattr(self, "_resolve_current_compat_user_dir", None)
        if not (callable(extract) and callable(resolve_compat)):
            return _dedupe_roots(roots)
        try:
            compat_dir = _real_path(resolve_compat(game_id))
        except Exception:
            compat_dir = ""
        if not compat_dir or not os.path.isdir(compat_dir):
            return _dedupe_roots(roots)
        relative = ""
        try:
            relative = str(
                extract(
                    source_path=manifest_base,
                    archive_rel_path=(list(rel_paths)[0] if rel_paths else ""),
                )
                or ""
            )
        except Exception:
            relative = ""
        if relative:
            parts = [
                part
                for part in relative.replace("\\", "/").split("/")
                if part and part not in (".", "..")
            ]
            if parts:
                inferred = _real_path(os.path.join(compat_dir, *parts))
                if inferred and _is_dir_or_absent(inferred) and _is_within_root(inferred, compat_dir):
                    roots.append(inferred)
        return _dedupe_roots(roots)

    def _resolve_web_save_target_root(
        self,
        *,
        requested_target: str,
        manifest_base: str,
        rel_paths: Sequence[str],
        current_base: str,
        discovered: Sequence[str],
        override: Sequence[str],
        potential: Sequence[str],
        allowed_explicit: Sequence[str],
        allowed_default: Sequence[str],
    ) -> str:
        """解析恢复目标根；显式 target_root 必须落在当前设备允许的存档根内。"""
        requested = str(requested_target or "").strip()
        if requested:
            expanded = os.path.expanduser(requested)
            if not os.path.isabs(expanded):
                raise ValueError("target_root 必须是绝对路径")
            target = _real_path(expanded)
            if not target:
                raise ValueError(f"target_root 无效: {requested!r}")
            if not allowed_explicit:
                raise ValueError("当前设备没有可用的存档目录，无法校验 target_root")
            if not _is_within_any(target, allowed_explicit):
                raise ValueError("target_root 不在当前设备该游戏的允许存档目录内")
            if os.path.exists(target) and not os.path.isdir(target):
                raise ValueError(f"target_root 不是目录: {target}")
            return target

        candidates = _dedupe_roots(
            ([current_base] if current_base else [])
            + list(override)
            + list(discovered)
            + list(potential)
        )
        if not candidates:
            raise ValueError(
                "无法确定当前设备的存档目录，请先安装并运行一次游戏，或显式传入 target_root"
            )
        discovered_set = set(discovered)
        override_set = set(override)
        best: Optional[Tuple[Tuple[int, int, int, int, int], str, int, int, bool]] = None
        for index, root in enumerate(candidates):
            analog, match_len = _base_analog_for_root(manifest_base, root)
            destinations: List[str] = []
            try:
                for relative in rel_paths:
                    destinations.append(_safe_join(analog, relative))
            except ValueError:
                continue
            if not all(_is_within_any(destination, allowed_default) for destination in destinations):
                continue
            hits = sum(1 for destination in destinations if os.path.isfile(destination))
            is_current = bool(current_base and root == current_base)
            is_existing = bool(root in discovered_set or root in override_set)
            score = (hits, match_len, 1 if is_current else 0, 1 if is_existing else 0, -index)
            if best is None or score > best[0]:
                best = (score, analog, match_len, hits, is_current)
        if best is None:
            raise ValueError("无法将云端存档映射到当前设备允许的存档目录")
        _score, target, match_len, hits, is_current = best
        if not is_current and match_len == 0 and hits == 0 and len(candidates) > 1 and manifest_base:
            raise ValueError("无法将云端存档映射到当前设备存档目录（manifest.base 与候选目录不匹配）")
        return target

    async def restore_web_save_vault(self, game_id: str = "", save_id: str = "", target_root: str = "") -> Dict[str, Any]:
        target = str(game_id or "").strip()
        save_id = str(save_id or "").strip()
        if not target or not save_id:
            return {"ok": False, "message": "game_id/save_id 不能为空"}
        temp_dir = tempfile.mkdtemp(prefix="freedeckcy-web-restore-")
        zip_path = os.path.join(temp_dir, "save.zip")
        try:
            download = await self.download_web_save_vault(save_id=save_id, target_path=zip_path)
            if not download.get("ok"):
                return download
            try:
                record = self._find_installed_record(game_id=target)  # type: ignore[attr-defined]
            except Exception:
                record = None
            roots_info = await self._web_save_current_roots(target, record)
            result = await asyncio.to_thread(
                self._restore_save_zip,
                zip_path,
                target,
                target_root,
                temp_dir,
                roots_info=roots_info,
            )
            return result
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _restore_save_zip(
        self,
        zip_path: str,
        game_id: str,
        target_root: str,
        work_dir: str,
        *,
        roots_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """安全恢复云端存档 zip：不信任 manifest.base，限制解压规模并保留备份。"""
        target_game_id = str(game_id or "").strip()
        if not target_game_id:
            raise ValueError("game_id 不能为空")
        try:
            record = self._find_installed_record(game_id=target_game_id)  # type: ignore[attr-defined]
        except Exception:
            record = None
        record_game_id = str(getattr(record, "game_id", "") or "").strip()
        if not isinstance(roots_info, dict):
            roots_info = self._web_save_roots_sync(target_game_id, record)
        extract_dir = os.path.join(str(work_dir or tempfile.mkdtemp(prefix="freedeckcy-restore-")), "unzipped")
        os.makedirs(extract_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(zip_path) as archive:
                members = _inspect_save_zip(archive)
                manifest_info = members.get(SAVE_VAULT_MANIFEST_NAME)
                if manifest_info is None:
                    raise ValueError("云端存档包缺少存档清单")
                if manifest_info.is_dir():
                    raise ValueError("云端存档包清单路径不是文件")
                manifest = _read_save_zip_manifest(archive, manifest_info)
                _validate_manifest_game_id(manifest, target_game_id, record_game_id)
                rel_paths = _manifest_relative_paths(manifest)
                manifest_base = str(manifest.get("base") or "").strip()

                override = _dedupe_roots(roots_info.get("override") or [])
                discovered = _dedupe_roots(roots_info.get("discovered") or [])
                potential = self._augment_roots_with_compat(
                    target_game_id,
                    record,
                    manifest_base,
                    rel_paths,
                    _dedupe_roots(roots_info.get("potential") or []),
                )
                current_base = _real_path(roots_info.get("current_base"))
                if current_base and not os.path.isdir(current_base):
                    current_base = ""
                allowed_explicit = _dedupe_roots(override + discovered + potential)
                if current_base and any(_is_within_root(current_base, root) for root in allowed_explicit):
                    allowed_explicit = _dedupe_roots(allowed_explicit + [current_base])
                allowed_default = _dedupe_roots(
                    ([current_base] if current_base else []) + allowed_explicit
                )
                target = self._resolve_web_save_target_root(
                    requested_target=str(target_root or "").strip(),
                    manifest_base=manifest_base,
                    rel_paths=rel_paths,
                    current_base=current_base,
                    discovered=discovered,
                    override=override,
                    potential=potential,
                    allowed_explicit=allowed_explicit,
                    allowed_default=allowed_default,
                )

                # 只解压清单列出的文件；解压前已检查条目数/声明大小/路径穿越/符号链接。
                _extract_manifest_files(archive, members, rel_paths, extract_dir)

                # 先完整校验所有目标路径，再统一备份/落盘，避免校验失败留下半套文件。
                plan: List[Tuple[str, str]] = []
                planned_paths: set = set()
                for relative in rel_paths:
                    source = _safe_join(extract_dir, relative)
                    if not os.path.isfile(source):
                        raise ValueError(f"云端存档包缺少清单列出的文件: {relative}")
                    destination = _safe_join(target, relative)
                    if not _is_within_root(destination, target) or not _is_within_any(destination, allowed_default):
                        raise ValueError(f"存档恢复目标越界: {relative}")
                    if os.path.islink(destination):
                        raise ValueError(f"恢复目标路径是符号链接，已拒绝: {relative}")
                    if os.path.exists(destination) and not os.path.isfile(destination):
                        raise ValueError(f"恢复目标路径已被非文件占用: {relative}")
                    parent = os.path.dirname(destination)
                    while parent and parent != target and _is_within_root(parent, target):
                        if os.path.exists(parent) and not os.path.isdir(parent):
                            raise ValueError(f"恢复目标父路径已被文件占用: {relative}")
                        if parent in planned_paths:
                            raise ValueError(f"恢复目标路径与其它文件冲突: {relative}")
                        parent = os.path.dirname(parent)
                    if any(existing.startswith(destination + os.sep) for existing in planned_paths):
                        raise ValueError(f"恢复目标路径与其它文件冲突: {relative}")
                    planned_paths.add(destination)
                    plan.append((source, destination))

                restored = 0
                backups: List[str] = []
                stamp = time.strftime("%Y%m%d-%H%M%S")
                if plan:
                    os.makedirs(target, exist_ok=True)
                for source, destination in plan:
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    if os.path.isfile(destination):
                        backup = _unique_backup_path(destination, stamp)
                        os.replace(destination, backup)
                        backups.append(backup)
                    os.replace(source, destination)
                    restored += 1
        except zipfile.BadZipFile as exc:
            raise ValueError("云端存档包损坏或不是有效 zip") from exc
        return {
            "ok": True,
            "restored": restored,
            "backups": backups,
            "base": target,
            "game_id": target_game_id,
            "save_id": os.path.basename(zip_path),
        }


def manifest_platform(bundle: Dict[str, Any]) -> str:
    manifest = bundle.get("manifest") if isinstance(bundle.get("manifest"), dict) else {}
    return str(manifest.get("platform") or "pc")


# Backward-compatible aliases for the initial stub API.
WebAccountFlowMixin.upload_save_vault = WebAccountFlowMixin.upload_web_save_vault
WebAccountFlowMixin.download_save_vault = WebAccountFlowMixin.download_web_save_vault
WebAccountFlowMixin.delete_save_vault = WebAccountFlowMixin.delete_web_save_vault
