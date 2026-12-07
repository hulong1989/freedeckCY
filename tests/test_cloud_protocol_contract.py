"""云盘上传协议契约测试（cloud_crypto / tianyi_cloud_upload，完全离线固定向量）。

定位
----
本文件只锁定「协议字节级契约」中容易在重构/整理时被悄悄改坏、且**没有 Node 环境也必须可测**
的细节。执行任何用例都不联网、不依赖 node：

1. ``md5Signature``：JS ``localeCompare`` 排序（apiSigned 固定向量 + 大小写 tie-break 的离线断言）；
2. AES-128-ECB：上传表单明文是**未 URL 编码**的 ``k=v&k=v``（保持插入顺序）；
3. HMAC-SHA1：``uploadRequest`` 的 signText 字段顺序 + 密钥来源（``encryptSeed``）；
4. RSA：天翼 ``pubKey``（SPKI DER base64）解析器固定夹具 + PKCS#1 v1.5 往返；
5. ``sliceMd5``：多分片 = 各分片 MD5 **大写 hex** 以 ``\\n`` 连接后再 MD5（单分片 = fileMd5 的
   既有规则由 ``test_cloud_upload_py.py`` 覆盖，这里补固定向量与大小写反例）；
6. UUID 约定：``X-Request-ID`` 是带横线 RFC 4122；``encryptSeed`` 是 16–31 位无横线 hex；
7. ``run_action`` JSON 信封：任意异常都转成 ``{ok:false,error,diagnostics}`` 且可 JSON 序列化；
8. 无 Node 依赖：静态 import 面 + PATH 清空子进程里仍可导入并跑纯离线编排。

刻意不重复的既有覆盖
--------------------
* ``tests/test_cloud_crypto.py``：AES FIPS-197/SP 800-38A 向量、MD5/HMAC RFC 向量、openapi 的
  ``listFiles``/``createFolder`` 签名固定向量、RSA 确定性密钥双向 Node 对拍、uuid 格式；
* ``tests/test_cloud_upload_py.py``：请求层/分页/建目录/下载编排、``upload_request`` 的 mock 装配、
  ``run_action`` 的 CloudUploadError 信封、``upload_file_slices`` 的动态期望值（hashlib 现算）。
本文件因此只补「附录 B 固定向量」与「无 Node 契约」，不改动上述断言。

固定向量来源
------------
``docs/CLOUD_UPLOAD_PROTOCOL.md`` 附录 B：Node v24.21.0 生成、与纯 Python 实现双向复算一致。
本文件不需要 Node；跨实现对拍仍由 ``test_cloud_crypto.py`` 的可选 Node 用例负责（本环境 PATH 无
node，``defaults/runtime/node`` 为 Linux ELF，无法在 Windows 上执行，故不重复）。
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple
from urllib.parse import urlsplit

import pytest

import cloud_crypto
import tianyi_cloud_upload as cu

REPO_ROOT = Path(__file__).resolve().parent.parent
PY_MODULES_DIR = REPO_ROOT / "py_modules"


# ── 附录 B 固定向量（Node v24.21.0 生成，Python 复算一致） ──────────────────

# B.1 apiSigned 签名（openapi 的 listFiles/createFolder 向量已在 test_cloud_crypto.py 锁定，不重复）。
API_SIGNED_SIGNATURE_VECTORS = (
    pytest.param(
        {
            "fileId": "1234567890",
            "dt": "1",
            "Timestamp": "1700000000000",
            "AccessToken": "ACCESS_TOKEN_SAMPLE",
        },
        "AccessToken=ACCESS_TOKEN_SAMPLE&dt=1&fileId=1234567890&Timestamp=1700000000000",
        "b9c06197f5dc7025d754b13b4d5d96a4",
        id="getFileDownloadUrl",
    ),
    pytest.param(
        {"Timestamp": "1700000000000", "AccessToken": "ACCESS_TOKEN_SAMPLE"},
        "AccessToken=ACCESS_TOKEN_SAMPLE&Timestamp=1700000000000",
        "106fcf81761dfeb2e0902497d4e31804",
        id="generateRsaKey",
    ),
)

# B.2 HMAC-SHA1（uploadRequest signText 形状；key 为 encryptSeed）。
B2_SIGN_TEXT = (
    "SessionKey=SK123&Operate=GET&RequestURI=/person/initMultiUpload"
    "&Date=1700000000000&params=deadbeef"
)
B2_HMAC_KEY = "0123456789abcdef"
B2_HMAC_HEX = "54fae810673e4a874b46b14522b61480d68ee301"

# B.3 AES-128-ECB（initMultiUpload 表单明文；ASCII 94 字节 → PKCS#7 补 2 字节 → 6 块）。
B3_FORM_ITEMS: Tuple[Tuple[str, str], ...] = (
    ("parentFolderId", "-11"),
    ("fileName", "freedeckCY-test.7z"),
    ("fileSize", "1048576"),
    ("sliceSize", "10485760"),
    ("lazyCheck", "1"),
)
B3_FORM_TEXT = "&".join(f"{key}={value}" for key, value in B3_FORM_ITEMS)
B3_FORM_MD5 = "1bb4759ce0a0336dd81543349b29f145"
B3_AES_HEX = (
    "f7d24fd17610395e39f995e8035c1e7ad6d13fc8fa073d83bf904df962129eef"
    "a2dc9d7e5c705709deafe21e26a7ba1e9880317acf530577f0d2ae93583c0eb5"
    "553285c7acb69db8c4e6a6663f1ff4597e8bf80af33ce0d682499bc5d4aa1ec3"
)
# 同上明文 + 固定 seed="0123456789abcdef" 时的 uploadRequest Signature 固定向量
# （HMAC-SHA1(key=encryptSeed, msg=SessionKey=..&Operate=GET&..&params=<B3_AES_HEX>)）。
UPLOAD_REQUEST_SIGNATURE_HEX = "2f5e43b05bd32fdcc18447dbbc57f857d24af5e5"

# B.4 RSA 测试夹具（512-bit，仅测试用）：服务端同款 SPKI(DER).base64 + 私钥指数。
B4_SPKI_B64 = (
    "MFwwDQYJKoZIhvcNAQEBBQADSwAwSAJBANVGNBt2FXL22pQG/Ay2z5g0egiOYrvOyt5B7xWGSkxF"
    "adx5dR6xDgRgCHSnjS7iEfdjcXDZ/O/peZj+FC8nY/MCAwEAAQ=="
)
B4_N_HEX = (
    "d546341b761572f6da9406fc0cb6cf98347a088e62bbcecade41ef15864a4c4569dc79751eb10e04600874a78d2ee2"
    "11f7637170d9fcefe97998fe142f2763f3"
)
B4_D_HEX = (
    "28187fb95df4e05d3a70b3f374ec7590d6e4ce70fe6cf28ebf44440f96e4a6fbd9f417964a262cc88f1303b1b5d818bc"
    "f666075aae68c497cf6983601722e329"
)
B4_N = int(B4_N_HEX, 16)
B4_D = int(B4_D_HEX, 16)
B4_E = 65537
B4_MODULUS_BYTES = 64

# B.5 分片 MD5：chunkSize=1 MiB，两片（1 MiB 全 0 + 1 字节 0x00）。
B5_CHUNK_SIZE = 1024 * 1024
B5_CHUNK1_MD5_UPPER = "B6D81B360A5672D80C27430F39153E2C"
B5_CHUNK1_MD5_B64 = "ttgbNgpWctgMJ0MPORU+LA=="
B5_CHUNK2_MD5_UPPER = "93B885ADFE0DA089CDF634904FD59F71"
B5_CHUNK2_MD5_B64 = "k7iFrf4NoInN9jSQT9WfcQ=="
B5_FILE_MD5 = "9587b149ff392ca6887a05d921e73e72"
B5_SLICE_MD5 = "6bc6ffabb53d3bd1941d07cf1ce7d193"
# 反例：若误用小写分片 hex 连接，会得到另一个 sliceMd5（防止大小写规则回归）。
B5_SLICE_MD5_IF_LOWERCASE = "c2481ac7f0ffe2e0b1c7dc7ca800d7de"


# ── 离线测试替身（aiohttp.ClientSession / response 鸭子类型） ──────────────


class _FakeResponse:
    """``_request_text`` 需要的响应替身：status + 异步 text()。"""

    def __init__(self, status: int = 200, payload: Any = None, text: str = "") -> None:
        self.status = status
        self._text = text if payload is None else json.dumps(payload, ensure_ascii=False)

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    async def text(self) -> str:
        return self._text


class _RecordingSession:
    """记录请求并按 handler 返回响应的假会话；不产生任何真实连接。"""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        call = {
            "method": str(method).upper(),
            "url": str(url),
            "headers": dict(kwargs.get("headers") or {}),
            "data": kwargs.get("data"),
        }
        self.calls.append(call)
        return self._handler(call)


def _run(coro) -> Any:
    """同步用例里跑协程（与仓库既有测试风格一致，不引入 pytest-asyncio）。"""
    return asyncio.run(coro)


def _make_upload_request_recorder(*, upload_file_id: str = "UPLOAD-1") -> Tuple[List[Dict[str, Any]], Any]:
    """记录 upload_request 调用并返回协议所需 payload 序列（init/getMultiUploadUrls/commit）。"""
    calls: List[Dict[str, Any]] = []

    async def _fake(session, *, cookie, access_token, session_key, rsa, uri, form):
        calls.append({"uri": uri, "form": dict(form), "session_key": session_key})
        if uri == "/person/initMultiUpload":
            return {"code": "SUCCESS", "data": {"uploadFileId": upload_file_id}}
        if uri == "/person/getMultiUploadUrls":
            part = int(str(form["partInfo"]).split("-", 1)[0])
            return {
                "code": "SUCCESS",
                "uploadUrls": {
                    f"partNumber_{part}": {
                        "requestURL": f"https://oss.example/part/{part}",
                        "requestHeader": "",
                    }
                },
            }
        if uri == "/person/commitMultiUploadFile":
            return {"code": "SUCCESS", "file": {"userFileId": "USER-FILE-1"}}
        raise AssertionError(f"unexpected upload_request uri={uri}")

    return calls, _fake


def _decrypt_encryption_text(encryption_text: str) -> bytes:
    """用 B.4 测试私钥解密 ``EncryptionText``，并校验 PKCS#1 v1.5 填充，返回 encryptSeed。"""
    ciphertext = base64.b64decode(encryption_text, validate=True)
    assert len(ciphertext) == B4_MODULUS_BYTES, "RSA 密文长度必须等于模数字节数"
    encoded = pow(int.from_bytes(ciphertext, "big"), B4_D, B4_N).to_bytes(B4_MODULUS_BYTES, "big")
    assert encoded[:2] == b"\x00\x02", "EM 必须以 0x00 0x02 开头"
    separator = encoded.index(b"\x00", 2)
    padding = encoded[2:separator]
    assert len(padding) >= 8, "PKCS#1 v1.5 的 PS 至少 8 字节"
    assert b"\x00" not in padding, "PKCS#1 v1.5 的 PS 不允许出现 0x00"
    return encoded[separator + 1:]


