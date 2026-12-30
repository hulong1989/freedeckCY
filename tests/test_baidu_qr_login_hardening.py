"""百度扫码登录「换票 → 网盘 STOKEN → 验活」链路加固（离线单测）。

覆盖 0.58.34 剩余缺陷：
- qrbdusslogin 的 data.session.stoken 可能是 passport STOKEN（stokenList 的 pp#），
  网盘域 STOKEN 在 stokenList 的 netdisk# 里；旧实现只取 session.stoken；
- 登录后必须走 auth hop / pan 首页拿 pan 域 STOKEN，并用 uinfo + gettemplatevariable
  + /api/list 真实验活；STOKEN 错时换候选/续一次，仍失败则不保存“假已登录”；
- 只有 BDUSS_BFESS 的账号、auth hop 的 pan STOKEN 优先于 netdisk#；
- 轮询 5xx/HTML/连接超时等临时错误保留二维码（连续 5 次才终止），不再一次失败就中断；
- gid 在 getqrcode 与 unicast 间复用（login_flow 不改，按 sign 进程内记忆）；
- 图片下载拒绝 WAF HTML；urllib Cookie 按 pan > baidu.com 域名权威度去重。

全部离线：不联网、不打印/断言真实 Cookie；假 token 均为 FAKE-* 占位。
"""

from __future__ import annotations

import asyncio
import html
import json
import time
from types import SimpleNamespace

import aiohttp
import pytest

import baidu_qr
from baidu_qr import parse_qr_poll_payload

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture(autouse=True)
def _clean_qr_runtime_state(monkeypatch):
    for name in ("FREEDECK_BAIDU_VERIFY", "FREEDECK_BAIDU_LOGIN_VERIFY", "FREEDECK_BAIDU_HEALTH_DEEP"):
        monkeypatch.delenv(name, raising=False)
    baidu_qr._reset_qr_runtime_state()
    yield
    baidu_qr._reset_qr_runtime_state()


# ---------------------------------------------------------------------------
# 假 HTTP / CookieJar
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, status: int = 200, body: str = "{}"):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self._body

    async def read(self):
        return self._body.encode("utf-8", "replace")


class _Jar:
    def __init__(self, *args, initial=None, pan=None, **kwargs):
        self._all = {str(k): str(v) for k, v in (initial or {}).items()}
        self._pan = {str(k): str(v) for k, v in (pan or {}).items()}

    def update_cookies(self, cookies=None, *args, **kwargs):
        for key, value in (cookies or {}).items():
            self._all[str(key)] = str(value)

    def __iter__(self):
        return iter(SimpleNamespace(key=k, value=v) for k, v in self._all.items())

    def filter_cookies(self, url):
        # complete_login 只从 pan 视图取 Cookie；测试按需注入。
        return {k: SimpleNamespace(value=v) for k, v in self._pan.items()}


def _install_login_session(
    monkeypatch,
    body: str,
    *,
    login_cookies: dict | None = None,
    pan_cookies: dict | None = None,
):
    """模拟 qrbdusslogin 的 CookieJar：全量 != pan 过滤视图；记录请求参数。"""
    captured = {
        "login_params": [],
        "login_headers": [],
        "login_cookies": dict(login_cookies or {}),
        "pan_cookies": dict(pan_cookies or {}),
    }

    class _Session:
        def __init__(self, *args, **kwargs):
            self._jar = kwargs.get("cookie_jar")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            captured["login_params"].append(dict(params or {}))
            captured["login_headers"].append(dict(headers or {}))
            if self._jar is not None:
                for key, value in captured["login_cookies"].items():
                    self._jar.update_cookies({key: value})
            return _Resp(200, body)

    def _jar_factory(*args, **kwargs):
        return _Jar(*args, initial=captured["login_cookies"], pan=captured["pan_cookies"], **kwargs)

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", _jar_factory)
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)
    return captured


def _stub_auth_hop(monkeypatch, result: dict | None = None):
    calls = []

    async def _auth(bduss, cookies=None):
        calls.append({"bduss": bduss, "cookies": dict(cookies or {})})
        return dict(result or {})

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _auth)
    return calls


def _enable_verify(monkeypatch):
    """显式开启 complete_login 的短验活（默认关闭，避免 405）。"""
    monkeypatch.setenv("FREEDECK_BAIDU_VERIFY", "1")


_WAF_FORBIDDEN_HEADERS = {"referer", "origin", "accept-language"}


def _assert_pan_headers_minimal(headers):
    lower = {str(k).strip().lower(): str(v) for k, v in (headers or {}).items()}
    assert not (_WAF_FORBIDDEN_HEADERS & set(lower)), (
        f"pan 请求不应带触发 WAF 的请求头：{sorted(_WAF_FORBIDDEN_HEADERS & set(lower))}"
    )
    assert lower.get("user-agent"), "pan 请求必须保留 User-Agent"


def _install_verify(monkeypatch, *, ok: bool = True, user: str = "", cookie: str = "", message: str = "", stage: str = "ok"):
    """stub verify_pan_login；返回 seen（含传给 verify 的候选与 cookie map）。"""
    seen = []

    async def _verify(cookie_value, *, stoken_candidates=None, **kwargs):
        base = baidu_qr._parse_cookie_map(cookie_value)
        seen.append({"cookie": dict(base), "candidates": list(stoken_candidates or [])})
        if not ok:
            return {
                "ok": False,
                "stage": stage,
                "message": message,
                "errno": -6,
                "user": "",
                "vip_type": 0,
                "bdstoken_ok": False,
                "stoken_ok": False,
                "list_ok": False,
                "checks": [],
                "cookie": baidu_qr._join_cookie_map(base),
            }
        final = baidu_qr._parse_cookie_map(cookie) if cookie else base
        return {
            "ok": True,
            "stage": "ok",
            "message": "ok",
            "errno": 0,
            "user": user,
            "vip_type": 0,
            "bdstoken_ok": True,
            "stoken_ok": True,
            "list_ok": True,
            "checks": [],
            "cookie": baidu_qr._join_cookie_map(final),
        }

    monkeypatch.setattr(baidu_qr, "verify_pan_login", _verify)
    return seen


def _login_body(
    *,
    bduss: str = "FAKE-BDUSS",
    stoken: str = "FAKE-PP-STOKEN",
    ptoken: str = "FAKE-PTOKEN",
    stoken_list: list[str] | None = None,
    display: str = "tester",
    err_no: str = "0",
    msg: str = "",
) -> str:
    session: dict = {"bduss": bduss, "stoken": stoken, "ptoken": ptoken}
    if stoken_list is not None:
        session["stokenList"] = html.escape(json.dumps(stoken_list), quote=True)
    payload = {
        "errInfo": {"no": err_no, "msg": msg},
        "code": "110000" if err_no == "0" else err_no,
        "message": msg,
        "data": {
            "u": "https://pan.baidu.com/disk/home",
            "userName": "",
            "session": session,
            "user": {"displayName": display, "username": "", "userId": "1001"},
        },
        "traceid": "",
    }
    return json.dumps(payload, ensure_ascii=False)


def _patch_pan_api(monkeypatch, handler):
    """替换 _pan_api_get_json（verify_pan_login 的 HTTP 层），返回 calls。"""
    calls = []

    async def _fake(url, params=None, cookie_header="", *, timeout=8.0):
        params_dict = dict(params or {})
        calls.append({"url": url, "params": params_dict, "cookie": cookie_header, "timeout": timeout})
        result = handler(url, params_dict, cookie_header)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(baidu_qr, "_pan_api_get_json", _fake)
    return calls


def _cookie_value(header: str, name: str) -> str:
    return baidu_qr._parse_cookie_map(header).get(name, "")


# ---------------------------------------------------------------------------
# 1) stokenList / netdisk# STOKEN 与 BFESS
# ---------------------------------------------------------------------------


