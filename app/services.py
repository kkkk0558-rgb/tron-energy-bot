"""业务逻辑：能量闪租、智能托管、闪兑、订单。"""
import asyncio
import html
import json
import logging
from dataclasses import asdict

from aiogram import Bot

from .config import SUN, BandwidthPlan, Config, EnergyPlan, PackagePlan, PremiumPlan
from .db import DB, now
from .settings import RuntimeSettings
from .tron import TronService, TxUnconfirmed

log = logging.getLogger(__name__)
MAX_RECLAIM_ATTEMPTS = 8   # 按 attempts² 分钟退避，累计约 140 分钟后放弃并告警


async def _chain(coro) -> str:
    """执行链上写操作；已广播但未确认时视为已提交（记录 txid 并告警），避免重复操作。"""
    try:
        return await coro
    except TxUnconfirmed as e:
        log.warning("%s", e)
        return e.txid


class Notifier:
    def __init__(self, bot: Bot, admin_ids: tuple[int, ...]):
        self.bot = bot
        self.admin_ids = admin_ids

    async def user(self, user_id: int, text: str, markup=None):
        try:
            await self.bot.send_message(user_id, text, reply_markup=markup)
        except Exception as e:  # 用户屏蔽机器人等
            log.warning("通知用户 %s 失败: %s", user_id, e)

    async def admin(self, text: str, markup=None):
        for aid in self.admin_ids:
            await self.user(aid, text, markup)


