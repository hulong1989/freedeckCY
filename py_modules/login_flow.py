"""登录域：登录 URL / 登录态、百度网页扫码、百度 OpenAPI、天翼扫码与采集启停。

从 tianyi_service.TianyiService 拆出的登录编排域（P0 渐进拆分，阶段 3B）：
- 天翼登录 URL / 登录态检查 / 手动 Cookie 与退出登录；
- 百度网页扫码登录与百度网盘 OpenAPI 授权（设备码 / oauth code）；
- 天翼扫码登录状态机 RPC 与自动 Cookie 采集启停。

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
也不 import 其它 *_flow 模块（跨域协作一律 self.xxx()）。
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
import uuid
from typing import Any, Dict, Mapping, Tuple
from urllib.parse import quote

import aiohttp
import config
from baidu_client import check_baidu_web_health
from baidu_openapi_client import (
    BaiduOpenApiError,
    build_baidu_oauth_authorize_url,
    exchange_baidu_oauth_code,
    fetch_baidu_openapi_user_info,
    poll_baidu_device_token,
    refresh_baidu_oauth_token,
    request_baidu_device_code,
)
from baidu_qr import BaiduQrError, complete_login, fetch_qr_image, poll_qr, request_qr
from qr_login import PROVIDER_QUARK, PROVIDER_XUNLEI, QuarkQrSession, XunleiQrSession
from quark_client import check_quark_health
from service_common import _now_wall_ts, _safe_int
from tianyi_client import TianyiApiError, build_tls_context, get_user_account, make_aiohttp_connector
from xunlei_client import (
    check_xunlei_health,
    normalize_authorization,
    normalize_cookie,
    refresh_xunlei_access_token,
    xunlei_login_state_snapshot,
)

# 天翼扫码登录会话超时 / HTTP 超时 / Cookie 采集超时上下限（秒）。
QR_LOGIN_SESSION_TIMEOUT_SECONDS = 300
QR_LOGIN_HTTP_TIMEOUT_SECONDS = 20
QR_LOGIN_START_TIMEOUT_SECONDS = 30
CAPTURE_DEFAULT_TIMEOUT_SECONDS = 240
CAPTURE_MIN_TIMEOUT_SECONDS = 30
CAPTURE_MAX_TIMEOUT_SECONDS = 600

# 天翼扫码状态码分组（open.e.189.cn qrcodeLoginState）。
QR_STATUS_SUCCESS = 0
QR_STATUS_WAITING = {-106}
QR_STATUS_SCANNED_WAIT_CONFIRM = {-11002}
QR_STATUS_EXPIRED = {-11001, -20099}
QR_STATUS_NEED_EXTRA_VERIFY = {-134}

# 手动粘贴的 Cookie 上限（防止把整段请求头/文件误贴进来撑爆 state.json）。
QUARK_COOKIE_MAX_LENGTH = 32 * 1024
# 迅雷手动填写的 Authorization / Cookie 上限。
XUNLEI_CREDENTIAL_MAX_LENGTH = 32 * 1024


def _normalize_quark_cookie(raw: str) -> str:
    """归一化手动粘贴的夸克 Cookie：去掉 ``Cookie:`` 前缀，换行/分号统一为 ``; ``。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:") :].strip()
    parts = [part.strip() for part in re.split(r"[\r\n;]+", text) if part.strip()]
    return "; ".join(parts)


