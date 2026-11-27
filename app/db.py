import asyncio
import json
import random
import time

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
-- 已处理的入账交易（防重复处理）
CREATE TABLE IF NOT EXISTS processed_tx (
    txid TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    sender TEXT NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL,          -- processing / done / failed / ignored
    detail TEXT,
    created_at INTEGER NOT NULL
);
-- 能量闪租的委托记录，到期自动回收
CREATE TABLE IF NOT EXISTS delegations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receiver TEXT NOT NULL,
    sun INTEGER NOT NULL,
    energy INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    status TEXT NOT NULL,          -- active / done / failed
    attempts INTEGER NOT NULL DEFAULT 0,
    txid TEXT
);
-- 机器人内下单（笔数套餐 / 飞机会员），用唯一金额匹配付款
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,            -- package / premium
    plan TEXT NOT NULL,
    target TEXT NOT NULL,
    amount_sun INTEGER NOT NULL,
    status TEXT NOT NULL,          -- pending / paid / done / expired
    created_at INTEGER NOT NULL,
    txid TEXT
);
-- 智能托管地址
CREATE TABLE IF NOT EXISTS hosting (
    address TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    remaining INTEGER NOT NULL,
    delegated_sun INTEGER NOT NULL DEFAULT 0,
    baseline INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);
-- 机器人用户（用于后台统计与群发）
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
-- 余额流水
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    delta INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    reason TEXT NOT NULL,          -- topup / purchase / refund / commission / admin
    ref TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id);
