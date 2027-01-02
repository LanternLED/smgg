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
    NOTIFICATION_LOG_LIMIT,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    WEATHERS,
    auction_bundle_capacity,
    auction_slot_capacity,
    auto_harvest_delay_seconds,
    freshness_price_multiplier,
    greenhouse_yield_bonus,
    land_expand_cost,
    max_plots_for_level,
    weather_match_bonus,
)
from farm_engine import (
    attempt_breed_upgrade,
    calc_auction_instant_chip_cost,
    calc_auction_unsold_payout,
    calc_auction_unsold_rate,
    calc_auto_sale_duration_seconds,
    calc_breed_success_rate,
    calc_breed_upgrade_cost,
    calc_chip_speedup_cost,
    calc_crop_listing_unit_price,
    calc_effective_grow_seconds,
    calc_fallow_bonus,
    calc_hardy_grace_seconds,
    calc_plot_spoil_stage,
    calc_seed_points_gain,
    compute_harvest,
    get_daily_weather,
    resolve_planting_climate_mode,
    settle_plot_auto,
)


def test_land_expand_cost_formula_and_cap():
    assert MAX_PLOTS == 100
    assert max_plots_for_level(0) == 100
    assert max_plots_for_level(35) == 135
    assert max_plots_for_level(-5) == 100
    assert land_expand_cost(2) == 400
    assert land_expand_cost(10) == 10_000
    assert land_expand_cost(99) == 980_100
    assert land_expand_cost(100) == 1_000_000


def test_upgrade_caps_and_monotonic_costs():
    assert FARM_UPGRADES["short_mastery"].max_level == 100
    assert FARM_UPGRADES["mid_mastery"].max_level == 100
    assert FARM_UPGRADES["long_mastery"].max_level == 100
    assert FARM_UPGRADES["breed_boost"].max_level == 100
    assert FARM_UPGRADES["weather_expert"].max_level == 100
    assert FARM_UPGRADES["greenhouse"].max_level == 100
    assert FARM_UPGRADES["auto_delivery"].max_level == 100
    assert FARM_UPGRADES["auto_harvester"].max_level == 100
    assert FARM_UPGRADES["bundle_size"].min_level == 3
    assert FARM_UPGRADES["bundle_size"].max_level == 100
    assert FARM_UPGRADES["auction_slots"].max_level == 20

    assert auto_harvest_delay_seconds(0) == 0
    assert auto_harvest_delay_seconds(1) == 28800
    assert auto_harvest_delay_seconds(100) == 60
    assert auto_harvest_delay_seconds(50) > auto_harvest_delay_seconds(51)

    assert auction_bundle_capacity(0) == 3
    assert auction_bundle_capacity(3) == 3
    assert auction_bundle_capacity(4) == 4
    assert auction_bundle_capacity(100) == 100
    assert FARM_UPGRADES["bundle_size"].effective_level(0) == 3
    assert FARM_UPGRADES["bundle_size"].cost_for_next(0) == FARM_UPGRADES["bundle_size"].cost_for_next(3)
    assert FARM_UPGRADES["bundle_size"].cost_for_next(100) == 0

    assert auction_slot_capacity(0) == 2
    assert auction_slot_capacity(20) == 22
    for u in FARM_UPGRADES.values():
        assert u.cost_for_next(u.min_level) < u.cost_for_next(u.max_level - 1)


