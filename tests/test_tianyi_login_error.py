"""天翼直链 400 登录失效文案识别。"""

import tianyi_client


def test_login_rejected_error_recognizes_status_400_body():
    assert tianyi_client.is_login_rejected_error("the response status is not successful.status=400")
    assert tianyi_client.is_login_rejected_error("request failed: response status is not successful.status=400")


def test_login_rejected_error_ignores_normal_text():
    assert not tianyi_client.is_login_rejected_error("")
    assert not tianyi_client.is_login_rejected_error("HTTP 500")
    assert not tianyi_client.is_login_rejected_error("the response status is successful")