# ======================= 能量闪租 + 智能托管 =======================
class EnergyService:
    def __init__(self, cfg: Config, db: DB, tron: TronService, notify: Notifier, rs: RuntimeSettings):
        self.cfg, self.db, self.tron, self.notify, self.rs = cfg, db, tron, notify, rs
        # 托管与回收相关的读-改-写都在此锁内进行，避免后台循环与管理员操作互相覆盖
        self._lock = asyncio.Lock()
        self._host_backoff: dict[str, tuple[float, int]] = {}  # 地址 -> (下次重试时间, 连续失败次数)
        self.on_depleted = None  # 托管笔数用完时的回调（自动续费），返回续费后的剩余笔数

    # ---- 库存 ----
    async def stock_sun(self) -> int:
        """当前钱包可委托的能量质押（sun），缓存 60 秒。查询失败时返回 -1（未知，不拦截下单）。"""
        t = now()
        cache = getattr(self, "_stock_cache", None)
        if cache and cache[0] == self.tron.address and t - cache[1] < 60:
            return cache[2]
        try:
            v = int((await self.tron.wallet_status())["staked"])
        except Exception:
            log.warning("查询能量库存失败", exc_info=True)
            return -1
        self._stock_cache = (self.tron.address, t, v)
        return v

    async def can_supply(self, energy: int) -> bool:
        stock = await self.stock_sun()
        if stock < 0:
            return True
        try:
            return stock >= await self.tron.energy_to_sun(energy)
        except Exception:
            return True

    def invalidate_stock(self):
        self._stock_cache = None

    async def energy_needed(self, receiver: str) -> int:
        """向该地址转 USDT 所需能量：对方已持有 USDT 约 65,000；从未持有（新地址）约 131,000。"""
        info = await self.tron.account_info(receiver)
        return 65_000 if info.get("activated") and info.get("usdt", 0) > 0 else 131_000

    async def rent_bandwidth(self, receiver: str, plan: BandwidthPlan) -> str:
        sun = await self.tron.bandwidth_to_sun(plan.bandwidth)
        owner = self.tron.address
        txid = await _chain(self.tron.delegate_energy(receiver, sun, owner=owner, resource="BANDWIDTH"))
        await self.db.add_delegation(receiver, sun, plan.bandwidth, now() + plan.hours * 3600, txid, owner, "BANDWIDTH")
        return f"委托 {plan.bandwidth} 带宽 {plan.hours}h → {receiver} ({sun / SUN:.0f} TRX) tx={txid}"

    def plan_for_amount(self, sun: int) -> EnergyPlan | None:
        for p in self.rs.energy_plans:
            if p.trx * SUN == sun:
                return p
        return None

    async def rent(self, receiver: str, plan: EnergyPlan) -> str:
        sun = await self.tron.energy_to_sun(plan.energy)
        owner = self.tron.address  # 记录委托方：切换钱包后仍需由它回收
        # 未确认也要记录委托，保证到期能回收；否则能量会永久留在对方地址
        txid = await _chain(self.tron.delegate_energy(receiver, sun, owner=owner))
        self.invalidate_stock()
        await self.db.add_delegation(receiver, sun, plan.energy, now() + plan.hours * 3600, txid, owner)
        return f"委托 {plan.energy} 能量 {plan.hours}h → {receiver} ({sun / SUN:.0f} TRX) tx={txid}"

    async def expire_loop(self):
        """到期回收闪租能量。"""
        while True:
            try:
                for d in await self.db.due_delegations():
                    async with self._lock:
                        d = await self.db.get_delegation(d["id"])  # 管理员可能已手动回收
                        if not d or d["status"] != "active":
                            continue
                        try:
                            await _chain(self.tron.undelegate_energy(d["receiver"], d["sun"], owner=d["owner"],
                                                                     resource=d["resource"]))
                            await self.db.delegation_attempt(d["id"], "done", ("active",))
                        except Exception as e:
                            failed = d["attempts"] + 1 >= MAX_RECLAIM_ATTEMPTS
                            await self.db.delegation_attempt(d["id"], "failed" if failed else "active", ("active",))
                            log.exception("回收能量失败 id=%s", d["id"])
                            if failed:
                                await self.notify.admin(
                                    f"⚠️ 回收能量失败(已放弃重试) #{d['id']} {d['receiver']}: {html.escape(str(e))}")
            except Exception:
                log.exception("expire_loop 异常")
            await asyncio.sleep(30)

    # ---- 智能托管：保持一笔能量，检测到使用后扣 1 笔并重新委托 ----
    async def hosting_loop(self):
        while True:
            try:
                for h in await self.db.active_hostings():
                    addr = h["address"]
                    until, fails = self._host_backoff.get(addr, (0, 0))
                    if now() < until:
                        continue
                    try:
                        async with self._lock:
                            h = await self.db.get_hosting_row(addr)  # 读取最新状态
                            if h and (h["remaining"] > 0 or h["delegated_sun"] > 0):
                                await self._check_hosting(h)
                        self._host_backoff.pop(addr, None)
                    except Exception as e:
                        fails += 1
                        # 连续失败按 2^n 分钟退避（最长 1 小时），避免地址未激活等情况每 15 秒刷屏
                        self._host_backoff[addr] = (now() + min(60 * 2 ** fails, 3600), fails)
                        log.warning("托管检查失败 %s（第 %d 次）: %s", addr, fails, e)
                        if fails == 3:
                            await self.notify.admin(
                                f"⚠️ 托管地址 <code>{addr}</code> 连续 3 次补能失败，已降低重试频率\n"
                                f"原因：{html.escape(str(e))}\n（常见原因：地址未激活、服务钱包能量不足）")
            except Exception:
                log.exception("hosting_loop 异常")
            await asyncio.sleep(self.cfg.hosting_interval)

    async def _host_delegate(self, addr: str):
        sun = await self.tron.energy_to_sun(self.cfg.per_tx_energy)
        owner = self.tron.address
        await _chain(self.tron.delegate_energy(addr, sun, owner=owner))
        avail = await self.tron.available_energy(addr)
        await self.db.update_hosting(addr, delegated_sun=sun, baseline=avail, owner=owner)

    async def _check_hosting(self, h):
        addr = h["address"]
        if h["delegated_sun"] == 0:
            if h["remaining"] > 0:
                await self._host_delegate(addr)
            return

        avail = await self.tron.available_energy(addr)
        baseline = max(h["baseline"], avail)  # 用户自身能量恢复时抬高基线
        if baseline - avail >= self.cfg.hosting_use_threshold:
            # Stake 2.0：回收委托时，已用部分转回委托方承担，接收方得到清零的新能量
            await _chain(self.tron.undelegate_energy(addr, h["delegated_sun"], owner=h["owner"]))
            remaining = await self.db.use_hosting(addr)  # 原子扣减，不覆盖同时发生的续购
            renewed = False
            if remaining == 0 and h["auto_renew"] and self.on_depleted:
                remaining = await self.on_depleted(h)
                renewed = remaining > 0
            tip = ""
            if renewed:
                tip = f"\n\n🔁 已从余额自动续费，当前剩余 {remaining} 笔。"
            elif remaining == 0:
                tip = "\n\n⚪ 笔数已用完，托管已停止。可在「👑 笔数套餐」续购。"
            elif remaining <= 3:
                tip = f"\n\n⚠️ 仅剩 {remaining} 笔，请及时续购，避免转账时燃烧 TRX。"
            await self.notify.user(
                h["user_id"],
                f"⚡ 托管地址 <code>{addr}</code> 已使用 1 笔，剩余 <b>{remaining}</b> 笔{tip}",
            )
            if remaining > 0:
                await self._host_delegate(addr)
        elif baseline != h["baseline"]:
            await self.db.update_hosting(addr, baseline=baseline)

    async def migrate_hosting(self, old_owner: str) -> str:
        """把旧钱包发起的托管委托迁移到当前钱包（先由旧钱包回收，再由当前钱包重新委托），便于旧钱包尽快解押。"""
        if old_owner == self.tron.address:
            raise ValueError("当前钱包无需迁移")
        moved, failed = 0, []
        for h in await self.db.hostings_by_owner(old_owner):
            async with self._lock:
                h = await self.db.get_hosting_row(h["address"])
                if not h or h["owner"] != old_owner or not h["delegated_sun"]:
                    continue
                try:
                    await _chain(self.tron.undelegate_energy(h["address"], h["delegated_sun"], owner=old_owner))
                    await self.db.update_hosting(h["address"], delegated_sun=0, baseline=0)
                    if h["remaining"] > 0:
                        await self._host_delegate(h["address"])
                    moved += 1
                except Exception as e:
                    failed.append(f"{h['address']}: {e}")
        if not moved and not failed:
            return "该钱包没有需要迁移的托管委托"
        return f"已迁移 {moved} 个托管委托到当前钱包" + (f"；失败 {len(failed)} 个：{'; '.join(failed)}" if failed else "")

    # ---- 后台手动操作 ----
    async def reclaim_delegation(self, did: int) -> str:
        async with self._lock:
            d = await self.db.get_delegation(did)
            if not d or d["status"] not in ("active", "failed"):
                return "委托不存在或已回收"
            await _chain(self.tron.undelegate_energy(d["receiver"], d["sun"], owner=d["owner"], resource=d["resource"]))
            await self.db.delegation_attempt(did, "done")
        return f"已回收 #{did} {d['energy']:,} 能量"

    async def stop_hosting(self, addr: str) -> str:
        async with self._lock:
            h = await self.db.get_hosting(addr)
            if not h:
                return "托管地址不存在"
            if h["delegated_sun"]:
                await _chain(self.tron.undelegate_energy(addr, h["delegated_sun"], owner=h["owner"]))
            await self.db.update_hosting(addr, remaining=0, delegated_sun=0, baseline=0)
        return f"已停用 {addr}（原剩余 {h['remaining']} 笔）"