def test_chip_speedup_rate_is_one_chip_per_second():
    assert calc_chip_speedup_cost(1200) == 1200
    assert calc_chip_speedup_cost(7200) == 7200  # 2시간 긴급도매 = 7,200칩
    assert calc_chip_speedup_cost(0) == 0
    # 출품 매물 즉시정산: 60초당 1칩 (24시간 = 1,440칩)
    assert calc_auction_instant_chip_cost(0) == 0
    assert calc_auction_instant_chip_cost(1) == 1
    assert calc_auction_instant_chip_cost(60) == 1
    assert calc_auction_instant_chip_cost(61) == 2
    assert calc_auction_instant_chip_cost(86400) == 1440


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

    # 1차 유예 이내 → fresh, 1차 초과 ~ 2차 이내 → wilted, 2차 초과 → ruined
    assert calc_plot_spoil_stage(600, 1000.0, 2000.0, 0) == "fresh"
    assert calc_plot_spoil_stage(600, 1000.0, 2500.0, 0) == "wilted"
    assert calc_plot_spoil_stage(600, 1000.0, 4000.0, 0) == "ruined"

    # 신선도별 기준가 배율: 신선 100% / 시듦 75% / 망함 50%
    assert freshness_price_multiplier("fresh") == 1.00
    assert freshness_price_multiplier("wilted") == 0.75
    assert freshness_price_multiplier("ruined") == 0.50
    # 감자(기준가 40G): 신선 40G / 시듦 30G / 망함 20G
    assert calc_crop_listing_unit_price("potato", "fresh") == 40
    assert calc_crop_listing_unit_price("potato", "wilted") == 30
    assert calc_crop_listing_unit_price("potato", "ruined") == 20

    # 경매장 유찰 보호율: 0 → 50%, 100 → 100%
    assert calc_auction_unsold_rate(0) == 0.50
    assert calc_auction_unsold_rate(50) == 0.75
    assert calc_auction_unsold_rate(100) == 1.00

    # 유찰 정산가 & 자동판매 소요 시간(골드×1초, 최대 24시간 상한)
    assert calc_auction_unsold_payout("potato", 2, 100, "fresh") == 80
    assert calc_auction_unsold_payout("potato", 2, 100, "wilted") == 60
    assert calc_auction_unsold_payout("potato", 2, 0, "ruined") == 20
    assert calc_auto_sale_duration_seconds("potato", 2, 100, "fresh") == 80
    assert calc_auto_sale_duration_seconds("apple", 2000, 100, "fresh") == AUCTION_DURATION_SECONDS


def test_fallow_bonus_manual_vs_auto_ratio():
    manual = calc_fallow_bonus(6 * 3600, is_manual=True)
    auto = calc_fallow_bonus(6 * 3600, is_manual=False)
    assert manual > 0
    assert abs(auto - manual * 0.5) < 1e-6


def test_seed_points_and_breed_upgrade_mechanics():
    # 수확 유형별 종자 포인트 (수동 5 / 자동·자동ON 3 / 시듦 2 / 비료 1)
    assert calc_seed_points_gain(is_auto=False, spoil_stage="fresh", auto_harvest_active=False) == 5
    assert calc_seed_points_gain(is_auto=False, spoil_stage="fresh", auto_harvest_active=True) == 3
    assert calc_seed_points_gain(is_auto=True, spoil_stage="fresh", auto_harvest_active=True) == 3
    assert calc_seed_points_gain(is_auto=False, spoil_stage="wilted", auto_harvest_active=True) == 2
    assert calc_seed_points_gain(is_auto=True, spoil_stage="wilted", auto_harvest_active=True) == 2
    assert calc_seed_points_gain(is_auto=False, spoil_stage="ruined", auto_harvest_active=True) == 1
    assert calc_seed_points_gain(is_auto=True, spoil_stage="ruined", auto_harvest_active=True) == 1

    # 필요 포인트 N+1, 100 만렙 시 0
    assert calc_breed_upgrade_cost(0) == 1
    assert calc_breed_upgrade_cost(49) == 50
    assert calc_breed_upgrade_cost(99) == 100
    assert calc_breed_upgrade_cost(100) == 0

    # 기본 성공률 (100-N)%, 숙련 Lv당 실패확률의 0.5% 감소 (Lv.100 시 실패확률 절반)
    assert abs(calc_breed_success_rate(0, 0) - 1.0) < 1e-6
    assert abs(calc_breed_success_rate(50, 0) - 0.50) < 1e-6
    assert abs(calc_breed_success_rate(50, 100) - 0.75) < 1e-6
    assert abs(calc_breed_success_rate(99, 0) - 0.01) < 1e-6
    assert abs(calc_breed_success_rate(99, 100) - 0.505) < 1e-6
    assert calc_breed_success_rate(100, 100) == 0.0

    # N=0은 항상 100% 성공
    ok, new_val, rate = attempt_breed_upgrade(0, 0, rng=random.Random(1))
    assert ok is True and new_val == 1 and rate == 1.0