def test_netdisk_stokens_from_escaped_stoken_list_and_html():
    escaped = html.escape(
        json.dumps(["tb#FAKE-TB", "pp#FAKE-PP", "netdisk#FAKE-PAN", "pcs#FAKE-PCS"]), quote=True
    )
    assert baidu_qr._netdisk_stokens_from_value(escaped) == ["FAKE-PAN"]
    assert baidu_qr._netdisk_stokens_from_value(["netdisk#A", "pp#B"]) == ["A"]
    assert baidu_qr._netdisk_stokens_from_value({"netdisk": "C"}) == ["C"]
    assert baidu_qr._netdisk_stokens_from_login({}, "<stoken>netdisk#FAKE-HTML</stoken>") == ["FAKE-HTML"]
    assert baidu_qr._netdisk_stokens_from_login({"stoken": "FAKE-PP-RAW"}) == []


def test_complete_login_uses_netdisk_stoken_not_passport_session_stoken(monkeypatch):
    body = _login_body(
        stoken="FAKE-PP-STOKEN",
        stoken_list=["tb#FAKE-TB", "pp#FAKE-PP-STOKEN", "netdisk#FAKE-PAN-STOKEN"],
    )
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
        pan_cookies={"BDUSS": "FAKE-BDUSS"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    seen = _install_verify(monkeypatch, user="", cookie="")

    result = asyncio.run(baidu_qr.complete_login("FAKE-V", cookies={"BAIDUID": "FAKE-QR"}))

    cookie = result["cookie"]
    assert "STOKEN=FAKE-PAN-STOKEN" in cookie
    assert "STOKEN=FAKE-PP-STOKEN" not in cookie
    assert "PTOKEN=FAKE-PTOKEN" in cookie
    # 有 netdisk# 时跳过 auth hop（减少登录后的请求；避免 405 雪崩）。
    assert auth_calls == [], "stokenList netdisk# 存在时不应再走 auth hop"
    assert result["verified"] is True
    # P1-1：只有 netdisk# 候选；session.stoken 的 pp# 裸值不再进候选，也不会落盘。
    assert seen and seen[0]["candidates"][0] == "FAKE-PAN-STOKEN"
    assert "FAKE-PP-STOKEN" not in seen[0]["candidates"]


def test_complete_login_accepts_bfess_only_bduss(monkeypatch):
    body = _login_body(
        bduss="",
        stoken="FAKE-PP-STOKEN",
        stoken_list=["pp#FAKE-PP-STOKEN", "netdisk#FAKE-PAN-STOKEN"],
    )
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS_BFESS": "FAKE-BFESS-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
        pan_cookies={"BDUSS_BFESS": "FAKE-BFESS-BDUSS"},
    )
    _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    _install_verify(monkeypatch)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert result["BDUSS"] == "FAKE-BFESS-BDUSS"
    cookie = result["cookie"]
    assert "BDUSS=FAKE-BFESS-BDUSS" in cookie
    assert "BDUSS_BFESS=FAKE-BFESS-BDUSS" in cookie
    assert "STOKEN=FAKE-PAN-STOKEN" in cookie


def test_complete_login_skips_auth_hop_when_netdisk_token_present(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-NETDISK-STOKEN"])
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {"STOKEN": "FAKE-AUTH-PAN", "PTOKEN": "FAKE-AUTH-PTOKEN"})
    _enable_verify(monkeypatch)
    seen = _install_verify(monkeypatch)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    # 有 netdisk# 时不再 auth hop（减少请求）；明确的 netdisk# 候选排第一。
    assert auth_calls == []
    assert result["cookie"].startswith("BDUSS=FAKE-BDUSS; STOKEN=FAKE-NETDISK-STOKEN;")
    assert seen[0]["candidates"][0] == "FAKE-NETDISK-STOKEN"
    assert "FAKE-PP-STOKEN" not in seen[0]["candidates"]


def test_complete_login_uses_auth_hop_when_no_netdisk_token(monkeypatch):
    """没有 stokenList netdisk# 时仍走 auth hop 补 pan STOKEN（旧路径）。"""
    body = _login_body(stoken="FAKE-PP-STOKEN")
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(
        monkeypatch, {"STOKEN": "FAKE-AUTH-PAN", "PTOKEN": "FAKE-AUTH-PTOKEN"}
    )
    _enable_verify(monkeypatch)
    seen = _install_verify(monkeypatch)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert auth_calls, "无 netdisk# 时应走 auth hop"
    assert auth_calls[0]["cookies"].get("BDUSS") == "FAKE-BDUSS"
    assert "STOKEN" not in auth_calls[0]["cookies"], "passport STOKEN 不应喂给 auth hop"
    assert "STOKEN=FAKE-AUTH-PAN" in result["cookie"]
    assert "PTOKEN=FAKE-AUTH-PTOKEN" in result["cookie"]
    assert seen[0]["candidates"][0] == "FAKE-AUTH-PAN"
    assert "FAKE-PP-STOKEN" not in seen[0]["candidates"]


def test_complete_login_rejects_passport_session_stoken_when_auth_hop_empty(monkeypatch):
    """P1-1：无 netdisk#、auth hop 空、session/login Cookie 有裸 STOKEN(pp#) → 必须失败。"""
    body = _login_body(stoken="FAKE-PP-STOKEN")
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
        pan_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {})

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert auth_calls, "无 netdisk# 时应尝试 auth hop"
    message = str(exc_info.value)
    assert "STOKEN" in message and "未取得" in message
    # 不能把 session.stoken / login Cookie 的裸 passport 值当网盘 STOKEN 保存。
    assert "FAKE-PP-STOKEN" not in message


def test_complete_login_rejects_passport_stoken_when_auth_hop_405(monkeypatch):
    """P1-1：auth hop 遇 405 且无 netdisk#，即使 session.stoken 非空也必须失败（不保存）。"""
    body = _login_body(stoken="FAKE-PP-STOKEN")
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )

    async def _auth_405(bduss, cookies=None):
        baidu_qr._note_pan_blocked(60)
        return {}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _auth_405)

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))

    message = str(exc_info.value)
    assert "限流" in message and "稍后重试扫码" in message
    assert "FAKE-PP-STOKEN" not in message


def test_complete_login_cooldown_skips_auth_hop_and_fails_readable(monkeypatch):
    """P1-2：无 netdisk# 且冷却中 → 不调 auth hop（0 pan 请求），走可读冷却失败。"""
    body = _login_body(stoken="FAKE-PP-STOKEN")
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {"STOKEN": "FAKE-AUTH-PAN"})
    baidu_qr._note_pan_blocked(60)

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert auth_calls == [], "冷却期内无 netdisk# 时不得调用 auth hop"
    message = str(exc_info.value)
    assert "限流" in message and "稍后重试扫码" in message
    assert "STOKEN" in message


def test_complete_login_drops_invalid_short_netdisk_token(monkeypatch):
    """P1-1：netdisk# 值形状异常（过短）→ 视为无 netdisk# → 不保存该值。"""
    body = _login_body(stoken="FAKE-PP-STOKEN", stoken_list=["netdisk#abc"])
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {})

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert auth_calls, "无效 netdisk# 应视为没有 netdisk#，继续 auth hop"
    assert "STOKEN" in str(exc_info.value)
    assert "abc" not in str(exc_info.value)


def test_complete_login_requires_pan_stoken_when_all_sources_empty(monkeypatch):
    body = _login_body(bduss="FAKE-BDUSS", stoken="", ptoken="")
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _install_verify(monkeypatch)  # 即使 verify stub 通过，complete_login 也不收无 STOKEN 的 Cookie

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))
    assert "STOKEN" in str(exc_info.value)