def _qr_lock(service: Any, name: str) -> asyncio.Lock:
    """取扫码登录锁；测试里用 __new__ 装配的服务没有锁时惰性补一个。"""
    lock = getattr(service, name, None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        setattr(service, name, lock)
    return lock


def _get_quark_qr_session(service: Any) -> QuarkQrSession:
    """惰性创建并复用夸克扫码会话（同一时间只保留一个内存会话）。"""
    session = getattr(service, "_quark_qr_session", None)
    if not isinstance(session, QuarkQrSession):
        session = QuarkQrSession()
        service._quark_qr_session = session
    return session


def _get_xunlei_qr_session(service: Any) -> XunleiQrSession:
    """惰性创建并复用迅雷扫码会话（同一时间只保留一个内存会话）。"""
    session = getattr(service, "_xunlei_qr_session", None)
    if not isinstance(session, XunleiQrSession):
        session = XunleiQrSession()
        service._xunlei_qr_session = session
    return session


def _qr_public_payload(result: Mapping[str, Any]) -> Dict[str, Any]:
    """扫码状态白名单：只回传 QAM 需要的字段，确保不会带出 token/cookie。"""
    data = result if isinstance(result, Mapping) else {}
    return {
        "provider": str(data.get("provider") or ""),
        "stage": str(data.get("stage") or "idle"),
        "message": str(data.get("message") or ""),
        "qr_svg": str(data.get("qr_svg") or ""),
        "account": str(data.get("account") or ""),
        "expires_at": _safe_int(data.get("expires_at"), 0),
        "poll_interval": 1.8,
    }


# 二维码图片的魔数 → MIME。远端 Content-Type 经常把 PNG 标成 image/jpeg，
# 这里按字节纠正；也兼容远端直接带 charset 等参数（aiohttp web.Response 会拒绝）。
_IMAGE_MAGIC_PREFIXES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _sniff_image_content_type(body: bytes, declared: str = "") -> str:
    """返回二维码图片的正确 Content-Type：优先按魔数，无法识别时回退声明的 image/*。"""
    raw = bytes(body or b"")
    for prefix, content_type in _IMAGE_MAGIC_PREFIXES:
        if raw.startswith(prefix):
            return content_type
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    declared_main = str(declared or "").split(";", 1)[0].strip().lower()
    if declared_main.startswith("image/") and len(declared_main) > len("image/"):
        return declared_main
    return "application/octet-stream"


def _baidu_qr_generation(service: Any) -> int:
    """百度扫码会话代号：cancel/clear 自增即可让在途 poll 放弃写 store。"""
    return int(getattr(service, "_baidu_qr_generation", 0) or 0)


def _bump_baidu_qr_generation(service: Any) -> int:
    value = _baidu_qr_generation(service) + 1
    service._baidu_qr_generation = value
    return value


def _provider_qr_generation(service: Any, provider: str) -> int:
    """夸克/迅雷扫码会话代号：cancel 自增让在途 poll 放弃写 store。"""
    return int(getattr(service, f"_{provider}_qr_generation", 0) or 0)


def _bump_provider_qr_generation(service: Any, provider: str) -> int:
    value = _provider_qr_generation(service, provider) + 1
    setattr(service, f"_{provider}_qr_generation", value)
    return value


class LoginFlowMixin:
    """登录编排；由 TianyiService 继承。"""

    def get_cloud_login_url(self) -> str:
        """返回天翼云官方登录网址。"""
        return "https://cloud.189.cn/web/login.html"

    async def get_login_url(self) -> str:
        """返回本地登录桥接页面地址。"""
        target = quote(self.get_cloud_login_url(), safe="")
        return await self._ensure_local_web_ready(f"/tianyi/library/login-bridge?target={target}")

    async def get_library_url(self) -> str:
        """返回本地游戏库网页地址。"""
        return await self._ensure_local_web_ready("/tianyi/library")

    async def peek_login_url(self) -> str:
        """只读取登录桥接地址，不主动启动服务。"""
        target = quote(self.get_cloud_login_url(), safe="")
        return await self._peek_local_web_url(f"/tianyi/library/login-bridge?target={target}")

    async def peek_library_url(self) -> str:
        """只读取游戏库地址，不主动启动服务。"""
        return await self._peek_local_web_url("/tianyi/library")

    async def check_login_state(self) -> tuple[bool, str, str]:
        """校验当前登录态。"""
        cookie = (self.store.login.cookie or "").strip()
        if not cookie:
            return False, "", "未登录"
        try:
            account = await get_user_account(cookie)
        except Exception as exc:
            # 网络/超时/5xx/未知响应属于“验证暂不可用”，不能清空仍然有效的本地登录。
            cached = str(self.store.login.user_account or "").strip()
            return True, cached, f"登录态校验暂不可用（已保留本地登录）：{exc}"

        if not account:
            self.store.clear_login()
            return False, "", "登录态已失效，请重新登录"

        # 登录态有效时刷新账号名。
        self.store.set_login(cookie, account)
        return True, account, "登录态有效"

    def _baidu_web_login_payload(self) -> Dict[str, Any]:
        state = self.store.baidu_login
        return {
            "logged_in": state.logged_in,
            "user_account": state.user_account,
            "message": "已登录" if state.logged_in else "未登录",
        }

    async def check_baidu_web_login_health(self) -> Dict[str, Any]:
        """检查百度网页登录、bdstoken 和转存目录。"""
        cookie = str(self.store.baidu_login.cookie or "").strip()
        if not cookie:
            return {
                "ok": False,
                "stage": "login",
                "message": "未登录百度网盘，请先扫码登录",
                "user": "",
                "vip_type": 0,
                "checks": [],
            }
        return await check_baidu_web_health(cookie)

    async def start_baidu_qr_login(self) -> Dict[str, Any]:
        """百度网页版扫码：返回二维码 data URL。"""
        async with self._baidu_qr_lock:
            # 每次 start 都开启新代号并丢弃旧会话：本次失败时也不留下旧 sign 被继续轮询。
            generation = _bump_baidu_qr_generation(self)
            self._baidu_qr_session = {}
            config.logger.info("Baidu QR start requested")
            try:
                qr = await asyncio.wait_for(request_qr(), timeout=12)
            except asyncio.TimeoutError as exc:
                config.logger.warning("Baidu QR request timed out")
                raise TianyiApiError("获取百度二维码超时（网络/TLS 可能受阻，请重试或运行诊断）") from exc
            except Exception as exc:
                config.logger.warning("Baidu QR request failed: %s", exc)
                raise TianyiApiError(f"获取百度二维码失败：{exc}") from exc
            config.logger.info("Baidu QR ready sign_len=%s", len(str(qr.get("sign", ""))))
            raw = b""
            try:
                raw = await asyncio.wait_for(fetch_qr_image(str(qr.get("imgurl", "") or "")), timeout=6)
            except Exception as exc:
                config.logger.warning("下载百度二维码图片失败: %s", exc)
            qr_data_url = ""
            if raw:
                qr_data_url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
            if generation != _baidu_qr_generation(self):
                raise TianyiApiError("百度扫码登录已取消，请重新获取二维码")
            self._baidu_qr_session = {
                "sign": qr["sign"],
                "imgurl": qr.get("imgurl", ""),
                "cookies": qr.get("cookies") or {},
                "expires_at": _now_wall_ts() + 180,
            }
            return {
                "stage": "waiting",
                "qr_data_url": qr_data_url,
                "qrcode_url": str(qr.get("imgurl", "") or ""),
                "expires_at": self._baidu_qr_session["expires_at"],
                "message": "请用百度 App / 百度网盘 App 扫码登录",
            }

    async def poll_baidu_qr_login(self) -> Dict[str, Any]:
        """轮询百度扫码状态；确认后写入 BDUSS/Cookie。"""
        async with self._baidu_qr_lock:
            generation = _baidu_qr_generation(self)
            session = dict(self._baidu_qr_session or {})
            if not session:
                return {"stage": "idle", "message": "未开始扫码登录", **self._baidu_web_login_payload()}
            if int(session.get("expires_at", 0) or 0) <= _now_wall_ts():
                self._baidu_qr_session = {}
                return {"stage": "expired", "message": "二维码已过期，请重新获取", **self._baidu_web_login_payload()}
            result = await poll_qr(
                str(session.get("sign", "") or ""),
                timeout=8.0,
                cookies=session.get("cookies") if isinstance(session.get("cookies"), dict) else None,
            )
            if generation != _baidu_qr_generation(self):
                # cancel/clear（不等待锁）已生效：放弃本次结果，不写 store。
                self._baidu_qr_session = {}
                return {"stage": "idle", "message": "已取消百度扫码登录", **self._baidu_web_login_payload()}
            stage = str(result.get("status", "") or "")
            if stage == "scanned":
                return {"stage": "scanned", "message": "已扫码，请在手机上确认登录", **self._baidu_web_login_payload()}
            if stage == "error":
                return {"stage": "failed", "message": f"扫码轮询失败：{result.get('error', '')}", **self._baidu_web_login_payload()}
            if stage == "expired":
                self._baidu_qr_session = {}
                return {"stage": "expired", "message": "二维码已失效，请重新获取", **self._baidu_web_login_payload()}
            if stage != "confirmed":
                return {"stage": "waiting", "message": "等待手机扫码…", **self._baidu_web_login_payload()}
            try:
                login = await complete_login(
                    str(result.get("v", "") or ""),
                    cookies=session.get("cookies") if isinstance(session.get("cookies"), dict) else None,
                )
            except BaiduQrError as exc:
                self._baidu_qr_session = {}
                return {"stage": "failed", "message": str(exc), **self._baidu_web_login_payload()}
            if generation != _baidu_qr_generation(self):
                # 换 Cookie 期间用户取消/退出：不落盘，避免取消后又被登录。
                self._baidu_qr_session = {}
                return {"stage": "idle", "message": "已取消百度扫码登录", **self._baidu_web_login_payload()}
            self.store.baidu_login.cookie = str(login.get("cookie", "") or "")
            self.store.baidu_login.user_account = str(login.get("user_account", "") or "")
            self.store.baidu_login.updated_at = _now_wall_ts()
            self._baidu_qr_session = {}
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
            return {"stage": "success", "message": "百度网盘登录成功", **self._baidu_web_login_payload()}

    async def cancel_baidu_qr_login(self) -> Dict[str, Any]:
        # 不等待 _baidu_qr_lock：在途 poll 可能正卡在 8s 长轮询/换 Cookie；自增代号并清
        # 会话后立即返回，在途 poll 返回时发现代号变化会放弃写 store，不会被取消后登录。
        _bump_baidu_qr_generation(self)
        self._baidu_qr_session = {}
        return {"stage": "idle", "message": "已取消百度扫码登录"}

    async def clear_baidu_login(self) -> Dict[str, Any]:
        # 清登录态时一并作废扫码会话（含在途 poll），避免旧二维码把刚清掉的 Cookie 写回。
        _bump_baidu_qr_generation(self)
        self._baidu_qr_session = {}
        self.store.baidu_login.cookie = ""
        self.store.baidu_login.user_account = ""
        self.store.baidu_login.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, **self._baidu_web_login_payload()}

    def _quark_login_payload(self) -> Dict[str, Any]:
        """面板用的夸克登录态载荷（不含 Cookie 值）。"""
        state = self.store.quark_login
        return {
            "logged_in": state.logged_in,
            "user_account": state.user_account,
            "updated_at": state.updated_at,
            "message": "已登录" if state.logged_in else "未登录",
        }

    async def save_quark_cookie(self, cookie: str, user_account: str = "") -> Dict[str, Any]:
        """手动保存夸克网盘 Cookie（浏览器开发者工具复制；暂不提供扫码登录）。"""
        normalized = _normalize_quark_cookie(cookie)
        if not normalized:
            raise TianyiApiError("夸克 Cookie 不能为空", diagnostics={"stage": "quark_login"})
        if len(normalized) > QUARK_COOKIE_MAX_LENGTH:
            raise TianyiApiError("夸克 Cookie 过长（上限 32KB）", diagnostics={"stage": "quark_login"})
        state = self.store.quark_login
        state.cookie = normalized
        state.user_account = str(user_account or "").strip()
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        result = {"ok": True, **self._quark_login_payload()}
        if not state.logged_in:
            result["warning"] = "未检测到 __pus/__puus，登录态可能不可用；请从浏览器复制完整 Cookie"
            result["message"] = "已保存 Cookie，但可能不是有效登录态"
        return result

    async def check_quark_login_health(self) -> Dict[str, Any]:
        """校验夸克网盘登录态（只返回账号/容量摘要，不返回 Cookie）。"""
        cookie = str(self.store.quark_login.cookie or "").strip()
        health = await check_quark_health(cookie)
        # check_quark_health 内部的 _CookieState 会吸收服务端轮换的 __puus 等；
        # 私有键只在 login_flow 这里消费，不进入 RPC 返回（避免把 Cookie 透给前端）。
        raw_updates = health.pop("_credentials_updated", None) if isinstance(health, dict) else None
        ok = bool(health.get("ok"))
        user = str(health.get("user") or "").strip()
        changed = False
        if ok and isinstance(raw_updates, Mapping):
            updated_cookie = str(raw_updates.get("cookie") or "").strip()
            if updated_cookie and updated_cookie != self.store.quark_login.cookie:
                self.store.quark_login.cookie = updated_cookie
                changed = True
        if cookie and ok and user and user != self.store.quark_login.user_account:
            self.store.quark_login.user_account = user
            changed = True
        if changed:
            self.store.quark_login.updated_at = _now_wall_ts()
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
        return {
            "ok": ok,
            "stage": str(health.get("stage") or ("ok" if ok else "error")),
            "message": str(health.get("message") or ""),
            "error": str(health.get("error") or ""),
            "user": user or str(self.store.quark_login.user_account or ""),
            "user_account": str(self.store.quark_login.user_account or ""),
            "member_type": str(health.get("member_type") or ""),
            "total_capacity": _safe_int(health.get("total_capacity"), 0),
            "use_capacity": _safe_int(health.get("use_capacity"), 0),
            "logged_in": bool(self.store.quark_login.logged_in),
        }

    async def clear_quark_login(self) -> Dict[str, Any]:
        """清除夸克网盘登录态（同时取消未完成的扫码会话）。"""
        await self.cancel_quark_qr_login()
        self.store.quark_login.cookie = ""
        self.store.quark_login.user_account = ""
        self.store.quark_login.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, **self._quark_login_payload()}

    async def start_quark_qr_login(self) -> Dict[str, Any]:
        """夸克网盘原生扫码：返回 SVG data URI 二维码（不返回 token）。"""
        async with _qr_lock(self, "_quark_qr_lock"):
            session = _get_quark_qr_session(self)
            result = await session.start()
            config.logger.info("Quark QR start stage=%s", result.get("stage"))
            return {**self._quark_login_payload(), **_qr_public_payload(result)}

    async def poll_quark_qr_login(self) -> Dict[str, Any]:
        """轮询夸克扫码状态；成功时把 Cookie/昵称写入 store.quark_login。"""
        async with _qr_lock(self, "_quark_qr_lock"):
            generation = _provider_qr_generation(self, "quark")
            session = getattr(self, "_quark_qr_session", None)
            if not isinstance(session, QuarkQrSession) or not session.started:
                return {
                    **self._quark_login_payload(),
                    "provider": PROVIDER_QUARK,
                    "stage": "idle",
                    "message": "未开始夸克扫码登录",
                    "qr_svg": "",
                    "account": "",
                    "expires_at": 0,
                    "poll_interval": 1.8,
                }
            result = _qr_public_payload(await session.poll())
            if result["stage"] == "success":
                if generation != _provider_qr_generation(self, "quark"):
                    # 换票期间用户点了取消：丢弃这次凭据，避免取消后又被登录。
                    session.take_credentials()
                    await session.close()
                    return {
                        **self._quark_login_payload(),
                        "provider": PROVIDER_QUARK,
                        "stage": "idle",
                        "message": "已取消夸克扫码登录",
                        "qr_svg": "",
                        "account": "",
                        "expires_at": 0,
                        "poll_interval": 1.8,
                    }
                credentials = session.take_credentials()
                state = self.store.quark_login
                state.cookie = str(credentials.get("cookie") or "").strip()
                state.user_account = str(credentials.get("user_account") or "").strip()
                state.updated_at = _now_wall_ts()
                await asyncio.to_thread(self.store.save)
                self._invalidate_panel_cache(all_data=True)
                result["account"] = state.user_account
                config.logger.info("Quark QR login saved cookie_len=%s", len(state.cookie))
                await session.close()
            return {**self._quark_login_payload(), **result}

    async def cancel_quark_qr_login(self) -> Dict[str, Any]:
        """取消夸克扫码会话（幂等，不修改已保存的登录态）。"""
        # 先自增代号（不等锁）：在途 poll 可能正卡在换票/接口超时上，返回后看到代号
        # 变化会放弃写 store；随后再等锁调用 session.cancel() 收尾/关 HTTP 会话。
        _bump_provider_qr_generation(self, "quark")
        async with _qr_lock(self, "_quark_qr_lock"):
            session = getattr(self, "_quark_qr_session", None)
            if isinstance(session, QuarkQrSession):
                await session.cancel()
            return {
                **self._quark_login_payload(),
                "provider": PROVIDER_QUARK,
                "stage": "idle",
                "message": "已取消夸克扫码登录",
                "qr_svg": "",
                "account": "",
                "expires_at": 0,
                "poll_interval": 1.8,
            }

    def _xunlei_login_payload(self) -> Dict[str, Any]:
        """面板用的迅雷登录态载荷（不含 Authorization/Cookie 值）。"""
        state = self.store.xunlei_login
        return {
            "logged_in": state.logged_in,
            "user_account": state.user_account,
            "updated_at": state.updated_at,
            "has_authorization": bool(str(state.authorization or "").strip()),
            "has_cookie": bool(str(state.cookie or "").strip()),
            "message": "已配置登录凭据" if state.logged_in else "未配置（公开分享可不登录解析）",
        }

    async def save_xunlei_credentials(
        self,
        authorization: str = "",
        cookie: str = "",
        user_account: str = "",
    ) -> Dict[str, Any]:
        """手动保存迅雷网盘 Authorization/Cookie（浏览器开发者工具复制，两者均可选）。

        迅雷公开分享不登录即可解析，因此不强制填写；需要登录的普通分享在解析/取直链
        遇到 401/403 时再提示补充。凭据值不会出现在返回值里。
        """
        normalized_auth = normalize_authorization(authorization)
        normalized_cookie = normalize_cookie(cookie)
        if not normalized_auth and not normalized_cookie:
            raise TianyiApiError(
                "迅雷 Authorization 与 Cookie 不能同时为空",
                diagnostics={"stage": "xunlei_login"},
            )
        if (
            len(normalized_auth) > XUNLEI_CREDENTIAL_MAX_LENGTH
            or len(normalized_cookie) > XUNLEI_CREDENTIAL_MAX_LENGTH
        ):
            raise TianyiApiError(
                "迅雷登录凭据过长（上限 32KB）",
                diagnostics={"stage": "xunlei_login"},
            )
        state = self.store.xunlei_login
        state.authorization = normalized_auth
        state.cookie = normalized_cookie
        state.user_account = str(user_account or "").strip()
        # 手动保存的新凭据不再属于旧的 refresh_token 账号：必须清掉旧 refresh 和
        # expires_at，否则 health/fetch 会拿旧 refresh 刷出旧账号的 authorization。
        state.refresh_token = ""
        state.expires_at = 0
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        result = {"ok": True, **self._xunlei_login_payload()}
        if not normalized_auth:
            result["warning"] = "未填写 Authorization：公开分享可不登录解析，需要登录的分享可能仍会失败"
        return result

    async def check_xunlei_login_health(self) -> Dict[str, Any]:
        """校验迅雷网盘登录凭据（只返回状态摘要，不返回 Authorization/Cookie）。"""
        state = self.store.xunlei_login
        snapshot = xunlei_login_state_snapshot(state)
        authorization = str(state.authorization or "")
        cookie = str(state.cookie or "")
        refresh_token = str(state.refresh_token or "").strip()
        refresh_error = ""
        if refresh_token:
            # 先刷新 access_token（轮换后的 refresh_token 必须立即落盘，哪怕后续健康检查失败）；
            # 刷新失败仍用旧 Authorization 探测一次，避免网络抖动被误报成登录失效。
            try:
                refreshed = await refresh_xunlei_access_token(refresh_token)
            except Exception as exc:
                refresh_error = str(exc)
            else:
                if xunlei_login_state_snapshot(state) != snapshot:
                    # 刷新期间用户手动保存/登出/重新扫码：旧 refresh 的结果必须丢弃，
                    # 不能覆盖新凭据；下面改用当前 store 凭据做健康检查。
                    config.logger.info("迅雷凭据在健康检查刷新期间被修改，丢弃旧刷新结果")
                else:
                    new_auth = str(refreshed.get("authorization") or "").strip()
                    new_refresh = str(refreshed.get("refresh_token") or refresh_token).strip()
                    new_expires = _safe_int(refreshed.get("expires_at"), 0)
                    changed = False
                    if new_auth and new_auth != state.authorization:
                        state.authorization = new_auth
                        authorization = new_auth
                        changed = True
                    if new_refresh and new_refresh != state.refresh_token:
                        state.refresh_token = new_refresh
                        changed = True
                    if new_expires and new_expires != state.expires_at:
                        state.expires_at = new_expires
                        changed = True
                    if changed:
                        state.updated_at = _now_wall_ts()
                        await asyncio.to_thread(self.store.save)
                        self._invalidate_panel_cache(all_data=True)
                    snapshot = xunlei_login_state_snapshot(state)
        if xunlei_login_state_snapshot(state) != snapshot:
            # 刷新（含失败）期间 store 已被改动：重新读当前凭据再探测。
            authorization = str(state.authorization or "")
            cookie = str(state.cookie or "")
            refresh_error = ""
            snapshot = xunlei_login_state_snapshot(state)
        health_snapshot = snapshot
        health = await check_xunlei_health(
            authorization,
            cookie,
        )
        ok = bool(health.get("ok"))
        user = str(health.get("user") or "").strip()
        if (
            xunlei_login_state_snapshot(state) == health_snapshot
            and ok
            and user
            and user != state.user_account
        ):
            state.user_account = user
            state.updated_at = _now_wall_ts()
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
        message = str(health.get("message") or "")
        error = str(health.get("error") or "")
        if not ok and refresh_error:
            suffix = f"；access_token 刷新失败：{refresh_error}"
            message = f"{message or '迅雷网盘登录校验失败'}{suffix}"
            error = error or refresh_error
        return {
            "ok": ok,
            "stage": str(health.get("stage") or ("ok" if ok else "error")),
            "message": message,
            "error": error,
            "user": user or str(state.user_account or ""),
            "user_account": str(state.user_account or ""),
            "has_authorization": bool(str(state.authorization or "").strip()),
            "has_cookie": bool(str(state.cookie or "").strip()),
            "logged_in": bool(state.logged_in),
            "expires_at": _safe_int(state.expires_at, 0),
        }

    async def clear_xunlei_login(self) -> Dict[str, Any]:
        """清除迅雷网盘登录凭据（同时取消未完成的扫码会话）。"""
        await self.cancel_xunlei_qr_login()
        state = self.store.xunlei_login
        state.authorization = ""
        state.cookie = ""
        state.refresh_token = ""
        state.user_account = ""
        state.expires_at = 0
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, **self._xunlei_login_payload()}

    async def start_xunlei_qr_login(self) -> Dict[str, Any]:
        """迅雷网盘原生扫码（OAuth device code）：返回 SVG data URI 二维码。"""
        async with _qr_lock(self, "_xunlei_qr_lock"):
            session = _get_xunlei_qr_session(self)
            result = await session.start()
            config.logger.info("Xunlei QR start stage=%s", result.get("stage"))
            return {**self._xunlei_login_payload(), **_qr_public_payload(result)}

    async def poll_xunlei_qr_login(self) -> Dict[str, Any]:
        """轮询迅雷扫码状态；成功时把 Authorization/refresh_token 写入 store。"""
        async with _qr_lock(self, "_xunlei_qr_lock"):
            generation = _provider_qr_generation(self, "xunlei")
            session = getattr(self, "_xunlei_qr_session", None)
            if not isinstance(session, XunleiQrSession) or not session.started:
                return {
                    **self._xunlei_login_payload(),
                    "provider": PROVIDER_XUNLEI,
                    "stage": "idle",
                    "message": "未开始迅雷扫码登录",
                    "qr_svg": "",
                    "account": "",
                    "expires_at": 0,
                    "poll_interval": 1.8,
                }
            result = _qr_public_payload(await session.poll())
            if result["stage"] == "success":
                if generation != _provider_qr_generation(self, "xunlei"):
                    # 换 token/资料期间用户点了取消：丢弃凭据，不写 store。
                    session.take_credentials()
                    await session.close()
                    return {
                        **self._xunlei_login_payload(),
                        "provider": PROVIDER_XUNLEI,
                        "stage": "idle",
                        "message": "已取消迅雷扫码登录",
                        "qr_svg": "",
                        "account": "",
                        "expires_at": 0,
                        "poll_interval": 1.8,
                    }
                credentials = session.take_credentials()
                state = self.store.xunlei_login
                state.authorization = str(credentials.get("authorization") or "").strip()
                # 扫码只发 Authorization + refresh_token；旧的手动 Cookie 属于旧凭据，
                # 必须清掉，避免后续请求同时带新旧两个账号的 Cookie。
                state.cookie = ""
                state.refresh_token = str(credentials.get("refresh_token") or "").strip()
                state.expires_at = _safe_int(credentials.get("expires_at"), 0)
                state.user_account = str(credentials.get("user_account") or "").strip()
                state.updated_at = _now_wall_ts()
                await asyncio.to_thread(self.store.save)
                self._invalidate_panel_cache(all_data=True)
                result["account"] = state.user_account
                config.logger.info(
                    "Xunlei QR login saved auth_len=%s refresh=%s",
                    len(state.authorization),
                    bool(state.refresh_token),
                )
                await session.close()
            return {**self._xunlei_login_payload(), **result}

    async def cancel_xunlei_qr_login(self) -> Dict[str, Any]:
        """取消迅雷扫码会话（幂等，不修改已保存的登录态）。"""
        _bump_provider_qr_generation(self, "xunlei")
        async with _qr_lock(self, "_xunlei_qr_lock"):
            session = getattr(self, "_xunlei_qr_session", None)
            if isinstance(session, XunleiQrSession):
                await session.cancel()
            return {
                **self._xunlei_login_payload(),
                "provider": PROVIDER_XUNLEI,
                "stage": "idle",
                "message": "已取消迅雷扫码登录",
                "qr_svg": "",
                "account": "",
                "expires_at": 0,
                "poll_interval": 1.8,
            }

    def _baidu_openapi_payload(self) -> Dict[str, Any]:
        state = self.store.baidu_openapi
        return {
            "configured": state.configured,
            "logged_in": state.logged_in,
            "user_account": state.user_account,
            "expires_at": state.expires_at,
            "message": "已授权" if state.logged_in else ("已配置应用，待授权" if state.configured else "未配置"),
        }

    def _baidu_openapi_credentials(self) -> tuple[str, str]:
        state = self.store.baidu_openapi
        app_key = str(state.app_key or os.getenv("FREEDECKCY_BAIDU_OPENAPI_APP_KEY", "") or "").strip()
        secret_key = str(state.secret_key or os.getenv("FREEDECKCY_BAIDU_OPENAPI_SECRET_KEY", "") or "").strip()
        return app_key, secret_key

    async def get_baidu_openapi_authorize_url(self) -> Dict[str, Any]:
        app_key, secret_key = self._baidu_openapi_credentials()
        if not app_key or not secret_key:
            raise BaiduOpenApiError("请先填写百度网盘开放平台 App Key 与 Secret Key")
        return {
            "url": build_baidu_oauth_authorize_url(app_key=app_key),
            "redirect_uri": "oob",
            "message": "在浏览器授权后把页面显示的授权码粘贴回来",
        }

    async def start_baidu_openapi_device_login(self) -> Dict[str, Any]:
        """官方设备码扫码登录：返回二维码 data URL 与用户码。"""
        app_key, secret_key = self._baidu_openapi_credentials()
        if not app_key or not secret_key:
            raise BaiduOpenApiError("请先填写百度开放平台 App Key 与 Secret Key")
        async with self._baidu_device_lock:
            data = await request_baidu_device_code(app_key=app_key)
            qr_data_url = ""
            qrcode_url = str(data.get("qrcode_url", "") or "").strip()
            if qrcode_url:
                try:
                    timeout = aiohttp.ClientTimeout(total=15)
                    async with aiohttp.ClientSession(timeout=timeout, connector=make_aiohttp_connector()) as session:
                        async with session.get(qrcode_url, headers={"User-Agent": "pan.baidu.com"}) as response:
                            if response.status == 200:
                                raw = await response.read()
                                if 0 < len(raw) <= 2 * 1024 * 1024:
                                    qr_data_url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
                except Exception as exc:
                    config.logger.warning("下载百度二维码失败: %s", exc)
            self._baidu_device_login = {
                "device_code": data["device_code"],
                "user_code": data["user_code"],
                "qrcode_url": qrcode_url,
                "verification_url": data.get("verification_url", ""),
                "expires_at": _now_wall_ts() + max(60, int(data.get("expires_in", 300))),
                "interval": max(5, int(data.get("interval", 5))),
                "app_key": app_key,
            }
            return {
                "stage": "waiting",
                "qr_data_url": qr_data_url,
                "qrcode_url": qrcode_url,
                "user_code": self._baidu_device_login["user_code"],
                "verification_url": self._baidu_device_login["verification_url"],
                "expires_at": self._baidu_device_login["expires_at"],
                "interval": self._baidu_device_login["interval"],
                "message": "请用百度 App / 百度网盘 App 扫码并确认授权",
            }

    async def poll_baidu_openapi_device_login(self) -> Dict[str, Any]:
        """轮询扫码结果；成功时写入 token 并返回 logged_in。"""
        async with self._baidu_device_lock:
            session = dict(self._baidu_device_login or {})
            if not session:
                return {"stage": "idle", "message": "未开始扫码登录", **self._baidu_openapi_payload()}
            if int(session.get("expires_at", 0) or 0) <= _now_wall_ts():
                self._baidu_device_login = {}
                return {"stage": "expired", "message": "二维码已过期，请重新获取", **self._baidu_openapi_payload()}

            app_key, secret_key = self._baidu_openapi_credentials()
            try:
                tokens = await poll_baidu_device_token(
                    app_key=app_key,
                    secret_key=secret_key,
                    device_code=str(session.get("device_code", "") or ""),
                )
            except BaiduOpenApiError as exc:
                diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                payload = diagnostics.get("response") if isinstance(diagnostics.get("response"), dict) else {}
                error = str(diagnostics.get("error", "") or payload.get("error", "") or "").lower()
                if error in {"authorization_pending", "slow_down", "authorization_waiting"}:
                    return {"stage": "waiting", "message": "等待手机确认授权…", "interval": session.get("interval", 5)}
                self._baidu_device_login = {}
                return {"stage": "failed", "message": str(exc), **self._baidu_openapi_payload()}

            user_account = ""
            try:
                info = await fetch_baidu_openapi_user_info(access_token=str(tokens.get("access_token", "") or ""))
                user_account = str(
                    info.get("netdisk_name") or info.get("user_name") or info.get("uk") or ""
                ).strip()
            except Exception as exc:
                config.logger.warning("Baidu device user info failed: %s", exc)
            state = self.store.baidu_openapi
            state.app_key = app_key
            state.secret_key = secret_key
            state.access_token = str(tokens.get("access_token", "") or "")
            state.refresh_token = str(tokens.get("refresh_token", "") or "")
            state.expires_at = _safe_int(tokens.get("expires_at"), 0)
            state.user_account = user_account
            state.updated_at = _now_wall_ts()
            self._baidu_device_login = {}
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
            return {"stage": "success", "message": "百度网盘扫码授权成功", "user_account": user_account, **self._baidu_openapi_payload()}

    async def cancel_baidu_openapi_device_login(self) -> Dict[str, Any]:
        async with self._baidu_device_lock:
            self._baidu_device_login = {}
        return {"stage": "idle", "message": "已取消扫码登录"}

    async def set_baidu_openapi_app(self, app_key: str = "", secret_key: str = "") -> Dict[str, Any]:
        normalized_key = str(app_key or "").strip()
        normalized_secret = str(secret_key or "").strip()
        if not normalized_key and not normalized_secret:
            self.store.baidu_openapi = type(self.store.baidu_openapi)()
            await asyncio.to_thread(self.store.save)
            self._invalidate_panel_cache(all_data=True)
            return {"ok": True, **self._baidu_openapi_payload()}
        if not normalized_key or not normalized_secret:
            raise BaiduOpenApiError("App Key 与 Secret Key 必须同时填写")
        state = self.store.baidu_openapi
        if state.app_key != normalized_key or state.secret_key != normalized_secret:
            state.access_token = ""
            state.refresh_token = ""
            state.expires_at = 0
            state.user_account = ""
        state.app_key = normalized_key
        state.secret_key = normalized_secret
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, **self._baidu_openapi_payload()}

    async def exchange_baidu_openapi_code(self, code: str = "") -> Dict[str, Any]:
        normalized_code = str(code or "").strip()
        if not normalized_code:
            raise BaiduOpenApiError("请填写授权码")
        app_key, secret_key = self._baidu_openapi_credentials()
        if not app_key or not secret_key:
            raise BaiduOpenApiError("请先配置 App Key 与 Secret Key")
        tokens = await exchange_baidu_oauth_code(app_key=app_key, secret_key=secret_key, code=normalized_code)
        access_token = str(tokens.get("access_token", "") or "").strip()
        refresh_token = str(tokens.get("refresh_token", "") or "").strip()
        if not access_token or not refresh_token:
            raise BaiduOpenApiError("百度授权返回的 access_token/refresh_token 为空")
        user_account = ""
        try:
            user_info = await fetch_baidu_openapi_user_info(access_token=access_token)
            user_account = str(user_info.get("netdisk_name") or user_info.get("user_name") or user_info.get("uk") or "").strip()
        except Exception as exc:
            config.logger.warning("Baidu OpenAPI user info failed: %s", exc)
        state = self.store.baidu_openapi
        state.app_key = app_key
        state.secret_key = secret_key
        state.access_token = access_token
        state.refresh_token = refresh_token
        state.expires_at = _safe_int(tokens.get("expires_at"), 0)
        state.user_account = user_account
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, "user_account": user_account, "message": "百度网盘授权成功", **self._baidu_openapi_payload()}

    async def clear_baidu_openapi_login(self) -> Dict[str, Any]:
        state = self.store.baidu_openapi
        state.access_token = ""
        state.refresh_token = ""
        state.expires_at = 0
        state.user_account = ""
        state.updated_at = _now_wall_ts()
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(all_data=True)
        return {"ok": True, **self._baidu_openapi_payload()}

    async def check_baidu_openapi_login_state(self) -> Dict[str, Any]:
        state = self.store.baidu_openapi
        app_key, secret_key = self._baidu_openapi_credentials()
        configured = bool(app_key and secret_key)
        if not configured:
            return {"configured": False, "logged_in": False, "user_account": "", "expires_at": 0, "message": "未配置百度开放平台应用"}
        if not state.logged_in:
            return {"configured": True, "logged_in": False, "user_account": "", "expires_at": 0, "message": "已配置应用，待授权"}
        token = state.access_token
        try:
            if state.expires_at and state.expires_at <= _now_wall_ts() + 60:
                token = await self._ensure_baidu_openapi_access_token(force_refresh=True)
            account = state.user_account
            if not account:
                info = await fetch_baidu_openapi_user_info(access_token=token)
                account = str(info.get("netdisk_name") or info.get("user_name") or info.get("uk") or "").strip()
                state.user_account = account
                await asyncio.to_thread(self.store.save)
            return {"configured": True, "logged_in": True, "user_account": account, "expires_at": state.expires_at, "message": "登录态有效"}
        except Exception as exc:
            return {"configured": True, "logged_in": False, "user_account": state.user_account, "expires_at": state.expires_at, "message": f"百度授权失效：{exc}"}

    async def _ensure_baidu_openapi_access_token(self, force_refresh: bool = False) -> str:
        state = self.store.baidu_openapi
        app_key, secret_key = self._baidu_openapi_credentials()
        if not app_key or not secret_key:
            raise BaiduOpenApiError("请先在设置中配置百度网盘开放平台 App Key/Secret Key")
        if not state.logged_in:
            raise BaiduOpenApiError("请先完成百度网盘授权（设置 → 百度网盘 OpenAPI）")
        now = _now_wall_ts()
        if not force_refresh and state.access_token and (not state.expires_at or state.expires_at > now + 300):
            return state.access_token
        refresh_token = str(state.refresh_token or os.getenv("FREEDECKCY_BAIDU_OPENAPI_REFRESH_TOKEN", "") or "").strip()
        if not refresh_token:
            raise BaiduOpenApiError("百度 refresh_token 为空，请重新授权")
        tokens = await refresh_baidu_oauth_token(app_key=app_key, secret_key=secret_key, refresh_token=refresh_token)
        access_token = str(tokens.get("access_token", "") or "").strip()
        if not access_token:
            raise BaiduOpenApiError("百度刷新 access_token 失败")
        state.access_token = access_token
        state.refresh_token = str(tokens.get("refresh_token", "") or refresh_token).strip()
        state.expires_at = _safe_int(tokens.get("expires_at"), 0)
        state.updated_at = now
        await asyncio.to_thread(self.store.save)
        return access_token

    async def save_manual_cookie(self, cookie: str, user_account: str = "") -> Dict[str, Any]:
        """手动保存 cookie。"""
        normalized = (cookie or "").strip()
        if not normalized:
            raise TianyiApiError("cookie 不能为空")
        account = (user_account or "").strip()
        if not account:
            fetched = await get_user_account(normalized)
            if not fetched:
                raise TianyiApiError("cookie 无效，请重新获取")
            account = fetched
        self.store.set_login(normalized, account)
        await self._set_capture_state(
            stage="completed",
            message=f"已保存 cookie，登录账号：{account}",
            reason="",
            next_action="",
            user_account=account,
            diagnostics={"source": "manual_cookie"},
        )
        return {"logged_in": True, "user_account": account, "message": "登录态已保存"}

    async def clear_login(self) -> Dict[str, Any]:
        """清理本地登录态。"""
        self.store.clear_login()
        self._invalidate_panel_cache(all_data=True)
        async with self._qr_login_lock:
            await self._close_qr_login_context_locked()
            await self._set_qr_login_state(
                session_id="",
                stage="idle",
                message="未开始",
                reason="",
                next_action="",
                user_account="",
                image_url="",
                expires_at=0,
                diagnostics={},
            )
        await self._set_capture_state(
            stage="idle",
            message="未开始",
            reason="",
            next_action="",
            user_account="",
            diagnostics={},
        )
        await self._cancel_cloud_save_task()
        await self._set_cloud_save_state(
            stage="idle",
            running=False,
            message="未开始",
            reason="login_cleared",
            progress=0.0,
            current_game="",
            total_games=0,
            processed_games=0,
            uploaded=0,
            skipped=0,
            failed=0,
            results=[],
            diagnostics={},
        )
        return {"logged_in": False, "user_account": "", "message": "已清理登录态"}

    async def start_qr_login(self) -> Dict[str, Any]:
        """启动后端二维码登录会话。"""
        async with self._qr_login_lock:
            await self._close_qr_login_context_locked()
            start_deadline = time.monotonic() + QR_LOGIN_START_TIMEOUT_SECONDS

            try:
                check_timeout = max(0.2, min(8.0, start_deadline - time.monotonic()))
                login_ok, account, message = await asyncio.wait_for(
                    self.check_login_state(), timeout=check_timeout
                )
            except asyncio.TimeoutError:
                login_ok, account, message = False, "", "登录态检查超时，继续扫码"
            if login_ok and account and not str(message).startswith("登录态校验暂不可用"):
                await self._set_qr_login_state(
                    session_id="",
                    stage="completed",
                    message=f"检测到有效登录态：{account}",
                    reason="",
                    next_action="",
                    user_account=account,
                    image_url="",
                    expires_at=0,
                    diagnostics={"source": "stored_cookie", "check_message": message},
                )
                return dict(self._qr_login_state)

            session_id = uuid.uuid4().hex
            created_at = _now_wall_ts()
            expires_at = created_at + QR_LOGIN_SESSION_TIMEOUT_SECONDS
            timeout = aiohttp.ClientTimeout(total=QR_LOGIN_HTTP_TIMEOUT_SECONDS)
            ssl_context, tls_diag = self._build_qr_ssl_context()
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            client = aiohttp.ClientSession(
                timeout=timeout,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
                connector=connector,
            )
            context: Dict[str, Any] = {
                "session_id": session_id,
                "client": client,
                "created_at": created_at,
                "expires_at": expires_at,
                "poll_count": 0,
                "tls_diag": tls_diag,
            }

            try:
                bootstrap = await asyncio.wait_for(
                    self._bootstrap_qr_login_context(context),
                    timeout=max(0.2, start_deadline - time.monotonic()),
                )
                context.update(bootstrap)
                context["image_url"] = f"/api/tianyi/login/qr/image?session_id={session_id}&_ts={_now_wall_ts()}"
                self._qr_login_context = context

                await self._set_qr_login_state(
                    session_id=session_id,
                    stage="running",
                    message="请使用天翼云盘 App 扫码登录",
                    reason="waiting_scan",
                    next_action="scan_qr",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics={
                        "source": "qr_api",
                        "created_at": created_at,
                        "expires_at": expires_at,
                        "req_id": str(context.get("req_id", "")),
                        "bootstrap": dict(context.get("bootstrap_diag") or {}),
                        "tls": tls_diag,
                    },
                )
                return dict(self._qr_login_state)
            except Exception as exc:
                await self._safe_close_client_session(client)
                error_text = str(exc)
                reason = "qr_start_timeout" if isinstance(exc, asyncio.TimeoutError) else "qr_start_failed"
                if "CERTIFICATE_VERIFY_FAILED" in error_text.upper() or "certificate verify failed" in error_text.lower():
                    reason = "ssl_verify_failed"
                message = "二维码会话启动超时，请重试" if reason == "qr_start_timeout" else f"二维码会话启动失败：{exc}"
                await self._set_qr_login_state(
                    session_id="",
                    stage="failed",
                    message=message,
                    reason=reason,
                    next_action="retry",
                    user_account="",
                    image_url="",
                    expires_at=0,
                    diagnostics={
                        "exception": error_text,
                        "tls": tls_diag,
                    },
                )
                return dict(self._qr_login_state)

    async def poll_qr_login(self, session_id: str = "") -> Dict[str, Any]:
        """轮询二维码登录状态。"""
        async with self._qr_login_lock:
            context = self._qr_login_context
            if context is None:
                return dict(self._qr_login_state)

            current_id = str(context.get("session_id", ""))
            if session_id and session_id != current_id:
                return dict(self._qr_login_state)

            expires_at = int(context.get("expires_at") or 0)
            now_ts = _now_wall_ts()
            if expires_at > 0 and now_ts >= expires_at:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="failed",
                    message="二维码已过期，请刷新后重试",
                    reason="qr_expired",
                    next_action="retry",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics={"poll_count": int(context.get("poll_count") or 0)},
                )
                await self._close_qr_login_context_locked()
                return dict(self._qr_login_state)

            client = context.get("client")
            if not isinstance(client, aiohttp.ClientSession):
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="failed",
                    message="二维码会话异常，请刷新后重试",
                    reason="qr_context_invalid",
                    next_action="retry",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics={},
                )
                await self._close_qr_login_context_locked()
                return dict(self._qr_login_state)

            state_payload = self._refresh_qr_login_state_payload(context)
            headers = self._build_qr_headers(
                req_id=str(context.get("req_id", "")),
                lt=str(context.get("lt", "")),
                referer=str(context.get("login_page_url", "")),
                user_finger=str(context.get("user_finger", "")),
            )

            try:
                async with client.post(
                    "https://open.e.189.cn/api/logbox/oauth2/qrcodeLoginState.do",
                    data=state_payload,
                    headers=headers,
                ) as resp:
                    raw_text = await resp.text()
                    if resp.status >= 400:
                        raise TianyiApiError(f"二维码状态接口失败 status={resp.status}")
            except Exception as exc:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="running",
                    message="状态轮询失败，正在重试...",
                    reason="poll_exception",
                    next_action="wait",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics={"exception": str(exc), "poll_count": int(context.get("poll_count") or 0)},
                )
                return dict(self._qr_login_state)

            try:
                payload = self._parse_json_like_text(raw_text)
            except Exception as exc:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="running",
                    message="状态解析失败，正在重试...",
                    reason="poll_parse_failed",
                    next_action="wait",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics={"exception": str(exc), "raw": str(raw_text)[:320]},
                )
                return dict(self._qr_login_state)

            status_code = self._extract_qr_status_code(payload)
            context["poll_count"] = int(context.get("poll_count") or 0) + 1

            poll_diag: Dict[str, Any] = {
                "poll_count": int(context.get("poll_count") or 0),
                "status_code": status_code,
            }

            if status_code == QR_STATUS_SUCCESS:
                redirect_url = self._extract_qr_redirect_url(payload)
                account, cookie, verify_reason = await self._finalize_qr_login_success(
                    context=context,
                    redirect_url=redirect_url,
                )
                poll_diag["redirect"] = self._summarize_qr_redirect_url(redirect_url)
                poll_diag["finalize"] = dict(context.get("finalize_diag") or {})
                if verify_reason:
                    poll_diag["verify_reason"] = verify_reason

                if account and cookie:
                    self.store.set_login(cookie, account)
                    await self._set_qr_login_state(
                        session_id=current_id,
                        stage="completed",
                        message=f"登录成功：{account}",
                        reason="",
                        next_action="",
                        user_account=account,
                        image_url=str(context.get("image_url", "")),
                        expires_at=expires_at,
                        diagnostics=poll_diag,
                    )
                    await self._close_qr_login_context_locked()
                    return dict(self._qr_login_state)

                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="failed",
                    message="扫码已确认，但未拿到有效登录态",
                    reason="qr_cookie_verify_failed",
                    next_action="retry",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics=poll_diag,
                )
                await self._close_qr_login_context_locked()
                return dict(self._qr_login_state)

            if status_code in QR_STATUS_EXPIRED:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="failed",
                    message="二维码已失效，请刷新后重试",
                    reason="qr_expired",
                    next_action="retry",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics=poll_diag,
                )
                await self._close_qr_login_context_locked()
                return dict(self._qr_login_state)

            if status_code in QR_STATUS_SCANNED_WAIT_CONFIRM:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="running",
                    message="已扫码，请在手机上确认登录",
                    reason="await_confirm",
                    next_action="confirm_on_phone",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics=poll_diag,
                )
                return dict(self._qr_login_state)

            if status_code in QR_STATUS_NEED_EXTRA_VERIFY:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="failed",
                    message="账号触发二次验证，请在天翼云官方页面完成验证后重试",
                    reason="need_extra_verify",
                    next_action="open_official_login",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics=poll_diag,
                )
                # 该终态无法在本会话内继续：与 expired/failed 一样关掉上下文，避免
                # aiohttp ClientSession 泄漏，也让后续 poll 不再拿到旧二维码状态。
                await self._close_qr_login_context_locked()
                return dict(self._qr_login_state)

            if status_code in QR_STATUS_WAITING:
                await self._set_qr_login_state(
                    session_id=current_id,
                    stage="running",
                    message="等待扫码登录",
                    reason="waiting_scan",
                    next_action="scan_qr",
                    user_account="",
                    image_url=str(context.get("image_url", "")),
                    expires_at=expires_at,
                    diagnostics=poll_diag,
                )
                return dict(self._qr_login_state)

            await self._set_qr_login_state(
                session_id=current_id,
                stage="running",
                message="正在等待登录状态更新...",
                reason="polling",
                next_action="wait",
                user_account="",
                image_url=str(context.get("image_url", "")),
                expires_at=expires_at,
                diagnostics=poll_diag,
            )
            return dict(self._qr_login_state)

    async def stop_qr_login(self, session_id: str = "") -> Dict[str, Any]:
        """停止二维码登录会话。"""
        async with self._qr_login_lock:
            context = self._qr_login_context
            if context is not None:
                current_id = str(context.get("session_id", ""))
                if not session_id or session_id == current_id:
                    await self._close_qr_login_context_locked()
                    await self._set_qr_login_state(
                        session_id=current_id,
                        stage="stopped",
                        message="已停止二维码登录",
                        reason="qr_stopped",
                        next_action="retry",
                        user_account="",
                        image_url="",
                        expires_at=0,
                        diagnostics={},
                    )
                    return dict(self._qr_login_state)
            return dict(self._qr_login_state)

    async def get_qr_login_state(self) -> Dict[str, Any]:
        """读取二维码登录状态。"""
        return dict(self._qr_login_state)

    async def get_qr_login_image(self, session_id: str = "") -> Tuple[bytes, str]:
        """读取二维码图片二进制。"""
        async with self._qr_login_lock:
            context = self._qr_login_context
            if context is None:
                raise TianyiApiError("二维码会话不存在，请先刷新二维码")

            current_id = str(context.get("session_id", ""))
            if session_id and session_id != current_id:
                raise TianyiApiError("二维码会话已更新，请刷新页面")

            client = context.get("client")
            if not isinstance(client, aiohttp.ClientSession):
                raise TianyiApiError("二维码会话异常，请刷新二维码")

            image_remote_url = str(context.get("image_remote_url", ""))
            if not image_remote_url:
                raise TianyiApiError("二维码地址缺失，请刷新二维码")

            headers = self._build_qr_headers(
                req_id=str(context.get("req_id", "")),
                lt=str(context.get("lt", "")),
                referer=str(context.get("login_page_url", "")),
                user_finger=str(context.get("user_finger", "")),
            )
            async with client.get(image_remote_url, headers=headers) as resp:
                if resp.status >= 400:
                    raise TianyiApiError(f"二维码图片获取失败 status={resp.status}")
                declared_content_type = str(resp.headers.get("Content-Type", "") or "")
                body = await resp.read()
                if not body:
                    raise TianyiApiError("二维码图片为空，请刷新二维码")
                return body, _sniff_image_content_type(body, declared_content_type)

    async def start_login_capture(self, timeout_seconds: int = CAPTURE_DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """启动自动 Cookie 采集流程。"""
        try:
            timeout = int(timeout_seconds or CAPTURE_DEFAULT_TIMEOUT_SECONDS)
        except Exception:
            timeout = CAPTURE_DEFAULT_TIMEOUT_SECONDS
        timeout = max(CAPTURE_MIN_TIMEOUT_SECONDS, min(CAPTURE_MAX_TIMEOUT_SECONDS, timeout))

        async with self._capture_lock:
            if self._capture_task and not self._capture_task.done():
                self._capture_task.cancel()
                try:
                    await self._capture_task
                except BaseException:
                    pass

            quick_diag: Dict[str, Any] = {"timeout_seconds": timeout}
            await self._set_capture_state(
                stage="starting",
                message="正在检查当前登录态...",
                reason="",
                next_action="",
                user_account="",
                diagnostics=quick_diag,
            )

            # 优先走本地已存登录态的快速校验，避免用户已登录却仍等待超时。
            login_ok, account, login_message = await self.check_login_state()
            quick_diag["check_message"] = login_message
            if login_ok and account and not str(login_message).startswith("登录态校验暂不可用"):
                await self._set_capture_state(
                    stage="completed",
                    message=f"检测到有效登录态：{account}",
                    reason="",
                    next_action="",
                    user_account=account,
                    diagnostics={"source": "stored_cookie", "check_message": login_message},
                    source_attempts=["stored_cookie"],
                    success_source="stored_cookie",
                    source_diagnostics={
                        "stored_cookie": {
                            "ok": True,
                            "reason": "",
                            "message": login_message,
                        }
                    },
                )
                return dict(self._capture_state)

            # 入页后立即执行一次双通道采集尝试，命中即马上回传并落盘。
            initial_attempt = await self._attempt_capture_sources_once()
            quick_diag["initial_reason"] = str(initial_attempt.get("reason", ""))
            quick_diag["main_landing_detected"] = bool(initial_attempt.get("main_landing_detected"))
            quick_diag["source_diagnostics"] = dict(initial_attempt.get("source_diagnostics") or {})

            if bool(initial_attempt.get("success")):
                resolved_cookie = str(initial_attempt.get("cookie", "") or "")
                resolved_account = str(initial_attempt.get("account", "") or "")
                success_source = str(initial_attempt.get("success_source", "") or "")
                if resolved_cookie and resolved_account:
                    self.store.set_login(resolved_cookie, resolved_account)
                    await self._set_capture_state(
                        stage="completed",
                        message=f"登录成功：{resolved_account}",
                        reason="",
                        next_action="",
                        user_account=resolved_account,
                        diagnostics={
                            "source": "initial_dual_source_probe",
                            "success_source": success_source,
                            "main_landing_detected": bool(initial_attempt.get("main_landing_detected")),
                        },
                        source_attempts=list(initial_attempt.get("source_attempts") or []),
                        success_source=success_source,
                        source_diagnostics=dict(initial_attempt.get("source_diagnostics") or {}),
                    )
                    return dict(self._capture_state)

            await self._set_capture_state(
                stage="starting",
                message="正在启动持续采集，请在网页完成扫码登录...",
                reason="",
                next_action="",
                user_account="",
                diagnostics=quick_diag,
                source_attempts=list(initial_attempt.get("source_attempts") or []),
                success_source="",
                source_diagnostics=dict(initial_attempt.get("source_diagnostics") or {}),
            )
            self._capture_task = asyncio.create_task(
                self._capture_loop(timeout_seconds=timeout, seed_diagnostics=quick_diag),
                name="freedeckcy_tianyi_capture",
            )
            return dict(self._capture_state)

    async def stop_login_capture(self) -> Dict[str, Any]:
        """停止自动 Cookie 采集流程。"""
        async with self._capture_lock:
            if self._capture_task and not self._capture_task.done():
                self._capture_task.cancel()
                try:
                    await self._capture_task
                except BaseException:
                    pass
            self._capture_task = None

            await self._set_capture_state(
                stage="stopped",
                message="已停止自动采集，可改用手动 Cookie",
                reason="capture_stopped",
                next_action="manual_cookie",
                user_account="",
                diagnostics={},
            )
            return dict(self._capture_state)

    async def get_login_capture_status(self) -> Dict[str, Any]:
        """读取当前自动采集状态。"""
        return dict(self._capture_state)
