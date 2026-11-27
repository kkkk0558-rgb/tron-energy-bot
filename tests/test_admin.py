import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from app.admin import AdminCtx, create_app
from app.config import SUN, load_config
from app.db import DB
from app.services import EnergyService, OrderService, RefundService
from app.settings import RuntimeSettings
from tests.conftest import ADDR, FakeNotify, FakeTron


@pytest.fixture
def env():
    loop = asyncio.new_event_loop()
    run = loop.run_until_complete
    cfg, db, tron, notify = load_config(), DB(":memory:"), FakeTron(), FakeNotify()
    run(db.connect())
    run(db.touch_user(1, "alice"))
    run(db.claim_tx("a" * 64, "TRX", ADDR, 50 * SUN))
    run(db.finish_tx("a" * 64, "ignored", "x"))
    rs = RuntimeSettings(cfg, db)
    energy = EnergyService(cfg, db, tron, notify, rs)
    orders = OrderService(cfg, db, notify, rs, energy)
    from app.services import WithdrawService
    app = create_app(AdminCtx(cfg, db, tron, energy, orders, notify, rs, RefundService(db, tron),
                              WithdrawService(db, tron, notify, rs)))
    with TestClient(app) as c:
        yield c, db, run, tron
    run(db.close())
    loop.close()


def login(c):
    c.post("/login", data={"username": "admin", "password": "pw"})
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/settings").text).group(1)


def test_login_required(env):
    c, *_ = env
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "密码或动态验证码错误" in c.post("/login", data={"username": "admin", "password": "x"}).text


def test_all_pages_render(env):
    c, *_ = env
    login(c)
    for p in ["/", "/txs", "/delegations", "/hosting", "/orders", "/users", "/users/1", "/settings", "/audit",
              "/withdrawals", "/withdrawals?status=", "/export/txs.csv", "/export/orders.csv", "/export/users.csv",
              "/export/ledger.csv", "/export/withdrawals.csv",
              "/orders?kind=topup", "/users?q=alice"]:
        r = c.get(p)
        assert r.status_code == 200, p


def test_csrf_required(env):
    c, *_ = env
    login(c)
    assert c.post("/users/1/balance", data={"delta": 5, "note": "x"}).status_code == 400


def test_balance_adjust_and_audit(env):
    c, db, run, _ = env
    csrf = login(c)
    assert "请填写调整原因" in c.post("/users/1/balance", data={"csrf": csrf, "delta": 5, "note": ""}).text
    assert "当前 5" in c.post("/users/1/balance", data={"csrf": csrf, "delta": 5, "note": "补偿"}).text
    assert "余额不足" in c.post("/users/1/balance", data={"csrf": csrf, "delta": -9, "note": "扣"}).text
    assert run(db.get_user(1))["balance"] == 5 * SUN
    audit = c.get("/audit").text
    assert "/users/1/balance" in audit and "登录成功" in audit


def test_refund_from_admin(env):
    c, db, run, tron = env
    csrf = login(c)
    assert "已退款 49 TRX" in c.post(f"/txs/{'a' * 64}/refund", data={"csrf": csrf, "amount": 49}).text
    assert tron.calls == [("trx", ADDR, 49 * SUN)]


def test_settings_save(env):
    c, *_ = env
    csrf = login(c)
    data = dict(csrf=csrf, energy="5 65000 1", package="10 25", premium="3 120", swap_fee_pct=2,
                swap_min_usdt=1, swap_min_trx=10, alert_min_trx=100, alert_min_energy=1000,
                ref_pct=8, topup_min=20, withdraw_min=10, withdraw_fee=1)
    assert "已保存" in c.post("/settings", data=data).text
    assert 'value="8.0"' in c.get("/settings").text


def test_csv_export_content(env):
    c, *_ = env
    login(c)
    r = c.get("/export/txs.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert r.text.startswith("\ufeff时间,交易哈希")
    assert "a" * 64 in r.text
    assert c.get("/export/nope.csv").status_code == 404


def test_withdraw_admin_flow(env):
    c, db, run, tron = env
    csrf = login(c)
    run(db.change_balance(1, 50 * SUN, "admin", "x"))
    from app.services import WithdrawService
    from tests.conftest import FakeNotify
    from app.settings import RuntimeSettings
    from app.config import load_config
    w = run(WithdrawService(db, tron, FakeNotify(), RuntimeSettings(load_config(), db)).request(1, 20, ADDR))
    assert "待审核" in c.get("/withdrawals").text
    assert "驳回原因" in c.post(f"/withdrawals/{w['id']}/reject", data={"csrf": csrf, "note": ""}).text
    assert "已打款" in c.post(f"/withdrawals/{w['id']}/approve", data={"csrf": csrf}).text
    assert ("trx", ADDR, 19 * SUN) in tron.calls


def test_totp_login(env, monkeypatch):
    from dataclasses import replace
    from app import totp
    c, db, run, tron = env
    secret = totp.new_secret()
    # 用开启 TOTP 的配置重建应用
    from app.admin import AdminCtx, create_app
    from app.config import load_config
    from app.settings import RuntimeSettings
    cfg = replace(load_config(), web_totp_secret=secret)
    app = create_app(AdminCtx(cfg, db, tron, None, None, None, RuntimeSettings(cfg, db), None))
    with TestClient(app) as c2:
        assert "动态验证码" in c2.get("/login").text
        r = c2.post("/login", data={"username": "admin", "password": "pw", "code": "000000"})
        assert "动态验证码错误" in r.text
        r = c2.post("/login", data={"username": "admin", "password": "pw", "code": totp.now_code(secret)})
        assert "仪表盘" in r.text


# ---- #16 非 ASCII 用户名不应导致 500；#8 登录限流与验证码防重放；开放重定向 ----
def test_login_non_ascii_username(env):
    c, *_ = env
    r = c.post("/login", data={"username": "管理员", "password": "x"})
    assert r.status_code == 200 and "错误" in r.text


def test_login_rate_limit(env):
    c, *_ = env
    for _ in range(5):
        c.post("/login", data={"username": "admin", "password": "bad"})
    r = c.post("/login", data={"username": "admin", "password": "pw"})   # 正确密码也被限流
    assert "失败次数过多" in r.text


def test_totp_replay_rejected(env):
    from dataclasses import replace
    from app import totp
    from app.admin import AdminCtx, create_app
    from app.config import load_config
    from app.settings import RuntimeSettings
    c, db, run, tron = env
    secret = totp.new_secret()
    cfg = replace(load_config(), web_totp_secret=secret)
    app = create_app(AdminCtx(cfg, db, tron, None, None, None, RuntimeSettings(cfg, db), None))
    code = totp.now_code(secret)
    with TestClient(app) as a, TestClient(app) as b:
        assert "仪表盘" in a.post("/login", data={"username": "admin", "password": "pw", "code": code}).text
        assert "动态验证码错误" in b.post("/login", data={"username": "admin", "password": "pw", "code": code}).text


def test_external_referer_not_followed(env):
    c, db, run, tron = env
    csrf = login(c)
    r = c.post(f"/txs/{'a' * 64}/resolve", data={"csrf": csrf, "note": "x"},
               headers={"referer": "https://evil.example/phish"}, follow_redirects=False)
    assert r.headers["location"] == "/txs"