def test_complete_login_params_match_browser_qr_flow(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    captured = _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _install_verify(monkeypatch)

    asyncio.run(baidu_qr.complete_login("FAKE-V", cookies={"BAIDUID": "FAKE-QR"}))

    params = captured["login_params"][0]
    assert params["bduss"] == "FAKE-V"
    assert params["tpl"] == "netdisk"
    assert params["loginVersion"] == "v4"
    assert params["qrcode"] == "1"
    assert params["alg"] == "v3"
    assert "time" in params and "traceid" in params
    assert str(params["callback"]).startswith("bd__cbs__")
    assert captured["login_headers"][0]["Referer"] == "https://pan.baidu.com/"


# ---------------------------------------------------------------------------
# 2) complete_login 验活 / 更新 Cookie
# ---------------------------------------------------------------------------


def test_complete_login_verify_failure_is_warning_not_failure(monkeypatch):
    """登录成功不再被验活阻塞：verify 失败只 warning，cookie 仍返回成功。"""
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    _install_verify(monkeypatch, ok=False, stage="risk_control", message="百度网盘要求安全验证（风控），请稍后重试")

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert result["verified"] is False
    assert "安全验证" in result["warning"]
    assert result["verification_skipped"] is False
    assert "BDUSS=FAKE-BDUSS" in result["cookie"]
    assert "STOKEN=FAKE-PAN-STOKEN" in result["cookie"]


def test_complete_login_returns_verified_user_and_renewed_cookie(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-OLD-STOKEN"], display="old-display")
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    _install_verify(
        monkeypatch,
        user="uinfo-name",
        cookie="BDUSS=FAKE-BDUSS; STOKEN=FAKE-RENEWED-STOKEN; PTOKEN=FAKE-PTOKEN",
    )

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert result["user_account"] == "uinfo-name"
    assert "STOKEN=FAKE-RENEWED-STOKEN" in result["cookie"]
    assert "FAKE-OLD-STOKEN" not in result["cookie"]
    assert result["verified"] is True


def test_complete_login_default_skips_verify_and_saves_cookie(monkeypatch):
    """默认（无 env）完全不验活、不 list、不 auth hop：仅硬条件失败才报错。"""
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    auth_calls = _stub_auth_hop(monkeypatch, {})
    verify_calls = []

    async def _boom(*args, **kwargs):
        verify_calls.append((args, kwargs))
        raise AssertionError("默认不应调用 verify_pan_login")

    monkeypatch.setattr(baidu_qr, "verify_pan_login", _boom)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert verify_calls == []
    assert auth_calls == []
    assert result["verified"] is False
    assert result["verification_skipped"] is True
    assert result["warning"] == ""
    assert "STOKEN=FAKE-PAN-STOKEN" in result["cookie"]


def test_complete_login_cooldown_skips_verify_and_still_saves(monkeypatch):
    """405 冷却期内开启 verify 也不发请求、不阻塞，warning 提示限流。"""
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    called = []

    async def _boom(*args, **kwargs):
        called.append(1)
        raise AssertionError("冷却期内不应调用 verify_pan_login")

    monkeypatch.setattr(baidu_qr, "verify_pan_login", _boom)
    baidu_qr._note_pan_blocked(60)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert called == []
    assert result["verified"] is False
    assert result["verification_skipped"] is False
    assert result["warning"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert "STOKEN=FAKE-PAN-STOKEN" in result["cookie"]


def test_complete_login_verify_timeout_or_exception_still_saves(monkeypatch):
    """verify 超时/抛异常都只 warning，不拒绝已确认登录。"""
    for exc in (asyncio.TimeoutError(), RuntimeError("verify exploded")):
        body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
        _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
        _stub_auth_hop(monkeypatch, {})
        _enable_verify(monkeypatch)

        async def _raise(*args, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(baidu_qr, "verify_pan_login", _raise)
        result = asyncio.run(baidu_qr.complete_login("FAKE-V"))
        assert result["verified"] is False
        assert result["warning"]
        assert "STOKEN=FAKE-PAN-STOKEN" in result["cookie"]


def test_complete_login_env_verify_real_405_still_saves(monkeypatch):
    """走真实 verify_pan_login 路径：uinfo 405 → 冷却 + warning，但登录仍成功落盘。"""
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _enable_verify(monkeypatch)
    _patch_pan_api(monkeypatch, lambda url, params, cookie: (405, {}, "<html>405 Not Allowed</html>"))

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert result["verified"] is False
    assert result["verification_skipped"] is False
    assert result["warning"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert "STOKEN=FAKE-PAN-STOKEN" in result["cookie"]
    assert "BDUSS=FAKE-BDUSS" in result["cookie"]
    assert baidu_qr._pan_cooldown_remaining() > 0


# ---------------------------------------------------------------------------
# 3) verify_pan_login：uinfo + gettemplatevariable + list
# ---------------------------------------------------------------------------


def _pan_ok_handler(*, uinfo_user="tester", uinfo_vip=2, working_stokens={"FAKE-PAN"}):
    """按 URL 返回 uinfo / tmpl / list；tmpl 只接受 working_stokens 里的 STOKEN。"""
    state = {"tmpl": 0, "list": 0}

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": uinfo_user, "vip_type": uinfo_vip}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            state["tmpl"] += 1
            token = _cookie_value(cookie_header, "STOKEN")
            if token in working_stokens:
                return (
                    200,
                    {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN", "username": uinfo_user}},
                    "{}",
                )
            return (200, {"errno": -6, "errmsg": "Invalid Stoken"}, "{}")
        if url.endswith("/api/list"):
            state["list"] += 1
            return (200, {"errno": 0, "list": []}, "{}")
        raise AssertionError(f"unexpected url {url}")

    return _handler, state


def test_verify_pan_login_ok_checks_uinfo_stoken_and_list(monkeypatch):
    handler, state = _pan_ok_handler()
    calls = _patch_pan_api(monkeypatch, handler)

    result = asyncio.run(
        baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN; PTOKEN=FAKE-PTOKEN")
    )

    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result["user"] == "tester"
    assert result["vip_type"] == 2
    assert result["stoken_ok"] is True
    assert result["bdstoken_ok"] is True
    assert result["list_ok"] is True
    assert [c["id"] for c in result["checks"]] == ["bduss", "uinfo", "stoken", "list"]
    assert state["tmpl"] == 1 and state["list"] == 1
    assert len(calls) == 3
    list_call = next(c for c in calls if c["url"].endswith("/api/list"))
    # 复审 P1-4：/api/list 探针必须带 template 拿到的 bdstoken。
    assert list_call["params"]["bdstoken"] == "FAKE-BDSTOKEN"
    assert list_call["params"]["dir"] == "/"


def test_verify_pan_login_switches_from_passport_to_netdisk_candidate(monkeypatch):
    handler, state = _pan_ok_handler(working_stokens={"FAKE-NETDISK"})
    _patch_pan_api(monkeypatch, handler)

    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP",
            stoken_candidates=["FAKE-PP", "FAKE-NETDISK"],
        )
    )

    assert result["ok"] is True
    assert "STOKEN=FAKE-NETDISK" in result["cookie"]
    assert "FAKE-PP" not in result["cookie"]
    assert state["tmpl"] == 2, "应先验 passport 候选（-6），再换 netdisk# 候选"
    assert state["list"] == 1


def test_verify_pan_login_renews_stoken_after_minus6(monkeypatch):
    handler, state = _pan_ok_handler(working_stokens={"FAKE-FRESH"})
    _patch_pan_api(monkeypatch, handler)
    renew_calls = []

    async def _renew(bduss, cookies, **kwargs):
        renew_calls.append({"bduss": bduss, "has_stoken": "STOKEN" in cookies})
        return {"STOKEN": "FAKE-FRESH"}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _renew)

    result = asyncio.run(
        baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP", stoken_candidates=["FAKE-PP"])
    )

    assert result["ok"] is True
    assert "STOKEN=FAKE-FRESH" in result["cookie"]
    assert renew_calls and renew_calls[0]["bduss"] == "FAKE-BDUSS"
    assert state["tmpl"] == 2


def test_verify_pan_login_reports_stoken_invalid_when_renew_fails(monkeypatch):
    handler, state = _pan_ok_handler(working_stokens=set())
    _patch_pan_api(monkeypatch, handler)

    async def _renew(bduss, cookies, **kwargs):
        return {}

    monkeypatch.setattr(baidu_qr, "_fetch_pan_stoken", _renew)

    result = asyncio.run(
        baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP", stoken_candidates=["FAKE-PP"])
    )

    assert result["ok"] is False
    assert result["stage"] == "stoken_invalid"
    assert result["errno"] == -6
    assert "STOKEN" in result["message"]
    assert "errno=-6" in result["message"]


def test_verify_pan_login_classifies_risk_control_without_cookie_leak(monkeypatch):
    calls = []

    def _handler(url, params, cookie_header):
        calls.append(url)
        return (200, {"errno": -20, "errmsg": "安全验证", "show_msg": "FAKE-SECRET-should-not-appear"}, "{}")

    _patch_pan_api(monkeypatch, _handler)

    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-PRIVATE-BDUSS; STOKEN=FAKE-PRIVATE-STOKEN"))

    assert result["ok"] is False
    assert result["stage"] == "risk_control"
    assert "安全验证" in result["message"]
    assert "风控" in result["message"]
    assert "FAKE-PRIVATE" not in result["message"]
    assert len(calls) == 1, "uinfo 明确风控后不应继续请求 STOKEN/list"


def test_verify_pan_login_transport_error_retries_once(monkeypatch):
    calls = []

    async def _fake(url, params=None, cookie_header="", *, timeout=8.0):
        calls.append(url)
        raise baidu_qr._PanApiTransportError("OSError: upstream connect timeout")

    monkeypatch.setattr(baidu_qr, "_pan_api_get_json", _fake)

    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is False
    assert result["stage"] == "transport"
    assert "暂不可用" in result["message"]
    assert len(calls) == 2, "网络异常应重试一次"


def test_verify_pan_login_missing_bduss_does_not_hit_network(monkeypatch):
    calls = _patch_pan_api(monkeypatch, lambda *a: (_ for _ in ()).throw(AssertionError("no network")))

    result = asyncio.run(baidu_qr.verify_pan_login("STOKEN=FAKE-PAN"))

    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert "BDUSS" in result["message"]
    assert calls == []


def test_verify_pan_login_list_auth_error_is_warning_not_login_failure(monkeypatch):
    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
        if url.endswith("/api/list"):
            return (200, {"errno": -6, "errmsg": "用户未登录"}, "{}")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)

    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    # 复审 P1-4/P1-3：uinfo + gettemplatevariable 已是强验活；list 只是补充探针，
    # 其 -6 只能 warning，不能把已确认登录 100% 拒掉。
    assert result["ok"] is True
    assert result["stage"] == "ok"
    assert result["stoken_ok"] is True
    assert result["list_ok"] is False
    list_check = next(c for c in result["checks"] if c["id"] == "list")
    assert list_check["status"] == "warn"
    assert "errno=-6" in list_check["detail"]


def test_verify_pan_login_list_405_html_is_warning_not_login_failure(monkeypatch):
    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
        if url.endswith("/api/list"):
            return (405, {}, "<html>405 Not Allowed</html>")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)

    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is True
    assert result["list_ok"] is False
    list_check = next(c for c in result["checks"] if c["id"] == "list")
    assert list_check["status"] == "warn"


def test_verify_pan_login_list_skipped_without_bdstoken(monkeypatch):
    """list 必须带 bdstoken；没拿到 bdstoken 就跳过探针（warning），不影响强验活。"""
    list_calls = []

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            return (200, {"errno": 0, "result": {}}, "{}")
        if url.endswith("/api/list"):
            list_calls.append(params)
            return (200, {"errno": 0, "list": []}, "{}")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is True
    assert result["stoken_ok"] is True
    assert result["bdstoken_ok"] is False
    assert result["list_ok"] is False
    assert list_calls == [], "没有 bdstoken 时不应发 list 探针"
    list_check = next(c for c in result["checks"] if c["id"] == "list")
    assert list_check["status"] == "warn"
    assert "bdstoken" in list_check["detail"]


def test_verify_pan_login_unknown_errno_continues_next_candidate(monkeypatch):
    """复审 P1-3：未知/非明确风控 errno（-1、2）不能 fatal，要继续试后面的候选。"""
    seen_tokens = []

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            token = _cookie_value(cookie_header, "STOKEN")
            seen_tokens.append(token)
            if token == "FAKE-FIRST":
                return (200, {"errno": -1, "errmsg": "系统繁忙"}, "{}")
            if token == "FAKE-SECOND":
                return (200, {"errno": 2, "errmsg": "参数错误"}, "{}")
            if token == "FAKE-THIRD":
                return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
            return (200, {"errno": -6}, "{}")
        if url.endswith("/api/list"):
            return (200, {"errno": 0, "list": []}, "{}")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP",
            stoken_candidates=["FAKE-FIRST", "FAKE-SECOND", "FAKE-THIRD"],
        )
    )

    assert result["ok"] is True
    assert "STOKEN=FAKE-THIRD" in result["cookie"]
    assert seen_tokens == ["FAKE-FIRST", "FAKE-SECOND", "FAKE-THIRD"]