# ── 1) md5Signature：JS localeCompare 排序契约 ────────────────────────────


@pytest.mark.parametrize(("params", "sign_text", "expected_md5"), API_SIGNED_SIGNATURE_VECTORS)
def test_md5_signature_api_signed_protocol_vectors(params, sign_text, expected_md5):
    """apiSigned 的签名参数含 ``AccessToken``；固定向量锁定排序、拼接与 MD5 输出。

    开放平台 openapi 的两个向量已在 ``tests/test_cloud_crypto.py`` 覆盖，这里只补 apiSigned
    两条链路（getFileDownloadUrl / generateRsaKey），避免重复。
    """
    assert cloud_crypto.md5_signature(params) == hashlib.md5(sign_text.encode("utf-8")).hexdigest()
    assert cloud_crypto.md5_signature(params) == expected_md5


def test_md5_signature_locale_case_tiebreak_order_without_node():
    """``localeCompare`` 主排序忽略大小写，主排序相同才按「小写在前」区分大小写。

    给出不依赖 Node 的固定顺序：Python 码点序会把 ``ZZZ`` 排到最前，得到完全不同的 signText。
    同时验证签名只由排序后的 key 决定，与 dict 插入顺序无关。
    """
    params = {"fileID": "a", "fileId": "b", "zzz": "c", "ZZZ": "d"}
    expected_text = "fileId=b&fileID=a&zzz=c&ZZZ=d"
    assert cloud_crypto.md5_signature(params) == hashlib.md5(expected_text.encode("utf-8")).hexdigest()
    assert cloud_crypto.md5_signature(params) == "1c66751af1a0f6af053b65c6fff56a20"

    codepoint_text = "ZZZ=d&fileID=a&fileId=b&zzz=c"
    assert cloud_crypto.md5_signature(params) != hashlib.md5(codepoint_text.encode("utf-8")).hexdigest()

    reversed_params = dict(reversed(list(params.items())))
    assert cloud_crypto.md5_signature(reversed_params) == cloud_crypto.md5_signature(params)


