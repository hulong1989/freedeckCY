"""天翼原生扫码 RPC wrappers（main.py）离线单测。

只验证插件入口新增的 wrapper：不启动 Decky / 本地 HTTP 服务，也不改
login_flow.py / qr_login.py / 各 provider 客户端。覆盖：

1. login_flow 原始 stage（running/completed/failed/stopped/idle）→ QrLoginPanel
   的 stage（waiting/scanned/success/expired/failed/idle）归一；
2. start wrapper 在 stage=running 时把二维码转成 base64 data URL（不依赖本地端口），
   图片获取失败不阻断会话；
3. poll/stop/image/health wrapper 的参数（session_id）与统一 {status,data} 外壳；
4. 二维码 data URL 仅接受位图 MIME，拒绝把非图片内容塞进 ``<img>``。
"""

from __future__ import annotations

import asyncio
import base64

import main
import pytest

PNG_BODY = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
JPEG_BODY = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body"
GIF_BODY = b"GIF89a" + b"fake-gif-body"
WEBP_BODY = b"RIFF\x00\x00\x00\x00WEBP" + b"fake-webp-body"


def _waiting(**extra):
    payload = {
        "session_id": "sess-1",
        "stage": "running",
        "message": "请使用天翼云盘 App 扫码登录",
        "reason": "waiting_scan",
        "next_action": "scan_qr",
        "user_account": "",
        "image_url": "/api/tianyi/login/qr/image?session_id=sess-1",
        "expires_at": 1797000300,
        "updated_at": 1797000000,
        "diagnostics": {"source": "qr_api"},
    }
    payload.update(extra)
    return payload


class _FakeService:
    """只实现新 wrapper 会调用的 login_flow 方法。"""

    def __init__(self):
        self.start_result = _waiting()
        self.poll_result = _waiting()
        self.state_result = _waiting()
        self.stop_result = _waiting(stage="stopped", reason="qr_stopped", image_url="", expires_at=0)
        self.image = (PNG_BODY, "image/png")
        self.image_error = None
        self.health = (True, "TianyiAlice", "登录态有效")
        self.health_error = None
        self.start_error = None
        self.poll_error = None
        self.calls = []

    async def start_qr_login(self):
        self.calls.append(("start_qr_login",))
        if self.start_error:
            raise self.start_error
        return dict(self.start_result)

    async def poll_qr_login(self, session_id=""):
        self.calls.append(("poll_qr_login", session_id))
        if self.poll_error:
            raise self.poll_error
        return dict(self.poll_result)

    async def get_qr_login_state(self):
        self.calls.append(("get_qr_login_state",))
        return dict(self.state_result)

    async def stop_qr_login(self, session_id=""):
        self.calls.append(("stop_qr_login", session_id))
        return dict(self.stop_result)

    async def get_qr_login_image(self, session_id=""):
        self.calls.append(("get_qr_login_image", session_id))
        if self.image_error:
            raise self.image_error
        return self.image

    async def check_login_state(self):
        self.calls.append(("check_login_state",))
        if self.health_error:
            raise self.health_error
        return self.health


def _plugin(service: _FakeService) -> main.Plugin:
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