def test_verify_pan_login_all_non_risk_errno_still_classifies(monkeypatch):
    """-9 等非明确风控 errno 也应试完所有候选；全失败后再按 login_invalid 报错。"""
    seen_tokens = []

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            seen_tokens.append(_cookie_value(cookie_header, "STOKEN"))
            return (200, {"errno": -9, "errmsg": "用户未登录"}, "{}")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-A",
            stoken_candidates=["FAKE-A", "FAKE-B"],
        )
    )

    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert seen_tokens == ["FAKE-A", "FAKE-B"]


def test_verify_pan_login_short_candidate_timeouts_and_no_retry(monkeypatch):
    """候选探针单次短超时（≤4s）且每个候选只打一次，不叠加 retry。"""
    tmpl_calls = []

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            token = _cookie_value(cookie_header, "STOKEN")
            tmpl_calls.append(token)
            if token == "FAKE-BAD":
                return (200, {"errno": -6}, "{}")
            return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
        if url.endswith("/api/list"):
            return (200, {"errno": 0, "list": []}, "{}")
        raise AssertionError(url)

    calls = _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP",
            stoken_candidates=["FAKE-BAD", "FAKE-GOOD"],
        )
    )

    assert result["ok"] is True
    assert tmpl_calls == ["FAKE-BAD", "FAKE-GOOD"]
    tmpl_http = [c for c in calls if c["url"].endswith("/api/gettemplatevariable")]
    assert len(tmpl_http) == 2, "每个候选只发一次，不做候选内 retry"
    assert all(c["timeout"] <= 4.0 for c in tmpl_http)
    assert all(c["timeout"] <= 4.0 for c in calls)


