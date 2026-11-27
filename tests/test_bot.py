from app.bot import Ctx, _order_desc, _pay_text, build_router


def _count(router, kind):
    return len(getattr(router, kind).handlers) + sum(_count(s, kind) for s in router.sub_routers)


def test_router_builds(cfg, db, tron, rs):
    r = build_router(Ctx(cfg, db, tron, None, None, None, rs, "mybot"))
    assert _count(r, "message") >= 15 and _count(r, "callback_query") >= 25
    names = [s.name for s in r.sub_routers]
    assert names == ["private", "group"]


def test_order_text():
    class Row(dict):
        def keys(self): return super().keys()
    o = Row(id=7, kind="topup", plan='{"trx": 100}', target="", amount_sun=100_123_000, currency="TRX")
    assert _order_desc(o) == "余额充值" and _order_desc(o, "en") == "Top-up"
    t = _pay_text(o, "TADDR", 1800)
    assert "100.123" in t and "充值" in t and "目标" not in t
    en = _pay_text(Row(o, currency="USDT", kind="package", target="TXX"), "TADDR", 1800, "en")
    assert "USDT" in en and "Pay within 30 minutes" in en and "Target" in en


def test_i18n_complete():
    from app.i18n import T, tr
    for k, (zh, en) in T.items():
        assert zh and en, k
        assert zh.count("{") == en.count("{"), f"占位符不一致: {k}"
    assert "Energy" in tr("en", "btn_energy") and "能量" in tr("zh", "btn_energy")
