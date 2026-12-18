"""天翼云盘上传协议密码学原语的纯标准库实现（AES-128-ECB / RSA / MD5 / HMAC-SHA1）。

背景
----
云存档上传此前只能委托 ``py_modules/node_fallback/tianyi_cloud_upload.js``（Node 子进程）完成，
因为该协议依赖 Node ``crypto`` 模块的若干原语：

* ``aesEncryptHex``：AES-128-ECB + PKCS#7，用来加密 ``initMultiUpload`` 等的表单参数；
* ``rsaEncryptBase64``：RSAES-PKCS1-v1_5，用来加密 AES 种子（``EncryptionText`` 头）；
* ``md5Signature``：天翼开放平台 MD5 签名；``hmacSha1Hex``：上传接口 HMAC-SHA1 签名；
* ``uuidNoDash``：32 位无横线 UUID（``X-Request-ID`` / 随机种子）。

本模块用 Python 标准库把这些原语 1:1 复刻出来，供纯 Python 上传实现使用；
Node 版本保留为兜底路径。仅依赖 base64 / hashlib / hmac / os / uuid，
无第三方依赖、无网络、无文件 I/O。只做加密/签名，不做解密（协议不需要）。

公开 API（上传模块依赖，保持稳定）
----------------------------------
* :func:`aes_128_ecb_encrypt_hex` —— AES-128-ECB + PKCS#7，输出小写 hex；
* :func:`rsa_encrypt_base64` —— RSA PKCS#1 v1.5 公钥加密，输出标准 base64；
* :func:`md5_hex` —— MD5 小写 hex；
* :func:`md5_signature` —— 复刻 JS ``md5Signature``（过滤 None、JavaScript 排序、``k=v&...``）；
* :func:`hmac_sha1_hex` —— HMAC-SHA1 小写 hex，参数顺序 ``(text, key)`` 与 JS 一致；
* :func:`uuid_no_dash` —— 32 位小写 hex 的随机 UUID。

与 JS 语义的对齐点
------------------
* 输入字符串一律按 UTF-8 编码（等价 ``Buffer.from(String(x), "utf8")``）；
* AES key 必须是 16 字节（Node ``createCipheriv("aes-128-ecb")`` 同样限制）；
* PKCS#7 永远填充：明文长度是块整数倍时追加一整块 ``0x10``（与 Node 自动填充一致）；
* RSA 公钥接受 SubjectPublicKeyInfo DER 的 base64（天翼 ``pubKey`` 的原始形态），
  也接受带 PEM 头尾或夹杂换行/空白的写法；每次加密使用随机非零填充；
* ``md5_signature`` 的 key 排序复刻 JS ``localeCompare``（主排序忽略大小写），
  不能用 Python 默认 ``sorted()`` 的码点序替代，否则与 Node 兜底路径的签名不一致。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import uuid
from typing import Any, Mapping, Optional, Tuple, Union

__all__ = [
    "aes_128_ecb_encrypt_hex",
    "rsa_encrypt_base64",
    "md5_hex",
    "md5_signature",
    "hmac_sha1_hex",
    "uuid_no_dash",
]

_BytesLike = Union[str, bytes, bytearray]

_AES_BLOCK_SIZE = 16
_AES_KEY_SIZE = 16
_RSA_PKCS1_V15_MIN_PADDING = 11  # 0x00 0x02 || PS(>=8) || 0x00 的最小开销


# ── 通用工具 ────────────────────────────────────────────────────────────────


def _as_bytes(value: _BytesLike, name: str = "value") -> bytes:
    """把 str/bytes 转成字节；str 按 UTF-8 编码（与 JS 的 Buffer.from(String(x), 'utf8') 一致）。"""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    raise TypeError(f"{name} 必须是 str 或 bytes，收到 {type(value).__name__}")


def _js_value_text(value: Any) -> str:
    """复刻 JS 模板字符串 ``${value}`` / ``String(value)`` 的常见标量行为。"""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        # JS 里 true/false 是小写，Python 的 str(True) 是 "True"，这里对齐 JS。
        return "true" if value else "false"
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


# ── MD5 / HMAC-SHA1 / UUID ─────────────────────────────────────────────────


def md5_hex(text: _BytesLike) -> str:
    """计算 MD5，返回小写十六进制（等价 JS ``crypto.createHash('md5').update(text, 'utf8').digest('hex')``）。

    :param text: 待哈希内容；str 按 UTF-8 编码，bytes 原样使用。
    :return: 32 位小写 hex 字符串。
    """
    return hashlib.md5(_as_bytes(text, "text")).hexdigest()


def md5_signature(params: Optional[Mapping[str, Any]]) -> str:
    """复刻 JS ``md5Signature(params)`` 的天翼开放平台签名。

    行为与 ``py_modules/node_fallback/tianyi_cloud_upload.js`` 完全一致：

    1. 丢弃值为 ``null``/``undefined`` 的项（Python 对应 ``None``；空串 ``""`` 保留）；
    2. 按参数名的 JavaScript ``localeCompare`` 顺序排序（忽略大小写的主排序，
       与 Python ``sorted()`` 的码点序不同，例如 ``Timestamp`` 排在 ``fileId`` 之后）；
    3. 拼成 ``k=v&k=v``（值按 JS 字符串化规则，bool 为 ``true``/``false``）；
    4. 对拼接结果取 :func:`md5_hex`。

    :param params: 参与签名的参数字典（如 ``{"Timestamp": ts, "AppKey": APP_KEY, ...}``）。
    :return: 32 位小写 hex 签名。
    :raises TypeError: ``params`` 不是 Mapping/None。

    >>> md5_signature({"Timestamp": "1", "fileId": "2", "AccessToken": "3"})
    # 签名文本为 "AccessToken=3&fileId=2&Timestamp=1" 的 MD5
    """
    entries = []
    if params is not None:
        try:
            raw_items = params.items()
        except AttributeError as exc:
            raise TypeError("md5_signature 需要 dict / Mapping 参数") from exc
        entries = [(str(key), value) for key, value in raw_items if value is not None]
    entries.sort(key=lambda item: _js_locale_sort_key(item[0]))
    sign_text = "&".join(f"{key}={_js_value_text(value)}" for key, value in entries)
    return md5_hex(sign_text)


def _js_locale_sort_key(name: str) -> Tuple[str, Tuple[int, ...], str]:
    """模拟 JavaScript ``String.prototype.localeCompare`` 对 ASCII 参数名的排序。

    ICU 默认 collation 分多层比较：primary 忽略大小写，tertiary 才区分大小写且
    小写在前。天翼签名参数名只含 ASCII 字母/数字，因此用下面三元组即可等价：

    * ``primary``：逐字符小写后的字符串（忽略大小写的主排序）；
    * ``case_bits``：每个字符是否大写（0=小写/数字，1=大写），仅 primary 相等时生效；
    * ``name``：原串兜底，保证稳定排序。

    注意：ICU 对 ``_ - .`` 等标点的排序与码点序不同；签名参数名不包含这类字符，
    这里不做模拟以保持实现简单。
    """
    lowered = []
    case_bits = []
    for char in name:
        low = char.lower()
        lowered.append(low)
        case_bits.append(1 if char != low else 0)
    return ("".join(lowered), tuple(case_bits), name)


def hmac_sha1_hex(text: _BytesLike, key: _BytesLike) -> str:
    """计算 HMAC-SHA1，返回小写十六进制（等价 JS ``hmacSha1Hex(text, key)``）。

    注意参数顺序与 JS 一致：第一个是文本，第二个是 key（Node 的 ``createHmac``
    构造时先传 key，但封装函数 ``hmacSha1Hex(text, key)`` 的对外参数是 text 在前）。

    :param text: 待签名文本；str 按 UTF-8 编码，bytes 原样使用。
    :param key: 密钥；str 按 UTF-8 编码，bytes 原样使用（RFC 2202 向量需要二进制 key）。
    :return: 40 位小写 hex 字符串。
    """
    return hmac.new(
        _as_bytes(key, "key"),
        _as_bytes(text, "text"),
        hashlib.sha1,
    ).hexdigest()


def uuid_no_dash() -> str:
    """返回 32 位小写十六进制 UUID（等价 JS ``crypto.randomUUID().replace(/-/g, '')``）。"""
    return uuid.uuid4().hex


# ── AES-128-ECB（仅加密） ───────────────────────────────────────────────────
#
# 纯 Python 实现，只保留加密方向（协议只加密），因此没有逆 S-box / 逆 MixColumns。
# 状态按列优先存放：state[row + 4 * col] 对应输入块的第 row + 4 * col 字节，
# 与 AES 标准的字节到状态映射一致。

_SBOX = bytes(
    (
        0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
        0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
        0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
        0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
        0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
        0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
        0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
        0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
        0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
        0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
        0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
        0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
        0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
        0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
        0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
        0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
    )
)
assert len(_SBOX) == 256


def _xtime(value: int) -> int:
    """GF(2^8) 上乘 2（AES 的 x 乘法，模多项式 0x11B）。"""
    value <<= 1
    return (value ^ 0x1B) & 0xFF if value & 0x100 else value


def _pkcs7_pad(data: bytes) -> bytes:
    """PKCS#7 填充（总是追加 1..16 字节，块对齐时追加整块 0x10）。"""
    pad_len = _AES_BLOCK_SIZE - (len(data) % _AES_BLOCK_SIZE)
    return data + bytes((pad_len,)) * pad_len


