import pytest

from app.config import SUN, EnergyPlan, PackagePlan, PremiumPlan
from app.services import AlertService, EnergyService, OrderService, RefundService
from tests.conftest import ADDR, ADDR2


@pytest.fixture
def svc(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    return OrderService(cfg, db, notify, rs, energy)


async def _user_with_balance(db, uid, trx, inviter=None):
    if inviter:
        await db.touch_user(inviter, "inv")
    await db.touch_user(uid, "u", inviter)
    if trx:
        await db.change_balance(uid, trx * SUN, "admin", "init")


async def test_topup_via_chain(svc, db, notify):
    o = await svc.create_topup(1, 100)
    assert await svc.try_pay(ADDR, o["amount_sun"], "tx1")
    assert (await db.get_user(1))["balance"] == o["amount_sun"]
    assert (await db.get_order(o["id"]))["status"] == "done"
    assert await svc.try_pay(ADDR, o["amount_sun"], "tx2") is None   # 不会重复入账


async def test_topup_min(svc, rs):
    with pytest.raises(ValueError, match="最低充值"):
        await svc.create_topup(1, int(rs.topup_min) - 1)


async def test_buy_energy_with_balance_any_address(svc, db, tron):
    await _user_with_balance(db, 1, 10)
    await svc.buy_energy_with_balance(1, EnergyPlan(3, 65000, 1), ADDR2)
    assert tron.calls == [("delegate", ADDR2, 65000 * 100)]
    assert (await db.get_user(1))["balance"] == 7 * SUN
    assert (await db.user_orders(1))[0]["status"] == "done"


async def test_buy_energy_failure_refunds(svc, db, tron):
    await _user_with_balance(db, 1, 10)
    tron.fail = True
    with pytest.raises(RuntimeError, match="已退回余额"):
        await svc.buy_energy_with_balance(1, EnergyPlan(3, 65000, 1), ADDR2)
    assert (await db.get_user(1))["balance"] == 10 * SUN
    assert (await db.user_orders(1))[0]["status"] == "cancelled"
    assert [x["reason"] for x in await db.list_ledger(1)][:2] == ["refund", "purchase"]


async def test_insufficient_balance(svc, db):
    await _user_with_balance(db, 1, 1)
    with pytest.raises(ValueError, match="余额不足"):
        await svc.pay_package_with_balance(1, PackagePlan(10, 25), ADDR)
    assert await db.user_orders(1) == []


async def test_package_with_balance_and_commission(svc, db, notify, rs):
    rs.ref_pct = 10
    await _user_with_balance(db, 2, 30, inviter=1)
    await svc.pay_package_with_balance(2, PackagePlan(10, 25), ADDR)
    assert (await db.get_hosting(ADDR))["remaining"] == 10
    assert (await db.get_user(2))["balance"] == 5 * SUN
    assert (await db.get_user(1))["balance"] == int(2.5 * SUN)            # 10% 返佣
    assert (await db.invite_stats(1))["earned"] == int(2.5 * SUN)
    assert any(uid == 1 and "返佣" in t for uid, t in notify.sent)


async def test_premium_chain_pay_notifies_admin_and_commission(svc, db, notify, rs):
    rs.ref_pct = 5
    await _user_with_balance(db, 2, 0, inviter=1)
    o = await svc.create_premium(2, PremiumPlan(3, 120), "someone")
    await svc.try_pay(ADDR, o["amount_sun"], "tx")
    assert (await db.get_order(o["id"]))["status"] == "paid"
    assert any(u == "admin" and "待开通" in t for u, t in notify.sent)
    assert (await db.get_user(1))["balance"] == int(120 * SUN * 0.05)   # 按标价计佣，不含识别尾数
    assert "已标记完成" in await svc.complete_premium(o["id"])


async def test_hosting_counts_usage(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_hosting(ADDR, 1, 2)
    tron.energy[ADDR] = 65000
    await energy._check_hosting(await db.get_hosting(ADDR))            # 首次委托
    assert (await db.get_hosting(ADDR))["delegated_sun"] > 0
    tron.energy[ADDR] = 0                                               # 用户转了一笔
    await energy._check_hosting(await db.get_hosting(ADDR))
    h = await db.get_hosting(ADDR)
    assert h["remaining"] == 1 and h["delegated_sun"] > 0               # 扣 1 笔并重新委托
    assert [c[0] for c in tron.calls] == ["delegate", "undelegate", "delegate"]


async def test_refund_service(db, tron):
    await db.claim_tx("x", "USDT", ADDR, 10 * SUN)
    await db.finish_tx("x", "failed", "err")
    r = RefundService(db, tron)
    tron.fail = True
    with pytest.raises(RuntimeError):
        await r.refund("x", 10 * SUN)
    assert (await db.get_tx("x"))["status"] == "failed"                 # 失败回滚
    tron.fail = False
    assert "已退款" in await r.refund("x", 9 * SUN)
    assert tron.calls == [("usdt", ADDR, 9 * SUN)]
    with pytest.raises(ValueError):
        await r.refund("x", SUN)                                        # 不可重复退


async def test_alert_throttle(tron, notify, rs):
    import asyncio
    a = AlertService(tron, notify, rs)
    a.INTERVAL = 0.02
    t = asyncio.create_task(a.loop())
    await asyncio.sleep(0.15)
    t.cancel()
    assert len([x for x in notify.sent if x[0] == "admin"]) == 2