def test_verify_pan_login_slow_session_respects_budget_and_candidate_order(monkeypatch):
    """复审 P1-3：注入慢 session，验证总预算内返回、首候选是 netdisk（传入顺序）。"""
    tmpl_seen = []

    async def _fake(url, params=None, cookie_header="", *, timeout=8.0):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            tmpl_seen.append((_cookie_value(cookie_header, "STOKEN"), timeout))
            await asyncio.sleep(10)
            return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
        raise AssertionError(url)

    monkeypatch.setattr(baidu_qr, "_pan_api_get_json", _fake)
    started = time.monotonic()
    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-PP",
            stoken_candidates=["FAKE-FIRST", "FAKE-SECOND", "FAKE-THIRD"],
            timeout=0.12,
            budget=0.55,
            check_list=False,
        )
    )
    elapsed = time.monotonic() - started

    assert result["ok"] is False
    assert result["stage"] == "transport"
    assert elapsed < 1.8, f"慢 session 超过总预算：{elapsed:.2f}s"
    assert tmpl_seen and tmpl_seen[0][0] == "FAKE-FIRST", "候选顺序必须保持（netdisk 先）"
    assert tmpl_seen[0][1] <= 0.2, "单次候选探针应使用短超时"
    assert len(tmpl_seen) <= 3


def test_verify_budget_constants_fit_frontend_70s():
    """16s qrbdusslogin + 15s urllib + 8s auth hop + 22s 验活 + 8s 轮询 < 70s。"""
    assert baidu_qr.PAN_VERIFY_TIMEOUT_SECONDS <= 4.0
    assert baidu_qr.PAN_VERIFY_TOTAL_BUDGET_SECONDS <= baidu_qr.PAN_VERIFY_OUTER_TIMEOUT_SECONDS
    assert 16 + 15 + 8 + baidu_qr.PAN_VERIFY_OUTER_TIMEOUT_SECONDS + 8 < 70


def test_classify_pan_login_error_errno_zero_with_http_error_is_not_ok():
    stage, message = baidu_qr._classify_pan_login_error(0, 400, {"errno": 0})
    assert stage == "transport"
    assert "HTTP 400" in message
    assert baidu_qr._classify_pan_login_error(0, 200, {"errno": 0}) == ("ok", "")


# ---------------------------------------------------------------------------
# 3b) 405 冷却 / verify 遇限流不再继续打接口
# ---------------------------------------------------------------------------


def test_verify_pan_login_405_sets_cooldown_and_blocks_next_call(monkeypatch):
    calls = []

    def _handler(url, params, cookie_header):
        calls.append(url)
        if "405" in url or True:
            return (405, {}, "<html><title>405 Not Allowed</title></html>")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert result.get("transient") is True
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert baidu_qr._pan_cooldown_remaining() > 0
    assert len(calls) == 1, "uinfo 405 后不得继续 template/list"

    second = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))
    assert second["stage"] == "unavailable"
    assert second.get("transient") is True
    assert second["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert len(calls) == 1, "冷却期内不应再发任何请求"


def test_verify_pan_login_html_405_wrapped_as_200_also_cools_down(monkeypatch):
    _patch_pan_api(
        monkeypatch,
        lambda url, params, cookie: (200, {}, "<html><h1>405 Not Allowed</h1></html>"),
    )
    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))
    assert result["stage"] == "unavailable"
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_verify_pan_login_template_405_stops_candidates_and_cools_down(monkeypatch):
    tmpl_calls = []

    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            tmpl_calls.append(_cookie_value(cookie_header, "STOKEN"))
            return (405, {}, "<html>405 Not Allowed</html>")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(
        baidu_qr.verify_pan_login(
            "BDUSS=FAKE-BDUSS; STOKEN=FAKE-A",
            stoken_candidates=["FAKE-A", "FAKE-B", "FAKE-C"],
        )
    )

    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE
    assert tmpl_calls == ["FAKE-A"], "template 405 后应停止后续候选探测"
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_verify_pan_login_list_405_warns_but_keeps_ok_and_cools_down(monkeypatch):
    def _handler(url, params, cookie_header):
        if url.endswith("/rest/2.0/xpan/nas"):
            return (200, {"errno": 0, "baidu_name": "tester", "vip_type": 0}, "{}")
        if url.endswith("/api/gettemplatevariable"):
            return (200, {"errno": 0, "result": {"bdstoken": "FAKE-BDSTOKEN"}}, "{}")
        if url.endswith("/api/list"):
            return (405, {}, "<html>405 Not Allowed</html>")
        raise AssertionError(url)

    _patch_pan_api(monkeypatch, _handler)
    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is True
    assert result["stoken_ok"] is True
    assert result["list_ok"] is False
    assert baidu_qr._pan_cooldown_remaining() > 0
    list_check = next(c for c in result["checks"] if c["id"] == "list")
    assert list_check["status"] == "warn"
    assert list_check["detail"] == baidu_qr.PAN_BLOCKED_MESSAGE


def test_verify_pan_login_cooldown_skips_all_requests(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("冷却期内不应发请求")

    _patch_pan_api(monkeypatch, _boom)
    baidu_qr._note_pan_blocked(60)
    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is False
    assert result["stage"] == "unavailable"
    assert result.get("transient") is True
    assert result["message"] == baidu_qr.PAN_BLOCKED_MESSAGE


def test_note_pan_blocked_honours_retry_after_and_defaults_to_90s():
    baidu_qr._reset_qr_runtime_state()
    baidu_qr._note_pan_blocked("120")
    assert 115 <= baidu_qr._pan_cooldown_remaining() <= 121
    baidu_qr._reset_qr_runtime_state()
    baidu_qr._note_pan_blocked("")
    assert 88 <= baidu_qr._pan_cooldown_remaining() <= 91
    baidu_qr._reset_qr_runtime_state()
    baidu_qr._note_pan_blocked("1")  # 下限 10s，避免瞬间又打
    assert 9 <= baidu_qr._pan_cooldown_remaining() <= 11


# ---------------------------------------------------------------------------
# 4) unicast 解析与轮询临时错误
# ---------------------------------------------------------------------------


def test_parse_poll_handles_jsonp_unknown_status_and_invalid_json():
    jsonp = 'tangram_guid_1({"errno":0,"channel_v":"{\\"status\\":0,\\"v\\":\\"FAKE-V\\"}"})'
    assert parse_qr_poll_payload(jsonp) == {"status": "confirmed", "v": "FAKE-V"}
    assert parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"status\\":-1}"}')["status"] == "expired"
    # 明确过期状态：-1/-2/2。
    expired_2 = parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"status\\":2}"}')
    assert expired_2["status"] == "expired"
    unknown = parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"status\\":3}"}')
    assert unknown["status"] == "error" and unknown.get("transient") is True
    legacy = parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"v\\":\\"FAKE-LEGACY\\"}"}')
    assert legacy == {"status": "confirmed", "v": "FAKE-LEGACY"}
    bad = parse_qr_poll_payload("<html>502 Bad Gateway</html>")
    assert bad["status"] == "error" and bad.get("transient") is True
    busy = parse_qr_poll_payload('{"errno":3,"prompt":"系统繁忙"}')
    assert busy["status"] == "error" and busy.get("transient") is True
    blocked = parse_qr_poll_payload('{"errno":50000}')
    assert blocked["status"] == "error"
    assert blocked.get("risk_control") is True
    assert "风控" in blocked["error"]
    assert "transient" not in blocked


def test_parse_poll_status1_with_v_is_confirmed_but_without_v_is_scanned():
    """2026-12 实测：status=1 + v 必须 confirmed 直接兑换；status=1 无 v 仍 scanned。"""
    with_v = json.dumps({"errno": 0, "channel_v": json.dumps({"status": 1, "v": "FAKE-V-CONFIRM"})})
    assert parse_qr_poll_payload(with_v) == {"status": "confirmed", "v": "FAKE-V-CONFIRM"}
    without_v = json.dumps({"errno": 0, "channel_v": json.dumps({"status": 1})})
    assert parse_qr_poll_payload(without_v) == {"status": "scanned"}
    status0 = json.dumps({"errno": 0, "channel_v": json.dumps({"status": 0, "v": "FAKE-V-0"})})
    assert parse_qr_poll_payload(status0) == {"status": "confirmed", "v": "FAKE-V-0"}
    # 明确 expired status 即使带 v 也不兑换（防止拿过期票据反复请求）。
    expired_with_v = json.dumps(
        {"errno": 0, "channel_v": json.dumps({"status": 2, "v": "FAKE-EXPIRED-V"})}
    )
    assert parse_qr_poll_payload(expired_with_v)["status"] == "expired"


