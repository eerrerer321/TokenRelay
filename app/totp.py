"""兩步驟驗證（TOTP，RFC 6238）：Google Authenticator 這類 App 每 30 秒換一組的 6 位數驗證碼。

只用 Python 內建的 hmac／hashlib，不需要額外套件，也不會連到 Google 或任何外部服務。
備用碼：手機遺失時用，每組只能用一次，資料庫只存雜湊。
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

PERIOD = 30  # 每組驗證碼有效 30 秒
DIGITS = 6
# 容許前後各差一組（共 90 秒），手機時間不準或輸入比較慢也能過
WINDOW = 1
RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # 拿掉 i、l、o、0、1，避免抄錯


def new_secret() -> str:
    """160 bits 的亂數，用 base32 表示（App 掃 QR code 或手動輸入都用這個格式）。"""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    return base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)


def code_at(secret: str, step: int) -> str:
    """第 step 個 30 秒區間的驗證碼。"""
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // PERIOD)


def match_step(secret: str, code: str, now: float | None = None) -> int | None:
    """驗證碼對的話回傳它屬於哪個區間（用來擋同一組碼重複使用），不對回 None。"""
    if not is_totp_code(code):
        return None
    step = current_step(now)
    for candidate in range(max(0, step - WINDOW), step + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    """App 掃描用的 otpauth:// 網址（做成 QR code 給使用者掃）。"""
    label = quote(f"{issuer}:{account}", safe="@:")
    query = urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": DIGITS,
                       "period": PERIOD})
    return f"otpauth://totp/{label}?{query}"


def normalize_code(code: str) -> str:
    """去掉空白和連字號、轉小寫。使用者抄備用碼時常會多打或少打這些。"""
    return "".join(ch for ch in code.lower() if ch not in " -")


def is_totp_code(code: str) -> bool:
    return len(code) == DIGITS and code.isascii() and code.isdigit()


def new_recovery_codes() -> list[str]:
    """10 組備用碼，每組 10 個字（約 49 bits），顯示成 xxxxx-xxxxx。"""
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes
