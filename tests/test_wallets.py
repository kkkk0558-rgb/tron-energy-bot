"""服务钱包：加密存储、导入/生成/切换、旧钱包监听与回收、后台二次验证。"""
import re
from dataclasses import replace

import pytest
from tronpy.keys import PrivateKey

from app.config import SUN
from app.services import EnergyService, RefundService, WithdrawService
from app.tron import TronService
from app.wallets import KeyCipher, WalletStore
from tests.conftest import ADDR, FakeNotify

K1, K2 = "1" * 64, "2" * 64
A1 = PrivateKey(bytes.fromhex(K1)).public_key.to_base58check_address()
A2 = PrivateKey(bytes.fromhex(K2)).public_key.to_base58check_address()


@pytest.fixture
def wcfg(cfg, tmp_path):
    return replace(cfg, private_key=K1, wallet_enc_key="", wallet_key_file=str(tmp_path / "k"))


@pytest.fixture
async def store(wcfg, db):
    tron = TronService(wcfg)

    async def no_approval(owner=None):
        pass
    tron.ensure_approval = no_approval
    s = WalletStore(wcfg, db, tron, FakeNotify())
    await s.load()
    return s


def test_cipher_roundtrip_and_wrong_key(wcfg, tmp_path):
    c = KeyCipher(wcfg)
    tok = c.encrypt(K1)
    assert K1 not in tok and c.decrypt(tok) == K1
    assert KeyCipher(wcfg).decrypt(tok) == K1                        # 密钥文件复用
    other = KeyCipher(replace(wcfg, wallet_enc_key="different"))
    with pytest.raises(RuntimeError, match="解密失败"):
        other.decrypt(tok)


async def test_initial_load_from_env_and_encrypted_at_rest(store, db):
    assert store.tron.address == A1
    rows = await db.list_wallets()
    assert len(rows) == 1 and rows[0]["status"] == "active"
    assert K1 not in rows[0]["enc_key"]                               # 数据库中不是明文


async def test_db_wins_over_env_after_switch(wcfg, db, store):
    await store.import_key(K2, "新", "admin", activate=True)
    tron = TronService(wcfg)                                          # 重启：.env 仍是 K1
    s2 = WalletStore(wcfg, db, tron, FakeNotify())
    await s2.load()
    assert tron.address == A2 and set(tron.owners) == {A1, A2}


async def test_import_validation(store):
    with pytest.raises(ValueError, match="格式"):
        await store.import_key("abc", "", "admin")
    with pytest.raises(ValueError, match="已存在"):
        await store.import_key(K1, "", "admin")


async def test_activate_and_watch(store):
    await store.import_key(K2, "新", "admin")
    assert store.tron.address == A1
    msg = await store.activate(A2, "admin")
    assert "已切换" in msg and store.tron.address == A2
    assert store.watched() == [A2, A1]                                # 旧钱包仍在监听期
    assert store.is_ours(A1) and store.is_ours(A2)
    assert any("服务钱包已切换" in t for _, t in store.notify.sent)
    with pytest.raises(ValueError, match="已是当前"):
        await store.activate(A2, "admin")


async def test_watch_window_expires(store, db):
    await store.import_key(K2, "新", "admin", activate=True)
    store._retired[A1] -= (store.cfg.wallet_watch_days + 1) * 86400
    assert store.watched() == [A2]


async def test_generate_returns_key_once(store, db):
    addr, key = await store.generate("g", "admin")
    assert PrivateKey(bytes.fromhex(key)).public_key.to_base58check_address() == addr
    assert (await db.get_wallet(addr))["status"] == "retired"         # 生成后不自动启用
    assert key not in (await db.get_wallet(addr))["enc_key"]


# ---------------- 切换后的业务正确性 ----------------
async def test_old_delegation_reclaimed_by_old_owner(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)
    from app.config import EnergyPlan
    await energy.rent(ADDR, EnergyPlan(3, 65000, 1))                  # 由当前钱包委托
    old = tron.address
    tron.address = "TNEWwalletxxxxxxxxxxxxxxxxxxxxxxxx"                # 切换
    did = (await db.list_delegations("active"))[0]["id"]
    await energy.reclaim_delegation(did)
    assert tron.owners_used[-1] == old                                # 必须用旧钱包签名回收