# ---------------------------------------------------------------------------
# 1) stage 归一
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected_stage", "expected_account"),
    [
        ({"stage": "running", "reason": "waiting_scan"}, "waiting", ""),
        ({"stage": "running", "reason": "polling"}, "waiting", ""),
        ({"stage": "running", "reason": "poll_exception"}, "waiting", ""),
        ({"stage": "running", "reason": "await_confirm"}, "scanned", ""),
        ({"stage": "completed", "user_account": "Alice"}, "success", "Alice"),
        ({"stage": "failed", "reason": "qr_expired"}, "expired", ""),
        ({"stage": "failed", "reason": "qr_start_failed"}, "failed", ""),
        ({"stage": "failed", "reason": "qr_start_timeout"}, "failed", ""),
        ({"stage": "failed", "reason": "qr_cookie_verify_failed"}, "failed", ""),
        ({"stage": "failed", "reason": "qr_verify_transient"}, "failed", ""),
        ({"stage": "failed", "reason": "need_extra_verify"}, "failed", ""),
        ({"stage": "stopped", "reason": "qr_stopped"}, "idle", ""),
        ({"stage": "idle"}, "idle", ""),
        ({"stage": "waiting", "reason": "waiting_scan"}, "waiting", ""),
        ({"stage": "scanned", "reason": "await_confirm"}, "scanned", ""),
        ({"stage": "success", "account": "Bob"}, "success", "Bob"),
        ({"stage": "expired", "reason": "qr_expired"}, "expired", ""),
        ({"stage": "denied"}, "denied", ""),
    ],
)
def test_normalize_tianyi_qr_payload_maps_login_flow_stages(raw, expected_stage, expected_account) -> None:
    normalized = main._normalize_tianyi_qr_payload(raw)
    assert normalized["stage"] == expected_stage
    assert normalized["backend_stage"] == raw["stage"]
    if expected_account:
        assert normalized["account"] == expected_account


def test_normalize_tianyi_qr_payload_sanitizes_input() -> None:
    assert main._normalize_tianyi_qr_payload(None)["stage"] == "idle"
    assert main._normalize_tianyi_qr_payload("bad")["stage"] == "idle"
    already_scanned = main._normalize_tianyi_qr_payload(
        {"stage": "waiting", "reason": "await_confirm", "message": "已扫码"}
    )
    assert already_scanned["stage"] == "scanned"
    existing_account = main._normalize_tianyi_qr_payload({"account": "A", "user_account": "B"})
    assert existing_account["account"] == "A"


# ---------------------------------------------------------------------------
# 2) 二维码 data URL
# ---------------------------------------------------------------------------


def _decode_data_url(data_url: str) -> tuple[str, bytes]:
    prefix, encoded = data_url.split(",", 1)
    assert prefix.startswith("data:")
    assert prefix.endswith(";base64")
    return prefix[len("data:") : -len(";base64")], base64.b64decode(encoded)


@pytest.mark.parametrize(
    ("body", "declared", "expected_mime"),
    [
        (PNG_BODY, "image/jpeg", "image/png"),
        (JPEG_BODY, "", "image/jpeg"),
        (GIF_BODY, "application/octet-stream", "image/gif"),
        (WEBP_BODY, "", "image/webp"),
        (b"not-an-image", "image/png", "image/png"),
    ],
)
def test_tianyi_qr_data_url_sniffs_bitmap_mime(body, declared, expected_mime) -> None:
    data_url = main._tianyi_qr_data_url(body, declared)
    mime, decoded = _decode_data_url(data_url)
    assert mime == expected_mime
    assert decoded == body


def test_tianyi_qr_data_url_rejects_empty_and_non_image() -> None:
    assert main._tianyi_qr_data_url(b"", "image/png") == ""
    assert main._tianyi_qr_data_url(b"<svg onload=alert(1)>", "image/svg+xml") == ""
    assert main._tianyi_qr_data_url(b"<html>", "text/html") == ""
    assert main._tianyi_qr_data_url(b"<html>", "") == ""


# ---------------------------------------------------------------------------
# 3) start wrapper
# ---------------------------------------------------------------------------


def test_start_tianyi_qr_login_normalizes_and_embeds_base64() -> None:
    service = _FakeService()
    plugin = _plugin(service)
    result = asyncio.run(plugin.start_tianyi_qr_login())

    assert result["status"] == "success"
    data = result["data"]
    assert data["stage"] == "waiting"
    assert data["backend_stage"] == "running"
    assert data["reason"] == "waiting_scan"
    assert data["session_id"] == "sess-1"
    assert data["image_url"].startswith("/api/tianyi/login/qr/image?session_id=")
    assert data["expires_at"] == 1797000300
    mime, decoded = _decode_data_url(data["qr_data_url"])
    assert mime == "image/png"
    assert decoded == PNG_BODY
    assert service.calls == [("start_qr_login",), ("get_qr_login_image", "sess-1")]


