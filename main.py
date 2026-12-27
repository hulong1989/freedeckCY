# main.py - FreedeckCY 插件入口
#
# 只保留天翼下载与本地网页服务所需能力。

import asyncio
import base64
import os
import shutil
import subprocess
from typing import Any, Dict, List

import decky

import catalog_health_client
import config
import server_manager
from runtime_user import resolve_runtime_user
from tianyi_service import COMMUNITY_BANNED_MESSAGE, LocalWebNotReadyError, TianyiService


# 天翼原生扫码：用 login_flow 原始 stage（running/completed/failed/stopped/idle）归一成
# QAM QrLoginPanel 消费的 stage（waiting/scanned/success/expired/failed/idle）。
# 只加 wrapper，不改 login_flow 与本地 HTTP 桥接页依赖的原始协议。
TIANYI_QR_IMAGE_START_TIMEOUT_SECONDS = 8.0
_TIANYI_QR_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_TIANYI_QR_SCANNED_REASONS = frozenset(
    {"await_confirm", "scanned", "scanned_wait_confirm", "confirm_on_phone"}
)
_TIANYI_QR_EXPIRED_REASONS = frozenset({"qr_expired", "expired", "qr_timeout"})
_TIANYI_QR_STOPPED_STAGES = frozenset({"stopped", "cancelled", "canceled"})


def _tianyi_qr_image_mime(body: bytes, declared: str = "") -> str:
    """识别二维码图片 MIME；限制为位图，避免把任意内容拼进 data URL / ``<img>``。"""
    raw = bytes(body or b"")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    declared_main = str(declared or "").split(";", 1)[0].strip().lower()
    if declared_main in _TIANYI_QR_IMAGE_MIMES:
        return declared_main
    return ""


def _tianyi_qr_data_url(body: bytes, content_type: str = "") -> str:
    """把二维码图片二进制转成 data URL；非位图/空图返回空串。"""
    raw = bytes(body or b"")
    mime = _tianyi_qr_image_mime(raw, content_type)
    if not raw or not mime:
        return ""
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _normalize_tianyi_qr_payload(data: Any) -> Dict[str, Any]:
    """把 login_flow 原始扫码状态归一成 QAM QrLoginPanel 可消费的 stage。

    原始协议：stage=running + reason=waiting_scan / await_confirm、completed、
    failed(reason=qr_expired/...)、stopped、idle；这里不改 login_flow，只在 RPC 出口归一。
    """
    payload: Dict[str, Any] = dict(data) if isinstance(data, dict) else {}
    raw_stage = str(payload.get("stage") or "idle").strip() or "idle"
    reason = str(payload.get("reason") or "").strip()
    if raw_stage == "running":
        stage = "scanned" if reason in _TIANYI_QR_SCANNED_REASONS else "waiting"
    elif raw_stage == "completed":
        stage = "success"
    elif raw_stage == "failed":
        stage = "expired" if reason in _TIANYI_QR_EXPIRED_REASONS else "failed"
    elif raw_stage in _TIANYI_QR_STOPPED_STAGES:
        stage = "idle"
    elif raw_stage == "waiting" and reason in _TIANYI_QR_SCANNED_REASONS:
        stage = "scanned"
    else:
        # 已归一的 waiting/scanned/success/expired/denied/failed/idle 与未知值原样保留。
        stage = raw_stage

    payload["stage"] = stage
    payload["backend_stage"] = raw_stage
    payload["reason"] = reason
    account = str(payload.get("account") or payload.get("user_account") or "").strip()
    if account:
        payload["account"] = account
    return payload


