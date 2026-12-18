"""cloud_crypto 纯 Python 密码学原语测试。

覆盖：
* AES-128-ECB：NIST FIPS-197 / SP 800-38A 已知向量、PKCS#7 填充、与 Node 交叉验证（可选）；
* RSAES-PKCS1-v1_5：测试内本地生成 1024 位密钥对（Miller-Rabin + 模逆），
  构造 SPKI/PKCS#1 DER 公钥，解密校验明文与填充结构；与 Node 双向交叉验证（可选）；
* MD5 / HMAC-SHA1：RFC 1321 / RFC 2202 标准向量；
* md5Signature：JS 兼容的排序/过滤/字符串化语义 + 真实天翼参数向量；
* uuid_no_dash / 模块纯标准库约束。

Node 交叉验证只在 `node` 可用时启用（`FREEDECKCY_NODE_BIN` 或 PATH），
核心断言不依赖 Node。
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

import cloud_crypto


# ── 可选 Node 交叉验证 ─────────────────────────────────────────────────────


def _find_node() -> str | None:
    """解析 node 可执行文件：优先 FREEDECKCY_NODE_BIN，其次系统 PATH。"""
    explicit = os.environ.get("FREEDECKCY_NODE_BIN", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    return shutil.which("node")


NODE_BIN = _find_node()
requires_node = pytest.mark.skipif(
    NODE_BIN is None,
    reason="node 不在 PATH / 未设置 FREEDECKCY_NODE_BIN（可选交叉验证）",
)

_NODE_CRYPTO_SCRIPT = r"""
const crypto = require('crypto');
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));

function md5Hex(text) {
  return crypto.createHash('md5').update(String(text), 'utf8').digest('hex');
}
function md5Signature(params) {
  const entries = Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null);
  entries.sort((a, b) => String(a[0]).localeCompare(String(b[0])));
  return md5Hex(entries.map(([k, v]) => `${k}=${v}`).join('&'));
}
function aesHex(data, key) {
  const cipher = crypto.createCipheriv('aes-128-ecb', Buffer.from(String(key), 'utf8'), null);
  cipher.setAutoPadding(true);
  return Buffer.concat([cipher.update(Buffer.from(String(data), 'utf8')), cipher.final()]).toString('hex');
}
function hmacSha1Hex(text, key) {
  return crypto.createHmac('sha1', Buffer.from(String(key), 'utf8')).update(String(text), 'utf8').digest('hex');
}

