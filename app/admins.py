"""后台多管理员：账号、角色权限、密码哈希、每人独立的两步验证。"""
import hashlib
import hmac
import re
import secrets

from . import totp
from .db import DB, now

ROLES = {"support": "客服", "finance": "财务", "super": "超级管理员"}
LEVEL = {"support": 1, "finance": 2, "super": 3}
USERNAME = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

# 路由权限：(方法, 路径正则, 最低角色)。按顺序匹配，未列出的路径默认需要超级管理员。
RULES = [
    ("GET", r"^/(|txs|delegations|hosting|orders|users|users/\d+|withdrawals)$", "support"),
    ("POST", r"^/orders/\d+/(complete|cancel)$", "support"),
    ("POST", r"^/broadcast$", "support"),
    ("GET", r"^/(settings|audit|reports)$", "finance"),
    ("GET", r"^/export/[a-z]+\.csv$", "finance"),
    ("GET", r"^/reports\.csv$", "finance"),
    ("POST", r"^/txs/[0-9a-zA-Z]+/(refund|resolve)$", "finance"),
    ("POST", r"^/orders/\d+/refund$", "finance"),
    ("POST", r"^/withdrawals/\d+/(approve|reject)$", "finance"),
    ("POST", r"^/users/\d+/balance$", "finance"),
    ("POST", r"^/delegations/\d+/reclaim$", "finance"),
    ("POST", r"^/hosting/.+$", "finance"),
    ("POST", r"^/coupons.*$", "finance"),
    ("GET", r"^/coupons$", "finance"),
    ("GET", r"^/advances$", "finance"),
    ("POST", r"^/advances/\d+/(writeoff|repaid)$", "finance"),
]
_COMPILED = [(m, re.compile(p), r) for m, p, r in RULES]


def required_role(method: str, path: str) -> str:
    method = "GET" if method == "HEAD" else method
    for m, p, r in _COMPILED:
        if m == method and p.match(path):
            return r
    return "super"


def allowed(role: str, method: str, path: str) -> bool:
    return LEVEL.get(role, 0) >= LEVEL[required_role(method, path)]


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def check_strength(pw: str):
    if len(pw) < 10 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise ValueError("密码至少 10 位，且同时包含字母和数字")


class AdminStore:
    def __init__(self, cfg, db: DB, cipher=None):
        self.cfg, self.db, self.cipher = cfg, db, cipher
        self._totp_used: dict[str, int] = {}

    def _enc(self, v: str) -> str:
        return self.cipher.encrypt(v) if self.cipher else "plain:" + v

    def _dec(self, v: str) -> str:
        return v[6:] if v.startswith("plain:") else self.cipher.decrypt(v)

    # ---------- 认证 ----------
    async def authenticate(self, username: str, password: str, code: str) -> str | None:
        """校验账号/密码/动态码，成功返回角色。内置管理员来自 .env。"""
        if hmac.compare_digest(username.encode(), self.cfg.web_user.encode()):
            if not hmac.compare_digest(password.encode(), self.cfg.web_password.encode()):
                return None
            return "super" if self._check_totp(username, self.cfg.web_totp_secret, code) else None
        a = await self.db.get_admin(username)
        if not a or not a["active"] or not check_password(password, a["pw_hash"]):
            return None
        secret = self._dec(a["totp_enc"]) if a["totp_enc"] else ""
        if not self._check_totp(username, secret, code):
            return None
        await self.db.update_admin(username, last_login=now())
        return a["role"]

    def _check_totp(self, username: str, secret: str, code: str) -> bool:
        if not secret:
            return True
        counter = totp.match(secret, code)
        if counter is None or counter <= self._totp_used.get(username, -1):  # 防重放
            return False
        self._totp_used[username] = counter
        return True

    async def has_totp(self, username: str) -> bool:
        if username == self.cfg.web_user:
            return bool(self.cfg.web_totp_secret)
        a = await self.db.get_admin(username)
        return bool(a and a["totp_enc"])

    async def current_role(self, username: str) -> str | None:
        """每次请求重新确认：被停用或降权的管理员立即失效。"""
        if username == self.cfg.web_user:
            return "super"
        a = await self.db.get_admin(username)
        return a["role"] if a and a["active"] else None

    # ---------- 管理 ----------
    async def create(self, username: str, password: str, role: str):
        if not USERNAME.match(username or ""):
            raise ValueError("用户名为 3~32 位字母、数字或 _ . -")
        if username == self.cfg.web_user or await self.db.get_admin(username):
            raise ValueError("用户名已存在")
        if role not in ROLES:
            raise ValueError("角色无效")
        check_strength(password)
        await self.db.add_admin(username, hash_password(password), role)
        return f"已创建管理员 {username}（{ROLES[role]}）"

    async def _get(self, username: str):
        if username == self.cfg.web_user:
            raise ValueError("内置管理员只能在 .env 中修改")
        a = await self.db.get_admin(username)
        if not a:
            raise ValueError("管理员不存在")
        return a

    async def set_role(self, username: str, role: str):
        await self._get(username)
        if role not in ROLES:
            raise ValueError("角色无效")
        await self.db.update_admin(username, role=role)
        return f"{username} 的角色已改为 {ROLES[role]}"

    async def set_active(self, username: str, active: bool):
        await self._get(username)
        await self.db.update_admin(username, active=int(active))
        return f"{username} 已{'启用' if active else '停用'}"

    async def reset_password(self, username: str, password: str):
        await self._get(username)
        check_strength(password)
        await self.db.update_admin(username, pw_hash=hash_password(password))
        return f"{username} 的密码已重置"

    async def enable_totp(self, username: str) -> tuple[str, str]:
        await self._get(username)
        secret = totp.new_secret()
        await self.db.update_admin(username, totp_enc=self._enc(secret))
        return secret, totp.uri(secret, username)

    async def disable_totp(self, username: str):
        await self._get(username)
        await self.db.update_admin(username, totp_enc=None)
        return f"{username} 的两步验证已关闭"
