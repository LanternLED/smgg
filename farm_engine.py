"""농사 순수 로직: 날씨, 휴작 보너스, 강인함(2단계 시듦/유찰 보호), 종자 포인트 개량, 자동 정산."""

from dataclasses import dataclass
from datetime import date
import hashlib
import math
import random

from farm_data import (
    AUCTION_DURATION_SECONDS,
    AUCTION_INSTANT_SECONDS_PER_CHIP,
    BREED_MAX_STAT,
    CHIPS_PER_SECOND,
    CLASSIC_NPC_BUYERS,
    CROPS,
    FALLOW_MAX_BONUS,
    FALLOW_MAX_HOURS,
    FERTILIZER_YIELD_BONUS,
    MASTERY_BY_CATEGORY,
    NPC_AUTO_BUY_CHANCE,
    NPC_MANUAL_BUY_CHANCE,
    SEED_POINTS_AUTO_FRESH,
    SEED_POINTS_MANUAL_FRESH,
    SEED_POINTS_RUINED,
    SEED_POINTS_WILTED,
    WEATHER_ORDER,
    WEATHERS,
    WeatherDef,
    auto_harvest_delay_seconds,
    freshness_price_multiplier,
    greenhouse_yield_bonus,
    weather_match_bonus,
)


def get_daily_weather(day: date) -> WeatherDef:
    """날짜 기준으로 서버 전체가 공유하는 결정론적 오늘의 날씨(맑음/바람/비 균등)를 반환한다."""
    digest = hashlib.sha256(f"smgg-weather-v2-{day.isoformat()}".encode("utf-8")).digest()
    return WEATHERS[WEATHER_ORDER[digest[0] % len(WEATHER_ORDER)]]


def resolve_planting_climate_mode(
    crop_id: str,
    *,
    weather: WeatherDef,
    greenhouse_active: bool,
) -> str:
    """심는 시점의 기후 버프 모드를 결정한다 ('greenhouse' | 'weather' | 'none')."""
    if greenhouse_active:
        return "greenhouse"
    if CROPS[crop_id].category == weather.bonus_category:
        return "weather"
    return "none"


def calc_chip_speedup_cost(remaining_seconds: float) -> int:
    """남은 시간을 단축하는 데 필요한 칩 수량 (1초 = 1칩)."""
    if remaining_seconds <= 0:
        return 0
    return max(1, math.ceil(remaining_seconds) * CHIPS_PER_SECOND)


def calc_auction_instant_chip_cost(remaining_seconds: float) -> int:
    """출품 중인 경매 매물을 즉시 정산하는 데 필요한 칩 수량 (60초 = 1칩)."""
    if remaining_seconds <= 0:
        return 0
    return max(1, math.ceil(remaining_seconds / AUCTION_INSTANT_SECONDS_PER_CHIP))


def calc_auction_instant_settle_chips(
    expires_at: float,
    now_ts: float,
    *,
    npc_buy_at: float | None = None,
) -> tuple[int, int]:
    """즉시정산 시 실제 소모 칩과 NPC 방문 예정으로 절약된 칩을 반환한다: (필요 칩, 절약 칩)."""
    full_rem = max(0.0, float(expires_at) - float(now_ts))
    full_chips = calc_auction_instant_chip_cost(full_rem)
    if npc_buy_at is not None:
        eff_end = min(float(expires_at), float(npc_buy_at))
        eff_rem = max(0.0, eff_end - float(now_ts))
        eff_chips = calc_auction_instant_chip_cost(eff_rem)
    else:
        eff_chips = full_chips
    return eff_chips, max(0, full_chips - eff_chips)


def grade_from_stat(value: int) -> str:
    """0~100 옵션 수치를 RPG 등급 문자로 변환한다."""
    if value >= 95:
        return "SS"
    if value >= 80:
        return "S"
    if value >= 60:
        return "A"
    if value >= 35:
        return "B"
    return "C"


def calc_seed_points_gain(
    *,
    is_auto: bool,
    spoil_stage: str,
    auto_harvest_active: bool = False,
) -> int:
    """밭 1칸 수확 시 획득하는 해당 작물 종자 포인트.

    - 수동 신선 수확 (자동 수확 OFF): 5
    - 자동 신선 수확 (또는 자동 수확 ON 상태의 수동 수확): 3
    - 시든 작물 수확: 2
    - 망한 작물(2차 유예 초과): 1
    """
    if spoil_stage in {"ruined", "fertilizer"}:
        return SEED_POINTS_RUINED
    if spoil_stage == "wilted":
        return SEED_POINTS_WILTED
    return SEED_POINTS_AUTO_FRESH if (is_auto or auto_harvest_active) else SEED_POINTS_MANUAL_FRESH