let result;
switch (input.op) {
  case 'aes':
    result = aesHex(input.data, input.key);
    break;
  case 'md5':
    result = md5Hex(input.text);
    break;
  case 'hmac':
    result = hmacSha1Hex(input.text, input.key);
    break;
  case 'signature':
    result = md5Signature(input.params);
    break;
  case 'sortKeys':
    result = [...input.keys].sort((a, b) => String(a).localeCompare(String(b)));
    break;
  case 'rsaDecrypt':
    result = crypto
      .privateDecrypt({ key: input.pem, padding: crypto.constants.RSA_PKCS1_PADDING }, Buffer.from(input.ciphertext, 'base64'))
      .toString('base64');
    break;
  case 'rsaEncrypt':
    result = crypto
      .publicEncrypt({ key: input.pem, padding: crypto.constants.RSA_PKCS1_PADDING }, Buffer.from(input.text, 'utf8'))
      .toString('base64');
    break;
  default:
    throw new Error('unknown op: ' + input.op);
}
process.stdout.write(JSON.stringify(result));
"""


def _node_eval(payload: Dict[str, Any]) -> Any:
    """在 Node 里执行一段内置 crypto 脚本，返回 JSON 结果。"""
    proc = subprocess.run(
        [str(NODE_BIN), "-e", _NODE_CRYPTO_SCRIPT],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"node 调用失败: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


# ── 测试内 RSA 密钥对（纯标准库实现） ──────────────────────────────────────

_RSA_ENCRYPTION_OID = bytes.fromhex("2a864886f70d010101")

_SMALL_PRIMES: Tuple[int, ...] = tuple(
    candidate
    for candidate in range(2, 1000)
    if all(candidate % divisor for divisor in range(2, int(candidate ** 0.5) + 1))
)


def _is_probable_prime(candidate: int, rng: random.Random, rounds: int = 24) -> bool:
    """Miller-Rabin 素性测试（测试内密钥生成用，非密码学用途）。"""
    if candidate < 2:
        return False
    for prime in _SMALL_PRIMES:
        if candidate % prime == 0:
            return candidate == prime
    d = candidate - 1
    shifts = 0
    while d % 2 == 0:
        d //= 2
        shifts += 1
    for _ in range(rounds):
        base = rng.randrange(2, candidate - 1)
        value = pow(base, d, candidate)
        if value in (1, candidate - 1):
            continue
        for _ in range(shifts - 1):
            value = pow(value, 2, candidate)
            if value == candidate - 1:
                break
        else:
            return False
    return True


def _generate_prime(bits: int, rng: random.Random) -> int:
    while True:
        candidate = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(candidate, rng):
            return candidate


def _generate_rsa_key(bits: int = 1024, seed: int = 0x189C10D) -> SimpleNamespace:
    """确定性生成 RSA 密钥对（只用标准库）；pytest 断言可复现。"""
    rng = random.Random(seed)
    public_exponent = 65537
    while True:
        p = _generate_prime(bits // 2, rng)
        q = _generate_prime(bits // 2, rng)
        if p == q:
            continue
        modulus = p * q
        if modulus.bit_length() != bits:
            continue
        totient = (p - 1) * (q - 1)
        if math.gcd(public_exponent, totient) != 1:
            continue
        private_exponent = pow(public_exponent, -1, totient)
        return SimpleNamespace(n=modulus, e=public_exponent, d=private_exponent, p=p, q=q)


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes((length,))
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes((0x80 | len(encoded),)) + encoded


def _der(tag: int, value: bytes) -> bytes:
    return bytes((tag,)) + _der_length(len(value)) + value


def _der_integer(value: int) -> bytes:
    if value < 0:
        raise ValueError("DER INTEGER 只支持非负数")
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der(0x02, raw)


def _rsa_public_numbers_der(key: SimpleNamespace) -> bytes:
    return _der(0x30, _der_integer(key.n) + _der_integer(key.e))


def _spki_der(key: SimpleNamespace) -> bytes:
    """构造 SubjectPublicKeyInfo DER（天翼 pubKey 的原始形态）。"""
    algorithm = _der(0x30, _der(0x06, _RSA_ENCRYPTION_OID) + _der(0x05, b""))
    bit_string = _der(0x03, b"\x00" + _rsa_public_numbers_der(key))
    return _der(0x30, algorithm + bit_string)


def _spki_b64(key: SimpleNamespace) -> str:
    return base64.b64encode(_spki_der(key)).decode("ascii")


def _pkcs1_private_der(key: SimpleNamespace) -> bytes:
    """构造 PKCS#1 RSAPrivateKey DER（给 Node 交叉验证用）。"""
    body = b"".join(
        (
            _der_integer(0),
            _der_integer(key.n),
            _der_integer(key.e),
            _der_integer(key.d),
            _der_integer(key.p),
            _der_integer(key.q),
            _der_integer(key.d % (key.p - 1)),
            _der_integer(key.d % (key.q - 1)),
            _der_integer(pow(key.q, -1, key.p)),
        )
    )
    return _der(0x30, body)


def _pem(label: str, der_bytes: bytes) -> str:
    encoded = base64.b64encode(der_bytes).decode("ascii")
    body = "\n".join(encoded[index:index + 64] for index in range(0, len(encoded), 64))
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----"


def _rsa_decrypt_pkcs1_v15(ciphertext: bytes, key: SimpleNamespace) -> bytes:
    """用私钥解密并校验 PKCS#1 v1.5 填充结构，返回原始明文。"""
    modulus_bytes = (key.n.bit_length() + 7) // 8
    encoded = pow(int.from_bytes(ciphertext, "big"), key.d, key.n).to_bytes(modulus_bytes, "big")
    assert encoded[:2] == b"\x00\x02", "EM 必须以 0x00 0x02 开头"
    separator = encoded.index(b"\x00", 2)
    padding = encoded[2:separator]
    assert len(padding) >= 8, "PS 至少 8 字节"
    assert b"\x00" not in padding, "PS 不允许出现 0x00"
    return encoded[separator + 1:]


