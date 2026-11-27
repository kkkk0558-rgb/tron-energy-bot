"""第 1 批：节点切换、广播网络错误、自动退款、能量库存、冷钱包归集、健康检查、业务标记。"""
import time
from dataclasses import replace

import pytest
import requests

from app.config import SUN, EnergyPlan
from app.services import ColdSweepService, EnergyService, OrderService, RefundService
from app.tron import TronService, TxUnconfirmed
from tests.conftest import ADDR


# ---------------- 节点切换 ----------------
def test_read_failover(cfg):
    t = TronService(replace(cfg, tron_api="https://a", tron_api_fallbacks=("https://b", "https://c")))
    seen = []

    def flaky():
        seen.append(t.endpoint)
        if t.endpoint != "https://c":
            raise requests.ConnectionError("down")
        return 42
    assert t._read(flaky) == 42 and seen == ["https://a", "https://b", "https://c"]


def test_read_all_nodes_down(cfg):
    t = TronService(replace(cfg, tron_api="https://a", tron_api_fallbacks=("https://b",)))
    with pytest.raises(requests.ConnectionError):
        t._read(lambda: (_ for _ in ()).throw(requests.ConnectionError("x")))


def test_broadcast_network_error_is_unconfirmed(cfg):
    t = TronService(cfg)
    t.add_key("1" * 64)

    class Txn:
        txid = "f" * 64
        def broadcast(self): raise requests.ReadTimeout("lost")

    class Builder:
        def build(self): return self
        def sign(self, pk): return Txn()
    with pytest.raises(TxUnconfirmed) as e:                            # 不能当作“未发出”回滚
        t._send(Builder(), t.owners[0])
    assert e.value.txid == "f" * 64


def test_build_network_error_is_safe(cfg):
    t = TronService(cfg)
    t.add_key("1" * 64)

    class Builder:
        def build(self): raise requests.ConnectionError("no ref block")
    with pytest.raises(requests.ConnectionError):                       # 未广播：可安全回滚
        t._send(Builder(), t.owners[0])


# ---------------- 自动退款 ----------------
async def _monitor(cfg, db, tron, notify, rs, swap=None):
    from app.monitor import PaymentMonitor
    energy = EnergyService(cfg, db, tron, notify, rs)
    orders = OrderService(cfg, db, notify, rs, energy)
    return PaymentMonitor(cfg, db, tron, energy, swap, orders, notify, rs, None, RefundService(db, tron))


async def test_energy_failure_auto_refund(cfg, db, tron, notify, rs):
    m = await _monitor(cfg, db, tron, notify, rs)

    async def boom(*a, **k): raise RuntimeError("能量不足")
    tron.delegate_energy = boom
    await db.claim_tx("e1", "TRX", ADDR, 3 * SUN, tron.address)
    await m._handle("TRX", "e1", ADDR, 3 * SUN, tron.address)
    tx = await db.get_tx("e1")
    assert tx["status"] == "refunded" and "自动退款" in tx["detail"]
    assert ("trx", ADDR, 3 * SUN) in tron.calls
    assert any("已自动原路退款" in t for _, t in notify.sent)


async def test_auto_refund_disabled(cfg, db, tron, notify, rs):
    rs.auto_refund = False
    m = await _monitor(cfg, db, tron, notify, rs)

    async def boom(*a, **k): raise RuntimeError("能量不足")
    tron.delegate_energy = boom
    await db.claim_tx("e2", "TRX", ADDR, 3 * SUN, tron.address)
    await m._handle("TRX", "e2", ADDR, 3 * SUN, tron.address)
    assert (await db.get_tx("e2"))["status"] == "failed" and not tron.calls


async def test_biz_tagging(cfg, db, tron, notify, rs):
    m = await _monitor(cfg, db, tron, notify, rs)
    await db.claim_tx("e3", "TRX", ADDR, 3 * SUN, tron.address)
    await m._handle("TRX", "e3", ADDR, 3 * SUN, tron.address)
    tx = await db.get_tx("e3")
    assert tx["biz"] == "energy" and tx["fee"] == 3 * SUN


# ---------------- 库存 ----------------
async def test_can_supply(cfg, db, tron, notify, rs):
    energy = EnergyService(cfg, db, tron, notify, rs)

    async def st(addr=None): return {"staked": 6_500_000}
    tron.wallet_status = st                                           # energy_to_sun = energy*100
    assert await energy.can_supply(65000)
    energy.invalidate_stock()

    async def st2(addr=None): return {"staked": 100}
    tron.wallet_status = st2
    assert not await energy.can_supply(65000)

    async def broken(addr=None): raise RuntimeError("node down")
    tron.wallet_status = broken
    energy.invalidate_stock()
    assert await energy.can_supply(65000)                             # 查询失败不拦截


# ---------------- 冷钱包 ----------------
async def test_cold_sweep(cfg, tron, notify, rs):
    c = replace(cfg, cold_wallet="TCOLDxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    svc = ColdSweepService(c, tron, notify, rs)
    assert await svc.run_once() == []                                 # 未设置上限 → 不归集
    rs.hot_max_trx, rs.hot_max_usdt = 20, 0                           # FakeTron: trx=50
    done = await svc.run_once()
    assert len(done) == 1 and ("trx", c.cold_wallet, 30 * SUN) in tron.calls
    rs.hot_max_trx = 48                                               # 未超过 10% 余量 → 不动
    tron.calls.clear()
    assert await svc.run_once() == [] and not tron.calls


async def test_cold_wallet_cannot_be_self(cfg, tron, notify, rs):
    rs.hot_max_trx = 1
    with pytest.raises(RuntimeError):
        await ColdSweepService(replace(cfg, cold_wallet=tron.address), tron, notify, rs).run_once()


# ---------------- 健康检查 ----------------
def test_health_endpoint(cfg):
    import asyncio
    from fastapi.testclient import TestClient
    from app.admin import AdminCtx, create_app
    from app.db import DB
    from app.settings import RuntimeSettings
    from tests.conftest import FakeTron

    loop = asyncio.new_event_loop()
    db = DB(":memory:"); loop.run_until_complete(db.connect())

    class Mon: last_ok = time.time()

    class Task:
        def __init__(self, d): self.d = d
        def done(self): return self.d
    health = {"monitor": Mon(), "tasks": {"入账监听": Task(False)}}
    c2 = replace(cfg, health_token="tok")
    app = create_app(AdminCtx(c2, db, FakeTron(), None, None, None, RuntimeSettings(c2, db), None, health=health))
    with TestClient(app) as c:
        r = c.get("/health")
        assert r.status_code == 200 and r.json() == {"ok": True}          # 无 token 不泄露细节
        assert "poll_age" in c.get("/health?token=tok").json()
        Mon.last_ok = time.time() - 3600
        assert c.get("/health").status_code == 503                         # 轮询停滞
        Mon.last_ok = time.time(); health["tasks"]["入账监听"] = Task(True)
        r = c.get("/health?token=tok")
        assert r.status_code == 503 and r.json()["dead_tasks"] == ["入账监听"]
    loop.run_until_complete(db.close()); loop.close()
