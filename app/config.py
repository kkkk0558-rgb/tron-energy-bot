import json
import os
import secrets
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

SUN = 1_000_000  # 1 TRX = 1e6 sun；USDT 也是 6 位小数

DEFAULT_ENERGY = '[{"trx":3,"energy":65000,"hours":1},{"trx":6,"energy":131000,"hours":1}]'
DEFAULT_PACKAGE = '[{"count":10,"trx":25},{"count":50,"trx":115},{"count":100,"trx":220}]'
DEFAULT_PREMIUM = '[{"months":3,"trx":120},{"months":6,"trx":160},{"months":12,"trx":290}]'


def _req(key: str) -> str:
    val = os.getenv(key)
    if not val:
        raise SystemExit(f"缺少环境变量 {key}，请参考 .env.example 配置 .env")
    return val


def _get(key: str, default: str) -> str:
    return os.getenv(key) or default


@dataclass(frozen=True)
class EnergyPlan:
    trx: int
    energy: int
    hours: int


@dataclass(frozen=True)
class PackagePlan:
    count: int
    trx: int


@dataclass(frozen=True)
class BandwidthPlan:
    trx: int
    bandwidth: int
    hours: int


@dataclass(frozen=True)
class VipTier:
    spend: int   # 累计消费 TRX 达到
    pct: int     # 享受折扣 %


@dataclass(frozen=True)
class PremiumPlan:
    months: int
    trx: int


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: tuple[int, ...]
    tron_api: str
    tron_api_fallbacks: tuple[str, ...]
    trongrid_api_key: str
    cold_wallet: str
    health_token: str
    tg_withdraw_approve: bool
    private_key: str
    usdt: str
    wtrx: str
    router: str
    energy_plans: tuple[EnergyPlan, ...]
    package_plans: tuple[PackagePlan, ...]
    per_tx_energy: int
    hosting_use_threshold: int
    hosting_interval: int
    swap_fee_pct: float
    swap_slippage_pct: float
    swap_min_usdt: float
    swap_min_trx: float
    premium_plans: tuple[PremiumPlan, ...]
    order_ttl: int
    poll_interval: int
    fee_limit_sun: int
    db_path: str
    alert_min_trx: float
    ref_pct: float
    withdraw_min: float
    withdraw_fee: float
    backup_dir: str
    backup_keep: int
    web_totp_secret: str
    web_https_only: bool
    wallet_enc_key: str
    wallet_key_file: str
    wallet_watch_days: int
    topup_min: float
    alert_min_energy: int
    web_host: str
    web_port: int
    web_user: str
    web_password: str
    web_secret: str


def load_config() -> Config:
    return Config(
        bot_token=_req("BOT_TOKEN"),
        admin_ids=tuple(int(x) for x in _get("ADMIN_IDS", "").split(",") if x.strip()),
        tron_api=_get("TRON_API", "https://api.trongrid.io").rstrip("/"),
        tron_api_fallbacks=tuple(u.strip().rstrip("/") for u in _get("TRON_API_FALLBACKS", "").split(",") if u.strip()),
        trongrid_api_key=_get("TRONGRID_API_KEY", ""),
        cold_wallet=_get("COLD_WALLET", "").strip(),
        health_token=_get("HEALTH_TOKEN", ""),
        tg_withdraw_approve=_get("TG_WITHDRAW_APPROVE", "0").lower() in ("1", "true", "yes"),
        private_key=os.getenv("PRIVATE_KEY", "").strip(),
        usdt=_get("USDT_CONTRACT", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"),
        wtrx=_get("WTRX_CONTRACT", "TNUC9Qb1rRpS5CbWLmNMxXBjyFoydXjWFR"),
        router=_get("SUNSWAP_V2_ROUTER", "TKzxdSv2FZKQrEqkKVgp5DcwEXBEKMg2Ax"),
        energy_plans=tuple(EnergyPlan(**p) for p in json.loads(_get("ENERGY_PLANS", DEFAULT_ENERGY))),
        package_plans=tuple(PackagePlan(**p) for p in json.loads(_get("PACKAGE_PLANS", DEFAULT_PACKAGE))),
        per_tx_energy=int(_get("PER_TX_ENERGY", "65000")),
        hosting_use_threshold=int(_get("HOSTING_USE_THRESHOLD", "20000")),
        hosting_interval=int(_get("HOSTING_INTERVAL", "15")),
        swap_fee_pct=float(_get("SWAP_FEE_PCT", "3")),
        swap_slippage_pct=float(_get("SWAP_SLIPPAGE_PCT", "1")),
        swap_min_usdt=float(_get("SWAP_MIN_USDT", "1")),
        swap_min_trx=float(_get("SWAP_MIN_TRX", "10")),
        premium_plans=tuple(PremiumPlan(**p) for p in json.loads(_get("PREMIUM_PLANS", DEFAULT_PREMIUM))),
        order_ttl=int(_get("ORDER_TTL_MINUTES", "30")) * 60,
        poll_interval=int(_get("POLL_INTERVAL", "10")),
        fee_limit_sun=int(float(_get("FEE_LIMIT_TRX", "100")) * SUN),
        db_path=_get("DB_PATH", "bot.db"),
        alert_min_trx=float(_get("ALERT_MIN_TRX", "100")),
        ref_pct=float(_get("REF_PCT", "5")),
        withdraw_min=float(_get("WITHDRAW_MIN", "10")),
        withdraw_fee=float(_get("WITHDRAW_FEE", "1")),
        backup_dir=_get("BACKUP_DIR", "backups"),
        backup_keep=int(_get("BACKUP_KEEP", "7")),
        web_totp_secret=os.getenv("ADMIN_WEB_TOTP_SECRET", "").replace(" ", "").upper(),
        web_https_only=_get("ADMIN_WEB_HTTPS_ONLY", "0").lower() in ("1", "true", "yes"),
        wallet_enc_key=os.getenv("WALLET_ENC_KEY", ""),
        wallet_key_file=_get("WALLET_KEY_FILE", ".wallet.key"),
        wallet_watch_days=int(_get("WALLET_WATCH_DAYS", "7")),
        topup_min=float(_get("TOPUP_MIN", "10")),
        alert_min_energy=int(_get("ALERT_MIN_ENERGY", "200000")),
        web_host=_get("ADMIN_WEB_HOST", "127.0.0.1"),
        web_port=int(_get("ADMIN_WEB_PORT", "8080")),
        web_user=_get("ADMIN_WEB_USER", "admin"),
        web_password=os.getenv("ADMIN_WEB_PASSWORD", ""),
        web_secret=os.getenv("ADMIN_WEB_SECRET") or secrets.token_hex(32),
    )