def _expand_aes128_key(key: bytes) -> Tuple[bytes, ...]:
    """AES-128 密钥扩展，返回 11 个 16 字节轮密钥（第 0 轮 + 第 1..10 轮）。"""
    words = [list(key[index:index + 4]) for index in range(0, _AES_KEY_SIZE, 4)]
    rcon = 1
    for index in range(4, 44):
        temp = list(words[index - 1])
        if index % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[byte] for byte in temp]
            temp[0] ^= rcon
            rcon = _xtime(rcon)
        words.append([left ^ right for left, right in zip(words[index - 4], temp)])
    rounds = []
    for round_index in range(11):
        block = bytes(
            byte
            for word in words[round_index * 4:(round_index + 1) * 4]
            for byte in word
        )
        rounds.append(block)
    return tuple(rounds)


def _shift_rows(state: list[int]) -> list[int]:
    """AES ShiftRows（状态按列优先存放：下标 = row + 4 * col）。"""
    shifted = list(state)
    for row in range(1, 4):
        for col in range(4):
            shifted[row + 4 * col] = state[row + 4 * ((col + row) % 4)]
    return shifted


def _mix_columns(state: list[int]) -> list[int]:
    """AES MixColumns（每列做 GF(2^8) 矩阵乘法）。"""
    for col in range(4):
        index = 4 * col
        a0, a1, a2, a3 = state[index], state[index + 1], state[index + 2], state[index + 3]
        x0, x1, x2, x3 = _xtime(a0), _xtime(a1), _xtime(a2), _xtime(a3)
        state[index] = x0 ^ x1 ^ a1 ^ a2 ^ a3
        state[index + 1] = a0 ^ x1 ^ x2 ^ a2 ^ a3
        state[index + 2] = a0 ^ a1 ^ x2 ^ x3 ^ a3
        state[index + 3] = x0 ^ a0 ^ a1 ^ a2 ^ x3
    return state