class Plugin:
    """FreedeckCY 主插件类。"""

    # 本地 HTTP 服务状态
    server_running = False
    server_host = config.DEFAULT_SERVER_HOST
    server_port = config.DEFAULT_SERVER_PORT
    app = None
    runner = None
    site = None

    # 目录状态
    downloads_dir = config.DOWNLOADS_DIR
    decky_send_dir = config.DECKY_SEND_DIR

    # 业务服务
    tianyi_service = None

    # 设置键
    SETTINGS_KEY = config.SETTINGS_KEY
    SETTING_RUNNING = config.SETTING_RUNNING
    SETTING_PORT = config.SETTING_PORT
    SETTING_DOWNLOAD_DIR = config.SETTING_DOWNLOAD_DIR

    async def _main(self):
        """插件主循环。"""
        decky.logger.info("FreedeckCY plugin initialized")
        config.logger.info("FreedeckCY plugin initialized")

        os.makedirs(self.decky_send_dir, exist_ok=True)
        os.makedirs(self.downloads_dir, exist_ok=True)

        await server_manager.load_settings(self)
        server_manager.ensure_download_dir(self)

        self.tianyi_service = TianyiService(self)
        await self.tianyi_service.initialize()

        # 按上次保存的状态恢复本地服务。
        if bool(self.server_running):
            start_result = await server_manager.start_server(self, self.server_port)
            if start_result.get("status") != "success":
                decky.logger.error(
                    "Failed to restore local server: %s",
                    start_result.get("message", "unknown error"),
                )
                self.server_running = False
                await server_manager.save_settings(self)

        # 启动后先跑一次维护：续传上次的下载、补做中断的安装。
        try:
            await self.tianyi_service.maintenance_tick()
        except Exception as exc:
            decky.logger.error("Initial maintenance tick failed: %s", exc)
            config.logger.exception("Initial maintenance tick failed: %s", exc)

        while True:
            await asyncio.sleep(config.MAINTENANCE_INTERVAL_SECONDS)
            # 后台推进下载/安装：不依赖 Decky 面板是否打开，
            # 下载完成、插件重启、解压中断后都能继续。
            service = self.tianyi_service
            if service is None:
                continue
            try:
                await service.maintenance_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                decky.logger.error("FreedeckCY maintenance tick failed: %s", exc)
                config.logger.exception("Maintenance tick failed: %s", exc)

    async def restart_steam(self) -> dict:
        """重启 Steam 客户端（优先 Steam 客户端 API 不可用时的后端兜底）。"""
        try:
            data = await asyncio.to_thread(self._restart_steam_best_effort)
            return {"status": "success", "data": data}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            config.logger.warning("restart_steam failed: %s", exc)
            return {"status": "error", "message": str(exc), "data": {}}

    async def clear_steam_restart_pending(self) -> dict:
        """清除「安装完成，重启 Steam」提示。"""
        try:
            service = self._get_tianyi_service()
            data = service.clear_steam_restart_pending()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    def _restart_steam_best_effort(self) -> dict:
        """重启 SteamOS 的 steam-launcher.service，必要时切到桌面用户会话。"""
        target = resolve_runtime_user()
        target_user = str(target.get("name", "") or "deck").strip() or "deck"
        target_uid = max(0, int(target.get("uid", os.getuid()) or os.getuid()))
        target_home = str(target.get("home", "") or os.path.expanduser("~")).strip() or os.path.expanduser("~")
        current_uid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()
        systemctl = shutil.which("systemctl") or "/usr/bin/systemctl"
        if not os.path.isfile(systemctl):
            raise RuntimeError("找不到 systemctl，无法自动重启 Steam")

        user_env = os.environ.copy()
        user_env.update(
            {
                "HOME": target_home,
                "USER": target_user,
                "LOGNAME": target_user,
                "XDG_RUNTIME_DIR": f"/run/user/{target_uid}",
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{target_uid}/bus",
                "PATH": user_env.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            }
        )
        attempts: List[Dict[str, Any]] = []

        def _run(command: List[str], env: Dict[str, str], label: str) -> bool:
            try:
                completed = subprocess.run(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=15,
                    env=env,
                    text=True,
                )
            except Exception as exc:
                attempts.append({"method": label, "command": command, "error": str(exc)})
                return False
            output = str(completed.stdout or "").strip()
            if completed.returncode == 0:
                return True
            attempts.append(
                {
                    "method": label,
                    "command": command,
                    "error": output[:300] or f"exit={completed.returncode}",
                }
            )
            return False

        if current_uid == target_uid or current_uid != 0:
            if _run(
                [systemctl, "--user", "restart", "steam-launcher.service"],
                user_env,
                "systemctl-user",
            ):
                return {"ok": True, "method": "systemctl-user", "user": target_user, "uid": target_uid}
        else:
            env_command = [
                "env",
                f"HOME={target_home}",
                f"USER={target_user}",
                f"LOGNAME={target_user}",
                f"XDG_RUNTIME_DIR=/run/user/{target_uid}",
                f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{target_uid}/bus",
                f"PATH={user_env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
                systemctl,
                "--user",
                "restart",
                "steam-launcher.service",
            ]
            runuser = shutil.which("runuser") or "/usr/sbin/runuser"
            if os.path.isfile(runuser) and _run(
                [runuser, "-u", target_user, "--", *env_command],
                os.environ.copy(),
                "runuser-systemctl-user",
            ):
                return {"ok": True, "method": "runuser", "user": target_user, "uid": target_uid}
            sudo = shutil.which("sudo") or "/usr/bin/sudo"
            if os.path.isfile(sudo) and _run(
                [sudo, "-u", target_user, *env_command],
                os.environ.copy(),
                "sudo-systemctl-user",
            ):
                return {"ok": True, "method": "sudo", "user": target_user, "uid": target_uid}

        if not attempts:
            raise RuntimeError("没有可用的重启方式：runuser/sudo/systemctl 均不可用")
        detail = "；".join(
            f"{item.get('method')}: {item.get('error')}" for item in attempts[-3:]
        )
        raise RuntimeError(f"重启 Steam 失败（{detail}）")

    async def _unload(self):
        """插件卸载时清理服务。"""
        decky.logger.info("Unloading FreedeckCY plugin")

        try:
            await server_manager.stop_server(self)
        except Exception as exc:
            decky.logger.error(f"Stop server failed: {exc}")

        if self.tianyi_service is not None:
            try:
                await self.tianyi_service.shutdown()
            except Exception as exc:
                decky.logger.error(f"Stop Tianyi service failed: {exc}")
            self.tianyi_service = None

    async def _uninstall(self):
        """插件卸载钩子。"""
        decky.logger.info("Uninstalling FreedeckCY plugin")

    # ------------------------- 本地服务接口 -------------------------

    async def start_server(self, port: int = config.DEFAULT_SERVER_PORT) -> dict:
        """启动本地网页服务。"""
        return await server_manager.start_server(self, port)

    async def stop_server(self) -> dict:
        """停止本地网页服务。"""
        return await server_manager.stop_server(self)

    async def get_server_status(self) -> dict:
        """获取本地网页服务状态。"""
        return await server_manager.get_server_status(self)

    async def set_download_dir(self, path: str) -> dict:
        """更新下载目录并持久化。"""
        try:
            if not isinstance(path, str) or not path.strip():
                return {"status": "error", "message": "无效的目录路径"}

            resolved = os.path.realpath(os.path.expanduser(path.strip()))
            if not resolved:
                return {"status": "error", "message": "无效的目录路径"}
            if os.path.exists(resolved) and not os.path.isdir(resolved):
                return {"status": "error", "message": "目标路径不是文件夹"}

            os.makedirs(resolved, exist_ok=True)
            self.downloads_dir = resolved
            await server_manager.save_settings(self)
            return {"status": "success", "path": self.downloads_dir}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    # ------------------------- 天翼业务接口 -------------------------

    def _get_tianyi_service(self) -> TianyiService:
        """获取已初始化的天翼服务实例。"""
        if self.tianyi_service is None:
            raise RuntimeError("天翼服务未初始化")
        return self.tianyi_service

    async def get_tianyi_panel_state(
        self,
        payload=None,
        poll_mode: str = "",
        visible: bool = True,
        has_focus: bool = True,
    ) -> dict:
        """Decky 主面板状态。"""
        try:
            request_context = {}
            if isinstance(payload, dict):
                request_context.update(payload)
            if poll_mode and "poll_mode" not in request_context:
                request_context["poll_mode"] = poll_mode
            if "visible" not in request_context:
                request_context["visible"] = bool(visible)
            if "has_focus" not in request_context:
                request_context["has_focus"] = bool(has_focus)
            data = await self._get_tianyi_service().get_panel_state(request_context=request_context)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_task_center(self, payload=None, recent_limit: int = 20) -> dict:
        """原生任务中心：聚合任务统计、分类列表与最近任务。"""
        try:
            if isinstance(payload, dict):
                recent_limit = payload.get("recent_limit", recent_limit)
            try:
                recent_limit = int(recent_limit)
            except (TypeError, ValueError):
                recent_limit = 20
            data = await self._get_tianyi_service().get_task_center(recent_limit=recent_limit)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_library_url(self) -> dict:
        """本地游戏库页面地址。"""
        try:
            url = await self._get_tianyi_service().get_library_url()
            return {"status": "success", "url": url}
        except LocalWebNotReadyError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "url": "",
                "reason": exc.reason,
                "diagnostics": exc.diagnostics,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "url": ""}

    async def get_tianyi_login_url(self) -> dict:
        """天翼登录页地址。"""
        try:
            url = await self._get_tianyi_service().get_login_url()
            return {"status": "success", "url": url}
        except LocalWebNotReadyError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "url": "",
                "reason": exc.reason,
                "diagnostics": exc.diagnostics,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "url": ""}

    async def clear_tianyi_login(self) -> dict:
        """清理天翼登录态。"""
        try:
            data = await self._get_tianyi_service().clear_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def start_tianyi_qr_login(self, payload=None) -> dict:
        """天翼云盘原生扫码：启动登录会话并返回 QAM 面板可用的状态（含二维码 base64）。"""
        try:
            service = self._get_tianyi_service()
            data = await service.start_qr_login()
            normalized = _normalize_tianyi_qr_payload(data)
            session_id = str(normalized.get("session_id") or "").strip()
            if session_id and normalized.get("stage") in {"waiting", "scanned"}:
                # 本地 HTTP 桥接的 /qr/image 相对地址在 QAM 内不可直接加载；
                # 这里顺手把图片读成 data URL（失败不阻断会话，前端会再调 image RPC）。
                try:
                    body, content_type = await asyncio.wait_for(
                        service.get_qr_login_image(session_id=session_id),
                        timeout=TIANYI_QR_IMAGE_START_TIMEOUT_SECONDS,
                    )
                    data_url = _tianyi_qr_data_url(body, content_type)
                    if data_url:
                        normalized["qr_data_url"] = data_url
                except Exception as exc:
                    normalized["image_error"] = str(exc)
            message = str(normalized.get("message") or "")
            return {"status": "success", "message": message, "data": normalized}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def poll_tianyi_qr_login(self, payload=None, session_id: str = "") -> dict:
        """轮询天翼云盘扫码状态；返回归一化 stage（waiting/scanned/success/expired/failed/idle）。"""
        try:
            if isinstance(payload, dict):
                session_id = str(payload.get("session_id", session_id) or "")
            data = await self._get_tianyi_service().poll_qr_login(session_id=session_id)
            normalized = _normalize_tianyi_qr_payload(data)
            return {
                "status": "success",
                "message": str(normalized.get("message") or ""),
                "data": normalized,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_qr_login_state(self, payload=None) -> dict:
        """读取天翼云盘扫码会话当前状态（不触发轮询；用于恢复/诊断）。"""
        try:
            data = await self._get_tianyi_service().get_qr_login_state()
            normalized = _normalize_tianyi_qr_payload(data)
            return {
                "status": "success",
                "message": str(normalized.get("message") or ""),
                "data": normalized,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def stop_tianyi_qr_login(self, payload=None, session_id: str = "") -> dict:
        """取消天翼云盘扫码会话（幂等；只影响匹配的 session_id）。"""
        try:
            if isinstance(payload, dict):
                session_id = str(payload.get("session_id", session_id) or "")
            data = await self._get_tianyi_service().stop_qr_login(session_id=session_id)
            normalized = _normalize_tianyi_qr_payload(data)
            return {
                "status": "success",
                "message": str(normalized.get("message") or ""),
                "data": normalized,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_qr_login_image(self, payload=None, session_id: str = "") -> dict:
        """取天翼扫码二维码图片（base64 data URL）；不依赖本地 HTTP 服务，QAM 内可直接显示。"""
        try:
            if isinstance(payload, dict):
                session_id = str(payload.get("session_id", session_id) or "")
            body, content_type = await self._get_tianyi_service().get_qr_login_image(
                session_id=session_id
            )
            mime = _tianyi_qr_image_mime(body, content_type)
            data_url = _tianyi_qr_data_url(body, content_type)
            if not data_url or not mime:
                raise RuntimeError("二维码图片格式不支持或内容为空，请刷新二维码")
            return {
                "status": "success",
                "data": {
                    "data_url": data_url,
                    "content_type": mime,
                    "size": len(bytes(body or b"")),
                },
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def check_tianyi_login_health(self, payload=None) -> dict:
        """在线校验天翼云盘登录态（只返回账号摘要，不返回 Cookie）。"""
        try:
            ok, account, message = await self._get_tianyi_service().check_login_state()
            data = {
                "ok": bool(ok),
                "logged_in": bool(ok),
                "user_account": str(account or ""),
                "message": str(message or ""),
            }
            return {"status": "success", "message": data["message"], "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def check_baidu_web_health(self) -> dict:
        """检查百度网页登录健康状态。"""
        try:
            data = await self._get_tianyi_service().check_baidu_web_login_health()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def start_baidu_qr_login(self) -> dict:
        """百度网页版扫码登录：获取二维码。"""
        try:
            data = await self._get_tianyi_service().start_baidu_qr_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def poll_baidu_qr_login(self) -> dict:
        """轮询百度扫码状态。"""
        try:
            data = await self._get_tianyi_service().poll_baidu_qr_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def cancel_baidu_qr_login(self) -> dict:
        try:
            data = await self._get_tianyi_service().cancel_baidu_qr_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def clear_baidu_login(self) -> dict:
        try:
            data = await self._get_tianyi_service().clear_baidu_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_baidu_openapi_authorize_url(self) -> dict:
        """百度网盘开放平台授权链接。"""
        try:
            data = await self._get_tianyi_service().get_baidu_openapi_authorize_url()
            return {"status": "success", "url": str(data.get("url", "") or ""), "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "url": "", "data": {}}

    async def set_baidu_openapi_app(
        self,
        payload=None,
        app_key: str = "",
        secret_key: str = "",
    ) -> dict:
        """保存百度开放平台 App Key/Secret Key。"""
        try:
            if isinstance(payload, dict):
                app_key = str(payload.get("app_key", app_key) or "")
                secret_key = str(payload.get("secret_key", secret_key) or "")
            data = await self._get_tianyi_service().set_baidu_openapi_app(app_key, secret_key)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def exchange_baidu_openapi_code(self, payload=None, code: str = "") -> dict:
        """用授权码换取百度 OpenAPI token。"""
        try:
            if isinstance(payload, dict):
                code = str(payload.get("code", code) or "")
            data = await self._get_tianyi_service().exchange_baidu_openapi_code(code)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def clear_baidu_openapi_login(self) -> dict:
        """清除百度 OpenAPI 授权。"""
        try:
            data = await self._get_tianyi_service().clear_baidu_openapi_login()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def set_tianyi_settings(
        self,
        payload=None,
        download_dir: str = "",
        install_dir: str = "",
        split_count: int = 16,
        page_size: int = 50,
        auto_delete_package: bool = False,
        auto_install: bool = True,
        proton_tool: str = "auto",
        cloud_save_auto_upload: bool = True,
        cloud_save_include_emulators: bool = True,
        catalog_url: str = "",
        auto_restart_steam: bool = False,
        auto_check_updates: bool = True,
    ) -> dict:
        """保存天翼下载设置。"""
        community_nickname = None
        try:
            if isinstance(payload, dict):
                download_dir = str(payload.get("download_dir", download_dir))
                install_dir = str(payload.get("install_dir", install_dir))
                split_count = int(payload.get("split_count", split_count))
                page_size = int(payload.get("page_size", page_size))
                auto_delete_package = bool(payload.get("auto_delete_package", auto_delete_package))
                auto_install = bool(payload.get("auto_install", auto_install))
                proton_tool = str(payload.get("proton_tool", proton_tool))
                cloud_save_auto_upload = bool(payload.get("cloud_save_auto_upload", cloud_save_auto_upload))
                cloud_save_include_emulators = bool(payload.get("cloud_save_include_emulators", cloud_save_include_emulators))
                catalog_url = str(payload.get("catalog_url", catalog_url) or "")
                auto_restart_steam = bool(payload.get("auto_restart_steam", auto_restart_steam))
                auto_check_updates = bool(payload.get("auto_check_updates", auto_check_updates))
                # 兼容前端把社区昵称一起放进设置 payload 保存；不传则保持原值。
                if "community_nickname" in payload:
                    community_nickname = str(payload.get("community_nickname") or "")
            elif isinstance(payload, str) and not download_dir:
                download_dir = payload

            data = await self._get_tianyi_service().update_settings(
                download_dir=download_dir,
                install_dir=install_dir,
                split_count=split_count,
                page_size=page_size,
                auto_delete_package=auto_delete_package,
                auto_install=auto_install,
                auto_restart_steam=auto_restart_steam,
                proton_tool=proton_tool,
                auto_check_updates=auto_check_updates,
                cloud_save_auto_upload=cloud_save_auto_upload,
                cloud_save_include_emulators=cloud_save_include_emulators,
                catalog_url=catalog_url,
                community_nickname=community_nickname,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def scan_tianyi_storage_cleanup(self) -> dict:
        """扫描可清理的更新包/隔离文件/历史备份。"""
        try:
            data = await self._get_tianyi_service().scan_storage_cleanup()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def clean_tianyi_storage_cleanup(self, payload=None, categories=None) -> dict:
        """清理选中的安全类别。"""
        try:
            if isinstance(payload, dict):
                categories = payload.get("categories", categories)
            if isinstance(categories, str):
                categories = [categories]
            data = await self._get_tianyi_service().clean_storage_cleanup(list(categories or []))
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    @staticmethod
    def _community_error_result(exc: Exception) -> dict:
        """社区写操作失败：403 封禁时额外返回 banned 标记供前端禁用输入。"""
        message = str(exc) or "操作失败"
        data: Dict[str, Any] = {"banned": True} if message == COMMUNITY_BANNED_MESSAGE else {}
        return {"status": "error", "message": message, "data": data}

    async def get_tianyi_game_community(
        self,
        payload=None,
        game_id: str = "",
        sort: str = "latest",
    ) -> dict:
        """读取共享社区评论/点赞（payload 支持 {game_id, sort}）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                sort = str(payload.get("sort") or sort)
            elif isinstance(payload, str) and payload and not game_id:
                # 兼容旧调用：第一个位置参数直接传 game_id。
                game_id = payload
            data = await self._get_tianyi_service().get_game_community(game_id, sort)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def react_tianyi_game(self, payload=None, game_id: str = "", reaction: str = "") -> dict:
        """点赞/点踩/取消。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                reaction = str(payload.get("reaction", reaction))
            data = await self._get_tianyi_service().react_game_community(game_id, reaction)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def add_tianyi_game_comment(self, payload=None, game_id: str = "", text: str = "", author: str = "我") -> dict:
        """新增游戏评论（作者以社区昵称设置为准）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                text = str(payload.get("text", text))
                author = str(payload.get("author", author))
            data = await self._get_tianyi_service().add_game_comment(game_id, text, author)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def delete_tianyi_game_comment(self, payload=None, game_id: str = "", comment_id: str = "") -> dict:
        """删除游戏评论。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                comment_id = str(payload.get("comment_id", comment_id))
            data = await self._get_tianyi_service().delete_game_comment(game_id, comment_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def like_tianyi_game_comment(self, payload=None, game_id: str = "", comment_id: str = "") -> dict:
        """点赞/取消点赞共享评论（仅远端，失败不写本机）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                comment_id = str(payload.get("comment_id", comment_id) or "")
            data = await self._get_tianyi_service().like_game_comment(game_id, comment_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def report_tianyi_game_comment(self, payload=None, comment_id: str = "", reason: str = "用户举报") -> dict:
        """举报共享评论（仅远端，失败不写本机）。"""
        try:
            if isinstance(payload, dict):
                comment_id = str(payload.get("comment_id", comment_id) or "")
                reason = str(payload.get("reason") or reason)
            data = await self._get_tianyi_service().report_game_comment(comment_id, reason)
            return {"status": "success", "data": data}
        except Exception as exc:
            return self._community_error_result(exc)

    async def set_tianyi_community_nickname(self, payload=None, nickname: str = "") -> dict:
        """保存社区昵称（空值=匿名，最长 40 字符）。"""
        try:
            if isinstance(payload, dict):
                nickname = str(payload.get("nickname", nickname) or "")
            elif isinstance(payload, str):
                nickname = payload
            data = await self._get_tianyi_service().update_settings(community_nickname=nickname)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_library_prefs(self) -> dict:
        """收藏 / 隐藏 / 最近游玩摘要。"""
        try:
            data = await self._get_tianyi_service().get_library_prefs()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def set_tianyi_game_favorite(self, payload=None, game_id: str = "", favorite: bool = False) -> dict:
        """设置/取消收藏。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                favorite = bool(payload.get("favorite", favorite))
            data = await self._get_tianyi_service().set_game_favorite(game_id, favorite)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def set_tianyi_game_hidden(self, payload=None, game_id: str = "", hidden: bool = False) -> dict:
        """设置/取消隐藏。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                hidden = bool(payload.get("hidden", hidden))
            data = await self._get_tianyi_service().set_game_hidden(game_id, hidden)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_my_games(self, payload=None, kind: str = "favorite") -> dict:
        """收藏 / 最近 / 隐藏货架（kind=favorite|recent|hidden）。"""
        try:
            if isinstance(payload, dict):
                kind = str(payload.get("kind", kind) or kind)
            data = await self._get_tianyi_service().list_my_games(kind)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_game_profile(self, payload=None, game_id: str = "") -> dict:
        """读取单个游戏的启动配置（PC 启动参数 / 模拟器参数 / 环境变量 / Proton）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            data = await self._get_tianyi_service().get_game_profile(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def update_tianyi_game_profile(
        self,
        payload=None,
        game_id: str = "",
        launch_args=None,
        emulator_args=None,
        env=None,
        proton_tool=None,
        notes=None,
    ) -> dict:
        """保存启动配置；已安装游戏立即应用，未安装则安装后自动生效。"""
        try:
            fields = {
                "launch_args": launch_args,
                "emulator_args": emulator_args,
                "env": env,
                "proton_tool": proton_tool,
                "notes": notes,
            }
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                for key in list(fields):
                    if key in payload:
                        fields[key] = payload[key]
            # None = 本次不修改该字段；清空请传空字符串 / 空 dict。
            kwargs = {key: value for key, value in fields.items() if value is not None}
            data = await self._get_tianyi_service().update_game_profile(game_id, **kwargs)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def reset_tianyi_game_profile(self, payload=None, game_id: str = "") -> dict:
        """删除启动配置；已安装游戏恢复默认启动参数。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            data = await self._get_tianyi_service().reset_game_profile(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def share_tianyi_game_profile(
        self,
        payload=None,
        game_id: str = "",
        include_env=False,
        env_keys=None,
        notes: str = "",
    ) -> dict:
        """分享本机启动配置到共享服务端（默认不带 env，需显式选择）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                include_env = payload.get("include_env", include_env)
                env_keys = payload.get("env_keys", env_keys)
                notes = str(payload.get("notes", notes) or "")
            data = await self._get_tianyi_service().share_game_profile(
                game_id,
                include_env=include_env,
                env_keys=env_keys,
                notes=notes,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_shared_profiles(
        self,
        payload=None,
        game_id: str = "",
        platform: str = "",
    ) -> dict:
        """读取某游戏的共享启动配置列表；服务不可用时返回离线空列表。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                platform = str(payload.get("platform", platform) or "")
            data = await self._get_tianyi_service().list_shared_game_profiles(game_id, platform)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def apply_tianyi_shared_profile(
        self,
        payload=None,
        game_id: str = "",
        profile_id: str = "",
        env_keys=None,
    ) -> dict:
        """应用一条共享启动配置；env 默认不应用，需显式传 env_keys。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                profile_id = str(payload.get("profile_id", profile_id) or "")
                env_keys = payload.get("env_keys", env_keys)
            data = await self._get_tianyi_service().apply_shared_game_profile(
                game_id,
                profile_id,
                env_keys=env_keys,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def report_tianyi_shared_profile(
        self,
        payload=None,
        profile_id: str = "",
        reason: str = "用户举报",
    ) -> dict:
        """举报一条共享启动配置（仅远端）。"""
        try:
            if isinstance(payload, dict):
                profile_id = str(payload.get("profile_id", profile_id) or "")
                reason = str(payload.get("reason", reason) or "用户举报")
            data = await self._get_tianyi_service().report_shared_profile(profile_id, reason)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_storage_options(self) -> dict:
        """下载/安装目录可选的存储位置（内置 + SD 卡）。"""
        try:
            data = await self._get_tianyi_service().get_storage_options()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def run_tianyi_diagnostics(self) -> dict:
        """运行插件自检（网络/运行时/Steam/百度扫码等）。"""
        try:
            data = await self._get_tianyi_service().run_diagnostics(include_network=True)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def export_tianyi_diagnostics_file(self) -> dict:
        """把诊断包写到下载目录。"""
        try:
            data = await self._get_tianyi_service().export_diagnostics_to_downloads()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def check_tianyi_update(self, force: bool = False) -> dict:
        """检查自有服务器/GitHub 更新；force=True 时绕过缓存。"""
        try:
            data = await self._get_tianyi_service().check_update(force=bool(force))
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def download_tianyi_update(self) -> dict:
        """下载并校验更新包（不自动覆盖插件）。"""
        try:
            data = await self._get_tianyi_service().download_update()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def prepare_tianyi_update_install(self) -> dict:
        """准备更新信息（URL/SHA256），供 Decky 原生安装。"""
        try:
            data = await self._get_tianyi_service().prepare_update_install()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def update_tianyi_catalog(self) -> dict:
        """设置页：下载服务器最新目录 CSV 到本地并重新加载。"""
        try:
            data = await self._get_tianyi_service().update_catalog_csv()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def import_tianyi_catalog_csv(self, payload=None, path: str = "", dry_run: bool = False) -> dict:
        """设置页/CLI：手动导入本地目录 CSV（校验、备份、原子替换）。"""
        try:
            if isinstance(payload, dict):
                path = str(payload.get("path", path) or "")
                dry_run = bool(payload.get("dry_run", dry_run))
            data = await self._get_tianyi_service().import_catalog_csv(path, dry_run=dry_run)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def rollback_tianyi_catalog(self) -> dict:
        """回滚到最近一次目录导入/远程更新前的备份。"""
        try:
            data = await self._get_tianyi_service().rollback_catalog()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def refresh_tianyi_catalog(self) -> dict:
        """强制重新拉取远程游戏目录。"""
        try:
            data = await self._get_tianyi_service().refresh_catalog()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def clear_tianyi_catalog_update_notice(self) -> dict:
        """清除目录更新提示。"""
        try:
            data = self._get_tianyi_service().clear_catalog_update_notice()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_catalog_update(self, payload=None, max_items: int = 12) -> dict:
        """设置页：返回上次目录更新新增游戏，用于最近更新 shelf。"""
        try:
            if isinstance(payload, dict):
                max_items = int(payload.get("max_items", max_items) or max_items)
            data = self._get_tianyi_service().get_catalog_update(max_items=max(1, min(50, max_items)))
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_catalog_link_health(
        self,
        payload=None,
        game_id: str = "",
        fresh: bool = False,
    ) -> dict:
        """查询目录下载源的链接健康（Web 公共端点，只读；失败静默降级）。

        payload 支持 dict（``{game_id, fresh}``）或直接传 game_id 字符串。
        网络/404/解析失败由 service 转成 ``data.available=false``，不向 UI 抛错；
        空/非法 game_id 返回可读错误（仍带失败形状的 data）。
        """
        try:
            if isinstance(payload, dict):
                if "game_id" in payload:
                    game_id = payload.get("game_id", game_id)
                if "fresh" in payload:
                    fresh = self._feature_bool(payload.get("fresh"), bool(fresh))
            elif isinstance(payload, str) and payload and not game_id:
                game_id = payload
            text = "" if game_id is None else str(game_id).strip()
            normalized = catalog_health_client.normalize_game_id(text)
            if not normalized:
                message = "缺少游戏 ID" if not text else "游戏 ID 无效"
                return {
                    "status": "error",
                    "message": message,
                    "data": {
                        "game_id": text[: catalog_health_client.MAX_GAME_ID_LENGTH],
                        "items": [],
                        "available": False,
                        "fetched_at": catalog_health_client.now_epoch(),
                        "message": message,
                    },
                }
            data = await self._get_tianyi_service().get_catalog_link_health(
                normalized,
                fresh=bool(fresh),
            )
            message = "" if data.get("available") else str(data.get("message") or "")
            return {"status": "success", "message": message, "data": data}
        except Exception as exc:
            message = str(exc) or "查询链接健康失败"
            return {
                "status": "error",
                "message": message,
                "data": {
                    "game_id": "" if game_id is None else str(game_id).strip()[: catalog_health_client.MAX_GAME_ID_LENGTH],
                    "items": [],
                    "available": False,
                    "fetched_at": catalog_health_client.now_epoch(),
                    "message": message,
                },
            }

    async def get_tianyi_cover_proxy_base(self) -> dict:
        """返回本地封面缓存代理前缀；服务未运行则 base 为空。"""
        try:
            base = ""
            if bool(getattr(self, "server_running", False)):
                port = int(getattr(self, "server_port", 0) or 0)
                if port > 0:
                    base = f"http://127.0.0.1:{port}/api/tianyi/cover-image"
            return {"status": "success", "data": {"base": base}}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_catalog(self, payload=None, query: str = "", page: int = 1, page_size: int = 20, platform: str = "", category: str = "", sort: str = "", seed: str = "") -> dict:
        """原生 QAM 游戏库：分页查询目录（discover 随机发现按 seed 稳定）。"""
        try:
            if isinstance(payload, dict):
                query = str(payload.get("query", query) or "")
                page = int(payload.get("page", page) or 1)
                page_size = int(payload.get("page_size", page_size) or 20)
                platform = str(payload.get("platform", platform) or "")
                category = str(payload.get("category", category) or "")
                sort = str(payload.get("sort", sort) or "")
                seed = str(payload.get("seed", seed) or "")
            kwargs = {
                "query": query,
                "page": max(1, page),
                "page_size": max(1, min(100, page_size)),
                "platform": platform,
                "category": category,
                "sort": sort,
            }
            if seed:
                kwargs["seed"] = seed
            data = await self._get_tianyi_service().list_catalog(**kwargs)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def prepare_tianyi_install(self, payload=None, game_id: str = "", share_url: str = "", file_ids=None) -> dict:
        """原生 QAM：生成安装确认数据。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                share_url = str(payload.get("share_url", share_url) or "")
                if isinstance(payload.get("file_ids"), list):
                    file_ids = payload.get("file_ids")
            data = await self._get_tianyi_service().prepare_install(
                game_id=game_id,
                share_url=share_url,
                file_ids=list(file_ids or []),
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def start_tianyi_install(self, payload=None, game_id: str = "", share_url: str = "", file_ids=None) -> dict:
        """原生 QAM：确认后开始下载/安装。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                share_url = str(payload.get("share_url", share_url) or "")
                if isinstance(payload.get("file_ids"), list):
                    file_ids = payload.get("file_ids")
            data = await self._get_tianyi_service().start_install(
                game_id=game_id,
                share_url=share_url,
                file_ids=list(file_ids or []),
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def batch_install_tianyi_games(self, payload=None, game_ids=None) -> dict:
        """批量开始安装（去重、最多 20 个，单个失败不中断）。"""
        try:
            if isinstance(payload, dict):
                game_ids = payload.get("game_ids", game_ids)
            if isinstance(game_ids, str):
                game_ids = [game_ids]
            elif isinstance(game_ids, (list, tuple, set)):
                game_ids = list(game_ids)
            else:
                game_ids = []
            data = await self._get_tianyi_service().batch_install_games(game_ids)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_installed_games(self) -> dict:
        """原生 QAM：已安装列表。"""
        try:
            data = await self._get_tianyi_service().list_installed_games()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def launch_tianyi_installed_game(self, game_id: str = "") -> dict:
        try:
            data = await self._get_tianyi_service().launch_installed_game(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def open_tianyi_installed_folder(self, game_id: str = "") -> dict:
        try:
            data = await self._get_tianyi_service().open_installed_folder(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def scan_tianyi_installed_games(self) -> dict:
        """扫描安装目录，补回已安装游戏。"""
        try:
            data = await self._get_tianyi_service().scan_installed_games()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def verify_tianyi_installed_game(self, game_id: str = "") -> dict:
        """校验已安装游戏目录、启动文件与 Steam 快捷方式。"""
        try:
            data = await self._get_tianyi_service().verify_installed_game(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def repair_tianyi_installed_game(self, game_id: str = "") -> dict:
        """修复已安装游戏快捷方式、Proton 映射和 Steam 美术。"""
        try:
            data = await self._get_tianyi_service().repair_installed_game(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def reinstall_tianyi_installed_game(self, game_id: str = "") -> dict:
        """重新下载安装已安装游戏。"""
        try:
            data = await self._get_tianyi_service().reinstall_installed_game(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def reinstall_tianyi_installed_games(self, payload=None, game_ids=None) -> dict:
        """批量重新下载安装（健康中心需重下项）。"""
        try:
            if isinstance(payload, dict):
                game_ids = payload.get("game_ids", game_ids)
            if isinstance(game_ids, str):
                game_ids = [game_ids]
            data = await self._get_tianyi_service().reinstall_installed_games(list(game_ids or []))
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def check_tianyi_installed_updates(self) -> dict:
        """检查已安装游戏是否有可用更新。"""
        try:
            data = await self._get_tianyi_service().check_installed_updates()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def update_tianyi_installed_game(self, payload=None, game_id: str = "") -> dict:
        """下载并安装指定已安装游戏的更新。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            game_id = str(game_id or "").strip()
            if not game_id:
                return {"status": "error", "message": "缺少 game_id", "data": {}}
            data = await self._get_tianyi_service().update_installed_game(game_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def uninstall_tianyi_installed_game(
        self,
        payload=None,
        game_id: str = "",
        install_path: str = "",
        delete_files: bool = True,
        delete_compatdata: bool = False,
    ) -> dict:
        """卸载已安装游戏并移除记录（可选回收 Proton 前缀）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                install_path = str(payload.get("install_path", install_path))
                if "delete_files" in payload:
                    delete_files = bool(payload.get("delete_files"))
                if "delete_compatdata" in payload:
                    delete_compatdata = bool(payload.get("delete_compatdata"))
            data = await self._get_tianyi_service().uninstall_installed_game(
                game_id=game_id,
                install_path=install_path,
                delete_files=delete_files,
                delete_compatdata=delete_compatdata,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def pause_tianyi_task(self, payload=None, task_id: str = "") -> dict:
        """暂停下载任务。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().pause_task(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def resume_tianyi_task(self, payload=None, task_id: str = "") -> dict:
        """继续下载任务。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().resume_task(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def retry_tianyi_task(self, payload=None, task_id: str = "") -> dict:
        """重试失败/中断的下载任务。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().retry_task(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def retry_tianyi_task_with_fallback(self, payload=None, task_id: str = "") -> dict:
        """失败任务换另一个网盘源重试。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().retry_task_with_fallback(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def diagnose_tianyi_task(self, payload=None, task_id: str = "") -> dict:
        """诊断失败任务并给出处理建议。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().diagnose_task(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def preflight_tianyi_install(self) -> dict:
        """安装前环境自检。"""
        try:
            data = await self._get_tianyi_service().preflight_install()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_installed_health(self) -> dict:
        """全量扫描已安装游戏健康状态。"""
        try:
            data = await self._get_tianyi_service().installed_health_report()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def pause_all_tianyi_tasks(self) -> dict:
        """全部暂停下载。"""
        try:
            data = await self._get_tianyi_service().pause_all_tasks()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def resume_all_tianyi_tasks(self) -> dict:
        """全部继续下载。"""
        try:
            data = await self._get_tianyi_service().resume_all_tasks()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def retry_all_tianyi_tasks(self) -> dict:
        """重试全部失败下载任务。"""
        try:
            data = await self._get_tianyi_service().retry_all_failed_tasks()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def set_tianyi_speed_limit(self, payload=None, limit_kb: int = 0) -> dict:
        """设置下载限速（KB/s，0 不限）。"""
        try:
            if isinstance(payload, dict):
                limit_kb = int(payload.get("limit_kb", limit_kb) or 0)
            data = await self._get_tianyi_service().set_download_speed_limit(limit_kb)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def preview_tianyi_uninstall(self, payload=None, game_id: str = "", install_path: str = "") -> dict:
        """卸载前预览安装目录 / Proton 前缀占用。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                install_path = str(payload.get("install_path", install_path))
            data = await self._get_tianyi_service().preview_uninstall(
                game_id=game_id,
                install_path=install_path,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def remove_tianyi_task(self, payload=None, task_id: str = "") -> dict:
        """移除下载任务（不删除已下载文件）。"""
        try:
            if isinstance(payload, dict):
                task_id = str(payload.get("task_id", task_id))
            data = await self._get_tianyi_service().remove_task(task_id)
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def start_tianyi_cloud_save_upload(self) -> dict:
        """启动云存档上传任务。"""
        try:
            data = await self._get_tianyi_service().start_cloud_save_upload()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_cloud_save_upload_status(self) -> dict:
        """获取云存档上传任务状态。"""
        try:
            data = await self._get_tianyi_service().get_cloud_save_upload_status()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_cloud_save_restore_options(self) -> dict:
        """列出可恢复云存档版本。"""
        try:
            data = await self._get_tianyi_service().list_cloud_save_restore_options()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def list_tianyi_cloud_save_restore_entries(
        self,
        payload=None,
        game_id: str = "",
        game_key: str = "",
        game_title: str = "",
        version_name: str = "",
    ) -> dict:
        """读取指定版本可选存档项。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                game_key = str(payload.get("game_key", game_key))
                game_title = str(payload.get("game_title", game_title))
                version_name = str(payload.get("version_name", version_name))
            data = await self._get_tianyi_service().list_cloud_save_restore_entries(
                game_id=game_id,
                game_key=game_key,
                game_title=game_title,
                version_name=version_name,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            try:
                await self._get_tianyi_service().mark_cloud_save_restore_failed(f"读取存档项失败：{exc}")
            except Exception:
                pass
            return {"status": "error", "message": str(exc), "data": {}}

    async def plan_tianyi_cloud_save_restore(
        self,
        payload=None,
        game_id: str = "",
        game_key: str = "",
        game_title: str = "",
        version_name: str = "",
        selected_entry_ids=None,
        target_dir: str = "",
    ) -> dict:
        """生成云存档恢复计划（冲突探测）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id))
                game_key = str(payload.get("game_key", game_key))
                game_title = str(payload.get("game_title", game_title))
                version_name = str(payload.get("version_name", version_name))
                target_dir = str(payload.get("target_dir", target_dir))
                selected_entry_ids = payload.get("selected_entry_ids", selected_entry_ids)
            rows = selected_entry_ids if isinstance(selected_entry_ids, list) else []
            data = await self._get_tianyi_service().plan_cloud_save_restore(
                game_id=game_id,
                game_key=game_key,
                game_title=game_title,
                version_name=version_name,
                selected_entry_ids=[str(item) for item in rows if str(item).strip()],
                target_dir=target_dir,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def apply_tianyi_cloud_save_restore(
        self,
        payload=None,
        plan_id: str = "",
        confirm_overwrite: bool = False,
        conflict_policy: str = "",
    ) -> dict:
        """执行云存档恢复计划（支持 overwrite / skip / keep_both 冲突策略）。"""
        try:
            if isinstance(payload, dict):
                plan_id = str(payload.get("plan_id", plan_id))
                confirm_overwrite = self._feature_bool(
                    payload.get("confirm_overwrite", confirm_overwrite),
                    bool(confirm_overwrite),
                )
                conflict_policy = str(payload.get("conflict_policy", conflict_policy) or "")
            data = await self._get_tianyi_service().apply_cloud_save_restore(
                plan_id=plan_id,
                confirm_overwrite=confirm_overwrite,
                conflict_policy=conflict_policy or "overwrite",
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_cloud_save_restore_status(self) -> dict:
        """获取云存档恢复任务状态。"""
        try:
            data = await self._get_tianyi_service().get_cloud_save_restore_status()
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def record_tianyi_game_action(
        self,
        payload=None,
        phase: str = "",
        app_id: str = "",
        action_name: str = "",
    ) -> dict:
        """记录 Steam 游戏启动/退出事件（用于游玩时长统计）。"""
        try:
            if isinstance(payload, dict):
                phase = str(payload.get("phase", phase))
                app_id = str(payload.get("app_id", app_id))
                action_name = str(payload.get("action_name", action_name))
            data = await self._get_tianyi_service().record_game_action(
                phase=phase,
                app_id=app_id,
                action_name=action_name,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    async def get_tianyi_library_game_time_stats(
        self,
        payload=None,
        app_id: str = "",
        title: str = "",
    ) -> dict:
        """获取 Steam 库页面游戏时长（我的游玩/主线/总时长）。"""
        try:
            if isinstance(payload, dict):
                app_id = str(payload.get("app_id", app_id))
                title = str(payload.get("title", title))
            data = await self._get_tianyi_service().get_library_game_time_stats(
                app_id=app_id,
                title=title,
            )
            return {"status": "success", "data": data}
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": {}}

    # ------------------- 新能力：本地导入 / 存档 / 备份 / 队列 / 体检 / 统计 -------------------

    @staticmethod
    def _feature_bool(value: Any, default: bool = False) -> bool:
        """前端 payload 的 bool 可能是字符串，统一归一化。"""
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
    def _feature_ok(data: Any, message: str = "") -> dict:
        """新能力 callable 统一成功外壳：{status, message, data}。"""
        payload = data if isinstance(data, dict) else {"value": data}
        text = str(message or "").strip()
        if not text:
            text = str(payload.get("message") or "")
        return {"status": "success", "message": text, "data": payload}

    @staticmethod
    def _feature_error(exc: BaseException) -> dict:
        """新能力 callable 统一错误外壳：{status, message, data}。"""
        text = str(exc or "").strip() or "操作失败"
        return {"status": "error", "message": text, "data": {}}

    async def scan_tianyi_local_games(
        self,
        payload=None,
        roots=None,
        max_depth: int = 6,
    ) -> dict:
        """扫描本地 ROM/游戏目录，返回导入计划（默认下载目录 + 安装目录）。"""
        try:
            if isinstance(payload, dict):
                if "roots" in payload:
                    roots = payload.get("roots")
                if "max_depth" in payload:
                    max_depth = payload.get("max_depth")
            elif isinstance(payload, (list, tuple)) and roots is None:
                roots = list(payload)
            data = await self._get_tianyi_service().scan_local_games(
                roots,
                max_depth=max_depth,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def import_tianyi_local_games(self, payload=None, items=None) -> dict:
        """导入选中的本地游戏条目（去重、不复制/解压文件、尽力建快捷方式）。"""
        try:
            if isinstance(payload, dict):
                items = payload.get("items", items)
            elif isinstance(payload, (list, tuple)) and items is None:
                items = list(payload)
            data = await self._get_tianyi_service().import_local_games(items)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_xunlei_login_status(self, payload=None) -> dict:
        """读取迅雷网盘登录态（不返回 Authorization/Cookie）。"""
        try:
            service = self._get_tianyi_service()
            data = service._xunlei_login_payload()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def save_xunlei_credentials(self, payload=None, authorization: str = "", cookie: str = "", user_account: str = "") -> dict:
        """保存迅雷网盘 Authorization / Cookie（均可选）。"""
        try:
            if isinstance(payload, dict):
                authorization = str(payload.get("authorization", authorization) or "")
                cookie = str(payload.get("cookie", cookie) or "")
                user_account = str(payload.get("user_account", user_account) or "")
            data = await self._get_tianyi_service().save_xunlei_credentials(authorization=authorization, cookie=cookie, user_account=user_account)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def check_xunlei_login_health(self, payload=None) -> dict:
        """检查迅雷网盘分享解析/凭据可用性。"""
        try:
            data = await self._get_tianyi_service().check_xunlei_login_health()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def clear_xunlei_login(self, payload=None) -> dict:
        """清除迅雷网盘凭据。"""
        try:
            data = await self._get_tianyi_service().clear_xunlei_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_quark_login_status(self, payload=None) -> dict:
        """读取夸克网盘登录态（不返回 Cookie）。"""
        try:
            service = self._get_tianyi_service()
            data = service._quark_login_payload()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def save_quark_cookie(self, payload=None, cookie: str = "", user_account: str = "") -> dict:
        """保存夸克网盘手动 Cookie。"""
        try:
            if isinstance(payload, dict):
                cookie = str(payload.get("cookie", cookie) or "")
                user_account = str(payload.get("user_account", user_account) or "")
            data = await self._get_tianyi_service().save_quark_cookie(cookie, user_account=user_account)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def check_quark_login_health(self, payload=None) -> dict:
        """检查夸克网盘登录/账号/容量。"""
        try:
            data = await self._get_tianyi_service().check_quark_login_health()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def clear_quark_login(self, payload=None) -> dict:
        """清除夸克网盘登录态。"""
        try:
            data = await self._get_tianyi_service().clear_quark_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def start_quark_qr_login(self, payload=None) -> dict:
        """夸克网盘扫码登录：获取 SVG 二维码（不返回 token/Cookie）。"""
        try:
            data = await self._get_tianyi_service().start_quark_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def poll_quark_qr_login(self, payload=None) -> dict:
        """轮询夸克网盘扫码状态；成功后 Cookie 已写入 state。"""
        try:
            data = await self._get_tianyi_service().poll_quark_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def cancel_quark_qr_login(self, payload=None) -> dict:
        """取消夸克网盘扫码登录会话。"""
        try:
            data = await self._get_tianyi_service().cancel_quark_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def start_xunlei_qr_login(self, payload=None) -> dict:
        """迅雷网盘扫码登录：获取 SVG 二维码（不返回 device_code/token）。"""
        try:
            data = await self._get_tianyi_service().start_xunlei_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def poll_xunlei_qr_login(self, payload=None) -> dict:
        """轮询迅雷网盘扫码状态；成功后 Authorization 已写入 state。"""
        try:
            data = await self._get_tianyi_service().poll_xunlei_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def cancel_xunlei_qr_login(self, payload=None) -> dict:
        """取消迅雷网盘扫码登录会话。"""
        try:
            data = await self._get_tianyi_service().cancel_xunlei_qr_login()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_web_account_status(self, payload=None) -> dict:
        """获取 FreedeckCY Web 账号登录状态（联网校验 token）。"""
        try:
            data = await self._get_tianyi_service().get_web_account_status()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def login_web_account(self, payload=None, username: str = "", password: str = "") -> dict:
        """登录 FreedeckCY Web 账号。"""
        try:
            if isinstance(payload, dict):
                username = str(payload.get("username", username) or "")
                password = str(payload.get("password", password) or "")
            data = await self._get_tianyi_service().login_web_account(username=username, password=password)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "登录失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def logout_web_account(self, payload=None) -> dict:
        """退出 FreedeckCY Web 账号。"""
        try:
            data = await self._get_tianyi_service().logout_web_account()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def list_web_save_vault(self, payload=None, game_id: str = "") -> dict:
        """列出 Web 云存档库中某游戏的存档。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            data = await self._get_tianyi_service().list_web_save_vault(game_id)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "读取失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def upload_web_save_vault(self, payload=None, game_id: str = "", platform: str = "pc", zip_path: str = "") -> dict:
        """上传 zip 存档到 Web 云存档库。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                platform = str(payload.get("platform", platform) or "pc")
                zip_path = str(payload.get("zip_path", zip_path) or "")
            data = await self._get_tianyi_service().upload_web_save_vault(game_id=game_id, platform=platform, zip_path=zip_path)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "上传失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def download_web_save_vault(self, payload=None, save_id: str = "", target_path: str = "") -> dict:
        """下载 Web 云存档到指定路径。"""
        try:
            if isinstance(payload, dict):
                save_id = str(payload.get("save_id", save_id) or "")
                target_path = str(payload.get("target_path", target_path) or "")
            data = await self._get_tianyi_service().download_web_save_vault(save_id=save_id, target_path=target_path)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "下载失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def delete_web_save_vault(self, payload=None, save_id: str = "") -> dict:
        """删除 Web 云存档库中的一条存档。"""
        try:
            if isinstance(payload, dict):
                save_id = str(payload.get("save_id", save_id) or "")
            data = await self._get_tianyi_service().delete_web_save_vault(save_id=save_id)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "删除失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def upload_web_save_vault_snapshot(self, payload=None, game_id: str = "", snapshot_id: str = "") -> dict:
        """把本地 Save Vault 快照导出为 zip 并上传到 Web 云存档库。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                snapshot_id = str(payload.get("snapshot_id", snapshot_id) or "")
            data = await self._get_tianyi_service().upload_web_save_vault_snapshot(game_id=game_id, snapshot_id=snapshot_id)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "上传失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def restore_web_save_vault_snapshot(self, payload=None, game_id: str = "", save_id: str = "", target_root: str = "") -> dict:
        """下载 Web 云存档 zip 并恢复到游戏目录。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                save_id = str(payload.get("save_id", save_id) or "")
                target_root = str(payload.get("target_root", target_root) or "")
            data = await self._get_tianyi_service().restore_web_save_vault(game_id=game_id, save_id=save_id, target_root=target_root)
            return self._feature_ok(data) if data.get("ok") else self._feature_error(data.get("message", "恢复失败"))
        except Exception as exc:
            return self._feature_error(exc)

    async def create_tianyi_save_vault_snapshot(
        self,
        payload=None,
        game_id: str = "",
        reason: str = "manual",
    ) -> dict:
        """为已安装游戏创建本地存档快照索引（只索引，不复制存档）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                reason = str(payload.get("reason", reason) or "manual")
            data = await self._get_tianyi_service().create_save_vault_snapshot(
                game_id,
                reason=reason,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def list_tianyi_save_vault(self, payload=None, game_id: str = "") -> dict:
        """列出本地存档快照（传 game_id 时只列该游戏）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            data = await self._get_tianyi_service().list_save_vault(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def delete_tianyi_save_vault_snapshot(
        self,
        payload=None,
        game_id: str = "",
        snapshot_id: str = "",
    ) -> dict:
        """删除一条本地存档快照索引（不删除真实存档文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                snapshot_id = str(payload.get("snapshot_id", snapshot_id) or "")
            data = await self._get_tianyi_service().delete_save_vault_snapshot(
                game_id=game_id,
                snapshot_id=snapshot_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def build_tianyi_save_vault_restore_plan(
        self,
        payload=None,
        game_id: str = "",
        snapshot_id: str = "",
        target_root: str = "",
        allowed_roots=None,
    ) -> dict:
        """生成存档恢复计划（只读；不会自动执行恢复）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                snapshot_id = str(payload.get("snapshot_id", snapshot_id) or "")
                target_root = str(payload.get("target_root", target_root) or "")
                allowed_roots = payload.get("allowed_roots", allowed_roots)
            data = await self._get_tianyi_service().build_save_vault_restore_plan(
                game_id=game_id,
                snapshot_id=snapshot_id,
                target_root=target_root,
                allowed_roots=allowed_roots,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def export_tianyi_backup(
        self,
        payload=None,
        zip_path: str = "",
        include_cloud_index: bool = True,
        include_covers: bool = False,
    ) -> dict:
        """导出插件状态备份 zip（默认写到下载目录，不含登录凭据）。"""
        try:
            if isinstance(payload, dict):
                zip_path = str(payload.get("zip_path", zip_path) or "")
                include_cloud_index = payload.get("include_cloud_index", include_cloud_index)
                include_covers = payload.get("include_covers", include_covers)
            elif isinstance(payload, str) and not zip_path:
                zip_path = payload
            data = await self._get_tianyi_service().export_backup(
                zip_path=zip_path,
                include_cloud_index=self._feature_bool(include_cloud_index, True),
                include_covers=self._feature_bool(include_covers, False),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def inspect_tianyi_backup(self, payload=None, zip_path: str = "") -> dict:
        """读取备份包清单（不执行包内内容）。"""
        try:
            if isinstance(payload, dict):
                zip_path = str(payload.get("zip_path", zip_path) or "")
            elif isinstance(payload, str) and not zip_path:
                zip_path = payload
            data = await self._get_tianyi_service().inspect_backup(zip_path)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def build_tianyi_backup_restore_plan(
        self,
        payload=None,
        zip_path: str = "",
        target_state_dir: str = "",
        path_map=None,
        overwrite: bool = False,
    ) -> dict:
        """生成备份恢复计划（只读；不会自动写入）。"""
        try:
            if isinstance(payload, dict):
                zip_path = str(payload.get("zip_path", zip_path) or "")
                target_state_dir = str(payload.get("target_state_dir", target_state_dir) or "")
                path_map = payload.get("path_map", path_map)
                overwrite = payload.get("overwrite", overwrite)
            elif isinstance(payload, str) and not zip_path:
                zip_path = payload
            data = await self._get_tianyi_service().build_backup_restore_plan(
                zip_path=zip_path,
                target_state_dir=target_state_dir,
                path_map=path_map,
                overwrite=self._feature_bool(overwrite, False),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def restore_tianyi_backup(
        self,
        payload=None,
        zip_path: str = "",
        target_state_dir: str = "",
        plan=None,
        dry_run: bool = True,
    ) -> dict:
        """恢复备份（默认 dry_run=True；显式 false 且传 plan 才会写盘）。"""
        try:
            if isinstance(payload, dict):
                zip_path = str(payload.get("zip_path", zip_path) or "")
                target_state_dir = str(payload.get("target_state_dir", target_state_dir) or "")
                plan = payload.get("plan", plan)
                if "dry_run" in payload:
                    dry_run = payload.get("dry_run")
            elif isinstance(payload, str) and not zip_path:
                zip_path = payload
            data = await self._get_tianyi_service().restore_backup(
                zip_path=zip_path,
                target_state_dir=target_state_dir,
                plan=plan,
                dry_run=self._feature_bool(dry_run, True),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_tianyi_download_queue(
        self,
        payload=None,
        status: str = "",
        include_complete: bool = True,
    ) -> dict:
        """读取独立下载队列统计与任务列表（只读，不替换现有下载流程）。"""
        try:
            if isinstance(payload, dict):
                status = str(payload.get("status", status) or "")
                include_complete = payload.get("include_complete", include_complete)
            elif isinstance(payload, str) and not status:
                status = payload
            data = await self._get_tianyi_service().get_download_queue_stats(
                status=status or None,
                include_complete=self._feature_bool(include_complete, True),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_tianyi_emulator_health(self, payload=None, platforms=None) -> dict:
        """模拟器环境体检（只探测，不下载/不写盘）。"""
        try:
            if isinstance(payload, dict):
                platforms = payload.get("platforms", platforms)
            elif isinstance(payload, (str, list, tuple)) and platforms is None:
                platforms = payload
            data = await self._get_tianyi_service().get_emulator_health(platforms)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_tianyi_emulator_repair_plan(self, payload=None, platform: str = "") -> dict:
        """模拟器修复计划（只返回动作描述，不执行）。"""
        try:
            if isinstance(payload, dict):
                platform = str(payload.get("platform", platform) or "")
            elif isinstance(payload, str) and not platform:
                platform = payload
            data = await self._get_tianyi_service().get_emulator_repair_plan(platform or None)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_tianyi_playtime_stats(self, payload=None, period: str = "week", now=None) -> dict:
        """游玩统计 / 周报 / 月报（period=week|month|all）。"""
        try:
            if isinstance(payload, dict):
                period = str(payload.get("period", period) or "week")
                now = payload.get("now", now)
            elif isinstance(payload, str) and payload.strip():
                period = payload
            data = await self._get_tianyi_service().get_playtime_stats(
                period=period,
                now=now,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def rate_tianyi_shared_profile(
        self,
        payload=None,
        profile_id: str = "",
        rating=0,
    ) -> dict:
        """给共享启动配置评分（1-5 星；服务端 400/403 返回可读错误）。"""
        try:
            if isinstance(payload, dict):
                profile_id = str(payload.get("profile_id", profile_id) or "")
                rating = payload.get("rating", rating)
            elif isinstance(payload, str) and not profile_id:
                profile_id = payload
            data = await self._get_tianyi_service().rate_shared_game_profile(
                profile_id=profile_id,
                rating=rating,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Mod 管理器 -------------------

    async def list_tianyi_game_mods(self, payload=None, game_id: str = "") -> dict:
        """列出已安装游戏的 Mod、冲突与配置档案。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().list_game_mods(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_tianyi_game_mod(
        self,
        payload=None,
        game_id: str = "",
        source_path: str = "",
        name: str = "",
        version: str = "",
        priority: int = 100,
    ) -> dict:
        """从文件夹或 zip 安装 Mod（默认 priority=100、立即启用）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                source_path = str(payload.get("source_path", source_path) or "")
                name = str(payload.get("name", name) or "")
                version = str(payload.get("version", version) or "")
                priority = payload.get("priority", priority)
            data = await self._get_tianyi_service().install_game_mod(
                game_id=game_id,
                source_path=source_path,
                name=name,
                version=version,
                priority=priority,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_tianyi_game_mod_from_url(
        self,
        payload=None,
        game_id: str = "",
        url: str = "",
        priority: int = 100,
    ) -> dict:
        """从 URL（https .zip 直链 / Thunderstore 页面或下载链接）下载并安装 Mod。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                url = str(payload.get("url", url) or "")
                priority = payload.get("priority", priority)
            elif isinstance(payload, str) and not url:
                # 兼容 payload 直接传 URL（game_id 仍需另行提供）。
                url = payload
            data = await self._get_tianyi_service().install_game_mod_from_url(
                game_id=game_id,
                url=url,
                priority=priority,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def check_mod_updates(self, payload=None, game_id: str = "") -> dict:
        """检查该游戏已安装 Mod 在原始来源（Thunderstore/GameBanana/Nexus）的最新版本。

        返回 ``{items, summary}``；单个来源查询失败只回落该条 ``error``，
        不影响其它 Mod。结果进程内缓存 5 分钟，不自动更新。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().check_mod_updates(
                game_id=game_id
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def update_mod(self, payload=None, game_id: str = "", key: str = "") -> dict:
        """按原来源把指定已安装 Mod 更新到最新版本（复用现有安装链路）。

        ``key`` 可用检查结果里的 ``key``（已安装 Mod 记录 id）或 ``source_key``；
        更新成功后前端应刷新已安装列表。Nexus 非 Premium 时返回
        ``needs_premium=True`` + ``page_url``，不抛异常。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                key = str(
                    payload.get("key", payload.get("mod_id", key)) or ""
                )
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().update_mod(
                game_id=game_id,
                key=key,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Thunderstore Mod 市场 -------------------

    async def list_thunderstore_communities(
        self, payload=None, query: str = "", limit: int = 100
    ) -> dict:
        """Thunderstore 社区列表（可搜索 / 限制前 N 个）。"""
        try:
            if isinstance(payload, dict):
                query = str(payload.get("query", query) or "")
                limit = payload.get("limit", limit)
            elif isinstance(payload, str) and not query:
                query = payload
            data = await self._get_tianyi_service().list_thunderstore_communities(
                query=query,
                limit=limit,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def search_thunderstore_mods(
        self,
        payload=None,
        game_id: str = "",
        query: str = "",
        community: str = "",
        page: int = 1,
    ) -> dict:
        """搜索 Thunderstore Mod；未指定社区时按 game_id 标题自动匹配。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                query = str(payload.get("query", query) or "")
                community = str(payload.get("community", community) or "")
                page = payload.get("page", page)
            data = await self._get_tianyi_service().search_thunderstore_mods(
                game_id=game_id,
                query=query,
                community=community,
                page=page,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_thunderstore_mod(
        self, payload=None, namespace: str = "", name: str = "", community: str = ""
    ) -> dict:
        """Thunderstore Mod 详情 + 版本列表。"""
        try:
            if isinstance(payload, dict):
                namespace = str(payload.get("namespace", namespace) or "")
                name = str(payload.get("name", name) or "")
                community = str(payload.get("community", community) or "")
            data = await self._get_tianyi_service().get_thunderstore_mod(
                namespace=namespace,
                name=name,
                community=community,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_thunderstore_mod(
        self,
        payload=None,
        game_id: str = "",
        namespace: str = "",
        name: str = "",
        version: str = "",
        include_dependencies: bool = True,
        dependency_policy: str = "install",
    ) -> dict:
        """从 Thunderstore 下载并安装 Mod 到指定游戏（可选一键安装依赖）。

        - ``include_dependencies``：是否同时安装依赖，默认 True；
        - ``dependency_policy``：``install``（默认）安装缺失依赖 / ``skip`` 只解析提示；
        返回详细结果（installed / skipped / failed / order / warnings / root），
        外层 ``{status,message,data}`` 外壳保持不变。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                namespace = str(payload.get("namespace", namespace) or "")
                name = str(payload.get("name", name) or "")
                version = str(payload.get("version", version) or "")
                include_dependencies = payload.get(
                    "include_dependencies", include_dependencies
                )
                dependency_policy = payload.get(
                    "dependency_policy", dependency_policy
                )
            data = await self._get_tianyi_service().install_thunderstore_mod(
                game_id=game_id,
                namespace=namespace,
                name=name,
                version=version,
                include_dependencies=self._feature_bool(include_dependencies, True),
                dependency_policy=str(dependency_policy or "install"),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def resolve_thunderstore_dependencies(
        self,
        payload=None,
        game_id: str = "",
        namespace: str = "",
        name: str = "",
        version: str = "",
    ) -> dict:
        """只解析 Thunderstore 包依赖（不安装），供 UI 预览 / 确认。

        返回依赖条目（含已安装状态与计划动作）、拓扑安装顺序、循环依赖与
        warnings；``game_id`` 可选，提供时按该游戏已安装 Mod 判断依赖是否满足。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                namespace = str(payload.get("namespace", namespace) or "")
                name = str(payload.get("name", name) or "")
                version = str(payload.get("version", version) or "")
            data = await self._get_tianyi_service().resolve_thunderstore_dependencies(
                game_id=game_id,
                namespace=namespace,
                name=name,
                version=version,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- GameBanana（香蕉网）Mod 市场 -------------------

    async def search_gamebanana_mods(
        self,
        payload=None,
        game_id: str = "",
        query: str = "",
        page: int = 1,
        gb_game_id: str = "",
        gb_game_name: str = "",
    ) -> dict:
        """搜索 / 浏览 GameBanana Mod；未指定游戏时按 game_id 标题自动匹配。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                query = str(payload.get("query", query) or "")
                page = payload.get("page", page)
                gb_game_id = str(payload.get("gb_game_id", gb_game_id) or "")
                gb_game_name = str(payload.get("gb_game_name", gb_game_name) or "")
            data = await self._get_tianyi_service().search_gamebanana_mods(
                game_id=game_id,
                query=query,
                page=page,
                gb_game_id=gb_game_id,
                gb_game_name=gb_game_name,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_gamebanana_mod(
        self, payload=None, mod_id: str = ""
    ) -> dict:
        """GameBanana Mod 详情（含文件列表 / 截图 / 描述 / 更新时间）。"""
        try:
            if isinstance(payload, dict):
                mod_id = str(payload.get("mod_id", mod_id) or "")
            data = await self._get_tianyi_service().get_gamebanana_mod(mod_id=mod_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_gamebanana_mod(
        self,
        payload=None,
        game_id: str = "",
        mod_id: str = "",
        file_id: str = "",
    ) -> dict:
        """从 GameBanana 下载并安装 Mod 到指定游戏（可选指定文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
                file_id = str(payload.get("file_id", file_id) or "")
            data = await self._get_tianyi_service().install_gamebanana_mod(
                game_id=game_id,
                mod_id=mod_id,
                file_id=file_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Nexus Mods（N 网）Mod 市场 -------------------

    async def get_nexus_status(self, payload=None) -> dict:
        """N 网配置状态（是否配置 / Key 是否有效 / 用户 / 游戏数 / 尾号后 4 位）。

        绝不返回完整 API Key；未配置时 ``configured=False``。
        """
        try:
            data = await self._get_tianyi_service().get_nexus_status()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def set_nexus_api_key(self, payload=None, api_key: str = "") -> dict:
        """校验并保存 N 网 API Key（只落盘到插件设置目录 nexus.json，0600）。"""
        try:
            if isinstance(payload, dict):
                api_key = str(payload.get("api_key", api_key) or "")
            elif isinstance(payload, str) and not api_key:
                api_key = payload
            data = await self._get_tianyi_service().set_nexus_api_key(api_key=api_key)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def clear_nexus_api_key(self, payload=None) -> dict:
        """清除本机保存的 N 网 API Key。"""
        try:
            data = await self._get_tianyi_service().clear_nexus_api_key()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def search_nexus_games(self, payload=None, title: str = "") -> dict:
        """按游戏标题匹配 N 网游戏，返回 ``match`` 与候选 ``candidates``。"""
        try:
            if isinstance(payload, dict):
                title = str(payload.get("title", title) or "")
            elif isinstance(payload, str) and not title:
                title = payload
            data = await self._get_tianyi_service().search_nexus_games(title=title)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def list_nexus_mods(
        self,
        payload=None,
        game_domain: str = "",
        mode: str = "latest",
        page: int = 1,
        query: str = "",
        period: str = "1w",
    ) -> dict:
        """列出 N 网 Mod（latest / trending / updated，客户端关键词过滤 + 分页）。"""
        try:
            if isinstance(payload, dict):
                game_domain = str(payload.get("game_domain", game_domain) or "")
                mode = str(payload.get("mode", mode) or "latest")
                page = payload.get("page", page)
                query = str(payload.get("query", query) or "")
                period = str(payload.get("period", period) or "1w")
            data = await self._get_tianyi_service().list_nexus_mods(
                game_domain=game_domain,
                mode=mode,
                page=page,
                query=query,
                period=period,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_nexus_mod(self, payload=None, game_domain: str = "", mod_id: str = "") -> dict:
        """N 网 Mod 详情 + 文件列表。"""
        try:
            if isinstance(payload, dict):
                game_domain = str(payload.get("game_domain", game_domain) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
            data = await self._get_tianyi_service().get_nexus_mod(
                game_domain=game_domain,
                mod_id=mod_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_nexus_mod(
        self,
        payload=None,
        game_id: str = "",
        game_domain: str = "",
        mod_id: str = "",
        file_id: str = "",
    ) -> dict:
        """从 N 网安装 Mod 到指定游戏（Premium 直链复用 URL 安装链路）。

        非 Premium / 无权限时返回 ``needs_premium=True`` 与 ``page_url``（成功外壳），
        UI 据此展示「打开 N 网页面」按钮。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                game_domain = str(payload.get("game_domain", game_domain) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
                file_id = str(payload.get("file_id", file_id) or "")
            data = await self._get_tianyi_service().install_nexus_mod(
                game_id=game_id,
                game_domain=game_domain,
                mod_id=mod_id,
                file_id=file_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Steam 创意工坊（原生浏览，不覆盖安装） -------------------

    @staticmethod
    def _steam_workshop_payload_appid(payload: Any, fallback: Any = None) -> Any:
        """从 RPC payload 里解析 AppID（兼容 appid / steam_appid / raw.steam_appid）。"""
        if not isinstance(payload, dict):
            return fallback
        for key in ("appid", "steam_appid", "steamAppId", "steam_app_id", "app_id"):
            value = payload.get(key)
            if value not in (None, "", 0):
                if isinstance(value, str) and not value.strip():
                    continue
                return value
        raw = payload.get("raw")
        if isinstance(raw, dict):
            for key in ("steam_appid", "steam_app_id", "appid", "app_id"):
                value = raw.get(key)
                if value not in (None, "", 0):
                    return value
        return fallback

    async def get_steam_workshop_status(self, payload=None, appid=None) -> dict:
        """Steam 创意工坊配置状态（是否配置 / Key 是否有效 / 尾号后 4 位）。

        绝不返回完整 API Key；未配置时 ``configured=False`` 且不联网。
        """
        try:
            if isinstance(payload, dict):
                appid = self._steam_workshop_payload_appid(payload, appid)
            data = await self._get_tianyi_service().get_steam_workshop_status(
                appid=appid
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def set_steam_workshop_key(
        self, payload=None, api_key: str = "", appid=None
    ) -> dict:
        """校验并保存 Steam Web API Key（只落盘到插件设置目录 steam_workshop.json）。"""
        try:
            if isinstance(payload, dict):
                api_key = str(payload.get("api_key", api_key) or "")
                appid = self._steam_workshop_payload_appid(payload, appid)
            elif isinstance(payload, str) and not api_key:
                api_key = payload
            data = await self._get_tianyi_service().set_steam_workshop_key(
                api_key=api_key,
                appid=appid,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def clear_steam_workshop_key(self, payload=None) -> dict:
        """清除本机保存的 Steam Web API Key。"""
        try:
            data = await self._get_tianyi_service().clear_steam_workshop_key()
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def list_steam_workshop(
        self,
        payload=None,
        appid=None,
        game_id: str = "",
        game_title: str = "",
        query: str = "",
        page: int = 1,
    ) -> dict:
        """浏览 Steam 创意工坊（有 AppID 走 API；否则返回 needs_appid + 网页搜索）。

        只读：不安装 / 不覆盖游戏文件；订阅与下载交给 Steam 客户端。
        """
        try:
            if isinstance(payload, dict):
                appid = self._steam_workshop_payload_appid(payload, appid)
                game_id = str(payload.get("game_id", game_id) or "")
                game_title = str(payload.get("game_title", game_title) or "")
                query = str(payload.get("query", query) or "")
                page = payload.get("page", page)
            data = await self._get_tianyi_service().list_steam_workshop(
                appid=appid,
                game_id=game_id,
                game_title=game_title,
                query=query,
                page=page,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_steam_workshop_item(self, payload=None, item_id: str = "") -> dict:
        """读取 Steam 工坊条目详情（含 page_url / steam_url，不安装）。"""
        try:
            if isinstance(payload, dict):
                item_id = str(
                    payload.get("id", payload.get("item_id", item_id)) or ""
                )
            elif isinstance(payload, str) and not item_id:
                item_id = payload
            data = await self._get_tianyi_service().get_steam_workshop_item(
                item_id=item_id
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def set_tianyi_game_mod_enabled(
        self,
        payload=None,
        game_id: str = "",
        mod_id: str = "",
        enabled: bool = True,
    ) -> dict:
        """启用/禁用某个 Mod（会重新部署游戏文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
                enabled = payload.get("enabled", enabled)
            data = await self._get_tianyi_service().set_game_mod_enabled(
                game_id=game_id,
                mod_id=mod_id,
                enabled=self._feature_bool(enabled, True),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def set_tianyi_game_mod_priority(
        self,
        payload=None,
        game_id: str = "",
        mod_id: str = "",
        priority: int = 100,
    ) -> dict:
        """调整 Mod 优先级（数值越大越优先，冲突时覆盖低优先级）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
                priority = payload.get("priority", priority)
            data = await self._get_tianyi_service().set_game_mod_priority(
                game_id=game_id,
                mod_id=mod_id,
                priority=priority,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def uninstall_tianyi_game_mod(
        self,
        payload=None,
        game_id: str = "",
        mod_id: str = "",
    ) -> dict:
        """卸载单个 Mod 并还原它覆盖过的游戏原文件。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                mod_id = str(payload.get("mod_id", mod_id) or "")
            data = await self._get_tianyi_service().uninstall_game_mod(
                game_id=game_id,
                mod_id=mod_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def restore_tianyi_game_mods_vanilla(self, payload=None, game_id: str = "") -> dict:
        """停用全部 Mod 并把游戏文件恢复为原版。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().restore_vanilla_game_mods(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def list_tianyi_game_mod_profiles(self, payload=None, game_id: str = "") -> dict:
        """列出该游戏保存的 Mod 配置档案。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().list_game_mod_profiles(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def create_tianyi_game_mod_profile(
        self,
        payload=None,
        game_id: str = "",
        name: str = "",
    ) -> dict:
        """把当前 Mod 启用状态保存为命名配置档案。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                name = str(payload.get("name", name) or "")
            data = await self._get_tianyi_service().create_game_mod_profile(
                game_id=game_id,
                name=name,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def apply_tianyi_game_mod_profile(
        self,
        payload=None,
        game_id: str = "",
        name: str = "",
    ) -> dict:
        """应用一个 Mod 配置档案（重新部署游戏文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                name = str(payload.get("name", name) or "")
            data = await self._get_tianyi_service().apply_game_mod_profile(
                game_id=game_id,
                name=name,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def delete_tianyi_game_mod_profile(
        self,
        payload=None,
        game_id: str = "",
        name: str = "",
    ) -> dict:
        """删除一个 Mod 配置档案（不影响已部署文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                name = str(payload.get("name", name) or "")
            data = await self._get_tianyi_service().delete_game_mod_profile(
                game_id=game_id,
                name=name,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Mod 配置档案导出 / 导入（离线 JSON） -------------------

    async def export_tianyi_game_mod_profile(
        self,
        payload=None,
        game_id: str = "",
        profile_name: str = "",
        output_path: str = "",
    ) -> dict:
        """把当前（或指定）Mod 配置档案导出为离线 JSON 文件。

        ``profile_name`` 为空时使用当前 active Profile；没有 Profile 时按当前
        已启用 Mod 集合生成默认名。``output_path`` 为空时写到下载目录。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                profile_name = str(payload.get("profile_name", profile_name) or "")
                output_path = str(
                    payload.get("output_path", payload.get("path", output_path)) or ""
                )
            elif isinstance(payload, str) and not output_path:
                output_path = payload
            data = await self._get_tianyi_service().export_game_mod_profile(
                game_id=game_id,
                profile_name=profile_name,
                output_path=output_path,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def inspect_tianyi_game_mod_profile(self, payload=None, path: str = "") -> dict:
        """读取 Mod 配置档案 JSON 的摘要（只读，不应用任何改动）。"""
        try:
            if isinstance(payload, dict):
                path = str(payload.get("path", payload.get("output_path", path)) or "")
            elif isinstance(payload, str) and not path:
                path = payload
            data = await self._get_tianyi_service().inspect_game_mod_profile_file(
                path=path
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def plan_tianyi_game_mod_profile_import(
        self,
        payload=None,
        game_id: str = "",
        path: str = "",
    ) -> dict:
        """生成 Mod 配置档案导入计划（只读；matched / missing / 版本不匹配）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                path = str(payload.get("path", payload.get("output_path", path)) or "")
            elif isinstance(payload, str) and not path:
                path = payload
            data = await self._get_tianyi_service().plan_game_mod_profile_import(
                game_id=game_id,
                path=path,
            )
            plan = data.get("plan") if isinstance(data, dict) else None
            counts = plan if isinstance(plan, dict) else {}
            message = (
                "导入计划已生成：匹配 "
                f"{len(counts.get('matched') or [])} 个 Mod"
                f" / 未安装 {len(counts.get('missing') or [])}"
                f" / 版本不匹配 {len(counts.get('version_mismatch') or [])}"
            )
            return self._feature_ok(data, message=message)
        except Exception as exc:
            return self._feature_error(exc)

    async def apply_tianyi_game_mod_profile_import(
        self,
        payload=None,
        game_id: str = "",
        path: str = "",
    ) -> dict:
        """应用 Mod 配置档案导入计划：仅对已匹配 Mod 设置启停与优先级。

        缺失 / 版本不匹配的 Mod 不阻断导入（只记录在 missing /
        version_mismatch / warnings 中）；不会创建或改写 Profile 档案。
        """
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                path = str(payload.get("path", payload.get("output_path", path)) or "")
            elif isinstance(payload, str) and not path:
                path = payload
            data = await self._get_tianyi_service().apply_game_mod_profile_import(
                game_id=game_id,
                path=path,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- Mod 高级功能：加载器 / 依赖 / 更新检测 / 目录 -------------------

    async def get_tianyi_game_mod_loader(self, payload=None, game_id: str = "") -> dict:
        """检测游戏适用的 Mod 加载器（候选 / 已安装 / 推荐 / 原生 Mod 目录）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().get_game_mod_loader(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def install_tianyi_game_mod_loader(
        self,
        payload=None,
        game_id: str = "",
        loader_kind: str = "",
        source_path: str = "",
    ) -> dict:
        """安装 Mod 加载器（来源支持已解压目录或 zip/tar/7z/rar 压缩包）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
                source_path = str(payload.get("source_path", source_path) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().install_game_mod_loader(
                game_id=game_id,
                loader_kind=loader_kind,
                source_path=source_path,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def get_tianyi_game_mod_dependencies(self, payload=None, game_id: str = "") -> dict:
        """读取已安装 Mod 元数据并校验依赖（缺失 / 版本 / 循环）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().get_game_mod_dependencies(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def check_tianyi_game_mod_game_updates(self, payload=None, game_id: str = "") -> dict:
        """对比安装 Mod 时记录的游戏版本，判断游戏是否更新。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().check_game_mod_game_updates(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def open_tianyi_game_mod_folder(self, payload=None, game_id: str = "") -> dict:
        """用系统文件管理器打开该游戏的 Mod 管理目录。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().open_game_mod_folder(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- 加载器生命周期：备份 / 原生 Mod / 卸载 / 目录 -------------------

    async def list_tianyi_game_mod_loader_backups(
        self, payload=None, game_id: str = ""
    ) -> dict:
        """列出加载器安装时备份的被覆盖文件。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().list_game_mod_loader_backups(game_id)
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def restore_tianyi_game_mod_loader_backup(
        self,
        payload=None,
        game_id: str = "",
        backup_id: str = "",
        loader_kind: str = "",
    ) -> dict:
        """恢复一个加载器安装备份（还原被覆盖的游戏文件）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                backup_id = str(
                    payload.get("backup_id", payload.get("id", backup_id)) or ""
                )
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().restore_game_mod_loader_backup(
                game_id=game_id,
                backup_id=backup_id,
                loader_kind=loader_kind,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def scan_tianyi_game_native_mods(
        self, payload=None, game_id: str = "", loader_kind: str = ""
    ) -> dict:
        """扫描加载器原生 Mod 目录（loader_kind 为空时自动检测）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().scan_game_native_mods(
                game_id=game_id,
                loader_kind=loader_kind,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def set_tianyi_game_native_mod_enabled(
        self,
        payload=None,
        game_id: str = "",
        loader_kind: str = "",
        mod_path: str = "",
        enabled: bool = True,
    ) -> dict:
        """启用/禁用加载器原生 Mod（不经过 mod_manager 部署）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
                mod_path = str(payload.get("mod_path", mod_path) or "")
                enabled = payload.get("enabled", enabled)
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().set_game_native_mod_enabled(
                game_id=game_id,
                loader_kind=loader_kind,
                mod_path=mod_path,
                enabled=self._feature_bool(enabled, True),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def uninstall_tianyi_game_mod_loader(
        self,
        payload=None,
        game_id: str = "",
        loader_kind: str = "",
        remove_mods: bool = False,
    ) -> dict:
        """卸载 Mod 加载器自身文件（默认保留原生 Mod 目录）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
                remove_mods = payload.get("remove_mods", remove_mods)
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().uninstall_game_mod_loader(
                game_id=game_id,
                loader_kind=loader_kind,
                remove_mods=self._feature_bool(remove_mods, False),
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def open_tianyi_game_loader_folder(
        self, payload=None, game_id: str = "", loader_kind: str = ""
    ) -> dict:
        """用系统文件管理器打开加载器原生 Mod 目录（不存在时先创建）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                loader_kind = str(payload.get("loader_kind", loader_kind) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().open_game_loader_folder(
                game_id=game_id,
                loader_kind=loader_kind,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    # ------------------- 新能力：Mod / 加载器配置编辑器 -------------------

    async def list_tianyi_game_mod_configs(
        self, payload=None, game_id: str = ""
    ) -> dict:
        """列出已安装游戏内可编辑的 Mod / 加载器配置文件。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().list_game_mod_configs(
                game_id=game_id
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def read_tianyi_game_mod_config(
        self, payload=None, game_id: str = "", config_id: str = ""
    ) -> dict:
        """读取一个 Mod / 加载器配置的文本与备份列表。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                config_id = str(
                    payload.get("config_id", payload.get("id", config_id)) or ""
                )
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().read_game_mod_config(
                game_id=game_id,
                config_id=config_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def save_tianyi_game_mod_config(
        self,
        payload=None,
        game_id: str = "",
        config_id: str = "",
        text: str = "",
    ) -> dict:
        """校验并保存一个 Mod / 加载器配置（保存前自动备份原内容）。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                config_id = str(
                    payload.get("config_id", payload.get("id", config_id)) or ""
                )
                if "text" in payload:
                    text = payload.get("text")
                elif "content" in payload:
                    text = payload.get("content")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().save_game_mod_config(
                game_id=game_id,
                config_id=config_id,
                text=text,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)

    async def restore_tianyi_game_mod_config_backup(
        self,
        payload=None,
        game_id: str = "",
        config_id: str = "",
        backup_id: str = "",
    ) -> dict:
        """把指定备份（空 = 最新）写回配置；写回前先备份当前内容。"""
        try:
            if isinstance(payload, dict):
                game_id = str(payload.get("game_id", game_id) or "")
                config_id = str(
                    payload.get("config_id", payload.get("id", config_id)) or ""
                )
                backup_id = str(payload.get("backup_id", backup_id) or "")
            elif isinstance(payload, str) and not game_id:
                game_id = payload
            data = await self._get_tianyi_service().restore_game_mod_config_backup(
                game_id=game_id,
                config_id=config_id,
                backup_id=backup_id,
            )
            return self._feature_ok(data)
        except Exception as exc:
            return self._feature_error(exc)
