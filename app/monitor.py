"""轮询 TronGrid，处理转入服务钱包的 TRX / USDT。"""
import asyncio
import html
import logging
import time

import httpx
from tronpy.keys import to_base58check_address

from .config import SUN, Config
from .db import DB
from .services import EnergyService, Notifier, OrderService, SwapService
from .tron import TronService, TxUnconfirmed

log = logging.getLogger(__name__)
OVERLAP_MS = 120_000  # 每次回看 2 分钟，配合去重避免漏单
MAX_PAGES = 20


class PaymentMonitor:
    def __init__(self, cfg: Config, db: DB, tron: TronService, energy: EnergyService,
                 swap: SwapService, orders: OrderService, notify: Notifier, rs, wallets=None, refund=None):
        self.cfg, self.db, self.tron, self.rs = cfg, db, tron, rs
        self.energy, self.swap, self.orders, self.notify = energy, swap, orders, notify
        self.wallets = wallets  # WalletStore；为空时只监听当前钱包
        self.refund = refund    # RefundService；用于处理失败时自动原路退款
        self._bases = [cfg.tron_api, *cfg.tron_api_fallbacks]
        self._bi = 0
        self.last_ok = 0.0      # 最近一次完整轮询成功的时间（健康检查用）
        self._biz, self._fee = None, 0

    def _watched(self) -> list[str]:
        return self.wallets.watched() if self.wallets else [self.tron.address]

    def _is_ours(self, addr: str) -> bool:
        return self.wallets.is_ours(addr) if self.wallets else addr == self.tron.address

    async def run(self):
        key = self.cfg.trongrid_api_key.split(",")[0].strip()
        headers = {"TRON-PRO-API-KEY": key} if key else {}
        async with httpx.AsyncClient(headers=headers, timeout=20) as http:
            self.http = http
            while True:
                try:
                    await self.db.expire_orders(self.cfg.order_ttl)
                    for addr in self._watched():
                        await self.poll(addr)
                    self.last_ok = time.time()
                except Exception:
                    log.exception("轮询异常")
                await asyncio.sleep(self.cfg.poll_interval)

    async def _cursor(self, addr: str) -> int:
        """每个钱包独立的时间游标；首次监听的钱包从当前时间开始（不处理历史交易）。"""
        key = f"last_ts:{addr}"
        v = await self.db.get_kv(key)
        if v is None:
            legacy = await self.db.get_kv("last_ts")  # 旧版本的单钱包游标
            v = legacy if legacy and addr == self.tron.address else str(int(time.time() * 1000))
            await self.db.set_kv(key, v)
        return int(v)

    async def poll(self, addr: str | None = None):
        addr = addr or self.tron.address
        self.addr = addr
        last_ts = await self._cursor(addr)
        since = last_ts - OVERLAP_MS
        self._cap = None  # 若某个列表因页数上限被截断，游标不能越过它已拉取到的最大时间
        events = await self._fetch_trx(since) + await self._fetch_usdt(since)
        events.sort(key=lambda e: e[4])
        for kind, txid, sender, amount, ts in events:
            if self._cap is not None and ts > self._cap:
                continue
            last_ts = max(last_ts, ts)
            if self._is_ours(sender):  # 自己钱包之间的转账（如归集）不是用户付款
                continue
            if await self.db.claim_tx(txid, kind, sender, amount, addr):
                await self._handle(kind, txid, sender, amount, addr)
        await self.db.set_kv(f"last_ts:{addr}", str(last_ts))

    async def _get(self, path: str, params: dict) -> list:
        """按 TronGrid fingerprint 翻页拉取全部结果，避免单次超过 limit 时漏单。"""
        out, params = [], dict(params)
        for _ in range(MAX_PAGES):
            body = await self._request(path, params)
            out.extend(body.get("data", []))
            fp = (body.get("meta") or {}).get("fingerprint")
            if not fp:
                return out
            params["fingerprint"] = fp
        log.warning("%s 超过 %d 页，剩余数据下次轮询继续", path, MAX_PAGES)
        if out:
            ts = max(int(x.get("block_timestamp", 0)) for x in out)
            self._cap = ts if self._cap is None else min(self._cap, ts)
        return out

    def _swap_fee(self, amount: int) -> int:
        return amount - int(amount * (100 - self.rs.swap_fee_pct) / 100)

    async def _request(self, path: str, params: dict) -> dict:
        """依次尝试主节点与备用节点；网络错误、限流(429)、5xx 时切换。"""
        last = None
        for _ in range(len(self._bases)):
            base = self._bases[self._bi]
            try:
                r = await self.http.get(base + path, params=params)
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError) as e:
                last = e
                if len(self._bases) > 1:
                    self._bi = (self._bi + 1) % len(self._bases)
                    log.warning("入账查询节点 %s 异常（%s），切换到 %s", base, e, self._bases[self._bi])
        raise last

    async def _fetch_trx(self, since: int):
        data = await self._get(
            f"/v1/accounts/{self.addr}/transactions",
            {"only_to": "true", "only_confirmed": "true", "limit": 200,
             "min_timestamp": since, "order_by": "block_timestamp,asc"},
        )
        out = []
        for tx in data:
            if (tx.get("ret") or [{}])[0].get("contractRet") != "SUCCESS":
                continue
            c = tx["raw_data"]["contract"][0]
            if c["type"] != "TransferContract":
                continue
            v = c["parameter"]["value"]
            if to_base58check_address(v["to_address"]) != self.addr:
                continue
            out.append(("TRX", tx["txID"], to_base58check_address(v["owner_address"]),
                        int(v["amount"]), int(tx["block_timestamp"])))
        return out

    async def _fetch_usdt(self, since: int):
        data = await self._get(
            f"/v1/accounts/{self.addr}/transactions/trc20",
            {"only_to": "true", "only_confirmed": "true", "limit": 200, "min_timestamp": since,
             "contract_address": self.cfg.usdt, "order_by": "block_timestamp,asc"},
        )
        return [
            ("USDT", t["transaction_id"], t["from"], int(t["value"]), int(t["block_timestamp"]))
            for t in data
            if t.get("to") == self.addr and t.get("token_info", {}).get("address") == self.cfg.usdt
        ]

    async def _handle(self, kind: str, txid: str, sender: str, amount: int, wallet: str | None = None):
        self._reason = "金额不匹配任何业务"
        self._biz, self._fee = None, 0
        try:
            if wallet and wallet != self.tron.address:
                # 付款到已停用的旧钱包：资金在旧钱包里，不自动履约，转人工（可在后台原路退款或补单）
                self._reason = f"付款到已停用的旧钱包 {wallet}，请人工补单或原路退款"
                detail = None
            else:
                detail = await self._dispatch(kind, sender, amount, txid)
            status = "done" if detail else "ignored"
            await self.db.finish_tx(txid, status, detail or self._reason)
            if detail and self._biz:
                await self.db.set_tx_biz(txid, self._biz, self._fee)
            if detail:
                log.info("✔ %s", detail)
            else:
                await self.notify.admin(
                    f"ℹ️ 未自动处理的入账 {amount / SUN:g} {kind} 来自 <code>{sender}</code>\n"
                    f"原因：{html.escape(self._reason)}\ntx=<code>{txid}</code>")
        except TxUnconfirmed as e:
            # 兑换/委托交易已广播但未确认：标记为完成并提示核查，不能进入“失败→退款”流程，否则可能双重支付
            await self.db.finish_tx(txid, "done", f"出款交易未确认，请核查 tx={e.txid}")
            await self.notify.admin(
                f"⚠️ 入账已处理但出款交易未确认，请核查\n{amount / SUN:g} {kind} 来自 <code>{sender}</code>\n"
                f"出款 tx=<code>{e.txid}</code>")
        except Exception as e:
            log.exception("处理入账失败 %s", txid)
            await self.db.finish_tx(txid, "failed", str(e))
            # 能量出租/闪兑失败（如库存不足）时自动原路退款；订单类失败涉及订单状态，仍转人工
            if self.refund and self.rs.auto_refund and self._biz in ("energy", "swap"):
                try:
                    msg = await self.refund.refund(txid, amount, "自动退款")
                    await self.notify.admin(
                        f"↩️ 入账处理失败，已自动原路退款\n{amount / SUN:g} {kind} → <code>{sender}</code>\n"
                        f"原因: {html.escape(str(e))}\n{html.escape(msg)}")
                    return
                except Exception as re_err:
                    log.exception("自动退款失败 %s", txid)
                    e = f"{e}；自动退款也失败：{re_err}"
            await self.notify.admin(
                f"❌ 入账处理失败，需人工处理/退款\n{amount / SUN:g} {kind} 来自 <code>{sender}</code>\n"
                f"tx=<code>{txid}</code>\n错误: {html.escape(str(e))}"
            )

    async def _dispatch(self, kind: str, sender: str, amount: int, txid: str) -> str | None:
        if kind == "USDT":
            # USDT：优先级 USDT 订单唯一金额 > 疑似迟到订单 > 闪兑
            if detail := await self.orders.try_pay(sender, amount, txid, "USDT"):
                self._biz = "order"
                return detail
            if await self.db.recent_order_amount(amount, "USDT"):
                self._reason = "疑似已过期/取消订单的 USDT 付款，请人工核对后补单或退款"
                return None
            if amount >= self.rs.swap_min_usdt * SUN:
                self._biz, self._fee = "swap", self._swap_fee(amount)
                return await self.swap.usdt_to_trx(sender, amount)
            return None

        # TRX：优先级 订单唯一金额 > 能量套餐整数金额 > 闪兑
        if detail := await self.orders.try_pay(sender, amount, txid):
            self._biz = "order"
            return detail
        if plan := self.energy.plan_for_amount(amount):
            self._biz, self._fee = "energy", amount
            return await self.energy.rent(sender, plan)
        if await self.db.recent_order_amount(amount):
            # 与近期（已过期/已取消）订单金额完全相同，几乎可以肯定是迟到的订单付款，不能自动闪兑
            self._reason = "疑似已过期/取消订单的付款，请人工核对后补单或退款"
            return None
        if amount >= self.rs.swap_min_trx * SUN:
            self._biz, self._fee = "swap", self._swap_fee(amount)
            return await self.swap.trx_to_usdt(sender, amount)
        return None