def _install_poll_session(monkeypatch, attempts):
    """poll_qr 用：依次返回 (status, body) 或抛异常；urllib 假回退总是失败。"""
    state = {"index": 0}

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            item = attempts[min(state["index"], len(attempts) - 1)]
            state["index"] += 1
            if isinstance(item, BaseException):
                raise item
            return _Resp(*item)

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)

    def _fail_urllib(*args, **kwargs):
        raise OSError("urllib unavailable in test")

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fail_urllib)


def test_poll_qr_http_502_keeps_qr_alive_then_gives_up_after_five(monkeypatch):
    _install_poll_session(monkeypatch, [(502, "<html>502 Bad Gateway</html>")])

    for _ in range(4):
        result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-502"))
        assert result["status"] == "waiting"
        assert result.get("transient") is True
    fifth = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-502"))
    assert fifth["status"] == "error"
    assert "连续 5 次" in fifth["error"]


def test_poll_qr_html_200_is_transient_not_expired(monkeypatch):
    _install_poll_session(monkeypatch, [(200, "<html>login redirect</html>")])

    result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-HTML"))
    assert result["status"] == "waiting"
    assert result.get("transient") is True


def test_poll_qr_transient_counter_resets_after_waiting(monkeypatch):
    _install_poll_session(
        monkeypatch,
        [
            OSError("tls glitch"),
            OSError("tls glitch"),
            (200, '{"errno":1}'),
            OSError("tls glitch"),
            OSError("tls glitch"),
            OSError("tls glitch"),
            OSError("tls glitch"),
            OSError("tls glitch"),
        ],
    )
    sign = "FAKE-SIGN-RESET"
    assert asyncio.run(baidu_qr.poll_qr(sign))["status"] == "waiting"
    assert asyncio.run(baidu_qr.poll_qr(sign))["status"] == "waiting"
    # 一次正常 waiting 必须清零计数，否则偶发抖动叠加会让二维码提前终止。
    assert asyncio.run(baidu_qr.poll_qr(sign))["status"] == "waiting"
    for _ in range(4):
        assert asyncio.run(baidu_qr.poll_qr(sign))["status"] == "waiting"
    assert asyncio.run(baidu_qr.poll_qr(sign))["status"] == "error"


def test_poll_qr_scanned_then_confirmed_sequence(monkeypatch):
    """扫码时序：先 status=1（无 v）→ scanned；下一次 status=0+v → confirmed。"""
    scanned_body = json.dumps({"errno": 0, "channel_v": json.dumps({"status": 1})})
    confirmed_body = json.dumps(
        {"errno": 0, "channel_v": json.dumps({"status": 0, "v": "FAKE-V-TIMING"})}
    )
    _install_poll_session(monkeypatch, [(200, scanned_body), (200, confirmed_body)])
    sign = "FAKE-SIGN-TIMING"

    first = asyncio.run(baidu_qr.poll_qr(sign, timeout=2))
    assert first == {"status": "scanned"}
    second = asyncio.run(baidu_qr.poll_qr(sign, timeout=2))
    assert second == {"status": "confirmed", "v": "FAKE-V-TIMING"}


def test_poll_qr_set_cookie_updates_shared_dict_and_feeds_complete_login(monkeypatch):
    """共享 Cookie 会话：poll 的 Set-Cookie 写回 mutable dict，后续 complete_login 带上。"""

    class _Session:
        def __init__(self, *args, **kwargs):
            self._jar = kwargs.get("cookie_jar")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            assert "unicast" in url
            if self._jar is not None:
                self._jar.update_cookies({"BAIDUID": "POLL-NEW", "POLLFLAG": "1"})
            return _Resp(200, '{"errno":1}')

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)

    shared = {"BAIDUID": "OLD"}
    result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-SHARED", timeout=1, cookies=shared))

    # poll 结果不返回/不暴露 Cookie（不进入 RPC）；只就地更新传入 dict。
    assert result == {"status": "waiting"}
    assert "cookies" not in result
    assert shared["BAIDUID"] == "POLL-NEW"
    assert shared["POLLFLAG"] == "1"

    # 后续 complete_login 用同一个 shared dict：auth hop seed 与最终 cookie 都带上更新值。
    body = _login_body(stoken="FAKE-PP-STOKEN")  # 无 netdisk# → auth hop
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    auth_calls = _stub_auth_hop(monkeypatch, {"STOKEN": "FAKE-AUTH-PAN"})
    login = asyncio.run(baidu_qr.complete_login("FAKE-V", cookies=shared))

    assert auth_calls, "无 netdisk# 时应走 auth hop"
    assert auth_calls[0]["cookies"].get("BAIDUID") == "POLL-NEW"
    assert auth_calls[0]["cookies"].get("POLLFLAG") == "1"
    assert "BAIDUID=POLL-NEW" in login["cookie"]
    assert "POLLFLAG=1" in login["cookie"]


def test_poll_qr_urllib_fallback_merges_response_cookies_into_shared_dict(monkeypatch):
    class _BrokenSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            raise OSError("aiohttp unavailable")

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _BrokenSession)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)
    monkeypatch.setattr(
        baidu_qr,
        "_urllib_get_text",
        lambda url, params=None, *, timeout=15.0, cookies=None, **kwargs: (
            '{"errno":1}',
            {"POLLURLLIB": "1"},
        ),
    )
    shared = {"BAIDUID": "OLD"}
    result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-URLCOOKIE", timeout=1, cookies=shared))

    assert result == {"status": "waiting"}
    assert shared["POLLURLLIB"] == "1"
    assert shared["BAIDUID"] == "OLD", "urllib 回退只合并新 Cookie，不应清掉已有值"


def test_baidu_poll_timeout_is_20s_and_login_flow_uses_it():
    import inspect
    from pathlib import Path

    assert baidu_qr.QR_POLL_TIMEOUT_SECONDS == 20.0
    assert inspect.signature(baidu_qr.poll_qr).parameters["timeout"].default == 20.0
    source = (
        Path(__file__).resolve().parents[1] / "py_modules" / "login_flow.py"
    ).read_text(encoding="utf-8")
    assert "timeout=20.0" in source
    assert len(source.splitlines()) < 1500


# ---------------------------------------------------------------------------
# 5) gid 复用、JSONP 请求、图片校验与 Cookie 域名权威度
# ---------------------------------------------------------------------------


def _install_capturing_session(monkeypatch, responses):
    """按 URL 返回 JSONP/JSON；记录所有请求 params。"""
    calls = []
    index = {"i": 0}

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
            body = responses[min(index["i"], len(responses) - 1)]
            index["i"] += 1
            return _Resp(200, body)

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)
    return calls


def _install_status_session(monkeypatch, responses):
    """按顺序返回 (status, body) 或抛异常；记录 URL。"""
    calls = []

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
            item = responses[min(len(calls) - 1, len(responses) - 1)]
            if isinstance(item, BaseException):
                raise item
            return _Resp(*item)

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)
    return calls


def test_pan_header_builders_minimal_and_passport_qr_headers_unchanged():
    """2026-12 根因：pan WAF 405 由 Referer/Accept-Language/Origin 触发；passport QR 不动。"""
    for builder in (
        baidu_qr._pan_api_headers,
        baidu_qr._auth_hop_headers,
        baidu_qr._pan_home_headers,
    ):
        headers = builder()
        _assert_pan_headers_minimal(headers)
    # passport getqrcode/poll/qrbdusslogin 维持原有 Referer/Accept-Language（它们工作正常）。
    assert "Referer" in baidu_qr.HEADERS
    assert "Accept-Language" in baidu_qr.HEADERS