@pytest.fixture(scope="module")
def rsa_key() -> SimpleNamespace:
    """模块级复用的 1024 位 RSA 测试密钥（生成一次，约百毫秒）。"""
    return _generate_rsa_key()


# ── AES-128-ECB / PKCS#7 ───────────────────────────────────────────────────


def test_aes_fips197_known_vector():
    """FIPS-197 附录 C.1 已知向量（第二块是 PKCS#7 填充块的独立对照值）。"""
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    plaintext = bytes.fromhex("00112233445566778899aabbccddeeff")
    # 第一块 = NIST 密文；空明文时 Node aesEncryptHex 的输出 = 该 key 对 0x10*16 的加密。
    expected = "69c4e0d86a7b0430d8cdb78070b4c55a" "954f64f2e4e86e9eee82d20216684899"
    assert cloud_crypto.aes_128_ecb_encrypt_hex(plaintext, key) == expected


def test_aes_sp800_38a_known_vector():
    """NIST SP 800-38A F.1.1 AES-128-ECB 已知向量（含独立计算的填充块）。"""
    key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    plaintext = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
    expected = "3ad77bb40d7a3660a89ecaf32466ef97" "a254be88e037ddd9d79fb6411c3f9df8"
    assert cloud_crypto.aes_128_ecb_encrypt_hex(plaintext, key) == expected


def test_aes_pkcs7_padding_rule():
    """PKCS#7 永远填充：非对齐补足，整块对齐时追加一整块 0x10。"""
    assert cloud_crypto._pkcs7_pad(b"") == b"\x10" * 16
    assert cloud_crypto._pkcs7_pad(b"hello world") == b"hello world" + b"\x05" * 5
    aligned = b"0123456789abcdef"
    assert cloud_crypto._pkcs7_pad(aligned) == aligned + b"\x10" * 16
    assert cloud_crypto._pkcs7_pad(b"a" * 15) == b"a" * 15 + b"\x01"
    assert cloud_crypto._pkcs7_pad(b"a" * 17) == b"a" * 17 + b"\x0f" * 15


