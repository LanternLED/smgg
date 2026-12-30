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
    auction_slot_capacity,
    greenhouse_yield_bonus,
    land_expand_cost,
    weather_match_bonus,
)
from farm_engine import (
    attempt_breed_upgrade,
    calc_auction_instant_chip_cost,
    calc_auction_unsold_rate,
    calc_breed_success_rate,
    calc_breed_upgrade_cost,
    calc_chip_speedup_cost,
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
    assert land_expand_cost(2) == 400
    assert land_expand_cost(10) == 10_000
    assert land_expand_cost(99) == 980_100


def test_upgrade_caps_and_monotonic_costs():
    assert FARM_UPGRADES["short_mastery"].max_level == 100
    assert FARM_UPGRADES["mid_mastery"].max_level == 100
    assert FARM_UPGRADES["long_mastery"].max_level == 100
    assert FARM_UPGRADES["breed_boost"].max_level == 100
    assert FARM_UPGRADES["weather_expert"].max_level == 100
    assert FARM_UPGRADES["greenhouse"].max_level == 100
    assert FARM_UPGRADES["auto_delivery"].max_level == 100
    assert FARM_UPGRADES["auto_harvester"].max_level == 20
    assert FARM_UPGRADES["bundle_size"].max_level == 20
    assert FARM_UPGRADES["auction_slots"].max_level == 20
    assert auction_slot_capacity(0) == 2
    assert auction_slot_capacity(20) == 22
    for u in FARM_UPGRADES.values():
        assert u.cost_for_next(0) < u.cost_for_next(u.max_level - 1)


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


def test_seed_points_and_breed_upgrade_mechanics():
    # 수확 유형별 종자 포인트 (수동 5 / 자동·자동ON 3 / 시듦 2 / 비료 1)
    assert calc_seed_points_gain(is_auto=False, spoil_stage="fresh", auto_harvest_active=False) == 5
    assert calc_seed_points_gain(is_auto=False, spoil_stage="fresh", auto_harvest_active=True) == 3
    assert calc_seed_points_gain(is_auto=True, spoil_stage="fresh", auto_harvest_active=True) == 3
    assert calc_seed_points_gain(is_auto=False, spoil_stage="wilted", auto_harvest_active=True) == 2
    assert calc_seed_points_gain(is_auto=True, spoil_stage="wilted", auto_harvest_active=True) == 2
    assert calc_seed_points_gain(is_auto=False, spoil_stage="fertilizer", auto_harvest_active=True) == 1
    assert calc_seed_points_gain(is_auto=True, spoil_stage="fertilizer", auto_harvest_active=True) == 1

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
    upgrades = {"auto_harvester": 20, "greenhouse": 50, "auto_delivery": 10}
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

    out_fert = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 60, "yield_stat": 50, "speed_stat": 0},
        upgrades={},
        climate_mode="none",
        fertilized=False,
        fallow_bonus=0.0,
        is_auto=False,
        spoil_stage="fertilizer",
    )
    assert out_fert.qty == 0
    assert out_fert.fertilizer_gained >= 1
    assert out_fert.seed_points_gained == 1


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
            "UPDATE farm_profile SET upgrades_json = '{\"greenhouse\": 40}', greenhouse_enabled = 1 WHERE user_id = 'u1'"
        )
        n2, _ = farm_db.plant_crops_batch(conn, "u1", "herb", 1, now_ts=1000.0, today=sunny_day)
        assert n2 == 1
        plots = conn.execute(
            "SELECT slot_idx, climate_mode FROM farm_plots WHERE user_id = 'u1' ORDER BY slot_idx"
        ).fetchall()
        assert plots[0]["climate_mode"] == "weather"
        assert plots[1]["climate_mode"] == "greenhouse"
        conn.commit()


def test_auction_slot_cap_and_instant_sell(tmp_path):
    db_file = str(tmp_path / "test_slots_instant.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        farm_db.ensure_profile(conn, "u1", now_ts=now)
        farm_db.add_crop_lot(conn, "u1", "herb", 10, taste=20, hardy=100, freshness="fresh")

        # 기본 슬롯 2건까지 출품 가능, 3번째는 차단
        ok1, _ = farm_db.create_auction_listing(conn, "u1", "herb", 2, 10, now_ts=now)
        ok2, _ = farm_db.create_auction_listing(conn, "u1", "herb", 2, 10, now_ts=now)
        ok3, msg3 = farm_db.create_auction_listing(conn, "u1", "herb", 2, 10, now_ts=now)
        assert ok1 is True and ok2 is True and ok3 is False
        assert "2/2" in msg3

        # 경매 슬롯 확장 Lv.1 적용 시 3번째 출품 가능
        conn.execute("UPDATE farm_profile SET upgrades_json = '{\"auction_slots\": 1}' WHERE user_id = 'u1'")
        ok3_after, _ = farm_db.create_auction_listing(conn, "u1", "herb", 2, 10, now_ts=now)
        assert ok3_after is True

        # 출품 매물 1건 즉시 정산 (hardy 100 -> 100% 보호 = 2개 * 6G = 12G)
        ok_inst, _ = farm_db.settle_auction_listing_instant(conn, "u1", now_ts=now + 5)
        assert ok_inst is True
        prof = farm_db.ensure_profile(conn, "u1")
        assert prof["gold"] == 112

        # 남은 창고 작물 4개(herb) + 잠금 작물 5개(potato) 중 잠금 제외하고 herb만 즉시 판매
        farm_db.add_crop_lot(conn, "u1", "potato", 5, taste=30, hardy=100, freshness="fresh")
        farm_db.set_locked_crops(conn, "u1", ["potato"])
        qty, gold_earned, msg = farm_db.sell_all_crops_instant(conn, "u1", now_ts=now + 10)
        assert qty == 4 and gold_earned == 24
        assert "잠금" in msg
        prof = farm_db.ensure_profile(conn, "u1")
        assert prof["gold"] == 136
        # potato 5개는 그대로 보존되고 herb만 비워짐
        assert farm_db.get_crop_totals(conn, "u1") == {"potato": 5}

        # 전부 잠금 상태면 0개 판매
        qty2, gold2, _ = farm_db.sell_all_crops_instant(conn, "u1", now_ts=now + 15)
        assert qty2 == 0 and gold2 == 0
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
