"""网页管理后台（FastAPI + Jinja2），与机器人同进程运行，共享 DB / 链上服务。"""
import asyncio
import math
import re
import contextlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
import csv
import io
from fastapi.exception_handlers import http_exception_handler
from fastapi.staticfiles import StaticFiles
from urllib.parse import urlencode, urlparse
import time
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from tronpy.keys import is_base58check_address

from .config import SUN, Config
from .db import DB, now
from .admins import LEVEL, ROLES, AdminStore, allowed, required_role
from .services import BackupService, EnergyService, Notifier, OrderService, RefundService, WithdrawService
from .settings import RuntimeSettings, parse_lines
from .tron import TronService

log = logging.getLogger(__name__)
PAGE_SIZE = 50
LOGIN_WINDOW = 600
LOGIN_MAX_PER_IP = 5
LOGIN_MAX_GLOBAL = 30


@dataclass
class AdminCtx:
    cfg: Config
    db: DB
    tron: TronService
    energy: EnergyService
    orders: OrderService
    notify: Notifier
    rs: RuntimeSettings
    refund: RefundService
    withdraw: WithdrawService | None = None
    backup: BackupService | None = None
    wallets: object = None  # WalletStore
    health: object = None   # dict: monitor / tasks
    advances: object = None  # AdvanceService


def _fmt_time(ts) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%m-%d %H:%M:%S") if ts else "-"