# ── 2) AES-128-ECB：上传表单明文固定向量 ──────────────────────────────────


def test_aes_encrypts_raw_form_text_not_url_encoded():
    """§5.4：AES 明文是保持插入顺序、**未 URL 编码**的 ``k=v&k=v``。

    该明文 94 字节（纯 ASCII），PKCS#7 补 2 字节 → 6 个密文块。
    """
    assert "&".join(f"{key}={value}" for key, value in B3_FORM_ITEMS) == B3_FORM_TEXT
    # 夹具自校验（附录 B.3）：明文 MD5 与文档一致。
    assert hashlib.md5(B3_FORM_TEXT.encode("utf-8")).hexdigest() == B3_FORM_MD5

    ciphertext_hex = cloud_crypto.aes_128_ecb_encrypt_hex(B3_FORM_TEXT, B2_HMAC_KEY)
    assert ciphertext_hex == B3_AES_HEX
    assert len(ciphertext_hex) == 6 * 32
    # 明文里的 ``=``/``&`` 是分隔符而不是编码值：若换成 URL 编码后的字符串，密文必然不同。
    assert ciphertext_hex != cloud_crypto.aes_128_ecb_encrypt_hex(
        B3_FORM_TEXT.replace("&", "%26").replace("=", "%3D"), B2_HMAC_KEY
    )