def test_weather_and_greenhouse_climate_modes():
    assert set(WEATHERS.keys()) == {"sunny", "windy", "rain"}
    assert abs(weather_match_bonus(0) - 0.20) < 1e-6
    assert abs(weather_match_bonus(100) - 1.00) < 1e-6
    assert abs(greenhouse_yield_bonus(0) - 0.0) < 1e-6
    assert abs(greenhouse_yield_bonus(100) - 0.50) < 1e-6

    # 심는 시점 기준 기후 모드 판정 (비닐하우스 ON이면 날씨 포기하고 greenhouse 고정)
    assert resolve_planting_climate_mode("herb", weather=WEATHERS["sunny"], greenhouse_active=False) == "weather"
    assert resolve_planting_climate_mode("carrot", weather=WEATHERS["sunny"], greenhouse_active=False) == "none"
    assert resolve_planting_climate_mode("carrot", weather=WEATHERS["windy"], greenhouse_active=False) == "weather"
    assert resolve_planting_climate_mode("apple", weather=WEATHERS["rain"], greenhouse_active=False) == "weather"
    assert resolve_planting_climate_mode("herb", weather=WEATHERS["sunny"], greenhouse_active=True) == "greenhouse"

    # 수확량 비교: none < greenhouse(Lv.100, +50%) < weather(Lv.100, +100%)
    out_none = compute_harvest(
        "apple",
        breed_stats={"taste": 0, "hardy": 0, "yield_stat": 0, "speed_stat": 0},
        upgrades={"weather_expert": 100, "greenhouse": 100},
        climate_mode="none",
    )
    out_gh = compute_harvest(
        "apple",
        breed_stats={"taste": 0, "hardy": 0, "yield_stat": 0, "speed_stat": 0},
        upgrades={"weather_expert": 100, "greenhouse": 100},
        climate_mode="greenhouse",
    )
    out_weather = compute_harvest(
        "apple",
        breed_stats={"taste": 0, "hardy": 0, "yield_stat": 0, "speed_stat": 0},
        upgrades={"weather_expert": 100, "greenhouse": 100},
        climate_mode="weather",
    )
    assert out_none.qty == 20
    assert out_gh.qty == 30
    assert out_weather.qty == 40
    assert out_gh.upkeep_paid == 0


def test_category_mastery_and_speed_stat():
    # 단기/중기/장기 모두 Lv.100 시 성장 -50%, 수확량 +100%
    assert calc_effective_grow_seconds("herb", {"short_mastery": 100}, {"speed_stat": 0}) == 300
    assert calc_effective_grow_seconds("carrot", {"mid_mastery": 100}, {"speed_stat": 0}) == 3600
    assert calc_effective_grow_seconds("wheat", {"long_mastery": 100}, {"speed_stat": 0}) == 43200
    # 비닐하우스는 성장속도에 영향 없음
    assert calc_effective_grow_seconds("herb", {"greenhouse": 100}, {"speed_stat": 0}) == 600


def test_speed_stat_reduces_grow_time_and_spoil_grace():
    base_grow = calc_effective_grow_seconds("herb", {}, {"speed_stat": 0})
    fast_grow = calc_effective_grow_seconds("herb", {}, {"speed_stat": 100})
    assert base_grow == 600
    assert fast_grow == 300

    # 성장시간이 절반이 되면 시듦 유예도 절반, 강인함으로 상쇄 가능
    assert calc_hardy_grace_seconds(base_grow, 0) == 1200.0
    assert calc_hardy_grace_seconds(fast_grow, 0) == 600.0
    assert calc_hardy_grace_seconds(fast_grow, 100) == 1500.0


def test_auto_settle_replants_and_respects_toggle():
    upgrades = {"auto_harvester": 100, "greenhouse": 50, "auto_delivery": 10}
    # OFF 상태면 자동 정산 미실행
    off_summary = settle_plot_auto(
        crop_id="herb",
        planted_at=0.0,
        ready_at=600.0,
        climate_mode="greenhouse",
        breed_stats={"taste": 50, "hardy": 50, "yield_stat": 50, "speed_stat": 0},
        upgrades=upgrades,
        auto_harvest_enabled=False,
        greenhouse_enabled=True,
        now_ts=10000.0,
        wallet_gold=200,
    )
    assert off_summary.cycles_completed == 0

    # ON 상태면 자동 재파종 + 비닐하우스 모드 유지 + 종자 포인트 적립
    summary = settle_plot_auto(
        crop_id="herb",
        planted_at=0.0,
        ready_at=600.0,
        climate_mode="greenhouse",
        breed_stats={"taste": 50, "hardy": 50, "yield_stat": 50, "speed_stat": 0},
        upgrades=upgrades,
        auto_harvest_enabled=True,
        greenhouse_enabled=True,
        now_ts=10000.0,
        wallet_gold=200,
    )
    assert summary.cycles_completed >= 2
    assert summary.gold_delta > 0
    assert summary.new_crop_id == "herb"
    assert summary.new_climate_mode == "greenhouse"
    assert summary.seed_points_gained > 0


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
        # 기본 100G + herb 5개 × 6G × 100% = 130G
        assert profile1["gold"] == 130


