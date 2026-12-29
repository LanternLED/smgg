"""농사·요리·경매장 V2 엔진 및 DB 영속화 단위 테스트."""

from datetime import date
import random

from cooking_engine import (
    evaluate_cooking,
    evaluate_mastermind_hint,
    parse_cooking_input,
)
import farm_db
from farm_data import (
    AUCTION_DURATION_SECONDS,
    CROP_ORDER,
    CROPS,
    FARM_UPGRADES,
    MAX_PLOTS,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    land_expand_cost,
)
from farm_engine import (
    breed_min_floor,
    calc_auction_unsold_rate,
    calc_chip_speedup_cost,
    calc_fallow_bonus,
    calc_hardy_grace_seconds,
    calc_plot_spoil_stage,
    compute_harvest,
    get_daily_weather,
    roll_breed_stats,
    settle_plot_auto,
)


def test_land_expand_cost_formula_and_cap():
    assert MAX_PLOTS == 100
    assert land_expand_cost(2) == 900
    assert land_expand_cost(9) == 10000
    assert land_expand_cost(99) == 1_000_000


def test_upgrade_caps_and_monotonic_costs():
    assert FARM_UPGRADES["short_mastery"].max_level == 100
    assert FARM_UPGRADES["weather_expert"].max_level == 100
    assert FARM_UPGRADES["auto_delivery"].max_level == 100
    assert FARM_UPGRADES["auto_harvester"].max_level == 20
    assert FARM_UPGRADES["bundle_size"].max_level == 20
    for u in FARM_UPGRADES.values():
        assert u.cost_for_next(0) < u.cost_for_next(u.max_level - 1)


def test_chip_speedup_rate_is_one_chip_per_second():
    assert calc_chip_speedup_cost(1200) == 1200
    assert calc_chip_speedup_cost(7200) == 7200  # 2시간 긴급도매 = 7,200칩
    assert calc_chip_speedup_cost(0) == 0


def test_crop_hourly_efficiency_decreases_with_grow_time():
    rates = []
    for cid in CROP_ORDER:
        c = CROPS[cid]
        net = c.base_yield * c.base_price - c.seed_cost
        hourly = net / (c.grow_seconds / 3600.0)
        rates.append((cid, hourly))
    for i in range(len(rates) - 1):
        assert rates[i][1] > rates[i + 1][1], f"{rates[i]} <= {rates[i + 1]}"


def test_hardy_two_stage_spoil_and_auction_protection():
    # 강인함 0: 성장시간 × 2배, 강인함 100: 성장시간 × 5배
    assert calc_hardy_grace_seconds(600, 0) == 1200.0
    assert calc_hardy_grace_seconds(600, 100) == 3000.0

    # 1차 유예 이내 → fresh, 1차 초과 ~ 2차 이내 → wilted, 2차 초과 → fertilizer
    assert calc_plot_spoil_stage(600, 1000.0, 2000.0, 0) == "fresh"
    assert calc_plot_spoil_stage(600, 1000.0, 2500.0, 0) == "wilted"
    assert calc_plot_spoil_stage(600, 1000.0, 4000.0, 0) == "fertilizer"

    # 경매장 24시간 유찰 보호율: 0 → 50%, 100 → 100%
    assert calc_auction_unsold_rate(0) == 0.50
    assert calc_auction_unsold_rate(50) == 0.75
    assert calc_auction_unsold_rate(100) == 1.00


def test_fallow_bonus_manual_vs_auto_ratio():
    manual = calc_fallow_bonus(6 * 3600, is_manual=True)
    auto = calc_fallow_bonus(6 * 3600, is_manual=False)
    assert manual > 0
    assert abs(auto - manual * 0.5) < 1e-6


def test_rpg_breed_floor_and_lock():
    rng = random.Random(42)
    base = {"taste": 88, "hardy": 15, "yield_stat": 30}
    rolled = roll_breed_stats(breed_floor_lv=5, current_stats=base, locked_stat="taste", rng=rng)
    assert rolled["taste"] == 88
    floor = breed_min_floor(5)
    assert rolled["hardy"] >= floor
    assert rolled["yield_stat"] >= floor