def _aes128_encrypt_block(block: bytes, round_keys: Tuple[bytes, ...]) -> bytes:
    """加密单个 16 字节块（10 轮 AES-128）。"""
    state = [byte ^ round_keys[0][index] for index, byte in enumerate(block)]
    for round_index in range(1, 10):
        state = [_SBOX[byte] for byte in state]
        state = _shift_rows(state)
        state = _mix_columns(state)
        round_key = round_keys[round_index]
        state = [byte ^ round_key[index] for index, byte in enumerate(state)]
    state = [_SBOX[byte] for byte in state]
    state = _shift_rows(state)
    round_key = round_keys[10]
    return bytes(byte ^ round_key[index] for index, byte in enumerate(state))


def aes_128_ecb_encrypt_hex(data: _BytesLike, key: _BytesLike) -> str:
    """AES-128-ECB 加密（PKCS#7 填充），输出小写十六进制。

    等价 JS ``aesEncryptHex(data, key16)``：输入按 UTF-8 编码、无 IV、自动填充。

    :param data: 明文；str 按 UTF-8 编码，bytes 原样使用（仅加密方向）。
    :param key: 16 字节密钥；str 按 UTF-8 编码后必须恰好 16 字节。
    :return: 小写 hex 密文（长度一定是 32 的整数倍）。
    :raises ValueError: key 不是 16 字节。
    :raises TypeError: data/key 类型非法。
    """
    key_bytes = _as_bytes(key, "key")
    if len(key_bytes) != _AES_KEY_SIZE:
        raise ValueError(
            f"AES-128 key 必须为 16 字节（UTF-8 编码后），实际 {len(key_bytes)} 字节",
        )
    padded = _pkcs7_pad(_as_bytes(data, "data"))
    round_keys = _expand_aes128_key(key_bytes)
    encrypted = bytearray()
    for offset in range(0, len(padded), _AES_BLOCK_SIZE):
        encrypted += _aes128_encrypt_block(padded[offset:offset + _AES_BLOCK_SIZE], round_keys)
    return bytes(encrypted).hex()