@pytest.mark.parametrize("length", [0, 1, 15, 16, 17, 31, 32, 33, 100])
def test_aes_output_length_is_padded_block_multiple(length):
    ciphertext_hex = cloud_crypto.aes_128_ecb_encrypt_hex("a" * length, "0123456789abcdef")
    ciphertext_bytes = len(ciphertext_hex) // 2
    assert ciphertext_bytes == (length // 16 + 1) * 16
    assert re.fullmatch(r"[0-9a-f]+", ciphertext_hex)


def test_aes_known_string_vectors():
    """JS aesEncryptHex 字符串向量（对照值由 Node v24 生成）。"""
    key = "0123456789abcdef"
    assert cloud_crypto.aes_128_ecb_encrypt_hex("", key) == "377222e061a924c591cd9c27ea163ed4"
    assert cloud_crypto.aes_128_ecb_encrypt_hex("hello world", key) == "8169bed4ef49a8874559c5b200daade7"
    # UTF-8 多字节：一个 12 字节明文补 4 字节到 16。
    assert cloud_crypto.aes_128_ecb_encrypt_hex("天翼云盘", key) == "33bddfaec27ef468e4bee062a60f0c01"
    # 对齐输入产生两块：密文块 + 填充块。
    assert cloud_crypto.aes_128_ecb_encrypt_hex("0123456789abcdef", key) == (
        "72727e881edcfd0100a718687909b565" "377222e061a924c591cd9c27ea163ed4"
    )
    assert cloud_crypto.aes_128_ecb_encrypt_hex(
        "The quick brown fox jumps over the lazy dog", key
    ) == (
        "08eaec72a2775e8a412e92731f4a4a2e"
        "4d8b9161a0f6411f4f7d0970100abbb0"
        "fba1ae2433a9674ca3f58a8f2efdfba9"
    )


def test_aes_accepts_str_and_bytes_equivalently():
    key_text = "0123456789abcdef"
    data_text = "天翼云盘"
    assert cloud_crypto.aes_128_ecb_encrypt_hex(data_text, key_text) == cloud_crypto.aes_128_ecb_encrypt_hex(
        data_text.encode("utf-8"), key_text.encode("utf-8")
    )
    # 16 个可打印 ASCII 字符的 str key 与 bytes key 等价。
    assert cloud_crypto.aes_128_ecb_encrypt_hex("abc", key_text) == cloud_crypto.aes_128_ecb_encrypt_hex(
        b"abc", key_text.encode("utf-8")
    )


@pytest.mark.parametrize("bad_key", ["", "short", "0123456789abcdef0", "0123456789abcde", b"\x00" * 15, b"\x00" * 17])
def test_aes_rejects_non_16_byte_key(bad_key):
    with pytest.raises(ValueError):
        cloud_crypto.aes_128_ecb_encrypt_hex("data", bad_key)


@pytest.mark.parametrize("bad_key", ["天翼云盘天翼云盘天翼云盘"])  # 12 个汉字 = 36 字节
def test_aes_rejects_multibyte_key_not_16_bytes(bad_key):
    with pytest.raises(ValueError):
        cloud_crypto.aes_128_ecb_encrypt_hex("data", bad_key)


def test_aes_rejects_bad_types():
    with pytest.raises(TypeError):
        cloud_crypto.aes_128_ecb_encrypt_hex("data", None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        cloud_crypto.aes_128_ecb_encrypt_hex(123, "0123456789abcdef")  # type: ignore[arg-type]


@requires_node
def test_aes_matches_node():
    cases = [
        ("", "0123456789abcdef"),
        ("hello world", "0123456789abcdef"),
        ("天翼云盘", "0123456789abcdef"),
        ("0123456789abcdef", "fedcba9876543210"),
        ("The quick brown fox jumps over the lazy dog", "0123456789abcdef"),
    ]
    for data, key in cases:
        expected = _node_eval({"op": "aes", "data": data, "key": key})
        assert cloud_crypto.aes_128_ecb_encrypt_hex(data, key) == expected, (data, key)


# ── MD5 / HMAC-SHA1 / UUID ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "d41d8cd98f00b204e9800998ecf8427e"),
        ("a", "0cc175b9c0f1b6a831c399e269772661"),
        ("abc", "900150983cd24fb0d6963f7d28e17f72"),
        ("message digest", "f96b697d7cb7938d525a2f31aaf161d0"),
        ("abcdefghijklmnopqrstuvwxyz", "c3fcd3d76192e4007dfb496cca67e13b"),
        (
            "12345678901234567890123456789012345678901234567890123456789012345678901234567890",
            "57edf4a22be3c955ac49da2e2107b67a",
        ),
        ("天翼云盘", "9726aa80fbcbb1acfcb1f0b9439a4404"),
    ],
)
def test_md5_hex_rfc1321_vectors(text, expected):
    assert cloud_crypto.md5_hex(text) == expected


def test_md5_hex_accepts_bytes():
    assert cloud_crypto.md5_hex(b"abc") == "900150983cd24fb0d6963f7d28e17f72"
    assert cloud_crypto.md5_hex(bytearray(b"abc")) == "900150983cd24fb0d6963f7d28e17f72"


def test_md5_hex_rejects_bad_type():
    with pytest.raises(TypeError):
        cloud_crypto.md5_hex(123)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("key", "text", "expected"),
    [
        # RFC 2202 HMAC-SHA1 测试用例
        (b"\x0b" * 20, b"Hi There", "b617318655057264e28bc0b6fb378c8ef146be00"),
        (b"Jefe", b"what do ya want for nothing?", "effcdf6ae5eb2fa2d27416d5f184df9c259a7c79"),
        (b"\xaa" * 20, b"\xdd" * 50, "125d7342b9ac11cd91a39af48aa17b4f63f175d3"),
        (
            b"\xaa" * 80,
            b"Test Using Larger Than Block-Size Key - Hash Key First",
            "aa4ae5e15272d00e95705637ce8a3b55ed402112",
        ),
    ],
)
def test_hmac_sha1_rfc2202_vectors(key, text, expected):
    assert cloud_crypto.hmac_sha1_hex(text, key) == expected


