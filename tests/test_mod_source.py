"""Mod 来源 URL 解析核心（mod_source）测试。

覆盖：
- ``parse_source_url``：Thunderstore 社区页 / 旧版包页 / 版本页 / 下载页、无版本
  按 latest 推导 + warning、显式 latest、``.zip`` 直链（query 保留 / fragment
  丢弃 / Unicode / 文件名清洗）、13 键齐全与 JSON-safe、确定性；
- 安全拒绝：http 及其它协议、userinfo、非 443 端口、localhost / 保留域名 /
  私有 IP 字面量（IPv4 短写、八进制、十六进制、IPv4-mapped IPv6、100.64/10）、
  超长、空白 / 控制字符、反斜杠、点段、编码路径分隔符、伪造 Thunderstore 路径、
  非法组件、非法主机名；
- ``allow_direct`` / ``allow_hosts`` 语义（字符串 / 集合 / 映射、子域、空集合、
  非法类型）、``is_allowed_url``、``source_key`` 稳定去重、URL 构造辅助函数、
  ``sanitize_filename``；
- 不联网 / 不做 DNS：把 socket 相关调用替换成抛异常后仍能解析。

全部为纯字符串测试，不联网、不下载、不写盘。
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

import mod_source as ms

# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------

RESULT_KEYS = {
    "ok",
    "kind",
    "normalized",
    "download_url",
    "page_url",
    "host",
    "filename",
    "namespace",
    "name",
    "version",
    "community",
    "warnings",
    "error",
}

EMPTY_STRING_FIELDS = (
    "normalized",
    "download_url",
    "page_url",
    "host",
    "filename",
    "namespace",
    "name",
    "version",
    "community",
)

THUNDERSTORE_PAGE = "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/"
THUNDERSTORE_PAGE_VERSIONED = (
    "https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/versions/5.4.2100/"
)
THUNDERSTORE_LEGACY_PAGE = "https://thunderstore.io/package/BepInEx/BepInExPack/"
THUNDERSTORE_DOWNLOAD = "https://thunderstore.io/package/download/BepInEx/BepInExPack/5.4.2100/"
THUNDERSTORE_DOWNLOAD_LATEST = "https://thunderstore.io/package/download/BepInEx/BepInExPack/latest/"
DIRECT_URL = "https://cdn.example.com/mods/MyMod.zip"


def assert_json_safe(value) -> None:
    """确保返回值可无损 JSON 序列化，且不含 bytes/Path/set/tuple。"""
    json.dumps(value, ensure_ascii=False)
    stack = [value]
    while stack:
        item = stack.pop()
        assert not isinstance(item, (bytes, bytearray, Path, set, tuple, frozenset))
        if isinstance(item, dict):
            for key, child in item.items():
                assert isinstance(key, str), f"非字符串 key: {key!r}"
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def parse_ok(url, **kwargs):
    """解析并断言成功，返回结果。"""
    result = ms.parse_source_url(url, **kwargs)
    assert isinstance(result, dict)
    assert set(result) == RESULT_KEYS
    assert result["ok"] is True, result.get("error")
    assert result["kind"] in (ms.KIND_THUNDERSTORE, ms.KIND_DIRECT)
    assert result["error"] == ""
    assert isinstance(result["warnings"], list)
    return result


def assert_invalid(result, *fragments) -> None:
    """断言失败结果的统一形态与错误文案片段。"""
    assert isinstance(result, dict)
    assert set(result) == RESULT_KEYS
    assert result["ok"] is False
    assert result["kind"] == ms.KIND_INVALID
    for key in EMPTY_STRING_FIELDS:
        assert result[key] == "", f"{key} 应为空: {result[key]!r}"
    assert result["warnings"] == []
    assert isinstance(result["error"], str) and result["error"]
    for fragment in fragments:
        assert fragment in result["error"], f"error {result['error']!r} 应包含 {fragment!r}"


def url_with_total_length(total: int) -> str:
    """构造恰好 total 字符、以 .zip 结尾的合法直链。"""
    prefix = "https://example.com/"
    stem = total - len(prefix) - len(".zip")
    assert stem > 0
    return prefix + "a" * stem + ".zip"


# ---------------------------------------------------------------------------
# 返回结构 / JSON-safe / 确定性 / 离线
# ---------------------------------------------------------------------------


class TestResultContract:
    def test_result_keys_always_complete(self):
        for url in (
            THUNDERSTORE_PAGE,
            THUNDERSTORE_PAGE_VERSIONED,
            THUNDERSTORE_DOWNLOAD,
            DIRECT_URL,
            "http://example.com/a.zip",
            "",
            None,
        ):
            result = ms.parse_source_url(url)
            assert set(result) == RESULT_KEYS, url
            assert isinstance(result["ok"], bool)
            assert isinstance(result["kind"], str)
            assert isinstance(result["warnings"], list)
            assert isinstance(result["error"], str)
            for key in EMPTY_STRING_FIELDS:
                assert isinstance(result[key], str)

    def test_success_results_are_json_safe(self):
        for url in (
            THUNDERSTORE_PAGE,
            THUNDERSTORE_PAGE_VERSIONED,
            THUNDERSTORE_LEGACY_PAGE,
            THUNDERSTORE_DOWNLOAD,
            THUNDERSTORE_DOWNLOAD_LATEST,
            DIRECT_URL,
            "https://cdn.example.com/%E6%A8%A1%E7%BB%84.zip?token=a%20b",
        ):
            assert_json_safe(ms.parse_source_url(url))

    def test_invalid_results_are_json_safe(self):
        for url in (
            "http://example.com/a.zip",
            "https://localhost/a.zip",
            "https://127.0.0.1/a.zip",
            "javascript:alert(1)",
            "https://example.com/a.7z",
            None,
        ):
            assert_json_safe(ms.parse_source_url(url))

    @pytest.mark.parametrize(
        "value",
        [None, 123, 1.5, True, False, b"https://cdn.example.com/a.zip", [], {}, object()],
    )
    def test_non_string_input_is_invalid_not_exception(self, value):
        assert_invalid(ms.parse_source_url(value), "字符串")

    def test_results_are_deterministic(self):
        for url in (THUNDERSTORE_PAGE, DIRECT_URL, "http://example.com/a.zip"):
            first = ms.parse_source_url(url)
            second = ms.parse_source_url(url)
            assert first == second

    def test_warnings_lists_are_not_shared_between_calls(self):
        first = ms.parse_source_url(THUNDERSTORE_PAGE)
        second = ms.parse_source_url(THUNDERSTORE_PAGE)
        first["warnings"].append("mutation")
        assert second["warnings"] != first["warnings"]

    def test_parsing_never_uses_network(self, monkeypatch):
        def boom(*args, **kwargs):
            raise AssertionError("mod_source 解析过程不应联网 / 做 DNS 解析")

        monkeypatch.setattr(socket, "socket", boom)
        monkeypatch.setattr(socket, "create_connection", boom)
        monkeypatch.setattr(socket, "getaddrinfo", boom)
        for url in (
            THUNDERSTORE_PAGE,
            THUNDERSTORE_PAGE_VERSIONED,
            THUNDERSTORE_DOWNLOAD,
            DIRECT_URL,
            "https://github.com/a/b/releases/download/v1/mod.zip",
            "http://example.com/a.zip",
            "https://localhost/a.zip",
        ):
            assert set(ms.parse_source_url(url)) == RESULT_KEYS
            ms.is_allowed_url(url)
            ms.source_key(url)
        assert ms.thunderstore_page_url("ns", "name") == "https://thunderstore.io/package/ns/name/"
        assert ms.download_url_from_thunderstore("ns", "name", "1.0.0").startswith("https://")
        assert ms.sanitize_filename("a.zip") == "a.zip"

    def test_fuzzish_inputs_never_raise(self):
        inputs = [
            "",
            " ",
            "\t",
            "https://",
            "http://",
            "https:///",
            "https://?x",
            "https://#f",
            "ftp://cdn.example.com/a.zip",
            "ws://cdn.example.com/a.zip",
            "mailto:a@b.c",
            "ssh://cdn.example.com/a.zip",
            "https://[",
            "https://]",
            "https://[::1",
            "https://a:99999999/x.zip",
            "https://a b/x.zip",
            "https://例子.测试/模组.zip",
            "https://😀.example/😀.zip",
            "https://cdn.example.com/a.zip?%00",
            "https://cdn.example.com/a%00.zip",
            "https://thunderstore.io/c/r2/p/ns/name/",
            "https://thunderstore.io/package/download/ns/name/1.0.0/",
            "//cdn.example.com/a.zip",
            "https:cdn.example.com/a.zip",
            "https://cdn.example.com/a.zip/",
            "https://cdn.example.com/a.zip#frag?not-query",
            "https://user:pass@cdn.example.com/a.zip",
            "https://cdn.example.com:8443/a.zip",
            "https://cdn.example.com/..%2fescape.zip",
            "https://cdn.example.com/" + "a" * 5000 + ".zip",
            "javascript:alert(1)",
            "data:text/plain,hi",
            "file:///etc/passwd",
            "\x00",
            "https://cdn.example.com/a\x00b.zip",
        ]
        for value in inputs:
            result = ms.parse_source_url(value)
            assert set(result) == RESULT_KEYS, value
            assert_json_safe(result)


# ---------------------------------------------------------------------------
# Thunderstore 有效链接
# ---------------------------------------------------------------------------


class TestThunderstorePage:
    def test_community_page_defaults_to_latest(self):
        result = parse_ok(THUNDERSTORE_PAGE)
        assert result["kind"] == ms.KIND_THUNDERSTORE
        assert result["host"] == "thunderstore.io"
        assert result["namespace"] == "BepInEx"
        assert result["name"] == "BepInExPack"
        assert result["version"] == "latest"
        assert result["community"] == "riskofrain2"
        assert result["normalized"] == THUNDERSTORE_PAGE
        assert result["page_url"] == THUNDERSTORE_PAGE
        assert result["download_url"] == (
            "https://thunderstore.io/package/download/BepInEx/BepInExPack/latest/"
        )
        assert result["filename"] == "BepInEx-BepInExPack-latest.zip"
        assert len(result["warnings"]) == 1
        assert "latest" in result["warnings"][0]

    def test_community_page_with_version(self):
        result = parse_ok(THUNDERSTORE_PAGE_VERSIONED)
        assert result["version"] == "5.4.2100"
        assert result["community"] == "riskofrain2"
        assert result["normalized"] == THUNDERSTORE_PAGE_VERSIONED
        assert result["page_url"] == THUNDERSTORE_PAGE_VERSIONED
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD
        assert result["filename"] == "BepInEx-BepInExPack-5.4.2100.zip"
        assert result["warnings"] == []

    def test_legacy_page_defaults_to_latest(self):
        result = parse_ok(THUNDERSTORE_LEGACY_PAGE)
        assert result["community"] == ""
        assert result["version"] == "latest"
        assert result["normalized"] == THUNDERSTORE_LEGACY_PAGE
        assert result["page_url"] == THUNDERSTORE_LEGACY_PAGE
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD_LATEST
        assert len(result["warnings"]) == 1

    def test_legacy_page_with_version(self):
        url = "https://thunderstore.io/package/BepInEx/BepInExPack/versions/5.4.2100/"
        result = parse_ok(url)
        assert result["version"] == "5.4.2100"
        assert result["community"] == ""
        assert result["normalized"] == url
        assert result["page_url"] == url
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD
        assert result["warnings"] == []

    def test_page_without_trailing_slash(self):
        result = parse_ok("https://thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack")
        assert result["normalized"] == THUNDERSTORE_PAGE
        assert result["version"] == "latest"

    @pytest.mark.parametrize(
        "url",
        [
            THUNDERSTORE_PAGE + "?tab=versions",
            THUNDERSTORE_PAGE + "#versions",
            THUNDERSTORE_PAGE + "?tab=versions#versions",
        ],
    )
    def test_page_query_and_fragment_ignored(self, url):
        result = parse_ok(url)
        assert result["normalized"] == THUNDERSTORE_PAGE
        assert result["page_url"] == THUNDERSTORE_PAGE
        assert result["download_url"] == (
            "https://thunderstore.io/package/download/BepInEx/BepInExPack/latest/"
        )

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/",
            "HTTPS://THUNDERSTORE.IO/c/riskofrain2/p/BepInEx/BepInExPack/",
            "https://thunderstore.io:443/c/riskofrain2/p/BepInEx/BepInExPack/",
            "https://thunderstore.io./c/riskofrain2/p/BepInEx/BepInExPack/",
        ],
    )
    def test_host_variants_normalized(self, url):
        result = parse_ok(url)
        assert result["normalized"] == THUNDERSTORE_PAGE
        assert result["host"] == "thunderstore.io"

    def test_names_and_community_case_preserved(self):
        result = parse_ok("https://thunderstore.io/c/R2/p/NS/NAME/versions/1.0.0/")
        assert result["namespace"] == "NS"
        assert result["name"] == "NAME"
        assert result["community"] == "R2"
        assert result["version"] == "1.0.0"
        assert result["normalized"] == "https://thunderstore.io/c/R2/p/NS/NAME/versions/1.0.0/"

    def test_community_with_hyphen(self):
        result = parse_ok("https://thunderstore.io/c/lethal-company/p/ns/name/")
        assert result["community"] == "lethal-company"

    def test_namespace_name_with_underscore_and_digits(self):
        result = parse_ok("https://thunderstore.io/c/r2/p/My_Team/Mod_1/")
        assert result["namespace"] == "My_Team"
        assert result["name"] == "Mod_1"

    def test_page_versions_latest_is_canonicalized(self):
        result = parse_ok("https://thunderstore.io/c/r2/p/ns/name/versions/latest/")
        assert result["version"] == "latest"
        assert result["normalized"] == "https://thunderstore.io/c/r2/p/ns/name/"
        assert result["page_url"] == result["normalized"]
        assert len(result["warnings"]) == 1

    def test_page_normalized_roundtrip(self):
        for url in (
            THUNDERSTORE_PAGE,
            THUNDERSTORE_PAGE_VERSIONED,
            THUNDERSTORE_LEGACY_PAGE,
            "https://thunderstore.io/package/ns/name/versions/1.0.0/",
        ):
            result = parse_ok(url)
            again = parse_ok(result["normalized"])
            assert again["normalized"] == result["normalized"]
            assert again["download_url"] == result["download_url"]


class TestThunderstoreDownload:
    def test_download_page(self):
        result = parse_ok(THUNDERSTORE_DOWNLOAD)
        assert result["kind"] == ms.KIND_THUNDERSTORE
        assert result["host"] == "thunderstore.io"
        assert result["namespace"] == "BepInEx"
        assert result["name"] == "BepInExPack"
        assert result["version"] == "5.4.2100"
        assert result["community"] == ""
        assert result["normalized"] == THUNDERSTORE_DOWNLOAD
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD
        assert result["page_url"] == (
            "https://thunderstore.io/package/BepInEx/BepInExPack/versions/5.4.2100/"
        )
        assert result["filename"] == "BepInEx-BepInExPack-5.4.2100.zip"
        assert result["warnings"] == []

    def test_download_page_latest_warns(self):
        result = parse_ok(THUNDERSTORE_DOWNLOAD_LATEST)
        assert result["version"] == "latest"
        assert result["normalized"] == THUNDERSTORE_DOWNLOAD_LATEST
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD_LATEST
        assert result["page_url"] == THUNDERSTORE_LEGACY_PAGE
        assert len(result["warnings"]) == 1
        assert "latest" in result["warnings"][0]

    def test_download_page_without_trailing_slash(self):
        result = parse_ok("https://thunderstore.io/package/download/ns/name/1.2.3")
        assert result["normalized"] == "https://thunderstore.io/package/download/ns/name/1.2.3/"
        assert result["version"] == "1.2.3"

    def test_download_page_query_fragment_ignored(self):
        result = parse_ok(THUNDERSTORE_DOWNLOAD + "?download=1#top")
        assert result["normalized"] == THUNDERSTORE_DOWNLOAD
        assert result["download_url"] == THUNDERSTORE_DOWNLOAD

    def test_download_page_roundtrip(self):
        result = parse_ok(THUNDERSTORE_DOWNLOAD)
        again = parse_ok(result["download_url"])
        assert again["normalized"] == result["normalized"]
        assert again["page_url"] == result["page_url"]
        assert again["filename"] == result["filename"]

    def test_www_download_host_normalized(self):
        result = parse_ok("https://www.thunderstore.io/package/download/ns/name/1.0.0/")
        assert result["host"] == "thunderstore.io"
        assert result["normalized"] == "https://thunderstore.io/package/download/ns/name/1.0.0/"


# ---------------------------------------------------------------------------
# Thunderstore 无效链接
# ---------------------------------------------------------------------------


class TestThunderstoreInvalid:
    @pytest.mark.parametrize(
        ("url", "fragment"),
        [
            ("https://thunderstore.io/", "无法识别"),
            ("https://thunderstore.io/c/r2/p/ns/", "无法识别"),
            ("https://thunderstore.io/c/r2/p/ns/name/versions/", "版本路径"),
            ("https://thunderstore.io/c/r2/p/ns/name/versions/1.0.0/extra/", "版本路径"),
            ("https://thunderstore.io/c/r2/x/ns/name/", "无法识别"),
            ("https://thunderstore.io/c/r2/p/", "无法识别"),
            ("https://thunderstore.io/package/", "无法识别"),
            ("https://thunderstore.io/package/ns/", "无法识别"),
            ("https://thunderstore.io/package/ns/name/versions/", "无法识别"),
            ("https://thunderstore.io/package/download/", "无法识别"),
            ("https://thunderstore.io/package/download/ns/name/", "缺少版本号"),
            ("https://thunderstore.io/package/download/ns/name/1.0.0/extra/", "无法识别"),
            ("https://thunderstore.io//c/r2/p/ns/name/", "路径"),
            ("https://thunderstore.io/C/r2/P/ns/name/", "无法识别"),
        ],
    )
    def test_malformed_paths(self, url, fragment):
        assert_invalid(ms.parse_source_url(url), fragment)

    @pytest.mark.parametrize(
        "url",
        [
            "https://thunderstore.io/c/r2/p/n%20s/name/",
            "https://thunderstore.io/c/r2/p/ns/na%20me/",
            "https://thunderstore.io/c/r2/p/ns/%E5%90%8D/",
            "https://thunderstore.io/c/r2/p/ns/name/versions/%3C1%3E/",
            "https://thunderstore.io/c/%3Cscript%3E/p/ns/name/",
            "https://thunderstore.io/c/r2/p/ns/name/versions/..%2F1.0.0/",
            "https://thunderstore.io/package/download/ns/name/1.0.0%2Fjunk/",
        ],
    )
    def test_invalid_components(self, url):
        assert_invalid(ms.parse_source_url(url))

    @pytest.mark.parametrize(
        "url",
        [
            "https://fake-thunderstore.io/c/r2/p/ns/name/",
            "https://thunderstore.io.evil.com/c/r2/p/ns/name/",
            "https://evillustore.io/c/r2/p/ns/name/",
            "https://evil.com/package/download/ns/name/1.0.0/",
            "https://evil.com/c/r2/p/ns/name/",
        ],
    )
    def test_thunderstore_path_on_other_host_is_not_thunderstore(self, url):
        result = ms.parse_source_url(url)
        assert result["ok"] is False
        assert result["kind"] == ms.KIND_INVALID

    def test_dot_segment_in_thunderstore_path(self):
        assert_invalid(ms.parse_source_url("https://thunderstore.io/c/r2/p/../../name/"), "路径")


# ---------------------------------------------------------------------------
# .zip 直链：有效
# ---------------------------------------------------------------------------


class TestDirectValid:
    def test_basic_direct_zip(self):
        result = parse_ok(DIRECT_URL)
        assert result["kind"] == ms.KIND_DIRECT
        assert result["host"] == "cdn.example.com"
        assert result["normalized"] == DIRECT_URL
        assert result["download_url"] == DIRECT_URL
        assert result["page_url"] == ""
        assert result["filename"] == "MyMod.zip"
        for key in ("namespace", "name", "version", "community"):
            assert result[key] == ""
        assert result["warnings"] == []

    def test_query_preserved_and_fragment_dropped(self):
        result = parse_ok("https://cdn.example.com/MyMod.zip?token=abc&expires=1#frag")
        expected = "https://cdn.example.com/MyMod.zip?token=abc&expires=1"
        assert result["normalized"] == expected
        assert result["download_url"] == expected
        assert result["filename"] == "MyMod.zip"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("HTTPS://CDN.EXAMPLE.COM:443/Mod.zip", "https://cdn.example.com/Mod.zip"),
            ("https://CDN.Example.COM/Mod.zip", "https://cdn.example.com/Mod.zip"),
            ("https://cdn.example.com./Mod.zip", "https://cdn.example.com/Mod.zip"),
        ],
    )
    def test_host_and_default_port_normalized(self, url, expected):
        result = parse_ok(url)
        assert result["normalized"] == expected
        assert result["host"] == "cdn.example.com"

    def test_nested_path_uses_basename(self):
        result = parse_ok("https://cdn.example.com/a/b/c/mod.zip")
        assert result["filename"] == "mod.zip"

    def test_uppercase_zip_extension_accepted(self):
        result = parse_ok("https://cdn.example.com/MOD.ZIP")
        assert result["filename"] == "MOD.ZIP"

    def test_percent_encoded_unicode_filename_decoded(self):
        result = parse_ok("https://cdn.example.com/%E6%A8%A1%E7%BB%84%20v1.zip")
        assert result["filename"] == "模组 v1.zip"

    def test_literal_unicode_filename(self):
        result = parse_ok("https://cdn.example.com/模组.zip")
        assert result["filename"] == "模组.zip"
        assert "模组.zip" in result["normalized"]

    def test_encoded_zip_extension(self):
        result = parse_ok("https://cdn.example.com/mod%2Ezip")
        assert result["filename"] == "mod.zip"
        assert result["kind"] == ms.KIND_DIRECT

    def test_query_does_not_change_filename(self):
        result = parse_ok("https://cdn.example.com/real.zip?name=evil.zip")
        assert result["filename"] == "real.zip"

    def test_public_ip_literal_allowed(self):
        for url in (
            "https://8.8.8.8/mod.zip",
            "https://1.1.1.1/mod.zip",
            "https://[2001:4860:4860::8888]/mod.zip",
            "https://[::ffff:8.8.8.8]/mod.zip",
        ):
            result = parse_ok(url)
            assert result["kind"] == ms.KIND_DIRECT
            assert result["filename"] == "mod.zip"

    def test_windows_illegal_chars_sanitized(self):
        result = parse_ok("https://cdn.example.com/bad%3Cname%3E%3A%22%7C%3F%2A.zip")
        filename = result["filename"]
        assert filename.startswith("bad_name")
        assert filename.endswith(".zip")
        for char in '<>:"|?*':
            assert char not in filename

    def test_bidi_override_stripped_from_filename(self):
        result = parse_ok("https://cdn.example.com/%E2%80%AEmalware.zip")
        assert result["filename"] == "malware.zip"
        assert "\u202e" not in result["filename"]

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://cdn.example.com/CON.zip", "_CON.zip"),
            ("https://cdn.example.com/con.zip", "_con.zip"),
            ("https://cdn.example.com/COM1.zip", "_COM1.zip"),
            ("https://cdn.example.com/LPT9.zip", "_LPT9.zip"),
        ],
    )
    def test_reserved_device_names_prefixed(self, url, expected):
        assert parse_ok(url)["filename"] == expected

    def test_long_filename_truncated(self):
        result = parse_ok("https://cdn.example.com/" + "a" * 300 + ".zip")
        filename = result["filename"]
        assert len(filename) <= ms.MAX_FILENAME_LENGTH
        assert filename.endswith(".zip")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/.zip",
            "https://cdn.example.com/%2Ezip",
            "https://cdn.example.com/%E2%80%AE.zip",
        ],
    )
    def test_empty_or_unsafe_filename_invalid(self, url):
        assert_invalid(ms.parse_source_url(url), "文件名")

    def test_allow_direct_false_rejects_zip(self):
        assert_invalid(ms.parse_source_url(DIRECT_URL, allow_direct=False), "allow_direct")

    def test_allow_direct_false_still_allows_thunderstore(self):
        result = parse_ok(THUNDERSTORE_PAGE, allow_direct=False)
        assert result["kind"] == ms.KIND_THUNDERSTORE

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/mod.7z",
            "https://cdn.example.com/mod.rar",
            "https://cdn.example.com/mod.tar.gz",
            "https://cdn.example.com/mod.zip.exe",
            "https://cdn.example.com/download?id=1",
            "https://cdn.example.com/",
            "https://cdn.example.com/MyMod.zip/",
        ],
    )
    def test_requires_zip_extension(self, url):
        assert_invalid(ms.parse_source_url(url), "仅支持")


# ---------------------------------------------------------------------------
# 安全拒绝
# ---------------------------------------------------------------------------


class TestSchemeAndAuthority:
    @pytest.mark.parametrize(
        "url",
        [
            "http://cdn.example.com/mod.zip",
            "http://thunderstore.io/c/r2/p/ns/name/",
            "HTTP://CDN.EXAMPLE.COM/MOD.ZIP",
        ],
    )
    def test_http_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "http")

    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/plain;base64,aGk=",
            "ftp://cdn.example.com/mod.zip",
            "ws://cdn.example.com/mod.zip",
            "mailto:someone@example.com",
            "ssh://cdn.example.com/mod.zip",
            "example.com/mod.zip",
            "//cdn.example.com/mod.zip",
        ],
    )
    def test_non_https_schemes_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "https")

    @pytest.mark.parametrize(
        "url",
        [
            "https:cdn.example.com/mod.zip",
            "https://",
            "https:///mod.zip",
        ],
    )
    def test_missing_host_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "主机名")

    @pytest.mark.parametrize(
        "url",
        [
            "https://user@cdn.example.com/mod.zip",
            "https://user:pass@cdn.example.com/mod.zip",
            "https://@cdn.example.com/mod.zip",
            "https://user:pass@thunderstore.io/c/r2/p/ns/name/",
        ],
    )
    def test_userinfo_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "用户名")

    @pytest.mark.parametrize("suffix", [":80", ":8080", ":8443", ":4430", ":0"])
    def test_non_443_port_rejected(self, suffix):
        assert_invalid(
            ms.parse_source_url(f"https://cdn.example.com{suffix}/mod.zip"), "443"
        )

    @pytest.mark.parametrize("suffix", [":abc", ":99999", ":-1"])
    def test_invalid_port_rejected(self, suffix):
        assert_invalid(ms.parse_source_url(f"https://cdn.example.com{suffix}/mod.zip"), "端口")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com:443/mod.zip",
            "https://thunderstore.io:443/c/r2/p/ns/name/",
        ],
    )
    def test_explicit_443_allowed(self, url):
        assert ms.parse_source_url(url)["ok"] is True


class TestPrivateHosts:
    @pytest.mark.parametrize(
        "url",
        [
            "https://localhost/mod.zip",
            "https://LOCALHOST/mod.zip",
            "https://localhost./mod.zip",
            "https://api.localhost/mod.zip",
            "https://localhost:443/mod.zip",
        ],
    )
    def test_localhost_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "localhost")

    @pytest.mark.parametrize(
        "host",
        ["foo.local", "foo.localdomain", "foo.internal", "foo.home.arpa", "foo.lan"],
    )
    def test_private_reserved_domains_rejected(self, host):
        assert_invalid(ms.parse_source_url(f"https://{host}/mod.zip"), "保留域名")

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "127.0.0.2",
            "127.0.0.1:443",
            "10.0.0.1",
            "10.255.255.255",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.0.1",
            "192.168.255.255",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "192.0.2.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "255.255.255.255",
        ],
    )
    def test_private_ipv4_literals_rejected(self, host):
        result = ms.parse_source_url(f"https://{host}/mod.zip")
        assert_invalid(result, "私有地址")

    @pytest.mark.parametrize(
        "host",
        [
            "[::1]",
            "[fe80::1]",
            "[fc00::1]",
            "[2001:db8::1]",
            "[::]",
            "[::ffff:127.0.0.1]",
            "[::ffff:10.0.0.1]",
            "[::ffff:192.168.1.1]",
        ],
    )
    def test_private_ipv6_literals_rejected(self, host):
        assert_invalid(ms.parse_source_url(f"https://{host}/mod.zip"), "私有地址")

    @pytest.mark.parametrize(
        "host",
        ["127.1", "0177.0.0.1", "0127.0.0.1", "0x7f000001", "2130706433", "999.1.1.1"],
    )
    def test_ambiguous_numeric_hosts_rejected(self, host):
        assert_invalid(ms.parse_source_url(f"https://{host}/mod.zip"), "数字地址")

    @pytest.mark.parametrize(
        "host",
        ["-bad.com", "bad-.com", "a..com", "a" * 64 + ".com", "bad_host!.com"],
    )
    def test_invalid_hostnames_rejected(self, host):
        assert_invalid(ms.parse_source_url(f"https://{host}/mod.zip"), "主机名")

    def test_ipv6_zone_id_rejected(self):
        assert_invalid(ms.parse_source_url("https://[fe80::1%25eth0]/mod.zip"))


class TestMalformedUrls:
    @pytest.mark.parametrize("value", ["", "   ", "\t\t"])
    def test_empty_url_rejected(self, value):
        assert_invalid(ms.parse_source_url(value), "为空")

    def test_surrounding_whitespace_stripped(self):
        result = parse_ok("  https://cdn.example.com/mod.zip  ")
        assert result["normalized"] == "https://cdn.example.com/mod.zip"

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a b.zip",
            "https://cdn.example.com/a\u00a0b.zip",
        ],
    )
    def test_internal_whitespace_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "空白")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a\x00b.zip",
            "https://cdn.example.com/a\x01b.zip",
            "https://cdn.example.com/a\x7fb.zip",
            "https://cdn.example.com/a\x85b.zip",
        ],
    )
    def test_control_chars_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "控制字符")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a\\b.zip",
            "https://cdn.example.com\\@evil.com/mod.zip",
            "https://evil.com\\@cdn.example.com/mod.zip",
        ],
    )
    def test_backslashes_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "反斜杠")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a/../mod.zip",
            "https://cdn.example.com/a/./mod.zip",
            "https://cdn.example.com/%2e%2e/mod.zip",
            "https://cdn.example.com/%2E/mod.zip",
            "https://thunderstore.io/c/r2/p/ns/../name/",
        ],
    )
    def test_dot_segments_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "路径")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a%2Fb.zip",
            "https://cdn.example.com/a%5Cb.zip",
            "https://cdn.example.com/a%2Fb/c.zip",
        ],
    )
    def test_encoded_path_separators_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "路径")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/a%00b.zip",
            "https://cdn.example.com/a%0Ab.zip",
        ],
    )
    def test_encoded_control_chars_in_path_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "路径")

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.com/" + "a" * 5000 + ".zip",
            url_with_total_length(ms.MAX_URL_LENGTH + 1),
        ],
    )
    def test_overlong_url_rejected(self, url):
        assert_invalid(ms.parse_source_url(url), "过长")

    def test_max_length_url_accepted(self):
        result = parse_ok(url_with_total_length(ms.MAX_URL_LENGTH))
        assert result["kind"] == ms.KIND_DIRECT


# ---------------------------------------------------------------------------
# allow_hosts / is_allowed_url
# ---------------------------------------------------------------------------


class TestAllowHosts:
    def test_default_does_not_restrict_host(self):
        for host in ("cdn.example.com", "github.com", "some-random-host.net"):
            assert parse_ok(f"https://{host}/mod.zip")["kind"] == ms.KIND_DIRECT

    def test_allow_hosts_restricts_direct(self):
        allowed = {"thunderstore.io", "github.com"}
        assert parse_ok(DIRECT_URL.replace("cdn.example.com", "github.com"), allow_hosts=allowed)
        assert_invalid(
            ms.parse_source_url(DIRECT_URL, allow_hosts=allowed), "允许列表"
        )

    def test_allow_hosts_restricts_thunderstore(self):
        assert_invalid(
            ms.parse_source_url(THUNDERSTORE_PAGE, allow_hosts={"github.com"}), "允许列表"
        )
        assert parse_ok(THUNDERSTORE_PAGE, allow_hosts={"thunderstore.io"})["ok"]

    def test_allow_hosts_subdomain_match(self):
        result = parse_ok(
            "https://cdn.example.com/mod.zip", allow_hosts={"example.com"}
        )
        assert result["host"] == "cdn.example.com"

    def test_allow_hosts_apex_only(self):
        result = parse_ok("https://example.com/mod.zip", allow_hosts={"example.com"})
        assert result["host"] == "example.com"

    def test_allow_hosts_does_not_match_suffix_lookalike(self):
        assert_invalid(
            ms.parse_source_url("https://notexample.com/mod.zip", allow_hosts={"example.com"}),
            "允许列表",
        )

    @pytest.mark.parametrize("allow_hosts", [set(), [], tuple(), frozenset(), ""])
    def test_empty_allow_hosts_denies_all(self, allow_hosts):
        assert_invalid(
            ms.parse_source_url(THUNDERSTORE_PAGE, allow_hosts=allow_hosts), "允许列表"
        )
        assert_invalid(
            ms.parse_source_url(DIRECT_URL, allow_hosts=allow_hosts), "允许列表"
        )

    def test_allow_hosts_single_string(self):
        assert parse_ok(THUNDERSTORE_PAGE, allow_hosts="thunderstore.io")["ok"]

    @pytest.mark.parametrize(
        "entry",
        [
            "THUNDERSTORE.IO",
            " thunderstore.io ",
            "https://thunderstore.io/",
            "https://thunderstore.io/package/ns/name/",
            "thunderstore.io:443",
            "*.thunderstore.io",
            "thunderstore.io.",
        ],
    )
    def test_allow_hosts_entries_normalized(self, entry):
        assert parse_ok(THUNDERSTORE_PAGE, allow_hosts={entry})["ok"]

    def test_allow_hosts_mapping_keys(self):
        assert parse_ok(THUNDERSTORE_PAGE, allow_hosts={"thunderstore.io": True})["ok"]

    def test_allow_hosts_does_not_bypass_security(self):
        for url in (
            "https://localhost/mod.zip",
            "https://127.0.0.1/mod.zip",
            "http://cdn.example.com/mod.zip",
            "https://cdn.example.com:8443/mod.zip",
        ):
            result = ms.parse_source_url(
                url, allow_hosts={"localhost", "127.0.0.1", "cdn.example.com", "example.com"}
            )
            assert result["ok"] is False
            assert result["kind"] == ms.KIND_INVALID

    @pytest.mark.parametrize(
        "allow_hosts",
        [123, 1.5, object(), [123], [None], {1: True}, [b"thunderstore.io"]],
    )
    def test_invalid_allow_hosts_type_raises_type_error(self, allow_hosts):
        with pytest.raises(TypeError):
            ms.parse_source_url(THUNDERSTORE_PAGE, allow_hosts=allow_hosts)

    def test_allow_hosts_is_not_mutated(self):
        allowed = {"thunderstore.io"}
        parse_ok(THUNDERSTORE_PAGE, allow_hosts=allowed)
        assert allowed == {"thunderstore.io"}


class TestIsAllowedUrl:
    @pytest.mark.parametrize(
        "url",
        [
            THUNDERSTORE_PAGE,
            THUNDERSTORE_PAGE_VERSIONED,
            THUNDERSTORE_DOWNLOAD,
            DIRECT_URL,
            "https://github.com/a/b/releases/download/v1/mod.zip",
        ],
    )
    def test_allowed_urls(self, url):
        assert ms.is_allowed_url(url) is True
        assert ms.parse_source_url(url)["ok"] is True

    @pytest.mark.parametrize(
        "url",
        [
            "http://cdn.example.com/mod.zip",
            "https://localhost/mod.zip",
            "https://127.0.0.1/mod.zip",
            "javascript:alert(1)",
            "https://cdn.example.com/mod.7z",
            "https://cdn.example.com:8443/mod.zip",
            "https://user:pass@cdn.example.com/mod.zip",
            "garbage",
            "",
        ],
    )
    def test_disallowed_urls(self, url):
        assert ms.is_allowed_url(url) is False
        assert ms.parse_source_url(url)["ok"] is False

    @pytest.mark.parametrize("value", [None, 123, b"https://cdn.example.com/a.zip"])
    def test_non_string_returns_false(self, value):
        assert ms.is_allowed_url(value) is False


# ---------------------------------------------------------------------------
# source_key
# ---------------------------------------------------------------------------


class TestSourceKey:
    def test_thunderstore_page_and_download_same_key(self):
        assert ms.source_key(THUNDERSTORE_PAGE_VERSIONED) == ms.source_key(
            THUNDERSTORE_DOWNLOAD
        )
        assert ms.source_key(THUNDERSTORE_PAGE_VERSIONED) == (
            "thunderstore:bepinex/bepinexpack/5.4.2100"
        )

    def test_thunderstore_latest_page_and_download_same_key(self):
        assert ms.source_key(THUNDERSTORE_PAGE) == ms.source_key(THUNDERSTORE_DOWNLOAD_LATEST)
        assert ms.source_key(THUNDERSTORE_PAGE) == "thunderstore:bepinex/bepinexpack/latest"

    def test_thunderstore_different_versions_differ(self):
        assert ms.source_key(THUNDERSTORE_PAGE) != ms.source_key(THUNDERSTORE_PAGE_VERSIONED)

    def test_thunderstore_community_ignored(self):
        assert ms.source_key("https://thunderstore.io/c/a/p/ns/name/") == ms.source_key(
            "https://thunderstore.io/c/b/p/ns/name/"
        )

    def test_thunderstore_case_insensitive(self):
        assert ms.source_key("https://thunderstore.io/c/r2/p/NS/NAME/") == ms.source_key(
            "https://thunderstore.io/c/r2/p/ns/name/"
        )

    @pytest.mark.parametrize(
        "url",
        [
            THUNDERSTORE_PAGE + "?tab=x",
            THUNDERSTORE_PAGE + "#frag",
            "https://www.thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/",
            "HTTPS://THUNDERSTORE.IO/c/riskofrain2/p/BepInEx/BepInExPack/",
        ],
    )
    def test_thunderstore_equivalents_share_key(self, url):
        assert ms.source_key(url) == ms.source_key(THUNDERSTORE_PAGE)

    def test_thunderstore_and_direct_keys_have_prefixes(self):
        assert ms.source_key(THUNDERSTORE_PAGE).startswith("thunderstore:")
        assert ms.source_key(DIRECT_URL).startswith("direct:")
        assert ms.source_key(DIRECT_URL) == "direct:cdn.example.com/mods/MyMod.zip"

    def test_direct_query_fragment_ignored(self):
        assert ms.source_key("https://cdn.example.com/Mod.zip?token=1#x") == ms.source_key(
            "https://cdn.example.com/Mod.zip"
        )

    def test_direct_host_case_ignored(self):
        assert ms.source_key("https://CDN.EXAMPLE.COM/Mod.zip") == ms.source_key(
            "https://cdn.example.com/Mod.zip"
        )

    def test_direct_default_port_ignored(self):
        assert ms.source_key("https://cdn.example.com:443/Mod.zip") == ms.source_key(
            "https://cdn.example.com/Mod.zip"
        )

    def test_direct_different_paths_differ(self):
        assert ms.source_key("https://cdn.example.com/a.zip") != ms.source_key(
            "https://cdn.example.com/b.zip"
        )

    def test_thunderstore_and_direct_never_collide(self):
        assert ms.source_key(THUNDERSTORE_PAGE) != ms.source_key(DIRECT_URL)

    @pytest.mark.parametrize(
        "url",
        [
            "http://cdn.example.com/a.zip",
            "https://127.0.0.1/a.zip",
            "javascript:alert(1)",
            "garbage",
            "",
            None,
        ],
    )
    def test_invalid_returns_empty_key(self, url):
        assert ms.source_key(url) == ""

    def test_dedupe_by_source_key(self):
        urls = [
            THUNDERSTORE_PAGE,
            THUNDERSTORE_DOWNLOAD_LATEST,
            THUNDERSTORE_PAGE + "?tab=versions",
            "https://www.thunderstore.io/c/riskofrain2/p/BepInEx/BepInExPack/",
            THUNDERSTORE_PAGE_VERSIONED,
        ]
        unique = {}
        for url in urls:
            unique.setdefault(ms.source_key(url), url)
        assert len(unique) == 2
        assert "thunderstore:bepinex/bepinexpack/latest" in unique
        assert "thunderstore:bepinex/bepinexpack/5.4.2100" in unique

    def test_key_is_stable_string(self):
        for url in (THUNDERSTORE_PAGE, DIRECT_URL):
            key = ms.source_key(url)
            assert isinstance(key, str) and key
            assert key == ms.source_key(url)


# ---------------------------------------------------------------------------
# 公开辅助：URL 构造
# ---------------------------------------------------------------------------


class TestThunderstorePageUrl:
    def test_legacy_page_url(self):
        assert (
            ms.thunderstore_page_url("BepInEx", "BepInExPack")
            == "https://thunderstore.io/package/BepInEx/BepInExPack/"
        )

    def test_page_url_with_version(self):
        assert ms.thunderstore_page_url("ns", "name", "1.2.3") == (
            "https://thunderstore.io/package/ns/name/versions/1.2.3/"
        )

    def test_page_url_with_community(self):
        assert ms.thunderstore_page_url("ns", "name", community="riskofrain2") == (
            "https://thunderstore.io/c/riskofrain2/p/ns/name/"
        )

    def test_page_url_with_community_and_version(self):
        assert ms.thunderstore_page_url("ns", "name", "1.2.3", "riskofrain2") == (
            "https://thunderstore.io/c/riskofrain2/p/ns/name/versions/1.2.3/"
        )

    @pytest.mark.parametrize("version", ["", None, "latest", "LATEST"])
    def test_latest_or_empty_version_omits_versions_path(self, version):
        expected = "https://thunderstore.io/package/ns/name/"
        assert ms.thunderstore_page_url("ns", "name", version) == expected

    def test_arguments_are_stripped(self):
        assert ms.thunderstore_page_url(" ns ", " name ") == (
            "https://thunderstore.io/package/ns/name/"
        )

    @pytest.mark.parametrize(
        ("namespace", "name", "version", "community"),
        [
            ("bad name", "name", "", ""),
            ("ns", "bad/name", "", ""),
            (None, "name", "", ""),
            ("ns", None, "", ""),
            ("", "name", "", ""),
            ("ns", "", "", ""),
            ("ns", "name", "bad version", ""),
            ("ns", "name", "1.0.0", "bad community"),
            ("ns", "name", "1.0.0", "bad/community"),
        ],
    )
    def test_invalid_components_return_empty(self, namespace, name, version, community):
        assert ms.thunderstore_page_url(namespace, name, version, community) == ""


class TestDownloadUrlFromThunderstore:
    def test_builds_download_url(self):
        assert ms.download_url_from_thunderstore("BepInEx", "BepInExPack", "5.4.2100") == (
            THUNDERSTORE_DOWNLOAD
        )

    @pytest.mark.parametrize("version", ["", None, " ", "latest", "LATEST"])
    def test_missing_or_latest_version_uses_latest(self, version):
        assert ms.download_url_from_thunderstore("ns", "name", version) == (
            "https://thunderstore.io/package/download/ns/name/latest/"
        )

    def test_version_with_prerelease_and_build_metadata(self):
        assert ms.download_url_from_thunderstore("ns", "name", "1.0.0-beta+build.5") == (
            "https://thunderstore.io/package/download/ns/name/1.0.0-beta+build.5/"
        )

    def test_case_preserved(self):
        assert ms.download_url_from_thunderstore("NS", "Name", "1.0.0") == (
            "https://thunderstore.io/package/download/NS/Name/1.0.0/"
        )

    @pytest.mark.parametrize(
        ("namespace", "name", "version"),
        [
            ("bad name", "name", "1.0.0"),
            ("ns", "bad/name", "1.0.0"),
            (None, "name", "1.0.0"),
            ("ns", None, "1.0.0"),
            ("ns", "name", "bad version"),
            ("ns", "name", "1.0.0/../2.0.0"),
        ],
    )
    def test_invalid_components_return_empty(self, namespace, name, version):
        assert ms.download_url_from_thunderstore(namespace, name, version) == ""


# ---------------------------------------------------------------------------
# 公开辅助：文件名清洗
# ---------------------------------------------------------------------------


class TestSanitizeFilename:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("mod.zip", "mod.zip"),
            ("a/b/mod.zip", "mod.zip"),
            ("a\\b\\mod.zip", "mod.zip"),
            ("%E6%A8%A1%E7%BB%84.zip", "模组.zip"),
            ("%20%20mod.zip%20%20", "mod.zip"),
            ("%00evil.zip", "evil.zip"),
            ("\u202e\u202eRTL.zip", "RTL.zip"),
            ('bad<name>:"|?*.zip', "bad_name______.zip"),
            ("...", ""),
            ("", ""),
            ("  ..  ", ""),
            ("CON", "_CON"),
            ("con.txt", "_con.txt"),
            ("COM1.zip", "_COM1.zip"),
            ("LPT9", "_LPT9"),
            (None, ""),
            (b"mod.zip", "mod.zip"),
            (123, "123"),
        ],
    )
    def test_sanitize_cases(self, raw, expected):
        assert ms.sanitize_filename(raw) == expected

    def test_truncation_keeps_extension(self):
        assert ms.sanitize_filename("abcdefghij.zip", max_length=14) == "abcdefghij.zip"
        assert ms.sanitize_filename("abcdefghij.zip", max_length=8) == "abcd.zip"

    def test_long_name_truncated_to_default_max(self):
        result = ms.sanitize_filename("a" * 500 + ".zip")
        assert len(result) == ms.MAX_FILENAME_LENGTH
        assert result.endswith(".zip")

    def test_result_never_contains_separators(self):
        for raw in ("../../etc/passwd", "C:\\Windows\\evil.zip", "a%2Fb%5Cc.zip"):
            result = ms.sanitize_filename(raw)
            assert "/" not in result
            assert "\\" not in result
