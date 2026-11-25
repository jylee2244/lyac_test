"""
crypto.py — 전송 구간 AES 암호화

원본 ASMConsole 의 Utils.AESCrypto(AES + salt 기반 키 파생, Encrypt/Decrypt,
EncryptStringForJava 등)를 모사한 테스트용 구현.

  - AES-256-CBC + PKCS7 패딩
  - 키 파생: PBKDF2-HMAC-SHA256 (원본 .NET 의 Rfc2898DeriveBytes 대응)
  - 메시지 포맷: salt(16) | iv(16) | ciphertext   (앞에 salt/iv 를 붙여 전송)

실제 제품의 정확한 키/라운드/모드와 일치시키는 것이 목적이 아니라,
"전송 구간을 AESCrypto 스타일로 암호화한다"는 구조를 재현하는 데 목적이 있음.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

PBKDF2_ITERS = 100_000
KEY_LEN = 32      # AES-256
SALT_LEN = 16
IV_LEN = 16


def _derive(password: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=KEY_LEN,
                     salt=salt, iterations=PBKDF2_ITERS)
    return kdf.derive(password.encode("utf-8"))


class AesCipher:
    """비밀번호(공유키 또는 AuthKey)로 바이트를 AES-256-CBC 암·복호화."""

    def __init__(self, password: str):
        self.password = password

    def encrypt(self, plaintext: bytes) -> bytes:
        salt = os.urandom(SALT_LEN)
        iv = os.urandom(IV_LEN)
        key = _derive(self.password, salt)
        padder = padding.PKCS7(algorithms.AES.block_size).padder()
        padded = padder.update(plaintext) + padder.finalize()
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        ct = enc.update(padded) + enc.finalize()
        return salt + iv + ct

    def decrypt(self, blob: bytes) -> bytes:
        salt, iv, ct = blob[:SALT_LEN], blob[SALT_LEN:SALT_LEN + IV_LEN], blob[SALT_LEN + IV_LEN:]
        key = _derive(self.password, salt)
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = dec.update(ct) + dec.finalize()
        unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
        return unpadder.update(padded) + unpadder.finalize()


# ============================================================================
# HELLO 인증 (PSK 기반 HMAC-SHA256)
#   - PSK 암호화만으로는 "캡처한 HELLO 프레임 재전송"을 막지 못하고,
#     CBC 에는 무결성 검증이 없으므로 HELLO 에 별도 MAC 을 붙인다.
#   - 서명 대상: mac 을 제외한 HELLO 전체(role, agent_key, permission 포함)
#     + ts(유닉스 초) + nonce(1회용). 릴레이가 시각 오차·nonce 재사용을 검사.
#   - 한계: 모든 노드가 같은 PSK 를 쓰므로 "PSK 를 가진 노드"만 증명한다.
#     에이전트 노드가 콘솔을 사칭하는 것은 막지 못함(역할별 키가 필요).
# ============================================================================
HELLO_MAX_SKEW = 60  # 초


def _hello_key(psk: str) -> bytes:
    # 암호화용 PBKDF2 키와 분리된 MAC 전용 키
    return hashlib.sha256(b"remote-support-test/hello-mac|" + psk.encode("utf-8")).digest()


def _hello_mac(psk: str, hello: dict) -> str:
    body = {k: v for k, v in hello.items() if k != "mac"}
    msg = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(_hello_key(psk), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_hello(psk: str | None, hello: dict) -> dict:
    """PSK 가 있으면 ts/nonce/mac 을 붙인 HELLO 를 반환(없으면 그대로)."""
    if not psk:
        return hello
    signed = dict(hello, ts=int(time.time()), nonce=secrets.token_hex(16))
    signed["mac"] = _hello_mac(psk, signed)
    return signed


def verify_hello(psk: str, hello: dict, now: float | None = None) -> tuple[bool, str]:
    """MAC·시각 검증. nonce 재사용 검사는 호출 측(릴레이)이 담당."""
    mac = hello.get("mac")
    ts = hello.get("ts")
    if not isinstance(mac, str) or not isinstance(ts, int) or not hello.get("nonce"):
        return False, "missing mac/ts/nonce"
    if not hmac.compare_digest(mac, _hello_mac(psk, hello)):
        return False, "bad mac"
    now = time.time() if now is None else now
    if abs(now - ts) > HELLO_MAX_SKEW:
        return False, "stale ts"
    return True, "ok"
