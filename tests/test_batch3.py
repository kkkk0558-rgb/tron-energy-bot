"""第 3 批：折扣、USDT 支付、带宽、自动续费、红包码、TRX 预支、利润报表、能量需求判断。"""
import asyncio
import time

import pytest

from app.config import SUN, BandwidthPlan, PackagePlan, VipTier
from app.services import AdvanceService, EnergyService, OrderService, SwapService
from tests.conftest import ADDR, ADDR2


@pytest.fixture
def svc(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    adv = AdvanceService(cfg, db, tron, notify, rs)
    swap = SwapService(cfg, tron, rs, adv)
    orders = OrderService(cfg, db, notify, rs, energy, swap)
    energy.on_depleted = orders.auto_renew
    return type("S", (), {"energy": energy, "orders": orders, "swap": swap, "adv": adv})


async def _user(db, uid, trx=0, inviter=None):
    await db.touch_user(uid, "u", inviter)
    if trx:
        await db.change_balance(uid, trx * SUN, "admin")


# ---------------- 折扣 ----------------
async def test_first_order_and_vip_discount(svc, db, rs):
    rs.first_order_pct, rs.vip_tiers = 10, [VipTier(50, 3), VipTier(200, 5)]
    await _user(db, 1, 1000)
    assert await svc.orders.price(1, 25) == int(22.5 * SUN)            # 首单 9 折
    await svc.orders.pay_package_with_balance(1, PackagePlan(10, 25), ADDR)
    assert (await db.get_user(1))["balance"] == int(977.5 * SUN)
    assert await svc.orders.discount_pct(1) == 0                        # 首单后、未达 50
    await svc.orders.pay_package_with_balance(1, PackagePlan(50, 115), ADDR)
    assert await svc.orders.discount_pct(1) == 3                        # 累计 22.5+115 ≥ 50
    info = await svc.orders.vip_info(1)
    assert info["tier"].pct == 3 and info["next"].spend == 200


# ---------------- USDT 支付 ----------------
async def test_usdt_topup_via_chain(cfg, svc, db, tron, notify, rs):
    from app.monitor import PaymentMonitor
    o = await svc.orders.create_topup(1, 10, "USDT")
    assert o["currency"] == "USDT" and 10 * SUN < o["amount_sun"] < 11 * SUN
    m = PaymentMonitor(cfg, db, tron, svc.energy, svc.swap, svc.orders, notify, rs)
    await db.claim_tx("u1", "USDT", ADDR, o["amount_sun"], tron.address)
    await m._handle("USDT", "u1", ADDR, o["amount_sun"], tron.address)
    assert (await db.get_tx("u1"))["status"] == "done"
    bal = (await db.get_user(1))["balance"]                             # FakeTron: 1 USDT = 4 TRX，扣 3% 手续费
    assert bal == int(o["amount_sun"] * 0.97) * 4
    assert not any(c[0] == "swap_u2t" for c in tron.calls)              # 订单付款不会被当成闪兑


async def test_usdt_package_order(svc, db, rs):
    await _user(db, 1)
    o = await svc.orders.create_package(1, PackagePlan(10, 25), ADDR, "USDT")
    assert o["currency"] == "USDT" and o["value_trx"] == 25 * SUN
    assert 6_250_000 <= o["amount_sun"] < 7_260_000                    # 25 TRX ≈ 6.25 USDT（向上取整 + 尾数）
    rs.usdt_pay = False
    with pytest.raises(ValueError, match="USDT"):
        await svc.orders.create_package(1, PackagePlan(10, 25), ADDR, "USDT")


# ---------------- 带宽 ----------------
async def test_bandwidth_purchase(svc, db, tron):
    await _user(db, 1, 10)
    await svc.orders.buy_bandwidth_with_balance(1, BandwidthPlan(2, 5000, 24), ADDR2)
    d = (await db.list_delegations("active"))[0]
    assert d["resource"] == "BANDWIDTH" and d["energy"] == 5000
    assert (await db.get_user(1))["balance"] == 8 * SUN
    await svc.energy.reclaim_delegation(d["id"])                        # 回收也按带宽


# ---------------- 自动续费 ----------------
async def test_hosting_auto_renew(svc, db, tron, rs, notify):
    await _user(db, 1, 100)
    await db.add_hosting(ADDR, 1, 1)
    await db.set_auto_renew(ADDR, 1, True, 10)
    await db.update_hosting(ADDR, delegated_sun=100, baseline=65000, owner=tron.address)
    tron.energy[ADDR] = 0
    await svc.energy._check_hosting(await db.get_hosting(ADDR))
    h = await db.get_hosting(ADDR)
    assert h["remaining"] == 10 and h["delegated_sun"] > 0             # 用完 → 自动续购 10 笔并重新补能
    assert (await db.get_user(1))["balance"] == 75 * SUN
    assert any("自动续费" in t for _, t in notify.sent)


async def test_auto_renew_insufficient_balance(svc, db, tron, notify):
    await _user(db, 1, 1)
    await db.add_hosting(ADDR, 1, 1)
    await db.set_auto_renew(ADDR, 1, True, 10)
    await db.update_hosting(ADDR, delegated_sun=100, baseline=65000, owner=tron.address)
    tron.energy[ADDR] = 0
    await svc.energy._check_hosting(await db.get_hosting(ADDR))
    assert (await db.get_hosting(ADDR))["remaining"] == 0
    assert any("自动续费失败" in t for _, t in notify.sent)


# ---------------- 红包码 ----------------
async def test_coupon_redeem(svc, db):
    await db.create_coupon("HELLO", 5 * SUN, 2, None, "", "admin")
    assert "5 TRX" in await svc.orders.redeem(1, " hello ")
    with pytest.raises(ValueError, match="已领取"):
        await svc.orders.redeem(1, "HELLO")
    await svc.orders.redeem(2, "HELLO")
    with pytest.raises(ValueError, match="领完"):
        await svc.orders.redeem(3, "HELLO")
    await db.create_coupon("OLD", SUN, 9, int(time.time()) - 1, "", "admin")
    with pytest.raises(ValueError, match="过期"):
        await svc.orders.redeem(1, "OLD")
    assert (await db.get_user(1))["balance"] == 5 * SUN


async def test_coupon_concurrent(svc, db):
    await db.create_coupon("RUSH", SUN, 3, None, "", "admin")
    res = await asyncio.gather(*(svc.orders.redeem(i, "RUSH") for i in range(10)), return_exceptions=True)
    assert sum(not isinstance(r, Exception) for r in res) == 3


# ---------------- TRX 预支 ----------------
async def test_advance_flow(svc, db, tron, rs):
    rs.advance_trx, rs.advance_fee, rs.advance_min_usdt = 5, 1, 10
    await _user(db, 1)
    with pytest.raises(ValueError, match="持有至少"):
        await svc.adv.request(1, ADDR2)
    tron.usdt_of[ADDR2] = 50
    assert "已预支 5" in await svc.adv.request(1, ADDR2)
    assert ("trx", ADDR2, 5 * SUN) in tron.calls
    with pytest.raises(ValueError, match="未还清"):
        await svc.adv.request(1, ADDR2)
    # 用户转入 20 USDT 闪兑：净 19.4 USDT，扣还 6 TRX（=1.5 USDT），剩余兑换给用户
    msg = await svc.swap.usdt_to_trx(ADDR2, 20 * SUN)
    assert "已扣还预支" in msg
    a = (await db.list_advances("repaid"))[0]
    assert a["amount"] == 0
    swap_call = [c for c in tron.calls if c[0] == "swap_u2t"][0]
    assert swap_call[2] == int(20 * SUN * 0.97) - 1_500_000


async def test_advance_partial_and_writeoff(svc, db, tron, rs):
    rs.advance_trx, rs.advance_fee, rs.advance_min_usdt = 20, 0, 1
    tron.usdt_of[ADDR2] = 5
    await _user(db, 1)
    await svc.adv.request(1, ADDR2)
    msg = await svc.swap.usdt_to_trx(ADDR2, 1 * SUN)                    # 0.97 USDT ≈ 3.88 TRX，不够还
    assert "全部用于归还" in msg and not any(c[0] == "swap_u2t" for c in tron.calls)
    a = await db.open_advance(ADDR2)
    assert a["amount"] == 20 * SUN - int(SUN * 0.97) * 4
    assert "核销" in await svc.adv.write_off(a["id"], "失联")


# ---------------- 能量需求 / 报表 ----------------
async def test_energy_needed(svc, tron):
    tron.usdt_of[ADDR] = 3
    assert await svc.energy.energy_needed(ADDR) == 65_000
    assert await svc.energy.energy_needed(ADDR2) == 131_000


async def test_report(svc, db, rs):
    rs.ref_pct = 10
    await _user(db, 1, inviter=None); await _user(db, 2, 100, inviter=1)
    await svc.orders.pay_package_with_balance(2, PackagePlan(10, 25), ADDR)    # 订单 25，返佣 2.5
    await db.claim_tx("e", "TRX", ADDR, 3 * SUN); await db.finish_tx("e", "done"); await db.set_tx_biz("e", "energy", 3 * SUN)
    await db.create_coupon("C1", 2 * SUN, 1, None, "", "a"); await svc.orders.redeem(1, "C1")
    r = (await db.report(0))[0]
    assert r["orders"] == 25 * SUN and r["energy"] == 3 * SUN
    assert r["commission"] == int(2.5 * SUN) and r["coupon"] == 2 * SUN
    assert r["profit_trx"] == (25 + 3 - 2.5 - 2) * SUN
