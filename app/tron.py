"""TRON 链上操作封装。

- tronpy 是同步库，这里用 asyncio.to_thread 包装，并串行化所有写操作。
- 支持多个钱包：一个“当前钱包”负责收款与新业务；已停用的旧钱包私钥仍保留，
  用于回收它委托出去的能量、退款与归集余额。写操作通过 owner 参数指定签名钱包，默认当前钱包。
"""
import asyncio
import logging
import math
import time

import requests
from tronpy import Tron
from tronpy.exceptions import AddressNotFound
from tronpy.keys import PrivateKey, to_hex_address
from tronpy.providers import HTTPProvider

from .config import SUN, Config

log = logging.getLogger(__name__)
MAX_UINT = 2**256 - 1


class TxUnconfirmed(Exception):
    """交易已成功广播，但在超时时间内未查到确认结果。

    资金很可能已经转出，调用方**不得**回滚状态后重试（否则可能重复打款），
    应记录 txid 并提示人工核查。
    """

    def __init__(self, txid: str):
        super().__init__(f"交易已广播但未在超时内确认，请在区块浏览器核查 txid={txid}")
        self.txid = txid


def parse_private_key(hexkey: str) -> PrivateKey:
    """校验并解析 64 位十六进制私钥。"""
    h = (hexkey or "").strip().lower().removeprefix("0x")
    if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
        raise ValueError("私钥格式错误：应为 64 位十六进制字符")
    try:
        return PrivateKey(bytes.fromhex(h))
    except Exception as e:
        raise ValueError(f"私钥无效：{e}") from e