# ======================= TRX 闪兑 =======================
class SwapService:
    def __init__(self, cfg: Config, tron: TronService, rs: RuntimeSettings, advances=None):
        self.cfg, self.tron, self.rs = cfg, tron, rs
        self.advances = advances  # AdvanceService：闪兑时自动扣还 TRX 预支

    async def market_usdt_for_trx(self, trx_sun: int) -> int:
        """按市价（不含手续费）把 TRX 折算为 USDT，用于 USDT 标价。"""
        return await self.tron.quote(trx_sun, [self.cfg.wtrx, self.cfg.usdt])

    async def trx_for_usdt_after_fee(self, usdt: int) -> int:
        """USDT 充值折算 TRX：按市价并扣闪兑手续费。"""
        return await self.tron.quote(self._net(usdt), [self.cfg.usdt, self.cfg.wtrx])

    def _net(self, amount: int) -> int:
        return int(amount * (100 - self.rs.swap_fee_pct) / 100)

    def _min_out(self, expected: int) -> int:
        return int(expected * (100 - self.cfg.swap_slippage_pct) / 100)

    async def rates(self) -> tuple[float, float]:
        """返回 (1 USDT 可得 TRX, 100 TRX 可得 USDT)，已扣手续费。"""
        trx = await self.tron.quote(self._net(1 * SUN), [self.cfg.usdt, self.cfg.wtrx])
        usdt = await self.tron.quote(self._net(100 * SUN), [self.cfg.wtrx, self.cfg.usdt])
        return trx / SUN, usdt / SUN

    async def usdt_to_trx(self, sender: str, amount: int) -> str:
        net = self._net(amount)
        note = ""
        if self.advances:  # 先扣还该地址的 TRX 预支（以 USDT 留在服务钱包）
            net, note = await self.advances.settle_from_swap(sender, net)
            if net <= 0:
                return f"{amount / SUN} USDT 全部用于归还预支{note}"
        expected = await self.tron.quote(net, [self.cfg.usdt, self.cfg.wtrx])
        txid = await self.tron.swap_usdt_to_trx(net, self._min_out(expected), sender)
        return f"{amount / SUN} USDT → ≈{expected / SUN:.4f} TRX → {sender} tx={txid}{note}"

    async def trx_to_usdt(self, sender: str, sun: int) -> str:
        net = self._net(sun)
        expected = await self.tron.quote(net, [self.cfg.wtrx, self.cfg.usdt])
        txid = await self.tron.swap_trx_to_usdt(net, self._min_out(expected), sender)
        return f"{sun / SUN} TRX → ≈{expected / SUN:.4f} USDT → {sender} tx={txid}"


# ======================= 订单 / 余额 / 返佣 =======================
KIND_NAMES = {"package": "笔数套餐", "premium": "飞机会员", "energy": "能量购买", "bandwidth": "带宽购买",
              "topup": "余额充值"}
MAX_PENDING_ORDERS = 3


