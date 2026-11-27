"""第 2 批：多管理员与权限、两步验证、提现风控、双人审批、Telegram 审批按钮。"""
import asyncio
import re
import time

import pytest
from fastapi.testclient import TestClient

from app import totp
from app.admins import AdminStore, allowed, check_password, hash_password, required_role
from app.config import SUN
from app.services import WithdrawService
from tests.conftest import ADDR2, FakeNotify, FakeTron


# ---------------- 账号与权限 ----------------
def test_password_hash():
    h = hash_password("Secret12345")
    assert h.startswith("scrypt$") and "Secret12345" not in h
    assert check_password("Secret12345", h) and not check_password("wrong", h)
    assert hash_password("Secret12345") != h                           # 每次加盐不同


def test_permission_rules():
    assert allowed("support", "GET", "/orders") and allowed("support", "POST", "/orders/3/complete")
    assert not allowed("support", "POST", "/txs/abc/refund")
    assert not allowed("support", "POST", "/withdrawals/1/approve")
    assert allowed("finance", "POST", "/withdrawals/1/approve") and allowed("finance", "GET", "/export/txs.csv")
    assert not allowed("finance", "GET", "/wallets") and not allowed("finance", "POST", "/settings")
    assert required_role("POST", "/something/new") == "super"          # 未登记的路径默认最严格
    assert allowed("super", "POST", "/wallets/T/activate")


async def test_admin_store(cfg, db):
    s = AdminStore(cfg, db)
    with pytest.raises(ValueError, match="密码至少"):
        await s.create("bob", "short1", "finance")
    with pytest.raises(ValueError, match="已存在"):
        await s.create(cfg.web_user, "Password123", "finance")
    await s.create("bob", "Password123", "finance")
    assert await s.authenticate("bob", "Password123", "") == "finance"
    assert await s.authenticate("bob", "bad", "") is None
    secret, uri = await s.enable_totp("bob")
    assert uri.startswith("otpauth://")
    assert await s.authenticate("bob", "Password123", "") is None       # 开启后必须输入动态码
    code = totp.now_code(secret)
    assert await s.authenticate("bob", "Password123", code) == "finance"
    assert await s.authenticate("bob", "Password123", code) is None     # 防重放
    await s.set_active("bob", False)
    assert await s.current_role("bob") is None                          # 停用立即失效
    with pytest.raises(ValueError, match="内置"):
        await s.set_role(cfg.web_user, "support")


def _app(cfg):
    from app.admin import AdminCtx, create_app
    from app.db import DB
    from app.services import EnergyService, OrderService, RefundService
    from app.settings import RuntimeSettings
    loop = asyncio.new_event_loop()
    run = loop.run_until_complete
    db = DB(":memory:"); run(db.connect())
    tron, notify = FakeTron(), FakeNotify()
    rs = RuntimeSettings(cfg, db)
    energy = EnergyService(cfg, db, tron, notify, rs)
    wd = WithdrawService(db, tron, notify, rs)
    app = create_app(AdminCtx(cfg, db, tron, energy, OrderService(cfg, db, notify, rs, energy), notify, rs,
                              RefundService(db, tron), wd))
    return app, db, run, loop, tron, rs, wd


def _login(c, user, pw):
    c.post("/login", data={"username": user, "password": pw})
    return re.search(r'<meta name="csrf" content="([^"]+)"', c.get("/").text).group(1)


def test_roles_enforced_in_web(cfg):
    app, db, run, loop, tron, rs, wd = _app(cfg)
    s = AdminStore(cfg, db)
    run(s.create("kefu", "Password123", "support"))
    run(s.create("caiwu", "Password123", "finance"))
    run(db.claim_tx("t" * 64, "TRX", ADDR2, 5 * SUN)); run(db.finish_tx("t" * 64, "failed"))
    try:
        _roles_flow(app, tron)
    finally:
        run(db.close()); loop.close()


