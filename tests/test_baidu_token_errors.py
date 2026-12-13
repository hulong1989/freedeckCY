"""百度 bdstoken 错误提示与 HTML 兜底。"""

from baidu_client import _baidu_token_error_hint, _extract_bdstoken_from_html


def test_errno_hints_are_actionable():
    assert "重新扫码" in _baidu_token_error_hint(-6)
    assert "重新扫码" in _baidu_token_error_hint(-9)
    assert "安全验证" in _baidu_token_error_hint(-20)
    assert "errno=12345" in _baidu_token_error_hint(12345)


def test_extract_bdstoken_from_html_json():
    assert _extract_bdstoken_from_html('{"bdstoken":"abc123"}') == "abc123"
    assert _extract_bdstoken_from_html("var x = {'bdstoken':'xyz789'}") == "xyz789"


def test_extract_bdstoken_missing_returns_empty():
    assert _extract_bdstoken_from_html("<html>login</html>") == ""