class OrderService:
    def __init__(self, cfg: Config, db: DB, notify: Notifier, rs: RuntimeSettings, energy: EnergyService,
                 swap: "SwapService | None" = None):
        self.cfg, self.db, self.notify, self.rs, self.energy, self.swap = cfg, db, notify, rs, energy, swap

    # ---------- 折扣 ----------
    async def discount_pct(self, user_id: int) -> float:
        """首单优惠与会员等级折扣取较大者。"""
        spend = await self.db.user_spend(user_id)
        pct = self.rs.first_order_pct if spend == 0 else 0
        for t in self.rs.vip_tiers:
            if spend >= t.spend * SUN:
                pct = max(pct, t.pct)
        return pct

    async def price(self, user_id: int, base_trx: int) -> int:
        """折后价（sun），取整到 0.01 TRX，便于用户核对。"""
        pct = await self.discount_pct(user_id)
        return int(round(base_trx * (100 - pct) / 100, 2) * SUN)

    async def vip_info(self, user_id: int) -> dict:
        spend = await self.db.user_spend(user_id)
        cur = next((t for t in reversed(self.rs.vip_tiers) if spend >= t.spend * SUN), None)
        nxt = next((t for t in self.rs.vip_tiers if spend < t.spend * SUN), None)
        return {"spend": spend, "pct": await self.discount_pct(user_id), "tier": cur, "next": nxt}

    # ---------- 链上转账支付（唯一金额识别）----------
    async def _check_pending(self, user_id: int):
        if await self.db.count_pending_orders(user_id) >= MAX_PENDING_ORDERS:
            raise ValueError(f"你有 {MAX_PENDING_ORDERS} 个待支付订单，请先完成支付或等待其过期")

    async def _to_usdt(self, trx_sun: int) -> int:
        """按实时汇率把 TRX 价格折算为 USDT（向上取整到 0.01 USDT）。"""
        if not self.swap:
            raise ValueError("暂不支持 USDT 支付")
        usdt = await self.swap.market_usdt_for_trx(trx_sun)
        return -(-usdt // 10_000) * 10_000

    async def _create(self, user_id: int, kind: str, plan: dict, target: str, price_sun: int, currency: str):
        await self._check_pending(user_id)
        if currency == "USDT":
            if not self.rs.usdt_pay:
                raise ValueError("暂未开放 USDT 支付")
            base = await self._to_usdt(price_sun)
            return await self.db.create_order(user_id, kind, {**plan, "price_trx": price_sun / SUN}, target, base,
                                              self.cfg.order_ttl, "USDT", price_sun)
        return await self.db.create_order(user_id, kind, plan, target, price_sun, self.cfg.order_ttl, "TRX", price_sun)

    async def create_package(self, user_id: int, plan: PackagePlan, address: str, currency: str = "TRX"):
        price = await self.price(user_id, plan.trx)
        return await self._create(user_id, "package", asdict(plan), address, price, currency)

    async def create_premium(self, user_id: int, plan: PremiumPlan, username: str, currency: str = "TRX"):
        price = await self.price(user_id, plan.trx)
        return await self._create(user_id, "premium", asdict(plan), username, price, currency)

    async def create_topup(self, user_id: int, amount: float, currency: str = "TRX"):
        """充值：TRX 按金额入账；USDT 按到账时的实时汇率（扣闪兑手续费）折算 TRX 入账。"""
        await self.db.ensure_user(user_id)
        if currency == "USDT":
            if not self.rs.usdt_pay or not self.swap:
                raise ValueError("暂未开放 USDT 充值")
            if amount < 1:
                raise ValueError("USDT 充值最低 1 USDT")
            await self._check_pending(user_id)
            return await self.db.create_order(user_id, "topup", {"usdt": amount}, "", int(amount * SUN),
                                              self.cfg.order_ttl, "USDT", 0)
        if amount < self.rs.topup_min:
            raise ValueError(f"最低充值 {self.rs.topup_min:g} TRX")
        await self._check_pending(user_id)
        return await self.db.create_order(user_id, "topup", {"trx": amount}, "", int(amount) * SUN,
                                          self.cfg.order_ttl, "TRX", 0)

    async def try_pay(self, sender: str, sun: int, txid: str, currency: str = "TRX") -> str | None:
        """若金额匹配待支付订单则处理并返回说明，否则返回 None。"""
        o = await self.db.match_order(sun, self.cfg.order_ttl, currency)
        if not o or not await self.db.claim_order(o["id"], txid):
            return None
        return await self._fulfill(await self.db.get_order(o["id"]), sender)

    # ---------- 余额支付 ----------
    async def _debit_order(self, user_id: int, kind: str, plan: dict, target: str, cost: int):
        u = await self.db.get_user(user_id)
        if not u or u["balance"] < cost:
            raise ValueError(f"余额不足，需要 {cost / SUN:g} TRX，当前 {(u['balance'] if u else 0) / SUN:g} TRX")
        o = await self.db.insert_paid_order(user_id, kind, plan, target, cost)
        try:
            await self.db.change_balance(user_id, -cost, "purchase", f"订单#{o['id']} {KIND_NAMES[kind]}")
        except ValueError:
            await self.db.set_order_status(o["id"], "cancelled")
            raise
        return o

    async def pay_package_with_balance(self, user_id: int, plan: PackagePlan, address: str) -> str:
        cost = await self.price(user_id, plan.trx)
        o = await self._debit_order(user_id, "package", asdict(plan), address, cost)
        return await self._fulfill(o)

    async def pay_premium_with_balance(self, user_id: int, plan: PremiumPlan, username: str) -> str:
        cost = await self.price(user_id, plan.trx)
        o = await self._debit_order(user_id, "premium", asdict(plan), username, cost)
        return await self._fulfill(o)

    async def buy_energy_with_balance(self, user_id: int, plan: EnergyPlan, address: str) -> str:
        if not await self.energy.can_supply(plan.energy):
            raise ValueError("能量库存不足，请稍后再试或选择更小的套餐")
        cost = await self.price(user_id, plan.trx)
        o = await self._debit_order(user_id, "energy", asdict(plan), address, cost)
        try:
            detail = await self.energy.rent(address, plan)
        except Exception as e:
            log.exception("余额购买能量失败 订单#%s", o["id"])
            await self.db.change_balance(user_id, cost, "refund", f"订单#{o['id']} 委托失败退回")
            await self.db.set_order_status(o["id"], "cancelled")
            raise RuntimeError("能量委托失败（地址可能未激活），费用已退回余额") from e
        await self.db.set_order_status(o["id"], "done")
        await self._commission(user_id, cost, o["id"])
        return detail

    async def buy_bandwidth_with_balance(self, user_id: int, plan: BandwidthPlan, address: str) -> str:
        cost = await self.price(user_id, plan.trx)
        o = await self._debit_order(user_id, "bandwidth", asdict(plan), address, cost)
        try:
            detail = await self.energy.rent_bandwidth(address, plan)
        except Exception as e:
            log.exception("余额购买带宽失败 订单#%s", o["id"])
            await self.db.change_balance(user_id, cost, "refund", f"订单#{o['id']} 委托失败退回")
            await self.db.set_order_status(o["id"], "cancelled")
            raise RuntimeError("带宽委托失败（地址可能未激活或带宽库存不足），费用已退回余额") from e
        await self.db.set_order_status(o["id"], "done")
        await self._commission(user_id, cost, o["id"])
        return detail

    # ---------- 托管自动续费 ----------
    async def auto_renew(self, h) -> int:
        """托管笔数用完时从余额自动续购；返回续购后的剩余笔数（失败返回 0 并通知用户）。"""
        plans = sorted(self.rs.package_plans, key=lambda p: p.count)
        plan = next((p for p in plans if p.count == h["renew_count"]), plans[0] if plans else None)
        if not plan:
            return 0
        try:
            await self.pay_package_with_balance(h["user_id"], plan, h["address"])
        except ValueError as e:
            await self.notify.user(h["user_id"], f"⚠️ 托管地址 <code>{h['address']}</code> 自动续费失败：{e}\n请充值后在「✅ 我的托管」续购。")
            return 0
        row = await self.db.get_hosting_row(h["address"])
        return row["remaining"] if row else 0

    # ---------- 履约 ----------
    def _value(self, o) -> int:
        """订单折合 TRX 价值（返佣/报表用）。"""
        return o["value_trx"] if o["value_trx"] is not None else o["amount_sun"]

    async def _fulfill(self, o, sender: str | None = None) -> str:
        plan = json.loads(o["plan"])
        oid, uid = o["id"], o["user_id"]
        cur = o["currency"] if "currency" in o.keys() else "TRX"

        if o["kind"] == "topup":
            if cur == "USDT":
                credit = await self.swap.trx_for_usdt_after_fee(o["amount_sun"])
                ref = f"订单#{oid} {o['amount_sun'] / SUN:g} USDT 折算"
                await self.db.update_order_value(oid, 0)
            else:
                credit, ref = o["amount_sun"], f"订单#{oid}"
            bal = await self.db.change_balance(uid, credit, "topup", ref)
            await self.db.set_order_status(oid, "done")
            paid = f"{o['amount_sun'] / SUN:g} {cur}" + (f"（折合 {credit / SUN:g} TRX）" if cur == "USDT" else "")
            await self.notify.user(uid, f"✅ 充值 {paid} 已到账，当前余额 <b>{bal / SUN:g}</b> TRX")
            return f"充值订单 #{oid} {paid} → 用户 {uid}"

        if o["kind"] == "package":
            await self.db.add_hosting(o["target"], uid, plan["count"])
            await self.db.set_order_status(oid, "done")
            await self.notify.user(
                uid,
                f"✅ 订单 #{oid} 已完成\n已为 <code>{o['target']}</code> 开通 <b>{plan['count']}</b> 笔托管，能量将自动补充。",
            )
            await self._commission(uid, self._value(o), oid)
            return f"套餐订单 #{oid} {plan['count']}笔 → {o['target']}"

        if o["kind"] == "premium":  # 需人工开通
            await self.notify.user(uid, f"✅ 订单 #{oid} 已付款，正在为 @{o['target']} 开通会员，请稍候。")
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ 已开通", callback_data=f"adm:pm:ok:{oid}"),
                InlineKeyboardButton(text="↩️ 退款到余额", callback_data=f"adm:pm:no:{oid}"),
            ]])
            await self.notify.admin(
                f"🆕 飞机会员待开通\n订单 #{oid}  @{o['target']}  {plan['months']} 个月\n"
                f"付款方式 {'余额' if o['txid'] == 'balance' else (sender or '') + ' ' + cur}\n开通后点下方按钮或在后台操作",
                markup,
            )
            await self._commission(uid, self._value(o), oid)
            return f"会员订单 #{oid} 待人工开通"

        raise RuntimeError(f"未知订单类型 {o['kind']}")

    async def _commission(self, user_id: int, spent: int, oid: int):
        if self.rs.ref_pct <= 0:
            return
        u = await self.db.get_user(user_id)
        inviter = u["inviter_id"] if u else None
        amount = int(spent * self.rs.ref_pct / 100)
        if not inviter or amount <= 0:
            return
        bal = await self.db.change_balance(inviter, amount, "commission", f"订单#{oid} 用户{user_id}")
        await self.notify.user(inviter, f"🎁 你邀请的用户完成消费，返佣 <b>{amount / SUN:g}</b> TRX 已入余额（当前 {bal / SUN:g}）")

    # ---------- 红包码 ----------
    async def redeem(self, user_id: int, code: str) -> str:
        code = (code or "").strip().upper()
        if not code:
            raise ValueError("请输入红包码")
        amount, bal = await self.db.redeem_coupon(code, user_id)
        return f"🧧 领取成功，{amount / SUN:g} TRX 已计入余额（当前 {bal / SUN:g}）"

    # ---------- 后台 ----------
    async def complete_premium(self, oid: int) -> str:
        o = await self.db.get_order(oid)
        if not o or o["kind"] != "premium":
            return "订单不存在"
        if o["status"] != "paid":
            return f"订单状态为 {o['status']}，无法完成"
        await self.db.set_order_status(oid, "done")
        await self.notify.user(o["user_id"], f"🎉 订单 #{oid} 飞机会员已开通，感谢使用！")
        return f"订单 #{oid} 已标记完成"

    async def refund_premium(self, oid: int) -> str:
        """已付款但无法开通的会员订单：退回用户余额，并尽量扣回已发放的邀请返佣。"""
        o = await self.db.refund_order_to_balance(oid)
        if not o:
            raise ValueError("只能退款“已付款”的飞机会员订单")
        note = ""
        c = await self.db.commission_for_order(oid)
        if c:
            try:
                await self.db.change_balance(c["user_id"], -c["delta"], "admin", f"订单#{oid} 退款，扣回返佣")
            except ValueError:
                note = f"；邀请人 {c['user_id']} 余额不足，返佣 {c['delta'] / SUN:g} TRX 未能扣回"
        await self.notify.user(
            o["user_id"],
            f"↩️ 订单 #{oid} 已退款，{o['amount_sun'] / SUN:g} TRX 已退回余额（当前 {o['balance'] / SUN:g}）",
        )
        return f"订单 #{oid} 已退款 {o['amount_sun'] / SUN:g} TRX 到用户余额{note}"

    async def cancel(self, oid: int) -> str:
        o = await self.db.get_order(oid)
        if not o or o["status"] != "pending":
            return "只能取消待支付订单"
        await self.db.set_order_status(oid, "cancelled")
        return f"订单 #{oid} 已取消"