# ── 3) HMAC-SHA1：signText 字段顺序固定向量 ───────────────────────────────


def test_hmac_sign_text_field_order_fixed_vector():
    """``SessionKey → Operate → RequestURI → Date → params`` 顺序不能变，key 是 encryptSeed。"""
    assert cloud_crypto.hmac_sha1_hex(B2_SIGN_TEXT, B2_HMAC_KEY) == B2_HMAC_HEX
    assert hmac.new(B2_HMAC_KEY.encode("utf-8"), B2_SIGN_TEXT.encode("utf-8"), hashlib.sha1).hexdigest() == (
        B2_HMAC_HEX
    )

    reordered = (
        "Operate=GET&SessionKey=SK123&RequestURI=/person/initMultiUpload"
        "&Date=1700000000000&params=deadbeef"
    )
    assert cloud_crypto.hmac_sha1_hex(reordered, B2_HMAC_KEY) != B2_HMAC_HEX
    # params 必须是 AES hex，不是表单明文；换值必然换签名。
    assert cloud_crypto.hmac_sha1_hex(
        B2_SIGN_TEXT.replace("params=deadbeef", "params=deadbeee"), B2_HMAC_KEY
    ) != B2_HMAC_HEX


# ── 4) RSA 公钥解析器（天翼 pubKey 固定夹具） ──────────────────────────────


def test_rsa_parser_reads_documented_tianyi_pubkey():
    """天翼 ``pubKey``（SPKI DER base64）解析出文档给出的 (n, e)。"""
    modulus, exponent = cloud_crypto._parse_rsa_public_key(B4_SPKI_B64)
    assert modulus == B4_N
    assert exponent == B4_E
    assert modulus.bit_length() == 512
    assert exponent == int("010001", 16)


def _documented_pubkey_layout_variants() -> List[Any]:
    """同一公钥的真实可能形态：裸 base64 / 64 列换行 / PEM / 含空白 / 省略 padding。"""
    raw = B4_SPKI_B64
    line_wrapped = "\n".join(raw[index:index + 64] for index in range(0, len(raw), 64))
    pem = f"-----BEGIN PUBLIC KEY-----\n{line_wrapped}\n-----END PUBLIC KEY-----"
    return [
        pytest.param(raw, id="raw-base64"),
        pytest.param(line_wrapped, id="line-wrapped"),
        pytest.param(pem, id="pem"),
        pytest.param(f"  {raw}  \n", id="whitespace"),
        pytest.param(raw.rstrip("="), id="missing-base64-padding"),
    ]


@pytest.mark.parametrize("pub_key_text", _documented_pubkey_layout_variants())
def test_rsa_parser_accepts_documented_pubkey_layouts(pub_key_text):
    assert cloud_crypto._parse_rsa_public_key(pub_key_text) == (B4_N, B4_E)


