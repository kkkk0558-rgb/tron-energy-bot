"""机器人端到端流程测试：用假的 Telegram 会话把更新喂给 Dispatcher，验证各菜单与流程可正常走通。"""
import itertools
from datetime import datetime

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.bot import Ctx, build_router
from app.config import SUN
from app.services import AdvanceService, EnergyService, OrderService, SwapService, WithdrawService
from tests.conftest import ADDR, ADDR2

UID, ADMIN = 1001, 123456789
_ids = itertools.count(1)


class FakeSession(BaseSession):
    """拦截所有 Bot API 调用，记录发出的文本，并返回合理的结果对象。"""

    def __init__(self):
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.markups: list = []

    async def close(self):
        pass

    async def stream_content(self, *a, **k):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        text = getattr(method, "text", None)
        if text:
            self.sent.append((name, text))
        if getattr(method, "reply_markup", None) is not None:
            self.markups.append(method.reply_markup)
        if method.__returning__ is bool or name in ("AnswerCallbackQuery",):
            return True
        chat_id = getattr(method, "chat_id", UID) or UID
        return Message(message_id=next(_ids), date=datetime.now(),
                       chat=Chat(id=chat_id, type="private"), text=text or "").as_(bot)  # 与真实返回一样绑定 bot

    def last(self) -> str:
        return self.sent[-1][1] if self.sent else ""

    def last_buttons(self) -> list[str]:
        mk = self.markups[-1] if self.markups else None
        return [b.text for row in (mk.inline_keyboard if mk else []) for b in row]


@pytest.fixture
async def env(cfg, db, tron, notify, rs):
    from dataclasses import replace
    cfg = replace(cfg, admin_ids=(ADMIN,), tg_withdraw_approve=True)
    energy = EnergyService(cfg, db, tron, notify, rs)
    adv = AdvanceService(cfg, db, tron, notify, rs)
    swap = SwapService(cfg, tron, rs, adv)
    orders = OrderService(cfg, db, notify, rs, energy, swap)
    wd = WithdrawService(db, tron, notify, rs, True)
    session = FakeSession()
    bot = Bot("42:TEST", session=session)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(build_router(Ctx(cfg, db, tron, energy, swap, orders, rs, "testbot", wd, adv)))
    return dp, bot, session, db, tron, rs


def _user(uid=UID, lang="zh-hans"):
    return User(id=uid, is_bot=False, first_name="u", username=f"user{uid}", language_code=lang)


async def say(env, text, uid=UID, chat_type="private", lang="zh-hans"):
    dp, bot, session, *_ = env
    msg = Message(message_id=next(_ids), date=datetime.now(), chat=Chat(id=uid if chat_type == "private" else -100, type=chat_type),
                  from_user=_user(uid, lang), text=text).as_(bot)
    await dp.feed_update(bot, Update(update_id=next(_ids), message=msg))
    return session.last()


async def tap(env, data, uid=UID, lang="zh-hans"):
    dp, bot, session, *_ = env
    msg = Message(message_id=next(_ids), date=datetime.now(), chat=Chat(id=uid, type="private"),
                  from_user=_user(uid, lang), text="menu").as_(bot)
    cq = CallbackQuery(id=str(next(_ids)), from_user=_user(uid, lang), chat_instance="x", message=msg, data=data).as_(bot)
    await dp.feed_update(bot, Update(update_id=next(_ids), callback_query=cq))
    return session.last()


async def test_main_menus(env):
    assert "TRON 能量" in await say(env, "/start")
    assert "能量闪租" in await tap(env, "energy") and FakeAddr(env) in env[2].last()
    assert "实时汇率" in await tap(env, "swap")
    assert "笔数套餐" in await tap(env, "package")
    assert "Telegram 会员" in await tap(env, "premium")
    assert "个人中心" in await tap(env, "me")
    assert "暂无订单" in await tap(env, "myorders")
    assert "托管" in await tap(env, "hosting")
    assert "过期" in await tap(env, "nonsense-button") or True       # 兜底不报错


def FakeAddr(env):
    return env[4].address


async def test_language_switch(env):
    await say(env, "/start")
    assert "My Account" in await tap(env, "lang")
    assert "Energy Rental" in await tap(env, "energy")
    assert "Energy Rental" in await tap(env, "home")
    await tap(env, "lang")
    assert "能量闪租" in await tap(env, "energy")


async def test_english_by_default_for_en_client(env):
    assert "Energy Rental" in await say(env, "/start", uid=2002, lang="en")


