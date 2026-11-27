import pytest

from app.config import SUN
from tests.conftest import ADDR


async def test_claim_tx_dedup(db):
    assert await db.claim_tx("a", "TRX", ADDR, 1)
    assert not await db.claim_tx("a", "TRX", ADDR, 1)


async def test_unique_order_amount_and_match(db):
    o1 = await db.create_order(1, "package", {"count": 10, "trx": 25}, ADDR, 25 * SUN)
    o2 = await db.create_order(2, "package", {"count": 10, "trx": 25}, ADDR, 25 * SUN)
    assert o1["amount_sun"] != o2["amount_sun"]
    assert 25 * SUN < o1["amount_sun"] < 26 * SUN
    assert (await db.match_order(o2["amount_sun"]))["id"] == o2["id"]
    assert await db.match_order(25 * SUN) is None


async def test_hosting_accumulates(db):
    await db.add_hosting(ADDR, 1, 10)
    await db.add_hosting(ADDR, 1, 5)
    assert (await db.get_hosting(ADDR))["remaining"] == 15


async def test_balance_atomic_and_ledger(db):
    await db.ensure_user(1)
    assert await db.change_balance(1, 10 * SUN, "topup") == 10 * SUN
    assert await db.change_balance(1, -4 * SUN, "purchase") == 6 * SUN
    with pytest.raises(ValueError, match="余额不足"):
        await db.change_balance(1, -7 * SUN, "purchase")
    assert (await db.get_user(1))["balance"] == 6 * SUN
    ledger = await db.list_ledger(1)
    assert [x["delta"] for x in ledger] == [-4 * SUN, 10 * SUN]
    with pytest.raises(ValueError, match="用户不存在"):
        await db.change_balance(999, SUN, "admin")


async def test_inviter_binding(db):
    await db.touch_user(1, "a")
    assert await db.touch_user(2, "b", inviter_id=1)          # 新用户绑定邀请人
    assert not await db.touch_user(2, "b", inviter_id=3)      # 老用户不改绑
    assert (await db.get_user(2))["inviter_id"] == 1
    await db.touch_user(3, "c", inviter_id=3)                 # 不能邀请自己
    await db.touch_user(4, "d", inviter_id=404)               # 邀请人不存在
    assert (await db.get_user(3))["inviter_id"] is None
    assert (await db.get_user(4))["inviter_id"] is None
    assert (await db.invite_stats(1))["invited"] == 1


async def test_refund_lock(db):
    await db.claim_tx("x", "TRX", ADDR, SUN)
    await db.finish_tx("x", "failed")
    assert await db.lock_for_refund("x") == "failed"
    assert await db.lock_for_refund("x") is None              # 已锁定，防重复


async def test_migration_adds_columns(tmp_path):
    import aiosqlite
    from app.db import DB
    p = tmp_path / "old.db"
    async with aiosqlite.connect(p) as c:   # 模拟旧版本的 users 表
        await c.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, "
                        "first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL)")
        await c.execute("INSERT INTO users VALUES (1, 'old', 0, 0)")
        await c.commit()
    d = DB(str(p)); await d.connect()
    u = await d.get_user(1)
    assert u["balance"] == 0 and u["inviter_id"] is None
    await d.close()
