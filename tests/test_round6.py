"""第六轮：回收退避、托管失败退避、托管迁移、会员退款扣回返佣、CSV 防注入。"""
import time

import pytest

from app.admin import _csv_safe
from app.config import SUN, PremiumPlan
from app.services import MAX_RECLAIM_ATTEMPTS, EnergyService, OrderService
from tests.conftest import ADDR, ADDR2


async def test_reclaim_backoff(db):
    t = int(time.time())
    await db.add_delegation(ADDR, 100, 65000, t - 30, "d", "O")
    did = (await db.due_delegations())[0]["id"]
    await db.delegation_attempt(did, "active", ("active",))           # 第 1 次失败
    assert await db.due_delegations() == []                           # 1 分钟内不重试
    await db.conn.execute("UPDATE delegations SET expires_at=? WHERE id=?", (t - 61, did)); await db.conn.commit()
    assert len(await db.due_delegations()) == 1
    assert MAX_RECLAIM_ATTEMPTS >= 8


async def test_hosting_failure_backoff_and_alert(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_hosting(ADDR, 1, 5)
    tron.fail = True
    import asyncio
    cfg2 = cfg.__class__(**{**cfg.__dict__, "hosting_interval": 0})
    energy.cfg = cfg2
    task = asyncio.create_task(energy.hosting_loop())
    await asyncio.sleep(0.2)
    task.cancel()
    until, fails = energy._host_backoff[ADDR]
    assert fails == 1 and until > time.time() + 60                    # 失败后退避，不会每轮重试
    for _ in range(2):                                                # 再失败两次触发告警
        energy._host_backoff[ADDR] = (0, energy._host_backoff[ADDR][1])
        task = asyncio.create_task(energy.hosting_loop()); await asyncio.sleep(0.1); task.cancel()
    assert any(u == "admin" and "连续 3 次" in t for u, t in notify.sent)


async def test_migrate_hosting(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    await db.add_hosting(ADDR, 1, 4)
    await db.update_hosting(ADDR, delegated_sun=500, owner="TOLD")
    msg = await energy.migrate_hosting("TOLD")
    assert "已迁移 1" in msg
    assert tron.calls[0][0] == "undelegate" and tron.owners_used[0] == "TOLD"
    assert tron.calls[1][0] == "delegate" and tron.owners_used[1] == tron.address
    h = await db.get_hosting(ADDR)
    assert h["owner"] == tron.address and h["remaining"] == 4          # 笔数不变
    with pytest.raises(ValueError):
        await energy.migrate_hosting(tron.address)


async def test_refund_premium_with_commission_clawback(cfg, db, tron, notify, rs):
    rs.ref_pct = 10
    svc = OrderService(cfg, db, notify, rs, EnergyService(cfg, db, tron, notify, rs))
    await db.touch_user(1, "inv"); await db.touch_user(2, "u", 1)
    await db.change_balance(2, 200 * SUN, "admin")
    await svc.pay_premium_with_balance(2, PremiumPlan(3, 120), "someone")
    assert (await db.get_user(1))["balance"] == 12 * SUN
    oid = (await db.user_orders(2))[0]["id"]
    msg = await svc.refund_premium(oid)
    assert "已退款 120" in msg
    assert (await db.get_user(2))["balance"] == 200 * SUN              # 全额退回
    assert (await db.get_user(1))["balance"] == 0                      # 返佣扣回
    assert (await db.get_order(oid))["status"] == "refunded"
    with pytest.raises(ValueError):
        await svc.refund_premium(oid)                                  # 不可重复退款


async def test_refund_premium_inviter_already_spent(cfg, db, tron, notify, rs):
    rs.ref_pct = 10
    svc = OrderService(cfg, db, notify, rs, EnergyService(cfg, db, tron, notify, rs))
    await db.touch_user(1, "inv"); await db.touch_user(2, "u", 1)
    await db.change_balance(2, 120 * SUN, "admin")
    await svc.pay_premium_with_balance(2, PremiumPlan(3, 120), "someone")
    await db.change_balance(1, -12 * SUN, "admin")                     # 邀请人已花掉返佣
    oid = (await db.user_orders(2))[0]["id"]
    assert "未能扣回" in await svc.refund_premium(oid)
    assert (await db.get_user(2))["balance"] == 120 * SUN


def test_csv_formula_injection():
    assert _csv_safe("=HYPERLINK(\"x\")") == "'=HYPERLINK(\"x\")"
    assert _csv_safe("@SUM(1)") == "'@SUM(1)"
    assert _csv_safe(-5.0) == -5.0 and _csv_safe("TR7N") == "TR7N"


def test_fsm_handlers_ignore_commands():
    import inspect
    import app.bot as b
    src = inspect.getsource(b)
    assert "@r.message(Form." in src and src.count(", NOT_CMD)") == src.count("@r.message(Form.")