def test_hmac_sha1_argument_order_and_text_vectors():
    """对外参数顺序必须是 (text, key)，与 JS hmacSha1Hex(text, key) 一致。"""
    text = "The quick brown fox jumps over the lazy dog"
    assert cloud_crypto.hmac_sha1_hex(text, "key") == "de7c9b85b8b78aa6bc8a7a36f70a90701c9db4d9"
    assert cloud_crypto.hmac_sha1_hex("what do ya want for nothing?", "Jefe") == (
        "effcdf6ae5eb2fa2d27416d5f184df9c259a7c79"
    )
    # 交换参数顺序应得到不同结果（防止实现把参数接反仍自洽）。
    assert cloud_crypto.hmac_sha1_hex("key", text) != cloud_crypto.hmac_sha1_hex(text, "key")
    # str / bytes 等价。
    assert cloud_crypto.hmac_sha1_hex(text, b"key") == cloud_crypto.hmac_sha1_hex(text.encode("utf-8"), b"key")


def test_uuid_no_dash_format_uniqueness():
    values = {cloud_crypto.uuid_no_dash() for _ in range(128)}
    assert len(values) == 128
    for value in values:
        assert re.fullmatch(r"[0-9a-f]{32}", value), value
        assert value[12] == "4", "random UUID 的 version 位应为 4"
        assert value[16] in "89ab", "random UUID 的 variant 位应为 RFC 4122"


# ── md5Signature（JS 兼容语义） ────────────────────────────────────────────


def test_md5_signature_empty_and_none():
    assert cloud_crypto.md5_signature({}) == hashlib.md5(b"").hexdigest()
    assert cloud_crypto.md5_signature(None) == hashlib.md5(b"").hexdigest()
    assert cloud_crypto.md5_signature({"b": None, "a": "1"}) == cloud_crypto.md5_hex("a=1")
    # 空串是合法值，不跳过（JS 里 "" !== null/undefined）。
    assert cloud_crypto.md5_signature({"empty": ""}) == cloud_crypto.md5_hex("empty=")


def test_md5_signature_js_locale_compare_order():
    """localeCompare 是忽略大小写的主排序；Python sorted() 的码点序会产生不同签名。"""
    params = {"Timestamp": "1700000000000", "AccessToken": "tok", "fileId": "42", "dt": "1"}
    expected_text = "AccessToken=tok&dt=1&fileId=42&Timestamp=1700000000000"
    assert cloud_crypto.md5_signature(params) == cloud_crypto.md5_hex(expected_text)
    # 与 Node md5Signature 的对照值完全一致。
    assert cloud_crypto.md5_signature(params) == "f0a65fffdc23b411f08d6f03cf102d06"
    # 反例：码点序（Python 默认 sorted）会得到另一种排法，结果不同。
    codepoint_text = "AccessToken=tok&Timestamp=1700000000000&dt=1&fileId=42"
    assert cloud_crypto.md5_signature(params) != cloud_crypto.md5_hex(codepoint_text)


def test_md5_signature_real_list_files_params():
    """node_fallback/tianyi_cloud_upload.js requestOpenApi(listFiles, GET) 的签名参数（向量由 Node 生成）。"""
    params = {
        "pageSize": "60",
        "pageNum": "1",
        "mediaType": "0",
        "folderId": "-11",
        "iconOption": "5",
        "orderBy": "lastOpTime",
        "descending": "true",
        "Timestamp": "1700000000000",
        "AppKey": "600100422",
    }
    sign_text = (
        "AppKey=600100422&descending=true&folderId=-11&iconOption=5&mediaType=0"
        "&orderBy=lastOpTime&pageNum=1&pageSize=60&Timestamp=1700000000000"
    )
    assert cloud_crypto.md5_signature(params) == cloud_crypto.md5_hex(sign_text)
    assert cloud_crypto.md5_signature(params) == "c2665d29e12481e25c1fa25923f17dd2"