def test_pan_api_get_json_sends_no_waf_headers(monkeypatch):
    calls = _install_status_session(
        monkeypatch, [(200, '{"errno":0,"baidu_name":"tester","vip_type":0}')]
    )
    monkeypatch.setattr(baidu_qr, "_ssl_context", lambda: None)
    result = asyncio.run(
        baidu_qr._pan_api_get_json(
            baidu_qr.PAN_UINFO_URL, {"method": "uinfo"}, "BDUSS=FAKE-BDUSS", timeout=1
        )
    )
    assert result[0] == 200
    assert calls and calls[0]["url"].endswith("/rest/2.0/xpan/nas")
    _assert_pan_headers_minimal(calls[0]["headers"])
    assert calls[0]["headers"].get("Accept") == "application/json, text/plain, */*"


def test_fetch_pan_stoken_cooldown_entry_makes_zero_requests(monkeypatch):
    """P1-2：冷却期入口直接返回 {}；不访问 auth hop/两个首页/urllib。"""
    calls = _install_status_session(monkeypatch, [(200, "should-not-be-called")])
    urllib_calls = []

    def _urllib(*args, **kwargs):
        urllib_calls.append(1)
        return "text", {}

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _urllib)
    baidu_qr._note_pan_blocked(60)

    result = asyncio.run(baidu_qr._fetch_pan_stoken("FAKE-BDUSS", {"BAIDUID": "FAKE-QR"}))

    assert result == {}
    assert calls == []
    assert urllib_calls == []


def test_fetch_pan_stoken_auth_405_returns_immediately_without_home_or_urllib(monkeypatch):
    calls = _install_status_session(monkeypatch, [(405, "<html>405 Not Allowed</html>")])
    urllib_calls = []
    monkeypatch.setattr(
        baidu_qr, "_urllib_get_text", lambda *a, **k: urllib_calls.append(1) or ("", {})
    )

    result = asyncio.run(baidu_qr._fetch_pan_stoken("FAKE-BDUSS", {"BAIDUID": "FAKE-QR"}))

    assert result == {}
    assert [c["url"] for c in calls] == [baidu_qr.QR_AUTH_URL]
    assert urllib_calls == []
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_fetch_pan_stoken_home_405_stops_second_home_and_urllib(monkeypatch):
    """auth 200 无 STOKEN 后，第一个 pan 首页 405 必须立即停，不试第二个首页/urllib。"""
    calls = _install_status_session(
        monkeypatch,
        [
            (200, "auth no cookies"),
            (405, "<html>405 Not Allowed</html>"),
            (200, "second-home-should-not-run"),
        ],
    )
    urllib_calls = []
    monkeypatch.setattr(
        baidu_qr, "_urllib_get_text", lambda *a, **k: urllib_calls.append(1) or ("", {})
    )

    result = asyncio.run(baidu_qr._fetch_pan_stoken("FAKE-BDUSS", {"BAIDUID": "FAKE-QR"}))

    assert result == {}
    assert [c["url"] for c in calls] == [baidu_qr.QR_AUTH_URL, baidu_qr.PAN_HOME_URLS[0]]
    assert urllib_calls == []
    assert baidu_qr._pan_cooldown_remaining() > 0


def test_fetch_pan_stoken_urllib_405_stops_and_cools_down(monkeypatch):
    import io
    import urllib.error

    _install_status_session(monkeypatch, [OSError("aiohttp unavailable")])
    urllib_calls = []

    def _urllib_405(url, params=None, *, timeout=15.0, cookies=None, headers=None):
        urllib_calls.append(url)
        raise urllib.error.HTTPError(
            url,
            405,
            "Method Not Allowed",
            {"Retry-After": "120"},
            io.BytesIO(b"<html>405 Not Allowed</html>"),
        )

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _urllib_405)

    result = asyncio.run(baidu_qr._fetch_pan_stoken("FAKE-BDUSS", {"BAIDUID": "FAKE-QR"}))

    assert result == {}
    assert urllib_calls == [baidu_qr.QR_AUTH_URL]
    assert 115 <= baidu_qr._pan_cooldown_remaining() <= 121


def test_request_qr_jsonp_remembers_gid_and_poll_reuses_it(monkeypatch):
    ts = "1798379269396"
    getqrcode = f'tangram_guid_{ts}({{"errno":0,"sign":"FAKE-SIGN-GID","imgurl":"passport.baidu.com/v2/api/qrcode?sign=FAKE-SIGN-GID"}})'
    unicast = f'tangram_guid_{ts}({{"errno":1}})'
    calls = _install_capturing_session(monkeypatch, [getqrcode, unicast])

    qr = asyncio.run(baidu_qr.request_qr())
    assert qr["sign"] == "FAKE-SIGN-GID"
    assert qr["imgurl"].startswith("https://")
    assert len(qr["gid"]) == 36
    # 本地兜底二维码内容：真实 wappass 扫码 URL，不是 imgurl 本身。
    assert qr["qr_content"].startswith("https://wappass.baidu.com/wp/?qrlogin&t=")
    assert "error=0" in qr["qr_content"]
    assert "sign=FAKE-SIGN-GID" in qr["qr_content"]
    assert "cmd=login" in qr["qr_content"]
    assert "lp=pc" in qr["qr_content"]
    assert "adapter=3" in qr["qr_content"]
    assert "tpl=netdisk" in qr["qr_content"]
    assert "qrloginfrom=pc" in qr["qr_content"]
    assert "logPage=traceId%3A" in qr["qr_content"]
    assert "getqrcode" not in qr["qr_content"]
    assert baidu_qr._lookup_qr_content("FAKE-SIGN-GID") == qr["qr_content"]
    get_params = calls[0]["params"]
    assert get_params["gid"] == qr["gid"]
    assert get_params["callback"].startswith("tangram_guid_")
    assert "logPage" in get_params and get_params["tpl"] == "netdisk"
    assert calls[0]["headers"]["Referer"] == "https://pan.baidu.com/"
    # passport QR 的原有 Accept-Language 保留（不要被 pan 最小头规则误删）。
    assert calls[0]["headers"].get("Accept-Language") == "zh-CN,zh;q=0.9,en;q=0.8"
    assert baidu_qr._lookup_qr_gid("FAKE-SIGN-GID") == qr["gid"]

    result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-GID", timeout=5))
    assert result == {"status": "waiting"}
    poll_params = calls[1]["params"]
    assert poll_params["channel_id"] == "FAKE-SIGN-GID"
    assert poll_params["gid"] == qr["gid"]
    assert poll_params["_sdkFrom"] == "1"
    assert poll_params["callback"].startswith("tangram_guid_")
    assert calls[1]["headers"]["Referer"] == "https://pan.baidu.com/"


def test_poll_qr_explicit_gid_overrides_registry(monkeypatch):
    calls = _install_capturing_session(monkeypatch, ['{"errno":1}'])
    asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-EXPLICIT", gid="EXPLICIT-GID-123"))
    assert calls[0]["params"]["gid"] == "EXPLICIT-GID-123"


def test_fetch_qr_image_rejects_waf_html(monkeypatch):
    _install_capturing_session(monkeypatch, ["<html>访问验证</html>"])
    assert asyncio.run(baidu_qr.fetch_qr_image("https://passport.baidu.com/qr.png")) == b""


def test_build_qr_content_matches_wappass_qrlogin_format():
    ts = 1700000000
    log_page = "traceId:pc_loginv5_1700000000000,logPage:loginv5"
    content = baidu_qr.build_qr_content("FAKE-SIGN", timestamp=ts, log_page=log_page)
    expected = (
        "https://wappass.baidu.com/wp/?qrlogin&t=1700000000&error=0&sign=FAKE-SIGN"
        "&cmd=login&lp=pc&adapter=3&tpl=netdisk&qrloginfrom=pc&logPage="
        "traceId%3Apc_loginv5_1700000000000%2ClogPage%3Aloginv5"
    )
    assert content == expected
    assert "imgurl" not in content and "getqrcode" not in content