class TronService:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        keys = [k.strip() for k in cfg.trongrid_api_key.split(",") if k.strip()] or None
        # 主节点 + 备用节点；读操作遇网络错误/限流自动切换，写操作切换后由调用方决定是否重试
        self._endpoints = [cfg.tron_api, *cfg.tron_api_fallbacks]
        self._clients = [Tron(HTTPProvider(endpoint_uri=u, api_key=keys)) for u in self._endpoints]
        self._ci = 0
        self._keys: dict[str, PrivateKey] = {}
        self._active: str | None = None
        self._contracts: dict = {}
        self._write_lock = asyncio.Lock()

    # ---------- 钱包管理 ----------
    def add_key(self, hexkey: str) -> str:
        pk = parse_private_key(hexkey)
        addr = pk.public_key.to_base58check_address()
        self._keys[addr] = pk
        return addr

    def set_active(self, addr: str):
        if addr not in self._keys:
            raise ValueError(f"未加载该钱包的私钥：{addr}")
        self._active = addr

    @property
    def address(self) -> str:
        """当前钱包地址（收款、出租能量、闪兑、提现打款）。"""
        if not self._active:
            raise RuntimeError("尚未设置服务钱包")
        return self._active

    @property
    def owners(self) -> list[str]:
        """所有已加载私钥的钱包地址（含已停用）。"""
        return list(self._keys)

    def _owner(self, owner: str | None) -> str:
        o = owner or self.address
        if o not in self._keys:
            raise RuntimeError(f"缺少钱包 {o} 的私钥，无法签名")
        return o

    # ---------- 节点切换 ----------
    @property
    def client(self) -> Tron:
        return self._clients[self._ci]

    @property
    def endpoint(self) -> str:
        return self._endpoints[self._ci]

    def _rotate(self, err: Exception):
        if len(self._clients) > 1:
            old = self.endpoint
            self._ci = (self._ci + 1) % len(self._clients)
            log.warning("节点 %s 异常（%s），切换到 %s", old, err, self.endpoint)

    def _read(self, fn, *args):
        """只读操作：网络错误时依次切换节点重试。"""
        last = None
        for _ in range(len(self._clients)):
            try:
                return fn(*args)
            except (requests.RequestException, ValueError) as e:  # ValueError：节点返回非 JSON（限流/网关错误页）
                if isinstance(e, ValueError) and not isinstance(e, requests.JSONDecodeError):
                    raise
                last = e
                self._rotate(e)
        raise last

    # ---------- 内部同步方法 ----------
    def _contract(self, addr: str):
        key = (self._ci, addr)
        if key not in self._contracts:
            self._contracts[key] = self.client.get_contract(addr)
        return self._contracts[key]

    def _send(self, builder, owner: str, is_contract: bool = False) -> str:
        # 构建/签名阶段的异常：交易未发出，调用方可安全回滚
        try:
            txn = builder.build().sign(self._keys[owner])
        except requests.RequestException as e:
            self._rotate(e)
            raise
        try:
            ret = txn.broadcast()
        except requests.RequestException as e:
            # 广播请求可能已到达节点：资金状态未知，绝不能当作“未发出”回滚重试
            self._rotate(e)
            raise TxUnconfirmed(txn.txid) from e
        try:
            info = ret.wait(timeout=90)
        except Exception as e:  # 已广播但未确认：资金状态未知
            raise TxUnconfirmed(ret.txid) from e
        if is_contract:
            result = info.get("receipt", {}).get("result")
            if result != "SUCCESS":
                raise RuntimeError(f"合约执行失败 txid={ret.txid} result={result}")
        return ret.txid

    def _energy_to_sun(self, energy: int) -> int:
        res = self.client.get_account_resource(self.address)
        trx = energy * res["TotalEnergyWeight"] / res["TotalEnergyLimit"]
        return int(math.ceil(trx * 1.01)) * SUN  # 多给 1% 抵消取整与全网波动

    def _bandwidth_to_sun(self, bandwidth: int) -> int:
        res = self.client.get_account_resource(self.address)
        trx = bandwidth * res["TotalNetWeight"] / res["TotalNetLimit"]
        return int(math.ceil(trx * 1.01)) * SUN

    def _quote_in(self, amount_out: int, path: list[str]) -> int:
        """为得到 amount_out，需要投入多少（SunSwap getAmountsIn）。"""
        amounts = self._contract(self.cfg.router).functions.getAmountsIn(amount_out, path)
        return int(amounts[0])

    def _available_energy(self, addr: str) -> int:
        res = self.client.get_account_resource(addr)
        return int(res.get("EnergyLimit", 0)) - int(res.get("EnergyUsed", 0))

    def _delegate(self, receiver: str, sun: int, owner: str, resource: str = "ENERGY") -> str:
        b = self.client.trx.delegate_resource(owner, receiver, sun, resource=resource)
        return self._send(b, owner)

    def _undelegate(self, receiver: str, sun: int, owner: str, resource: str = "ENERGY") -> str:
        b = self.client.trx.undelegate_resource(owner, receiver, sun, resource=resource)
        return self._send(b, owner)

    def _quote(self, amount_in: int, path: list[str]) -> int:
        amounts = self._contract(self.cfg.router).functions.getAmountsOut(amount_in, path)
        return int(amounts[-1])

    def _swap_usdt_to_trx(self, amount: int, min_out: int, to: str, owner: str) -> str:
        router = self._contract(self.cfg.router)
        b = (
            router.functions.swapExactTokensForETH(
                amount, min_out, [self.cfg.usdt, self.cfg.wtrx], to, int(time.time()) + 300
            )
            .with_owner(owner)
            .fee_limit(self.cfg.fee_limit_sun)
        )
        return self._send(b, owner, is_contract=True)

    def _swap_trx_to_usdt(self, sun: int, min_out: int, to: str, owner: str) -> str:
        router = self._contract(self.cfg.router)
        b = (
            router.functions.swapExactETHForTokens.with_transfer(sun)(
                min_out, [self.cfg.wtrx, self.cfg.usdt], to, int(time.time()) + 300
            )
            .with_owner(owner)
            .fee_limit(self.cfg.fee_limit_sun)
        )
        return self._send(b, owner, is_contract=True)

    def _ensure_approval(self, owner: str):
        usdt = self._contract(self.cfg.usdt)
        allowance = int(usdt.functions.allowance(owner, self.cfg.router))
        if allowance < 10**15:
            log.info("授权 SunSwap Router 使用钱包 %s 的 USDT ...", owner)
            b = usdt.functions.approve(self.cfg.router, MAX_UINT).with_owner(owner).fee_limit(self.cfg.fee_limit_sun)
            self._send(b, owner, is_contract=True)

    def _send_trx(self, to: str, sun: int, owner: str) -> str:
        return self._send(self.client.trx.transfer(owner, to, sun), owner)

    def _send_usdt(self, to: str, amount: int, owner: str) -> str:
        b = (
            self._contract(self.cfg.usdt).functions.transfer(to, amount)
            .with_owner(owner).fee_limit(self.cfg.fee_limit_sun)
        )
        return self._send(b, owner, is_contract=True)

    def _freeze(self, sun: int, owner: str, resource: str = "ENERGY") -> str:
        return self._send(self.client.trx.freeze_balance(owner, sun, resource=resource), owner)

    def _unfreeze(self, sun: int, owner: str, resource: str = "ENERGY") -> str:
        return self._send(self.client.trx.unfreeze_balance(owner, resource, unfreeze_balance=sun), owner)

    def _withdraw_unfrozen(self, owner: str) -> str:
        b = self.client.trx._build_transaction(
            "WithdrawExpireUnfreezeContract", {"owner_address": to_hex_address(owner)}
        )
        return self._send(b, owner)

    def _wallet_status(self, addr: str | None = None) -> dict:
        addr = addr or self.address
        try:
            trx = float(self.client.get_account_balance(addr))
        except AddressNotFound:  # 未激活（网络错误需向上抛出，以便切换节点）
            return {"trx": 0.0, "usdt": 0.0, "energy_available": 0, "activated": False,
                    "staked": 0, "delegated": 0, "unfreezing": []}
        usdt = int(self._contract(self.cfg.usdt).functions.balanceOf(addr)) / SUN
        res = self.client.get_account_resource(addr)
        acc = self.client.get_account(addr)
        staked = sum(int(f.get("amount", 0)) for f in acc.get("frozenV2", []) if f.get("type") == "ENERGY")
        staked_bw = sum(int(f.get("amount", 0)) for f in acc.get("frozenV2", []) if f.get("type", "BANDWIDTH") == "BANDWIDTH")
        delegated = int((acc.get("account_resource") or {}).get("delegated_frozenV2_balance_for_energy", 0))
        delegated_bw = int(acc.get("delegated_frozenV2_balance_for_bandwidth", 0))
        unfreezing = [
            {"amount": int(u.get("unfreeze_amount", 0)), "expire": int(u.get("unfreeze_expire_time", 0)) // 1000}
            for u in acc.get("unfrozenV2", []) if u.get("type", "BANDWIDTH") == "ENERGY"
        ]
        return {
            "trx": trx,
            "usdt": usdt,
            "energy_available": int(res.get("EnergyLimit", 0)) - int(res.get("EnergyUsed", 0)),
            "activated": True,
            "staked": staked,          # 自己持有、未委托的能量质押（sun）
            "staked_bw": staked_bw,    # 自己持有、未委托的带宽质押（sun）
            "delegated_bw": delegated_bw,
            "delegated": delegated,    # 已委托给他人的能量质押（sun）
            "unfreezing": unfreezing,  # 解押中，到期后可提取
        }

    def _account_info(self, addr: str) -> dict:
        try:
            trx = float(self.client.get_account_balance(addr))
        except AddressNotFound:  # 未激活地址（网络错误需向上抛出，以便切换节点）
            return {"activated": False}
        res = self.client.get_account_resource(addr)
        usdt = int(self._contract(self.cfg.usdt).functions.balanceOf(addr)) / SUN
        return {
            "activated": True,
            "trx": trx,
            "usdt": usdt,
            "energy": int(res.get("EnergyLimit", 0)) - int(res.get("EnergyUsed", 0)),
            "bandwidth": int(res.get("freeNetLimit", 0)) - int(res.get("freeNetUsed", 0))
                         + int(res.get("NetLimit", 0)) - int(res.get("NetUsed", 0)),
        }

    # ---------- 异步接口 ----------
    async def _write(self, fn, *args):
        async with self._write_lock:
            return await asyncio.to_thread(fn, *args)

    async def energy_to_sun(self, energy: int) -> int:
        return await asyncio.to_thread(self._read, self._energy_to_sun, energy)

    async def available_energy(self, addr: str) -> int:
        return await asyncio.to_thread(self._read, self._available_energy, addr)

    async def delegate_energy(self, receiver: str, sun: int, owner: str | None = None, resource: str = "ENERGY") -> str:
        return await self._write(self._delegate, receiver, sun, self._owner(owner), resource)

    async def undelegate_energy(self, receiver: str, sun: int, owner: str | None = None,
                                resource: str = "ENERGY") -> str:
        return await self._write(self._undelegate, receiver, sun, self._owner(owner), resource)

    async def bandwidth_to_sun(self, bandwidth: int) -> int:
        return await asyncio.to_thread(self._read, self._bandwidth_to_sun, bandwidth)

    async def quote_in(self, amount_out: int, path: list[str]) -> int:
        return await asyncio.to_thread(self._read, self._quote_in, amount_out, path)

    async def quote(self, amount_in: int, path: list[str]) -> int:
        return await asyncio.to_thread(self._read, self._quote, amount_in, path)

    async def swap_usdt_to_trx(self, amount: int, min_out: int, to: str, owner: str | None = None) -> str:
        return await self._write(self._swap_usdt_to_trx, amount, min_out, to, self._owner(owner))

    async def swap_trx_to_usdt(self, sun: int, min_out: int, to: str, owner: str | None = None) -> str:
        return await self._write(self._swap_trx_to_usdt, sun, min_out, to, self._owner(owner))

    async def ensure_approval(self, owner: str | None = None):
        await self._write(self._ensure_approval, self._owner(owner))

    async def send_trx(self, to: str, sun: int, owner: str | None = None) -> str:
        return await self._write(self._send_trx, to, sun, self._owner(owner))

    async def send_usdt(self, to: str, amount: int, owner: str | None = None) -> str:
        return await self._write(self._send_usdt, to, amount, self._owner(owner))

    async def freeze(self, sun: int, owner: str | None = None, resource: str = "ENERGY") -> str:
        return await self._write(self._freeze, sun, self._owner(owner), resource)

    async def unfreeze(self, sun: int, owner: str | None = None, resource: str = "ENERGY") -> str:
        return await self._write(self._unfreeze, sun, self._owner(owner), resource)

    async def withdraw_unfrozen(self, owner: str | None = None) -> str:
        return await self._write(self._withdraw_unfrozen, self._owner(owner))

    async def wallet_status(self, addr: str | None = None) -> dict:
        return await asyncio.to_thread(self._read, self._wallet_status, addr)

    async def account_info(self, addr: str) -> dict:
        return await asyncio.to_thread(self._read, self._account_info, addr)