def _roles_flow(app, tron):
    with TestClient(app) as c:
        csrf = _login(c, "kefu", "Password123")
        page = c.get("/").text
        assert "/withdrawals" in page and 'href="/wallets"' not in page and 'href="/settings"' not in page  # 菜单按角色隐藏
        r = c.post(f"/txs/{'t' * 64}/refund", data={"csrf": csrf, "amount": 5})
        assert "权限不足" in r.text and not tron.calls                  # 客服不能退款
        assert "权限不足" in c.get("/wallets").text
    with TestClient(app) as c:
        csrf = _login(c, "caiwu", "Password123")
        assert "已退款" in c.post(f"/txs/{'t' * 64}/refund", data={"csrf": csrf, "amount": 5}).text
        assert "权限不足" in c.get("/admins").text                       # 财务不能管理管理员
    with TestClient(app) as c:
        csrf = _login(c, "admin", "pw")
        r = c.post("/admins/create", data={"csrf": csrf, "new_username": "kefu2", "new_password": "Password123",
                                           "new_role": "support", "password": "wrong"})
        assert "身份验证失败" in r.text                                  # 需二次验证
        r = c.post("/admins/create", data={"csrf": csrf, "new_username": "kefu2", "new_password": "Password123",
                                           "new_role": "support", "password": "pw"})
        assert "已创建" in r.text
        r = c.post("/admins/kefu/disable", data={"csrf": csrf, "password": "pw"})
        assert "已停用" in r.text
    with TestClient(app) as c:
        c.post("/login", data={"username": "kefu", "password": "Password123"})
        assert "/login" in str(c.get("/").url)                          # 停用后无法登录


# ---------------- 提现风控与双人审批 ----------------
async def _user(db, uid, trx, age_h=1000):
    await db.touch_user(uid, "u")
    await db.conn.execute("UPDATE users SET first_seen=? WHERE user_id=?", (int(time.time() - age_h * 3600), uid))
    await db.conn.commit()
    await db.change_balance(uid, trx * SUN, "admin")


async def test_withdraw_limits(db, tron, notify, rs):
    wd = WithdrawService(db, tron, notify, rs)
    rs.withdraw_max_single = 100
    await _user(db, 1, 1000)
    with pytest.raises(ValueError, match="单笔最多"):
        await wd.request(1, 150, ADDR2)
    rs.withdraw_max_single, rs.withdraw_daily_user = 0, 100
    w = await wd.request(1, 80, ADDR2)
    await wd.reject(w["id"], "测试")                                     # 驳回的不计入额度
    w = await wd.request(1, 80, ADDR2)
    await wd.approve(w["id"])
    with pytest.raises(ValueError, match="还可提 20"):
        await wd.request(1, 30, ADDR2)


async def test_new_user_cooldown(db, tron, notify, rs):
    rs.withdraw_new_user_hours = 24
    await _user(db, 1, 100, age_h=2)
    with pytest.raises(ValueError, match="小时后才能提现"):
        await WithdrawService(db, tron, notify, rs).request(1, 20, ADDR2)


async def test_dual_approval(db, tron, notify, rs):
    rs.withdraw_dual_threshold = 50
    wd = WithdrawService(db, tron, notify, rs)
    await _user(db, 1, 500)
    w = await wd.request(1, 100, ADDR2)
    assert "1/2" in await wd.approve(w["id"], "alice")
    assert not tron.calls                                               # 初审不打款
    with pytest.raises(ValueError, match="另一位管理员"):
        await wd.approve(w["id"], "alice")
    assert "已打款" in await wd.approve(w["id"], "bob")
    assert tron.calls == [("trx", ADDR2, 99 * SUN)]
    small = await wd.request(1, 20, ADDR2)                               # 小额单人即可
    assert "已打款" in await wd.approve(small["id"], "alice")


async def test_tg_approve_buttons(db, tron, notify, rs):
    await _user(db, 1, 100)
    await WithdrawService(db, tron, notify, rs, tg_approve=True).request(1, 20, ADDR2)
    mk = notify.markups[-1]
    assert mk and [b.callback_data for b in mk.inline_keyboard[0]][0].startswith("adm:wd:ok:")
    await WithdrawService(db, tron, notify, rs, tg_approve=False).request(2, 0, ADDR2) if False else None