-- 服务钱包（私钥加密存储）；同一时刻仅一个 active
CREATE TABLE IF NOT EXISTS wallets (
    address TEXT PRIMARY KEY,
    enc_key TEXT NOT NULL,
    label TEXT,
    status TEXT NOT NULL,          -- active / retired
    created_at INTEGER NOT NULL,
    retired_at INTEGER
);
-- 后台管理员（.env 中的 ADMIN_WEB_USER 为内置超级管理员，不在此表）
CREATE TABLE IF NOT EXISTS admins (
    username TEXT PRIMARY KEY,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL,            -- support / finance / super
    totp_enc TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_login INTEGER
);
-- 红包码：领取后直接计入余额
CREATE TABLE IF NOT EXISTS coupons (
    code TEXT PRIMARY KEY,
    amount INTEGER NOT NULL,
    max_uses INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    created_by TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS coupon_uses (
    code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (code, user_id)
);
-- TRX 预支：先借 TRX 给地址支付手续费，用户之后转入 USDT 闪兑时自动扣还
CREATE TABLE IF NOT EXISTS advances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,       -- 待还 TRX（sun，含手续费）
    principal INTEGER NOT NULL,
    status TEXT NOT NULL,          -- open / repaid / written_off
    txid TEXT,
    note TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
-- 提现申请
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,       -- 从余额扣除的总额（含手续费）
    fee INTEGER NOT NULL,
    address TEXT NOT NULL,
    status TEXT NOT NULL,          -- pending / processing / done / rejected
    txid TEXT,
    note TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
-- 后台操作日志
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    ok INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
"""

# 旧库升级：给已有表补列
MIGRATIONS = {
    "users": {"balance": "INTEGER NOT NULL DEFAULT 0", "inviter_id": "INTEGER", "lang": "TEXT"},
    # 多钱包：记录委托/托管由哪个钱包发起（回收必须由同一钱包签名）、入账进入哪个钱包（退款从该钱包出）
    "delegations": {"owner": "TEXT", "resource": "TEXT NOT NULL DEFAULT 'ENERGY'"},
    "hosting": {"owner": "TEXT", "auto_renew": "INTEGER NOT NULL DEFAULT 0", "renew_count": "INTEGER"},
    "processed_tx": {"wallet": "TEXT", "biz": "TEXT", "fee": "INTEGER NOT NULL DEFAULT 0"},
    "withdrawals": {"approvals": "TEXT"},
    # currency：订单收款币种；value_trx：订单折合 TRX 价值（报表/返佣用）
    "orders": {"currency": "TEXT NOT NULL DEFAULT 'TRX'", "value_trx": "INTEGER"},

}


def now() -> int:
    return int(time.time())


# 订单过期后的宽限期：期间到账仍按订单处理，且该金额不会分配给新订单
ORDER_GRACE = 15 * 60
# 该时间内出现过的订单金额，若无法匹配订单则不自动闪兑，转人工处理
ORDER_SUSPECT_WINDOW = 24 * 3600


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None
        # 所有协程共用一个连接：写操作串行化，保证多语句操作（余额+流水等）不被其它协程的提交/回滚打断
        self._lock = asyncio.Lock()

    async def connect(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in await self._all(f"PRAGMA table_info({table})")}
            for col, ddl in cols.items():
                if col not in have:
                    await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        await self.conn.commit()

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def _exec(self, sql: str, args=()) -> aiosqlite.Cursor:
        async with self._lock:
            cur = await self.conn.execute(sql, args)
            await self.conn.commit()
            return cur

    async def _all(self, sql: str, args=()):
        cur = await self.conn.execute(sql, args)
        return await cur.fetchall()

    async def _one(self, sql: str, args=()):
        cur = await self.conn.execute(sql, args)
        return await cur.fetchone()

    # ---- kv ----
    async def get_kv(self, k: str) -> str | None:
        row = await self._one("SELECT v FROM kv WHERE k=?", (k,))
        return row["v"] if row else None

    async def set_kv(self, k: str, v: str):
        await self._exec("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    # ---- 入账交易 ----
    async def claim_tx(self, txid: str, kind: str, sender: str, amount: int, wallet: str | None = None) -> bool:
        """抢占处理权：首次出现返回 True，已处理过返回 False。"""
        cur = await self._exec(
            "INSERT OR IGNORE INTO processed_tx(txid,kind,sender,amount,status,created_at,wallet) "
            "VALUES(?,?,?,?, 'processing', ?, ?)",
            (txid, kind, sender, amount, now(), wallet),
        )
        return cur.rowcount == 1

    async def finish_tx(self, txid: str, status: str, detail: str = ""):
        await self._exec("UPDATE processed_tx SET status=?, detail=? WHERE txid=?", (status, detail, txid))

    # ---- 能量委托 ----
    async def add_delegation(self, receiver: str, sun: int, energy: int, expires_at: int, txid: str,
                             owner: str | None = None, resource: str = "ENERGY"):
        """energy 字段：能量委托为能量数，带宽委托为带宽数（见 resource）。"""
        await self._exec(
            "INSERT INTO delegations(receiver,sun,energy,expires_at,status,txid,owner,resource) "
            "VALUES(?,?,?,?,'active',?,?,?)",
            (receiver, sun, energy, expires_at, txid, owner, resource),
        )

    async def due_delegations(self):
        """到期待回收的委托；失败后按 attempts² 分钟退避重试（1, 4, 9 ... 分钟），网络短暂故障不会过早放弃。"""
        return await self._all(
            "SELECT * FROM delegations WHERE status='active' AND expires_at + attempts*attempts*60 <= ?", (now(),))

    async def delegation_attempt(self, did: int, status: str, frm: tuple = ("active", "failed")) -> bool:
        """仅当当前状态在 frm 中时更新，避免并发回收把已完成的记录改回 active。"""
        marks = ",".join("?" * len(frm))
        cur = await self._exec(
            f"UPDATE delegations SET status=?, attempts=attempts+1 WHERE id=? AND status IN ({marks})",
            (status, did, *frm),
        )
        return cur.rowcount == 1

    # ---- 订单 ----
    async def create_order(self, user_id: int, kind: str, plan: dict, target: str, base_sun: int, ttl: int = 1800,
                           currency: str = "TRX", value_trx: int | None = None):
        """在整数金额后附加 0.001~0.999 TRX 的随机尾数，用于识别付款。
        查重与插入在同一把锁内完成；待支付及宽限期内的过期订单金额都不会被复用。"""
        t = now()
        async with self._lock:
            for _ in range(50):
                amount = base_sun + random.randint(1, 999) * 1000
                cur = await self.conn.execute(
                    "SELECT 1 FROM orders WHERE amount_sun=? AND currency=? AND (status='pending' OR "
                    "(status='expired' AND created_at>=?))", (amount, currency, t - ttl - ORDER_GRACE),
                )
                if await cur.fetchone():
                    continue
                cur = await self.conn.execute(
                    "INSERT INTO orders(user_id,kind,plan,target,amount_sun,status,created_at,currency,value_trx) "
                    "VALUES(?,?,?,?,?,'pending',?,?,?)",
                    (user_id, kind, json.dumps(plan), target, amount, t, currency,
                     value_trx if value_trx is not None else (amount if currency == "TRX" else None)),
                )
                await self.conn.commit()
                oid = cur.lastrowid
                break
            else:
                raise ValueError("当前待支付订单过多，请稍后再试")
        return await self.get_order(oid)

    async def get_order(self, oid: int):
        return await self._one("SELECT * FROM orders WHERE id=?", (oid,))

    async def match_order(self, amount_sun: int, ttl: int = 1800, currency: str = "TRX"):
        """匹配待支付订单；若无，则匹配刚过期（宽限期内）的订单——付款可能在过期前发出、过期后才确认。"""
        return await self._one(
            "SELECT * FROM orders WHERE amount_sun=? AND currency=? AND (status='pending' OR "
            "(status='expired' AND created_at>=?)) ORDER BY status='pending' DESC, id DESC LIMIT 1",
            (amount_sun, currency, now() - ttl - ORDER_GRACE),
        )

    async def claim_order(self, oid: int, txid: str) -> bool:
        """原子地把订单置为已付款（pending/expired → paid）。"""
        cur = await self._exec(
            "UPDATE orders SET status='paid', txid=? WHERE id=? AND status IN ('pending','expired')", (txid, oid)
        )
        return cur.rowcount == 1

    async def recent_order_amount(self, amount_sun: int, currency: str = "TRX") -> bool:
        """24 小时内是否出现过相同金额的链上支付订单（用于识别过期/取消订单的迟到付款）。"""
        row = await self._one(
            "SELECT 1 FROM orders WHERE amount_sun=? AND currency=? AND txid IS NULL AND created_at>=? LIMIT 1",
            (amount_sun, currency, now() - ORDER_SUSPECT_WINDOW),
        )
        return row is not None

    async def set_order_status(self, oid: int, status: str, txid: str | None = None):
        if txid:
            await self._exec("UPDATE orders SET status=?, txid=? WHERE id=?", (status, txid, oid))
        else:
            await self._exec("UPDATE orders SET status=? WHERE id=?", (status, oid))

    async def expire_orders(self, ttl: int):
        await self._exec("UPDATE orders SET status='expired' WHERE status='pending' AND created_at<?", (now() - ttl,))

    # ---- 托管 ----
    async def add_hosting(self, address: str, user_id: int, count: int):
        await self._exec(
            "INSERT INTO hosting(address,user_id,remaining,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(address) DO UPDATE SET remaining=remaining+excluded.remaining, "
            "user_id=excluded.user_id, updated_at=excluded.updated_at",
            (address, user_id, count, now()),
        )

    async def active_hostings(self):
        return await self._all("SELECT * FROM hosting WHERE remaining>0 OR delegated_sun>0")

    async def user_hostings(self, user_id: int):
        return await self._all("SELECT * FROM hosting WHERE user_id=? ORDER BY updated_at DESC", (user_id,))

    async def get_hosting_row(self, address: str):
        return await self._one("SELECT * FROM hosting WHERE address=?", (address,))

    async def use_hosting(self, address: str) -> int:
        """原子地扣 1 笔并清空委托记录，返回扣后剩余笔数（不会覆盖同时发生的续购）。"""
        async with self._lock:
            cur = await self.conn.execute(
                "UPDATE hosting SET remaining=MAX(remaining-1,0), delegated_sun=0, baseline=0, updated_at=? "
                "WHERE address=? RETURNING remaining", (now(), address),
            )
            row = await cur.fetchone()
            await self.conn.commit()
        return row["remaining"] if row else 0

    async def update_hosting(self, address: str, **fields):
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        await self._exec(f"UPDATE hosting SET {cols} WHERE address=?", (*fields.values(), address))

    # ======================= 用户 =======================
    async def touch_user(self, user_id: int, username: str | None, inviter_id: int | None = None) -> bool:
        """记录用户，返回是否新用户。邀请人只在首次进入时绑定。"""
        t = now()
        if inviter_id == user_id or (inviter_id and not await self.get_user(inviter_id)):
            inviter_id = None
        cur = await self._exec(
            "INSERT OR IGNORE INTO users(user_id,username,first_seen,last_seen,inviter_id) VALUES(?,?,?,?,?)",
            (user_id, username, t, t, inviter_id),
        )
        if cur.rowcount == 1:
            return True
        await self._exec("UPDATE users SET username=?, last_seen=? WHERE user_id=?", (username, t, user_id))
        return False

    async def ensure_user(self, user_id: int):
        t = now()
        await self._exec(
            "INSERT OR IGNORE INTO users(user_id,first_seen,last_seen) VALUES(?,?,?)", (user_id, t, t)
        )

    async def get_user(self, user_id: int):
        return await self._one("SELECT * FROM users WHERE user_id=?", (user_id,))

    async def invite_stats(self, user_id: int) -> dict:
        invited = (await self._one("SELECT COUNT(*) c FROM users WHERE inviter_id=?", (user_id,)))["c"]
        earned = (await self._one(
            "SELECT COALESCE(SUM(delta),0) s FROM ledger WHERE user_id=? AND reason='commission'", (user_id,)
        ))["s"]
        return {"invited": invited, "earned": earned}

    # ======================= 余额 =======================
    async def change_balance(self, user_id: int, delta: int, reason: str, ref: str = "") -> int:
        """原子增减余额并记流水，余额不足时抛 ValueError。返回变动后余额。"""
        async with self._lock:  # 余额与流水在同一事务内提交
            cur = await self.conn.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=? AND balance+?>=0 RETURNING balance",
                (delta, user_id, delta),
            )
            row = await cur.fetchone()
            if row is not None:
                await self.conn.execute(
                    "INSERT INTO ledger(user_id,delta,balance_after,reason,ref,created_at) VALUES(?,?,?,?,?,?)",
                    (user_id, delta, row["balance"], reason, ref, now()),
                )
                await self.conn.commit()
        if row is None:  # 未修改任何行，无需回滚
            raise ValueError("余额不足" if await self.get_user(user_id) else "用户不存在")
        return row["balance"]

    async def list_ledger(self, user_id: int, limit: int = 50):
        return await self._all("SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))

    async def insert_paid_order(self, user_id: int, kind: str, plan: dict, target: str, amount_sun: int,
                                txid: str = "balance"):
        cur = await self._exec(
            "INSERT INTO orders(user_id,kind,plan,target,amount_sun,status,created_at,txid,value_trx) "
            "VALUES(?,?,?,?,?,'paid',?,?,?)",
            (user_id, kind, json.dumps(plan), target, amount_sun, now(), txid, amount_sun),
        )
        return await self.get_order(cur.lastrowid)

    # ======================= 操作日志 =======================
    async def add_audit(self, actor: str, action: str, detail: str, ok: bool):
        await self._exec(
            "INSERT INTO audit(actor,action,detail,ok,created_at) VALUES(?,?,?,?,?)",
            (actor, action, detail, int(ok), now()),
        )

    async def list_audit(self, limit: int, offset: int):
        rows = await self._all("SELECT * FROM audit ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        total = (await self._one("SELECT COUNT(*) c FROM audit"))["c"]
        return rows, total

    async def list_users(self, limit: int, offset: int, q: str = ""):
        w, args = "", ()
        if q:
            w = "WHERE CAST(u.user_id AS TEXT)=? OR u.username LIKE ?"
            args = (q.strip(), f"%{q.strip().lstrip('@')}%")
        rows = await self._all(
            f"SELECT u.*, (SELECT COUNT(*) FROM users x WHERE x.inviter_id=u.user_id) invited "
            f"FROM users u {w} ORDER BY u.last_seen DESC LIMIT ? OFFSET ?", (*args, limit, offset)
        )
        total = (await self._one(f"SELECT COUNT(*) c FROM users u {w}", args))["c"]
        return rows, total

    async def all_user_ids(self) -> list[int]:
        return [r["user_id"] for r in await self._all("SELECT user_id FROM users")]

    # ======================= 后台查询 =======================
    async def list_txs(self, status: str | None, kind: str | None, limit: int, offset: int):
        where, args = [], []
        if status:
            where.append("status=?"); args.append(status)
        if kind:
            where.append("kind=?"); args.append(kind)
        w = ("WHERE " + " AND ".join(where)) if where else ""
        rows = await self._all(
            f"SELECT * FROM processed_tx {w} ORDER BY created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset)
        )
        total = (await self._one(f"SELECT COUNT(*) c FROM processed_tx {w}", args))["c"]
        return rows, total

    async def get_tx(self, txid: str):
        return await self._one("SELECT * FROM processed_tx WHERE txid=?", (txid,))

    async def list_delegations(self, status: str | None, limit: int = 200):
        if status:
            return await self._all(
                "SELECT * FROM delegations WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit)
            )
        return await self._all("SELECT * FROM delegations ORDER BY id DESC LIMIT ?", (limit,))

    async def get_delegation(self, did: int):
        return await self._one("SELECT * FROM delegations WHERE id=?", (did,))

    async def list_orders(self, kind: str | None, status: str | None, limit: int = 200):
        where, args = [], []
        if kind:
            where.append("kind=?"); args.append(kind)
        if status:
            where.append("status=?"); args.append(status)
        w = ("WHERE " + " AND ".join(where)) if where else ""
        return await self._all(f"SELECT * FROM orders {w} ORDER BY id DESC LIMIT ?", (*args, limit))

    async def list_all_hostings(self):
        return await self._all("SELECT * FROM hosting ORDER BY remaining DESC, updated_at DESC")

    async def get_hosting(self, address: str):
        return await self._one("SELECT * FROM hosting WHERE address=?", (address,))

    async def stats(self, since: int) -> dict:
        income = {
            r["kind"]: {"amount": r["s"], "count": r["c"]}
            for r in await self._all(
                "SELECT kind, SUM(amount) s, COUNT(*) c FROM processed_tx "
                "WHERE status='done' AND created_at>=? GROUP BY kind", (since,)
            )
        }
        one = lambda sql, a=(): self._one(sql, a)
        return {
            "income": income,
            "failed": (await one("SELECT COUNT(*) c FROM processed_tx WHERE status='failed'"))["c"],
            "deleg": await one("SELECT COUNT(*) c, COALESCE(SUM(energy),0) e FROM delegations WHERE status='active'"),
            "hosting": await one(
                "SELECT COUNT(*) c, COALESCE(SUM(remaining),0) r FROM hosting WHERE remaining>0 OR delegated_sun>0"
            ),
            "premium_todo": (await one("SELECT COUNT(*) c FROM orders WHERE kind='premium' AND status='paid'"))["c"],
            "balance_total": (await one("SELECT COALESCE(SUM(balance),0) s FROM users"))["s"],
            "withdraw_todo": (await one("SELECT COUNT(*) c, COALESCE(SUM(amount-fee),0) s FROM withdrawals WHERE status='pending'")),
            "users": (await one("SELECT COUNT(*) c FROM users"))["c"],
            "users_new": (await one("SELECT COUNT(*) c FROM users WHERE first_seen>=?", (since,)))["c"],
            "orders_today": (await one(
                "SELECT COUNT(*) c FROM orders WHERE status IN ('paid','done') AND created_at>=?", (since,)
            ))["c"],
        }

    # ======================= 退款 / 报表 / 用户订单 =======================
    async def lock_for_refund(self, txid: str) -> str | None:
        """原子地把失败/未识别入账置为 refunding，返回原状态；不可退款则返回 None。"""
        row = await self.get_tx(txid)
        if not row or row["status"] not in ("failed", "ignored"):
            return None
        cur = await self._exec(
            "UPDATE processed_tx SET status='refunding' WHERE txid=? AND status=?", (txid, row["status"])
        )
        return row["status"] if cur.rowcount == 1 else None

    async def daily_income(self, since: int):
        return await self._all(
            "SELECT date(created_at,'unixepoch','localtime') d, kind, SUM(amount) s, COUNT(*) c "
            "FROM processed_tx WHERE status='done' AND created_at>=? GROUP BY d, kind ORDER BY d",
            (since,),
        )

    async def user_orders(self, user_id: int, limit: int = 10):
        return await self._all(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
        )

    async def nav_badges(self) -> dict:
        row = await self._one(
            "SELECT (SELECT COUNT(*) FROM orders WHERE kind='premium' AND status='paid') premium, "
            "(SELECT COUNT(*) FROM processed_tx WHERE status='failed') failed, "
            "(SELECT COUNT(*) FROM withdrawals WHERE status='pending') withdraw"
        )
        return {"premium": row["premium"], "failed": row["failed"], "withdraw": row["withdraw"]}

    # ======================= 提现 =======================
    async def create_withdrawal(self, user_id: int, amount: int, fee: int, address: str):
        t = now()
        cur = await self._exec(
            "INSERT INTO withdrawals(user_id,amount,fee,address,status,created_at,updated_at) "
            "VALUES(?,?,?,?,'pending',?,?)", (user_id, amount, fee, address, t, t),
        )
        return await self.get_withdrawal(cur.lastrowid)

    async def request_withdrawal(self, user_id: int, amount: int, fee: int, address: str):
        """原子地：检查无待审核提现 → 扣余额并记流水 → 创建提现单。"""
        t = now()
        async with self._lock:
            cur = await self.conn.execute(
                "SELECT 1 FROM withdrawals WHERE user_id=? AND status IN ('pending','processing')", (user_id,))
            if await cur.fetchone():
                raise ValueError("你已有一笔提现在处理中，请等待完成")
            cur = await self.conn.execute(
                "UPDATE users SET balance=balance-? WHERE user_id=? AND balance>=? RETURNING balance",
                (amount, user_id, amount),
            )
            row = await cur.fetchone()
            if row is None:
                raise ValueError("余额不足")
            await self.conn.execute(
                "INSERT INTO ledger(user_id,delta,balance_after,reason,ref,created_at) VALUES(?,?,?,?,?,?)",
                (user_id, -amount, row["balance"], "withdraw", f"提现至 {address}", t),
            )
            cur = await self.conn.execute(
                "INSERT INTO withdrawals(user_id,amount,fee,address,status,created_at,updated_at) "
                "VALUES(?,?,?,?,'pending',?,?)", (user_id, amount, fee, address, t, t),
            )
            await self.conn.commit()
            wid = cur.lastrowid
        return await self.get_withdrawal(wid)

    async def get_withdrawal(self, wid: int):
        return await self._one("SELECT * FROM withdrawals WHERE id=?", (wid,))

    async def transition_withdrawal(self, wid: int, frm: str, to: str, **fields) -> bool:
        """原子状态迁移，仅当当前状态为 frm 时成功。"""
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        cur = await self._exec(
            f"UPDATE withdrawals SET status=?, {cols} WHERE id=? AND status=?",
            (to, *fields.values(), wid, frm),
        )
        return cur.rowcount == 1

    async def list_withdrawals(self, status: str | None, limit: int = 200, user_id: int | None = None):
        where, args = [], []
        if status:
            where.append("status=?"); args.append(status)
        if user_id:
            where.append("user_id=?"); args.append(user_id)
        w = ("WHERE " + " AND ".join(where)) if where else ""
        return await self._all(f"SELECT * FROM withdrawals {w} ORDER BY id DESC LIMIT ?", (*args, limit))

    # ======================= 限制 / 恢复 / 备份 =======================
    async def count_pending_orders(self, user_id: int) -> int:
        return (await self._one(
            "SELECT COUNT(*) c FROM orders WHERE user_id=? AND status='pending'", (user_id,)
        ))["c"]

    async def recover_interrupted(self) -> dict:
        """启动时调用：上次进程中断时停留在中间状态的记录转为需人工核查。"""
        res = {}
        cur = await self._exec(
            "UPDATE processed_tx SET status='failed', detail=COALESCE(detail,'') || ' | 进程中断，请核查链上是否已处理' "
            "WHERE status='processing'"
        )
        res["processing"] = cur.rowcount
        cur = await self._exec(
            "UPDATE processed_tx SET status='failed', detail=COALESCE(detail,'') || ' | 退款过程中断，请先核查链上是否已退款' "
            "WHERE status='refunding'"
        )
        res["refunding"] = cur.rowcount
        cur = await self._exec(
            "UPDATE withdrawals SET status='pending', note=COALESCE(note,'') || ' 打款过程中断，请先核查链上是否已转出' "
            "WHERE status='processing'"
        )
        res["withdrawals"] = cur.rowcount
        return res

    async def backup_to(self, path: str):
        import aiosqlite as _a
        async with _a.connect(path) as target, self._lock:
            await self.conn.backup(target)

    async def export_rows(self, sql: str, args=()):
        return await self._all(sql, args)

    # ======================= 服务钱包 =======================
    async def list_wallets(self):
        return await self._all("SELECT * FROM wallets ORDER BY status='active' DESC, created_at DESC")

    async def get_wallet(self, address: str):
        return await self._one("SELECT * FROM wallets WHERE address=?", (address,))

    async def add_wallet(self, address: str, enc_key: str, label: str, status: str = "retired"):
        t = now()
        await self._exec(
            "INSERT INTO wallets(address,enc_key,label,status,created_at,retired_at) VALUES(?,?,?,?,?,?)",
            (address, enc_key, label, status, t, None if status == "active" else t),
        )

    async def set_active_wallet(self, address: str):
        """原子切换：当前钱包 → retired，目标钱包 → active。"""
        t = now()
        async with self._lock:
            await self.conn.execute(
                "UPDATE wallets SET status='retired', retired_at=? WHERE status='active' AND address<>?", (t, address))
            await self.conn.execute(
                "UPDATE wallets SET status='active', retired_at=NULL WHERE address=?", (address,))
            await self.conn.commit()

    async def fill_legacy_owner(self, address: str):
        """升级前创建的委托/托管/入账没有记录钱包，归属于升级时的当前钱包。"""
        for sql in ("UPDATE delegations SET owner=? WHERE owner IS NULL",
                    "UPDATE hosting SET owner=? WHERE owner IS NULL AND delegated_sun>0",
                    "UPDATE processed_tx SET wallet=? WHERE wallet IS NULL"):
            await self._exec(sql, (address,))

    async def wallet_obligations(self, address: str) -> dict:
        """该钱包仍未收回的委托（停用后需要用它的私钥回收）。"""
        d = await self._one(
            "SELECT COUNT(*) c, COALESCE(SUM(sun),0) s FROM delegations WHERE owner=? AND status IN ('active','failed')",
            (address,))
        h = await self._one(
            "SELECT COUNT(*) c, COALESCE(SUM(delegated_sun),0) s FROM hosting WHERE owner=? AND delegated_sun>0",
            (address,))
        return {"delegations": d["c"], "deleg_sun": d["s"], "hosting": h["c"], "hosting_sun": h["s"]}

    async def hostings_by_owner(self, owner: str):
        return await self._all("SELECT * FROM hosting WHERE owner=? AND delegated_sun>0", (owner,))

    async def refund_order_to_balance(self, oid: int) -> dict | None:
        """原子地：已付款的会员订单 → refunded，并把金额退回用户余额。返回订单行，不可退时返回 None。"""
        t = now()
        async with self._lock:
            cur = await self.conn.execute(
                "UPDATE orders SET status='refunded' WHERE id=? AND kind='premium' AND status='paid' RETURNING *", (oid,))
            o = await cur.fetchone()
            if o is None:
                return None
            await self.conn.execute("INSERT OR IGNORE INTO users(user_id,first_seen,last_seen) VALUES(?,?,?)",
                                    (o["user_id"], t, t))
            cur = await self.conn.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=? RETURNING balance", (o["amount_sun"], o["user_id"]))
            bal = (await cur.fetchone())["balance"]
            await self.conn.execute(
                "INSERT INTO ledger(user_id,delta,balance_after,reason,ref,created_at) VALUES(?,?,?,?,?,?)",
                (o["user_id"], o["amount_sun"], bal, "refund", f"订单#{oid} 退款", t))
            await self.conn.commit()
        return {**dict(o), "balance": bal}

    async def commission_for_order(self, oid: int):
        return await self._one("SELECT * FROM ledger WHERE reason='commission' AND ref LIKE ? LIMIT 1", (f"订单#{oid} %",))

    async def set_tx_biz(self, txid: str, biz: str, fee: int = 0):
        """记录入账对应的业务类型（energy/swap/order）与平台收入（闪兑手续费等），用于利润报表。"""
        await self._exec("UPDATE processed_tx SET biz=?, fee=? WHERE txid=?", (biz, fee, txid))

    # ======================= 管理员 =======================
    async def list_admins(self):
        return await self._all("SELECT * FROM admins ORDER BY created_at")

    async def get_admin(self, username: str):
        return await self._one("SELECT * FROM admins WHERE username=?", (username,))

    async def add_admin(self, username: str, pw_hash: str, role: str):
        await self._exec("INSERT INTO admins(username,pw_hash,role,created_at) VALUES(?,?,?,?)",
                         (username, pw_hash, role, now()))

    async def update_admin(self, username: str, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        await self._exec(f"UPDATE admins SET {cols} WHERE username=?", (*fields.values(), username))

    # ======================= 提现风控 =======================
    async def withdrawn_since(self, user_id: int, since: int) -> int:
        row = await self._one(
            "SELECT COALESCE(SUM(amount),0) s FROM withdrawals WHERE user_id=? AND created_at>=? "
            "AND status IN ('pending','processing','done')", (user_id, since))
        return row["s"]

    async def add_withdraw_approval(self, wid: int, actor: str) -> bool:
        """记录初审人（仅待审核状态有效）。"""
        cur = await self._exec(
            "UPDATE withdrawals SET approvals=?, updated_at=? WHERE id=? AND status='pending' AND approvals IS NULL",
            (actor, now(), wid))
        return cur.rowcount == 1

    # ======================= 消费 / 折扣 =======================
    async def user_spend(self, user_id: int) -> int:
        """累计有效消费（TRX 价值，不含充值与已退款订单）。"""
        row = await self._one(
            "SELECT COALESCE(SUM(COALESCE(value_trx, amount_sun)),0) s FROM orders "
            "WHERE user_id=? AND kind<>'topup' AND status IN ('paid','done')", (user_id,))
        return row["s"]

    # ======================= 托管自动续费 =======================
    async def set_auto_renew(self, address: str, user_id: int, on: bool, count: int | None) -> bool:
        cur = await self._exec(
            "UPDATE hosting SET auto_renew=?, renew_count=? WHERE address=? AND user_id=?",
            (int(on), count, address, user_id))
        return cur.rowcount == 1

    # ======================= 红包码 =======================
    async def create_coupon(self, code: str, amount: int, max_uses: int, expires_at: int | None, note: str, by: str):
        await self._exec(
            "INSERT INTO coupons(code,amount,max_uses,expires_at,note,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
            (code, amount, max_uses, expires_at, note, by, now()))

    async def list_coupons(self):
        return await self._all("SELECT * FROM coupons ORDER BY created_at DESC")

    async def set_coupon_active(self, code: str, active: bool) -> bool:
        cur = await self._exec("UPDATE coupons SET active=? WHERE code=?", (int(active), code))
        return cur.rowcount == 1

    async def redeem_coupon(self, code: str, user_id: int) -> tuple[int, int]:
        """原子领取：校验有效期/次数/每人一次 → 计入余额。返回 (金额, 领取后余额)。"""
        t = now()
        async with self._lock:
            cur = await self.conn.execute("SELECT * FROM coupons WHERE code=?", (code,))
            c = await cur.fetchone()
            if not c or not c["active"]:
                raise ValueError("红包码无效")
            if c["expires_at"] and c["expires_at"] < t:
                raise ValueError("红包码已过期")
            if c["used"] >= c["max_uses"]:
                raise ValueError("红包已被领完")
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO coupon_uses(code,user_id,created_at) VALUES(?,?,?)", (code, user_id, t))
            if cur.rowcount != 1:
                raise ValueError("你已领取过该红包")
            await self.conn.execute("UPDATE coupons SET used=used+1 WHERE code=?", (code,))
            await self.conn.execute("INSERT OR IGNORE INTO users(user_id,first_seen,last_seen) VALUES(?,?,?)",
                                    (user_id, t, t))
            cur = await self.conn.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=? RETURNING balance", (c["amount"], user_id))
            bal = (await cur.fetchone())["balance"]
            await self.conn.execute(
                "INSERT INTO ledger(user_id,delta,balance_after,reason,ref,created_at) VALUES(?,?,?,?,?,?)",
                (user_id, c["amount"], bal, "coupon", f"红包码 {code}", t))
            await self.conn.commit()
        return c["amount"], bal

    # ======================= TRX 预支 =======================
    async def open_advance(self, address: str):
        return await self._one("SELECT * FROM advances WHERE address=? AND status='open' LIMIT 1", (address,))

    async def user_open_advance(self, user_id: int):
        return await self._one("SELECT * FROM advances WHERE user_id=? AND status='open' LIMIT 1", (user_id,))

    async def count_open_advances(self) -> tuple[int, int]:
        row = await self._one("SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM advances WHERE status='open'")
        return row["c"], row["s"]

    async def create_advance(self, address: str, user_id: int, principal: int, amount: int):
        """查重与插入在锁内完成：同一地址/用户同时只能有一笔未还预支。"""
        t = now()
        async with self._lock:
            cur = await self.conn.execute(
                "SELECT 1 FROM advances WHERE status='open' AND (address=? OR user_id=?)", (address, user_id))
            if await cur.fetchone():
                raise ValueError("该地址或账号已有未还清的预支")
            cur = await self.conn.execute(
                "INSERT INTO advances(address,user_id,amount,principal,status,created_at,updated_at) "
                "VALUES(?,?,?,?,'open',?,?)", (address, user_id, amount, principal, t, t))
            await self.conn.commit()
            return cur.lastrowid

    async def update_advance(self, aid: int, **fields):
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        await self._exec(f"UPDATE advances SET {cols} WHERE id=?", (*fields.values(), aid))

    async def get_advance(self, aid: int):
        return await self._one("SELECT * FROM advances WHERE id=?", (aid,))

    async def list_advances(self, status: str | None = None, limit: int = 200):
        if status:
            return await self._all("SELECT * FROM advances WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        return await self._all("SELECT * FROM advances ORDER BY id DESC LIMIT ?", (limit,))

    # ======================= 利润报表 =======================
    async def report(self, since: int) -> list[dict]:
        """按天汇总收入与成本。TRX 与 USDT 分开统计（闪兑 USDT→TRX 的手续费以 USDT 计）。"""
        day = "date(created_at,'unixepoch','localtime')"
        q = {
            "energy": f"SELECT {day} d, SUM(fee) v FROM processed_tx WHERE status='done' AND biz='energy' AND created_at>=? GROUP BY d",
            "swap_trx": f"SELECT {day} d, SUM(fee) v FROM processed_tx WHERE status='done' AND biz='swap' AND kind='TRX' AND created_at>=? GROUP BY d",
            "swap_usdt": f"SELECT {day} d, SUM(fee) v FROM processed_tx WHERE status='done' AND biz='swap' AND kind='USDT' AND created_at>=? GROUP BY d",
            "orders": f"SELECT {day} d, SUM(COALESCE(value_trx, amount_sun)) v FROM orders WHERE kind<>'topup' AND status IN ('paid','done') AND created_at>=? GROUP BY d",
            "wd_fee": f"SELECT {day} d, SUM(fee) v FROM withdrawals WHERE status='done' AND created_at>=? GROUP BY d",
            "commission": f"SELECT {day} d, SUM(delta) v FROM ledger WHERE reason='commission' AND created_at>=? GROUP BY d",
            "coupon": f"SELECT {day} d, SUM(delta) v FROM ledger WHERE reason='coupon' AND created_at>=? GROUP BY d",
            "advance_loss": "SELECT date(updated_at,'unixepoch','localtime') d, SUM(amount) v FROM advances WHERE status='written_off' AND updated_at>=? GROUP BY d",
        }
        days: dict[str, dict] = {}
        for key, sql in q.items():
            for r in await self._all(sql, (since,)):
                days.setdefault(r["d"], {})[key] = r["v"] or 0
        out = []
        for d in sorted(days, reverse=True):
            v = {k: days[d].get(k, 0) for k in q}
            v["d"] = d
            v["income_trx"] = v["energy"] + v["swap_trx"] + v["orders"] + v["wd_fee"]
            v["cost_trx"] = v["commission"] + v["coupon"] + v["advance_loss"]
            v["profit_trx"] = v["income_trx"] - v["cost_trx"]
            out.append(v)
        return out

    async def update_order_value(self, oid: int, value_trx: int):
        await self._exec("UPDATE orders SET value_trx=? WHERE id=?", (value_trx, oid))

    async def set_lang(self, user_id: int, lang: str):
        await self._exec("UPDATE users SET lang=? WHERE user_id=?", (lang, user_id))