def test_md5_signature_real_create_folder_params():
    """createFolder（POST form）的签名参数（向量由 Node 生成）。"""
    params = {
        "folderName": "freedeckCYCloudSaves",
        "parentFolderId": "-11",
        "Timestamp": "1700000000000",
        "AppKey": "600100422",
    }
    assert cloud_crypto.md5_signature(params) == cloud_crypto.md5_hex(
        "AppKey=600100422&folderName=freedeckCYCloudSaves&parentFolderId=-11&Timestamp=1700000000000"
    )
    assert cloud_crypto.md5_signature(params) == "38479e1c117f857d74a6d4e604acabc7"


def test_md5_signature_value_stringification():
    """值按 JS String() 规则拼接：int 原样、bool 小写、空串保留（向量由 Node 生成）。"""
    assert cloud_crypto.md5_signature({"n": 5, "flag": True, "empty": ""}) == cloud_crypto.md5_hex(
        "empty=&flag=true&n=5"
    )
    assert cloud_crypto.md5_signature({"n": 5, "flag": True, "empty": ""}) == "202c4351e1a707ac7147500b999e7c5b"
    # 仅大小写不同的 key：ICU 小写优先（z 在 Z 之前）。
    assert cloud_crypto.md5_signature({"z": "1", "Z": "2"}) == cloud_crypto.md5_hex("z=1&Z=2")


def test_md5_signature_accepts_mapping_like():
    from collections import OrderedDict

    params = OrderedDict((("Timestamp", "1"), ("AccessToken", "2")))
    assert cloud_crypto.md5_signature(params) == cloud_crypto.md5_hex("AccessToken=2&Timestamp=1")


def test_md5_signature_rejects_non_mapping():
    with pytest.raises(TypeError):
        cloud_crypto.md5_signature(["a", "b"])  # type: ignore[arg-type]


@requires_node
def test_md5_signature_matches_node():
    samples: List[Dict[str, Any]] = [
        {},
        {"a": "1", "b": None},
        {"Timestamp": "1700000000000", "AccessToken": "tok", "fileId": "42", "dt": "1"},
        {
            "pageSize": "60",
            "pageNum": "1",
            "folderId": "-11",
            "Timestamp": "1700000000000",
            "AppKey": "600100422",
        },
        {"z": "1", "Z": "2", "A": "3", "a": "4"},
        {"n": 5, "flag": True, "empty": ""},
    ]
    for params in samples:
        expected = _node_eval({"op": "signature", "params": params})
        assert cloud_crypto.md5_signature(params) == expected, params


@requires_node
def test_js_collation_key_matches_node_order():
    """字母数字 key 的排序应与 Node localeCompare 完全一致（含大小写 tie-break）。"""
    keys = [
        "Timestamp",
        "AppKey",
        "pageSize",
        "folderId",
        "descending",
        "AccessToken",
        "dt",
        "fileId",
        "shareId",
        "mediaType",
        "iconOption",
        "orderBy",
        "pageNum",
        "empty",
        "flag",
        "n",
        "A",
        "a",
        "aa",
        "b",
        "B",
        "x1",
        "X1",
        "fileID",
        "fileId",
    ]
    expected = _node_eval({"op": "sortKeys", "keys": keys})
    actual = sorted(keys, key=cloud_crypto._js_locale_sort_key)
    assert actual == expected


@requires_node
def test_md5_and_hmac_match_node():
    for text in ["", "abc", "天翼云盘", "line1\nline2"]:
        assert cloud_crypto.md5_hex(text) == _node_eval({"op": "md5", "text": text})
    for text, key in [
        ("Hi There", "secret"),
        ("天翼云盘", "种子key"),
        ("", "empty-text"),
    ]:
        assert cloud_crypto.hmac_sha1_hex(text, key) == _node_eval({"op": "hmac", "text": text, "key": key})


# ── RSA PKCS#1 v1.5 ───────────────────────────────────────────────────────