@pytest.mark.parametrize("encrypt_seed", ["0123456789abcdef", "a" * 31])
def test_rsa_encrypts_encrypt_seed_that_private_key_recovers(encrypt_seed):
    """encryptSeed 长度 16–31 字节（§3.5）；PKCS#1 v1.5 填充结构 + 私钥解密回原文。"""
    encryption_text = cloud_crypto.rsa_encrypt_base64(encrypt_seed, B4_SPKI_B64)
    assert _decrypt_encryption_text(encryption_text) == encrypt_seed.encode("utf-8")


# ── 5) uploadRequest：AES/HMAC/RSA 组合的端到端固定向量 ───────────────────


def test_upload_request_matches_protocol_fixed_vector(monkeypatch):
    """固定 now/seed 后，uploadRequest 的 URL params、Signature、EncryptionText 全部落到附录 B 向量。"""
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000000)
    monkeypatch.setattr(cu, "uuid_no_dash", lambda: "0123456789abcdeffedcba9876543210")
    monkeypatch.setattr(cu.random, "randint", lambda a, b: 0)
    session = _RecordingSession(lambda call: _FakeResponse(200, {"code": "SUCCESS"}))
    payload = _run(
        cu.upload_request(
            session,
            cookie="UID=1",
            access_token="AT",
            session_key="SK123",
            rsa={"pub_key": B4_SPKI_B64, "pk_id": "PK-TEST-1"},
            uri="/person/initMultiUpload",
            form=dict(B3_FORM_ITEMS),
        )
    )
    assert payload == {"code": "SUCCESS"}
    assert len(session.calls) == 1

    call = session.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{cu.UPLOAD_URL}/person/initMultiUpload?params={B3_AES_HEX}"

    headers = call["headers"]
    assert headers["SessionKey"] == "SK123"
    assert headers["X-Request-Date"] == "1700000000000"
    assert headers["PkId"] == "PK-TEST-1"
    assert headers["Signature"] == UPLOAD_REQUEST_SIGNATURE_HEX

    encrypt_seed = _decrypt_encryption_text(headers["EncryptionText"])
    assert encrypt_seed == b"0123456789abcdef"
    # 独立用标准库重算 signText：字段顺序 + HMAC key = encryptSeed（而非 aesKey）。
    expected_sign_text = (
        "SessionKey=SK123&Operate=GET&RequestURI=/person/initMultiUpload"
        f"&Date={headers['X-Request-Date']}&params={B3_AES_HEX}"
    )
    assert headers["Signature"] == hmac.new(
        encrypt_seed, expected_sign_text.encode("utf-8"), hashlib.sha1
    ).hexdigest()


# ── 6) UUID 约定：X-Request-ID 带横线 / encryptSeed 无横线 ────────────────

_DASHED_UUID_V4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_NO_DASH_HEX_16_TO_31 = re.compile(r"^[0-9a-f]{16,31}$")


def test_upload_request_uuid_conventions(monkeypatch):
    """§3.5：``X-Request-ID = randomUUID()``（带横线）；``encryptSeed = uuidNoDash().slice(16..31)``。"""
    monkeypatch.setattr(cu, "now_ms", lambda: 1700000000123)
    session = _RecordingSession(lambda call: _FakeResponse(200, {"code": "SUCCESS"}))
    _run(
        cu.upload_request(
            session,
            cookie="c",
            access_token="a",
            session_key="SK",
            rsa={"pub_key": B4_SPKI_B64, "pk_id": "K"},
            uri="/person/getMultiUploadUrls",
            form={"partInfo": "1-abc", "uploadFileId": "UF"},
        )
    )
    call = session.calls[0]
    headers = call["headers"]

    assert _DASHED_UUID_V4.fullmatch(headers["X-Request-ID"]), headers["X-Request-ID"]

    encrypt_seed = _decrypt_encryption_text(headers["EncryptionText"]).decode("ascii")
    assert _NO_DASH_HEX_16_TO_31.fullmatch(encrypt_seed), encrypt_seed
    assert "-" not in encrypt_seed
    # 两个随机源独立：seed 不是 X-Request-ID 去横线后的结果。
    assert encrypt_seed != headers["X-Request-ID"].replace("-", "")

    # Signature 用完整 encryptSeed 作 HMAC key；独立用标准库按协议字段顺序重算。
    params_hex = urlsplit(call["url"]).query.removeprefix("params=")
    expected_text = (
        "SessionKey=SK&Operate=GET&RequestURI=/person/getMultiUploadUrls"
        f"&Date=1700000000123&params={params_hex}"
    )
    assert headers["Signature"] == hmac.new(
        encrypt_seed.encode("ascii"), expected_text.encode("utf-8"), hashlib.sha1
    ).hexdigest()