# ── RSA（PKCS#1 v1.5 公钥加密） ─────────────────────────────────────────────
#
# 天翼 generateRsaKey.action 返回的 pubKey 是 SubjectPublicKeyInfo DER 的 base64：
#   SEQUENCE {
#       SEQUENCE { OID 1.2.840.113549.1.1.1, NULL },  -- rsaEncryption
#       BIT STRING { 0x00, SEQUENCE { INTEGER n, INTEGER e } }
#   }
# 这里带一个最小 DER TLV 解析器，并兼容直接给 PKCS#1 RSAPublicKey 的形式。

_TAG_INTEGER = 0x02
_TAG_BIT_STRING = 0x03
_TAG_OID = 0x06
_TAG_SEQUENCE = 0x30
_RSA_ENCRYPTION_OID = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1


def _read_der_tlv(data: bytes, offset: int) -> Tuple[int, bytes, int]:
    """读取一个 DER TLV，返回 ``(tag, value, next_offset)``；只支持定长编码。"""
    if offset >= len(data):
        raise ValueError("DER 数据不完整：缺少 tag")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise ValueError("DER 数据不完整：缺少 length")
    first = data[offset]
    offset += 1
    if first < 0x80:
        length = first
    elif first == 0x80:
        raise ValueError("DER 不支持不定长编码")
    else:
        count = first & 0x7F
        if count > 4:
            raise ValueError("DER 长度字段过长")
        if offset + count > len(data):
            raise ValueError("DER 数据不完整：length 字段被截断")
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    if offset + length > len(data):
        raise ValueError("DER 数据不完整：内容被截断")
    return tag, data[offset:offset + length], offset + length


def _decode_public_key_der(pub_key_b64: _BytesLike) -> bytes:
    """把天翼 ``pubKey``（base64 文本，可含 PEM 头尾/换行）解码成 DER 字节。"""
    if isinstance(pub_key_b64, (bytes, bytearray)):
        text = bytes(pub_key_b64).decode("ascii", "ignore")
    elif isinstance(pub_key_b64, str):
        text = pub_key_b64
    else:
        raise TypeError(f"pub_key_b64 必须是 str 或 bytes，收到 {type(pub_key_b64).__name__}")
    text = text.strip()
    if not text:
        raise ValueError("RSA 公钥为空")
    # 容忍调用方直接传完整 PEM：去掉 -----BEGIN/END----- 标记行。
    if "-----BEGIN" in text:
        text = "".join(
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("-----")
        )
    text = "".join(text.split())  # 去掉所有空白/换行
    if len(text) % 4:
        text += "=" * (4 - len(text) % 4)  # 容忍省略的 base64 padding
    try:
        return base64.b64decode(text, validate=True)
    except ValueError as exc:  # binascii.Error 是 ValueError 的子类
        raise ValueError("RSA 公钥不是合法的 base64") from exc


def _parse_rsa_public_numbers(sequence_body: bytes) -> Tuple[int, int]:
    """解析 PKCS#1 ``RSAPublicKey ::= SEQUENCE { INTEGER n, INTEGER e }``。"""
    tag_n, bytes_n, offset = _read_der_tlv(sequence_body, 0)
    tag_e, bytes_e, _ = _read_der_tlv(sequence_body, offset)
    if tag_n != _TAG_INTEGER or tag_e != _TAG_INTEGER:
        raise ValueError("RSA 公钥缺少 modulus/exponent INTEGER")
    if not bytes_n or not bytes_e:
        raise ValueError("RSA 公钥的 modulus/exponent 为空")
    return int.from_bytes(bytes_n, "big"), int.from_bytes(bytes_e, "big")


