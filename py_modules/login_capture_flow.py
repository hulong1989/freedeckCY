"""登录采集域：扫码上下文、浏览器 Cookie 采集、本地 Web 探活。

从 tianyi_service.TianyiService 拆出的登录采集叶子域（P0 渐进拆分，阶段 3A）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import ssl
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

import aiohttp
import config
from yarl import URL

from service_common import LocalWebNotReadyError, _now_wall_ts
from tianyi_client import (
    QR_FAST_HTTP_TIMEOUT, QR_LOGIN_FINALIZE_TIMEOUT_SECONDS, QR_LOGIN_VERIFY_TIMEOUT_SECONDS,
    TIANYI_PC_CHANNEL_ID, TIANYI_PC_CLIENT_TYPE, TIANYI_PC_VERSION,
    TIANYI_QR_APP_CONF_URL, TIANYI_QR_APP_ID, TIANYI_QR_CLIENT_TYPE, TIANYI_QR_IMAGE_URL,
    TIANYI_QR_LOGIN_CLIENT_TYPE, TIANYI_QR_LOGIN_URL, TIANYI_QR_MAIN_URL, TIANYI_QR_RETURN_URL,
    TIANYI_QR_SESSION_URL, TIANYI_QR_SSO_LOGIN_FALLBACK_URL, TIANYI_QR_SSO_LOGIN_URL,
    TIANYI_QR_STATE_URL, TIANYI_QR_UA, TIANYI_QR_UUID_URL, TIANYI_USER_FINGER_FILE,
    TianyiApiError, _format_tianyi_login_date, _parse_qr_login_page_params, _qr_bool_text,
    _qr_result_is_success, get_user_account,
)

# 登录模块尚未拆分前的共用成功码（值与主文件 QR_STATUS_SUCCESS 一致）。
QR_STATUS_SUCCESS = 0

LOCAL_WEB_READY_TIMEOUT_SECONDS = 3.0

LOCAL_WEB_PROBE_TIMEOUT_SECONDS = 1.2

CDP_ENDPOINT_PORTS = (8080, 9222)

TIANYI_HOST_KEYWORDS = ("cloud.189.cn", "h5.cloud.189.cn", "open.e.189.cn", "189.cn")

CAPTURE_LOOP_WINDOW = 8

CAPTURE_LOOP_CORE_HOSTS = ("cloud.189.cn", "h5.cloud.189.cn")

COOKIE_CAPTURE_SOURCES = ("cdp", "cookie_db")

COOKIE_DB_MAX_ROWS = 600

QR_CA_CANDIDATE_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
    "/etc/openssl/certs/ca-certificates.crt",
)

class LoginCaptureFlowMixin:
    """登录采集编排；由 TianyiService 继承。"""

    async def _set_qr_login_state(
        self,
        *,
        session_id: str,
        stage: str,
        message: str,
        reason: str,
        next_action: str,
        user_account: str,
        image_url: str,
        expires_at: int,
        diagnostics: Optional[Dict[str, Any]],
    ) -> None:
        """更新二维码登录状态。"""
        self._qr_login_state = {
            "session_id": str(session_id or ""),
            "stage": str(stage or "idle"),
            "message": str(message or ""),
            "reason": str(reason or ""),
            "next_action": str(next_action or ""),
            "user_account": str(user_account or ""),
            "image_url": str(image_url or ""),
            "expires_at": int(expires_at or 0),
            "updated_at": _now_wall_ts(),
            "diagnostics": diagnostics or {},
        }

    async def _safe_close_client_session(self, client: Optional[aiohttp.ClientSession]) -> None:
        """安全关闭 aiohttp 会话。"""
        if not isinstance(client, aiohttp.ClientSession):
            return
        if client.closed:
            return
        try:
            await client.close()
        except Exception:
            pass

    async def _close_qr_login_context_locked(self) -> None:
        """关闭并清理二维码登录上下文（需持有锁）。"""
        context = self._qr_login_context
        self._qr_login_context = None
        if not isinstance(context, dict):
            return
        await self._safe_close_client_session(context.get("client"))

    def _build_qr_ssl_context(self) -> Tuple[ssl.SSLContext, Dict[str, Any]]:
        """构建二维码登录用 TLS 上下文并输出证书链诊断。"""
        diagnostics: Dict[str, Any] = {
            "mode": "verify",
            "selected_ca_file": "",
            "candidate_ca_files": [],
            "candidate_errors": [],
        }

        env_cert_file = str(os.environ.get("SSL_CERT_FILE", "") or "").strip()
        candidates: List[str] = [str(Path(__file__).resolve().with_name("cacert.pem"))]
        if env_cert_file:
            candidates.append(env_cert_file)
        candidates.extend(list(QR_CA_CANDIDATE_FILES))

        try:
            import certifi  # type: ignore

            certifi_path = str(certifi.where() or "").strip()
            if certifi_path:
                candidates.append(certifi_path)
        except Exception:
            pass

        dedup_candidates: List[str] = []
        seen = set()
        for raw in candidates:
            path = os.path.realpath(os.path.expanduser(str(raw).strip()))
            if not path or path in seen:
                continue
            seen.add(path)
            dedup_candidates.append(path)

        diagnostics["candidate_ca_files"] = dedup_candidates
        for path in dedup_candidates:
            if not os.path.isfile(path):
                continue
            try:
                context = ssl.create_default_context(cafile=path)
                diagnostics["selected_ca_file"] = path
                return context, diagnostics
            except Exception as exc:
                diagnostics["candidate_errors"].append({"path": path, "error": str(exc)})

        context = ssl.create_default_context()
        diagnostics["selected_ca_file"] = "system_default"

        # 仅用于紧急排障，默认不关闭校验。
        insecure_flag = str(os.environ.get("FREEDECKCY_QR_INSECURE_TLS", "") or "").strip().lower()
        if insecure_flag in {"1", "true", "yes"}:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            diagnostics["mode"] = "insecure"
            diagnostics["selected_ca_file"] = "insecure_env_override"

        return context, diagnostics

    def _build_qr_headers(
        self, *, req_id: str, lt: str, referer: str, user_finger: str = ""
    ) -> Dict[str, str]:
        """构建二维码相关请求头（REQID/lt/user-finger/真实 Referer）。"""
        headers: Dict[str, str] = {
            "User-Agent": TIANYI_QR_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": referer or "https://open.e.189.cn/",
        }
        if req_id:
            headers["reqId"] = req_id
            headers["REQID"] = req_id
        if lt:
            headers["lt"] = lt
        if user_finger:
            headers["user-finger"] = str(user_finger)
        return headers

    def _parse_json_like_text(self, raw_text: str) -> Dict[str, Any]:
        """解析 text/html 包裹的 JSON 返回。"""
        text = str(raw_text or "").strip()
        if not text:
            raise TianyiApiError("接口返回为空")
        try:
            payload = json.loads(text)
        except Exception as exc:
            raise TianyiApiError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise TianyiApiError("接口返回结构异常")
        return payload

    def _extract_qr_status_code(self, payload: Dict[str, Any]) -> int:
        """提取二维码轮询状态码。"""
        for key in ("status", "result", "code", "res_code"):
            if key not in payload:
                continue
            try:
                return int(str(payload.get(key)))
            except Exception:
                continue
        return -99999

    def _extract_qr_redirect_url(self, payload: Dict[str, Any]) -> str:
        """提取扫码成功后的跳转地址。"""
        direct_keys = ("redirectUrl", "redirectURL", "toUrl", "url", "targetUrl", "jumpUrl")
        for key in direct_keys:
            value = str(payload.get(key, "") or "").strip()
            if value:
                return value
        data_obj = payload.get("data")
        if isinstance(data_obj, dict):
            for key in direct_keys:
                value = str(data_obj.get(key, "") or "").strip()
                if value:
                    return value
        return ""

    def _build_tianyi_cookie_from_cookie_jar(self, jar: aiohttp.CookieJar) -> str:
        """从 aiohttp CookieJar 组装 189 域 Cookie 头。"""
        kv_map: Dict[str, str] = {}

        # 优先按目标域筛选，兼容 host-only cookie（无 Domain 属性）。
        for target in (
            URL("https://cloud.189.cn/"),
            URL("https://h5.cloud.189.cn/"),
            URL("https://open.e.189.cn/"),
        ):
            try:
                scoped = jar.filter_cookies(target)
            except Exception:
                scoped = {}
            for key, morsel in scoped.items():
                name = str(key or "").strip()
                value = str(getattr(morsel, "value", "") or "").strip()
                if not name or not value:
                    continue
                # 保留 cloud/h5 首次命中的同名值，避免被 open.e 同名 cookie 覆盖。
                if name not in kv_map:
                    kv_map[name] = value

        # 兜底：补充所有 189 域 cookie（防止某些环境 filter 丢失）。
        for morsel in jar:
            try:
                domain = str(morsel["domain"] or "").lower()
            except Exception:
                domain = ""
            if domain and "189.cn" not in domain:
                continue
            name = str(getattr(morsel, "key", "") or "").strip()
            value = str(getattr(morsel, "value", "") or "").strip()
            if not name or not value:
                continue
            if name not in kv_map:
                kv_map[name] = value

        if not kv_map:
            return ""
        ordered = [f"{k}={v}" for k, v in sorted(kv_map.items(), key=lambda item: item[0].lower())]
        return "; ".join(ordered)

    def _get_or_create_user_finger(self, context: Optional[Dict[str, Any]] = None) -> str:
        """官方日志盒设备指纹：10 位数字；优先持久化，失败退化为本进程内存且会话内稳定。"""
        cached = str(getattr(self, "_tianyi_user_finger", "") or "").strip()
        if cached.isdigit() and len(cached) == 10:
            if isinstance(context, dict):
                context["user_finger"] = cached
            return cached

        state_file = str(getattr(getattr(self, "store", None), "state_file", "") or "").strip()
        state_dir = os.path.dirname(state_file) if state_file else ""
        path = os.path.join(state_dir, TIANYI_USER_FINGER_FILE) if state_dir else ""
        if path:
            try:
                persisted = Path(path).read_text(encoding="utf-8").strip()
            except Exception:
                persisted = ""
            if persisted.isdigit() and len(persisted) == 10:
                self._tianyi_user_finger = persisted
                if isinstance(context, dict):
                    context["user_finger"] = persisted
                return persisted

        value = str(secrets.randbelow(9_000_000_000) + 1_000_000_000)
        self._tianyi_user_finger = value
        if path:
            tmp_path = ""
            try:
                os.makedirs(state_dir, exist_ok=True)
                tmp_path = f"{path}.{os.getpid()}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as handle:
                    handle.write(value)
                try:
                    os.chmod(tmp_path, 0o600)
                except Exception:
                    pass
                os.replace(tmp_path, path)
                tmp_path = ""
            except Exception:
                if tmp_path:
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
        if isinstance(context, dict):
            context["user_finger"] = value
        return value

    async def _exchange_qr_redirect_for_session(
        self, client: aiohttp.ClientSession, *, redirect_url: str, include_app_id: bool = True
    ) -> Dict[str, Any]:
        """redirectUrl → getSessionForPC（新 appId=9317140619），取 sessionKey 等会话字段。"""
        diag: Dict[str, Any] = {
            "ok": False,
            "status": 0,
            "res_code": "",
            "error": "",
            "has_session_key": False,
            "has_access_token": False,
            "has_refresh_token": False,
        }
        redirect = str(redirect_url or "").strip()
        if not redirect:
            diag["error"] = "missing_redirect_url"
            return {"session_key": "", "diag": diag}

        params = {
            "clientType": TIANYI_PC_CLIENT_TYPE,
            "version": TIANYI_PC_VERSION,
            "channelId": TIANYI_PC_CHANNEL_ID,
            "rand": f"{secrets.randbelow(100000)}_{secrets.randbelow(10 ** 10)}",
            "redirectURL": redirect,
            "returnType": "JSON",
        }
        if include_app_id:
            params["appId"] = TIANYI_QR_APP_ID
        headers = {
            "User-Agent": TIANYI_QR_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://cloud.189.cn/",
            "X-Request-ID": str(uuid.uuid4()),
        }
        try:
            async with client.post(
                TIANYI_QR_SESSION_URL, params=params, headers=headers, timeout=QR_FAST_HTTP_TIMEOUT
            ) as resp:
                status = int(resp.status)
                text = await resp.text()
        except Exception as exc:
            diag["error"] = f"request_exception:{type(exc).__name__}"
            return {"session_key": "", "diag": diag}
        diag["status"] = status
        try:
            payload = self._parse_json_like_text(text)
        except Exception:
            diag["error"] = f"non_json_response:http_{status}"
            return {"session_key": "", "diag": diag}

        res_code = payload.get("res_code", payload.get("errorCode", ""))
        session_key = str(payload.get("sessionKey") or payload.get("session_key") or "").strip()
        access_token = str(payload.get("accessToken") or payload.get("access_token") or "").strip()
        refresh_token = str(payload.get("refreshToken") or payload.get("refresh_token") or "").strip()
        diag["res_code"] = str(res_code or "")[:64]
        diag["has_session_key"] = bool(session_key)
        diag["has_access_token"] = bool(access_token)
        diag["has_refresh_token"] = bool(refresh_token)
        if status >= 400 or not session_key:
            diag["error"] = str(res_code or "") or f"http_{status}"
            return {"session_key": "", "diag": diag}
        diag["ok"] = True
        return {
            "session_key": session_key,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "login_name": str(payload.get("loginName") or "").strip(),
            "diag": diag,
        }

    async def _exchange_session_key_for_cookie(self, client: Any, *, session_key: str) -> Dict[str, Any]:
        """sessionKey → ssoLogin.action，禁跟随重定向直读 302 的 COOKIE_LOGIN_USER。"""
        diag: Dict[str, Any] = {"attempts": [], "error": "", "ok": False}
        key = str(session_key or "").strip()
        if not key:
            diag["error"] = "missing_session_key"
            return {"cookie": "", "diag": diag}
        headers = {
            "User-Agent": TIANYI_QR_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://cloud.189.cn/",
        }
        targets = (
            (
                "api_portal_sso_login",
                TIANYI_QR_SSO_LOGIN_URL,
                {"sessionKey": key, "redirectUrl": TIANYI_QR_MAIN_URL},
                False,
            ),
            (
                "legacy_sso_login",
                TIANYI_QR_SSO_LOGIN_FALLBACK_URL,
                {"sessionKey": key, "redirectUrl": "main.action#recycle"},
                True,
            ),
        )
        for name, url, params, follow in targets:
            attempt: Dict[str, Any] = {"name": name, "status": 0, "cookie_seen": False}
            try:
                async with client.get(
                    url, params=params, headers=headers, allow_redirects=follow, timeout=QR_FAST_HTTP_TIMEOUT
                ) as resp:
                    attempt["status"] = int(resp.status)
                    await resp.read()
                    location = str(resp.headers.get("Location", "") or "")
                if location:
                    attempt["location_host"] = urlparse(location).hostname or ""
                cookie = self._build_tianyi_cookie_from_cookie_jar(client.cookie_jar)
                if "COOKIE_LOGIN_USER=" not in cookie:
                    diag["attempts"].append(attempt)
                    continue
                attempt["cookie_seen"] = True
                # 尽力访问主站收集 JSESSIONID 等伴随 Cookie；失败不阻断校验。
                try:
                    async with client.get(
                        TIANYI_QR_MAIN_URL, headers=headers, allow_redirects=True, timeout=QR_FAST_HTTP_TIMEOUT
                    ) as warm_resp:
                        await warm_resp.read()
                except Exception:
                    pass
                cookie = self._build_tianyi_cookie_from_cookie_jar(client.cookie_jar)
                diag["attempts"].append(attempt)
                if "COOKIE_LOGIN_USER=" in cookie:
                    diag["ok"] = True
                    return {"cookie": cookie, "diag": diag}
                continue
            except Exception as exc:
                attempt["error"] = type(exc).__name__
                diag["attempts"].append(attempt)
                continue
        diag["error"] = "sso_cookie_not_obtained"
        return {"cookie": "", "diag": diag}

    def _summarize_qr_redirect_url(self, redirect_url: str) -> Dict[str, Any]:
        """只回传 redirectUrl 的主机/参数名/长度，绝不外泄其中的 ticket/token。"""
        raw = str(redirect_url or "").strip()
        if not raw:
            return {}
        parsed = urlparse(raw)
        return {
            "host": parsed.hostname or "",
            "query_keys": sorted(parse_qs(parsed.query or "").keys()),
            "has_fragment": bool(parsed.fragment),
            "length": len(raw),
        }

    def _refresh_qr_login_state_payload(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """每次轮询刷新 date/timeStamp（官方页面每次请求都会重新生成）。"""
        payload = dict(context.get("state_payload") or {})
        payload["date"] = _format_tianyi_login_date()
        payload["timeStamp"] = str(int(time.time() * 1000))
        return payload

    async def _bootstrap_qr_login_context(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """用官方 PC 登录入口（appId=9317140619）初始化二维码会话。"""
        client = context.get("client")
        if not isinstance(client, aiohttp.ClientSession):
            raise TianyiApiError("二维码会话未初始化")

        user_finger = self._get_or_create_user_finger(context)
        login_entry_url = (
            f"{TIANYI_QR_LOGIN_URL}?appId={TIANYI_QR_APP_ID}"
            f"&clientType={TIANYI_QR_LOGIN_CLIENT_TYPE}"
            f"&returnURL={quote(TIANYI_QR_RETURN_URL, safe='')}"
            f"&timeStamp={int(time.time() * 1000)}"
        )
        base_headers = {
            "User-Agent": TIANYI_QR_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        async with client.get(
            login_entry_url, headers=base_headers, allow_redirects=True, timeout=QR_FAST_HTTP_TIMEOUT
        ) as resp:
            entry_status = int(resp.status)
            login_page_url = str(resp.url or "")
            login_page_body = await resp.text()
        if entry_status >= 400 or not login_page_url:
            raise TianyiApiError(f"登录入口请求失败 status={entry_status}")

        app_id, lt, req_id = _parse_qr_login_page_params(login_page_url, login_page_body)
        app_id = app_id or TIANYI_QR_APP_ID
        if app_id != TIANYI_QR_APP_ID:
            raise TianyiApiError(f"登录入口 appId 异常：{app_id}（期望 {TIANYI_QR_APP_ID}）")
        if not lt or not req_id:
            raise TianyiApiError("登录页面参数缺失（lt/reqId）")

        api_headers = self._build_qr_headers(
            req_id=req_id, lt=lt, referer=login_page_url, user_finger=user_finger
        )

        async with client.post(
            TIANYI_QR_APP_CONF_URL,
            data={"version": "2.0", "appKey": app_id},
            headers=api_headers,
            timeout=QR_FAST_HTTP_TIMEOUT,
        ) as resp:
            app_conf_text = await resp.text()
            app_conf_status = int(resp.status)
        if app_conf_status >= 400:
            raise TianyiApiError(f"appConf 请求失败 status={app_conf_status}")
        app_conf_payload = self._parse_json_like_text(app_conf_text)
        if not _qr_result_is_success(app_conf_payload.get("result")):
            raise TianyiApiError(f"appConf 返回失败：result={app_conf_payload.get('result')!r}")
        app_conf_data = app_conf_payload.get("data")
        if not isinstance(app_conf_data, dict):
            raise TianyiApiError("appConf 返回异常")
        param_id = str(app_conf_data.get("paramId") or "").strip()
        if not param_id:
            raise TianyiApiError("appConf 未返回 paramId")

        async with client.post(
            TIANYI_QR_UUID_URL,
            data={"appId": app_id},
            headers=api_headers,
            timeout=QR_FAST_HTTP_TIMEOUT,
        ) as resp:
            uuid_text = await resp.text()
            uuid_status = int(resp.status)
        if uuid_status >= 400:
            raise TianyiApiError(f"getUUID 请求失败 status={uuid_status}")
        uuid_payload = self._parse_json_like_text(uuid_text)
        if self._extract_qr_status_code(uuid_payload) != QR_STATUS_SUCCESS:
            raise TianyiApiError(str(uuid_payload.get("msg", "") or "二维码生成失败"))

        uuid_value = str(uuid_payload.get("uuid", "") or "").strip()
        encryuuid = str(uuid_payload.get("encryuuid", "") or "").strip()
        encodeuuid = str(uuid_payload.get("encodeuuid", "") or "").strip()
        if not uuid_value or not encryuuid or not encodeuuid:
            raise TianyiApiError("二维码参数缺失（uuid/encryuuid/encodeuuid）")

        state_payload = {
            "appId": app_id,
            "clientType": TIANYI_QR_CLIENT_TYPE,
            "returnUrl": str(app_conf_data.get("returnUrl") or TIANYI_QR_RETURN_URL),
            "paramId": param_id,
            "uuid": uuid_value,
            "encryuuid": encryuuid,
            "cb_SaveName": str(app_conf_data.get("defaultSaveName") or "3"),
            "isOauth2": _qr_bool_text(app_conf_data.get("isOauth2")),
            "state": str(app_conf_data.get("state") or ""),
            "date": _format_tianyi_login_date(),
            "timeStamp": str(int(time.time() * 1000)),
        }
        image_remote_url = f"{TIANYI_QR_IMAGE_URL}?uuid={encodeuuid}&REQID={req_id}"
        return {
            "app_id": app_id,
            "lt": lt,
            "req_id": req_id,
            "login_page_url": login_page_url,
            "image_remote_url": image_remote_url,
            "state_payload": state_payload,
            "user_finger": user_finger,
            "bootstrap_diag": {
                "flow": "official_pc_qr",
                "entry_status": entry_status,
                "app_id": app_id,
                "app_conf_result": app_conf_payload.get("result"),
                "client_type": str(app_conf_data.get("clientType") or ""),
                "default_save_name": str(app_conf_data.get("defaultSaveName") or ""),
                "is_oauth2": state_payload["isOauth2"],
                "return_url": state_payload["returnUrl"],
                "param_id_len": len(param_id),
                "uuid_len": len(uuid_value),
                "fingerprint_set": bool(user_finger),
            },
        }

    async def _verify_qr_cookie_with_retry(self, cookie: str, *, attempts: int = 2) -> Tuple[str, str]:
        """校验 Cookie；对超时/网络等瞬态失败短重试，明确失效立即返回。"""
        account, reason = "", ""
        total = max(1, int(attempts or 1))
        for attempt in range(total):
            try:
                account, reason = await asyncio.wait_for(
                    self._verify_cookie_candidate(cookie), timeout=QR_LOGIN_VERIFY_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                account, reason = "", "account_verify_exception:timeout"
            except Exception as exc:
                account, reason = "", f"account_verify_exception:{type(exc).__name__}"
            transient = str(reason or "").startswith(("account_verify_exception", "account_verify_timeout"))
            if account or not transient:
                break
            if attempt + 1 < total:
                await asyncio.sleep(0.3)
        return account, reason

    async def _finalize_qr_login_success(
        self,
        *,
        context: Dict[str, Any],
        redirect_url: str,
    ) -> Tuple[str, str, str]:
        """给扫码成功后的换票/校验总预算封顶，避免拖过前端轮询预算。"""
        started = time.monotonic()
        try:
            return await asyncio.wait_for(
                self._finalize_qr_login_success_inner(context=context, redirect_url=redirect_url),
                timeout=QR_LOGIN_FINALIZE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            diag = context.setdefault("finalize_diag", {})
            if isinstance(diag, dict):
                diag["timeout"] = True
                diag["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return "", "", "qr_finalize_timeout"

    async def _finalize_qr_login_success_inner(
        self,
        *,
        context: Dict[str, Any],
        redirect_url: str,
    ) -> Tuple[str, str, str]:
        """扫码确认后换 getSessionForPC 会话与 COOKIE_LOGIN_USER 并校验；失败不落盘。"""
        client = context.get("client")
        if not isinstance(client, aiohttp.ClientSession):
            return "", "", "qr_client_invalid"

        diag: Dict[str, Any] = {"cookie_source": "", "missing_redirect_url": False}
        context["finalize_diag"] = diag
        redirect = str(redirect_url or "").strip()
        if not redirect:
            diag["missing_redirect_url"] = True
        last_verified_cookie = ""
        last_verify_reason = ""

        def _is_login_cookie(value: str) -> bool:
            return "COOKIE_LOGIN_USER=" in value or "COOKIE_LOGIN_USER_SSO=" in value

        # 1) 始终先换 app 会话，避免先 GET redirectUrl 消耗一次性 ticket。
        exchange = await self._exchange_qr_redirect_for_session(client, redirect_url=redirect)
        diag["session_exchange"] = exchange.get("diag") or {}
        session_key = str(exchange.get("session_key") or "")
        # PR 的 getSessionForPC 实际不带 appId；首次失败时用不带 appId 的原文参数再试一次。
        if not session_key and redirect:
            retry_exchange = await self._exchange_qr_redirect_for_session(
                client, redirect_url=redirect, include_app_id=False
            )
            diag["session_exchange_no_appid"] = retry_exchange.get("diag") or {}
            if retry_exchange.get("session_key"):
                exchange = retry_exchange
                session_key = str(exchange.get("session_key") or "")

        # 2) 会话响应若已补种登录 Cookie，直接校验。
        cookie = self._build_tianyi_cookie_from_cookie_jar(client.cookie_jar)
        if _is_login_cookie(cookie):
            last_verified_cookie = cookie
            account, reason = await self._verify_qr_cookie_with_retry(cookie)
            if account:
                diag["cookie_source"] = "session_cookie_jar"
                return account, cookie, ""
            diag["session_cookie_verify"] = reason
            last_verify_reason = reason

        # 3) sessionKey → ssoLogin.action → 302 Set-Cookie: COOKIE_LOGIN_USER。
        cookie_exchange = await self._exchange_session_key_for_cookie(client, session_key=session_key)
        diag["cookie_exchange"] = cookie_exchange.get("diag") or {}
        cookie = str(cookie_exchange.get("cookie") or "")
        if not cookie:
            cookie = self._build_tianyi_cookie_from_cookie_jar(client.cookie_jar)
        if _is_login_cookie(cookie) and cookie != last_verified_cookie:
            last_verified_cookie = cookie
            account, reason = await self._verify_qr_cookie_with_retry(cookie)
            if account:
                diag["cookie_source"] = "sso_login"
                return account, cookie, ""
            diag["cookie_verify_reason"] = reason
            last_verify_reason = reason

        # 4) 兜底：个别场景 redirectUrl 自身会下发 Cookie（放在换票之后，防止消耗 ticket）。
        if redirect:
            fallback_headers = {"User-Agent": TIANYI_QR_UA, "Referer": "https://cloud.189.cn/"}
            for url in (redirect, TIANYI_QR_MAIN_URL):
                try:
                    async with client.get(
                        url, headers=fallback_headers, allow_redirects=True, timeout=QR_FAST_HTTP_TIMEOUT
                    ) as resp:
                        await resp.read()
                except Exception:
                    continue
            cookie = self._build_tianyi_cookie_from_cookie_jar(client.cookie_jar)
            if _is_login_cookie(cookie) and cookie != last_verified_cookie:
                last_verified_cookie = cookie
                account, reason = await self._verify_qr_cookie_with_retry(cookie)
                if account:
                    diag["cookie_source"] = "redirect_cookie_jar"
                    return account, cookie, ""
                diag["redirect_cookie_verify"] = reason
                last_verify_reason = reason

        if str(last_verify_reason or "").startswith(("account_verify_exception", "account_verify_timeout")):
            return "", cookie, "qr_verify_transient"
        return "", cookie, "qr_cookie_exchange_failed"

    async def _set_capture_state(
        self,
        *,
        stage: str,
        message: str,
        reason: str,
        next_action: str,
        user_account: str,
        diagnostics: Optional[Dict[str, Any]],
        source_attempts: Optional[List[str]] = None,
        success_source: str = "",
        source_diagnostics: Optional[Dict[str, Any]] = None,
    ) -> None:
        """更新自动采集状态。"""
        attempts = [str(item) for item in (source_attempts or []) if str(item).strip()]
        source_diag = dict(source_diagnostics or {})
        self._capture_state = {
            "stage": str(stage or "idle"),
            "message": str(message or ""),
            "reason": str(reason or ""),
            "next_action": str(next_action or ""),
            "user_account": str(user_account or ""),
            "updated_at": _now_wall_ts(),
            "diagnostics": diagnostics or {},
            "source_attempts": attempts,
            "success_source": str(success_source or ""),
            "source_diagnostics": source_diag,
        }

    def _normalize_capture_host(self, host: str) -> str:
        """归一化采集探测中的 host，便于识别互跳。"""
        raw = str(host or "").strip().lower()
        if not raw:
            return ""
        if raw.endswith(".h5.cloud.189.cn") or raw == "h5.cloud.189.cn":
            return "h5.cloud.189.cn"
        if raw.endswith(".cloud.189.cn") or raw == "cloud.189.cn":
            return "cloud.189.cn"
        return raw

    def _extract_probe_hosts(self, probe: Dict[str, Any]) -> List[str]:
        """从探针结果提取 host 列表。"""
        hosts: List[str] = []
        pages = probe.get("page_candidates")
        if isinstance(pages, list):
            for item in pages:
                if not isinstance(item, dict):
                    continue
                host = self._normalize_capture_host(item.get("host", ""))
                if host and host not in hosts:
                    hosts.append(host)
        matched = probe.get("matched_page")
        if isinstance(matched, dict):
            host = self._normalize_capture_host(matched.get("host", ""))
            if host and host not in hosts:
                hosts.insert(0, host)
        return hosts

    def _is_capture_redirect_loop(self, host_history: List[str]) -> bool:
        """判断是否命中 cloud/h5 互跳。"""
        if len(host_history) < CAPTURE_LOOP_WINDOW:
            return False

        tail = host_history[-CAPTURE_LOOP_WINDOW:]
        if any(host not in CAPTURE_LOOP_CORE_HOSTS for host in tail):
            return False
        if len(set(tail)) != 2:
            return False
        for idx in range(1, len(tail)):
            if tail[idx] == tail[idx - 1]:
                return False
        return True

    def _build_capture_diag_payload(
        self,
        *,
        reason: str,
        source_diagnostics: Dict[str, Any],
        main_landing_detected: bool,
        host_history: Optional[List[str]] = None,
        elapsed_seconds: Optional[int] = None,
        remaining_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """构建统一诊断结构，便于前端展示。"""
        payload: Dict[str, Any] = {
            "reason": str(reason or ""),
            "main_landing_detected": bool(main_landing_detected),
            "source_diagnostics": dict(source_diagnostics or {}),
        }
        if host_history:
            payload["host_history"] = list(host_history)
        if elapsed_seconds is not None:
            payload["elapsed_seconds"] = int(elapsed_seconds)
        if remaining_seconds is not None:
            payload["remaining_seconds"] = int(remaining_seconds)
        return payload

    async def _verify_cookie_candidate(self, cookie: str) -> Tuple[str, str]:
        """校验候选 Cookie，返回账号与失败原因。"""
        normalized = str(cookie or "").strip()
        if not normalized:
            return "", "empty_cookie"
        try:
            account = await get_user_account(normalized)
        except Exception as exc:
            return "", f"account_verify_exception:{exc}"
        if not account:
            return "", "account_verify_failed"
        return account, ""

    def _derive_capture_failure_reason(
        self,
        source_diagnostics: Dict[str, Any],
        *,
        main_landing_detected: bool,
    ) -> str:
        """根据来源级探测信息生成失败原因。"""
        if main_landing_detected:
            return "main_landing_verify_failed"

        cdp_reason = str((source_diagnostics.get("cdp") or {}).get("reason", "")).strip()
        cookie_db_reason = str((source_diagnostics.get("cookie_db") or {}).get("reason", "")).strip()

        cdp_unavailable_reasons = {"cdp_endpoints_unreachable", "cdp_no_pages", "cdp_probe_exception"}
        cookie_db_unavailable_reasons = {"cookie_db_not_found", "cookie_db_read_failed", "cookie_db_probe_exception"}

        if cdp_reason in cdp_unavailable_reasons and cookie_db_reason in cookie_db_unavailable_reasons:
            return "all_sources_unavailable"
        if cdp_reason in cdp_unavailable_reasons and not cookie_db_reason:
            return "cdp_unavailable"
        if cookie_db_reason in cookie_db_unavailable_reasons and not cdp_reason:
            return "cookie_db_unavailable"
        return "no_valid_cookie"

    async def _attempt_capture_sources_once(self) -> Dict[str, Any]:
        """执行一次双来源采集并做统一账号校验。"""
        source_attempts: List[str] = []
        source_diagnostics: Dict[str, Any] = {}
        main_landing_detected = False

        for source in COOKIE_CAPTURE_SOURCES:
            source_attempts.append(source)
            try:
                if source == "cdp":
                    cookie, diag = await self._collect_tianyi_cookie_from_cdp()
                    if bool((diag or {}).get("main_landing_detected")):
                        main_landing_detected = True
                else:
                    cookie, diag = await self._collect_tianyi_cookie_from_cookie_db()
            except Exception as exc:
                cookie = ""
                diag = {
                    "ok": False,
                    "reason": f"{source}_probe_exception",
                    "error": str(exc),
                }

            source_diag = dict(diag or {})
            source_diagnostics[source] = source_diag

            if not cookie:
                continue

            source_diag["cookie_found"] = True
            account, verify_reason = await self._verify_cookie_candidate(cookie)
            source_diag["verify_reason"] = verify_reason
            if account:
                source_diag["ok"] = True
                source_diag["reason"] = ""
                return {
                    "success": True,
                    "cookie": cookie,
                    "account": account,
                    "reason": "",
                    "success_source": source,
                    "source_attempts": source_attempts,
                    "source_diagnostics": source_diagnostics,
                    "main_landing_detected": main_landing_detected,
                }
            if not str(source_diag.get("reason", "")).strip():
                source_diag["reason"] = "account_verify_failed"

        return {
            "success": False,
            "cookie": "",
            "account": "",
            "reason": self._derive_capture_failure_reason(
                source_diagnostics,
                main_landing_detected=main_landing_detected,
            ),
            "success_source": "",
            "source_attempts": source_attempts,
            "source_diagnostics": source_diagnostics,
            "main_landing_detected": main_landing_detected,
        }

    async def _capture_loop(
        self,
        timeout_seconds: int,
        seed_diagnostics: Optional[Dict[str, Any]] = None,
    ) -> None:
        """后台采集循环。"""
        diagnostics: Dict[str, Any] = {"timeout_seconds": int(timeout_seconds)}
        if isinstance(seed_diagnostics, dict):
            diagnostics["entry_seed"] = seed_diagnostics
        await self._set_capture_state(
            stage="running",
            message="请在网页中完成天翼登录，系统将自动采集登录态...",
            reason="",
            next_action="",
            user_account="",
            diagnostics=diagnostics,
        )

        deadline = time.monotonic() + float(timeout_seconds)
        last_source_diagnostics: Dict[str, Any] = {}
        last_source_attempts: List[str] = []
        last_reason = ""
        host_history: List[str] = []
        main_landing_seen = False

        try:
            while time.monotonic() < deadline:
                attempt = await self._attempt_capture_sources_once()
                last_reason = str(attempt.get("reason", "") or "")
                last_source_attempts = list(attempt.get("source_attempts") or [])
                last_source_diagnostics = dict(attempt.get("source_diagnostics") or {})
                main_landing_seen = bool(main_landing_seen or attempt.get("main_landing_detected"))

                cdp_probe = dict((last_source_diagnostics.get("cdp") or {}))
                probe_hosts = self._extract_probe_hosts(cdp_probe)
                if probe_hosts:
                    host_history.append(probe_hosts[0])
                    if len(host_history) > CAPTURE_LOOP_WINDOW + 4:
                        host_history = host_history[-(CAPTURE_LOOP_WINDOW + 4):]

                if self._is_capture_redirect_loop(host_history):
                    reason = "redirect_loop_detected"
                    loop_diag = self._build_capture_diag_payload(
                        reason=reason,
                        source_diagnostics=last_source_diagnostics,
                        main_landing_detected=main_landing_seen,
                        host_history=host_history[-CAPTURE_LOOP_WINDOW:],
                    )
                    await self._set_capture_state(
                        stage="failed",
                        message="检测到 cloud.189.cn 与 h5.cloud.189.cn 持续互跳",
                        reason=reason,
                        next_action="manual_cookie",
                        user_account="",
                        diagnostics=loop_diag,
                        source_attempts=last_source_attempts,
                        success_source="",
                        source_diagnostics=last_source_diagnostics,
                    )
                    return

                if bool(attempt.get("success")):
                    resolved_cookie = str(attempt.get("cookie", "") or "")
                    resolved_account = str(attempt.get("account", "") or "")
                    success_source = str(attempt.get("success_source", "") or "")
                    if resolved_cookie and resolved_account:
                        self.store.set_login(resolved_cookie, resolved_account)
                        done_diag = self._build_capture_diag_payload(
                            reason="",
                            source_diagnostics=last_source_diagnostics,
                            main_landing_detected=main_landing_seen,
                            host_history=host_history[-CAPTURE_LOOP_WINDOW:] if host_history else None,
                        )
                        await self._set_capture_state(
                            stage="completed",
                            message=f"登录成功：{resolved_account}",
                            reason="",
                            next_action="",
                            user_account=resolved_account,
                            diagnostics=done_diag,
                            source_attempts=last_source_attempts,
                            success_source=success_source,
                            source_diagnostics=last_source_diagnostics,
                        )
                        return

                elapsed = int(max(0.0, float(timeout_seconds) - max(0.0, deadline - time.monotonic())))
                remaining = int(max(0.0, deadline - time.monotonic()))
                running_diag = self._build_capture_diag_payload(
                    reason=last_reason,
                    source_diagnostics=last_source_diagnostics,
                    main_landing_detected=main_landing_seen,
                    host_history=host_history[-CAPTURE_LOOP_WINDOW:] if host_history else None,
                    elapsed_seconds=elapsed,
                    remaining_seconds=remaining,
                )
                running_message = "等待登录完成并同步登录态..."
                if last_reason == "main_landing_verify_failed":
                    running_message = "检测到已到达主站，正在持续校验账号登录态..."
                await self._set_capture_state(
                    stage="running",
                    message=running_message,
                    reason=last_reason,
                    next_action="",
                    user_account="",
                    diagnostics=running_diag,
                    source_attempts=last_source_attempts,
                    success_source="",
                    source_diagnostics=last_source_diagnostics,
                )
                await asyncio.sleep(1.8)

            timeout_reason = "capture_timeout"
            timeout_message = "自动采集超时，请改用手动 Cookie"
            if main_landing_seen or last_reason == "main_landing_verify_failed":
                timeout_reason = "main_landing_verify_failed"
                timeout_message = "检测到已跳转主站，但账号校验未通过，请重试登录或改用手动 Cookie"
            timeout_diag = self._build_capture_diag_payload(
                reason=timeout_reason,
                source_diagnostics=last_source_diagnostics,
                main_landing_detected=main_landing_seen,
                host_history=host_history[-CAPTURE_LOOP_WINDOW:] if host_history else None,
            )
            await self._set_capture_state(
                stage="failed",
                message=timeout_message,
                reason=timeout_reason,
                next_action="manual_cookie",
                user_account="",
                diagnostics=timeout_diag,
                source_attempts=last_source_attempts,
                success_source="",
                source_diagnostics=last_source_diagnostics,
            )
        except asyncio.CancelledError:
            stopped_diag = self._build_capture_diag_payload(
                reason="capture_stopped",
                source_diagnostics=last_source_diagnostics,
                main_landing_detected=main_landing_seen,
                host_history=host_history[-CAPTURE_LOOP_WINDOW:] if host_history else None,
            )
            await self._set_capture_state(
                stage="stopped",
                message="采集已停止，可改用手动 Cookie",
                reason="capture_stopped",
                next_action="manual_cookie",
                user_account="",
                diagnostics=stopped_diag,
                source_attempts=last_source_attempts,
                success_source="",
                source_diagnostics=last_source_diagnostics,
            )
            raise
        except Exception as exc:
            error_diag = self._build_capture_diag_payload(
                reason="capture_exception",
                source_diagnostics=last_source_diagnostics,
                main_landing_detected=main_landing_seen,
                host_history=host_history[-CAPTURE_LOOP_WINDOW:] if host_history else None,
            )
            error_diag["exception"] = str(exc)
            await self._set_capture_state(
                stage="failed",
                message=f"自动采集异常：{exc}",
                reason="capture_exception",
                next_action="manual_cookie",
                user_account="",
                diagnostics=error_diag,
                source_attempts=last_source_attempts,
                success_source="",
                source_diagnostics=last_source_diagnostics,
            )

    async def _collect_tianyi_cookie_from_cdp(self) -> tuple[str, Dict[str, Any]]:
        """从 CEF DevTools 端点尝试提取天翼 cookie。"""
        diagnostics: Dict[str, Any] = {
            "source": "cdp",
            "candidate_ports": list(CDP_ENDPOINT_PORTS),
            "probe_results": [],
            "page_candidates": [],
            "main_landing_detected": False,
            "ok": False,
            "reason": "",
        }
        pages: List[Dict[str, Any]] = []

        timeout = aiohttp.ClientTimeout(total=LOCAL_WEB_PROBE_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for port in CDP_ENDPOINT_PORTS:
                url = f"http://127.0.0.1:{port}/json"
                probe_item: Dict[str, Any] = {"port": port, "url": url, "ok": False}
                try:
                    async with session.get(url) as resp:
                        probe_item["status"] = int(resp.status)
                        text = await resp.text()
                        if 200 <= resp.status < 300:
                            payload = json.loads(text)
                            if isinstance(payload, list):
                                for item in payload:
                                    if isinstance(item, dict):
                                        item["_cdp_port"] = port
                                        pages.append(item)
                                probe_item["ok"] = True
                                probe_item["page_count"] = len(payload)
                            else:
                                probe_item["error"] = "cdp_json_not_list"
                        else:
                            probe_item["error"] = "http_status_not_ok"
                except Exception as exc:
                    probe_item["error"] = str(exc)
                diagnostics["probe_results"].append(probe_item)

        if not pages:
            probe_results = diagnostics.get("probe_results", [])
            if isinstance(probe_results, list) and probe_results and all(not bool(item.get("ok")) for item in probe_results if isinstance(item, dict)):
                diagnostics["reason"] = "cdp_endpoints_unreachable"
            else:
                diagnostics["reason"] = "cdp_no_pages"
            return "", diagnostics

        preferred_pages: List[Dict[str, Any]] = []
        fallback_pages: List[Dict[str, Any]] = []
        all_hosts: List[str] = []
        for page in pages:
            page_url = str(page.get("url", "") or "")
            ws_url = str(page.get("webSocketDebuggerUrl", "") or "")
            if not ws_url:
                continue

            host = ""
            try:
                host = str(urlparse(page_url).hostname or "").lower()
            except Exception:
                host = ""
            if host and host not in all_hosts:
                all_hosts.append(host)
            if page_url.startswith("https://cloud.189.cn/web/main/") or page_url.startswith("http://cloud.189.cn/web/main/"):
                diagnostics["main_landing_detected"] = True
            entry = {
                "title": str(page.get("title", "") or ""),
                "url": page_url,
                "host": host,
                "ws_url": ws_url,
                "port": int(page.get("_cdp_port") or 0),
            }
            if host and any(key in host for key in TIANYI_HOST_KEYWORDS):
                preferred_pages.append(entry)
            else:
                fallback_pages.append(entry)

        diagnostics["page_candidates"] = preferred_pages[:6]
        diagnostics["all_hosts"] = all_hosts[:12]
        selected_pages = preferred_pages + fallback_pages[:3]

        for page in selected_pages:
            ws_url = str(page.get("ws_url", "") or "")
            try:
                cookies = await self._get_all_cookies_from_ws(ws_url)
                cookie_str = self._build_tianyi_cookie_string(cookies)
                if cookie_str:
                    diagnostics["matched_page"] = {
                        "host": page.get("host", ""),
                        "url": page.get("url", ""),
                        "port": page.get("port", 0),
                    }
                    diagnostics["ok"] = True
                    diagnostics["reason"] = ""
                    return cookie_str, diagnostics
            except Exception as exc:
                diagnostics.setdefault("ws_errors", []).append(
                    {
                        "port": page.get("port", 0),
                        "url": page.get("url", ""),
                        "error": str(exc),
                    }
                )

        diagnostics["reason"] = "cdp_no_tianyi_cookie"
        return "", diagnostics

    def _cookie_db_candidate_paths(self) -> List[str]:
        """生成 CookieDB 候选路径列表。"""
        home_dir = str(Path.home())
        raw_paths = [
            os.path.join(home_dir, ".local", "share", "Steam", "config", "htmlcache", "Cookies"),
            os.path.join(home_dir, ".steam", "steam", "config", "htmlcache", "Cookies"),
            os.path.join(home_dir, ".steam", "root", "config", "htmlcache", "Cookies"),
            os.path.join(home_dir, ".steam", "steam", "config", "htmlcache", "Default", "Cookies"),
            os.path.join(home_dir, ".config", "chromium", "Default", "Cookies"),
            os.path.join(
                home_dir,
                ".var",
                "app",
                "com.valvesoftware.Steam",
                ".local",
                "share",
                "Steam",
                "config",
                "htmlcache",
                "Cookies",
            ),
        ]
        dedup: List[str] = []
        seen = set()
        for item in raw_paths:
            path = os.path.realpath(os.path.expanduser(item))
            if path in seen:
                continue
            seen.add(path)
            dedup.append(path)
        return dedup

    def _read_cookie_db_rows(self, db_path: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """从 CookieDB 快照读取天翼域行。"""
        diagnostics: Dict[str, Any] = {"db_path": db_path, "snapshot_path": "", "row_count": 0}
        temp_path = ""
        conn: Optional[sqlite3.Connection] = None
        try:
            with tempfile.NamedTemporaryFile(prefix="freedeckcy_cookie_", suffix=".db", delete=False) as temp_file:
                temp_path = temp_file.name
            diagnostics["snapshot_path"] = temp_path

            shutil.copy2(db_path, temp_path)

            conn = sqlite3.connect(f"file:{temp_path}?mode=ro", uri=True)
            cursor = conn.execute("PRAGMA table_info(cookies)")
            columns = [str(row[1]) for row in cursor.fetchall()]
            diagnostics["columns"] = columns
            if "host_key" not in columns or "name" not in columns:
                diagnostics["reason"] = "cookie_db_schema_invalid"
                return [], diagnostics

            select_cols = ["host_key", "name"]
            if "value" in columns:
                select_cols.append("value")
            if "encrypted_value" in columns:
                select_cols.append("encrypted_value")
            order_col = "last_access_utc" if "last_access_utc" in columns else "rowid"

            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM cookies "
                f"WHERE host_key LIKE ? "
                f"ORDER BY {order_col} DESC "
                f"LIMIT {COOKIE_DB_MAX_ROWS}"
            )
            rows_raw = conn.execute(sql, ("%189.cn%",)).fetchall()
            rows: List[Dict[str, Any]] = []
            for raw in rows_raw:
                item: Dict[str, Any] = {}
                for idx, col_name in enumerate(select_cols):
                    item[col_name] = raw[idx]
                rows.append(item)
            diagnostics["row_count"] = len(rows)
            diagnostics["reason"] = ""
            return rows, diagnostics
        except Exception as exc:
            diagnostics["reason"] = "cookie_db_read_failed"
            diagnostics["error"] = str(exc)
            return [], diagnostics
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if temp_path:
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    async def _collect_tianyi_cookie_from_cookie_db(self) -> tuple[str, Dict[str, Any]]:
        """从本地 CookieDB 尝试提取天翼 Cookie。"""
        candidate_paths = self._cookie_db_candidate_paths()
        diagnostics: Dict[str, Any] = {
            "source": "cookie_db",
            "candidate_paths": candidate_paths,
            "probe_results": [],
            "ok": False,
            "reason": "",
        }

        any_existing = False
        any_read_failed = False
        for path in candidate_paths:
            probe_item: Dict[str, Any] = {"path": path, "exists": False}
            if not os.path.isfile(path):
                diagnostics["probe_results"].append(probe_item)
                continue

            any_existing = True
            probe_item["exists"] = True
            rows, row_diag = await asyncio.to_thread(self._read_cookie_db_rows, path)
            probe_item.update(row_diag)
            if str(row_diag.get("reason", "")).strip():
                any_read_failed = True
                diagnostics["probe_results"].append(probe_item)
                continue

            kv_map: Dict[str, str] = {}
            encrypted_only_count = 0
            for row in rows:
                name = str(row.get("name", "") or "").strip()
                if not name:
                    continue

                raw_value = row.get("value", "")
                value = str(raw_value or "").strip()
                if not value:
                    encrypted_value = row.get("encrypted_value", b"")
                    if isinstance(encrypted_value, memoryview):
                        encrypted_value = encrypted_value.tobytes()
                    if isinstance(encrypted_value, (bytes, bytearray)) and encrypted_value:
                        blob = bytes(encrypted_value)
                        if blob.startswith(b"v10") or blob.startswith(b"v11"):
                            encrypted_only_count += 1
                            continue
                        try:
                            decoded = blob.decode("utf-8", errors="ignore").strip()
                        except Exception:
                            decoded = ""
                        if not decoded:
                            encrypted_only_count += 1
                            continue
                        value = decoded
                if not value:
                    continue
                if name not in kv_map:
                    kv_map[name] = value

            probe_item["cookie_name_count"] = len(kv_map)
            probe_item["encrypted_only_count"] = encrypted_only_count
            diagnostics["probe_results"].append(probe_item)

            if kv_map:
                diagnostics["ok"] = True
                diagnostics["reason"] = ""
                diagnostics["selected_path"] = path
                diagnostics["cookie_name_count"] = len(kv_map)
                ordered = [f"{k}={v}" for k, v in sorted(kv_map.items(), key=lambda item: item[0].lower())]
                return "; ".join(ordered), diagnostics

        if not any_existing:
            diagnostics["reason"] = "cookie_db_not_found"
        elif any_read_failed:
            diagnostics["reason"] = "cookie_db_read_failed"
        else:
            diagnostics["reason"] = "cookie_db_no_tianyi_cookie"
        return "", diagnostics

    async def _get_all_cookies_from_ws(self, ws_url: str) -> List[Dict[str, Any]]:
        """通过 CDP WebSocket 获取所有 cookie。"""
        timeout = aiohttp.ClientTimeout(total=6.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(ws_url, autoping=True, heartbeat=10.0) as ws:
                request_id = 1

                async def cdp_call(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                    nonlocal request_id
                    current_id = request_id
                    request_id += 1
                    await ws.send_json({"id": current_id, "method": method, "params": params or {}})

                    while True:
                        msg = await ws.receive(timeout=5.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(str(msg.data))
                            if int(payload.get("id", 0) or 0) != current_id:
                                continue
                            if "error" in payload:
                                raise RuntimeError(str(payload.get("error")))
                            return payload.get("result") or {}
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            raise RuntimeError("cdp websocket closed")
                        if msg.type == aiohttp.WSMsgType.ERROR:
                            raise RuntimeError("cdp websocket error")

                await cdp_call("Network.enable")
                result = await cdp_call("Network.getAllCookies")
                cookies = result.get("cookies")
                if isinstance(cookies, list):
                    return [item for item in cookies if isinstance(item, dict)]
                return []

    def _build_tianyi_cookie_string(self, cookies: List[Dict[str, Any]]) -> str:
        """从 cookies 中筛出天翼域并组装 Cookie 头。"""
        kv_map: Dict[str, str] = {}
        for item in cookies:
            domain = str(item.get("domain", "") or "").lower()
            if "189.cn" not in domain:
                continue
            name = str(item.get("name", "") or "").strip()
            value = str(item.get("value", "") or "").strip()
            if not name or not value:
                continue
            kv_map[name] = value

        if not kv_map:
            return ""

        ordered = [f"{k}={v}" for k, v in sorted(kv_map.items(), key=lambda x: x[0].lower())]
        return "; ".join(ordered)

    async def _ensure_local_web_ready(self, route_path: str) -> str:
        """确保本地网页服务与目标页面可访问。"""
        diagnostics: Dict[str, Any] = {
            "host_candidates": ["127.0.0.1"],
            "route": route_path,
            "probe_results": [],
        }

        status = await self.plugin.get_server_status()
        diagnostics["status_before"] = dict(status)
        if not bool(status.get("running")):
            start_result = await self.plugin.start_server(self.plugin.server_port)
            diagnostics["start_result"] = dict(start_result)
            if start_result.get("status") != "success":
                raise LocalWebNotReadyError(
                    str(start_result.get("message", "本地网页服务启动失败")),
                    reason="local_server_start_failed",
                    diagnostics=diagnostics,
                )
            status = await self.plugin.get_server_status()
            diagnostics["status_after"] = dict(status)

        if not bool(status.get("running")):
            raise LocalWebNotReadyError(
                "本地网页服务未就绪，请稍后再试",
                reason="local_server_not_running",
                diagnostics=diagnostics,
            )

        port = int(status.get("port") or self.plugin.server_port)
        diagnostics["port"] = port

        health_probe = await self._probe_local_route(port, "/_healthz")
        page_probe = await self._probe_local_route(port, route_path.split("?", 1)[0])
        diagnostics["probe_results"].append(health_probe)
        diagnostics["probe_results"].append(page_probe)

        if not health_probe.get("ok"):
            raise LocalWebNotReadyError(
                "本地网页基础探针未通过，请稍后再试",
                reason="health_probe_failed",
                diagnostics=diagnostics,
            )

        if not page_probe.get("ok"):
            raise LocalWebNotReadyError(
                "本地网页页面探针未通过，请稍后再试",
                reason="page_probe_failed",
                diagnostics=diagnostics,
            )

        return f"http://127.0.0.1:{port}{route_path}"

    async def _peek_local_web_url(self, route_path: str) -> str:
        """仅检查当前服务状态，不主动拉起服务。"""
        status = await self.plugin.get_server_status()
        if not bool(status.get("running")):
            return ""

        port = int(status.get("port") or self.plugin.server_port)
        probe = await self._probe_local_route(port, route_path.split("?", 1)[0])
        if not probe.get("ok"):
            return ""

        return f"http://127.0.0.1:{port}{route_path}"

    async def _probe_local_route(self, port: int, path: str) -> Dict[str, Any]:
        """探测本地路由是否可访问。"""
        url = f"http://127.0.0.1:{int(port)}{path}"
        result: Dict[str, Any] = {
            "url": url,
            "path": path,
            "ok": False,
        }

        timeout = aiohttp.ClientTimeout(total=LOCAL_WEB_READY_TIMEOUT_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=False) as resp:
                    result["status"] = int(resp.status)
                    result["ok"] = 200 <= resp.status < 400
        except Exception as exc:
            result["error"] = str(exc)
        return result
