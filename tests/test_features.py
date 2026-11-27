"""第四轮功能：提现、TOTP、待支付上限、崩溃恢复、翻页、备份。"""
import os
import time

import pytest

from app import totp
from app.config import SUN, PackagePlan
from app.services import (MAX_PENDING_ORDERS, BackupService, EnergyService, OrderService, WithdrawService)
from tests.conftest import ADDR, ADDR2


@pytest.fixture
def wd(db, tron, notify, rs):
    return WithdrawService(db, tron, notify, rs)


async def _user(db, uid, trx):
    await db.touch_user(uid, "u")
    await db.change_balance(uid, trx * SUN, "admin", "init")


# ---------------- 提现 ----------------
async def test_withdraw_approve(wd, db, tron, notify, rs):
    rs.withdraw_min, rs.withdraw_fee = 10, 1
    await _user(db, 1, 50)
    w = await wd.request(1, 20, ADDR2)
    assert (await db.get_user(1))["balance"] == 30 * SUN               # 申请即扣
    assert any(u == "admin" and "新提现申请" in t for u, t in notify.sent)
    with pytest.raises(ValueError, match="处理中"):
        await wd.request(1, 10, ADDR2)                                  # 同时只能一笔
    assert "已打款 19" in await wd.approve(w["id"])
    assert tron.calls == [("trx", ADDR2, 19 * SUN)]
    assert (await db.get_withdrawal(w["id"]))["status"] == "done"
    with pytest.raises(ValueError):
        await wd.approve(w["id"])                                       # 不能重复打款


async def test_withdraw_reject_refunds(wd, db, notify):
    await _user(db, 1, 50)
    w = await wd.request(1, 20, ADDR2)
    with pytest.raises(ValueError, match="驳回原因"):
        await wd.reject(w["id"], "")
    await wd.reject(w["id"], "地址有误")
    assert (await db.get_user(1))["balance"] == 50 * SUN
    assert any(u == 1 and "地址有误" in t for u, t in notify.sent)


async def test_withdraw_chain_failure_reverts(wd, db, tron):
    await _user(db, 1, 50)
    w = await wd.request(1, 20, ADDR2)
    tron.fail = True
    with pytest.raises(RuntimeError):
        await wd.approve(w["id"])
    assert (await db.get_withdrawal(w["id"]))["status"] == "pending"   # 可重试
    assert (await db.get_user(1))["balance"] == 30 * SUN


async def test_withdraw_validation(wd, db, rs):
    rs.withdraw_min = 10
    await _user(db, 1, 5)
    with pytest.raises(ValueError, match="最低提现"):
        await wd.request(1, 5, ADDR2)
    with pytest.raises(ValueError, match="余额不足"):
        await wd.request(1, 20, ADDR2)
    assert await db.list_withdrawals(None) == []


# ---------------- 待支付上限 ----------------
async def test_pending_order_limit(cfg, db, tron, notify, rs):
    svc = OrderService(cfg, db, notify, rs, EnergyService(cfg, db, tron, notify, rs))
    for _ in range(MAX_PENDING_ORDERS):
        await svc.create_package(1, PackagePlan(10, 25), ADDR)
    with pytest.raises(ValueError, match="待支付订单"):
        await svc.create_topup(1, 100)
    assert (await db.count_pending_orders(2)) == 0                      # 不影响其他用户


# ---------------- 崩溃恢复 ----------------
async def test_recover_interrupted(db):
    await db.claim_tx("a", "TRX", ADDR, SUN)                            # 停在 processing
    await db.claim_tx("b", "TRX", ADDR, SUN)
    await db.finish_tx("b", "refunding")
    await db.ensure_user(1)
    w = await db.create_withdrawal(1, 10 * SUN, SUN, ADDR)
    await db.transition_withdrawal(w["id"], "pending", "processing")
    r = await db.recover_interrupted()
    assert r == {"processing": 1, "refunding": 1, "withdrawals": 1}
    assert (await db.get_tx("a"))["status"] == "failed"
    assert "核查" in (await db.get_tx("b"))["detail"]
    assert (await db.get_withdrawal(w["id"]))["status"] == "pending"


# ---------------- TOTP ----------------
def test_totp_rfc6238_vector():
    # RFC 6238 附录 B 的 SHA1 测试向量（密钥 "12345678901234567890"）
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp.now_code(secret, at=59) == "287082"
    assert totp.now_code(secret, at=1111111109) == "081804"


def test_totp_verify_window():
    s = totp.new_secret()
    assert totp.verify(s, totp.now_code(s))
    assert totp.verify(s, totp.now_code(s, time.time() - 30))           # 允许 1 个窗口误差
    assert not totp.verify(s, totp.now_code(s, time.time() - 120))
    assert not totp.verify(s, "abc123")


# ---------------- 备份 ----------------
async def test_backup_rotation(cfg, tmp_path, notify):
    from dataclasses import replace
    from app.db import DB
    d = DB(str(tmp_path / "bot.db")); await d.connect()
    await d.ensure_user(42)
    c = replace(cfg, db_path=str(tmp_path / "bot.db"), backup_dir=str(tmp_path / "bk"), backup_keep=2)
    b = BackupService(c, d, notify)
    paths = []
    for i in range(3):
        paths.append(await b.run_once())
        time.sleep(1.05)                                                # 文件名精确到秒
    assert sorted(os.listdir(c.backup_dir)) == sorted(os.path.basename(p) for p in paths[1:])
    restored = DB(paths[-1]); await restored.connect()
    assert await restored.get_user(42)
    await restored.close(); await d.close()


# ---------------- 入账翻页 ----------------
async def test_monitor_pagination(cfg, db, tron, notify, rs):
    from app.monitor import PaymentMonitor

    class FakeResp:
        def __init__(self, body): self.body = body
        def raise_for_status(self): pass
        def json(self): return self.body

    class FakeHttp:
        def __init__(self): self.calls = []
        async def get(self, path, params):
            self.calls.append(dict(params))
            if "fingerprint" not in params:
                return FakeResp({"data": [{"block_timestamp": 1}], "meta": {"fingerprint": "p2"}})
            return FakeResp({"data": [{"block_timestamp": 2}], "meta": {}})

    m = PaymentMonitor(cfg, db, tron, None, None, None, notify, rs)
    m.http, m._cap = FakeHttp(), None
    data = await m._get("/x", {"limit": 1})
    assert [d["block_timestamp"] for d in data] == [1, 2]
    assert m.http.calls[1]["fingerprint"] == "p2"
