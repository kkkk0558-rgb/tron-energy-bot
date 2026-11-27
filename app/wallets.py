"""服务钱包管理：私钥加密存储、导入/生成/切换、旧钱包归集、质押管理。"""
import base64
import hashlib
import logging
import os
import secrets

from Crypto.Cipher import AES
from tronpy.keys import PrivateKey

from .config import SUN, Config
from .db import DB, now
from .tron import TronService, TxUnconfirmed, parse_private_key

log = logging.getLogger(__name__)


class KeyCipher:
    """AES-256-GCM 加密私钥。主密钥来自 WALLET_ENC_KEY，或自动生成并保存在独立文件中（不随数据库备份）。"""

    def __init__(self, cfg: Config):
        secret = cfg.wallet_enc_key
        if not secret:
            path = cfg.wallet_key_file
            if os.path.exists(path):
                with open(path) as f:
                    secret = f.read().strip()
            else:
                secret = secrets.token_hex(32)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(secret)
                log.warning("已生成钱包加密密钥文件 %s，请妥善备份（与数据库分开保存）", path)
        self._key = hashlib.sha256(secret.encode()).digest()

    def encrypt(self, plaintext: str) -> str:
        nonce = secrets.token_bytes(12)
        c = AES.new(self._key, AES.MODE_GCM, nonce=nonce)
        ct, tag = c.encrypt_and_digest(plaintext.encode())
        return base64.b64encode(nonce + tag + ct).decode()

    def decrypt(self, token: str) -> str:
        raw = base64.b64decode(token)
        c = AES.new(self._key, AES.MODE_GCM, nonce=raw[:12])
        try:
            return c.decrypt_and_verify(raw[28:], raw[12:28]).decode()
        except ValueError as e:
            raise RuntimeError("钱包私钥解密失败：WALLET_ENC_KEY / 密钥文件与加密时不一致") from e