def test_start_tianyi_qr_login_returns_completed_as_success_without_image_fetch() -> None:
    service = _FakeService()
    service.start_result = _waiting(stage="completed", reason="", message="检测到有效登录态：Alice", user_account="Alice", session_id="", image_url="")
    plugin = _plugin(service)
    result = asyncio.run(plugin.start_tianyi_qr_login())
    data = result["data"]
    assert data["stage"] == "success"
    assert data["backend_stage"] == "completed"
    assert data["account"] == "Alice"
    assert "qr_data_url" not in data
    assert service.calls == [("start_qr_login",)]


def test_start_tianyi_qr_login_keeps_session_when_image_fetch_fails() -> None:
    service = _FakeService()
    service.image_error = RuntimeError("image host timeout")
    plugin = _plugin(service)
    result = asyncio.run(plugin.start_tianyi_qr_login())
    assert result["status"] == "success"
    data = result["data"]
    assert data["stage"] == "waiting"
    assert data["session_id"] == "sess-1"
    assert "qr_data_url" not in data
    assert data["image_error"] == "image host timeout"


def test_start_tianyi_qr_login_normalizes_failed_stage_and_errors() -> None:
    service = _FakeService()
    service.start_result = _waiting(
        stage="failed", reason="ssl_verify_failed", message="二维码会话启动失败：证书错误", session_id="", image_url=""
    )
    plugin = _plugin(service)
    result = asyncio.run(plugin.start_tianyi_qr_login())
    assert result["status"] == "success"
    assert result["data"]["stage"] == "failed"
    assert result["data"]["backend_stage"] == "failed"
    assert "证书错误" in result["message"]

    service.start_result = _waiting(
        stage="failed",
        reason="qr_start_timeout",
        message="二维码会话启动超时，请重试",
        session_id="",
        image_url="",
        expires_at=0,
    )
    timeout_result = asyncio.run(plugin.start_tianyi_qr_login())
    assert timeout_result["status"] == "success"
    assert timeout_result["data"]["stage"] == "failed"
    assert timeout_result["data"]["backend_stage"] == "failed"
    assert timeout_result["data"]["reason"] == "qr_start_timeout"
    assert timeout_result["message"] == "二维码会话启动超时，请重试"
    assert "qr_data_url" not in timeout_result["data"]

    service.start_error = RuntimeError("start exploded")
    result2 = asyncio.run(plugin.start_tianyi_qr_login())
    assert result2["status"] == "error"
    assert result2["message"] == "start exploded"
    assert result2["data"] == {}


# ---------------------------------------------------------------------------
# 4) poll / stop / state wrappers
# ---------------------------------------------------------------------------


def test_poll_tianyi_qr_login_maps_stages_and_forwards_session_id() -> None:
    service = _FakeService()
    plugin = _plugin(service)

    service.poll_result = _waiting(reason="await_confirm", message="已扫码，请在手机上确认登录")
    scanned = asyncio.run(plugin.poll_tianyi_qr_login({"session_id": "sess-1"}))
    assert scanned["status"] == "success"
    assert scanned["data"]["stage"] == "scanned"
    assert scanned["data"]["backend_stage"] == "running"
    assert scanned["data"]["message"] == "已扫码，请在手机上确认登录"
    assert service.calls[-1] == ("poll_qr_login", "sess-1")

    service.poll_result = _waiting(stage="completed", reason="", user_account="TianyiAlice", message="登录成功：TianyiAlice")
    done = asyncio.run(plugin.poll_tianyi_qr_login(None, "sess-2"))
    assert done["data"]["stage"] == "success"
    assert done["data"]["account"] == "TianyiAlice"
    assert done["data"]["backend_stage"] == "completed"
    assert service.calls[-1] == ("poll_qr_login", "sess-2")

    service.poll_result = _waiting(stage="failed", reason="qr_expired", message="二维码已过期，请刷新后重试")
    expired = asyncio.run(plugin.poll_tianyi_qr_login())
    assert expired["data"]["stage"] == "expired"
    assert expired["data"]["message"] == "二维码已过期，请刷新后重试"

    service.poll_error = RuntimeError("poll exploded")
    failed = asyncio.run(plugin.poll_tianyi_qr_login())
    assert failed["status"] == "error"
    assert failed["message"] == "poll exploded"


