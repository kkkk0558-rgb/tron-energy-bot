"""可在后台在线修改的运行时配置（价格、套餐、告警阈值），持久化到 kv 表，修改即时生效。"""
import json
from dataclasses import asdict

from .config import BandwidthPlan, Config, EnergyPlan, PackagePlan, PremiumPlan, VipTier
from .db import DB


class RuntimeSettings:
    def __init__(self, cfg: Config, db: DB):
        self.db = db
        self.energy_plans: list[EnergyPlan] = list(cfg.energy_plans)
        self.package_plans: list[PackagePlan] = list(cfg.package_plans)
        self.premium_plans: list[PremiumPlan] = list(cfg.premium_plans)
        self.swap_fee_pct: float = cfg.swap_fee_pct
        self.swap_min_usdt: float = cfg.swap_min_usdt
        self.swap_min_trx: float = cfg.swap_min_trx
        self.alert_min_trx: float = cfg.alert_min_trx
        self.alert_min_energy: int = cfg.alert_min_energy
        self.ref_pct: float = cfg.ref_pct
        self.topup_min: float = cfg.topup_min
        self.withdraw_min: float = cfg.withdraw_min
        self.withdraw_fee: float = cfg.withdraw_fee
        self.auto_refund: bool = True          # 直接付款处理失败时自动原路退款
        self.hot_max_trx: float = 0            # 热钱包 TRX 上限，0=不自动归集
        self.hot_max_usdt: float = 0
        # 提现风控（0 = 不限制）
        self.withdraw_max_single: float = 0
        self.withdraw_daily_user: float = 0
        self.withdraw_new_user_hours: float = 0
        self.withdraw_dual_threshold: float = 0   # ≥ 此金额需两位管理员审批
        # 折扣：首单优惠 + 按累计消费的会员等级（取两者较大者），作用于余额/链上下单的套餐、会员、能量
        self.first_order_pct: float = 0
        self.vip_tiers: list[VipTier] = []
        # 带宽租赁（仅余额购买，可指定地址）
        self.bandwidth_plans: list[BandwidthPlan] = [BandwidthPlan(1, 1000, 24), BandwidthPlan(3, 5000, 24)]
        # USDT 支付套餐/充值
        self.usdt_pay: bool = True
        # TRX 预支（0 = 关闭）
        self.advance_trx: float = 0
        self.advance_fee: float = 1
        self.advance_min_usdt: float = 10
        self.advance_max_open: int = 20

    async def load(self):
        raw = await self.db.get_kv("settings")
        if raw:
            self._apply(json.loads(raw))

    def to_dict(self) -> dict:
        return {
            "energy_plans": [asdict(p) for p in self.energy_plans],
            "package_plans": [asdict(p) for p in self.package_plans],
            "premium_plans": [asdict(p) for p in self.premium_plans],
            "swap_fee_pct": self.swap_fee_pct,
            "swap_min_usdt": self.swap_min_usdt,
            "swap_min_trx": self.swap_min_trx,
            "alert_min_trx": self.alert_min_trx,
            "alert_min_energy": self.alert_min_energy,
            "ref_pct": self.ref_pct,
            "topup_min": self.topup_min,
            "withdraw_min": self.withdraw_min,
            "withdraw_fee": self.withdraw_fee,
            "auto_refund": self.auto_refund,
            "hot_max_trx": self.hot_max_trx,
            "hot_max_usdt": self.hot_max_usdt,
            "withdraw_max_single": self.withdraw_max_single,
            "withdraw_daily_user": self.withdraw_daily_user,
            "withdraw_new_user_hours": self.withdraw_new_user_hours,
            "withdraw_dual_threshold": self.withdraw_dual_threshold,
            "first_order_pct": self.first_order_pct,
            "vip_tiers": [asdict(t) for t in self.vip_tiers],
            "bandwidth_plans": [asdict(p) for p in self.bandwidth_plans],
            "usdt_pay": self.usdt_pay,
            "advance_trx": self.advance_trx,
            "advance_fee": self.advance_fee,
            "advance_min_usdt": self.advance_min_usdt,
            "advance_max_open": self.advance_max_open,
        }

    def _apply(self, d: dict):
        if "energy_plans" in d:
            self.energy_plans = [EnergyPlan(**p) for p in d["energy_plans"]]
        if "package_plans" in d:
            self.package_plans = [PackagePlan(**p) for p in d["package_plans"]]
        if "premium_plans" in d:
            self.premium_plans = [PremiumPlan(**p) for p in d["premium_plans"]]
        for k in ("swap_fee_pct", "swap_min_usdt", "swap_min_trx", "alert_min_trx", "ref_pct", "topup_min",
                  "withdraw_min", "withdraw_fee", "hot_max_trx", "hot_max_usdt", "withdraw_max_single",
                  "withdraw_daily_user", "withdraw_new_user_hours", "withdraw_dual_threshold",
                  "first_order_pct", "advance_trx", "advance_fee", "advance_min_usdt"):
            if k in d:
                setattr(self, k, float(d[k]))
        if "auto_refund" in d:
            self.auto_refund = bool(d["auto_refund"])
        if "usdt_pay" in d:
            self.usdt_pay = bool(d["usdt_pay"])
        if "advance_max_open" in d:
            self.advance_max_open = int(d["advance_max_open"])
        if "vip_tiers" in d:
            self.vip_tiers = sorted((VipTier(**t) for t in d["vip_tiers"]), key=lambda t: t.spend)
        if "bandwidth_plans" in d:
            self.bandwidth_plans = [BandwidthPlan(**p) for p in d["bandwidth_plans"]]
        if "alert_min_energy" in d:
            self.alert_min_energy = int(d["alert_min_energy"])

    async def update(self, d: dict):
        validate(d)
        self._apply(d)
        await self.db.set_kv("settings", json.dumps(self.to_dict()))


