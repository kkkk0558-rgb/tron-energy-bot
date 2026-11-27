"""RFC 6238 TOTP（与 Google Authenticator / Authy 等兼容），无第三方依赖。"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def _code(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    num = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return f"{num % 1_000_000:06d}"


def now_code(secret: str, at: float | None = None) -> str:
    return _code(secret, int((at or time.time()) // 30))


def match(secret: str, code: str, window: int = 1) -> int | None:
    """返回匹配的时间窗口计数器（用于防重放），不匹配返回 None。允许前后 window 个 30 秒窗口误差。"""
    code = (code or "").strip().replace(" ", "")
    if not (len(code) == 6 and code.isdigit()):
        return None
    t = int(time.time() // 30)
    for i in range(-window, window + 1):
        if hmac.compare_digest(_code(secret, t + i), code):
            return t + i
    return None


def verify(secret: str, code: str, window: int = 1) -> bool:
    return match(secret, code, window) is not None


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def uri(secret: str, account: str = "admin", issuer: str = "EnergyBot") -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"
