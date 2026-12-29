"""농사·요리·납품 엔진 및 DB 영속화 단위 테스트."""

from datetime import date
import random

from cooking_engine import (
    evaluate_cooking,
    evaluate_mastermind_hint,
    parse_cooking_input,
)
import farm_db
from farm_data import (
    CROP_ORDER,
    CROPS,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
)
from farm_engine import (
    breed_min_floor,
    calc_chip_speedup_cost,
    calc_fallow_bonus,
    compute_harvest,
    get_daily_weather,
    roll_breed_stats,
    settle_plot_auto,
)


def test_chip_speedup_rate_is_one_chip_per_second():
    assert calc_chip_speedup_cost(1200) == 1200  # 20분 = 1,200칩
    assert calc_chip_speedup_cost(60) == 60
    assert calc_chip_speedup_cost(0) == 0


def test_crop_hourly_efficiency_decreases_with_grow_time():
    """단기 → 중기 → 장기로 갈수록 시간당 순수익이 완만히 감소해야 한다."""
    rates = []
    for cid in CROP_ORDER:
        c = CROPS[cid]
        net = c.base_yield * c.base_price - c.seed_cost
        hourly = net / (c.grow_seconds / 3600.0)
        rates.append((cid, hourly))
    for i in range(len(rates) - 1):
        assert rates[i][1] > rates[i + 1][1], f"{rates[i]} <= {rates[i + 1]}"


def test_fallow_bonus_manual_vs_auto_ratio():
    manual = calc_fallow_bonus(6 * 3600, is_manual=True)
    auto = calc_fallow_bonus(6 * 3600, is_manual=False)
    assert manual > 0
    assert abs(auto - manual * 0.5) < 1e-6


def test_rpg_breed_floor_and_lock():
    rng = random.Random(42)
    base = {"taste": 88, "hardy": 15, "yield_stat": 30}
    rolled = roll_breed_stats(breed_floor_lv=3, current_stats=base, locked_stat="taste", rng=rng)
    assert rolled["taste"] == 88  # Lv.2 이상에서 잠금 유지
    floor = breed_min_floor(3)
    assert rolled["hardy"] >= floor
    assert rolled["yield_stat"] >= floor


def test_auto_settle_replants_and_earns_gold():
    weather = get_daily_weather(date(2026, 12, 29))
    upgrades = {"auto_harvester": 5, "greenhouse": 2, "auto_delivery": 3}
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


def test_cooking_input_parser_supports_per_item_and_grouped_tools():
    # 재료별 도구 지정
    steps1 = parse_cooking_input("감자 솥 당근 솥 밀가루 팬")
    assert steps1 == [("potato", "cauldron"), ("carrot", "cauldron"), ("wheat", "pan")]

    # 끝에 도구 1개로 일괄 조리
    steps2 = parse_cooking_input("감자 당근 양배추 솥")
    assert steps2 == [("potato", "cauldron"), ("carrot", "cauldron"), ("cabbage", "cauldron")]

    # 자연어 조사 포함
    steps3 = parse_cooking_input("감자랑 당근 냄비에 끓여")
    assert steps3 == [("potato", "pot"), ("carrot", "pot")]


def test_cooking_three_tier_and_mastermind_hint():
    target = SIGNATURE_RECIPES["golden_croquette"]  # potato(cauldron), carrot(cauldron), wheat(pan)

    # 1. 시그니처 정확 일치
    res_sig = evaluate_cooking(
        [("potato", "cauldron"), ("carrot", "cauldron"), ("wheat", "pan")],
        {"potato": 50, "carrot": 50, "wheat": 50},
        active_commission=target,
    )
    assert res_sig.tier == "signature"
    assert res_sig.commission_cleared is True
    assert res_sig.commission_hint is not None
    assert res_sig.commission_hint.strikes == 3

    # 2. 순서만 틀림 → 정형 요리(모둠 채소 찜)로 폴백 + 숫자야구 힌트 (1S 2B)
    res_std = evaluate_cooking(
        [("carrot", "cauldron"), ("potato", "cauldron"), ("wheat", "pan")],
        {"potato": 50, "carrot": 50, "wheat": 50},
        active_commission=target,
    )
    assert res_std.tier == "standard"
    assert res_std.commission_cleared is False
    assert res_std.commission_hint is not None
    assert res_std.commission_hint.strikes == 1
    assert res_std.commission_hint.balls == 2

    # 3. 괴식 (정형요리에 안 걸리는 조합)
    res_weird = evaluate_cooking(
        [("chili", "oven")],
        {"chili": 80},
    )
    assert res_weird.tier == "weird"
    assert res_weird.base_value > 0

    hint = evaluate_mastermind_hint(
        [("potato", "pan"), ("carrot", "cauldron")],
        target.steps,
    )
    assert hint.strikes == 1
    assert hint.balls == 1
    assert hint.length_diff == -1


def test_farm_db_end_to_end_plant_and_npc_order(tmp_path):
    db_file = str(tmp_path / "test_farm.db")
    farm_db.init_farm_db(db_file)
    now = 1_700_000_000.0

    with farm_db.get_farm_conn(db_file) as conn:
        profile = farm_db.ensure_profile(conn, "u1", now_ts=now)
        assert profile["gold"] == 100

        ok, _ = farm_db.plant_crop_in_slot(conn, "u1", 1, "herb", now_ts=now)
        assert ok is True

        # 2시간 대기 NPC 조달 주문 생성
        ok2, _ = farm_db.create_market_order(conn, "u1", "herb", 2, now_ts=now)
        assert ok2 is True
        conn.commit()

        # 2시간 경과 후 정산 시 NPC가 자동 배송
        _, _, logs = farm_db.settle_user_farm(conn, "u1", now_ts=now + NPC_WAIT_SECONDS + 10)
        inv = farm_db.get_inventory(conn, "u1", "crop")
        conn.commit()
        assert any("NPC 상단" in line for line in logs)
        assert inv and inv[0]["item_id"] == "herb" and inv[0]["qty"] == 2


def test_compute_harvest_with_fallow_trait():
    weather = get_daily_weather(date(2026, 12, 29))
    out = compute_harvest(
        "herb",
        breed_stats={"taste": 60, "hardy": 50, "yield_stat": 50},
        upgrades={"short_mastery": 2},
        weather=weather,
        weather_cared=True,
        fertilized=True,
        fallow_bonus=0.35,
        is_auto=False,
    )
    assert out.quality > 60
    assert out.special_trait == "대지의 축복 (특상)"