async def test_refund_from_receiving_wallet(db, tron):
    await db.claim_tx("x", "TRX", ADDR, 5 * SUN, "TOLDwallet")
    await db.finish_tx("x", "ignored")
    await RefundService(db, tron).refund("x", 5 * SUN)
    assert tron.owners_used[-1] == "TOLDwallet"


async def test_payment_to_old_wallet_goes_manual(cfg, db, tron, notify, rs):
    from app.monitor import PaymentMonitor
    m = PaymentMonitor(cfg, db, tron, EnergyService(cfg, db, tron, notify, rs), None, None, notify, rs)
    await db.claim_tx("p", "TRX", ADDR, 3 * SUN, "TOLDwallet")
    await m._handle("TRX", "p", ADDR, 3 * SUN, "TOLDwallet")
    tx = await db.get_tx("p")
    assert tx["status"] == "ignored" and "旧钱包" in tx["detail"]
    assert not tron.calls                                             # 未自动委托


async def test_internal_transfer_skipped(cfg, db, tron, notify, rs):
    from app.monitor import PaymentMonitor

    class W:
        def watched(self): return [tron.address]
        def is_ours(self, a): return a in (tron.address, "TOLDwallet")
    m = PaymentMonitor(cfg, db, tron, None, None, None, notify, rs, W())

    async def fake_trx(since): return [("TRX", "sweep", "TOLDwallet", 100 * SUN, 1)]
    async def fake_usdt(since): return []
    m._fetch_trx, m._fetch_usdt = fake_trx, fake_usdt
    await m.poll(tron.address)
    assert await db.get_tx("sweep") is None                           # 归集转账不当作用户付款


async def test_withdraw_to_any_own_wallet_rejected(db, tron, notify, rs):
    tron.extra_owners = ["TOLDwalletAAAAAAAAAAAAAAAAAAAAAAAAA"]
    await db.touch_user(1, "u"); await db.change_balance(1, 50 * SUN, "admin")
    with pytest.raises(ValueError, match="服务的钱包"):
        await WithdrawService(db, tron, notify, rs).request(1, 20, tron.extra_owners[0])


# ---------------- 后台 ----------------
def test_admin_wallet_routes(wcfg, tmp_path):
    import asyncio
    from fastapi.testclient import TestClient
    from app.admin import AdminCtx, create_app
    from app.db import DB
    from app.settings import RuntimeSettings

    loop = asyncio.new_event_loop()
    run = loop.run_until_complete
    db = DB(":memory:"); run(db.connect())
    tron = TronService(wcfg)

    async def no_approval(owner=None): pass

    async def status(addr=None):
        return {"trx": 10.0, "usdt": 0.0, "energy_available": 0, "activated": True,
                "staked": 0, "delegated": 0, "unfreezing": []}
    tron.ensure_approval, tron.wallet_status = no_approval, status
    store = WalletStore(wcfg, db, tron, FakeNotify()); run(store.load())
    app = create_app(AdminCtx(wcfg, db, tron, None, None, FakeNotify(), RuntimeSettings(wcfg, db), None, wallets=store))
    with TestClient(app) as c:
        c.post("/login", data={"username": "admin", "password": "pw"})
        page = c.get("/wallets").text
        assert A1 in page and "当前钱包" in page and "无法出租能量" in page
        csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        # 未通过二次验证不能导入
        r = c.post("/wallets/import", data={"csrf": csrf, "private_key": K2, "password": "bad"})
        assert "身份验证失败" in r.text and tron.owners == [A1]
        r = c.post("/wallets/import", data={"csrf": csrf, "private_key": K2, "password": "pw", "activate": "1"})
        assert "已切换" in r.text or A2 in r.text
        assert tron.address == A2
        assert A2 in c.get("/").text                                  # 仪表盘实时显示新钱包
        # 生成新钱包：私钥只展示一次且禁止缓存
        r = c.post("/wallets/generate", data={"csrf": csrf, "label": "g", "password": "pw"})
        assert "私钥只显示这一次" in r.text and r.headers["cache-control"] == "no-store"
        key = re.search(r'data-copy="([0-9a-f]{64})"', r.text).group(1)
        assert key not in c.get("/audit").text and key not in c.get("/wallets").text
    run(db.close()); loop.close()