def test_rsa_roundtrip_with_generated_key(rsa_key):
    plaintext = "天翼云盘 cloud save 2026"
    ciphertext_b64 = cloud_crypto.rsa_encrypt_base64(plaintext, _spki_b64(rsa_key))
    ciphertext = base64.b64decode(ciphertext_b64, validate=True)
    assert len(ciphertext) == (rsa_key.n.bit_length() + 7) // 8
    assert _rsa_decrypt_pkcs1_v15(ciphertext, rsa_key) == plaintext.encode("utf-8")


def test_rsa_empty_plaintext_roundtrip(rsa_key):
    ciphertext = base64.b64decode(cloud_crypto.rsa_encrypt_base64("", _spki_b64(rsa_key)), validate=True)
    assert _rsa_decrypt_pkcs1_v15(ciphertext, rsa_key) == b""


def test_rsa_encryption_is_randomized(rsa_key):
    public_key = _spki_b64(rsa_key)
    first = cloud_crypto.rsa_encrypt_base64("same plaintext", public_key)
    second = cloud_crypto.rsa_encrypt_base64("same plaintext", public_key)
    assert first != second
    assert _rsa_decrypt_pkcs1_v15(base64.b64decode(first), rsa_key) == b"same plaintext"
    assert _rsa_decrypt_pkcs1_v15(base64.b64decode(second), rsa_key) == b"same plaintext"


def test_rsa_accepts_pem_and_wrapped_base64(rsa_key):
    """天翼 pubKey 是裸 base64；同时容忍 PEM 头尾、换行、空白与省略的 padding。"""
    der_bytes = _spki_der(rsa_key)
    b64 = base64.b64encode(der_bytes).decode("ascii")
    forms = [
        b64,
        _pem("PUBLIC KEY", der_bytes),
        _pem("PUBLIC KEY", der_bytes).replace("\n", "\r\n"),
        "\n".join(b64[index:index + 64] for index in range(0, len(b64), 64)),
        f"  {b64}  \n",
        b64.rstrip("="),  # 省略 base64 padding
    ]
    for form in forms:
        ciphertext = base64.b64decode(cloud_crypto.rsa_encrypt_base64("pem form", form))
        assert _rsa_decrypt_pkcs1_v15(ciphertext, rsa_key) == b"pem form"


def test_rsa_accepts_raw_pkcs1_public_key(rsa_key):
    """兼容直接给 PKCS#1 RSAPublicKey（非 SPKI）的调用方。"""
    pkcs1 = base64.b64encode(_rsa_public_numbers_der(rsa_key)).decode("ascii")
    ciphertext = base64.b64decode(cloud_crypto.rsa_encrypt_base64("pkcs1 form", pkcs1))
    assert _rsa_decrypt_pkcs1_v15(ciphertext, rsa_key) == b"pkcs1 form"


def test_rsa_max_plaintext_length_boundary(rsa_key):
    modulus_bytes = (rsa_key.n.bit_length() + 7) // 8
    public_key = _spki_b64(rsa_key)
    max_length = modulus_bytes - 11
    for length, should_pass in [(max_length - 1, True), (max_length, True), (max_length + 1, False)]:
        plaintext = bytes(length)
        if should_pass:
            ciphertext = base64.b64decode(cloud_crypto.rsa_encrypt_base64(plaintext, public_key))
            assert _rsa_decrypt_pkcs1_v15(ciphertext, rsa_key) == plaintext
        else:
            with pytest.raises(ValueError):
                cloud_crypto.rsa_encrypt_base64(plaintext, public_key)


def test_rsa_padding_bytes_are_nonzero(rsa_key):
    """PS 必须全部非零，EM = 0x00 0x02 || PS || 0x00 || M。"""
    public_key = _spki_b64(rsa_key)
    for _ in range(8):
        ciphertext = base64.b64decode(cloud_crypto.rsa_encrypt_base64(b"padding check", public_key))
        modulus_bytes = (rsa_key.n.bit_length() + 7) // 8
        encoded = pow(int.from_bytes(ciphertext, "big"), rsa_key.d, rsa_key.n).to_bytes(modulus_bytes, "big")
        assert encoded[:2] == b"\x00\x02"
        separator = encoded.index(b"\x00", 2)
        assert len(encoded[2:separator]) >= 8
        assert b"\x00" not in encoded[2:separator]
        assert encoded[separator + 1:] == b"padding check"


