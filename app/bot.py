"""Telegram 交互：私聊菜单（中/英）、群组模式、管理员内联审批。

- 价格/套餐从 RuntimeSettings 读取，后台修改即时生效；展示价格已含会员折扣。
- 收款地址实时读取当前服务钱包（后台可切换）。
"""
import contextlib
import html
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User
from tronpy.keys import is_base58check_address

from .config import SUN, Config
from .db import DB
from .i18n import KIND, REASON, SEP, STATUS, WSTATUS, detect, pick, tr
from .services import EnergyService, OrderService, SwapService
from .settings import RuntimeSettings
from .tron import TronService


@dataclass
class Ctx:
    cfg: Config
    db: DB
    tron: TronService
    energy: EnergyService
    swap: SwapService
    orders: OrderService
    rs: RuntimeSettings
    bot_username: str = ""
    withdraw: object = None   # WithdrawService
    advances: object = None   # AdvanceService
    langs: dict = field(default_factory=dict)  # 语言缓存 user_id -> zh/en


class Form(StatesGroup):
    package_addr = State()
    premium_user = State()
    query_addr = State()
    energy_addr = State()
    bw_addr = State()
    est_addr = State()
    topup_amount = State()
    pay_choice = State()
    withdraw_amount = State()
    withdraw_addr = State()
    coupon_code = State()
    adv_addr = State()


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def title(icon: str, text: str, sub: str = "") -> str:
    """统一的消息标题：图标 + 粗体标题 + 可选副标题 + 分隔线。"""
    return f"{icon} <b>{text}</b>" + (f"  <i>{sub}</i>" if sub else "") + f"\n{SEP}\n"


def main_kb(lang: str) -> InlineKeyboardMarkup:
    b = lambda k: tr(lang, k)  # noqa: E731
    return kb([
        [(b("btn_energy"), "energy"), (b("btn_swap"), "swap")],
        [(b("btn_package"), "package"), (b("btn_hosting"), "hosting")],
        [(b("btn_premium"), "premium"), (b("btn_query"), "query")],
        [(b("btn_me"), "me"), (b("btn_orders"), "myorders")],
    ])


def welcome(lang: str) -> str:
    return title("⚡", tr(lang, "welcome_title"), tr(lang, "welcome_sub")) + tr(lang, "welcome")


NOT_CMD = ~F.text.startswith("/")  # 输入状态下发送的命令不当作输入内容，交给命令处理器
TG_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
TRX_PRESETS = (50, 100, 200, 500)
USDT_PRESETS = (10, 20, 50, 100)


def _valid_addr(a: str) -> bool:
    return a.startswith("T") and is_base58check_address(a)


def _fmt(sun: int) -> str:
    return f"{sun / SUN:g}"


def _order_desc(o, lang: str = "zh") -> str:
    p = json.loads(o["plan"])
    en = lang != "zh"
    d = {
        "package": lambda: f"{p['count']} txs" if en else f"笔数套餐 {p['count']} 笔",
        "premium": lambda: f"Premium {p['months']} mo" if en else f"飞机会员 {p['months']} 个月",
        "energy": lambda: f"Energy {p['energy']:,} / {p['hours']}h" if en else f"能量 {p['energy']:,} / {p['hours']}h",
        "bandwidth": lambda: f"Bandwidth {p['bandwidth']:,} / {p['hours']}h" if en else f"带宽 {p['bandwidth']:,} / {p['hours']}h",
        "topup": lambda: ("Top-up" if en else "余额充值"),
    }
    return d.get(o["kind"], lambda: o["kind"])()