def parse_lines(text: str, fields: tuple[str, ...], label: str, allow_empty: bool = False) -> list[dict]:
    """每行一个套餐，空格分隔的正整数，例如能量套餐 “3 65000 1”。"""
    out = []
    for n, line in enumerate(text.strip().splitlines(), 1):
        parts = line.replace(",", " ").split()
        if not parts:
            continue
        if len(parts) != len(fields) or not all(p.isdigit() and int(p) > 0 for p in parts):
            raise ValueError(f"{label}第 {n} 行格式错误：应为 {len(fields)} 个正整数（{' '.join(fields)}）")
        out.append(dict(zip(fields, map(int, parts))))
    if not out and not allow_empty:
        raise ValueError(f"{label}至少需要一个")
    return out


def validate(d: dict):
    if "energy_plans" in d:
        amounts = [p["trx"] for p in d["energy_plans"]]
        if len(set(amounts)) != len(amounts):
            raise ValueError("能量套餐的支付金额不能重复（系统靠金额识别套餐）")
    if "swap_fee_pct" in d and not 0 <= float(d["swap_fee_pct"]) < 50:
        raise ValueError("闪兑手续费应在 0~50% 之间")
    if "first_order_pct" in d and not 0 <= float(d["first_order_pct"]) <= 50:
        raise ValueError("首单折扣应在 0~50% 之间")
    for t in d.get("vip_tiers", []):
        if not 0 < t["pct"] <= 50:
            raise ValueError("会员折扣应在 1~50% 之间")
    if "ref_pct" in d and not 0 <= float(d["ref_pct"]) <= 50:
        raise ValueError("返佣比例应在 0~50% 之间")
    if "topup_min" in d and float(d["topup_min"]) < 1:
        raise ValueError("最低充值至少 1 TRX")
    wmin, wfee = d.get("withdraw_min"), d.get("withdraw_fee")
    if wfee is not None and float(wfee) < 0:
        raise ValueError("提现手续费不能为负")
    if wmin is not None and wfee is not None and float(wmin) <= float(wfee):
        raise ValueError("最低提现金额必须大于提现手续费")
    for k in ("swap_min_usdt", "swap_min_trx", "alert_min_trx", "alert_min_energy", "hot_max_trx", "hot_max_usdt",
              "withdraw_max_single", "withdraw_daily_user", "withdraw_new_user_hours", "withdraw_dual_threshold"):
        if k in d and float(d[k]) < 0:
            raise ValueError(f"{k} 不能为负")