def test_batch_planting_and_npc_120_order(tmp_path):
    db_file = str(tmp_path / "test_batch.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        # 뒤주 방지: 0G에서도 허브(0G) 심기 가능
        conn.execute("UPDATE farm_profile SET gold = 0 WHERE user_id = 'u1'")
        planted, _ = farm_db.plant_crops_batch(conn, "u1", "herb", 2, now_ts=now)
        assert planted == 2

        conn.execute("UPDATE farm_profile SET gold = 100 WHERE user_id = 'u1'")
        ok, _ = farm_db.create_market_order(conn, "u1", "herb", 2, instant=False, now_ts=now)
        assert ok is True
        _, _, logs = farm_db.settle_user_farm(conn, "u1", now_ts=now + NPC_WAIT_SECONDS + 5)
        conn.commit()
        assert any("NPC 상단" in line for line in logs)


def test_compute_harvest_spoil_stages():
    out_wilted = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50, "speed_stat": 0},
        upgrades={},
        climate_mode="none",
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="wilted",
    )
    assert out_wilted.special_trait == "시든 작물"
    assert out_wilted.quality == 30
    assert out_wilted.seed_points_gained == 2

    out_ruined = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50, "speed_stat": 0},
        upgrades={},
        climate_mode="none",
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="ruined",
    )
    out_fresh = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50, "speed_stat": 0},
        upgrades={},
        climate_mode="none",
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="fresh",
    )
    assert out_ruined.spoil_stage == "ruined"
    assert out_ruined.qty == out_fresh.qty
    assert out_ruined.quality == 0
    assert out_ruined.hardy == 0
    assert out_ruined.fertilizer_gained == 0
    assert out_ruined.seed_points_gained == 1


def test_planting_locks_climate_mode_in_db(tmp_path):
    db_file = str(tmp_path / "test_climate.db")
    farm_db.init_farm_db(db_file)
    # 맑음(단기) 날짜 탐색
    sunny_day = next(
        date(2026, 12, d)
        for d in range(1, 30)
        if get_daily_weather(date(2026, 12, d)).id == "sunny"
    )
    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=1000.0)
        # 1칸은 비닐하우스 OFF + 맑음에 허브(단기) 심기 -> weather 고정
        n1, _ = farm_db.plant_crops_batch(conn, "u1", "herb", 1, now_ts=1000.0, today=sunny_day)
        assert n1 == 1
        # 비닐하우스 구매 & ON 후 2번 칸에 허브 심기 -> greenhouse 고정
        conn.execute(
            "UPDATE farm_profile SET upgrades_json = '{\"greenhouse\": 40}', "
            "greenhouse_enabled = 1 WHERE user_id = 'u1'"
        )
        n2, _ = farm_db.plant_crops_batch(conn, "u1", "herb", 1, now_ts=1000.0, today=sunny_day)
        assert n2 == 1
        plots = conn.execute(
            "SELECT slot_idx, climate_mode FROM farm_plots WHERE user_id = 'u1' ORDER BY slot_idx"
        ).fetchall()
        assert plots[0]["climate_mode"] == "weather"
        assert plots[1]["climate_mode"] == "greenhouse"
        conn.commit()