def calc_breed_upgrade_cost(current_stat: int) -> int:
    """현재 수치 N(0~99)에서 1회 개량 시도에 필요한 종자 포인트: N + 1 (100 만렙 시 0)."""
    n = max(0, min(BREED_MAX_STAT, int(current_stat)))
    if n >= BREED_MAX_STAT:
        return 0
    return n + 1


def calc_breed_success_rate(current_stat: int, boost_lv: int = 0) -> float:
    """현재 수치 N(0~99)과 종자 개량 숙련 Lv(0~100)에 따른 성공 확률 (0.0~1.0).

    기본 실패확률 = N%, 숙련 Lv당 실패확률의 0.5% 감소 (Lv.100이면 실패확률 절반).
    """
    n = max(0, min(BREED_MAX_STAT, int(current_stat)))
    if n >= BREED_MAX_STAT:
        return 0.0
    lv = max(0, min(100, int(boost_lv)))
    effective_fail = (n / 100.0) * (1.0 - 0.005 * lv)
    return round(max(0.0, min(1.0, 1.0 - effective_fail)), 6)


def attempt_breed_upgrade(
    current_stat: int,
    boost_lv: int = 0,
    rng: random.Random | None = None,
) -> tuple[bool, int, float]:
    """단일 항목 종자 개량을 1회 시도한다. 반환: (성공 여부, 결과 수치, 적용 성공확률)."""
    n = max(0, min(BREED_MAX_STAT, int(current_stat)))
    if n >= BREED_MAX_STAT:
        return False, BREED_MAX_STAT, 0.0
    rate = calc_breed_success_rate(n, boost_lv)
    r = rng or random.Random()
    if r.random() < rate:
        return True, n + 1, rate
    return False, n, rate


def calc_fallow_bonus(fallow_seconds: float, *, is_manual: bool) -> float:
    """빈 밭 휴작 시간에 따른 추가 보너스 비율. 수동 100%, 자동 50% 적용."""
    if fallow_seconds <= 0:
        return 0.0
    hours = min(FALLOW_MAX_HOURS, fallow_seconds / 3600.0)
    raw = (hours / FALLOW_MAX_HOURS) * FALLOW_MAX_BONUS
    return round(raw if is_manual else raw * 0.5, 4)


def calc_hardy_grace_seconds(grow_seconds: int, hardy: int) -> float:
    """강인함(0~100)에 따른 수확 후 1차 방치 유예시간: 성장시간 × 2배(0) ~ 5배(100)."""
    h = max(0, min(100, int(hardy)))
    mult = 2.0 + 3.0 * (h / 100.0)
    return grow_seconds * mult


def calc_plot_spoil_stage(
    grow_seconds: int,
    ready_at: float,
    now_ts: float,
    hardy: int,
) -> str:
    """수확 가능 시점 이후 경과 시간에 따른 신선도 단계.

    - 'fresh': 1차 유예 이내 (정상 수확)
    - 'wilted': 1차 유예 초과 ~ 2차 유예 이내 (시든 작물 · 기준가 75%)
    - 'ruined': 2차 유예 초과 (망한 작물 · 기준가 50% · 요리 불가 · 비료 제작 전용)
    """
    overdue = now_ts - ready_at
    if overdue <= 0:
        return "fresh"
    grace = calc_hardy_grace_seconds(grow_seconds, hardy)
    if overdue <= grace:
        return "fresh"
    if overdue <= grace * 2.0:
        return "wilted"
    return "ruined"


def calc_auction_unsold_rate(hardy: int) -> float:
    """경매장 유찰 시 보호율: 강인함 0 → 50%, 강인함 100 → 100%."""
    h = max(0, min(100, int(hardy)))
    return round(0.50 + 0.50 * (h / 100.0), 4)


def calc_crop_listing_unit_price(crop_id: str, freshness: str = "fresh") -> int:
    """신선도를 반영한 작물 기준가(개당): 신선 100% / 시듦 75% / 망함 50%."""
    mult = freshness_price_multiplier(freshness)
    return max(1, int(round(CROPS[crop_id].base_price * mult)))