# ── 7) uploadRequest 业务码：只认严格 SUCCESS ────────────────────────────


@pytest.mark.parametrize("code", ["0", "success", "SUCCESSX", "200", ""])
def test_upload_request_rejects_non_strict_success_codes(monkeypatch, code):
    """上传域业务码必须严格 ``"SUCCESS"``；openapi 的 ``0/success`` 宽松集合不能混用（§13-4）。"""
    monkeypatch.setattr(cu, "rsa_encrypt_base64", lambda text, pub_key: "rsa")
    session = _RecordingSession(lambda call: _FakeResponse(200, {"code": code, "msg": "denied"}))
    with pytest.raises(cu.CloudUploadError) as excinfo:
        _run(
            cu.upload_request(
                session,
                cookie="c",
                access_token="a",
                session_key="s",
                rsa={"pub_key": "P", "pk_id": "K"},
                uri="/person/initMultiUpload",
                form={"a": "1"},
            )
        )
    assert "上传接口业务失败" in str(excinfo.value)


# ── 8) sliceMd5 / 分片大小：固定向量与 1 MiB 下限 ─────────────────────────


def test_upload_file_slices_slice_md5_fixed_vector(tmp_path, monkeypatch):
    """附录 B.5：两片（1 MiB 全 0 + 1 字节 0x00）的 fileMd5 / sliceMd5 / partInfo 固定向量。"""
    file_bytes = b"\x00" * B5_CHUNK_SIZE + b"\x00"
    local_file = tmp_path / "b5.bin"
    local_file.write_bytes(file_bytes)

    calls, fake_upload_request = _make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    session = _RecordingSession(lambda call: _FakeResponse(200, text=""))
    result = _run(
        cu.upload_file_slices(
            session,
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="-11",
            remote_name="b5.bin",
            slice_size=B5_CHUNK_SIZE,
        )
    )
    assert result["chunk_count"] == 2
    assert result["file_size"] == B5_CHUNK_SIZE + 1
    assert [item["uri"] for item in calls] == [
        "/person/initMultiUpload",
        "/person/getMultiUploadUrls",
        "/person/getMultiUploadUrls",
        "/person/commitMultiUploadFile",
    ]

    init_form = calls[0]["form"]
    assert init_form["fileSize"] == str(B5_CHUNK_SIZE + 1)
    assert init_form["sliceSize"] == str(B5_CHUNK_SIZE)

    part_forms = [calls[1]["form"], calls[2]["form"]]
    assert part_forms[0]["partInfo"] == f"1-{B5_CHUNK1_MD5_B64}"
    assert part_forms[1]["partInfo"] == f"2-{B5_CHUNK2_MD5_B64}"
    # 分片 MD5 大写 hex 固定值，保证与 partInfo 的 base64 是同一份 digest。
    assert base64.b64encode(bytes.fromhex(B5_CHUNK1_MD5_UPPER)).decode() == B5_CHUNK1_MD5_B64
    assert base64.b64encode(bytes.fromhex(B5_CHUNK2_MD5_UPPER)).decode() == B5_CHUNK2_MD5_B64

    commit_form = calls[3]["form"]
    assert commit_form["fileMd5"] == B5_FILE_MD5
    assert commit_form["sliceMd5"] == B5_SLICE_MD5
    assert commit_form["sliceMd5"] != commit_form["fileMd5"]
    assert commit_form["uploadFileId"] == "UPLOAD-1"
    assert commit_form["opertype"] == "3"

    # 规则回归护栏：多分片 sliceMd5 必须是「大写 hex 以 \n 连接后再 MD5」；
    # 若误用小写 hex，哈希会变成反例常量。
    lower_join = "\n".join(
        hashlib.md5(chunk).hexdigest() for chunk in (file_bytes[:B5_CHUNK_SIZE], file_bytes[B5_CHUNK_SIZE:])
    )
    assert hashlib.md5(lower_join.encode("utf-8")).hexdigest() == B5_SLICE_MD5_IF_LOWERCASE
    assert commit_form["sliceMd5"] != B5_SLICE_MD5_IF_LOWERCASE

    # PUT 顺序与分片字节：先 1 MiB 再 1 字节。
    assert [call["data"] for call in session.calls] == [
        file_bytes[:B5_CHUNK_SIZE],
        file_bytes[B5_CHUNK_SIZE:],
    ]