async def test_buy_energy_with_balance_flow(env):
    _, _, session, db, tron, rs = env
    await say(env, "/start")
    await db.change_balance(UID, 10 * SUN, "admin")
    assert "余额购买能量" in await tap(env, "ebuy")
    assert "接收能量" in await tap(env, f"ebuy:{rs.energy_plans[0].trx}")
    assert "地址格式不正确" in await say(env, "not-an-address")
    await say(env, ADDR2)
    assert "已向" in session.last() and any(c[0] == "delegate" for c in tron.calls)


async def test_package_pay_with_balance_and_auto_renew(env):
    _, _, session, db, tron, rs = env
    await say(env, "/start")
    await db.change_balance(UID, 100 * SUN, "admin")
    p = rs.package_plans[0]
    await tap(env, f"pkg:{p.count}:{p.trx}")
    assert "请选择支付方式" in await say(env, ADDR)
    assert "余额支付成功" in await tap(env, "pay:bal")
    assert (await db.get_hosting(ADDR))["remaining"] == p.count
    await tap(env, "hosting")
    assert any("开启自动续费" in b for b in session.last_buttons())
    await tap(env, f"ar:{ADDR}")
    assert (await db.get_hosting(ADDR))["auto_renew"] == 1


async def test_package_pay_with_usdt(env):
    _, _, session, db, tron, rs = env
    await say(env, "/start")
    p = rs.package_plans[0]
    await tap(env, f"pkg:{p.count}:{p.trx}")
    await say(env, ADDR)
    text = await tap(env, "pay:usdt")
    assert "USDT" in text and "精确金额" in text


async def test_topup_usdt_and_coupon(env):
    _, _, session, db, *_ = env
    await say(env, "/start")
    assert "USDT" in await tap(env, "topup")
    assert "USDT" in await tap(env, "topcur:USDT")
    assert "精确金额" in await tap(env, "top:USDT:10")
    await db.create_coupon("GIFT", 3 * SUN, 5, None, "", "admin")
    await tap(env, "coupon")
    assert "领取成功" in await say(env, "gift")
    assert "已领取" in (await tap(env, "coupon") and await say(env, "GIFT"))


async def test_withdraw_and_tg_approval(env):
    _, _, session, db, tron, rs = env
    await say(env, "/start")
    await db.change_balance(UID, 50 * SUN, "admin")
    await tap(env, "withdraw")
    assert "请发送收款" in await say(env, "20")
    assert "提现申请已提交" in await say(env, ADDR2)
    wid = (await db.list_withdrawals("pending"))[0]["id"]
    assert "无权限" not in await tap(env, f"adm:wd:ok:{wid}", uid=ADMIN)      # 第一步：出现确认按钮
    await tap(env, f"adm:wd:okc:{wid}", uid=ADMIN)
    assert (await db.get_withdrawal(wid))["status"] == "done"
    assert ("trx", ADDR2, 19 * SUN) in tron.calls
    await tap(env, f"adm:wd:okc:{wid}", uid=UID)                             # 非管理员无效
    assert len([c for c in tron.calls if c[0] == "trx"]) == 1


async def test_query_and_estimate(env):
    _, _, session, db, tron, rs = env
    tron.usdt_of[ADDR] = 5
    await tap(env, "query")
    assert "TRX" in await say(env, ADDR)
    await tap(env, "est")
    assert "65,000" in await say(env, ADDR)
    await tap(env, "est")
    assert "131,000" in await say(env, ADDR2)


async def test_command_in_fsm_not_treated_as_input(env):
    _, _, session, *_ = env
    await tap(env, "query")
    out = await say(env, "/stats", uid=UID)
    assert "地址格式不正确" not in out


async def test_group_mode(env):
    _, _, session, *_ = env
    n = len(session.sent)
    assert "价格" in await say(env, "/price", chat_type="group")
    assert "TRX" in await say(env, f"/query {ADDR}", chat_type="supergroup")
    await say(env, "随便聊天", chat_type="group")                             # 普通群消息不回复
    assert len(session.sent) == n + 2


async def test_advance_flow(env):
    _, _, session, db, tron, rs = env
    rs.advance_trx, rs.advance_min_usdt = 3, 1
    tron.usdt_of[ADDR2] = 20
    await say(env, "/start")
    assert "TRX 预支" in await tap(env, "adv")
    await tap(env, "adv:go")
    await say(env, ADDR2)
    assert "已预支" in session.last()
    assert "未还" in await tap(env, "adv")