def calc_auction_unsold_payout(
    crop_id: str,
    qty: int,
    hardy: int,
    freshness: str = "fresh",
) -> int:
    """경매 유찰·자동판매 정산액: 기준가 × 신선도 배율(100/75/50%) × 수량 × 강인함 보호율(50~100%)."""
    if qty <= 0:
        return 0
    f_mult = freshness_price_multiplier(freshness)
    rate = calc_auction_unsold_rate(hardy)
    return max(1, int(round(CROPS[crop_id].base_price * f_mult * qty * rate)))


def calc_auto_sale_duration_seconds(
    crop_id: str,
    qty: int,
    hardy: int,
    freshness: str = "fresh",
) -> int:
    """자동 순차 판매 소요 시간(초): 감가 정산 골드 × 1초 (최소 1초, 최대 24시간 상한)."""
    payout = calc_auction_unsold_payout(crop_id, qty, hardy, freshness)
    return min(AUCTION_DURATION_SECONDS, max(1, payout))


def calc_npc_buyer_payout(
    crop_id: str,
    qty: int,
    freshness: str = "fresh",
) -> int:
    """고전 NPC 정가 매입액: 신선(100%)·시듦(75%) 기준가 × 수량 (망한 작물은 매입 제외)."""
    if qty <= 0 or freshness == "ruined":
        return 0
    return calc_crop_listing_unit_price(crop_id, freshness) * qty


def roll_npc_auction_visit(
    *,
    is_auto_queue: bool,
    freshness: str,
    created_at: float,
    duration_seconds: float,
    rng: random.Random | None = None,
) -> tuple[float | None, str | None]:
    """출품 시 고전 NPC 정가 매입 이벤트 당첨 여부와 만료 전 랜덤 방문 시각을 추첨한다.

    - 망한 작물(freshness='ruined')은 NPC 매입 대상에서 제외한다.
    - 자동판매(is_auto_queue=True): 20%, 수동판매(is_auto_queue=False): 50%
    """
    if freshness == "ruined" or duration_seconds <= 0 or not CLASSIC_NPC_BUYERS:
        return None, None
    chance = NPC_AUTO_BUY_CHANCE if is_auto_queue else NPC_MANUAL_BUY_CHANCE
    r = rng or random.Random()
    if r.random() >= chance:
        return None, None

    npc_name = r.choice(CLASSIC_NPC_BUYERS)
    dur = float(duration_seconds)
    if dur <= 2.0:
        offset = dur * r.uniform(0.2, 0.8)
    else:
        offset = min(dur - 1.0, max(1.0, dur * r.uniform(0.05, 0.95)))
    return float(created_at) + offset, npc_name


def calc_effective_grow_seconds(
    crop_id: str,
    upgrades: dict[str, int],
    breed_stats: dict[str, int] | None = None,
) -> int:
    """카테고리 숙련(단기/중기/장기, 최대 -50%) 및 종자 빠른 성장(최대 -50%)을 반영한 성장 시간(초)."""
    crop = CROPS[crop_id]
    mastery_key = MASTERY_BY_CATEGORY[crop.category]
    mastery_lv = max(0, min(100, int(upgrades.get(mastery_key, 0))))
    upg_mult = max(0.50, 1.0 - mastery_lv * 0.005)

    speed_stat = max(0, min(BREED_MAX_STAT, int((breed_stats or {}).get("speed_stat", 0))))
    speed_mult = 1.0 - (speed_stat / 100.0) * 0.50
    return max(15, int(round(crop.grow_seconds * upg_mult * speed_mult)))


@dataclass
class HarvestOutcome:
    crop_id: str
    qty: int
    quality: int               # 맛/신선도
    hardy: int                 # 강인함 (경매장 유찰 보호용으로 인벤토리에 보존)
    gold_earned: int           # 자동 납품 시 즉시 획득 골드
    upkeep_paid: int
    fertilizer_gained: int     # 2차 유예 초과 시 비료로 회수된 개수
    spoil_stage: str           # "fresh" | "wilted" | "fertilizer"
    special_trait: str | None
    seed_points_gained: int = 0