class WalletStore:
    def __init__(self, cfg: Config, db: DB, tron: TronService, notify, cipher: KeyCipher | None = None):
        self.cfg, self.db, self.tron, self.notify = cfg, db, tron, notify
        self.cipher = cipher or KeyCipher(cfg)
        self._retired: dict[str, int] = {}

    # ---------------- 启动加载 ----------------
    async def load(self) -> str:
        rows = await self.db.list_wallets()
        if not rows:
            if not self.cfg.private_key:
                raise SystemExit("数据库中没有服务钱包，请在 .env 中设置 PRIVATE_KEY 作为初始钱包")
            pk = parse_private_key(self.cfg.private_key)
            addr = pk.public_key.to_base58check_address()
            await self.db.add_wallet(addr, self.cipher.encrypt(pk.hex()), "初始钱包（.env）", "active")
            rows = await self.db.list_wallets()
            log.info("已将 .env 中的初始钱包加密保存到数据库：%s", addr)
        active = None
        for w in rows:
            self.tron.add_key(self.cipher.decrypt(w["enc_key"]))
            if w["status"] == "active":
                active = w["address"]
            else:
                self._retired[w["address"]] = w["retired_at"] or 0
        if not active:
            raise SystemExit("数据库中没有处于启用状态的服务钱包")
        self.tron.set_active(active)
        await self.db.fill_legacy_owner(active)
        if self.cfg.private_key:
            env_addr = parse_private_key(self.cfg.private_key).public_key.to_base58check_address()
            if env_addr != active:
                log.warning(".env 中的 PRIVATE_KEY (%s) 与后台当前钱包 (%s) 不同，以后台为准", env_addr, active)
        return active

    def watched(self) -> list[str]:
        """需要监听入账的钱包：当前钱包 + 停用不满 WALLET_WATCH_DAYS 天的旧钱包。"""
        limit = now() - self.cfg.wallet_watch_days * 86400
        return [self.tron.address] + [a for a, t in self._retired.items() if t >= limit]

    def is_ours(self, addr: str) -> bool:
        return addr in self.tron.owners

    # ---------------- 导入 / 生成 / 切换 ----------------
    async def import_key(self, hexkey: str, label: str, actor: str, activate: bool = False) -> str:
        pk = parse_private_key(hexkey)
        addr = pk.public_key.to_base58check_address()
        if await self.db.get_wallet(addr):
            raise ValueError("该钱包已存在")
        await self.db.add_wallet(addr, self.cipher.encrypt(pk.hex()), label.strip() or "导入钱包")
        self.tron.add_key(pk.hex())
        self._retired[addr] = now()
        await self.notify.admin(f"🔐 后台新增服务钱包 <code>{addr}</code>（操作人 {actor}）")
        if activate:
            await self.activate(addr, actor)
        return addr

    async def generate(self, label: str, actor: str) -> tuple[str, str]:
        """生成新钱包，返回 (地址, 私钥)。私钥只在此处返回一次，用于离线备份。"""
        pk = PrivateKey.random()
        addr = await self.import_key(pk.hex(), label or "后台生成", actor)
        return addr, pk.hex()

    async def activate(self, addr: str, actor: str) -> str:
        if not await self.db.get_wallet(addr):
            raise ValueError("钱包不存在")
        old = self.tron.address
        if addr == old:
            raise ValueError("该钱包已是当前钱包")
        await self.db.set_active_wallet(addr)
        self.tron.set_active(addr)
        self._retired.pop(addr, None)
        self._retired[old] = now()
        warn = ""
        try:
            await self.tron.ensure_approval(addr)
        except Exception as e:  # 新钱包可能尚无 TRX 支付授权手续费
            warn = f"\n⚠️ USDT 授权未完成（{e}），USDT→TRX 闪兑暂不可用，充值 TRX 后重启或重新切换即可"
            log.warning("新钱包 USDT 授权失败: %s", e)
        await self.notify.admin(
            f"🔄 服务钱包已切换（操作人 {actor}）\n旧：<code>{old}</code>\n新：<code>{addr}</code>\n"
            f"旧钱包继续监听 {self.cfg.wallet_watch_days} 天，收到的款需人工处理。{warn}"
        )
        return f"已切换到 {addr}" + ("（USDT 授权未完成，详见通知）" if warn else "")

    # ---------------- 旧钱包归集 ----------------
    async def sweep(self, addr: str, actor: str) -> str:
        """把旧钱包的 USDT 与 TRX（预留手续费）转到当前钱包。"""
        if addr == self.tron.address:
            raise ValueError("不能归集当前钱包")
        if not self.is_ours(addr):
            raise ValueError("未加载该钱包私钥")
        st = await self.tron.wallet_status(addr)
        target = self.tron.address
        done = []
        if st["usdt"] > 0:
            tx = await self._send(self.tron.send_usdt(target, int(round(st["usdt"] * SUN)), owner=addr))
            done.append(f"{st['usdt']:g} USDT tx={tx}")
            st = await self.tron.wallet_status(addr)
        ob = await self.db.wallet_obligations(addr)
        # 仍有闪租/托管委托要由该钱包回收时，预留足够手续费（每次回收消耗带宽/少量 TRX）
        keep = (30 * SUN) if (ob["delegations"] or ob["hosting"]) else 2 * SUN
        amount = int(st["trx"] * SUN) - keep
        if amount > 0:
            tx = await self._send(self.tron.send_trx(target, amount, owner=addr))
            done.append(f"{amount / SUN:g} TRX tx={tx}")
        if not done:
            raise ValueError("该钱包没有可归集的余额")
        await self.notify.admin(f"📥 旧钱包归集（操作人 {actor}）\n<code>{addr}</code> → <code>{target}</code>\n" + "\n".join(done))
        return "已归集：" + "；".join(done)

    async def _send(self, coro) -> str:
        try:
            return await coro
        except TxUnconfirmed as e:
            return f"{e.txid}（未确认，请核查）"

    # ---------------- 质押管理 ----------------
    async def stake(self, addr: str, trx: float, actor: str, resource: str = "ENERGY") -> str:
        sun = int(round(trx * SUN))
        if sun < SUN:
            raise ValueError("质押数量至少 1 TRX")
        name = "带宽" if resource == "BANDWIDTH" else "能量"
        tx = await self._send(self.tron.freeze(sun, owner=addr, resource=resource))
        await self.notify.admin(f"🔒 质押 {trx:g} TRX 获取{name}（操作人 {actor}）\n钱包 <code>{addr}</code>\ntx={tx}")
        return f"已质押 {trx:g} TRX 获取{name}"

    async def unstake(self, addr: str, trx: float, actor: str) -> str:
        sun = int(round(trx * SUN))
        if sun < SUN:
            raise ValueError("解押数量至少 1 TRX")
        tx = await self._send(self.tron.unfreeze(sun, owner=addr))
        await self.notify.admin(f"🔓 解押 {trx:g} TRX（14 天后可提取，操作人 {actor}）\n钱包 <code>{addr}</code>\ntx={tx}")
        return f"已提交解押 {trx:g} TRX，约 14 天后可提取"

    async def withdraw_unfrozen(self, addr: str, actor: str) -> str:
        tx = await self._send(self.tron.withdraw_unfrozen(owner=addr))
        await self.notify.admin(f"💰 提取已到期解押 TRX（操作人 {actor}）\n钱包 <code>{addr}</code>\ntx={tx}")
        return "已提取到期的解押 TRX"