# ======================= 退款 =======================
class RefundService:
    def __init__(self, db: DB, tron: TronService):
        self.db, self.tron = db, tron

    async def refund(self, txid: str, amount: int, note: str = "") -> str:
        tx = await self.db.get_tx(txid)
        if not tx:
            raise ValueError("入账记录不存在")
        if not 0 < amount <= tx["amount"]:
            raise ValueError("退款金额须大于 0 且不超过原金额")
        prev = await self.db.lock_for_refund(txid)
        if prev is None:
            raise ValueError("只能退款“失败/未识别”的入账，或该笔正在退款中")
        warn = ""
        try:
            # 从收到这笔款的钱包原路退回（切换钱包后旧钱包的入账也能正确退款）
            if tx["kind"] == "USDT":
                rtx = await self.tron.send_usdt(tx["sender"], amount, owner=tx["wallet"])
            else:
                rtx = await self.tron.send_trx(tx["sender"], amount, owner=tx["wallet"])
        except TxUnconfirmed as e:  # 已广播：不得回滚重试，否则可能重复退款
            rtx, warn = e.txid, "（交易未确认，请在区块浏览器核查）"
        except Exception:
            await self.db.finish_tx(txid, prev, tx["detail"] or "")  # 未广播，回滚状态允许重试
            raise
        detail = (f"{tx['detail'] or ''} | 已退款 {amount / SUN:g} {tx['kind']} tx={rtx}{warn}"
                  + (f" ({note})" if note else ""))
        await self.db.finish_tx(txid, "refunded", detail)
        return f"已退款 {amount / SUN:g} {tx['kind']} → {tx['sender']}{warn}"