def _read_png_chunks(png: bytes):
    import struct

    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    chunks = {}
    while offset + 8 <= len(png):
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        tag = png[offset + 4 : offset + 8]
        data = png[offset + 8 : offset + 8 + length]
        crc = png[offset + 8 + length : offset + 12 + length]
        assert len(crc) == 4
        chunks.setdefault(tag, []).append(data)
        offset += 12 + length
    return chunks


def _png_matrix(png: bytes, box_size: int):
    import struct
    import zlib

    chunks = _read_png_chunks(png)
    width, height, bit_depth, color_type = struct.unpack(">IIBB", chunks[b"IHDR"][0][:10])
    assert bit_depth == 8 and color_type == 2
    raw = zlib.decompress(b"".join(chunks[b"IDAT"]))
    stride = 1 + width * 3
    assert len(raw) == height * stride
    assert width % box_size == 0 and height % box_size == 0
    rows = width // box_size
    cols = height // box_size
    matrix = []
    for row in range(rows):
        line = []
        for col in range(cols):
            y = row * box_size + box_size // 2
            x = col * box_size + box_size // 2
            offset = y * stride + 1 + x * 3
            pixel = raw[offset : offset + 3]
            assert raw[y * stride] == 0, "PNG 使用 filter 0"
            assert pixel in (b"\x00\x00\x00", b"\xff\xff\xff")
            line.append(pixel == b"\x00\x00\x00")
        matrix.append(line)
    return width, height, matrix


def test_build_qr_png_data_uri_is_real_png_and_matches_qrcode_matrix():
    import base64

    import qrcode

    content = (
        "https://wappass.baidu.com/wp/?qrlogin&t=1700000000&error=0&sign=FAKE-SIGN"
        "&cmd=login&lp=pc&adapter=3&tpl=netdisk&qrloginfrom=pc"
    )
    uri = baidu_qr.build_qr_png_data_uri(content, box_size=4)
    assert uri.startswith("data:image/png;base64,")
    raw = base64.b64decode(uri.split(",", 1)[1])
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    width, height, matrix = _png_matrix(raw, 4)

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=4,
        border=4,
    )
    qr.add_data(content)
    qr.make(fit=True)
    expected = [[bool(cell) for cell in row] for row in qr.get_matrix()]
    assert len(matrix) == len(expected)
    assert all(len(row) == len(expected[0]) for row in matrix)
    assert matrix == expected
    assert width == len(expected[0]) * 4 and height == len(expected) * 4


def test_fetch_qr_image_falls_back_to_local_qr_on_remote_html(monkeypatch):
    ts = "1798379269396"
    getqrcode = (
        f'tangram_guid_{ts}({{"errno":0,"sign":"FAKE-SIGN-LOCAL",'
        f'"imgurl":"passport.baidu.com/v2/api/qrcode?sign=FAKE-SIGN-LOCAL"}})'
    )
    _install_capturing_session(monkeypatch, [getqrcode])
    qr = asyncio.run(baidu_qr.request_qr())

    # 远端图片下载返回 WAF HTML：fetch_qr_image 必须用刚记住的 qr_content 本地出码。
    image_calls = _install_capturing_session(monkeypatch, ["<html>访问验证</html>"])
    raw = asyncio.run(baidu_qr.fetch_qr_image(qr["imgurl"]))
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    assert image_calls[0]["headers"]["Referer"] == "https://pan.baidu.com/"
    assert raw == baidu_qr.build_qr_png(qr["qr_content"])
    # 确实是可被 qrcode 矩阵验证的真实二维码 PNG，而不是远端 imgurl 文本。
    _width, _height, matrix = _png_matrix(raw, 8)
    import qrcode

    qr_obj = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=4,
    )
    qr_obj.add_data(qr["qr_content"])
    qr_obj.make(fit=True)
    assert matrix == [[bool(cell) for cell in row] for row in qr_obj.get_matrix()]


def test_fetch_qr_image_empty_imgurl_uses_latest_local_qr(monkeypatch):
    ts = "1798379269396"
    getqrcode = (
        f'tangram_guid_{ts}({{"errno":0,"sign":"FAKE-SIGN-NOIMG","imgurl":""}})'
    )
    _install_capturing_session(monkeypatch, [getqrcode])
    qr = asyncio.run(baidu_qr.request_qr())
    assert qr["imgurl"] == ""
    raw = asyncio.run(baidu_qr.fetch_qr_image(""))
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    assert raw == baidu_qr.build_qr_png(qr["qr_content"])


def test_collect_urllib_cookies_prefers_pan_domain():
    cookies = [
        SimpleNamespace(name="STOKEN", value="FAKE-PASSPORT", domain=".baidu.com", is_expired=lambda: False),
        SimpleNamespace(name="STOKEN", value="FAKE-PAN", domain=".pan.baidu.com", is_expired=lambda: False),
        SimpleNamespace(name="BDUSS", value="FAKE-BDUSS", domain=".baidu.com", is_expired=lambda: False),
        SimpleNamespace(name="BDUSS", value="FAKE-EXPIRED", domain=".pan.baidu.com", is_expired=lambda: True),
    ]
    picked = baidu_qr._collect_urllib_cookies(cookies, preferred_host="pan.baidu.com")
    assert picked["STOKEN"] == "FAKE-PAN"
    assert picked["BDUSS"] == "FAKE-BDUSS", "过期 Cookie 不应覆盖有效值"


def test_collect_urllib_cookies_prefers_pan_even_when_target_is_passport():
    """auth hop 最终 URL 仍可能是 passport；同名 STOKEN 仍必须取 pan 域。"""
    cookies = [
        SimpleNamespace(name="STOKEN", value="FAKE-PASSPORT", domain=".passport.baidu.com", is_expired=lambda: False),
        SimpleNamespace(name="STOKEN", value="FAKE-PAN", domain=".pan.baidu.com", is_expired=lambda: False),
    ]
    picked = baidu_qr._collect_urllib_cookies(cookies, preferred_host="passport.baidu.com")
    assert picked["STOKEN"] == "FAKE-PAN"


def test_safe_detail_redacts_quoted_json_tokens():
    text = '{"errInfo":{"msg":"bad"},"data":{"session":{"bduss":"FAKE-SECRET-BDUSS","stoken":"FAKE-SECRET-STOKEN"}}}'
    safe = baidu_qr._safe_detail(text, 500)
    assert "FAKE-SECRET-BDUSS" not in safe
    assert "FAKE-SECRET-STOKEN" not in safe
    assert "<redacted>" in safe


def test_verify_pan_login_urllib_fallback_keeps_http_400_errno(monkeypatch):
    """aiohttp 不可用走 urllib 时，400+JSON errno=-6 仍应归为登录失效，而非网络错误。"""
    import io
    import urllib.error

    class _BrokenSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            raise OSError("aiohttp tls unavailable")

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _BrokenSession)
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)

    def _fake_urllib(url, params=None, *, timeout=15.0, cookies=None, headers=None):
        raise urllib.error.HTTPError(
            url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"errno":-6,"errmsg":"Invalid Bduss"}'),
        )

    monkeypatch.setattr(baidu_qr, "_urllib_get_text", _fake_urllib)

    result = asyncio.run(baidu_qr.verify_pan_login("BDUSS=FAKE-BDUSS; STOKEN=FAKE-PAN"))

    assert result["ok"] is False
    assert result["stage"] == "login_invalid"
    assert "errno=-6" in result["message"]
