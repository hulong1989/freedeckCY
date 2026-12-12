# web_account_flow.py - freedeckCY Web 账号与云存档接入
#
# 说明：
# - 该模块负责插件侧 Web 账号会话、游戏级 Save Vault 上传/恢复。
# - 真正联网逻辑在 web_sync_client；token 持久化到 state 根目录独立文件。
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform as _platform
import re
import tempfile
import time
import zipfile
from typing import Any, Dict, List, Optional

from web_sync_client import DEFAULT_BASE_URL, WebSyncClient, WebSyncError

WEB_SYNC_BASE_URL = (os.environ.get("FREEDECKCY_WEB_BASE", "") or DEFAULT_BASE_URL).rstrip("/")
WEB_ACCOUNT_FILENAME = "web_account.json"
WEB_SAVE_GAME_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_SAVE_ZIP_BYTES = 64 * 1024 * 1024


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
            result = await asyncio.to_thread(self._restore_save_zip, zip_path, target, target_root, temp_dir)
            return result
        finally:
            try:
                import shutil
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    def _restore_save_zip(self, zip_path: str, game_id: str, target_root: str, work_dir: str) -> Dict[str, Any]:
        extract_dir = os.path.join(work_dir, "unzipped")
        os.makedirs(extract_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            if any(name.startswith("/") or ".." in name.replace("\\", "/").split("/") for name in names):
                raise ValueError("云端存档包路径非法")
            archive.extractall(extract_dir)
        manifest_path = os.path.join(extract_dir, "freedeckcy-save-vault.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        files = manifest.get("files") if isinstance(manifest.get("files"), list) else []
        base = str(target_root or manifest.get("base") or "").strip()
        if not base:
            record = self._find_installed_record(game_id=game_id)  # type: ignore[attr-defined]
            base = str(getattr(record, "install_path", "") or "").strip()
        if not base:
            raise ValueError("无法确定恢复目标目录")
        base = os.path.realpath(base)
        os.makedirs(base, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        restored = 0
        backups: List[str] = []
        for item in files:
            if not isinstance(item, dict):
                continue
            relative = str(item.get("path") or "").strip()
            if not relative:
                continue
            source = _safe_join(extract_dir, relative)
            if not os.path.isfile(source):
                continue
            destination = _safe_join(base, relative)
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            if os.path.isfile(destination):
                backup = f"{destination}.freedeckcy-bak-{stamp}"
                os.replace(destination, backup)
                backups.append(backup)
            os.replace(source, destination)
            restored += 1
        return {"ok": True, "restored": restored, "backups": backups, "base": base, "game_id": game_id, "save_id": os.path.basename(zip_path)}


def manifest_platform(bundle: Dict[str, Any]) -> str:
    manifest = bundle.get("manifest") if isinstance(bundle.get("manifest"), dict) else {}
    return str(manifest.get("platform") or "pc")


# Backward-compatible aliases for the initial stub API.
WebAccountFlowMixin.upload_save_vault = WebAccountFlowMixin.upload_web_save_vault
WebAccountFlowMixin.download_save_vault = WebAccountFlowMixin.download_web_save_vault
WebAccountFlowMixin.delete_save_vault = WebAccountFlowMixin.delete_web_save_vault