# ======================= 余额 / 能量告警 =======================
class AlertService:
    INTERVAL = 300      # 每 5 分钟检查
    REPEAT = 3600       # 同类告警 1 小时内不重复

    def __init__(self, tron: TronService, notify: Notifier, rs: RuntimeSettings):
        self.tron, self.notify, self.rs = tron, notify, rs
        self._last: dict[str, float] = {}

    async def _alert(self, key: str, text: str):
        t = now()
        if t - self._last.get(key, 0) >= self.REPEAT:
            self._last[key] = t
            await self.notify.admin(text)

    async def loop(self):
        while True:
            try:
                s = await self.tron.wallet_status()
                if s["trx"] < self.rs.alert_min_trx:
                    await self._alert("trx", f"⚠️ 服务钱包 TRX 余额不足：{s['trx']:.2f}（阈值 {self.rs.alert_min_trx:g}）")
                else:
                    self._last.pop("trx", None)
                if s["energy_available"] < self.rs.alert_min_energy:
                    await self._alert(
                        "energy",
                        f"⚠️ 服务钱包可用能量不足：{s['energy_available']:,}（阈值 {self.rs.alert_min_energy:,}），"
                        "请追加质押或等待恢复",
                    )
                else:
                    self._last.pop("energy", None)
            except Exception:
                log.exception("告警检查失败")
            await asyncio.sleep(self.INTERVAL)


