import pytest

from app.settings import RuntimeSettings, parse_lines


def test_parse_lines():
    assert parse_lines("3 65000 1\n\n6,131000,1", ("trx", "energy", "hours"), "x") == [
        {"trx": 3, "energy": 65000, "hours": 1}, {"trx": 6, "energy": 131000, "hours": 1}]
    with pytest.raises(ValueError, match="第 1 行"):
        parse_lines("3 abc", ("count", "trx"), "x")
    with pytest.raises(ValueError, match="至少需要一个"):
        parse_lines("  ", ("count", "trx"), "x")


async def test_update_persists_and_validates(cfg, db, rs):
    with pytest.raises(ValueError, match="不能重复"):
        await rs.update({"energy_plans": [{"trx": 3, "energy": 1, "hours": 1}] * 2})
    with pytest.raises(ValueError, match="返佣"):
        await rs.update({"ref_pct": 80})
    await rs.update({"energy_plans": [{"trx": 5, "energy": 65000, "hours": 2}], "ref_pct": 8})
    fresh = RuntimeSettings(cfg, db)
    await fresh.load()
    assert fresh.energy_plans[0].trx == 5 and fresh.ref_pct == 8
    assert fresh.package_plans == rs.package_plans