def _pay_text(o, addr: str, ttl: int, lang: str = "zh") -> str:
    cur = o["currency"] if "currency" in o.keys() else "TRX"
    target = tr(lang, "pay_target", t=html.escape(o["target"])) if o["target"] else ""
    text = title("🧾", tr(lang, "order_title", id=o["id"]), pick(KIND, o["kind"], lang)) + tr(
        lang, "pay_text", target=target, ttl=ttl // 60, amount=f"{o['amount_sun'] / SUN:.3f}", cur=cur, addr=addr)
    if cur == "USDT" and o["kind"] != "topup":
        text += tr(lang, "pay_usdt_note")
    return text


def build_router(ctx: Ctx) -> Router:
    root = Router(name="root")
    r = Router(name="private")
    g = Router(name="group")
    r.message.filter(F.chat.type == "private")
    r.callback_query.filter(F.message.chat.type == "private")
    g.message.filter(F.chat.type.in_({"group", "supergroup"}))
    cfg, rs, db = ctx.cfg, ctx.rs, ctx.db

    def is_admin(uid: int) -> bool:
        return uid in cfg.admin_ids

    async def L(user: User) -> str:
        """用户语言：已设置的优先，否则按 Telegram 客户端语言。"""
        if user.id in ctx.langs:
            return ctx.langs[user.id]
        u = await db.get_user(user.id)
        lang = (u["lang"] if u and u["lang"] else None) or detect(user.language_code)
        ctx.langs[user.id] = lang
        return lang

    async def edit(c: CallbackQuery, text: str, markup: InlineKeyboardMarkup):
        with contextlib.suppress(TelegramBadRequest):  # 已应答过
            await c.answer()
        try:
            await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):  # 内容未变化（如刷新汇率）可忽略
                raise

    async def balance_of(uid: int) -> int:
        u = await db.get_user(uid)
        return u["balance"] if u else 0

    def back(lang: str):
        return [(tr(lang, "btn_back"), "home")]

    def back_me(lang: str):
        return [(tr(lang, "btn_back_me"), "me")]

    async def disc_note(uid: int, lang: str) -> str:
        pct = await ctx.orders.discount_pct(uid)
        return tr(lang, "disc_note", pct=f"{pct:g}") if pct else ""

    # ======================= 开始 / 主菜单 =======================
    @r.message(CommandStart())
    async def start(m: Message, state: FSMContext, command: CommandObject):
        await state.clear()
        inviter = None
        if command.args and command.args.startswith("ref_") and command.args[4:].isdigit():
            inviter = int(command.args[4:])
        new = await db.touch_user(m.from_user.id, m.from_user.username, inviter)
        if new:
            await db.set_lang(m.from_user.id, detect(m.from_user.language_code))
        lang = await L(m.from_user)
        await m.answer(welcome(lang), reply_markup=main_kb(lang))

    @r.callback_query(F.data == "home")
    async def home(c: CallbackQuery, state: FSMContext):
        await state.clear()
        lang = await L(c.from_user)
        await edit(c, welcome(lang), main_kb(lang))

    @r.callback_query(F.data == "lang")
    async def switch_lang(c: CallbackQuery):
        lang = "en" if await L(c.from_user) == "zh" else "zh"
        await db.ensure_user(c.from_user.id)
        await db.set_lang(c.from_user.id, lang)
        ctx.langs[c.from_user.id] = lang
        with contextlib.suppress(TelegramBadRequest):
            await c.answer(tr(lang, "lang_set"))
        await me(c)

    # ======================= 能量闪租 =======================
    @r.callback_query(F.data == "energy")
    async def energy(c: CallbackQuery):
        lang = await L(c.from_user)
        w = max((len(str(p.trx)) for p in rs.energy_plans), default=1)
        lines, any_stock = [], False
        for p in rs.energy_plans:
            ok = await ctx.energy.can_supply(p.energy)
            any_stock |= ok
            lines.append(tr(lang, "energy_line", trx=f"{p.trx:>{w}}", energy=f"{p.energy:,}", hours=p.hours,
                            flag="" if ok else tr(lang, "soldout")))
        body = tr(lang, "energy_direct", addr=ctx.tron.address) if any_stock else tr(lang, "energy_soldout")
        rows = [[(tr(lang, "btn_ebuy"), "ebuy")]]
        extra = [(tr(lang, "btn_est"), "est")]
        if rs.bandwidth_plans:
            extra.insert(0, (tr(lang, "btn_bw"), "bw"))
        await edit(c, title("🔋", tr(lang, "energy_title")) + "\n".join(lines) + f"\n{SEP}\n" + body,
                   kb(rows + [extra, back(lang)]))

    @r.callback_query(F.data == "ebuy")
    async def ebuy(c: CallbackQuery):
        lang, uid = await L(c.from_user), c.from_user.id
        rows = []
        for p in rs.energy_plans:
            if await ctx.energy.can_supply(p.energy):
                price = await ctx.orders.price(uid, p.trx)
                rows.append([(tr(lang, "ebuy_btn", energy=f"{p.energy:,}", hours=p.hours, price=_fmt(price)),
                              f"ebuy:{p.trx}")])
        head = tr(lang, "ebuy_head", bal=_fmt(await balance_of(uid)), disc=await disc_note(uid, lang))
        if not rows:
            head += "\n\n" + tr(lang, "energy_soldout")
        await edit(c, title("💳", tr(lang, "ebuy_title")) + head, kb(rows + [[(tr(lang, "btn_topup"), "topup")], back(lang)]))

    @r.callback_query(F.data.startswith("ebuy:"))
    async def ebuy_pick(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        plan = next((p for p in rs.energy_plans if p.trx == int(c.data.split(":")[1])), None)
        if not plan:
            await c.answer(tr(lang, "plan_changed"), show_alert=True)
            return await ebuy(c)
        price = await ctx.orders.price(c.from_user.id, plan.trx)
        await state.set_state(Form.energy_addr)
        await state.update_data(trx=plan.trx)
        await edit(c, tr(lang, "ebuy_pick", energy=f"{plan.energy:,}", hours=plan.hours, price=_fmt(price)),
                   kb([back(lang)]))

    @r.message(Form.energy_addr, NOT_CMD)
    async def ebuy_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        data = await state.get_data()
        await state.clear()
        plan = next((p for p in rs.energy_plans if p.trx == data["trx"]), None)
        if not plan:
            await m.answer(tr(lang, "plan_changed"), reply_markup=main_kb(lang))
            return
        msg = await m.answer(tr(lang, "working"))
        try:
            await ctx.orders.buy_energy_with_balance(m.from_user.id, plan, address)
            text = tr(lang, "ebuy_ok", addr=address, energy=f"{plan.energy:,}", hours=plan.hours,
                      bal=_fmt(await balance_of(m.from_user.id)))
        except (ValueError, RuntimeError) as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await msg.edit_text(text, reply_markup=kb([[(tr(lang, "btn_again"), "ebuy"), (tr(lang, "btn_topup"), "topup")],
                                                  back(lang)]))

    # ---------- 带宽 ----------
    @r.callback_query(F.data == "bw")
    async def bw(c: CallbackQuery):
        lang, uid = await L(c.from_user), c.from_user.id
        rows = []
        for p in rs.bandwidth_plans:
            price = await ctx.orders.price(uid, p.trx)
            rows.append([(tr(lang, "bw_btn", bw=f"{p.bandwidth:,}", hours=p.hours, price=_fmt(price)), f"bw:{p.trx}")])
        await edit(c, title("📶", tr(lang, "bw_title")) + tr(lang, "bw_head", bal=_fmt(await balance_of(uid))),
                   kb(rows + [[(tr(lang, "btn_topup"), "topup")], back(lang)]))

    @r.callback_query(F.data.startswith("bw:"))
    async def bw_pick(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        plan = next((p for p in rs.bandwidth_plans if p.trx == int(c.data.split(":")[1])), None)
        if not plan:
            await c.answer(tr(lang, "plan_changed"), show_alert=True)
            return await bw(c)
        price = await ctx.orders.price(c.from_user.id, plan.trx)
        await state.set_state(Form.bw_addr)
        await state.update_data(trx=plan.trx)
        await edit(c, tr(lang, "bw_pick", bw=f"{plan.bandwidth:,}", hours=plan.hours, price=_fmt(price)), kb([back(lang)]))

    @r.message(Form.bw_addr, NOT_CMD)
    async def bw_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        data = await state.get_data()
        await state.clear()
        plan = next((p for p in rs.bandwidth_plans if p.trx == data["trx"]), None)
        if not plan:
            await m.answer(tr(lang, "plan_changed"), reply_markup=main_kb(lang))
            return
        msg = await m.answer(tr(lang, "working"))
        try:
            await ctx.orders.buy_bandwidth_with_balance(m.from_user.id, plan, address)
            text = tr(lang, "bw_ok", addr=address, bw=f"{plan.bandwidth:,}", hours=plan.hours,
                      bal=_fmt(await balance_of(m.from_user.id)))
        except (ValueError, RuntimeError) as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await msg.edit_text(text, reply_markup=kb([back(lang)]))

    # ---------- 能量计算 ----------
    @r.callback_query(F.data == "est")
    async def est(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        await state.set_state(Form.est_addr)
        await edit(c, title("🧮", tr(lang, "est_title")) + tr(lang, "est_prompt"), kb([back(lang)]))

    @r.message(Form.est_addr, NOT_CMD)
    async def est_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        await state.clear()
        try:
            need = await ctx.energy.energy_needed(address)
        except Exception:
            await m.answer(tr(lang, "query_fail"), reply_markup=kb([back(lang)]))
            return
        plan = next((p for p in sorted(rs.energy_plans, key=lambda p: p.energy) if p.energy >= need), None)
        advice = tr(lang, "est_plan", trx=plan.trx, energy=f"{plan.energy:,}") if plan else tr(lang, "est_noplan")
        text = title("🧮", tr(lang, "est_title")) + tr(
            lang, "est_result", addr=address, need=f"{need:,}", advice=advice,
            kind=tr(lang, "est_old" if need <= 65_000 else "est_new"))
        await m.answer(text, reply_markup=kb([[(tr(lang, "btn_ebuy"), "ebuy")], back(lang)]))

    # ======================= 闪兑 =======================
    @r.callback_query(F.data == "swap")
    async def swap(c: CallbackQuery):
        lang = await L(c.from_user)
        await edit(c, title("💹", tr(lang, "swap_title"), tr(lang, "swap_sub")) + await _rate_text(lang) + f"\n{SEP}\n"
                   + tr(lang, "swap_body", mu=f"{rs.swap_min_usdt:g}", mt=f"{rs.swap_min_trx:g}", addr=ctx.tron.address),
                   kb([[(tr(lang, "btn_refresh"), "swap")], back(lang)]))

    async def _rate_text(lang: str) -> str:
        try:
            t, u = await ctx.swap.rates()
            return tr(lang, "swap_rate", t=f"{t:.4f}", u=f"{u:.4f}", fee=f"{rs.swap_fee_pct:g}")
        except Exception:
            return tr(lang, "swap_norate")

    # ======================= 支付方式选择（套餐 / 会员）=======================
    async def ask_pay(m: Message, state: FSMContext, kind: str, price: int, desc: str, lang: str):
        bal = await balance_of(m.from_user.id)
        await state.set_state(Form.pay_choice)
        await state.update_data(kind=kind)
        rows = [[(tr(lang, "btn_pay_trx"), "pay:trx")]]
        if rs.usdt_pay:
            rows[0].append((tr(lang, "btn_pay_usdt"), "pay:usdt"))
        if bal >= price:
            rows.insert(0, [(tr(lang, "btn_pay_bal", bal=_fmt(bal)), "pay:bal")])
        else:
            rows.append([(tr(lang, "btn_topup_low", bal=_fmt(bal)), "topup")])
        await m.answer(tr(lang, "pay_choose", desc=desc), reply_markup=kb(rows + [back(lang)]))

    @r.callback_query(Form.pay_choice, F.data.startswith("pay:"))
    async def pay(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        data = await state.get_data()
        await state.clear()
        uid, kind, target = c.from_user.id, data["kind"], data["target"]
        if kind == "package":
            plan = next((p for p in rs.package_plans if (p.count, p.trx) == (data["count"], data["trx"])), None)
        else:
            plan = next((p for p in rs.premium_plans if (p.months, p.trx) == (data["months"], data["trx"])), None)
        if not plan:
            return await edit(c, tr(lang, "plan_changed"), main_kb(lang))

        if c.data in ("pay:trx", "pay:usdt"):
            cur = "USDT" if c.data == "pay:usdt" else "TRX"
            try:
                o = await (ctx.orders.create_package(uid, plan, target, cur) if kind == "package"
                           else ctx.orders.create_premium(uid, plan, target, cur))
            except Exception as e:
                return await edit(c, tr(lang, "err", msg=html.escape(str(e))),
                                  kb([[(tr(lang, "btn_orders"), "myorders")], back(lang)]))
            return await edit(c, _pay_text(o, ctx.tron.address, cfg.order_ttl, lang), kb([back(lang)]))
        try:
            if kind == "package":
                await ctx.orders.pay_package_with_balance(uid, plan, target)
                text = tr(lang, "pkg_paid", addr=target, count=plan.count, bal=_fmt(await balance_of(uid)))
            else:
                await ctx.orders.pay_premium_with_balance(uid, plan, target)
                text = tr(lang, "prem_paid", user=html.escape(target), months=plan.months, bal=_fmt(await balance_of(uid)))
        except ValueError as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await edit(c, text, kb([[(tr(lang, "btn_orders"), "myorders")], back(lang)]))

    # ======================= 笔数套餐 / 托管 =======================
    @r.callback_query(F.data == "package")
    async def package(c: CallbackQuery):
        lang, uid = await L(c.from_user), c.from_user.id
        if not await ctx.energy.can_supply(cfg.per_tx_energy):
            return await edit(c, title("👑", tr(lang, "pkg_title")) + tr(lang, "pkg_nostock"), kb([back(lang)]))
        rows = []
        for p in rs.package_plans:
            price = await ctx.orders.price(uid, p.trx)
            rows.append([(tr(lang, "pkg_btn", count=p.count, price=_fmt(price)), f"pkg:{p.count}:{p.trx}")])
        await edit(c, title("👑", tr(lang, "pkg_title"), tr(lang, "pkg_sub"))
                   + tr(lang, "pkg_body", disc=await disc_note(uid, lang)), kb(rows + [back(lang)]))

    @r.callback_query(F.data.startswith("pkg:"))
    async def package_pick(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        _, count, trx = c.data.split(":")
        plan = next((p for p in rs.package_plans if p.count == int(count) and p.trx == int(trx)), None)
        if not plan:
            await c.answer(tr(lang, "plan_changed"), show_alert=True)
            return await package(c)
        price = await ctx.orders.price(c.from_user.id, plan.trx)
        await state.set_state(Form.package_addr)
        await state.update_data(count=plan.count, trx=plan.trx)
        await edit(c, tr(lang, "pkg_pick", count=plan.count, price=_fmt(price)), kb([back(lang)]))

    @r.message(Form.package_addr, NOT_CMD)
    async def package_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        data = await state.get_data()
        await state.update_data(target=address)
        price = await ctx.orders.price(m.from_user.id, data["trx"])
        await ask_pay(m, state, "package", price,
                      tr(lang, "pkg_desc", count=data["count"], price=_fmt(price), addr=address), lang)

    @r.callback_query(F.data == "hosting")
    async def hosting(c: CallbackQuery):
        lang = await L(c.from_user)
        rows = await db.user_hostings(c.from_user.id)
        buttons = []
        if not rows:
            text = tr(lang, "hosting_none")
        else:
            lines = []
            for h in rows:
                state = (tr(lang, "st_ready") if h["delegated_sun"] else
                         tr(lang, "st_filling") if h["remaining"] else tr(lang, "st_empty"))
                lines.append(tr(lang, "hosting_line", addr=h["address"], left=h["remaining"], state=state,
                                ar=tr(lang, "ar_on") if h["auto_renew"] else ""))
                short = f"{h['address'][:4]}…{h['address'][-4:]}"
                buttons.append([(tr(lang, "btn_ar_off" if h["auto_renew"] else "btn_ar_on", addr=short),
                                 f"ar:{h['address']}")])
            text = title("✅", tr(lang, "hosting_title")) + "\n\n".join(lines)
        await edit(c, text, kb(buttons + [[(tr(lang, "btn_buy_pkg"), "package")], back(lang)]))

    @r.callback_query(F.data.startswith("ar:"))
    async def toggle_renew(c: CallbackQuery):
        lang, addr = await L(c.from_user), c.data[3:]
        h = await db.get_hosting(addr)
        if not h or h["user_id"] != c.from_user.id:
            return await c.answer(tr(lang, "stale"), show_alert=True)
        count = min((p.count for p in rs.package_plans), default=None)
        on = not h["auto_renew"]
        await db.set_auto_renew(addr, c.from_user.id, on, count)
        with contextlib.suppress(TelegramBadRequest):
            await c.answer(tr(lang, "ar_set_on", count=count) if on else tr(lang, "ar_set_off"), show_alert=True)
        await hosting(c)

    # ======================= 飞机会员 =======================
    @r.callback_query(F.data == "premium")
    async def premium(c: CallbackQuery):
        lang, uid = await L(c.from_user), c.from_user.id
        rows = []
        for p in rs.premium_plans:
            price = await ctx.orders.price(uid, p.trx)
            rows.append([(tr(lang, "prem_btn", months=p.months, price=_fmt(price)), f"prem:{p.months}:{p.trx}")])
        await edit(c, title("✈️", tr(lang, "prem_title")) + tr(lang, "prem_body"), kb(rows + [back(lang)]))

    @r.callback_query(F.data.startswith("prem:"))
    async def premium_pick(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        _, months, trx = c.data.split(":")
        plan = next((p for p in rs.premium_plans if p.months == int(months) and p.trx == int(trx)), None)
        if not plan:
            await c.answer(tr(lang, "plan_changed"), show_alert=True)
            return await premium(c)
        await state.set_state(Form.premium_user)
        await state.update_data(months=plan.months, trx=plan.trx)
        await edit(c, tr(lang, "prem_ask"), kb([back(lang)]))

    @r.message(Form.premium_user, NOT_CMD)
    async def premium_user(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        username = (m.text or "").strip().lstrip("@")
        if not TG_USERNAME.match(username):
            await m.answer(tr(lang, "prem_bad"))
            return
        data = await state.get_data()
        await state.update_data(target=username)
        price = await ctx.orders.price(m.from_user.id, data["trx"])
        await ask_pay(m, state, "premium", price,
                      tr(lang, "prem_desc", months=data["months"], price=_fmt(price), user=html.escape(username)), lang)

    # ======================= 个人中心 =======================
    @r.callback_query(F.data == "me")
    async def me(c: CallbackQuery):
        lang, uid = await L(c.from_user), c.from_user.id
        await db.touch_user(uid, c.from_user.username)
        st = await db.invite_stats(uid)
        info = await ctx.orders.vip_info(uid)
        vip = tr(lang, "vip_level", pct=f"{info['pct']:g}") if info["pct"] else tr(lang, "vip_none")
        if info["next"]:
            vip += tr(lang, "vip_next", need=_fmt(info["next"].spend * SUN - info["spend"]), pct=info["next"].pct)
        link = f"https://t.me/{ctx.bot_username}?start=ref_{uid}" if ctx.bot_username else "-"
        text = title("👤", tr(lang, "me_title")) + tr(
            lang, "me_body", uid=uid, bal=_fmt(await balance_of(uid)), vip=vip, ref=f"{rs.ref_pct:g}",
            invited=st["invited"], earned=_fmt(st["earned"]), link=link)
        rows = [[(tr(lang, "btn_topup"), "topup"), (tr(lang, "btn_withdraw"), "withdraw")],
                [(tr(lang, "btn_ledger"), "ledger"), (tr(lang, "btn_wlist"), "wlist")],
                [(tr(lang, "btn_coupon"), "coupon")]]
        if rs.advance_trx > 0:
            rows[2].append((tr(lang, "btn_adv"), "adv"))
        rows.append([(tr(lang, "btn_lang"), "lang")])
        await edit(c, text, kb(rows + [back(lang)]))

    # ---------- 充值 ----------
    @r.callback_query(F.data == "topup")
    async def topup(c: CallbackQuery, state: FSMContext):
        await state.clear()
        lang = await L(c.from_user)
        if not rs.usdt_pay:
            return await topup_cur(c, state, "TRX")
        await edit(c, title("💰", tr(lang, "topup_title")) + tr(lang, "topup_choose", min=f"{rs.topup_min:g}",
                                                                   fee=f"{rs.swap_fee_pct:g}"),
                   kb([[(tr(lang, "btn_trx_topup"), "topcur:TRX"), (tr(lang, "btn_usdt_topup"), "topcur:USDT")],
                       back_me(lang)]))

    @r.callback_query(F.data.startswith("topcur:"))
    async def topup_cur(c: CallbackQuery, state: FSMContext, cur: str | None = None):
        lang = await L(c.from_user)
        cur = cur or c.data.split(":")[1]
        presets = [t for t in TRX_PRESETS if t >= rs.topup_min] if cur == "TRX" else list(USDT_PRESETS)
        rows = [[(f"{t} {cur}", f"top:{cur}:{t}") for t in presets[i:i + 2]] for i in range(0, len(presets), 2)]
        await edit(c, title("💰", tr(lang, "topup_title")) + tr(lang, "topup_amount", cur=cur),
                   kb(rows + [[(tr(lang, "btn_custom"), f"top:{cur}:custom")], back_me(lang)]))

    @r.callback_query(F.data.startswith("top:"))
    async def topup_pick(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        _, cur, v = c.data.split(":")
        if v == "custom":
            await state.set_state(Form.topup_amount)
            await state.update_data(cur=cur)
            return await edit(c, tr(lang, "topup_custom", cur=cur), kb([back_me(lang)]))
        await _topup(c.message, c.from_user.id, int(v), cur, lang, edit_cb=c)

    @r.message(Form.topup_amount, NOT_CMD)
    async def topup_amount(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        v = (m.text or "").strip()
        if not v.isdigit() or not 0 < int(v) <= 1_000_000:
            await m.answer(tr(lang, "topup_bad"))
            return
        cur = (await state.get_data()).get("cur", "TRX")
        await state.clear()
        await _topup(m, m.from_user.id, int(v), cur, lang)

    async def _topup(m: Message, uid: int, amount: int, cur: str, lang: str, edit_cb: CallbackQuery | None = None):
        try:
            o = await ctx.orders.create_topup(uid, amount, cur)
            text, markup = _pay_text(o, ctx.tron.address, cfg.order_ttl, lang), kb([back_me(lang)])
        except ValueError as e:
            text, markup = tr(lang, "err", msg=html.escape(str(e))), kb([[(tr(lang, "btn_topup"), "topup")], back_me(lang)])
        if edit_cb:
            await edit(edit_cb, text, markup)
        else:
            await m.answer(text, reply_markup=markup)

    @r.callback_query(F.data == "ledger")
    async def ledger(c: CallbackQuery):
        lang = await L(c.from_user)
        rows = await db.list_ledger(c.from_user.id, 15)
        if not rows:
            text = title("🧾", tr(lang, "ledger_title")) + tr(lang, "ledger_none")
        else:
            text = title("🧾", tr(lang, "ledger_title"), tr(lang, "ledger_sub")) + "\n".join(
                f"{datetime.fromtimestamp(x['created_at']):%m-%d %H:%M} {pick(REASON, x['reason'], lang)} "
                f"<b>{'+' if x['delta'] > 0 else ''}{_fmt(x['delta'])}</b> → {_fmt(x['balance_after'])}"
                for x in rows)
        await edit(c, text, kb([back_me(lang)]))

    # ---------- 提现 ----------
    @r.callback_query(F.data == "withdraw")
    async def withdraw(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        bal = await balance_of(c.from_user.id)
        if bal < rs.withdraw_min * SUN:
            return await edit(c, title("💸", tr(lang, "wd_title")) + tr(lang, "wd_low", bal=_fmt(bal),
                                                                        min=f"{rs.withdraw_min:g}"), kb([back_me(lang)]))
        await state.set_state(Form.withdraw_amount)
        await edit(c, title("💸", tr(lang, "wd_title")) + tr(lang, "wd_head", bal=_fmt(bal), min=f"{rs.withdraw_min:g}",
                                                             fee=f"{rs.withdraw_fee:g}"),
                   kb([[(tr(lang, "btn_withdraw_all"), f"wall:{bal}")], back_me(lang)]))

    @r.callback_query(Form.withdraw_amount, F.data.startswith("wall:"))
    async def withdraw_all(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        await state.update_data(amount=int(c.data.split(":")[1]) / SUN)
        await state.set_state(Form.withdraw_addr)
        await edit(c, tr(lang, "wd_addr"), kb([back_me(lang)]))

    @r.message(Form.withdraw_amount, NOT_CMD)
    async def withdraw_amount(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        try:
            amount = float((m.text or "").strip())
        except ValueError:
            amount = 0
        bal = await balance_of(m.from_user.id)
        if not math.isfinite(amount) or amount < rs.withdraw_min or amount * SUN > bal:
            await m.answer(tr(lang, "wd_range", min=f"{rs.withdraw_min:g}", max=_fmt(bal)))
            return
        await state.update_data(amount=amount)
        await state.set_state(Form.withdraw_addr)
        await m.answer(tr(lang, "wd_addr"))

    @r.message(Form.withdraw_addr, NOT_CMD)
    async def withdraw_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        data = await state.get_data()
        await state.clear()
        try:
            w = await ctx.withdraw.request(m.from_user.id, data["amount"], address)
            text = title("💸", tr(lang, "wd_ok_title"), f"#{w['id']}") + tr(
                lang, "wd_ok", amt=_fmt(w["amount"]), fee=_fmt(w["fee"]), net=_fmt(w["amount"] - w["fee"]), addr=address)
        except ValueError as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await m.answer(text, reply_markup=kb([[(tr(lang, "btn_wlist"), "wlist")], back_me(lang)]))

    @r.callback_query(F.data == "wlist")
    async def wlist(c: CallbackQuery):
        lang = await L(c.from_user)
        rows = await db.list_withdrawals(None, 10, c.from_user.id)
        if not rows:
            text = title("📤", tr(lang, "wlist_title")) + tr(lang, "wlist_none")
        else:
            text = title("📤", tr(lang, "wlist_title")) + "\n\n".join(
                f"#{w['id']}　<b>{_fmt(w['amount'] - w['fee'])}</b> TRX　{pick(WSTATUS, w['status'], lang)}\n"
                f"{datetime.fromtimestamp(w['created_at']):%m-%d %H:%M} → <code>{w['address']}</code>"
                + (tr(lang, "wlist_reason", r=html.escape(w["note"])) if w["status"] == "rejected" and w["note"] else "")
                for w in rows)
        await edit(c, text, kb([back_me(lang)]))

    # ---------- 红包 ----------
    @r.callback_query(F.data == "coupon")
    async def coupon(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        await state.set_state(Form.coupon_code)
        await edit(c, title("🧧", tr(lang, "coupon_title")) + tr(lang, "coupon_prompt"), kb([back_me(lang)]))

    @r.message(Form.coupon_code, NOT_CMD)
    async def coupon_code(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        await state.clear()
        try:
            text = await ctx.orders.redeem(m.from_user.id, m.text or "")
        except ValueError as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await m.answer(text, reply_markup=kb([back_me(lang)]))

    # ---------- TRX 预支 ----------
    @r.callback_query(F.data == "adv")
    async def adv(c: CallbackQuery):
        lang = await L(c.from_user)
        if rs.advance_trx <= 0 or not ctx.advances:
            return await edit(c, tr(lang, "adv_off"), kb([back_me(lang)]))
        a = await db.user_open_advance(c.from_user.id)
        if a:
            return await edit(c, title("💳", tr(lang, "adv_title")) + tr(lang, "adv_open", owe=_fmt(a["amount"]),
                                                                          addr=a["address"]), kb([back_me(lang)]))
        body = tr(lang, "adv_body", amt=f"{rs.advance_trx:g}", min=f"{rs.advance_min_usdt:g}",
                  owe=f"{rs.advance_trx + rs.advance_fee:g}", fee=f"{rs.advance_fee:g}")
        await edit(c, title("💳", tr(lang, "adv_title")) + body, kb([[(tr(lang, "btn_adv_go"), "adv:go")], back_me(lang)]))

    @r.callback_query(F.data == "adv:go")
    async def adv_go(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        await state.set_state(Form.adv_addr)
        await edit(c, tr(lang, "send_addr"), kb([back_me(lang)]))

    @r.message(Form.adv_addr, NOT_CMD)
    async def adv_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        await state.clear()
        msg = await m.answer(tr(lang, "working"))
        try:
            text = await ctx.advances.request(m.from_user.id, address)
        except Exception as e:
            text = tr(lang, "err", msg=html.escape(str(e)))
        await msg.edit_text(text, reply_markup=kb([back_me(lang)]))

    # ======================= 我的订单 =======================
    @r.callback_query(F.data == "myorders")
    async def myorders(c: CallbackQuery):
        lang = await L(c.from_user)
        rows = await db.user_orders(c.from_user.id)
        if not rows:
            text = title("📋", tr(lang, "orders_title")) + tr(lang, "orders_none")
        else:
            text = title("📋", tr(lang, "orders_title"), tr(lang, "orders_sub")) + "\n\n".join(
                f"#{o['id']} {_order_desc(o, lang)}\n"
                f"{datetime.fromtimestamp(o['created_at']):%m-%d %H:%M} · "
                f"{o['amount_sun'] / SUN:.3f} {o['currency'] if 'currency' in o.keys() else 'TRX'}"
                f"{tr(lang, 'bal_mark') if o['txid'] == 'balance' else ''} · {pick(STATUS, o['status'], lang)}"
                for o in rows)
        await edit(c, text, kb([back(lang)]))

    # ======================= 地址查询 =======================
    @r.callback_query(F.data == "query")
    async def query(c: CallbackQuery, state: FSMContext):
        lang = await L(c.from_user)
        await state.set_state(Form.query_addr)
        await edit(c, title("🔍", tr(lang, "query_title")) + tr(lang, "query_prompt"), kb([back(lang)]))

    async def _query_text(address: str, lang: str) -> str:
        info = await ctx.tron.account_info(address)
        if not info["activated"]:
            return tr(lang, "query_inactive", addr=address)
        need = tr(lang, "query_enough" if info["energy"] >= cfg.per_tx_energy else "query_short")
        return title("🔍", tr(lang, "query_title")) + tr(
            lang, "query_body", addr=address, trx=f"{info['trx']:,.2f}", usdt=f"{info['usdt']:,.2f}",
            energy=f"{info['energy']:,}", bw=f"{info['bandwidth']:,}", need=need)

    @r.message(Form.query_addr, NOT_CMD)
    async def query_addr(m: Message, state: FSMContext):
        lang = await L(m.from_user)
        address = (m.text or "").strip()
        if not _valid_addr(address):
            await m.answer(tr(lang, "addr_invalid"))
            return
        await state.clear()
        try:
            text = await _query_text(address, lang)
        except Exception:
            await m.answer(tr(lang, "query_fail"), reply_markup=kb([back(lang)]))
            return
        await m.answer(text, reply_markup=kb([[(tr(lang, "btn_rent"), "energy"), (tr(lang, "btn_query_again"), "query")],
                                              back(lang)]))

    # ======================= 管理员：命令 =======================
    @r.message(Command("done"))
    async def done(m: Message, command: CommandObject):
        if not is_admin(m.from_user.id):
            return
        if not command.args or not command.args.strip().isdigit():
            await m.answer("用法：/done 订单号")
            return
        await m.answer(await ctx.orders.complete_premium(int(command.args.strip())))

    @r.message(Command("stats"))
    async def stats(m: Message):
        if not is_admin(m.from_user.id):
            return
        today = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        s = await db.stats(today)
        inc = s["income"]
        await m.answer(
            title("📊", "今日数据")
            + f"TRX 入账　<b>{(inc.get('TRX') or {}).get('amount', 0) / SUN:,.2f}</b>（{(inc.get('TRX') or {}).get('count', 0)} 笔）\n"
            f"USDT 入账　<b>{(inc.get('USDT') or {}).get('amount', 0) / SUN:,.2f}</b>（{(inc.get('USDT') or {}).get('count', 0)} 笔）\n"
            f"付费订单　<b>{s['orders_today']}</b>\n新增用户　<b>{s['users_new']}</b>（累计 {s['users']}）\n{SEP}\n"
            f"生效闪租　{s['deleg']['c']} 笔\n托管地址　{s['hosting']['c']} 个（剩 {s['hosting']['r']} 笔）\n"
            f"用户余额　{s['balance_total'] / SUN:,.2f} TRX\n{SEP}\n"
            f"待开通会员　<b>{s['premium_todo']}</b>\n待审核提现　<b>{s['withdraw_todo']['c']}</b>\n失败入账　<b>{s['failed']}</b>"
        )

    @r.message(Command("wallet"))
    async def wallet(m: Message):
        if not is_admin(m.from_user.id):
            return
        s = await ctx.tron.wallet_status()
        await m.answer(
            f"<b>服务钱包</b>\n<code>{ctx.tron.address}</code>\n\n"
            f"TRX：{s['trx']:.2f}\nUSDT：{s['usdt']:.2f}\n可用能量：{s['energy_available']:,}"
        )

    # ======================= 管理员：Telegram 内审批 =======================
    @r.callback_query(F.data.startswith("adm:"))
    async def admin_action(c: CallbackQuery):
        if not is_admin(c.from_user.id):
            return await c.answer("无权限", show_alert=True)
        parts = c.data.split(":")
        if parts[1] == "x":
            with contextlib.suppress(TelegramBadRequest):
                await c.message.edit_reply_markup(reply_markup=None)
            return await c.answer("已取消")
        _, kind, act, oid = parts
        oid, actor = int(oid), f"tg:{c.from_user.id}"
        confirm = {
            ("wd", "ok"): ("确认通过并打款", "okc"), ("wd", "no"): ("确认驳回并退回余额", "noc"),
            ("pm", "no"): ("确认退款到用户余额", "noc"),
        }
        if (kind, act) in confirm:  # 涉及资金的操作二次确认
            if kind == "wd" and not cfg.tg_withdraw_approve:
                return await c.answer("Telegram 内审批提现未开启，请到网页后台处理", show_alert=True)
            label, nxt = confirm[(kind, act)]
            await c.message.edit_reply_markup(reply_markup=kb([[(f"⚠️ {label}", f"adm:{kind}:{nxt}:{oid}")],
                                                               [("取消", "adm:x")]]))
            return await c.answer()
        try:
            if kind == "wd" and act == "okc":
                if not cfg.tg_withdraw_approve:
                    raise ValueError("Telegram 内审批提现未开启")
                msg = await ctx.withdraw.approve(oid, actor)
            elif kind == "wd" and act == "noc":
                msg = await ctx.withdraw.reject(oid, "未通过审核，如有疑问请联系客服")
            elif kind == "pm" and act == "ok":
                msg = await ctx.orders.complete_premium(oid)
            elif kind == "pm" and act == "noc":
                msg = await ctx.orders.refund_premium(oid)
            else:
                return await c.answer("未知操作", show_alert=True)
            ok = True
        except Exception as e:
            msg, ok = f"操作失败：{e}", False
        await db.add_audit(actor, f"tg:{kind}:{act}:{oid}", msg, ok)
        with contextlib.suppress(TelegramBadRequest):
            await c.message.edit_text(f"{c.message.html_text}\n\n{'✅' if ok else '❌'} {html.escape(msg)}（{actor}）",
                                      reply_markup=None)
        await c.answer()

    # ======================= 兜底：过期按钮 =======================
    @r.callback_query()
    async def stale(c: CallbackQuery, state: FSMContext):
        """会话已过期或按钮来自旧消息：给出提示，避免按钮一直转圈。"""
        await state.clear()
        lang = await L(c.from_user)
        await c.answer(tr(lang, "stale"), show_alert=True)
        with contextlib.suppress(TelegramBadRequest):
            await c.message.edit_text(welcome(lang), reply_markup=main_kb(lang))

    # ======================= 群组模式 =======================
    def private_btn(lang: str):
        if not ctx.bot_username:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=tr(lang, "btn_private"), url=f"https://t.me/{ctx.bot_username}?start=group")]])

    @g.message(Command("start", "help"))
    async def g_help(m: Message):
        lang = detect(m.from_user.language_code if m.from_user else None)
        await m.reply(tr(lang, "group_help"), reply_markup=private_btn(lang))

    @g.message(Command("price"))
    async def g_price(m: Message):
        lang = detect(m.from_user.language_code if m.from_user else None)
        lines = [tr(lang, "energy_line", trx=p.trx, energy=f"{p.energy:,}", hours=p.hours, flag="")
                 for p in rs.energy_plans]
        await m.reply(tr(lang, "group_price", energy="\n".join(lines), rate=await _rate_text(lang)),
                      reply_markup=private_btn(lang))

    @g.message(Command("query"))
    async def g_query(m: Message, command: CommandObject):
        lang = detect(m.from_user.language_code if m.from_user else None)
        address = (command.args or "").strip()
        if not _valid_addr(address):
            return await m.reply(tr(lang, "addr_invalid").rstrip("：:"))
        try:
            await m.reply(await _query_text(address, lang), reply_markup=private_btn(lang))
        except Exception:
            await m.reply(tr(lang, "query_fail"))

    root.include_router(r)
    root.include_router(g)
    return root