# ======================= 提现（人工审核）=======================
class WithdrawService:
    def __init__(self, db: DB, tron: TronService, notify: Notifier, rs: RuntimeSettings, tg_approve: bool = False):
        self.db, self.tron, self.notify, self.rs = db, tron, notify, rs
        self.tg_approve = tg_approve

    def needs_dual(self, w) -> bool:
        return self.rs.withdraw_dual_threshold > 0 and w["amount"] >= self.rs.withdraw_dual_threshold * SUN

    async def _risk_check(self, user_id: int, amount: int):
        rs = self.rs
        if rs.withdraw_max_single > 0 and amount > rs.withdraw_max_single * SUN:
            raise ValueError(f"单笔最多提现 {rs.withdraw_max_single:g} TRX")
        if rs.withdraw_daily_user > 0:
            used = await self.db.withdrawn_since(user_id, now() - 86400)
            if used + amount > rs.withdraw_daily_user * SUN:
                left = max(rs.withdraw_daily_user * SUN - used, 0)
                raise ValueError(f"24 小时内最多提现 {rs.withdraw_daily_user:g} TRX，当前还可提 {left / SUN:g} TRX")
        if rs.withdraw_new_user_hours > 0:
            u = await self.db.get_user(user_id)
            age_h = (now() - u["first_seen"]) / 3600 if u else 0
            if age_h < rs.withdraw_new_user_hours:
                raise ValueError(f"新用户注册 {rs.withdraw_new_user_hours:g} 小时后才能提现，"
                                 f"还需等待 {rs.withdraw_new_user_hours - age_h:.1f} 小时")

    async def request(self, user_id: int, amount_trx: float, address: str):
        amount = round(amount_trx * SUN)
        fee = round(self.rs.withdraw_fee * SUN)
        if amount < self.rs.withdraw_min * SUN:
            raise ValueError(f"最低提现 {self.rs.withdraw_min:g} TRX")
        if amount <= fee:
            raise ValueError("提现金额必须大于手续费")
        if address in self.tron.owners:
            raise ValueError("不能提现到本服务的钱包地址")
        await self._risk_check(user_id, amount)
        w = await self.db.request_withdrawal(user_id, amount, fee, address)  # 查重+扣款+建单 原子完成
        dual = "\n⚠️ 大额提现，需两位管理员审批" if self.needs_dual(w) else ""
        markup = None
        if self.tg_approve:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ 通过", callback_data=f"adm:wd:ok:{w['id']}"),
                InlineKeyboardButton(text="❌ 驳回", callback_data=f"adm:wd:no:{w['id']}"),
            ]])
        await self.notify.admin(
            f"💸 新提现申请 #{w['id']}\n用户 {user_id}\n金额 {amount / SUN:g} TRX（到账 {(amount - fee) / SUN:g}）\n"
            f"地址 <code>{address}</code>{dual}\n" + ("可直接在此审批，或到后台「提现审核」" if markup else "请在后台「提现审核」处理"),
            markup,
        )
        return w

    async def approve(self, wid: int, actor: str = "admin") -> str:
        w = await self.db.get_withdrawal(wid)
        if not w or w["status"] != "pending":
            raise ValueError("只能审核“待审核”的提现")
        if self.needs_dual(w):
            first = w["approvals"]
            if not first:
                if not await self.db.add_withdraw_approval(wid, actor):
                    raise ValueError("提现状态已变化，请刷新")
                await self.notify.admin(f"📝 大额提现 #{wid} 已由 {actor} 初审通过，等待另一位管理员复核打款")
                return f"提现 #{wid} 已初审（1/2），需另一位管理员复核后打款"
            if first == actor:
                raise ValueError("大额提现需由另一位管理员复核，不能由初审人打款")
        if not await self.db.transition_withdrawal(wid, "pending", "processing"):
            raise ValueError("只能审核“待审核”的提现")
        net = w["amount"] - w["fee"]
        warn = ""
        try:
            txid = await self.tron.send_trx(w["address"], net)
        except TxUnconfirmed as e:  # 已广播：标记完成并提示核查，绝不回到待审核（防重复打款）
            txid, warn = e.txid, "（交易未确认，请在区块浏览器核查）"
        except Exception:
            await self.db.transition_withdrawal(wid, "processing", "pending")  # 未广播，可安全重试
            raise
        await self.db.transition_withdrawal(wid, "processing", "done", txid=txid, note=warn or None)
        await self.notify.user(
            w["user_id"],
            f"✅ 提现 #{wid} 已打款\n{net / SUN:g} TRX → <code>{w['address']}</code>\n交易：<code>{txid}</code>",
        )
        return f"提现 #{wid} 已打款 {net / SUN:g} TRX{warn}"

    async def reject(self, wid: int, note: str) -> str:
        if not note:
            raise ValueError("请填写驳回原因")
        w = await self.db.get_withdrawal(wid)
        if not w or not await self.db.transition_withdrawal(wid, "pending", "rejected", note=note):
            raise ValueError("只能驳回“待审核”的提现")
        bal = await self.db.change_balance(w["user_id"], w["amount"], "refund", f"提现 #{wid} 驳回退回")
        await self.notify.user(
            w["user_id"],
            f"❌ 提现 #{wid} 未通过：{note}\n{w['amount'] / SUN:g} TRX 已退回余额（当前 {bal / SUN:g}）",
        )
        return f"提现 #{wid} 已驳回，金额已退回用户余额"


# ======================= 数据库备份 =======================
class BackupService:
    INTERVAL = 24 * 3600

    def __init__(self, cfg: Config, db: DB, notify: Notifier):
        self.cfg, self.db, self.notify = cfg, db, notify

    async def run_once(self) -> str:
        import os
        from datetime import datetime
        os.makedirs(self.cfg.backup_dir, exist_ok=True)
        path = os.path.join(self.cfg.backup_dir, f"bot-{datetime.now():%Y%m%d-%H%M%S}.db")
        await self.db.backup_to(path)
        files = sorted(f for f in os.listdir(self.cfg.backup_dir) if f.startswith("bot-") and f.endswith(".db"))
        for old in files[:-self.cfg.backup_keep]:
            os.remove(os.path.join(self.cfg.backup_dir, old))
        return path

    async def loop(self):
        if self.cfg.db_path == ":memory:":
            return
        await asyncio.sleep(60)
        while True:
            try:
                log.info("数据库已备份: %s", await self.run_once())
            except Exception as e:
                log.exception("数据库备份失败")
                await self.notify.admin(f"⚠️ 数据库备份失败：{e}")
            await asyncio.sleep(self.INTERVAL)