def _today_start() -> int:
    d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def _csv_safe(v):
    """防 CSV 公式注入：以 = + - @ 等开头的文本前加单引号，Excel 不会当作公式执行。数字原样保留。"""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _num(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError("请输入有效数字")
    if not math.isfinite(x) or x <= 0:
        raise ValueError("请输入大于 0 的数字")
    return x


def create_app(ctx: AdminCtx) -> FastAPI:
    cfg, db = ctx.cfg, ctx.db
    admins = AdminStore(cfg, db, getattr(ctx.wallets, "cipher", None))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=cfg.web_secret, max_age=12 * 3600, same_site="strict",
                       https_only=cfg.web_https_only)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 403:  # 权限不足：友好提示并返回
            request.session.setdefault("flash", []).append([str(exc.detail), False])
            return RedirectResponse(referer(request, "/") if request.method == "POST" else "/", status_code=303)
        return await http_exception_handler(request, exc)

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    scan = "https://nile.tronscan.org/#" if "nile" in cfg.tron_api else "https://tronscan.org/#"
    templates.env.filters["t"] = _fmt_time
    templates.env.filters["amt"] = lambda v: f"{(v or 0) / SUN:,.6f}".rstrip("0").rstrip(".")
    templates.env.filters["loads"] = json.loads
    templates.env.filters["short"] = lambda a, n=6: a if not a or len(a) <= n * 2 + 1 else f"{a[:n]}…{a[-n:]}"
    templates.env.filters["num"] = lambda v, d=2: f"{(v or 0):,.{d}f}"

    def qs(request: Request, **kw) -> str:
        """基于当前查询参数生成新的查询串，空值会被移除。"""
        params = {**request.query_params, **{k: str(v) for k, v in kw.items()}}
        return "?" + urlencode({k: v for k, v in params.items() if v not in ("", None)})

    templates.env.globals.update(scan=scan, qs=qs, rs=ctx.rs,
                                 version="1.3")

    # ---------------- 工具 ----------------
    def flash(request: Request, msg: str, ok: bool = True):
        request.session.setdefault("flash", []).append([msg, ok])

    async def render(request: Request, name: str, nav: str, **kw):
        flashes = request.session.pop("flash", [])
        badges = {}
        if request.session.get("user"):
            badges = await db.nav_badges()
        return templates.TemplateResponse(
            request, name,
            {"nav": nav, "flashes": flashes, "csrf": request.session.get("csrf", ""), "badges": badges,
             "service_addr": ctx.tron.address, "role": request.session.get("role", ""),
             "level": LEVEL.get(request.session.get("role", ""), 0), "roles": ROLES,
             "my_totp": await admins.has_totp(request.session.get("user", "")) if request.session.get("user") else False,
             **kw},  # 当前钱包可在后台切换，每次渲染实时读取
        )

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def referer(request: Request, default: str) -> str:
        """仅允许跳回本站相对路径，防止被利用为开放重定向。"""
        ref = urlparse(request.headers.get("referer", ""))
        if ref.netloc and ref.netloc != request.url.netloc:
            return default
        path = ref.path or default
        if not path.startswith("/") or path.startswith("//"):
            return default
        return path + (f"?{ref.query}" if ref.query else "")

    async def login_required(request: Request):
        user = request.session.get("user")
        if not user:
            raise HTTPException(status_code=303, headers={"Location": "/login"})
        role = await admins.current_role(user)  # 被停用/降权立即生效
        if not role:
            request.session.clear()
            raise HTTPException(status_code=303, headers={"Location": "/login"})
        request.session["role"] = role
        if not allowed(role, request.method, request.url.path):
            raise HTTPException(status_code=403, detail=f"权限不足：需要「{ROLES[required_role(request.method, request.url.path)]}」及以上角色")

    async def csrf_ok(request: Request, csrf: str = Form("")):
        await login_required(request)
        if not hmac.compare_digest(csrf, request.session.get("csrf", "")):
            raise HTTPException(status_code=400, detail="CSRF 校验失败，请刷新页面重试")

    async def run_action(request: Request, coro, redirect: str):
        """执行一个后台操作，结果写入 flash 并记录操作日志。"""
        ok = True
        try:
            msg = await coro
        except ValueError as e:  # 输入校验错误
            ok, msg = False, str(e)
        except Exception as e:
            log.exception("后台操作失败")
            ok, msg = False, f"操作失败：{e}"
        flash(request, msg, ok)
        with contextlib.suppress(Exception):
            await db.add_audit(request.session.get("user", "?"), request.url.path, msg, ok)
        return back(redirect)

    # ---------------- 健康检查（供 UptimeRobot 等外部监控）----------------
    @app.get("/health")
    async def health(request: Request, token: str = ""):
        h = ctx.health or {}
        mon, tasks = h.get("monitor"), h.get("tasks", {})
        poll_age = int(time.time() - mon.last_ok) if mon and mon.last_ok else None
        dead = [name for name, t in tasks.items() if t.done()]
        try:
            await db._one("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False
        stale = mon is not None and (poll_age is None or poll_age > cfg.poll_interval * 6 + 60)
        ok = db_ok and not dead and not stale
        body = {"ok": ok}
        if cfg.health_token and hmac.compare_digest(token.encode(), cfg.health_token.encode()):
            body.update(db=db_ok, poll_age=poll_age, dead_tasks=dead, wallet=ctx.tron.address,
                        node=getattr(ctx.tron, "endpoint", None))
        return Response(json.dumps(body, ensure_ascii=False), status_code=200 if ok else 503,
                        media_type="application/json")

    # ---------------- 登录 ----------------
    @app.get("/login")
    async def login_page(request: Request):
        return await render(request, "login.html", "", totp_on=bool(cfg.web_totp_secret))

    # 登录限流：每个 IP 10 分钟内最多失败 5 次；全局 10 分钟内最多失败 30 次（防分布式猜密码）
    fails: dict[str, list[float]] = {}

    def _recent(key: str) -> list[float]:
        t = time.time()
        fails[key] = [x for x in fails.get(key, []) if t - x < LOGIN_WINDOW]
        return fails[key]

    @app.post("/login")
    async def login(request: Request, username: str = Form(...), password: str = Form(...), code: str = Form("")):
        ip = request.client.host if request.client else "?"
        if len(_recent(ip)) >= LOGIN_MAX_PER_IP or len(_recent("*")) >= LOGIN_MAX_GLOBAL:
            await db.add_audit(username[:32], "/login", f"登录被限流 IP {ip}", False)
            flash(request, "失败次数过多，请 10 分钟后再试", ok=False)
            return back("/login")
        role = await admins.authenticate(username, password, code)
        if role:
            fails.pop(ip, None)
            request.session.clear()
            request.session.update(user=username, role=role, csrf=secrets.token_urlsafe(24))
            await db.add_audit(username, "/login", f"登录成功（{ROLES[role]}）IP {ip}", True)
            return back("/")
        t = time.time()
        fails.setdefault(ip, []).append(t)
        fails.setdefault("*", []).append(t)
        await db.add_audit(username[:32], "/login", f"登录失败 IP {ip}", False)
        await asyncio.sleep(1.5)  # 减缓暴力破解
        flash(request, "用户名、密码或动态验证码错误", ok=False)
        return back("/login")

    async def reauth(request: Request, password: str, code: str):
        """敏感操作需当前管理员再次验证密码与动态码，防止会话被盗用后转移资金。"""
        user = request.session.get("user", "?")
        key = "reauth:" + user
        if len(_recent(key)) >= LOGIN_MAX_PER_IP:
            raise ValueError("验证失败次数过多，请 10 分钟后再试")
        if not await admins.authenticate(user, password or "", code or ""):
            fails.setdefault(key, []).append(time.time())
            raise ValueError("身份验证失败：密码或动态验证码错误")

    @app.get("/logout")
    async def logout(request: Request):
        request.session.clear()
        return back("/login")

    # ---------------- 仪表盘 ----------------
    @app.get("/", dependencies=[Depends(login_required)])
    async def dashboard(request: Request):
        stats = await db.stats(_today_start())
        try:
            wallet = await ctx.tron.wallet_status()
        except Exception as e:
            wallet = {"error": str(e)}
        recent, _ = await db.list_txs(None, None, 10, 0)
        return await render(request, "dashboard.html", "dash", s=stats, wallet=wallet, recent=recent,
                      chart=await _chart(7))

    async def _chart(days: int) -> dict:
        start = _today_start() - (days - 1) * 86400
        rows = await db.daily_income(start)
        labels = [(datetime.fromtimestamp(start) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
        series = {}
        for kind in ("TRX", "USDT"):
            vals = {r["d"]: r["s"] / SUN for r in rows if r["kind"] == kind}
            pts = [{"d": d[5:], "v": vals.get(d, 0)} for d in labels]
            series[kind] = {"pts": pts, "max": max([p["v"] for p in pts] + [0]), "sum": sum(p["v"] for p in pts)}
        return series

    # ---------------- 入账记录 ----------------
    @app.get("/txs", dependencies=[Depends(login_required)])
    async def txs(request: Request, status: str = "", kind: str = "", page: int = 1):
        page = max(page, 1)
        rows, total = await db.list_txs(status or None, kind or None, PAGE_SIZE, (page - 1) * PAGE_SIZE)
        pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        return await render(request, "txs.html", "txs", rows=rows, total=total, page=page, pages=pages,
                      status=status, kind=kind)

    @app.post("/txs/{txid}/resolve", dependencies=[Depends(csrf_ok)])
    async def tx_resolve(request: Request, txid: str, note: str = Form("")):
        async def act():
            tx = await db.get_tx(txid)
            if not tx or tx["status"] not in ("failed", "ignored"):
                return "只能处理失败/未识别的入账"
            detail = f"{tx['detail'] or ''} | 人工处理: {note.strip() or '已处理'}"
            await db.finish_tx(txid, "resolved", detail)
            return f"已标记为人工处理：{txid[:12]}…"
        return await run_action(request, act(), referer(request, "/txs"))

    @app.post("/txs/{txid}/refund", dependencies=[Depends(csrf_ok)])
    async def tx_refund(request: Request, txid: str, amount: float = Form(...), note: str = Form("")):
        return await run_action(request, ctx.refund.refund(txid, round(amount * SUN), note.strip()),
                                referer(request, "/txs"))

    # ---------------- 能量委托 ----------------
    @app.get("/delegations", dependencies=[Depends(login_required)])
    async def delegations(request: Request, status: str = "active"):
        rows = await db.list_delegations(status or None)
        return await render(request, "delegations.html", "deleg", rows=rows, status=status, now=now())

    @app.post("/delegations/{did}/reclaim", dependencies=[Depends(csrf_ok)])
    async def deleg_reclaim(request: Request, did: int):
        return await run_action(request, ctx.energy.reclaim_delegation(did), "/delegations")

    # ---------------- 订单 ----------------
    @app.get("/orders", dependencies=[Depends(login_required)])
    async def orders(request: Request, kind: str = "", status: str = ""):
        rows = await db.list_orders(kind or None, status or None)
        return await render(request, "orders.html", "orders", rows=rows, kind=kind, status=status)

    @app.post("/orders/{oid}/complete", dependencies=[Depends(csrf_ok)])
    async def order_complete(request: Request, oid: int):
        return await run_action(request, ctx.orders.complete_premium(oid), referer(request, "/orders"))

    @app.post("/orders/{oid}/refund", dependencies=[Depends(csrf_ok)])
    async def order_refund(request: Request, oid: int):
        return await run_action(request, ctx.orders.refund_premium(oid), referer(request, "/orders"))

    @app.post("/orders/{oid}/cancel", dependencies=[Depends(csrf_ok)])
    async def order_cancel(request: Request, oid: int):
        return await run_action(request, ctx.orders.cancel(oid), referer(request, "/orders"))

    # ---------------- 托管 ----------------
    @app.get("/hosting", dependencies=[Depends(login_required)])
    async def hosting(request: Request):
        return await render(request, "hosting.html", "hosting", rows=await db.list_all_hostings())

    @app.post("/hosting/add", dependencies=[Depends(csrf_ok)])
    async def hosting_add(request: Request, address: str = Form(...), user_id: int = Form(...),
                          count: int = Form(...)):
        async def act():
            a = address.strip()
            if not is_base58check_address(a) or not a.startswith("T"):
                raise ValueError("地址格式不正确")
            if count <= 0:
                raise ValueError("笔数必须大于 0")
            await db.add_hosting(a, user_id, count)
            return f"已为 {a} 增加 {count} 笔"
        return await run_action(request, act(), "/hosting")

    @app.post("/hosting/{address}/set", dependencies=[Depends(csrf_ok)])
    async def hosting_set(request: Request, address: str, remaining: int = Form(...)):
        async def act():
            if remaining < 0:
                raise ValueError("剩余笔数不能为负")
            if not await db.get_hosting(address):
                return "托管地址不存在"
            await db.update_hosting(address, remaining=remaining)
            return f"{address} 剩余笔数已设为 {remaining}"
        return await run_action(request, act(), "/hosting")

    @app.post("/hosting/{address}/stop", dependencies=[Depends(csrf_ok)])
    async def hosting_stop(request: Request, address: str):
        return await run_action(request, ctx.energy.stop_hosting(address), "/hosting")

    # ---------------- 用户 & 群发 ----------------
    @app.get("/users", dependencies=[Depends(login_required)])
    async def users(request: Request, page: int = 1, q: str = ""):
        page = max(page, 1)
        rows, total = await db.list_users(PAGE_SIZE, (page - 1) * PAGE_SIZE, q)
        pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        return await render(request, "users.html", "users", rows=rows, total=total, page=page, pages=pages, q=q)

    @app.get("/users/{uid}", dependencies=[Depends(login_required)])
    async def user_detail(request: Request, uid: int):
        u = await db.get_user(uid)
        if not u:
            flash(request, "用户不存在", ok=False)
            return back("/users")
        return await render(
            request, "user_detail.html", "users", u=u,
            inviter=await db.get_user(u["inviter_id"]) if u["inviter_id"] else None,
            st=await db.invite_stats(uid), ledger=await db.list_ledger(uid, 100),
            orders=await db.user_orders(uid, 50), hostings=await db.user_hostings(uid),
        )

    @app.post("/users/{uid}/balance", dependencies=[Depends(csrf_ok)])
    async def user_balance(request: Request, uid: int, delta: float = Form(...), note: str = Form("")):
        async def act():
            d = round(delta * SUN)
            if d == 0:
                raise ValueError("调整金额不能为 0")
            if not note.strip():
                raise ValueError("请填写调整原因")
            bal = await db.change_balance(uid, d, "admin", note.strip())
            return f"用户 {uid} 余额 {'+' if d > 0 else ''}{d / SUN:g} TRX，当前 {bal / SUN:g}"
        return await run_action(request, act(), f"/users/{uid}")

    @app.get("/audit", dependencies=[Depends(login_required)])
    async def audit(request: Request, page: int = 1):
        page = max(page, 1)
        rows, total = await db.list_audit(PAGE_SIZE, (page - 1) * PAGE_SIZE)
        pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        return await render(request, "audit.html", "audit", rows=rows, total=total, page=page, pages=pages)

    @app.post("/broadcast", dependencies=[Depends(csrf_ok)])
    async def broadcast(request: Request, text: str = Form(...)):
        text = text.strip()
        if not text:
            flash(request, "内容不能为空", ok=False)
            return back("/users")
        ids = await db.all_user_ids()

        async def send_all():
            for uid in ids:
                await ctx.notify.user(uid, text)
                await asyncio.sleep(0.05)  # Telegram 限速约 30 条/秒
            log.info("群发完成，共 %d 人", len(ids))

        asyncio.create_task(send_all())
        flash(request, f"已开始向 {len(ids)} 位用户发送，后台进行中")
        await db.add_audit(request.session.get("user", "?"), "/broadcast", f"群发 {len(ids)} 人：{text[:100]}", True)
        return back("/users")

    # ---------------- 提现审核 ----------------
    @app.get("/withdrawals", dependencies=[Depends(login_required)])
    async def withdrawals(request: Request, status: str = "pending"):
        rows = await db.list_withdrawals(status or None)
        dual = ctx.rs.withdraw_dual_threshold * SUN if ctx.rs.withdraw_dual_threshold > 0 else None
        return await render(request, "withdrawals.html", "withdraw", rows=rows, status=status, dual=dual,
                            me=request.session.get("user"))

    @app.post("/withdrawals/{wid}/approve", dependencies=[Depends(csrf_ok)])
    async def withdraw_approve(request: Request, wid: int):
        return await run_action(request, ctx.withdraw.approve(wid, request.session.get("user", "?")), "/withdrawals")

    @app.post("/withdrawals/{wid}/reject", dependencies=[Depends(csrf_ok)])
    async def withdraw_reject(request: Request, wid: int, note: str = Form("")):
        return await run_action(request, ctx.withdraw.reject(wid, note.strip()), "/withdrawals")

    # ---------------- CSV 导出 ----------------
    EXPORTS = {
        "txs": ("入账记录", "SELECT datetime(created_at,'unixepoch','localtime') 时间, txid 交易哈希, kind 币种, "
                "amount/1e6 金额, sender 付款地址, status 状态, detail 处理结果 FROM processed_tx ORDER BY created_at DESC"),
        "orders": ("订单", "SELECT id 订单号, kind 类型, plan 内容, target 目标, amount_sun/1e6 金额TRX, user_id 用户, "
                   "status 状态, txid 付款交易, datetime(created_at,'unixepoch','localtime') 创建时间 FROM orders ORDER BY id DESC"),
        "withdrawals": ("提现", "SELECT id 编号, user_id 用户, amount/1e6 扣除余额, fee/1e6 手续费, (amount-fee)/1e6 实际到账, "
                        "address 收款地址, status 状态, txid 打款交易, note 备注, "
                        "datetime(created_at,'unixepoch','localtime') 申请时间 FROM withdrawals ORDER BY id DESC"),
        "ledger": ("余额流水", "SELECT id 编号, user_id 用户, delta/1e6 变动TRX, balance_after/1e6 余额TRX, reason 类型, "
                   "ref 备注, datetime(created_at,'unixepoch','localtime') 时间 FROM ledger ORDER BY id DESC"),
        "users": ("用户", "SELECT user_id 用户ID, username 用户名, balance/1e6 余额TRX, inviter_id 邀请人, "
                  "datetime(first_seen,'unixepoch','localtime') 首次使用, datetime(last_seen,'unixepoch','localtime') 最近使用 "
                  "FROM users ORDER BY first_seen DESC"),
    }

    @app.get("/export/{name}.csv", dependencies=[Depends(login_required)])
    async def export(request: Request, name: str):
        if name not in EXPORTS:
            raise HTTPException(404)
        label, sql = EXPORTS[name]
        cur = await db.conn.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = await cur.fetchall()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        w.writerows([tuple(_csv_safe(v) for v in r) for r in rows])
        await db.add_audit(request.session.get("user", "?"), f"/export/{name}.csv", f"导出{label} {len(rows)} 行", True)
        fname = f"{name}-{datetime.now():%Y%m%d-%H%M}.csv"
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    # ---------------- 备份 ----------------
    @app.post("/backup", dependencies=[Depends(csrf_ok)])
    async def backup_now(request: Request):
        async def act():
            if not ctx.backup or cfg.db_path == ":memory:":
                raise ValueError("当前为内存数据库，无需备份")
            return f"已备份到 {await ctx.backup.run_once()}"
        return await run_action(request, act(), "/settings")

    # ---------------- 服务钱包 ----------------
    async def _wallet_rows():
        rows = []
        for w in await db.list_wallets():
            try:
                st = await ctx.tron.wallet_status(w["address"])
            except Exception as e:
                st = {"error": str(e)}
            rows.append({"w": w, "st": st, "ob": await db.wallet_obligations(w["address"])})
        return rows

    @app.get("/wallets", dependencies=[Depends(login_required)])
    async def wallets_page(request: Request):
        return await render(request, "wallets.html", "wallets", rows=await _wallet_rows(),
                            watch_days=cfg.wallet_watch_days, now=int(time.time()),
                            totp_on=await admins.has_totp(request.session.get("user", "")))

    def _wallet_action(path: str, fn):
        """注册一个需要二次验证的钱包操作。fn(request, form) -> 结果文案"""
        async def handler(request: Request):
            form = await request.form()
            address = request.path_params.get("address", "")

            async def act():
                await reauth(request, form.get("password", ""), form.get("code", ""))
                return await fn(request, address, form)
            return await run_action(request, act(), "/wallets")
        app.post(path, dependencies=[Depends(csrf_ok)])(handler)

    actor = lambda r: r.session.get("user", "?")  # noqa: E731

    _wallet_action("/wallets/import", lambda r, a, f: ctx.wallets.import_key(
        f.get("private_key", ""), f.get("label", ""), actor(r), activate=f.get("activate") == "1"))
    _wallet_action("/wallets/{address}/activate", lambda r, a, f: ctx.wallets.activate(a, actor(r)))
    _wallet_action("/wallets/{address}/sweep", lambda r, a, f: ctx.wallets.sweep(a, actor(r)))
    _wallet_action("/wallets/{address}/stake", lambda r, a, f: ctx.wallets.stake(
        a, _num(f.get("trx")), actor(r), "BANDWIDTH" if f.get("resource") == "BANDWIDTH" else "ENERGY"))
    _wallet_action("/wallets/{address}/unstake", lambda r, a, f: ctx.wallets.unstake(a, _num(f.get("trx")), actor(r)))
    _wallet_action("/wallets/{address}/migrate-hosting", lambda r, a, f: ctx.energy.migrate_hosting(a))
    _wallet_action("/wallets/{address}/withdraw-unfrozen", lambda r, a, f: ctx.wallets.withdraw_unfrozen(a, actor(r)))

    @app.post("/wallets/generate", dependencies=[Depends(csrf_ok)])
    async def wallet_generate(request: Request, label: str = Form(""), password: str = Form(""), code: str = Form("")):
        try:
            await reauth(request, password, code)
            addr, key = await ctx.wallets.generate(label, actor(request))
        except ValueError as e:
            flash(request, str(e), ok=False)
            await db.add_audit(actor(request), "/wallets/generate", str(e), False)
            return back("/wallets")
        await db.add_audit(actor(request), "/wallets/generate", f"生成新钱包 {addr}（未启用）", True)
        # 私钥只在本次响应中展示一次，不写入会话/日志
        resp = await render(request, "wallet_generated.html", "wallets", wallet_addr=addr, key=key)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------------- 红包码 ----------------
    @app.get("/coupons", dependencies=[Depends(login_required)])
    async def coupons_page(request: Request):
        return await render(request, "coupons.html", "coupons", rows=await db.list_coupons(), now=int(time.time()))

    @app.post("/coupons/create", dependencies=[Depends(csrf_ok)])
    async def coupon_create(request: Request, code: str = Form(""), amount: float = Form(...),
                            max_uses: int = Form(...), days: float = Form(0), note: str = Form("")):
        async def act():
            c = (code or "").strip().upper() or secrets.token_hex(4).upper()
            if not re.fullmatch(r"[A-Z0-9]{4,24}", c):
                raise ValueError("红包码为 4~24 位字母或数字")
            amt = _num(amount)
            if max_uses < 1:
                raise ValueError("可领取次数至少 1")
            if await db._one("SELECT 1 FROM coupons WHERE code=?", (c,)):
                raise ValueError("红包码已存在")
            exp = int(time.time() + days * 86400) if days > 0 else None
            await db.create_coupon(c, int(round(amt * SUN)), max_uses, exp, note.strip(), actor(request))
            return f"已创建红包码 {c}：{amt:g} TRX × {max_uses} 份（总计 {amt * max_uses:g} TRX）"
        return await run_action(request, act(), "/coupons")

    @app.post("/coupons/{code}/toggle", dependencies=[Depends(csrf_ok)])
    async def coupon_toggle(request: Request, code: str):
        async def act():
            c = await db._one("SELECT active FROM coupons WHERE code=?", (code,))
            if not c:
                raise ValueError("红包码不存在")
            await db.set_coupon_active(code, not c["active"])
            return f"红包码 {code} 已{'停用' if c['active'] else '启用'}"
        return await run_action(request, act(), "/coupons")

    # ---------------- TRX 预支 ----------------
    @app.get("/advances", dependencies=[Depends(login_required)])
    async def advances_page(request: Request, status: str = "open"):
        cnt, total = await db.count_open_advances()
        return await render(request, "advances.html", "advances", rows=await db.list_advances(status or None),
                            status=status, open_count=cnt, open_total=total)

    @app.post("/advances/{aid}/writeoff", dependencies=[Depends(csrf_ok)])
    async def advance_writeoff(request: Request, aid: int, note: str = Form("")):
        return await run_action(request, ctx.advances.write_off(aid, note.strip()), "/advances")

    @app.post("/advances/{aid}/repaid", dependencies=[Depends(csrf_ok)])
    async def advance_repaid(request: Request, aid: int, note: str = Form("")):
        return await run_action(request, ctx.advances.mark_repaid(aid, note.strip()), "/advances")

    # ---------------- 利润报表 ----------------
    @app.get("/reports", dependencies=[Depends(login_required)])
    async def reports(request: Request, days: int = 30):
        days = max(1, min(days, 365))
        rows = await db.report(_today_start() - (days - 1) * 86400)
        keys = ["energy", "orders", "swap_trx", "wd_fee", "income_trx", "commission", "coupon", "advance_loss",
                "cost_trx", "profit_trx", "swap_usdt"]
        total = {k: sum(r[k] for r in rows) for k in keys}
        return await render(request, "reports.html", "reports", rows=rows, total=total, days=days)

    @app.get("/reports.csv", dependencies=[Depends(login_required)])
    async def reports_csv(request: Request, days: int = 30):
        days = max(1, min(days, 365))
        rows = await db.report(_today_start() - (days - 1) * 86400)
        cols = [("d", "日期"), ("energy", "能量直租TRX"), ("orders", "订单TRX"), ("swap_trx", "闪兑手续费TRX"),
                ("wd_fee", "提现手续费TRX"), ("income_trx", "收入合计TRX"), ("commission", "返佣TRX"),
                ("coupon", "红包TRX"), ("advance_loss", "预支坏账TRX"), ("cost_trx", "成本合计TRX"),
                ("profit_trx", "毛利TRX"), ("swap_usdt", "闪兑手续费USDT")]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([c[1] for c in cols])
        for r in rows:
            w.writerow([r["d"]] + [r[k] / SUN for k, _ in cols[1:]])
        await db.add_audit(actor(request), "/reports.csv", f"导出利润报表 {days} 天", True)
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="report-{days}d.csv"'})

    # ---------------- 管理员 ----------------
    @app.get("/admins", dependencies=[Depends(login_required)])
    async def admins_page(request: Request):
        return await render(request, "admins.html", "admins", rows=await db.list_admins(), builtin=cfg.web_user,
                            builtin_totp=bool(cfg.web_totp_secret))

    def _admin_action(path: str, fn):
        async def handler(request: Request):
            form = await request.form()
            name = request.path_params.get("username", "")

            async def act():
                await reauth(request, form.get("password", ""), form.get("code", ""))
                if name and name == request.session.get("user"):
                    raise ValueError("不能修改自己的账号，请让其他超级管理员操作")
                return await fn(name, form)
            return await run_action(request, act(), "/admins")
        app.post(path, dependencies=[Depends(csrf_ok)])(handler)

    _admin_action("/admins/create", lambda n, f: admins.create(f.get("new_username", "").strip(),
                                                               f.get("new_password", ""), f.get("new_role", "")))
    _admin_action("/admins/{username}/role", lambda n, f: admins.set_role(n, f.get("new_role", "")))
    _admin_action("/admins/{username}/disable", lambda n, f: admins.set_active(n, False))
    _admin_action("/admins/{username}/enable", lambda n, f: admins.set_active(n, True))
    _admin_action("/admins/{username}/password", lambda n, f: admins.reset_password(n, f.get("new_password", "")))
    _admin_action("/admins/{username}/totp-off", lambda n, f: admins.disable_totp(n))

    @app.post("/admins/{username}/totp-on", dependencies=[Depends(csrf_ok)])
    async def admin_totp_on(request: Request, username: str, password: str = Form(""), code: str = Form("")):
        try:
            await reauth(request, password, code)
            if username == request.session.get("user"):
                raise ValueError("不能修改自己的账号")
            secret, uri = await admins.enable_totp(username)
        except ValueError as e:
            flash(request, str(e), ok=False)
            return back("/admins")
        await db.add_audit(actor(request), f"/admins/{username}/totp-on", f"为 {username} 开启两步验证", True)
        resp = await render(request, "admin_totp.html", "admins", target=username, secret=secret, uri=uri)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------------- 配置 ----------------
    @app.get("/settings", dependencies=[Depends(login_required)])
    async def settings(request: Request):
        rs = ctx.rs
        text = {
            "energy": "\n".join(f"{p.trx} {p.energy} {p.hours}" for p in rs.energy_plans),
            "package": "\n".join(f"{p.count} {p.trx}" for p in rs.package_plans),
            "premium": "\n".join(f"{p.months} {p.trx}" for p in rs.premium_plans),
            "vip": "\n".join(f"{t.spend} {t.pct}" for t in rs.vip_tiers),
            "bandwidth": "\n".join(f"{p.trx} {p.bandwidth} {p.hours}" for p in rs.bandwidth_plans),
        }
        return await render(request, "settings.html", "settings", cfg=cfg, rs=rs, text=text)

    @app.post("/settings", dependencies=[Depends(csrf_ok)])
    async def settings_save(request: Request, energy: str = Form(...), package: str = Form(...),
                            premium: str = Form(...), swap_fee_pct: float = Form(...),
                            swap_min_usdt: float = Form(...), swap_min_trx: float = Form(...),
                            alert_min_trx: float = Form(...), alert_min_energy: int = Form(...),
                            ref_pct: float = Form(...), topup_min: float = Form(...),
                            withdraw_min: float = Form(...), withdraw_fee: float = Form(...),
                            auto_refund: str = Form(""), hot_max_trx: float = Form(0), hot_max_usdt: float = Form(0),
                            withdraw_max_single: float = Form(0), withdraw_daily_user: float = Form(0),
                            withdraw_new_user_hours: float = Form(0), withdraw_dual_threshold: float = Form(0),
                            first_order_pct: float = Form(0), vip_tiers: str = Form(""), bandwidth: str = Form(""),
                            usdt_pay: str = Form(""), advance_trx: float = Form(0), advance_fee: float = Form(0),
                            advance_min_usdt: float = Form(0), advance_max_open: int = Form(0)):
        async def act():
            await ctx.rs.update({
                "energy_plans": parse_lines(energy, ("trx", "energy", "hours"), "能量套餐"),
                "package_plans": parse_lines(package, ("count", "trx"), "笔数套餐"),
                "premium_plans": parse_lines(premium, ("months", "trx"), "会员套餐"),
                "swap_fee_pct": swap_fee_pct, "swap_min_usdt": swap_min_usdt, "swap_min_trx": swap_min_trx,
                "alert_min_trx": alert_min_trx, "alert_min_energy": alert_min_energy,
                "ref_pct": ref_pct, "topup_min": topup_min,
                "withdraw_min": withdraw_min, "withdraw_fee": withdraw_fee,
                "auto_refund": auto_refund == "1", "hot_max_trx": hot_max_trx, "hot_max_usdt": hot_max_usdt,
                "withdraw_max_single": withdraw_max_single, "withdraw_daily_user": withdraw_daily_user,
                "withdraw_new_user_hours": withdraw_new_user_hours, "withdraw_dual_threshold": withdraw_dual_threshold,
                "first_order_pct": first_order_pct,
                "vip_tiers": parse_lines(vip_tiers, ("spend", "pct"), "会员等级", allow_empty=True),
                "bandwidth_plans": parse_lines(bandwidth, ("trx", "bandwidth", "hours"), "带宽套餐", allow_empty=True),
                "usdt_pay": usdt_pay == "1", "advance_trx": advance_trx, "advance_fee": advance_fee,
                "advance_min_usdt": advance_min_usdt, "advance_max_open": advance_max_open,
            })
            return "配置已保存，立即生效"
        return await run_action(request, act(), "/settings")

    return app


class _Server(uvicorn.Server):
    """不接管进程信号，由 aiogram 负责 Ctrl+C。"""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def build_server(ctx: AdminCtx) -> _Server:
    config = uvicorn.Config(create_app(ctx), host=ctx.cfg.web_host, port=ctx.cfg.web_port,
                            log_level="warning", proxy_headers=True)
    return _Server(config)
