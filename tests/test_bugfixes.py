"""缺陷修复的回归测试：每个用例对应一个已修复的 bug。"""
import asyncio
import re
import time

import pytest

from app.config import SUN, EnergyPlan, PackagePlan
from app.db import ORDER_GRACE
from app.services import EnergyService, OrderService, RefundService, WithdrawService
from tests.conftest import ADDR, ADDR2, FakeTron


def _orders(cfg, db, tron, notify, rs):
    return OrderService(cfg, db, notify, rs, EnergyService(cfg, db, tron, notify, rs))


# ---- #1 广播后确认超时：不得回滚重试（防重复打款）----
async def test_withdraw_unconfirmed_is_not_retryable(db, tron, notify, rs):
    await db.touch_user(1, "u"); await db.change_balance(1, 50 * SUN, "admin")
    wd = WithdrawService(db, tron, notify, rs)
    w = await wd.request(1, 20, ADDR2)
    tron.unconfirmed = True
    msg = await wd.approve(w["id"])
    assert "未确认" in msg
    row = await db.get_withdrawal(w["id"])
    assert row["status"] == "done" and row["txid"] == "c" * 64
    with pytest.raises(ValueError):
        await wd.approve(w["id"])                                    # 不能再次打款


async def test_refund_unconfirmed_is_not_retryable(db, tron):
    await db.claim_tx("x", "TRX", ADDR, 10 * SUN); await db.finish_tx("x", "failed")
    tron.unconfirmed = True
    assert "未确认" in await RefundService(db, tron).refund("x", 10 * SUN)
    assert (await db.get_tx("x"))["status"] == "refunded"
    with pytest.raises(ValueError):
        await RefundService(db, tron).refund("x", 10 * SUN)


# ---- #6 委托确认超时仍需记录，保证到期回收；余额购买不应退款 ----
async def test_rent_unconfirmed_still_recorded(cfg, db, tron, notify, rs):
    await db.touch_user(1, "u"); await db.change_balance(1, 10 * SUN, "admin")
    tron.unconfirmed = True
    await _orders(cfg, db, tron, notify, rs).buy_energy_with_balance(1, EnergyPlan(3, 65000, 1), ADDR2)
    assert len(await db.list_delegations("active")) == 1
    assert (await db.get_user(1))["balance"] == 7 * SUN             # 已扣款，未错误退款


async def test_monitor_unconfirmed_swap_not_failed(cfg, db, tron, notify, rs):
    from app.monitor import PaymentMonitor

    class Swap:
        async def trx_to_usdt(self, s, a):
            from app.tron import TxUnconfirmed
            raise TxUnconfirmed("e" * 64)

    m = PaymentMonitor(cfg, db, tron, EnergyService(cfg, db, tron, notify, rs), Swap(),
                       _orders(cfg, db, tron, notify, rs), notify, rs)
    await db.claim_tx("t", "TRX", ADDR, 50 * SUN)
    await m._handle("TRX", "t", ADDR, 50 * SUN)
    assert (await db.get_tx("t"))["status"] == "done"                # 不进入“失败→退款”流程