def compute_harvest(
    crop_id: str,
    *,
    breed_stats: dict[str, int],
    upgrades: dict[str, int],
    climate_mode: str = "none",
    fertilized: bool = False,
    fallow_bonus: float = 0.0,
    is_auto: bool = False,
    auto_harvest_active: bool = False,
    spoil_stage: str = "fresh",
    auto_delivery_streak: int = 0,
) -> HarvestOutcome:
    """단일 수확 시 수확량·품질·강인함·시듦 단계·비료 회수·종자 포인트를 계산한다."""
    crop = CROPS[crop_id]
    taste = int(breed_stats.get("taste", 0))
    hardy = int(breed_stats.get("hardy", 0))
    yield_stat = int(breed_stats.get("yield_stat", 0))

    mastery_key = MASTERY_BY_CATEGORY[crop.category]
    mastery_lv = max(0, min(100, int(upgrades.get(mastery_key, 0))))
    gh_lv = max(0, min(100, int(upgrades.get("greenhouse", 0))))
    weather_lv = max(0, min(100, int(upgrades.get("weather_expert", 0))))
    auto_del_lv = max(0, min(100, int(upgrades.get("auto_delivery", 0))))

    seed_pts = calc_seed_points_gain(
        is_auto=is_auto,
        spoil_stage=spoil_stage,
        auto_harvest_active=auto_harvest_active,
    )

    normalized_spoil = "ruined" if spoil_stage in {"ruined", "fertilizer"} else spoil_stage

    yield_mult = 1.0 + (yield_stat / 100.0) * 1.0 + mastery_lv * 0.01
    if fertilized:
        yield_mult += FERTILIZER_YIELD_BONUS
    yield_mult += fallow_bonus * 0.5

    climate_mult = 1.0
    if climate_mode == "weather":
        climate_mult += weather_match_bonus(weather_lv)
    elif climate_mode == "greenhouse":
        climate_mult += greenhouse_yield_bonus(gh_lv)

    quality = int(round(taste + fallow_bonus * 100))
    special_trait: str | None = None
    if fallow_bonus >= 0.30:
        special_trait = "대지의 축복 (특상)"
    elif fallow_bonus >= 0.15:
        special_trait = "휴작 숙성"

    qty = max(1, int(round(crop.base_yield * max(0.3, yield_mult * climate_mult))))

    effective_hardy = hardy
    if normalized_spoil == "ruined":
        # 2차 유예 초과: 망한 작물 (수확량 100% 유지, 맛·강인함 0, 요리 불가, 판매 50% / 비료 제작 전용)
        quality = 0
        effective_hardy = 0
        special_trait = "망한 작물"
    elif normalized_spoil == "wilted":
        # 1차 유예 초과: 시든 작물 (수확량 60%, 품질·강인함 절반, 기준가 75%)
        qty = max(1, int(round(qty * 0.60)))
        quality = max(1, quality // 2)
        effective_hardy = hardy // 2
        special_trait = "시든 작물"

    gold_earned = 0
    if is_auto and auto_del_lv > 0:
        base_rate = 0.75 + auto_del_lv * 0.02
        streak_bonus = min(0.15, max(0, auto_delivery_streak) * 0.01)
        quality_mult = 1.0 + (quality / 100.0) * 0.35
        fresh_mult = freshness_price_multiplier(normalized_spoil)
        unit_price = crop.base_price * fresh_mult * (base_rate + streak_bonus) * quality_mult
        gold_earned = max(1, int(round(qty * unit_price)))

    return HarvestOutcome(
        crop_id=crop_id,
        qty=qty,
        quality=quality,
        hardy=effective_hardy,
        gold_earned=gold_earned,
        upkeep_paid=0,
        fertilizer_gained=0,
        spoil_stage=normalized_spoil,
        special_trait=special_trait,
        seed_points_gained=seed_pts,
    )


@dataclass
class AutoSettleSummary:
    cycles_completed: int
    # (crop_id, freshness) -> (qty, avg_quality, avg_hardy)
    crops_harvested: dict[tuple[str, str], tuple[int, int, int]]
    gold_delta: int
    fertilizer_gained: int
    new_planted_at: float | None
    new_ready_at: float | None
    new_crop_id: str | None
    new_fallow_since: float | None
    new_fallow_bonus: float
    new_climate_mode: str = "none"
    seed_points_gained: int = 0


def settle_plot_auto(
    *,
    crop_id: str | None,
    planted_at: float | None,
    ready_at: float | None,
    climate_mode: str = "none",
    breed_stats: dict[str, int],
    upgrades: dict[str, int],
    auto_harvest_enabled: bool = True,
    greenhouse_enabled: bool = False,
    now_ts: float,
    wallet_gold: int,
    auto_delivery_streak: int = 0,
    max_cycles: int = 24,
) -> AutoSettleSummary:
    """타임스탬프 기반으로 자동 수확·재파종 사이클을 지연 정산한다."""
    auto_lv = max(0, min(100, int(upgrades.get("auto_harvester", 0))))
    if not auto_harvest_enabled or auto_lv == 0 or crop_id is None or ready_at is None:
        return AutoSettleSummary(0, {}, 0, 0, planted_at, ready_at, crop_id, None, 0.0, climate_mode, 0)

    delay = auto_harvest_delay_seconds(auto_lv)
    if now_ts < ready_at + delay:
        return AutoSettleSummary(0, {}, 0, 0, planted_at, ready_at, crop_id, None, 0.0, climate_mode, 0)

    crop = CROPS[crop_id]
    grow_sec = calc_effective_grow_seconds(crop_id, upgrades, breed_stats=breed_stats)
    auto_del_lv = max(0, min(100, int(upgrades.get("auto_delivery", 0))))
    gh_lv = max(0, min(100, int(upgrades.get("greenhouse", 0))))
    gh_active = gh_lv > 0 and bool(greenhouse_enabled)
    hardy = int(breed_stats.get("hardy", 0))

    cycles = 0
    gold = wallet_gold
    gold_delta = 0
    lot_sums: dict[str, list[int]] = {}  # freshness -> [qty, quality_sum, hardy_sum]
    fert_gain = 0
    seed_pts_total = 0
    cursor_ready = ready_at
    cur_crop: str | None = crop_id
    cur_planted: float | None = planted_at
    cur_ready: float | None = ready_at
    cur_climate = climate_mode
    fallow_since: float | None = None
    fallow_bonus = 0.0

    while cycles < max_cycles and now_ts >= cursor_ready + delay:
        cycle_fallow = calc_fallow_bonus(delay, is_manual=False) if cycles > 0 else 0.0
        harvest_time = cursor_ready + delay
        spoil = calc_plot_spoil_stage(grow_sec, cursor_ready, harvest_time, hardy)
        outcome = compute_harvest(
            crop_id,
            breed_stats=breed_stats,
            upgrades=upgrades,
            climate_mode=cur_climate,
            fertilized=False,
            fallow_bonus=cycle_fallow,
            is_auto=True,
            auto_harvest_active=True,
            spoil_stage=spoil,
            auto_delivery_streak=auto_delivery_streak,
        )
        cycles += 1
        gold += outcome.gold_earned
        gold_delta += outcome.gold_earned
        fert_gain += outcome.fertilizer_gained
        seed_pts_total += outcome.seed_points_gained
        if auto_del_lv == 0 and outcome.qty > 0:
            stage = outcome.spoil_stage
            fresh_key = stage if stage in {"fresh", "wilted", "ruined"} else "fresh"
            bucket = lot_sums.setdefault(fresh_key, [0, 0, 0])
            bucket[0] += outcome.qty
            bucket[1] += outcome.quality * outcome.qty
            bucket[2] += outcome.hardy * outcome.qty

        replant_time = harvest_time
        if gold >= crop.seed_cost:
            gold -= crop.seed_cost
            gold_delta -= crop.seed_cost
            replant_day = date.fromtimestamp(replant_time)
            replant_weather = get_daily_weather(replant_day)
            cur_crop = crop_id
            cur_planted = replant_time
            cur_ready = replant_time + grow_sec
            cur_climate = resolve_planting_climate_mode(
                crop_id,
                weather=replant_weather,
                greenhouse_active=gh_active,
            )
            cursor_ready = cur_ready
            fallow_since = None
            fallow_bonus = calc_fallow_bonus(delay, is_manual=False)
        else:
            cur_crop = None
            cur_planted = None
            cur_ready = None
            cur_climate = "none"
            fallow_since = replant_time
            fallow_bonus = 0.0
            break

    harvested: dict[tuple[str, str], tuple[int, int, int]] = {}
    for fresh_key, (qty_sum, quality_sum, hardy_sum) in lot_sums.items():
        if qty_sum > 0:
            harvested[(crop_id, fresh_key)] = (
                qty_sum,
                int(round(quality_sum / qty_sum)),
                int(round(hardy_sum / qty_sum)),
            )

    return AutoSettleSummary(
        cycles_completed=cycles,
        crops_harvested=harvested,
        gold_delta=gold_delta,
        fertilizer_gained=fert_gain,
        new_planted_at=cur_planted,
        new_ready_at=cur_ready,
        new_crop_id=cur_crop,
        new_fallow_since=fallow_since,
        new_fallow_bonus=fallow_bonus,
        new_climate_mode=cur_climate,
        seed_points_gained=seed_pts_total,
    )