# ======================= 热钱包超额归集到冷钱包 =======================
class ColdSweepService:
    """服务钱包余额超过后台设置的上限时，把超出部分转到 .env 配置的冷钱包。冷钱包地址只能在 .env 修改。"""
    INTERVAL = 600
    MARGIN = 1.1  # 超过上限 10% 才归集，避免频繁小额转账

    def __init__(self, cfg: Config, tron: TronService, notify: Notifier, rs: RuntimeSettings):
        self.cfg, self.tron, self.notify, self.rs = cfg, tron, notify, rs

    def enabled(self) -> bool:
        return bool(self.cfg.cold_wallet) and (self.rs.hot_max_trx > 0 or self.rs.hot_max_usdt > 0)

    async def run_once(self) -> list[str]:
        if not self.enabled():
            return []
        cold = self.cfg.cold_wallet
        if cold in self.tron.owners:
            raise RuntimeError("COLD_WALLET 不能是服务钱包自身")
        st = await self.tron.wallet_status()
        done = []
        if self.rs.hot_max_usdt > 0 and st["usdt"] > self.rs.hot_max_usdt * self.MARGIN:
            amt = int(round((st["usdt"] - self.rs.hot_max_usdt) * SUN))
            tx = await _chain(self.tron.send_usdt(cold, amt))
            done.append(f"{amt / SUN:,.2f} USDT tx={tx}")
        if self.rs.hot_max_trx > 0 and st["trx"] > self.rs.hot_max_trx * self.MARGIN:
            amt = int((st["trx"] - self.rs.hot_max_trx) * SUN)
            tx = await _chain(self.tron.send_trx(cold, amt))
            done.append(f"{amt / SUN:,.2f} TRX tx={tx}")
        if done:
            await self.notify.admin("🧊 热钱包超额，已归集到冷钱包\n<code>" + cold + "</code>\n" + "\n".join(done))
        return done

    async def loop(self):
        while True:
            try:
                await self.run_once()
            except Exception as e:
                log.exception("冷钱包归集失败")
                await self.notify.admin(f"⚠️ 冷钱包归集失败：{html.escape(str(e))}")
            await asyncio.sleep(self.INTERVAL)


# ======================= TRX 预支 =======================
class AdvanceService:
    """先借少量 TRX 给用户地址（用于支付 USDT 转账手续费），用户之后转入 USDT 闪兑时自动扣还。
    风控：地址需持有足够 USDT；同一地址/账号同时只能一笔；全局未还笔数上限。"""

    def __init__(self, cfg: Config, db: DB, tron: TronService, notify: Notifier, rs: RuntimeSettings):
        self.cfg, self.db, self.tron, self.notify, self.rs = cfg, db, tron, notify, rs

    async def request(self, user_id: int, address: str) -> str:
        rs = self.rs
        if rs.advance_trx <= 0:
            raise ValueError("暂未开放 TRX 预支")
        if address in self.tron.owners:
            raise ValueError("地址无效")
        count, _ = await self.db.count_open_advances()
        if count >= rs.advance_max_open:
            raise ValueError("预支名额已满，请稍后再试")
        info = await self.tron.account_info(address)
        if not info.get("activated") or info.get("usdt", 0) < rs.advance_min_usdt:
            raise ValueError(f"该地址需持有至少 {rs.advance_min_usdt:g} USDT 才能预支")
        principal = int(rs.advance_trx * SUN)
        owe = principal + int(rs.advance_fee * SUN)
        aid = await self.db.create_advance(address, user_id, principal, owe)
        try:
            txid = await self.tron.send_trx(address, principal)
        except TxUnconfirmed as e:
            txid = e.txid
        except Exception:
            await self.db.update_advance(aid, status="failed", note="发送失败")
            raise
        await self.db.update_advance(aid, txid=txid)
        await self.notify.admin(f"💳 TRX 预支 #{aid}：{principal / SUN:g} TRX → <code>{address}</code>（用户 {user_id}）")
        return (f"✅ 已预支 {principal / SUN:g} TRX 到 <code>{address}</code>\n"
                f"待还 {owe / SUN:g} TRX（含手续费 {rs.advance_fee:g}）。\n"
                "之后从该地址向本服务转入 USDT 闪兑时将自动扣还。")

    async def settle_from_swap(self, sender: str, net_usdt: int) -> tuple[int, str]:
        """闪兑前扣还预支：返回 (剩余用于兑换的 USDT, 说明)。"""
        adv = await self.db.open_advance(sender)
        if not adv:
            return net_usdt, ""
        need = await self.tron.quote_in(adv["amount"], [self.cfg.usdt, self.cfg.wtrx])
        if net_usdt >= need:
            await self.db.update_advance(adv["id"], status="repaid", amount=0, note=f"闪兑扣还 {need / SUN:g} USDT")
            await self.notify.user(adv["user_id"], f"✅ TRX 预支 #{adv['id']} 已从本次闪兑中扣还，感谢使用！")
            return net_usdt - need, f"（已扣还预支 {adv['amount'] / SUN:g} TRX）"
        covered = await self.tron.quote(net_usdt, [self.cfg.usdt, self.cfg.wtrx])
        left = max(adv["amount"] - covered, 0)
        await self.db.update_advance(adv["id"], amount=left, note=f"部分扣还 {covered / SUN:g} TRX")
        return 0, f"（部分扣还预支，仍欠 {left / SUN:g} TRX）"

    async def write_off(self, aid: int, note: str) -> str:
        a = await self.db.get_advance(aid)
        if not a or a["status"] != "open":
            raise ValueError("只能处理未还清的预支")
        await self.db.update_advance(aid, status="written_off", note=note or "核销")
        return f"预支 #{aid} 已核销（{a['amount'] / SUN:g} TRX 计入坏账）"

    async def mark_repaid(self, aid: int, note: str) -> str:
        a = await self.db.get_advance(aid)
        if not a or a["status"] != "open":
            raise ValueError("只能处理未还清的预支")
        await self.db.update_advance(aid, status="repaid", amount=0, note=note or "人工确认已还")
        return f"预支 #{aid} 已标记为已还清"