# ---- #2 托管扣笔不覆盖并发续购 ----
async def test_hosting_usage_does_not_lose_concurrent_purchase(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_hosting(ADDR, 1, 5)
    await db.update_hosting(ADDR, delegated_sun=100, baseline=65000)
    tron.energy[ADDR] = 0

    async def buy_during_chain_call():                               # 链上回收期间用户续购 10 笔
        await db.add_hosting(ADDR, 1, 10)
    tron.hook = buy_during_chain_call
    await energy._check_hosting(await db.get_hosting(ADDR))
    assert (await db.get_hosting(ADDR))["remaining"] == 14           # 5 + 10 - 1


# ---- #7 管理员停用与后台循环并发不泄漏能量 ----
async def test_stop_hosting_vs_loop(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    energy._lock = asyncio.Lock()
    await db.add_hosting(ADDR, 1, 3)
    stale = await db.get_hosting(ADDR)
    await energy.stop_hosting(ADDR)
    # 后台循环拿着旧数据进入：在锁内重新读取后应不再委托
    async with energy._lock:
        h = await db.get_hosting_row(stale["address"])
        if h and (h["remaining"] > 0 or h["delegated_sun"] > 0):
            await energy._check_hosting(h)
    assert not any(c[0] == "delegate" for c in tron.calls)


async def test_expire_loop_does_not_revive_reclaimed(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_delegation(ADDR, 100, 65000, int(time.time()) - 1, "d")
    did = (await db.list_delegations("active"))[0]["id"]
    assert "已回收" in await energy.reclaim_delegation(did)
    assert not await db.delegation_attempt(did, "active", ("active",))   # 条件更新不会改回 active
    assert (await db.get_delegation(did))["status"] == "done"


async def test_reclaim_failed_delegation(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_delegation(ADDR, 100, 65000, int(time.time()), "d")
    did = (await db.list_delegations("active"))[0]["id"]
    await db.delegation_attempt(did, "failed")
    assert "已回收" in await energy.reclaim_delegation(did)


# ---- #3 余额并发一致性：流水合计 == 余额 ----
async def test_concurrent_balance_ledger_consistent(db):
    await db.ensure_user(1)
    await db.change_balance(1, 100 * SUN, "admin")

    async def op(i):
        try:
            await db.change_balance(1, (-7 if i % 2 else 3) * SUN, "admin")
        except ValueError:
            pass
    await asyncio.gather(*(op(i) for i in range(200)))
    bal = (await db.get_user(1))["balance"]
    total = sum(x["delta"] for x in await db.list_ledger(1, 10_000))
    assert bal == total and bal >= 0


# ---- #4 过期宽限期内到账仍按订单处理；更晚的同金额付款不自动闪兑 ----
async def test_late_payment_within_grace(cfg, db, tron, notify, rs):
    svc = _orders(cfg, db, tron, notify, rs)
    o = await svc.create_topup(1, 100)
    await db.conn.execute("UPDATE orders SET created_at=created_at-? WHERE id=?", (cfg.order_ttl + 60, o["id"]))
    await db.conn.commit()
    await db.expire_orders(cfg.order_ttl)
    assert (await db.get_order(o["id"]))["status"] == "expired"
    assert await svc.try_pay(ADDR, o["amount_sun"], "tx")             # 宽限期内仍可匹配
    assert (await db.get_user(1))["balance"] == o["amount_sun"]


async def test_very_late_payment_goes_to_manual(cfg, db, tron, notify, rs):
    from app.monitor import PaymentMonitor

    class Swap:
        async def trx_to_usdt(self, s, a):
            raise AssertionError("不应自动闪兑")

    svc = _orders(cfg, db, tron, notify, rs)
    o = await svc.create_topup(1, 100)
    await db.conn.execute("UPDATE orders SET created_at=created_at-?, status='expired' WHERE id=?",
                          (cfg.order_ttl + ORDER_GRACE + 60, o["id"]))
    await db.conn.commit()
    m = PaymentMonitor(cfg, db, tron, EnergyService(cfg, db, tron, notify, rs), Swap(), svc, notify, rs)
    await db.claim_tx("late", "TRX", ADDR, o["amount_sun"])
    await m._handle("TRX", "late", ADDR, o["amount_sun"])
    tx = await db.get_tx("late")
    assert tx["status"] == "ignored" and "疑似" in tx["detail"]


# ---- #5 并发创建订单金额不重复；宽限期内的过期金额不复用 ----
async def test_concurrent_orders_unique_amounts(cfg, db):
    orders = await asyncio.gather(*(db.create_order(i, "topup", {}, "", 100 * SUN, cfg.order_ttl) for i in range(300)))
    amounts = [o["amount_sun"] for o in orders]
    assert len(set(amounts)) == len(amounts)


# ---- #10 提现：并发重复提交只成功一笔；不能提到服务地址 ----
async def test_withdraw_double_submit(db, tron, notify, rs):
    await db.touch_user(1, "u"); await db.change_balance(1, 100 * SUN, "admin")
    wd = WithdrawService(db, tron, notify, rs)
    res = await asyncio.gather(*(wd.request(1, 20, ADDR2) for _ in range(5)), return_exceptions=True)
    assert sum(not isinstance(r, Exception) for r in res) == 1
    assert (await db.get_user(1))["balance"] == 80 * SUN
    with pytest.raises(ValueError, match="服务"):
        await wd.request(1, 20, FakeTron.address)
