"""零第三方依赖 Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID ES256) 引擎。

- 若运行环境已安装 `cryptography`，自动优先使用 OpenSSL C 扩展；
- 否则无缝回退至内置纯 Python 标准库实现（NIST P-256 + HKDF-SHA256 + AES-128-GCM），
  零 pip 依赖即可向 Apple APNs (web.push.apple.com)、Google FCM 与 Mozilla Autopush 投递加密推送。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from cryptography.hazmat.primitives import hashes as _c_hashes
    from cryptography.hazmat.primitives.asymmetric import ec as _c_ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature as _c_decode_dss
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _C_AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding as _C_Enc, PublicFormat as _C_PubFmt

    HAS_CRYPTOGRAPHY = True
except Exception:  # pragma: no cover
    HAS_CRYPTOGRAPHY = False


# ================= Base64URL 编解码 =================
def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    s = text.strip().replace("+", "-").replace("/", "_")
    pad = (-len(s)) % 4
    return base64.urlsafe_b64decode(s + ("=" * pad))


# ================= 纯 Python NIST P-256 (secp256r1) =================
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5


def _p256_is_on_curve(x: int, y: int) -> bool:
    if not (0 <= x < _P256_P and 0 <= y < _P256_P):
        return False
    return (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P == 0


def _jac_double(pt: tuple[int, int, int] | None) -> tuple[int, int, int] | None:
    if pt is None:
        return None
    X1, Y1, Z1 = pt
    if Y1 == 0 or Z1 == 0:
        return None
    p = _P256_P
    Y1_sq = (Y1 * Y1) % p
    S = (4 * X1 * Y1_sq) % p
    Z1_sq = (Z1 * Z1) % p
    # a = -3 专用优化：M = 3 * (X1 - Z1^2) * (X1 + Z1^2)
    M = (3 * (X1 - Z1_sq) * (X1 + Z1_sq)) % p
    X3 = (M * M - 2 * S) % p
    Y3 = (M * (S - X3) - 8 * Y1_sq * Y1_sq) % p
    Z3 = (2 * Y1 * Z1) % p
    return (X3, Y3, Z3)


def _jac_add(
    p1: tuple[int, int, int] | None,
    p2: tuple[int, int, int] | None,
) -> tuple[int, int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    X1, Y1, Z1 = p1
    X2, Y2, Z2 = p2
    p = _P256_P
    Z1_sq = (Z1 * Z1) % p
    Z2_sq = (Z2 * Z2) % p
    U1 = (X1 * Z2_sq) % p
    U2 = (X2 * Z1_sq) % p
    S1 = (Y1 * Z2_sq * Z2) % p
    S2 = (Y2 * Z1_sq * Z1) % p
    if U1 == U2:
        if S1 != S2:
            return None
        return _jac_double(p1)
    H = (U2 - U1) % p
    R = (S2 - S1) % p
    H2 = (H * H) % p
    H3 = (H2 * H) % p
    U1H2 = (U1 * H2) % p
    X3 = (R * R - H3 - 2 * U1H2) % p
    Y3 = (R * (U1H2 - X3) - S1 * H3) % p
    Z3 = (H * Z1 * Z2) % p
    return (X3, Y3, Z3)


def _jac_to_affine(pt: tuple[int, int, int] | None) -> tuple[int, int]:
    if pt is None or pt[2] == 0:
        raise ValueError("椭圆曲线无穷远点")
    X, Y, Z = pt
    p = _P256_P
    z_inv = pow(Z, p - 2, p)
    z_inv2 = (z_inv * z_inv) % p
    return ((X * z_inv2) % p, (Y * z_inv2 * z_inv) % p)


def _p256_mul(k: int, x: int, y: int) -> tuple[int, int]:
    k %= _P256_N
    if k == 0:
        raise ValueError("非法零标量")
    result: tuple[int, int, int] | None = None
    addend: tuple[int, int, int] | None = (x, y, 1)
    while k:
        if k & 1:
            result = _jac_add(result, addend)
        addend = _jac_double(addend)
        k >>= 1
    return _jac_to_affine(result)


def _p256_parse_uncompressed(pub_bytes: bytes) -> tuple[int, int]:
    if len(pub_bytes) != 65 or pub_bytes[0] != 0x04:
        raise ValueError("无效的 P-256 未压缩公钥长度或前缀")
    x = int.from_bytes(pub_bytes[1:33], "big")
    y = int.from_bytes(pub_bytes[33:65], "big")
    if not _p256_is_on_curve(x, y):
        raise ValueError("公钥坐标不在 P-256 曲线上")
    return x, y


def _p256_encode_uncompressed(x: int, y: int) -> bytes:
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def p256_generate_keypair(force_pure_python: bool = False) -> tuple[bytes, bytes]:
    """返回 (private_d_32B, public_uncompressed_65B)。"""
    if HAS_CRYPTOGRAPHY and not force_pure_python:
        priv = _c_ec.generate_private_key(_c_ec.SECP256R1())
        d = priv.private_numbers().private_value.to_bytes(32, "big")
        pub = priv.public_key().public_bytes(_C_Enc.X962, _C_PubFmt.UncompressedPoint)
        return d, pub
    d_int = secrets.randbelow(_P256_N - 1) + 1
    px, py = _p256_mul(d_int, _P256_GX, _P256_GY)
    return d_int.to_bytes(32, "big"), _p256_encode_uncompressed(px, py)


def p256_public_from_private(priv_d: bytes, force_pure_python: bool = False) -> bytes:
    d_int = int.from_bytes(priv_d, "big")
    if not (1 <= d_int < _P256_N):
        raise ValueError("P-256 私钥越界")
    if HAS_CRYPTOGRAPHY and not force_pure_python:
        priv = _c_ec.derive_private_key(d_int, _c_ec.SECP256R1())
        return priv.public_key().public_bytes(_C_Enc.X962, _C_PubFmt.UncompressedPoint)
    px, py = _p256_mul(d_int, _P256_GX, _P256_GY)
    return _p256_encode_uncompressed(px, py)


def p256_ecdh(priv_d: bytes, peer_pub: bytes, force_pure_python: bool = False) -> bytes:
    d_int = int.from_bytes(priv_d, "big")
    if not (1 <= d_int < _P256_N):
        raise ValueError("P-256 私钥越界")
    if HAS_CRYPTOGRAPHY and not force_pure_python:
        priv = _c_ec.derive_private_key(d_int, _c_ec.SECP256R1())
        pub = _c_ec.EllipticCurvePublicKey.from_encoded_point(_c_ec.SECP256R1(), peer_pub)
        return priv.exchange(_c_ec.ECDH(), pub)
    px, py = _p256_parse_uncompressed(peer_pub)
    sx, _ = _p256_mul(d_int, px, py)
    return sx.to_bytes(32, "big")


def p256_ecdsa_sign_raw(priv_d: bytes, message: bytes, force_pure_python: bool = False) -> bytes:
    """返回 JWT ES256 所需的 64 字节原始 r || s 签名。"""
    d_int = int.from_bytes(priv_d, "big")
    if not (1 <= d_int < _P256_N):
        raise ValueError("P-256 私钥越界")
    if HAS_CRYPTOGRAPHY and not force_pure_python:
        priv = _c_ec.derive_private_key(d_int, _c_ec.SECP256R1())
        der_sig = priv.sign(message, _c_ec.ECDSA(_c_hashes.SHA256()))
        r, s = _c_decode_dss(der_sig)
        if s > _P256_N // 2:
            s = _P256_N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(_P256_N - 1) + 1
        rx, _ = _p256_mul(k, _P256_GX, _P256_GY)
        r = rx % _P256_N
        if r == 0:
            continue
        k_inv = pow(k, _P256_N - 2, _P256_N)
        s = (k_inv * (z + r * d_int)) % _P256_N
        if s == 0:
            continue
        if s > _P256_N // 2:
            s = _P256_N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


# ================= 纯 Python FIPS 197 AES-128 + NIST AES-128-GCM =================
_AES_SBOX = (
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
_AES_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _aes128_expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError("AES-128 密钥长度必须为 16 字节")
    rk = list(key)
    for r in range(10):
        t = rk[-4:]
        t = [_AES_SBOX[t[1]] ^ _AES_RCON[r], _AES_SBOX[t[2]], _AES_SBOX[t[3]], _AES_SBOX[t[0]]]
        for i in range(4):
            rk.append(rk[-16] ^ t[i])
        for _ in range(12):
            rk.append(rk[-16] ^ rk[-4])
    return [rk[i : i + 16] for i in range(0, 176, 16)]


def _aes128_encrypt_block(round_keys: list[list[int]], block: bytes) -> bytes:
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    sbox = _AES_SBOX
    for rnd in range(1, 10):
        # SubBytes + ShiftRows
        s = [
            sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]],
            sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]],
            sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]],
            sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]],
        ]
        # MixColumns
        rk = round_keys[rnd]
        out = [0] * 16
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
            t = a0 ^ a1 ^ a2 ^ a3
            out[c] = (a0 ^ t ^ _xtime(a0 ^ a1)) ^ rk[c]
            out[c + 1] = (a1 ^ t ^ _xtime(a1 ^ a2)) ^ rk[c + 1]
            out[c + 2] = (a2 ^ t ^ _xtime(a2 ^ a3)) ^ rk[c + 2]
            out[c + 3] = (a3 ^ t ^ _xtime(a3 ^ a0)) ^ rk[c + 3]
        s = out
    # Final round
    rk = round_keys[10]
    s = [
        sbox[s[0]] ^ rk[0], sbox[s[5]] ^ rk[1], sbox[s[10]] ^ rk[2], sbox[s[15]] ^ rk[3],
        sbox[s[4]] ^ rk[4], sbox[s[9]] ^ rk[5], sbox[s[14]] ^ rk[6], sbox[s[3]] ^ rk[7],
        sbox[s[8]] ^ rk[8], sbox[s[13]] ^ rk[9], sbox[s[2]] ^ rk[10], sbox[s[7]] ^ rk[11],
        sbox[s[12]] ^ rk[12], sbox[s[1]] ^ rk[13], sbox[s[6]] ^ rk[14], sbox[s[11]] ^ rk[15],
    ]
    return bytes(s)


def _gf128_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h_int: int, aad: bytes, ciphertext: bytes) -> int:
    y = 0
    for data in (aad, ciphertext):
        pad_len = (-len(data)) % 16
        padded = data + (b"\x00" * pad_len)
        for off in range(0, len(padded), 16):
            blk = int.from_bytes(padded[off : off + 16], "big")
            y = _gf128_mul(y ^ blk, h_int)
    len_blk = ((len(aad) * 8) << 64) | (len(ciphertext) * 8)
    return _gf128_mul(y ^ len_blk, h_int)


def aes128_gcm_encrypt(
    key: bytes,
    nonce: bytes,
    plaintext: bytes,
    aad: bytes = b"",
    force_pure_python: bool = False,
) -> bytes:
    """返回 ciphertext || tag(16B)。"""
    if len(key) != 16 or len(nonce) != 12:
        raise ValueError("AES-128-GCM 需要 16 字节密钥与 12 字节 Nonce")
    if HAS_CRYPTOGRAPHY and not force_pure_python:
        return _C_AESGCM(key).encrypt(nonce, plaintext, aad or None)

    rks = _aes128_expand_key(key)
    h_int = int.from_bytes(_aes128_encrypt_block(rks, b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    ctr = 2
    ct_parts: list[bytes] = []
    for off in range(0, len(plaintext), 16):
        chunk = plaintext[off : off + 16]
        ks = _aes128_encrypt_block(rks, nonce + struct.pack(">I", ctr))
        ct_parts.append(bytes(a ^ b for a, b in zip(chunk, ks)))
        ctr = (ctr + 1) & 0xFFFFFFFF
    ciphertext = b"".join(ct_parts)
    s_int = _ghash(h_int, aad, ciphertext)
    tag_mask = int.from_bytes(_aes128_encrypt_block(rks, j0), "big")
    tag = (s_int ^ tag_mask).to_bytes(16, "big")
    return ciphertext + tag


# ================= HKDF-SHA256 (RFC 5869) =================
def hkdf_sha256(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(t)
        counter += 1
    return bytes(out[:length])


# ================= RFC 8291 aes128gcm 加密与 RFC 8292 VAPID =================
def encrypt_webpush_aes128gcm(
    payload: bytes,
    ua_public_b64: str,
    auth_secret_b64: str,
    *,
    salt: bytes | None = None,
    as_private_d: bytes | None = None,
    record_size: int = 4096,
    force_pure_python: bool = False,
) -> bytes:
    """按 RFC 8291 (aes128gcm) 加密 Web Push 负载。"""
    ua_pub = b64u_decode(ua_public_b64)
    auth_secret = b64u_decode(auth_secret_b64)
    _p256_parse_uncompressed(ua_pub)
    if len(auth_secret) < 16:
        raise ValueError("无效的 Web Push auth 密钥长度")
    if len(payload) > 3800:
        payload = payload[:3800]

    if as_private_d is None:
        as_priv, as_pub = p256_generate_keypair(force_pure_python=force_pure_python)
    else:
        as_priv = as_private_d
        as_pub = p256_public_from_private(as_priv, force_pure_python=force_pure_python)

    use_salt = salt if salt is not None else secrets.token_bytes(16)
    if len(use_salt) != 16:
        raise ValueError("Salt 必须为 16 字节")

    shared_secret = p256_ecdh(as_priv, ua_pub, force_pure_python=force_pure_python)
    key_info = b"WebPush: info\x00" + ua_pub + as_pub
    ikm = hkdf_sha256(auth_secret, shared_secret, key_info, 32)
    cek = hkdf_sha256(use_salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf_sha256(use_salt, ikm, b"Content-Encoding: nonce\x00", 12)

    # RFC 8188 末尾记录以 0x02 分隔符结束
    padded_plaintext = payload + b"\x02"
    ciphertext = aes128_gcm_encrypt(cek, nonce, padded_plaintext, b"", force_pure_python=force_pure_python)
    header = use_salt + struct.pack(">I", record_size) + bytes([len(as_pub)]) + as_pub
    return header + ciphertext


def build_vapid_auth_header(
    endpoint: str,
    vapid_private_d: bytes,
    vapid_public_bytes: bytes,
    subject: str = "mailto:antigravity-web@users.noreply.github.com",
    ttl_jwt: int = 12 * 3600,
    force_pure_python: bool = False,
) -> str:
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Web Push endpoint 必须为合法 HTTPS 地址")
    aud = f"{parsed.scheme}://{parsed.netloc}"
    hdr = b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims = b64u_encode(
        json.dumps(
            {"aud": aud, "exp": int(time.time()) + ttl_jwt, "sub": subject},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{hdr}.{claims}".encode("ascii")
    sig = p256_ecdsa_sign_raw(vapid_private_d, signing_input, force_pure_python=force_pure_python)
    jwt_token = f"{hdr}.{claims}.{b64u_encode(sig)}"
    return f"vapid t={jwt_token}, k={b64u_encode(vapid_public_bytes)}"


_TRUSTED_PUSH_HOST_SUFFIXES = (
    ".push.apple.com",
    ".googleapis.com",
    ".push.services.mozilla.com",
    ".notify.windows.com",
    ".push.samsungosp.com",
    ".push.opera.com",
)
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NET:
        return False
    return bool(
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def validate_push_endpoint(endpoint: str) -> str:
    """校验推送 endpoint 合法性并阻止 SSRF（仅允许公网 HTTPS 推送目标，兼容 TUN 代理 Fake-IP）。"""
    ep = str(endpoint or "").strip()
    if not ep or len(ep) > 2048:
        raise ValueError("推送 endpoint 长度不合法")
    parsed = urllib.parse.urlparse(ep)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("推送 endpoint 必须使用 HTTPS")
    host = parsed.hostname.lower().strip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("禁止指向内网或本机推送地址")
    # 若直接为字面 IP 则拦截私网/回环
    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            raise ValueError("禁止使用非公网 IP 作为推送地址")
        return ep
    except ValueError as exc:
        if "禁止" in str(exc):
            raise
    # 已知官方浏览器 Web Push 服务域名直接放行（避免本机代理/Fake-IP 误判）
    if any(host == suf.lstrip(".") or host.endswith(suf) for suf in _TRUSTED_PUSH_HOST_SUFFIXES):
        return ep
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        for info in infos:
            ip_obj = ipaddress.ip_address(info[4][0])
            if _is_blocked_ip(ip_obj):
                raise ValueError("推送地址解析到受限内网 IP")
    except socket.gaierror:
        pass
    return ep


def load_or_create_vapid_keys(
    path: Path,
    subject: str = "mailto:antigravity-web@users.noreply.github.com",
) -> dict[str, Any]:
    """加载或自动生成并持久化 VAPID P-256 密钥对（受限权限 0600）。"""
    if path.exists():
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            priv = b64u_decode(str(obj["private_d"]))
            pub = b64u_decode(str(obj["public_key"]))
            if len(priv) == 32 and len(pub) == 65 and pub[0] == 0x04:
                return {
                    "private_d": priv,
                    "public_key": pub,
                    "public_key_b64": b64u_encode(pub),
                    "subject": str(obj.get("subject") or subject),
                }
        except Exception:
            pass

    priv, pub = p256_generate_keypair()
    pub_b64 = b64u_encode(pub)
    payload = {
        "private_d": b64u_encode(priv),
        "public_key": pub_b64,
        "subject": subject,
        "created_at": int(time.time()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    return {
        "private_d": priv,
        "public_key": pub,
        "public_key_b64": pub_b64,
        "subject": subject,
    }


def _send_via_system_curl(
    endpoint: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
) -> tuple[bool, int, str]:
    """当独立 Python 的 OpenSSL 缺少系统 AIA 中级证书（如 Apple Push）时，走系统原生 curl 严格校验证书投递。"""
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if not curl_bin:
        return False, 0, "未找到系统 curl，无法回退系统证书库"
    cfg_path: str | None = None
    body_path: str | None = None
    try:
        fd_b, body_path = tempfile.mkstemp(prefix="agypush_b_", suffix=".bin")
        with os.fdopen(fd_b, "wb") as fb:
            fb.write(body)
        fd_c, cfg_path = tempfile.mkstemp(prefix="agypush_c_", suffix=".cfg")
        with os.fdopen(fd_c, "w", encoding="utf-8") as fc:
            # 通过受限临时 config 文件传递 URL 与 VAPID Header，避免暴露在进程命令行
            def _esc(val: str) -> str:
                return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")

            fc.write(f'url = "{_esc(endpoint)}"\n')
            fc.write('request = "POST"\n')
            for k, v in headers.items():
                fc.write(f'header = "{_esc(k)}: {_esc(v)}"\n')
            fc.write(f'data-binary = "@{_esc(body_path)}"\n')
        try:
            os.chmod(cfg_path, 0o600)
            os.chmod(body_path, 0o600)
        except OSError:
            pass
        proc = subprocess.run(
            [
                curl_bin,
                "-sS",
                "--max-time",
                str(max(5, int(timeout))),
                "--write-out",
                "\n__HTTP_CODE__:%{http_code}",
                "-K",
                cfg_path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 5.0,
        )
        out = proc.stdout or ""
        marker = "\n__HTTP_CODE__:"
        if marker in out:
            resp_body, code_str = out.rsplit(marker, 1)
            code = int(code_str.strip() or "0")
            if 200 <= code < 300:
                return True, code, "ok"
            detail = resp_body.strip()[:300] or proc.stderr.strip()[:200] or f"HTTP {code}"
            return False, code, detail
        return False, 0, (proc.stderr or out or f"curl rc={proc.returncode}").strip()[:240]
    except Exception as exc:
        return False, 0, str(exc)
    finally:
        for p in (cfg_path, body_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def send_webpush(
    subscription: dict[str, Any],
    data: dict[str, Any],
    vapid_keys: dict[str, Any],
    *,
    ttl: int = 1800,
    urgency: str = "high",
    timeout: float = 12.0,
) -> tuple[bool, int, str]:
    """向单个订阅投递加密 Web Push。返回 (ok, status_code, detail)。"""
    endpoint = validate_push_endpoint(str(subscription.get("endpoint") or ""))
    keys = subscription.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not p256dh or not auth:
        return False, 400, "订阅缺少 p256dh/auth 密钥"

    payload_bytes = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = encrypt_webpush_aes128gcm(payload_bytes, p256dh, auth)
    auth_hdr = build_vapid_auth_header(
        endpoint,
        vapid_keys["private_d"],
        vapid_keys["public_key"],
        subject=str(vapid_keys.get("subject") or "mailto:antigravity-web@users.noreply.github.com"),
    )

    headers = {
        "Authorization": auth_hdr,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(max(60, min(ttl, 86400))),
        "Urgency": urgency,
    }
    req = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 201)
            return 200 <= code < 300, code, "ok"
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(300).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return False, exc.code, err_body or f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        reason = exc.reason
        is_ssl_cert_err = isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason)
        if is_ssl_cert_err:
            return _send_via_system_curl(endpoint, body, headers, timeout)
        return False, 0, str(exc)
    except Exception as exc:
        return False, 0, str(exc)


def active_engine_name() -> str:
    return "cryptography" if HAS_CRYPTOGRAPHY else "pure-python-stdlib"
