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
def _clean_qr_runtime_state():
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
    captured = {"login_params": [], "login_cookies": dict(login_cookies or {}), "pan_cookies": dict(pan_cookies or {})}

    class _Session:
        def __init__(self, *args, **kwargs):
            self._jar = kwargs.get("cookie_jar")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, params=None, headers=None):
            captured["login_params"].append(dict(params or {}))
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
    _stub_auth_hop(monkeypatch, {})
    seen = _install_verify(monkeypatch, user="", cookie="")

    result = asyncio.run(baidu_qr.complete_login("FAKE-V", cookies={"BAIDUID": "FAKE-QR"}))

    cookie = result["cookie"]
    assert "STOKEN=FAKE-PAN-STOKEN" in cookie
    assert "STOKEN=FAKE-PP-STOKEN" not in cookie
    assert "PTOKEN=FAKE-PTOKEN" in cookie
    assert result["verified"] is True
    # stokenList 的 netdisk# 候选必须交给 verify 逐个验活，且优先于 session.stoken。
    assert seen and seen[0]["candidates"][0] == "FAKE-PAN-STOKEN"
    assert "FAKE-PP-STOKEN" in seen[0]["candidates"]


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
    _install_verify(monkeypatch)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert result["BDUSS"] == "FAKE-BFESS-BDUSS"
    cookie = result["cookie"]
    assert "BDUSS=FAKE-BFESS-BDUSS" in cookie
    assert "BDUSS_BFESS=FAKE-BFESS-BDUSS" in cookie
    assert "STOKEN=FAKE-PAN-STOKEN" in cookie


def test_complete_login_tries_netdisk_candidate_before_auth_hop_cookie(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-NETDISK-STOKEN"])
    _install_login_session(
        monkeypatch,
        body,
        login_cookies={"BDUSS": "FAKE-BDUSS", "STOKEN": "FAKE-PP-STOKEN"},
    )
    auth_calls = _stub_auth_hop(monkeypatch, {"STOKEN": "FAKE-AUTH-PAN", "PTOKEN": "FAKE-AUTH-PTOKEN"})
    seen = _install_verify(monkeypatch)

    result = asyncio.run(baidu_qr.complete_login("FAKE-V"))

    assert auth_calls and auth_calls[0]["cookies"].get("BDUSS") == "FAKE-BDUSS"
    assert "STOKEN" not in auth_calls[0]["cookies"], "passport STOKEN 不应喂给 auth hop"
    # 复审 P1-3：明确的 netdisk# 候选必须排第一；auth hop 的 pan STOKEN 紧随其后
    # （若 netdisk# 验不过，verify 会切到 auth 候选）。
    assert result["cookie"].startswith("BDUSS=FAKE-BDUSS; STOKEN=FAKE-NETDISK-STOKEN;")
    assert seen[0]["candidates"][0] == "FAKE-NETDISK-STOKEN"
    assert seen[0]["candidates"][1] == "FAKE-AUTH-PAN"
    assert "FAKE-PP-STOKEN" in seen[0]["candidates"]
    assert "PTOKEN=FAKE-AUTH-PTOKEN" in result["cookie"]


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


# ---------------------------------------------------------------------------
# 2) complete_login 验活 / 更新 Cookie
# ---------------------------------------------------------------------------


def test_complete_login_raises_and_does_not_return_cookie_when_verify_fails(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-PAN-STOKEN"])
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
    _install_verify(monkeypatch, ok=False, stage="risk_control", message="百度网盘要求安全验证（风控），请稍后重试")

    with pytest.raises(baidu_qr.BaiduQrError) as exc_info:
        asyncio.run(baidu_qr.complete_login("FAKE-V"))
    assert "安全验证" in str(exc_info.value)


def test_complete_login_returns_verified_user_and_renewed_cookie(monkeypatch):
    body = _login_body(stoken_list=["netdisk#FAKE-OLD-STOKEN"], display="old-display")
    _install_login_session(monkeypatch, body, login_cookies={"BDUSS": "FAKE-BDUSS"})
    _stub_auth_hop(monkeypatch, {})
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
# 4) unicast 解析与轮询临时错误
# ---------------------------------------------------------------------------


def test_parse_poll_handles_jsonp_unknown_status_and_invalid_json():
    jsonp = 'tangram_guid_1({"errno":0,"channel_v":"{\\"status\\":0,\\"v\\":\\"FAKE-V\\"}"})'
    assert parse_qr_poll_payload(jsonp) == {"status": "confirmed", "v": "FAKE-V"}
    assert parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"status\\":-1}"}')["status"] == "expired"
    unknown = parse_qr_poll_payload('{"errno":0,"channel_v":"{\\"status\\":2}"}')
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
            calls.append({"url": url, "params": dict(params or {})})
            body = responses[min(index["i"], len(responses) - 1)]
            index["i"] += 1
            return _Resp(200, body)

    monkeypatch.setattr(baidu_qr.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(baidu_qr.aiohttp, "CookieJar", lambda *a, **k: _Jar())
    monkeypatch.setattr(baidu_qr.aiohttp, "TCPConnector", lambda *a, **k: None)
    return calls


def test_request_qr_jsonp_remembers_gid_and_poll_reuses_it(monkeypatch):
    ts = "1798379269396"
    getqrcode = f'tangram_guid_{ts}({{"errno":0,"sign":"FAKE-SIGN-GID","imgurl":"passport.baidu.com/v2/api/qrcode?sign=FAKE-SIGN-GID"}})'
    unicast = f'tangram_guid_{ts}({{"errno":1}})'
    calls = _install_capturing_session(monkeypatch, [getqrcode, unicast])

    qr = asyncio.run(baidu_qr.request_qr())
    assert qr["sign"] == "FAKE-SIGN-GID"
    assert qr["imgurl"].startswith("https://")
    assert len(qr["gid"]) == 36
    get_params = calls[0]["params"]
    assert get_params["gid"] == qr["gid"]
    assert get_params["callback"].startswith("tangram_guid_")
    assert "logPage" in get_params and get_params["tpl"] == "netdisk"
    assert baidu_qr._lookup_qr_gid("FAKE-SIGN-GID") == qr["gid"]

    result = asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-GID", timeout=5))
    assert result == {"status": "waiting"}
    poll_params = calls[1]["params"]
    assert poll_params["channel_id"] == "FAKE-SIGN-GID"
    assert poll_params["gid"] == qr["gid"]
    assert poll_params["_sdkFrom"] == "1"
    assert poll_params["callback"].startswith("tangram_guid_")


def test_poll_qr_explicit_gid_overrides_registry(monkeypatch):
    calls = _install_capturing_session(monkeypatch, ['{"errno":1}'])
    asyncio.run(baidu_qr.poll_qr("FAKE-SIGN-EXPLICIT", gid="EXPLICIT-GID-123"))
    assert calls[0]["params"]["gid"] == "EXPLICIT-GID-123"


def test_fetch_qr_image_rejects_waf_html(monkeypatch):
    _install_capturing_session(monkeypatch, ["<html>访问验证</html>"])
    assert asyncio.run(baidu_qr.fetch_qr_image("https://passport.baidu.com/qr.png")) == b""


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