def test_auction_slot_cap_and_auto_sequential_queue(tmp_path):
    db_file = str(tmp_path / "test_slots_queue.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        farm_db.ensure_profile(conn, "buyer1", now_ts=now)
        conn.execute("UPDATE farm_profile SET gold = 5000 WHERE user_id = 'buyer1'")

        # 묶음 기본 Lv.3(3개), 슬롯 기본 2건
        farm_db.add_crop_lot(conn, "u1", "herb", 10, taste=20, hardy=100, freshness="fresh")
        farm_db.add_crop_lot(conn, "u1", "potato", 5, taste=30, hardy=100, freshness="fresh")
        farm_db.set_locked_crops(conn, "u1", ["potato"])

        # 전량 자동판매 등록: 잠금된 potato 제외, herb 10개 -> 3/3/3/1 (4묶음) 분할
        # 빈 슬롯 2건에 즉시 출품되고 나머지 2묶음은 대기열 유지
        qty, bundles, promoted, msg = farm_db.enqueue_warehouse_auto_sale(conn, "u1", now_ts=now)
        assert qty == 10 and bundles == 4 and promoted == 2
        assert "잠금" in msg
        assert farm_db.get_crop_totals(conn, "u1") == {"potato": 5}
        assert len(farm_db.get_auction_queue(conn, "u1")) == 2

        open_rows = conn.execute(
            "SELECT * FROM auction_listings WHERE seller_id = 'u1' AND status = 'open' ORDER BY listing_id"
        ).fetchall()
        assert len(open_rows) == 2
        # 기준가 100%(6G) 등록, 소요시간 = 감가 골드(3*6*100%=18G) × 1초 = 18초
        assert open_rows[0]["unit_price"] == 6
        assert int(open_rows[0]["expires_at"] - now) == 18

        # 다른 유저(buyer1)가 3개 구매하면 기준가 전액(18G) 정산 + 빈 슬롯에 대기열 1건 자동 승격!
        bought, spent, _ = farm_db.buy_crop_from_auction(conn, "buyer1", "herb", 3, now_ts=now + 5)
        assert bought == 3 and spent == 18
        assert len(farm_db.get_auction_queue(conn, "u1")) == 1
        assert farm_db.ensure_profile(conn, "u1")["gold"] == 118

        # 칩 즉시정산 시에도 빈 슬롯에 남은 마지막 대기열(1개) 자동 승격!
        ok_inst, _ = farm_db.settle_auction_listing_instant(conn, "u1", now_ts=now + 6)
        assert ok_inst is True
        assert len(farm_db.get_auction_queue(conn, "u1")) == 0
        assert farm_db.ensure_profile(conn, "u1")["gold"] == 136

        # 남은 2건(3개=18초, 1개=6초)이 시간 경과로 모두 자동 정산됨 (+18G + 6G = +24G -> 160G)
        prof, _, logs = farm_db.settle_user_farm(conn, "u1", now_ts=now + 100)
        assert prof["gold"] == 160
        assert len(logs) == 2

        # 대기열 취소 테스트: potato 잠금 해제 후 묶음 3개 기준 5개 -> 3개 출품 + 2개 대기
        farm_db.set_locked_crops(conn, "u1", [])
        # 슬롯 2건을 먼저 채워두기 위해 potato 10개 추가
        farm_db.add_crop_lot(conn, "u1", "potato", 5, taste=30, hardy=100, freshness="fresh")
        q2, b2, p2, _ = farm_db.enqueue_warehouse_auto_sale(conn, "u1", now_ts=now + 200)
        assert q2 == 10 and b2 == 4 and p2 == 2
        assert len(farm_db.get_auction_queue(conn, "u1")) == 2

        c_bundles, c_qty, _ = farm_db.cancel_auction_queue(conn, "u1", now_ts=now + 205)
        assert c_bundles == 2 and c_qty == 4
        assert len(farm_db.get_auction_queue(conn, "u1")) == 0
        assert farm_db.get_crop_totals(conn, "u1") == {"potato": 4}
        conn.commit()


def test_ruined_crops_fertilizer_only_and_cooking_exclusion(tmp_path):
    db_file = str(tmp_path / "test_ruined.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        farm_db.ensure_profile(conn, "chef", now_ts=now)

        # 신선·시든 작물만 있으면 비료 제작 불가
        farm_db.add_crop_lot(conn, "u1", "herb", 5, taste=10, hardy=10, freshness="fresh")
        farm_db.add_crop_lot(conn, "u1", "herb", 5, taste=5, hardy=5, freshness="wilted")
        ok_no, _ = farm_db.craft_fertilizer_from_ruined(conn, "u1")
        assert ok_no is False

        # 망한 작물 4개 추가 -> 3개만 소모해 비료 1개 제작, 1개 남음
        farm_db.add_crop_lot(conn, "u1", "potato", 4, taste=0, hardy=0, freshness="ruined")
        assert farm_db.get_crop_totals(conn, "u1", include_ruined=True)["potato"] == 4
        assert "potato" not in farm_db.get_crop_totals(conn, "u1", include_ruined=False)
        assert farm_db.consume_crop_lots(conn, "u1", "potato", 1, include_ruined=False) is None

        ok_yes, _ = farm_db.craft_fertilizer_from_ruined(conn, "u1")
        assert ok_yes is True
        assert farm_db.ensure_profile(conn, "u1")["fertilizer"] == 1
        assert farm_db.get_crop_totals(conn, "u1", include_ruined=True)["potato"] == 1

        # 망한 potato 1개 자동판매 출품 시: 기준가 50%(20G) 등록, 유찰 정산은 강인함 0(50%) = 10G, 소요 10초
        # 그리고 요리상점 경매 구매(allow_ruined=False)에서는 매칭되지 않음
        farm_db.set_locked_crops(conn, "u1", ["herb"])
        farm_db.enqueue_warehouse_auto_sale(conn, "u1", now_ts=now)
        bought, _, _ = farm_db.buy_crop_from_auction(conn, "chef", "potato", 1, now_ts=now + 1)
        assert bought == 0

        # 10초 경과 시 자동판매 정산 +10G
        prof, _, _ = farm_db.settle_user_farm(conn, "u1", now_ts=now + 15)
        assert prof["gold"] == 110
        conn.commit()


def test_auto_queue_multi_wave_chronological_settlement(tmp_path):
    db_file = str(tmp_path / "test_multi_wave.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        # 기본 슬롯 2건, 묶음 3개 -> herb 12개는 4묶음(각 3개, hardy=100 -> 18G, 18초)
        # 웨이브 1(2건): now ~ now+18, 웨이브 2(2건): now+18 ~ now+36
        farm_db.add_crop_lot(conn, "u1", "herb", 12, taste=0, hardy=100, freshness="fresh")
        qty, bundles, promoted, _ = farm_db.enqueue_warehouse_auto_sale(conn, "u1", now_ts=now)
        assert qty == 12 and bundles == 4 and promoted == 2

        # 20초 경과: 웨이브 1(2건) 정산(+36G)되고 웨이브 2(2건)는 now+18에 승격되어 now+36까지 진행 중
        prof1, _, logs1 = farm_db.settle_user_farm(conn, "u1", now_ts=now + 20)
        assert prof1["gold"] == 136
        assert len(logs1) == 2
        assert len(farm_db.get_auction_queue(conn, "u1")) == 0

        # 40초 경과: 웨이브 2(2건)도 마저 정산(+36G -> 172G)
        prof2, _, logs2 = farm_db.settle_user_farm(conn, "u1", now_ts=now + 40)
        assert prof2["gold"] == 172
        assert len(logs2) == 2
        conn.commit()


def test_notifications_log_limit_and_sale_harvest_alarms(tmp_path):
    db_file = str(tmp_path / "test_notifs.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "seller", now_ts=now)
        farm_db.ensure_profile(conn, "buyer", now_ts=now)

        # 25건 기록해도 최신 NOTIFICATION_LOG_LIMIT(20)건만 유지
        for i in range(25):
            farm_db.add_notification(conn, "seller", "sale", f"log-{i}", created_at=now + i)
        recent = farm_db.get_recent_notifications(conn, "seller")
        assert len(recent) == NOTIFICATION_LOG_LIMIT
        assert recent[0]["message"] == "log-24"
        assert recent[-1]["message"] == "log-5"

        # 수확 알림 OFF 상태여도 다 자라면 로그에는 남고 푸시는 안 나감
        farm_db.plant_crops_batch(conn, "seller", "herb", 1, now_ts=now)
        assert farm_db.has_background_farm_work(conn, now + 100) is False
        assert farm_db.has_background_farm_work(conn, now + 700) is True
        pushes = farm_db.pop_due_harvest_alarms(conn, now + 700)
        assert pushes == []
        recent = farm_db.get_recent_notifications(conn, "seller")
        assert "수확 가능" in recent[0]["message"]

        # 판매 알림 ON + 채널 지정 상태에서 경매 판매 시 푸시 대기열에 적재
        conn.execute(
            "UPDATE farm_profile SET sale_alarm_enabled = 1, alarm_channel_id = '555' WHERE user_id = 'seller'"
        )
        farm_db.add_crop_lot(conn, "seller", "herb", 3, taste=10, hardy=50, freshness="fresh")
        farm_db.create_auction_listing(conn, "seller", "herb", 3, 10, now_ts=now + 710)
        bought, _, _ = farm_db.buy_crop_from_auction(conn, "buyer", "herb", 3, now_ts=now + 720)
        assert bought == 3
        assert farm_db.has_background_farm_work(conn, now + 725) is True
        sale_pushes = farm_db.pop_due_sale_pushes(conn, now + 725)
        assert len(sale_pushes) == 1
        uid, ch_id, msgs = sale_pushes[0]
        assert uid == "seller" and ch_id == "555" and any("판매 완료" in m for m in msgs)
        # 처리 후에는 다시 유휴 상태 (쓰기 락 스킵)
        assert farm_db.has_background_farm_work(conn, now + 730) is False
        conn.commit()