def test_rsa_rejects_invalid_keys():
    bad_keys = [
        "",
        "not-base64!!!",
        "AAAA",  # 合法 base64，但不是 DER SEQUENCE
        base64.b64encode(b"\x30\x03\x02\x01\x00").decode("ascii"),  # INTEGER 0 当 modulus
        base64.b64encode(b"\x31\x00").decode("ascii"),  # 非 SEQUENCE
    ]
    for bad_key in bad_keys:
        with pytest.raises(ValueError):
            cloud_crypto.rsa_encrypt_base64("data", bad_key)
    with pytest.raises(TypeError):
        cloud_crypto.rsa_encrypt_base64("data", None)  # type: ignore[arg-type]


def test_rsa_rejects_non_rsa_and_truncated_der(rsa_key):
    # EC 公钥（OID 1.2.840.10045.2.1）不应被当成 RSA。
    ec_algorithm = _der(0x30, _der(0x06, bytes.fromhex("2a8648ce3d0201")))
    ec_spki = _der(0x30, ec_algorithm + _der(0x03, b"\x00" + b"\x04" + b"\x01" * 64))
    with pytest.raises(ValueError):
        cloud_crypto.rsa_encrypt_base64("data", base64.b64encode(ec_spki).decode("ascii"))
    # 截断的 DER。
    truncated = _spki_der(rsa_key)[:-8]
    with pytest.raises(ValueError):
        cloud_crypto.rsa_encrypt_base64("data", base64.b64encode(truncated).decode("ascii"))


@requires_node
def test_rsa_python_ciphertext_decrypts_in_node(rsa_key):
    """Python 加密 → Node privateDecrypt 得到原明文（跨实现双向验证）。"""
    plaintext = "node cross-check 天翼云盘"
    ciphertext_b64 = cloud_crypto.rsa_encrypt_base64(plaintext, _spki_b64(rsa_key))
    decrypted_b64 = _node_eval(
        {
            "op": "rsaDecrypt",
            "pem": _pem("RSA PRIVATE KEY", _pkcs1_private_der(rsa_key)),
            "ciphertext": ciphertext_b64,
        }
    )
    assert base64.b64decode(decrypted_b64) == plaintext.encode("utf-8")


@requires_node
def test_rsa_node_ciphertext_decrypts_in_python(rsa_key):
    """Node publicEncrypt → Python 私钥解密得到原明文。"""
    ciphertext_b64 = _node_eval(
        {
            "op": "rsaEncrypt",
            "pem": _pem("PUBLIC KEY", _spki_der(rsa_key)),
            "text": "from node",
        }
    )
    assert _rsa_decrypt_pkcs1_v15(base64.b64decode(ciphertext_b64), rsa_key) == b"from node"


# ── 模块约束（纯标准库 / 无反向依赖 / 公开 API 稳定） ──────────────────────


def _module_source() -> str:
    return Path(cloud_crypto.__file__).read_text(encoding="utf-8")


def test_module_has_no_reverse_import_of_orchestration_modules():
    source = _module_source()
    assert "import tianyi_client" not in source
    assert "from tianyi_client" not in source
    assert "tianyi_client.py" not in source


def test_module_only_imports_stdlib():
    """仅允许白名单内的标准库 import（保证 Decky 环境无需第三方包）。"""
    allowed = {"__future__", "base64", "hashlib", "hmac", "os", "uuid", "typing"}
    tree = ast.parse(_module_source())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= allowed, f"出现白名单外的 import: {sorted(imported - allowed)}"


def test_public_api_is_stable():
    expected = {
        "aes_128_ecb_encrypt_hex",
        "rsa_encrypt_base64",
        "md5_hex",
        "md5_signature",
        "hmac_sha1_hex",
        "uuid_no_dash",
    }
    assert set(cloud_crypto.__all__) == expected
    for name in expected:
        assert callable(getattr(cloud_crypto, name))