def _parse_rsa_public_key(pub_key_b64: _BytesLike) -> Tuple[int, int]:
    """解析公钥，返回 ``(n, e)``；支持 SPKI（天翼 pubKey）与裸 PKCS#1 两种形态。"""
    der = _decode_public_key_der(pub_key_b64)
    tag, body, _ = _read_der_tlv(der, 0)
    if tag != _TAG_SEQUENCE:
        raise ValueError("RSA 公钥 DER 顶层不是 SEQUENCE")
    first_tag, first_body, first_end = _read_der_tlv(body, 0)
    if first_tag == _TAG_INTEGER:
        # 直接给 PKCS#1 RSAPublicKey 的情况
        n, e = _parse_rsa_public_numbers(body)
    elif first_tag == _TAG_SEQUENCE:
        # SubjectPublicKeyInfo：AlgorithmIdentifier + BIT STRING
        oid_tag, oid, _ = _read_der_tlv(first_body, 0)
        if oid_tag != _TAG_OID:
            raise ValueError("RSA 公钥缺少 algorithm OID")
        if oid != _RSA_ENCRYPTION_OID:
            raise ValueError("公钥不是 RSA（algorithm OID 不匹配）")
        bit_tag, bit_body, _ = _read_der_tlv(body, first_end)
        if bit_tag != _TAG_BIT_STRING:
            raise ValueError("RSA 公钥缺少 BIT STRING")
        if not bit_body or bit_body[0] != 0x00:
            raise ValueError("RSA 公钥 BIT STRING 未按整字节对齐")
        inner_tag, inner_body, _ = _read_der_tlv(bit_body, 1)
        if inner_tag != _TAG_SEQUENCE:
            raise ValueError("RSA 公钥内层不是 SEQUENCE")
        n, e = _parse_rsa_public_numbers(inner_body)
    else:
        raise ValueError("RSA 公钥 DER 结构无法识别")
    if n <= 0:
        raise ValueError("RSA 公钥 modulus 非法")
    if e <= 1 or e % 2 == 0:
        raise ValueError("RSA 公钥 exponent 非法")
    return n, e


def _nonzero_random_bytes(length: int) -> bytes:
    """生成 ``length`` 个非零随机字节（PKCS#1 v1.5 的 PS 要求无 0x00）。"""
    if length <= 0:
        return b""
    result = bytearray()
    while len(result) < length:
        chunk = os.urandom(length - len(result))
        result.extend(byte for byte in chunk if byte != 0)
    return bytes(result)


def _rsa_pkcs1_v15_encrypt(message: bytes, n: int, e: int) -> bytes:
    """按 RSAES-PKCS1-v1_5 加密：``EM = 0x00 || 0x02 || PS || 0x00 || M``。"""
    modulus_bytes = (n.bit_length() + 7) // 8
    max_message = modulus_bytes - _RSA_PKCS1_V15_MIN_PADDING
    if len(message) > max_message:
        raise ValueError(
            f"RSA 明文过长：{len(message)} 字节，密钥 {modulus_bytes * 8} 位最多 {max_message} 字节",
        )
    padding = _nonzero_random_bytes(modulus_bytes - len(message) - 3)
    encoded = b"\x00\x02" + padding + b"\x00" + message
    ciphertext = pow(int.from_bytes(encoded, "big"), e, n)
    return ciphertext.to_bytes(modulus_bytes, "big")


def rsa_encrypt_base64(text: _BytesLike, pub_key_b64: _BytesLike) -> str:
    """RSAES-PKCS1-v1_5 公钥加密，返回标准 base64（等价 JS ``rsaEncryptBase64(text, pubKey)``）。

    :param text: 待加密明文；str 按 UTF-8 编码，bytes 原样使用。
    :param pub_key_b64: 天翼 ``pubKey`` —— SubjectPublicKeyInfo DER 的 base64 文本；
        也接受完整 PEM（带 ``-----BEGIN PUBLIC KEY-----`` 头尾）或含换行/空白的写法。
    :return: 密文的 base64 字符串（长度 = 密钥字节数，每次随机填充）。
    :raises ValueError: 公钥无法解析 / 明文超过 ``密钥字节数 - 11``。
    :raises TypeError: 参数类型非法。
    """
    message = _as_bytes(text, "text")
    n, e = _parse_rsa_public_key(pub_key_b64)
    ciphertext = _rsa_pkcs1_v15_encrypt(message, n, e)
    return base64.b64encode(ciphertext).decode("ascii")