def test_stop_and_get_state_wrappers() -> None:
    service = _FakeService()
    plugin = _plugin(service)

    stopped = asyncio.run(plugin.stop_tianyi_qr_login({"session_id": "sess-1"}))
    assert stopped["status"] == "success"
    assert stopped["data"]["stage"] == "idle"
    assert stopped["data"]["backend_stage"] == "stopped"
    assert service.calls[-1] == ("stop_qr_login", "sess-1")

    state = asyncio.run(plugin.get_tianyi_qr_login_state())
    assert state["status"] == "success"
    assert state["data"]["stage"] == "waiting"
    assert state["data"]["backend_stage"] == "running"
    assert service.calls[-1] == ("get_qr_login_state",)


# ---------------------------------------------------------------------------
# 5) image / health wrappers
# ---------------------------------------------------------------------------


def test_get_tianyi_qr_login_image_returns_data_url() -> None:
    service = _FakeService()
    plugin = _plugin(service)
    result = asyncio.run(plugin.get_tianyi_qr_login_image({"session_id": "sess-1"}))
    assert result["status"] == "success"
    data = result["data"]
    assert data["content_type"] == "image/png"
    assert data["size"] == len(PNG_BODY)
    mime, decoded = _decode_data_url(data["data_url"])
    assert mime == "image/png" and decoded == PNG_BODY
    assert service.calls[-1] == ("get_qr_login_image", "sess-1")


def test_get_tianyi_qr_login_image_rejects_bad_mime_and_errors() -> None:
    service = _FakeService()
    service.image = (b"<html>not an image</html>", "text/html")
    plugin = _plugin(service)
    result = asyncio.run(plugin.get_tianyi_qr_login_image())
    assert result["status"] == "error"
    assert "二维码图片格式不支持或内容为空" in result["message"]
    assert result["data"] == {}

    service.image = (PNG_BODY, "image/png")
    service.image_error = RuntimeError("session missing")
    result2 = asyncio.run(plugin.get_tianyi_qr_login_image({"session_id": "old"}))
    assert result2["status"] == "error"
    assert result2["message"] == "session missing"


def test_check_tianyi_login_health_wrapper() -> None:
    service = _FakeService()
    plugin = _plugin(service)
    ok = asyncio.run(plugin.check_tianyi_login_health({}))
    assert ok["status"] == "success"
    assert ok["data"] == {
        "ok": True,
        "logged_in": True,
        "user_account": "TianyiAlice",
        "message": "登录态有效",
    }
    assert ok["message"] == "登录态有效"

    service.health = (False, "", "登录态已失效，请重新登录")
    invalid = asyncio.run(plugin.check_tianyi_login_health())
    assert invalid["status"] == "success"
    assert invalid["data"]["ok"] is False
    assert invalid["data"]["logged_in"] is False
    assert "登录态已失效" in invalid["message"]

    # 瞬态校验失败：后端保留本地登录并返回 logged_in=True + 提示；wrapper 不得把它当未登录。
    service.health = (True, "TianyiAlice", "登录态校验暂不可用（已保留本地登录）：TimeoutError")
    transient = asyncio.run(plugin.check_tianyi_login_health())
    assert transient["status"] == "success"
    assert transient["data"]["ok"] is True
    assert transient["data"]["logged_in"] is True
    assert transient["data"]["user_account"] == "TianyiAlice"
    assert "登录态校验暂不可用" in transient["message"]

    service.health_error = RuntimeError("network down")
    errored = asyncio.run(plugin.check_tianyi_login_health())
    assert errored["status"] == "error"
    assert errored["message"] == "network down"


def test_tianyi_qr_rpc_methods_exist_on_plugin() -> None:
    for name in (
        "start_tianyi_qr_login",
        "poll_tianyi_qr_login",
        "get_tianyi_qr_login_state",
        "stop_tianyi_qr_login",
        "get_tianyi_qr_login_image",
        "check_tianyi_login_health",
    ):
        assert callable(getattr(main.Plugin, name, None)), f"main.Plugin 缺少 RPC: {name}"
