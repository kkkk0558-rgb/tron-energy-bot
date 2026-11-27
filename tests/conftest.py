import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(BOT_TOKEN="1:test", PRIVATE_KEY="1" * 64, ADMIN_WEB_PASSWORD="pw", ADMIN_WEB_SECRET="s")

import pytest  # noqa: E402

from app.config import load_config  # noqa: E402
from app.db import DB  # noqa: E402
from app.settings import RuntimeSettings  # noqa: E402

ADDR = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ADDR2 = "TNUC9Qb1rRpS5CbWLmNMxXBjyFoydXjWFR"


class FakeTron:
    """替代链上操作，记录调用。calls 保持 (操作, 对象, 数量) 三元组，签名钱包另记在 owners_used。"""
    address = "TCLBgkbfVkJroVBJVqBEsxtPNQEQMTQCLQ"
    unconfirmed = False   # 模拟“已广播但确认超时”
    hook = None           # 链上调用期间执行的回调（模拟并发）

    def __init__(self):
        self.calls = []
        self.owners_used = []
        self.fail = False
        self.energy = {}
        self.extra_owners = []
        self.usdt_of = {}

    @property
    def owners(self):
        return [self.address, *self.extra_owners]

    def _maybe_fail(self):
        if self.fail:
            raise RuntimeError("链上失败")
        if self.unconfirmed:
            from app.tron import TxUnconfirmed
            raise TxUnconfirmed("c" * 64)

    def _log(self, op, a, b, owner):
        self.calls.append((op, a, b)); self.owners_used.append(owner or self.address)

    async def energy_to_sun(self, energy): return energy * 100
    async def delegate_energy(self, r, sun, owner=None, resource="ENERGY"):
        self._maybe_fail(); self._log("delegate", r, sun, owner); return "d" * 64
    async def undelegate_energy(self, r, sun, owner=None, resource="ENERGY"):
        if self.hook:
            await self.hook()
        self._maybe_fail(); self._log("undelegate", r, sun, owner); return "u" * 64
    async def available_energy(self, a): return self.energy.get(a, 0)
    async def bandwidth_to_sun(self, bw): return bw * 1000
    async def account_info(self, a):
        return {"activated": True, "trx": 1.0, "usdt": self.usdt_of.get(a, 0.0), "energy": 0, "bandwidth": 0}
    async def quote(self, amount, path):            # 简化汇率：1 USDT = 4 TRX
        return amount * 4 if path[0].startswith("TR7") else amount // 4
    async def quote_in(self, amount_out, path):     # 得到 amount_out TRX 需要的 USDT
        return amount_out // 4
    async def swap_usdt_to_trx(self, amt, mn, to, owner=None):
        self._maybe_fail(); self._log("swap_u2t", to, amt, owner); return "w" * 64
    async def send_trx(self, to, sun, owner=None):
        self._maybe_fail(); self._log("trx", to, sun, owner); return "t" * 64
    async def send_usdt(self, to, amt, owner=None):
        self._maybe_fail(); self._log("usdt", to, amt, owner); return "s" * 64
    async def wallet_status(self, addr=None):
        return {"trx": 50.0, "usdt": 1.0, "energy_available": 1000, "activated": True,
                "staked": 10**15, "staked_bw": 10**15, "delegated": 0, "delegated_bw": 0, "unfreezing": []}


class FakeNotify:
    def __init__(self):
        self.sent = []
        self.markups = []
    async def user(self, uid, text, markup=None): self.sent.append((uid, text))
    async def admin(self, text, markup=None):
        self.sent.append(("admin", text)); self.markups.append(markup)


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
async def db():
    d = DB(":memory:")
    await d.connect()
    yield d
    await d.close()


@pytest.fixture
def tron():
    return FakeTron()


@pytest.fixture
def notify():
    return FakeNotify()


@pytest.fixture
def rs(cfg, db):
    return RuntimeSettings(cfg, db)