def test_upload_file_slices_enforces_one_mib_slice_floor(tmp_path, monkeypatch):
    """§5.6：实际 chunkSize = max(1 MiB, sliceSize)，initMultiUpload 的 sliceSize 用抬升值。"""
    local_file = tmp_path / "small.7z"
    local_file.write_bytes(b"0123456789")
    calls, fake_upload_request = _make_upload_request_recorder()
    monkeypatch.setattr(cu, "upload_request", fake_upload_request)
    session = _RecordingSession(lambda call: _FakeResponse(200, text=""))
    result = _run(
        cu.upload_file_slices(
            session,
            cookie="c",
            access_token="a",
            session_key="s",
            rsa={"pub_key": "P", "pk_id": "K"},
            local_file_path=str(local_file),
            parent_folder_id="F",
            slice_size=4,
        )
    )
    assert result["chunk_count"] == 1
    assert calls[0]["form"]["sliceSize"] == str(1024 * 1024)


# ── 9) 错误语义：ensureSuccessPayload 取值顺序 / run_action 信封 ──────────


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        pytest.param({"res_code": "0", "code": "E1"}, "", id="res_code-first"),
        pytest.param({"res_code": None, "code": "E1"}, "listFiles 失败 code=E1", id="none-skips-to-code"),
        pytest.param({"res_code": None, "resCode": "SUCCESS", "errorCode": "E1"}, "", id="resCode-before-errorCode"),
        pytest.param({"code": "0", "errorCode": "E1"}, "", id="code-before-errorCode"),
    ],
)
def test_ensure_success_payload_uses_null_coalescing_code_chain(payload, expected_error):
    """业务码按 ``res_code ?? resCode ?? code ?? errorCode`` 取第一个「存在且非 null」的值。"""
    if expected_error:
        with pytest.raises(cu.CloudUploadError) as excinfo:
            cu.ensure_success_payload(payload, "listFiles")
        assert str(excinfo.value) == expected_error
    else:
        assert cu.ensure_success_payload(payload, "listFiles") is None


@pytest.mark.parametrize(
    ("exception", "expected_type", "expected_message"),
    [
        pytest.param(cu.CloudUploadError("boom\nline2"), "CloudUploadError", "boom\\nline2", id="cloud-upload-error"),
        pytest.param(ValueError("bad value"), "ValueError", "bad value", id="value-error"),
        pytest.param(TimeoutError("timed out"), "TimeoutError", "timed out", id="timeout-error"),
    ],
)
def test_run_action_error_envelope_for_any_exception(monkeypatch, exception, expected_type, expected_message):
    """与 Node CLI 对齐的失败信封：任何异常都转 dict、单行短文本、error_type 用类名、可 JSON 序列化。"""

    async def fake_upload(payload, *, session=None, timeout_seconds=None):
        raise exception

    monkeypatch.setattr(cu, "run_upload", fake_upload)
    envelope = _run(cu.run_action({"action": "upload"}))

    assert set(envelope) == {"ok", "error", "diagnostics"}
    assert envelope["ok"] is False
    assert envelope["error"] == expected_message
    assert envelope["diagnostics"] == {"error_type": expected_type, "message": expected_message}
    # 子进程契约：信封必须能原样 JSON 往返（stdin/stdout 一行 JSON）。
    assert json.loads(json.dumps(envelope, ensure_ascii=False)) == envelope


def test_cloud_upload_error_matches_tianyi_api_error_shape():
    """``CloudUploadError`` 与 ``TianyiApiError`` 同构：RuntimeError + 独立 diagnostics 默认值。"""
    error = cu.CloudUploadError("boom")
    assert isinstance(error, RuntimeError)
    assert str(error) == "boom"
    assert error.diagnostics == {}

    detailed = cu.CloudUploadError("bad", diagnostics={"stage": "upload"})
    assert detailed.diagnostics == {"stage": "upload"}

    first = cu.CloudUploadError("a")
    first.diagnostics["mutated"] = True
    assert cu.CloudUploadError("b").diagnostics == {}


# ── 10) 无 Node 契约：静态依赖面 + PATH 清空子进程导入 ────────────────────


def _module_ast() -> ast.Module:
    return ast.parse(Path(cu.__file__).read_text(encoding="utf-8"))


