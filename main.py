import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage

from app.admin import AdminCtx, build_server
from app.bot import Ctx, build_router
from app.config import load_config
from app.db import DB
from app.monitor import PaymentMonitor
from app.services import (AdvanceService, AlertService, BackupService, ColdSweepService, EnergyService, Notifier,
                          OrderService, RefundService, SwapService, WithdrawService)
from app.settings import RuntimeSettings
from app.tron import TronService
from app.wallets import WalletStore


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()

    db = DB(cfg.db_path)
    await db.connect()

    recovered = await db.recover_interrupted()
    rs = RuntimeSettings(cfg, db)
    await rs.load()

    tron = TronService(cfg)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
    notify = Notifier(bot, cfg.admin_ids)
    wallets = WalletStore(cfg, db, tron, notify)
    await wallets.load()  # 从数据库解密加载全部钱包；首次启动时导入 .env 的 PRIVATE_KEY
    logging.info("服务钱包地址: %s（共 %d 个钱包）", tron.address, len(tron.owners))
    approval_error = None
    try:
        await tron.ensure_approval()
    except Exception as e:  # 网络抖动不应导致整个程序无法启动；仅 USDT→TRX 闪兑会受影响
        approval_error = e
        logging.exception("USDT 授权检查失败，USDT→TRX 闪兑可能不可用")

    energy = EnergyService(cfg, db, tron, notify, rs)
    advances = AdvanceService(cfg, db, tron, notify, rs)
    swap = SwapService(cfg, tron, rs, advances)
    orders = OrderService(cfg, db, notify, rs, energy, swap)
    energy.on_depleted = orders.auto_renew  # 托管笔数用完时从余额自动续费
    refund = RefundService(db, tron)
    withdraw = WithdrawService(db, tron, notify, rs, cfg.tg_withdraw_approve)
    backup = BackupService(cfg, db, notify)
    alerts = AlertService(tron, notify, rs)
    monitor = PaymentMonitor(cfg, db, tron, energy, swap, orders, notify, rs, wallets, refund)

    dp = Dispatcher(storage=MemoryStorage())
    if any(recovered.values()):
        msg = (f"⚠️ 检测到上次进程异常中断：入账 {recovered['processing']} 笔、退款 {recovered['refunding']} 笔、"
               f"提现 {recovered['withdrawals']} 笔需人工核查，请到后台查看")
        logging.warning(msg)
        await notify.admin(msg)
    me = await bot.get_me()
    logging.info("机器人: @%s", me.username)
    dp.include_router(build_router(Ctx(cfg, db, tron, energy, swap, orders, rs, me.username, withdraw, advances)))

    if approval_error:
        await notify.admin(f"⚠️ 启动时 USDT 授权检查失败：{approval_error}\nUSDT→TRX 闪兑可能失败，请检查网络后重启")

    def guard(name: str, coro):
        """后台任务意外退出时记录日志并通知管理员，而不是静默消失。"""
        async def run():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except BaseException as e:
                logging.exception("后台任务 %s 异常退出", name)
                await notify.admin(f"🚨 后台任务「{name}」异常退出：{e}\n请检查日志并重启服务")
        return asyncio.create_task(run(), name=name)

    tasks = [guard("入账监听", monitor.run()), guard("闪租回收", energy.expire_loop()),
             guard("智能托管", energy.hosting_loop()), guard("余额告警", alerts.loop()),
             guard("数据库备份", backup.loop()), guard("冷钱包归集", ColdSweepService(cfg, tron, notify, rs).loop())]
    health = {"monitor": monitor, "tasks": {t.get_name(): t for t in tasks}}

    web = None
    if cfg.web_password:
        web = build_server(AdminCtx(cfg, db, tron, energy, orders, notify, rs, refund, withdraw, backup, wallets, health, advances))
        tasks.append(guard("管理后台", web.serve()))
        logging.info("管理后台: http://%s:%d", cfg.web_host, cfg.web_port)
    else:
        logging.warning("未设置 ADMIN_WEB_PASSWORD，管理后台未启动")

    try:
        await dp.start_polling(bot)
    finally:
        if web:
            web.should_exit = True
            await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