def test_auto_settle_replants_and_earns_gold():
    weather = get_daily_weather(date(2026, 12, 29))
    upgrades = {"auto_harvester": 20, "greenhouse": 5, "auto_delivery": 10}
    summary = settle_plot_auto(
        crop_id="herb",
        planted_at=0.0,
        ready_at=600.0,
        breed_stats={"taste": 50, "hardy": 50, "yield_stat": 50},
        upgrades=upgrades,
        weather=weather,
        now_ts=10000.0,
        wallet_gold=200,
    )
    assert summary.cycles_completed >= 2
    assert summary.gold_delta > 0
    assert summary.new_crop_id == "herb"


def test_cooking_input_parser_and_three_tier():
    assert parse_cooking_input("감자 솥 당근 솥 밀가루 팬") == [
        ("potato", "cauldron"),
        ("carrot", "cauldron"),
        ("wheat", "pan"),
    ]
    assert parse_cooking_input("감자 당근 양배추 솥") == [
        ("potato", "cauldron"),
        ("carrot", "cauldron"),
        ("cabbage", "cauldron"),
    ]

    target = SIGNATURE_RECIPES["golden_croquette"]
    res_sig = evaluate_cooking(
        [("potato", "cauldron"), ("carrot", "cauldron"), ("wheat", "pan")],
        {"potato": 50, "carrot": 50, "wheat": 50},
        active_commission=target,
    )
    assert res_sig.tier == "signature" and res_sig.commission_cleared is True

    hint = evaluate_mastermind_hint(
        [("carrot", "cauldron"), ("potato", "cauldron"), ("wheat", "pan")],
        target.steps,
    )
    assert hint.strikes == 1 and hint.balls == 2


def test_auction_matching_and_expired_hardy_protection(tmp_path):
    db_file = str(tmp_path / "test_auction.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "farmer1", now_ts=now)
        farm_db.ensure_profile(conn, "farmer2", now_ts=now)
        farm_db.ensure_profile(conn, "chef1", now_ts=now)

        # farmer1 비싸게(15G), farmer2 싸게(10G) 출품
        farm_db.add_inventory_item(conn, "farmer1", "crop", "herb", 5, quality=50, hardy=100)
        farm_db.add_inventory_item(conn, "farmer2", "crop", "herb", 3, quality=50, hardy=0)
        farm_db.create_auction_listing(conn, "farmer1", "herb", 5, 15, now_ts=now)
        farm_db.create_auction_listing(conn, "farmer2", "herb", 3, 10, now_ts=now)

        # chef1이 3개 구매 → 저렴한 farmer2 매물부터 매칭!
        bought, spent, _ = farm_db.buy_crop_from_auction(conn, "chef1", "herb", 3, now_ts=now + 10)
        assert bought == 3
        assert spent == 30

        # 24시간 경과 후 안 팔린 farmer1(강인함 100 → 100% 보호) 유찰 정산
        profile1, _, logs = farm_db.settle_user_farm(
            conn, "farmer1", now_ts=now + AUCTION_DURATION_SECONDS + 10
        )
        conn.commit()
        assert any("유찰 정산" in line for line in logs)
        # 기본 100G + herb 5개 × 8G × 100% = 140G
        assert profile1["gold"] == 140


def test_batch_planting_and_npc_120_order(tmp_path):
    db_file = str(tmp_path / "test_batch.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        planted, _ = farm_db.plant_crops_batch(conn, "u1", "herb", 2, now_ts=now)
        assert planted == 2

        ok, _ = farm_db.create_market_order(conn, "u1", "herb", 2, instant=False, now_ts=now)
        assert ok is True
        _, _, logs = farm_db.settle_user_farm(conn, "u1", now_ts=now + NPC_WAIT_SECONDS + 5)
        conn.commit()
        assert any("NPC 상단" in line for line in logs)


def test_compute_harvest_spoil_stages():
    weather = get_daily_weather(date(2026, 12, 29))
    out_wilted = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50},
        upgrades={},
        weather=weather,
        weather_cared=False,
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="wilted",
    )
    assert out_wilted.special_trait == "시든 작물"
    assert out_wilted.quality == 30

    out_fert = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50},
        upgrades={},
        weather=weather,
        weather_cared=False,
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="fertilizer",
    )
    assert out_fert.qty == 0
    assert out_fert.fertilizer_gained >= 1