def _imported_module_names(tree: ast.Module, *, top_level_only: bool) -> set:
    nodes: Iterable[ast.AST] = tree.body if top_level_only else ast.walk(tree)
    names = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_orchestration_module_imports_only_stdlib_aiohttp_and_cloud_crypto():
    """顶层依赖契约：标准库 + aiohttp，且加密原语必须来自 cloud_crypto（不得内联/新增三方库）。"""
    top_level = _imported_module_names(_module_ast(), top_level_only=True)
    third_party = top_level - set(sys.stdlib_module_names)
    assert third_party <= {"aiohttp", "cloud_crypto"}, f"出现未预期的第三方顶层 import: {sorted(third_party)}"
    assert "cloud_crypto" in top_level


def test_orchestration_module_has_no_node_subprocess_dependency():
    """静态保证：不 import subprocess/shutil，也不在顶层 import tianyi_client（Node 兜底留在集成层）。"""
    tree = _module_ast()
    all_imports = _imported_module_names(tree, top_level_only=False)
    assert "subprocess" not in all_imports
    assert "shutil" not in all_imports
    # tianyi_client（含 decky 依赖）只允许函数内延迟导入，顶层导入会破坏无 Node/无 Decky 独立性。
    assert "tianyi_client" not in _imported_module_names(tree, top_level_only=True)


_NO_NODE_CHILD_SCRIPT = "\n".join(
    [
        "import asyncio, json, sys",
        "import cloud_crypto",
        "aiohttp_loaded_by_cloud_crypto = 'aiohttp' in sys.modules",
        "import tianyi_cloud_upload as cloud_upload",
        "bogus = asyncio.run(cloud_upload.run_action({'action': 'bogus'}))",
        "missing = asyncio.run(cloud_upload.run_action({}))",
        "print(json.dumps({",
        "    'cloud_crypto_loaded': 'cloud_crypto' in sys.modules,",
        "    'cloud_upload_loaded': 'tianyi_cloud_upload' in sys.modules,",
        "    'tianyi_client_loaded': 'tianyi_client' in sys.modules,",
        "    'aiohttp_loaded_by_cloud_crypto': aiohttp_loaded_by_cloud_crypto,",
        "    'bogus_ok': bogus.get('ok'),",
        "    'bogus_error_type': (bogus.get('diagnostics') or {}).get('error_type'),",
        "    'missing_ok': missing.get('ok'),",
        "    'missing_error_type': (missing.get('diagnostics') or {}).get('error_type'),",
        "    'missing_error': missing.get('error'),",
        "}))",
    ]
)


def _no_node_child_env() -> Dict[str, str]:
    """构造「找不到 node」的子进程环境：PATH 清空 + FREEDECKCY_NODE_BIN 指向不存在路径。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"PATH", "FREEDECKCY_NODE_BIN"}
    }
    env["PATH"] = ""
    env["FREEDECKCY_NODE_BIN"] = str(REPO_ROOT / "definitely-missing-node-binary")
    python_paths = [str(PY_MODULES_DIR)]
    if os.environ.get("PYTHONPATH"):
        python_paths.append(os.environ["PYTHONPATH"])
    if (REPO_ROOT / ".pydeps").is_dir():
        python_paths.append(str(REPO_ROOT / ".pydeps"))
    env["PYTHONPATH"] = os.pathsep.join(python_paths)
    return env


def test_import_and_orchestrate_without_node_runtime():
    """无 node 环境下：模块可导入、cloud_crypto 不拉 aiohttp、run_action 仍返回 JSON 信封。"""
    completed = subprocess.run(
        [sys.executable, "-c", _NO_NODE_CHILD_SCRIPT],
        cwd=str(REPO_ROOT),
        env=_no_node_child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, f"stdout={completed.stdout!r} stderr={completed.stderr!r}"
    result = json.loads(completed.stdout.strip().splitlines()[-1])

    assert result["cloud_crypto_loaded"] is True
    assert result["cloud_upload_loaded"] is True
    assert result["tianyi_client_loaded"] is False, "顶层不应 import 集成层（会拉 decky）"
    assert result["aiohttp_loaded_by_cloud_crypto"] is False, "cloud_crypto 必须保持纯标准库"
    assert result["bogus_ok"] is False
    assert result["bogus_error_type"] == "CloudUploadError"
    assert result["missing_ok"] is False
    assert result["missing_error_type"] == "CloudUploadError"
    assert result["missing_error"] == "缺少 cookie"
